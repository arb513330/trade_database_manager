-- ============================================================================
-- TimescaleDB K-line columnstore backfill tool
-- Target: TimescaleDB 2.30.x / PostgreSQL 18
--
-- Supported targets:
--   tseries.*_MIN01 : default no-compress window = 90 days
--   tseries.*_DAY*  : default no-compress window = 365 days
--
-- Install or upgrade:
--   psql -v ON_ERROR_STOP=1 -d trade_data \
--        -f tools/timescaledb_columnstore_backfill.sql
--
-- Safe dry run (p_dry_run defaults to true):
--   CALL ts_ops.kline_columnstore_backfill(
--       'tseries."CB_MIN01"',
--       p_dry_run => true
--   );
--
-- Apply all eligible chunks, oldest to newest, and then replace/create the
-- delayed columnstore policy automatically on successful catch-up:
--   CALL ts_ops.kline_columnstore_backfill(
--       'tseries."CB_MIN01"',
--       p_dry_run => false
--   );
--
-- Override the default no-compress window:
--   CALL ts_ops.kline_columnstore_backfill(
--       'tseries."CB_MIN01"',
--       p_no_compress_days => 180,
--       p_dry_run => true
--   );
--
-- Optional bounded run (default NULL means all eligible chunks):
--   CALL ts_ops.kline_columnstore_backfill(
--       'tseries."CB_MIN01"',
--       p_max_chunks => 200,
--       p_dry_run => false
--   );
--
-- Inspect progress:
--   SELECT * FROM ts_ops.columnstore_runs
--   ORDER BY run_id DESC LIMIT 10;
--
--   SELECT * FROM ts_ops.columnstore_chunks
--   WHERE run_id = <run_id>
--   ORDER BY audit_id;
--
-- Roll back precisely the chunks converted by one run:
--   CALL ts_ops.kline_columnstore_rollback(
--       p_run_id => <run_id>,
--       p_max_chunks => 0,          -- 0 = all chunks from that run
--       p_continue_on_error => false
--   );
--
-- Behaviour:
--   * Eligible chunks are processed oldest to newest.
--   * Each chunk conversion is committed independently and audited.
--   * A failure affects only that chunk; earlier successful conversions stay
--     committed and can be rolled back by run id.
--   * On fully successful catch-up, the tool replaces/adds the table's
--     columnstore policy using the same effective no-compress day count and a
--     1-day schedule.
--   * If a backlog remains or any chunk fails, the existing policy is unchanged.
--   * Rollback removes the target table's columnstore policy first, preventing
--     the background policy from immediately recompressing restored chunks.
-- ============================================================================

BEGIN;

CREATE SCHEMA IF NOT EXISTS ts_ops;

CREATE TABLE IF NOT EXISTS ts_ops.columnstore_runs (
    run_id                    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    hypertable                regclass NOT NULL,
    older_than                interval,
    no_compress_days          integer,
    max_chunks                integer,
    requested_by              name NOT NULL DEFAULT current_user,
    started_at                timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at               timestamptz,
    rollback_at               timestamptz,
    status                    text NOT NULL CHECK (status IN (
                                  'running',
                                  'completed',
                                  'completed_with_errors',
                                  'interrupted',
                                  'noop',
                                  'failed',
                                  'rolled_back',
                                  'rollback_partial'
                              )),
    configured_columnstore    boolean NOT NULL DEFAULT false,
    settings_rolled_back      boolean NOT NULL DEFAULT false,
    policy_updated            boolean NOT NULL DEFAULT false,
    policy_job_id             integer,
    chunks_planned            integer NOT NULL DEFAULT 0,
    chunks_processed          integer NOT NULL DEFAULT 0,
    chunks_compressed         integer NOT NULL DEFAULT 0,
    chunks_failed             integer NOT NULL DEFAULT 0,
    chunks_skipped            integer NOT NULL DEFAULT 0,
    chunks_rolled_back        integer NOT NULL DEFAULT 0,
    note                      text
);

-- Idempotent migration from the initial tool draft.
ALTER TABLE ts_ops.columnstore_runs
    ALTER COLUMN older_than DROP NOT NULL;
ALTER TABLE ts_ops.columnstore_runs
    ALTER COLUMN max_chunks DROP NOT NULL;
ALTER TABLE ts_ops.columnstore_runs
    ADD COLUMN IF NOT EXISTS no_compress_days integer;
ALTER TABLE ts_ops.columnstore_runs
    ADD COLUMN IF NOT EXISTS policy_updated boolean NOT NULL DEFAULT false;
ALTER TABLE ts_ops.columnstore_runs
    ADD COLUMN IF NOT EXISTS policy_job_id integer;

CREATE INDEX IF NOT EXISTS columnstore_runs_hypertable_started_idx
    ON ts_ops.columnstore_runs (hypertable, started_at DESC);

CREATE TABLE IF NOT EXISTS ts_ops.columnstore_chunks (
    audit_id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id                    bigint NOT NULL
                              REFERENCES ts_ops.columnstore_runs(run_id)
                              ON DELETE CASCADE,
    chunk_schema              name NOT NULL,
    chunk_name                name NOT NULL,
    chunk_oid                 regclass NOT NULL,
    range_start               timestamptz,
    range_end                 timestamptz,
    est_rows                  bigint,
    before_bytes              bigint,
    after_bytes               bigint,
    rollback_bytes            bigint,
    status                    text NOT NULL CHECK (status IN (
                                  'running',
                                  'compressed',
                                  'failed',
                                  'interrupted',
                                  'skipped_already_compressed',
                                  'rolled_back',
                                  'rollback_failed',
                                  'rollback_interrupted'
                              )),
    error_sqlstate            text,
    error_message             text,
    error_detail              text,
    rollback_error_sqlstate   text,
    rollback_error_message    text,
    rollback_error_detail     text,
    started_at                timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at               timestamptz,
    rollback_at               timestamptz,
    UNIQUE (run_id, chunk_oid)
);

CREATE INDEX IF NOT EXISTS columnstore_chunks_run_status_idx
    ON ts_ops.columnstore_chunks (run_id, status);

COMMENT ON TABLE ts_ops.columnstore_runs IS
    'One row per K-line columnstore backfill run.';
COMMENT ON TABLE ts_ops.columnstore_chunks IS
    'Per-chunk audit and rollback state for columnstore backfills.';

DROP PROCEDURE IF EXISTS ts_ops.kline_columnstore_backfill(
    regclass, interval, integer, boolean, boolean
);

-- ----------------------------------------------------------------------------
-- Backfill procedure
-- ----------------------------------------------------------------------------
CREATE OR REPLACE PROCEDURE ts_ops.kline_columnstore_backfill(
    p_hypertable          regclass,
    p_no_compress_days    integer  DEFAULT NULL,
    p_max_chunks          integer  DEFAULT NULL,
    p_dry_run             boolean  DEFAULT true,
    p_continue_on_error   boolean  DEFAULT false
)
LANGUAGE plpgsql
AS $procedure$
DECLARE
    v_schema                 name;
    v_table                  name;
    v_kind                   text;
    v_primary_dimension      name;
    v_compression_enabled    boolean;
    v_default_days           integer;
    v_no_compress_days       integer;
    v_older_than             interval;
    v_settings_exist         boolean := false;
    v_existing_segmentby     text;
    v_existing_orderby       text;
    v_existing_policy_job_id integer;
    v_policy_job_id          integer;
    v_needs_config           boolean := false;
    v_effective_limit        integer;
    v_eligible_total         integer := 0;
    v_planned                integer := 0;
    v_processed              integer := 0;
    v_compressed             integer := 0;
    v_failed                 integer := 0;
    v_skipped                integer := 0;
    v_remaining_eligible     integer := 0;
    v_run_id                 bigint;
    v_audit_id               bigint;
    v_chunk_state            text;
    v_sqlstate               text;
    v_message                text;
    v_detail                 text;
    v_chunk_started          timestamptz;
    v_run_started            timestamptz := clock_timestamp();
    v_interrupted            boolean := false;
    v_config_failed          boolean := false;
    v_policy_update_failed   boolean := false;
    v_policy_updated         boolean := false;
    v_before_total           bigint := 0;
    v_after_total            bigint := 0;
    v_progress_pct           integer := 0;
    v_run_status             text;
    v_note                   text;
    r                        record;
BEGIN
    IF p_hypertable IS NULL THEN
        RAISE EXCEPTION 'p_hypertable must not be NULL'
            USING ERRCODE = '22023';
    END IF;

    IF p_no_compress_days IS NOT NULL AND p_no_compress_days <= 0 THEN
        RAISE EXCEPTION 'p_no_compress_days must be greater than zero'
            USING ERRCODE = '22023';
    END IF;

    IF p_max_chunks IS NOT NULL AND p_max_chunks <= 0 THEN
        RAISE EXCEPTION 'p_max_chunks must be NULL or greater than zero'
            USING ERRCODE = '22023';
    END IF;

    SELECT h.hypertable_schema,
           h.hypertable_name,
           h.primary_dimension::name,
           h.compression_enabled
    INTO v_schema, v_table, v_primary_dimension, v_compression_enabled
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    JOIN timescaledb_information.hypertables h
      ON h.hypertable_schema = n.nspname
     AND h.hypertable_name = c.relname
    WHERE c.oid = p_hypertable;

    IF NOT FOUND THEN
        RAISE EXCEPTION '% is not a TimescaleDB hypertable', p_hypertable
            USING ERRCODE = '42809';
    END IF;

    IF v_schema <> 'tseries' THEN
        RAISE EXCEPTION
            'refusing to run: target % is not in schema tseries',
            p_hypertable
            USING ERRCODE = '22023';
    END IF;

    IF v_table ~ '_MIN01($|_)' THEN
        v_kind := 'MIN01';
        v_default_days := 90;
    ELSIF v_table ~ '_DAY($|_)' THEN
        v_kind := 'DAY';
        v_default_days := 365;
    ELSE
        RAISE EXCEPTION
            'refusing to run: target % is neither tseries.*_MIN01* nor tseries.*_DAY*',
            p_hypertable
            USING ERRCODE = '22023';
    END IF;

    v_no_compress_days := coalesce(p_no_compress_days, v_default_days);
    v_older_than := make_interval(days => v_no_compress_days);
    v_effective_limit := coalesce(p_max_chunks, 2147483647);

    IF v_primary_dimension <> 'timestamp'::name THEN
        RAISE EXCEPTION
            'refusing to run: target % has primary dimension "%", expected "timestamp"',
            p_hypertable, v_primary_dimension
            USING ERRCODE = '22023';
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_attribute
        WHERE attrelid = p_hypertable
          AND attname = 'timestamp'
          AND NOT attisdropped
    ) OR NOT EXISTS (
        SELECT 1
        FROM pg_attribute
        WHERE attrelid = p_hypertable
          AND attname = 'full_symbol'
          AND NOT attisdropped
    ) THEN
        RAISE EXCEPTION
            'refusing to run: target % must have timestamp and full_symbol columns',
            p_hypertable
            USING ERRCODE = '22023';
    END IF;

    SELECT s.segmentby, s.orderby
    INTO v_existing_segmentby, v_existing_orderby
    FROM timescaledb_information.hypertable_columnstore_settings s
    WHERE s.hypertable = p_hypertable;

    v_settings_exist :=
        v_existing_segmentby IS NOT NULL OR v_existing_orderby IS NOT NULL;

    IF v_settings_exist THEN
        IF btrim(lower(coalesce(v_existing_segmentby, ''))) <> 'full_symbol'
           OR btrim(regexp_replace(lower(coalesce(v_existing_orderby, '')), '\s+', ' ', 'g')) <> '"timestamp" desc'
        THEN
            RAISE EXCEPTION
                'existing columnstore settings do not match: segmentby=%, orderby=%',
                v_existing_segmentby, v_existing_orderby
                USING DETAIL =
                    'Expected segmentby=full_symbol and orderby="timestamp" DESC. Resolve the configuration manually before using this tool.',
                      ERRCODE = '55000';
        END IF;
    END IF;

    SELECT j.job_id
    INTO v_existing_policy_job_id
    FROM timescaledb_information.jobs j
    WHERE j.proc_name = 'policy_compression'
      AND j.hypertable_schema = v_schema
      AND j.hypertable_name = v_table
    LIMIT 1;

    v_needs_config := NOT v_settings_exist OR NOT v_compression_enabled;

    SELECT count(*)
    INTO v_eligible_total
    FROM timescaledb_information.chunks ch
    WHERE ch.hypertable_schema = v_schema
      AND ch.hypertable_name = v_table
      AND NOT ch.is_compressed
      AND ch.range_end <= clock_timestamp() - v_older_than;

    v_planned := least(v_eligible_total, v_effective_limit);

    RAISE NOTICE
        'PREFLIGHT table=% kind=% no_compress_days=% max_chunks=% eligible_total=% selected=% existing_policy_job=% needs_config=% compression_enabled=% dry_run=%',
        p_hypertable,
        v_kind,
        v_no_compress_days,
        coalesce(p_max_chunks::text, 'ALL'),
        v_eligible_total,
        v_planned,
        coalesce(v_existing_policy_job_id::text, 'none'),
        v_needs_config,
        v_compression_enabled,
        p_dry_run;

    IF p_dry_run THEN
        FOR r IN
            SELECT ch.chunk_schema,
                   ch.chunk_name,
                   format('%I.%I', ch.chunk_schema, ch.chunk_name)::regclass AS chunk_oid,
                   ch.range_start,
                   ch.range_end,
                   c.reltuples::bigint AS est_rows,
                   pg_total_relation_size(c.oid) AS before_bytes
            FROM timescaledb_information.chunks ch
            JOIN pg_namespace n ON n.nspname = ch.chunk_schema
            JOIN pg_class c ON c.relnamespace = n.oid AND c.relname = ch.chunk_name
            WHERE ch.hypertable_schema = v_schema
              AND ch.hypertable_name = v_table
              AND NOT ch.is_compressed
              AND ch.range_end <= clock_timestamp() - v_older_than
            ORDER BY ch.range_start
            LIMIT v_effective_limit
        LOOP
            v_processed := v_processed + 1;
            v_progress_pct := round(100.0 * v_processed / nullif(v_planned, 0))::integer;

            RAISE NOTICE
                'DRY_RUN PROGRESS %/% [% percent] chunk=% range=[% .. %] est_rows=% before=%',
                v_processed, v_planned, v_progress_pct,
                r.chunk_oid, r.range_start, r.range_end, r.est_rows,
                pg_size_pretty(r.before_bytes);
        END LOOP;

        RAISE NOTICE
            'DRY_RUN COMPLETE table=% kind=% no_compress_days=% selected=% remaining_after_selection=% policy_would_update=%',
            p_hypertable,
            v_kind,
            v_no_compress_days,
            v_planned,
            v_eligible_total - v_planned,
            (v_eligible_total - v_planned) = 0;
        RETURN;
    END IF;

    INSERT INTO ts_ops.columnstore_runs (
        hypertable,
        older_than,
        no_compress_days,
        max_chunks,
        status,
        configured_columnstore,
        chunks_planned
    ) VALUES (
        p_hypertable,
        v_older_than,
        v_no_compress_days,
        p_max_chunks,
        'running',
        v_needs_config,
        v_planned
    )
    RETURNING run_id INTO v_run_id;

    COMMIT;

    RAISE NOTICE
        'RUN % STARTED table=% kind=% no_compress_days=% planned=% existing_policy_job=%',
        v_run_id, p_hypertable, v_kind, v_no_compress_days, v_planned,
        coalesce(v_existing_policy_job_id::text, 'none');

    IF v_needs_config THEN
        v_config_failed := false;
        v_sqlstate := NULL;
        v_message := NULL;
        v_detail := NULL;

        BEGIN
            EXECUTE format(
                'ALTER TABLE %s SET ('
                'timescaledb.enable_columnstore = true, '
                'timescaledb.compress_segmentby = %L, '
                'timescaledb.compress_orderby = %L'
                ')',
                p_hypertable,
                'full_symbol',
                '"timestamp" DESC'
            );
        EXCEPTION
            WHEN OTHERS THEN
                v_config_failed := true;
                GET STACKED DIAGNOSTICS
                    v_sqlstate = RETURNED_SQLSTATE,
                    v_message = MESSAGE_TEXT,
                    v_detail = PG_EXCEPTION_DETAIL;
        END;

        IF v_config_failed THEN
            UPDATE ts_ops.columnstore_runs
            SET status = 'failed',
                finished_at = clock_timestamp(),
                note = format(
                    'columnstore configuration failed: %s (%s)',
                    v_message, v_sqlstate
                )
            WHERE run_id = v_run_id;

            COMMIT;

            RAISE EXCEPTION 'columnstore configuration failed for %: %', p_hypertable, v_message
                USING DETAIL = v_detail, ERRCODE = v_sqlstate;
        END IF;

        COMMIT;
        RAISE NOTICE
            'RUN % configured columnstore (segmentby=full_symbol, orderby="timestamp" DESC)',
            v_run_id;
    ELSE
        RAISE NOTICE 'RUN % reusing matching columnstore settings', v_run_id;
    END IF;

    FOR r IN
        SELECT ch.chunk_schema,
               ch.chunk_name,
               format('%I.%I', ch.chunk_schema, ch.chunk_name)::regclass AS chunk_oid,
               ch.range_start,
               ch.range_end,
               c.reltuples::bigint AS est_rows,
               pg_total_relation_size(c.oid) AS before_bytes
        FROM timescaledb_information.chunks ch
        JOIN pg_namespace n ON n.nspname = ch.chunk_schema
        JOIN pg_class c ON c.relnamespace = n.oid AND c.relname = ch.chunk_name
        WHERE ch.hypertable_schema = v_schema
          AND ch.hypertable_name = v_table
          AND NOT ch.is_compressed
          AND ch.range_end <= clock_timestamp() - v_older_than
        ORDER BY ch.range_start
        LIMIT v_effective_limit
    LOOP
        v_processed := v_processed + 1;
        v_progress_pct := round(100.0 * v_processed / nullif(v_planned, 0))::integer;
        v_chunk_started := clock_timestamp();

        RAISE NOTICE
            'RUN % PROGRESS %/% [% percent] START chunk=% range=[% .. %] est_rows=% before=%',
            v_run_id, v_processed, v_planned, v_progress_pct,
            r.chunk_oid, r.range_start, r.range_end, r.est_rows,
            pg_size_pretty(r.before_bytes);

        INSERT INTO ts_ops.columnstore_chunks (
            run_id,
            chunk_schema,
            chunk_name,
            chunk_oid,
            range_start,
            range_end,
            est_rows,
            before_bytes,
            status,
            started_at
        ) VALUES (
            v_run_id,
            r.chunk_schema,
            r.chunk_name,
            r.chunk_oid,
            r.range_start,
            r.range_end,
            r.est_rows,
            r.before_bytes,
            'running',
            v_chunk_started
        )
        RETURNING audit_id INTO v_audit_id;

        COMMIT;

        IF EXISTS (
            SELECT 1
            FROM timescaledb_information.chunks ch
            WHERE ch.hypertable_schema = v_schema
              AND ch.hypertable_name = v_table
              AND ch.chunk_name = r.chunk_name
              AND ch.is_compressed
        ) THEN
            UPDATE ts_ops.columnstore_chunks
            SET status = 'skipped_already_compressed',
                finished_at = clock_timestamp()
            WHERE audit_id = v_audit_id;

            COMMIT;
            v_skipped := v_skipped + 1;

            RAISE NOTICE
                'RUN % PROGRESS %/% [% percent] SKIP chunk=% already compressed',
                v_run_id, v_processed, v_planned, v_progress_pct, r.chunk_oid;
            CONTINUE;
        END IF;

        v_chunk_state := 'compressed';
        v_sqlstate := NULL;
        v_message := NULL;
        v_detail := NULL;

        BEGIN
            PERFORM public.compress_chunk(r.chunk_oid, false, false);
        EXCEPTION
            WHEN query_canceled THEN
                v_chunk_state := 'interrupted';
                GET STACKED DIAGNOSTICS
                    v_sqlstate = RETURNED_SQLSTATE,
                    v_message = MESSAGE_TEXT,
                    v_detail = PG_EXCEPTION_DETAIL;
            WHEN OTHERS THEN
                v_chunk_state := 'failed';
                GET STACKED DIAGNOSTICS
                    v_sqlstate = RETURNED_SQLSTATE,
                    v_message = MESSAGE_TEXT,
                    v_detail = PG_EXCEPTION_DETAIL;
        END;

        UPDATE ts_ops.columnstore_chunks
        SET status = v_chunk_state,
            error_sqlstate = CASE
                WHEN v_chunk_state IN ('failed', 'interrupted') THEN v_sqlstate
                ELSE NULL
            END,
            error_message = CASE
                WHEN v_chunk_state IN ('failed', 'interrupted') THEN v_message
                ELSE NULL
            END,
            error_detail = CASE
                WHEN v_chunk_state IN ('failed', 'interrupted') THEN v_detail
                ELSE NULL
            END,
            finished_at = clock_timestamp()
        WHERE audit_id = v_audit_id;

        COMMIT;

        IF v_chunk_state = 'compressed' THEN
            v_compressed := v_compressed + 1;
            RAISE NOTICE
                'RUN % PROGRESS %/% [% percent] COMPRESSED chunk=% elapsed_ms=%',
                v_run_id, v_processed, v_planned, v_progress_pct, r.chunk_oid,
                round(extract(epoch FROM clock_timestamp() - v_chunk_started) * 1000.0, 1);
        ELSIF v_chunk_state = 'interrupted' THEN
            v_interrupted := true;
            RAISE WARNING
                'RUN % PROGRESS %/% [% percent] INTERRUPTED chunk=% sqlstate=% message=%',
                v_run_id, v_processed, v_planned, v_progress_pct, r.chunk_oid,
                v_sqlstate, v_message;
            EXIT;
        ELSE
            v_failed := v_failed + 1;
            RAISE WARNING
                'RUN % PROGRESS %/% [% percent] FAILED chunk=% sqlstate=% message=% detail=%',
                v_run_id, v_processed, v_planned, v_progress_pct, r.chunk_oid,
                v_sqlstate, v_message, coalesce(v_detail, '');
            IF NOT p_continue_on_error THEN
                RAISE WARNING 'RUN % stopping after first chunk failure', v_run_id;
                EXIT;
            END IF;
        END IF;
    END LOOP;

    IF v_compressed > 0 THEN
        UPDATE ts_ops.columnstore_chunks a
        SET after_bytes = s.after_compression_total_bytes
        FROM public.chunk_columnstore_stats(p_hypertable) s
        WHERE a.run_id = v_run_id
          AND a.status = 'compressed'
          AND s.compression_status = 'Compressed'
          AND s.chunk_schema = a.chunk_schema
          AND s.chunk_name = a.chunk_name;

        COMMIT;
    END IF;

    SELECT coalesce(sum(before_bytes), 0),
           coalesce(sum(after_bytes), 0)
    INTO v_before_total, v_after_total
    FROM ts_ops.columnstore_chunks
    WHERE run_id = v_run_id
      AND status = 'compressed';

    SELECT count(*)
    INTO v_remaining_eligible
    FROM timescaledb_information.chunks ch
    WHERE ch.hypertable_schema = v_schema
      AND ch.hypertable_name = v_table
      AND NOT ch.is_compressed
      AND ch.range_end <= clock_timestamp() - v_older_than;

    v_note := NULL;

    IF v_failed = 0 AND NOT v_interrupted AND v_remaining_eligible = 0 THEN
        v_policy_update_failed := false;
        v_sqlstate := NULL;
        v_message := NULL;
        v_detail := NULL;

        -- Removing and re-adding happen in one subtransaction. If add fails,
        -- the removal is rolled back and the previous policy remains intact.
        BEGIN
            CALL public.remove_columnstore_policy(p_hypertable, if_exists => true);
            CALL public.add_columnstore_policy(
                p_hypertable,
                after => v_older_than,
                schedule_interval => INTERVAL '1 day'
            );
        EXCEPTION
            WHEN OTHERS THEN
                v_policy_update_failed := true;
                GET STACKED DIAGNOSTICS
                    v_sqlstate = RETURNED_SQLSTATE,
                    v_message = MESSAGE_TEXT,
                    v_detail = PG_EXCEPTION_DETAIL;
        END;

        IF v_policy_update_failed THEN
            v_note := format(
                'chunk backfill completed, but columnstore policy update failed: %s (%s); previous policy was preserved',
                v_message, v_sqlstate
            );
        ELSE
            SELECT j.job_id
            INTO v_policy_job_id
            FROM timescaledb_information.jobs j
            WHERE j.proc_name = 'policy_compression'
              AND j.hypertable_schema = v_schema
              AND j.hypertable_name = v_table
            ORDER BY j.job_id DESC
            LIMIT 1;

            v_policy_updated := true;
            RAISE NOTICE
                'RUN % policy updated: table=% no_compress_days=% schedule_interval=1 day job_id=%',
                v_run_id, p_hypertable, v_no_compress_days, v_policy_job_id;
        END IF;
    ELSE
        IF v_remaining_eligible > 0 THEN
            v_note := format(
                '%s eligible chunk(s) remain after this run; columnstore policy left unchanged',
                v_remaining_eligible
            );
            RAISE NOTICE
                'RUN % policy unchanged: % eligible chunk(s) remain (no_compress_days=%)',
                v_run_id, v_remaining_eligible, v_no_compress_days;
        ELSIF v_interrupted THEN
            v_note := 'interrupted while converting a chunk; columnstore policy left unchanged';
        ELSIF v_failed > 0 THEN
            v_note := 'one or more chunk conversions failed; columnstore policy left unchanged';
        END IF;
    END IF;

    IF v_interrupted THEN
        v_run_status := 'interrupted';
    ELSIF v_failed > 0 OR v_policy_update_failed THEN
        v_run_status := 'completed_with_errors';
    ELSIF v_compressed = 0 THEN
        v_run_status := 'noop';
    ELSE
        v_run_status := 'completed';
    END IF;

    UPDATE ts_ops.columnstore_runs
    SET status = v_run_status,
        finished_at = clock_timestamp(),
        policy_updated = v_policy_updated,
        policy_job_id = CASE
            WHEN v_policy_updated THEN v_policy_job_id
            WHEN v_existing_policy_job_id IS NOT NULL THEN v_existing_policy_job_id
            ELSE NULL
        END,
        chunks_processed = v_processed,
        chunks_compressed = v_compressed,
        chunks_failed = v_failed,
        chunks_skipped = v_skipped,
        note = v_note
    WHERE run_id = v_run_id;

    COMMIT;

    IF v_policy_update_failed THEN
        RAISE WARNING
            'RUN % completed with policy update error: % (%)',
            v_run_id, v_message, v_sqlstate;
    END IF;

    RAISE NOTICE
        'RUN % FINISHED status=% table=% kind=% no_compress_days=% planned=% processed=% compressed=% failed=% skipped=% remaining_eligible=% policy_updated=% before=% after=% ratio=% elapsed_ms=%',
        v_run_id,
        v_run_status,
        p_hypertable,
        v_kind,
        v_no_compress_days,
        v_planned,
        v_processed,
        v_compressed,
        v_failed,
        v_skipped,
        v_remaining_eligible,
        v_policy_updated,
        pg_size_pretty(v_before_total),
        pg_size_pretty(v_after_total),
        CASE WHEN v_after_total > 0
             THEN round(v_before_total::numeric / v_after_total, 2)::text
             ELSE 'n/a'
        END,
        round(extract(epoch FROM clock_timestamp() - v_run_started) * 1000.0, 1);
END;
$procedure$;

-- ----------------------------------------------------------------------------
-- Targeted rollback procedure
-- ----------------------------------------------------------------------------
CREATE OR REPLACE PROCEDURE ts_ops.kline_columnstore_rollback(
    p_run_id              bigint,
    p_max_chunks          integer DEFAULT 0,       -- 0 means all chunks in the run
    p_continue_on_error   boolean DEFAULT false
)
LANGUAGE plpgsql
AS $procedure$
DECLARE
    v_schema                  name;
    v_table                   name;
    v_hypertable              regclass;
    v_configured              boolean;
    v_run_status              text;
    v_planned                 integer := 0;
    v_processed               integer := 0;
    v_rolled_back_call        integer := 0;
    v_rolled_back_total       integer := 0;
    v_failed                  integer := 0;
    v_remaining_audit         integer := 0;
    v_remaining_compressed    integer := 0;
    v_policy_job_id           integer;
    v_removed_policy_job_id   integer;
    v_policy_removed          boolean := false;
    v_policy_remove_failed    boolean := false;
    v_audit_id                bigint;
    v_chunk_state             text;
    v_sqlstate                text;
    v_message                 text;
    v_detail                  text;
    v_rollback_bytes          bigint;
    v_interrupted             boolean := false;
    v_cleanup_failed          boolean := false;
    v_rollback_started        timestamptz := clock_timestamp();
    v_limit                   integer;
    v_rollback_note           text;
    r                         record;
BEGIN
    IF p_run_id IS NULL THEN
        RAISE EXCEPTION 'p_run_id must not be NULL'
            USING ERRCODE = '22023';
    END IF;

    IF p_max_chunks IS NULL OR p_max_chunks < 0 THEN
        RAISE EXCEPTION 'p_max_chunks must be zero or greater'
            USING ERRCODE = '22023';
    END IF;

    SELECT br.hypertable, br.configured_columnstore, br.status
    INTO v_hypertable, v_configured, v_run_status
    FROM ts_ops.columnstore_runs br
    WHERE br.run_id = p_run_id;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'backfill run % does not exist', p_run_id
            USING ERRCODE = '22023';
    END IF;

    IF v_run_status = 'running' THEN
        RAISE EXCEPTION 'run % is still marked running; cannot roll it back', p_run_id
            USING ERRCODE = '55000';
    END IF;

    SELECT c.hypertable_schema, c.hypertable_name
    INTO v_schema, v_table
    FROM pg_class pc
    JOIN pg_namespace n ON n.oid = pc.relnamespace
    JOIN timescaledb_information.hypertables c
      ON c.hypertable_schema = n.nspname
     AND c.hypertable_name = pc.relname
    WHERE pc.oid = v_hypertable;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'run % refers to % which is not an existing hypertable',
            p_run_id, v_hypertable
            USING ERRCODE = '42809';
    END IF;

    v_limit := CASE WHEN p_max_chunks = 0 THEN 2147483647 ELSE p_max_chunks END;

    SELECT count(*)
    INTO v_planned
    FROM (
        SELECT 1
        FROM ts_ops.columnstore_chunks a
        WHERE a.run_id = p_run_id
          AND a.status IN ('compressed', 'rollback_failed', 'rollback_interrupted')
        ORDER BY a.audit_id DESC
        LIMIT v_limit
    ) selected_rows;

    RAISE NOTICE
        'ROLLBACK PREFLIGHT run=% table=% chunks_selected=% max_chunks=% continue_on_error=%',
        p_run_id, v_hypertable, v_planned, p_max_chunks, p_continue_on_error;

    -- A columnstore policy would immediately recompress restored chunks.
    -- Remove it before restoring any chunk so the rollback result persists.
    IF v_planned > 0 THEN
        SELECT j.job_id
        INTO v_removed_policy_job_id
        FROM timescaledb_information.jobs j
        WHERE j.proc_name = 'policy_compression'
          AND j.hypertable_schema = v_schema
          AND j.hypertable_name = v_table
        LIMIT 1;

        IF FOUND THEN
            v_policy_remove_failed := false;
            v_sqlstate := NULL;
            v_message := NULL;
            v_detail := NULL;

            BEGIN
                CALL public.remove_columnstore_policy(v_hypertable, if_exists => true);
            EXCEPTION
                WHEN OTHERS THEN
                    v_policy_remove_failed := true;
                    GET STACKED DIAGNOSTICS
                        v_sqlstate = RETURNED_SQLSTATE,
                        v_message = MESSAGE_TEXT,
                        v_detail = PG_EXCEPTION_DETAIL;
            END;

            IF v_policy_remove_failed THEN
                RAISE EXCEPTION
                    'failed to remove columnstore policy job % before rollback: %',
                    v_removed_policy_job_id, v_message
                    USING DETAIL = v_detail, ERRCODE = v_sqlstate;
            END IF;

            COMMIT;
            v_policy_removed := true;

            RAISE NOTICE
                'ROLLBACK RUN % removed policy job % so restored chunks remain in rowstore',
                p_run_id, v_removed_policy_job_id;
        ELSE
            RAISE NOTICE 'ROLLBACK RUN % has no active policy to remove', p_run_id;
        END IF;
    END IF;

    IF v_planned > 0 THEN
        FOR r IN
            SELECT a.audit_id,
                   a.chunk_schema,
                   a.chunk_name,
                   a.chunk_oid,
                   a.after_bytes
            FROM ts_ops.columnstore_chunks a
            WHERE a.run_id = p_run_id
              AND a.status IN ('compressed', 'rollback_failed', 'rollback_interrupted')
            ORDER BY a.audit_id DESC
            LIMIT v_limit
        LOOP
            v_processed := v_processed + 1;
            v_audit_id := r.audit_id;

            RAISE NOTICE
                'ROLLBACK RUN % PROGRESS %/% START chunk=% previous_compressed=%',
                p_run_id, v_processed, v_planned, r.chunk_oid,
                coalesce(pg_size_pretty(r.after_bytes), 'unknown');

            IF NOT EXISTS (
                SELECT 1
                FROM timescaledb_information.chunks ch
                WHERE ch.hypertable_schema = v_schema
                  AND ch.hypertable_name = v_table
                  AND ch.chunk_name = r.chunk_name
                  AND ch.is_compressed
            ) THEN
                UPDATE ts_ops.columnstore_chunks
                SET status = 'rolled_back',
                    rollback_at = clock_timestamp(),
                    rollback_bytes = pg_total_relation_size(r.chunk_oid),
                    rollback_error_sqlstate = NULL,
                    rollback_error_message = NULL,
                    rollback_error_detail = NULL
                WHERE audit_id = v_audit_id;

                COMMIT;
                v_rolled_back_call := v_rolled_back_call + 1;

                RAISE NOTICE
                    'ROLLBACK RUN % PROGRESS %/% SKIP chunk=% already in rowstore',
                    p_run_id, v_processed, v_planned, r.chunk_oid;
                CONTINUE;
            END IF;

            v_chunk_state := 'rolled_back';
            v_sqlstate := NULL;
            v_message := NULL;
            v_detail := NULL;
            v_rollback_bytes := NULL;

            BEGIN
                PERFORM public.decompress_chunk(r.chunk_oid, false);
                v_rollback_bytes := pg_total_relation_size(r.chunk_oid);
            EXCEPTION
                WHEN query_canceled THEN
                    v_chunk_state := 'rollback_interrupted';
                    GET STACKED DIAGNOSTICS
                        v_sqlstate = RETURNED_SQLSTATE,
                        v_message = MESSAGE_TEXT,
                        v_detail = PG_EXCEPTION_DETAIL;
                WHEN OTHERS THEN
                    v_chunk_state := 'rollback_failed';
                    GET STACKED DIAGNOSTICS
                        v_sqlstate = RETURNED_SQLSTATE,
                        v_message = MESSAGE_TEXT,
                        v_detail = PG_EXCEPTION_DETAIL;
            END;

            UPDATE ts_ops.columnstore_chunks
            SET status = v_chunk_state,
                rollback_at = clock_timestamp(),
                rollback_bytes = v_rollback_bytes,
                rollback_error_sqlstate = CASE
                    WHEN v_chunk_state IN ('rollback_failed', 'rollback_interrupted')
                    THEN v_sqlstate
                    ELSE NULL
                END,
                rollback_error_message = CASE
                    WHEN v_chunk_state IN ('rollback_failed', 'rollback_interrupted')
                    THEN v_message
                    ELSE NULL
                END,
                rollback_error_detail = CASE
                    WHEN v_chunk_state IN ('rollback_failed', 'rollback_interrupted')
                    THEN v_detail
                    ELSE NULL
                END
            WHERE audit_id = v_audit_id;

            COMMIT;

            IF v_chunk_state = 'rolled_back' THEN
                v_rolled_back_call := v_rolled_back_call + 1;
                RAISE NOTICE
                    'ROLLBACK RUN % PROGRESS %/% RESTORED chunk=% rowstore=%',
                    p_run_id, v_processed, v_planned, r.chunk_oid,
                    pg_size_pretty(v_rollback_bytes);
            ELSIF v_chunk_state = 'rollback_interrupted' THEN
                v_interrupted := true;
                RAISE WARNING
                    'ROLLBACK RUN % PROGRESS %/% INTERRUPTED chunk=% sqlstate=% message=%',
                    p_run_id, v_processed, v_planned, r.chunk_oid,
                    v_sqlstate, v_message;
                EXIT;
            ELSE
                v_failed := v_failed + 1;
                RAISE WARNING
                    'ROLLBACK RUN % PROGRESS %/% FAILED chunk=% sqlstate=% message=% detail=%',
                    p_run_id, v_processed, v_planned, r.chunk_oid,
                    v_sqlstate, v_message, coalesce(v_detail, '');
                IF NOT p_continue_on_error THEN
                    RAISE WARNING 'ROLLBACK RUN % stopping after first chunk failure', p_run_id;
                    EXIT;
                END IF;
            END IF;
        END LOOP;
    END IF;

    SELECT count(*) FILTER (WHERE status = 'rolled_back'),
           count(*) FILTER (WHERE status IN ('compressed', 'rollback_failed', 'rollback_interrupted'))
    INTO v_rolled_back_total, v_remaining_audit
    FROM ts_ops.columnstore_chunks
    WHERE run_id = p_run_id;

    IF v_remaining_audit = 0 THEN
        v_run_status := 'rolled_back';
    ELSE
        v_run_status := 'rollback_partial';
    END IF;

    v_rollback_note := CASE
        WHEN v_policy_removed
        THEN format('removed columnstore policy job %s before rollback', v_removed_policy_job_id)
        ELSE NULL
    END;

    IF v_planned = 0 THEN
        v_rollback_note := concat_ws(
            '; ',
            v_rollback_note,
            'no compressed chunks in this run; nothing to restore'
        );
    ELSIF v_run_status = 'rollback_partial' THEN
        v_rollback_note := concat_ws(
            '; ',
            v_rollback_note,
            'rollback incomplete; call kline_columnstore_rollback again'
        );
    ELSE
        v_rollback_note := concat_ws(
            '; ',
            v_rollback_note,
            'all compressed chunks from this run were restored to rowstore'
        );
    END IF;

    UPDATE ts_ops.columnstore_runs
    SET status = v_run_status,
        rollback_at = clock_timestamp(),
        chunks_rolled_back = v_rolled_back_total,
        policy_job_id = CASE
            WHEN v_policy_removed THEN NULL
            ELSE policy_job_id
        END,
        note = v_rollback_note
    WHERE run_id = p_run_id;

    COMMIT;

    IF v_run_status = 'rolled_back' AND v_configured THEN
        SELECT count(*)
        INTO v_remaining_compressed
        FROM timescaledb_information.chunks ch
        WHERE ch.hypertable_schema = v_schema
          AND ch.hypertable_name = v_table
          AND ch.is_compressed;

        SELECT j.job_id
        INTO v_policy_job_id
        FROM timescaledb_information.jobs j
        WHERE j.proc_name = 'policy_compression'
          AND j.hypertable_schema = v_schema
          AND j.hypertable_name = v_table
        LIMIT 1;

        IF v_remaining_compressed = 0 AND v_policy_job_id IS NULL THEN
            v_cleanup_failed := false;
            v_sqlstate := NULL;
            v_message := NULL;
            v_detail := NULL;

            BEGIN
                EXECUTE format(
                    'ALTER TABLE %s SET (timescaledb.enable_columnstore = false)',
                    v_hypertable
                );
                EXECUTE format(
                    'ALTER TABLE %s RESET ('
                    'timescaledb.compress_segmentby, '
                    'timescaledb.compress_orderby'
                    ')',
                    v_hypertable
                );
            EXCEPTION
                WHEN OTHERS THEN
                    v_cleanup_failed := true;
                    GET STACKED DIAGNOSTICS
                        v_sqlstate = RETURNED_SQLSTATE,
                        v_message = MESSAGE_TEXT,
                        v_detail = PG_EXCEPTION_DETAIL;
            END;

            IF v_cleanup_failed THEN
                UPDATE ts_ops.columnstore_runs
                SET note = concat_ws(
                    '; ',
                    note,
                    format(
                        'columnstore settings cleanup failed: %s (%s)',
                        v_message, v_sqlstate
                    )
                )
                WHERE run_id = p_run_id;

                COMMIT;

                RAISE WARNING
                    'ROLLBACK RUN % restored chunks, but failed to clean columnstore settings on %: % (%)',
                    p_run_id, v_hypertable, v_message, v_sqlstate;
            ELSE
                UPDATE ts_ops.columnstore_runs
                SET settings_rolled_back = true
                WHERE run_id = p_run_id;

                COMMIT;
                RAISE NOTICE
                    'ROLLBACK RUN % disabled and reset columnstore settings on %',
                    p_run_id, v_hypertable;
            END IF;
        ELSIF v_remaining_compressed > 0 THEN
            RAISE NOTICE
                'ROLLBACK RUN % left columnstore settings enabled because % compressed chunk(s) remain on %',
                p_run_id, v_remaining_compressed, v_hypertable;
        ELSE
            RAISE NOTICE
                'ROLLBACK RUN % left columnstore settings enabled because policy job % exists on %',
                p_run_id, v_policy_job_id, v_hypertable;
        END IF;
    END IF;

    RAISE NOTICE
        'ROLLBACK RUN % FINISHED status=% table=% selected=% processed=% restored_this_call=% restored_total=% failed=% interrupted=% remaining=% policy_removed=% removed_policy_job=% elapsed_ms=%',
        p_run_id,
        v_run_status,
        v_hypertable,
        v_planned,
        v_processed,
        v_rolled_back_call,
        v_rolled_back_total,
        v_failed,
        v_interrupted,
        v_remaining_audit,
        v_policy_removed,
        v_removed_policy_job_id,
        round(extract(epoch FROM clock_timestamp() - v_rollback_started) * 1000.0, 1);
END;
$procedure$;

COMMIT;
