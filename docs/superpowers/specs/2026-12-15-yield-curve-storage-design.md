# Yield-Curve Storage Design

## Intent

Add a reusable yield-curve subsystem that stores and queries multiple sovereign
and credit curves without requiring a new database table for every curve.
Examples include US Treasury, China Treasury, US AAA corporate, China AAA
corporate, and derived curves such as government-to-credit spreads.

The subsystem must preserve the identity and provenance of each curve, support
vendor corrections, and use TimescaleDB for point history while keeping
curve definitions in ordinary PostgreSQL tables.

## Goals

- Store any number of curves and nonuniform tenor sets with the same schema.
- Query a curve, several curves, or a historical point set efficiently.
- Distinguish observed, zero, par, forward, and spread curves.
- Preserve source, quality, and ingestion metadata.
- Use the existing `TimescaleManager` connection, schema, bulk-insert, and
  timestamp conventions.
- Expose Pandas-friendly domain APIs consistent with the existing managers.
- Support idempotent upserts and later retention or compression policies.

## Non-goals

- Bootstrapping, interpolation, fitting, or constructing curves from securities.
- Preserving every historical correction as an audit log.
- Storing bond-level cash flows or security master data in the curve tables.
- Defining a universal business-calendar or holiday engine.
- Performing implicit cross-timezone conversion. All storage timestamps are
  local wall-clock values; conversion is explicit at the read boundary.

## Anti-goals

- One table or Python manager per country, issuer, rating, or provider.
- Fixed columns such as `rate_1m`, `rate_3m`, and `rate_1y`.
- Encoding curve dimensions into a free-form symbol string.
- Using a currency or country column as the only identity of a curve.
- Silently mixing points from different providers into one curve snapshot.

## Current project constraints

The repository already contains:

- `core/timescale/TimescaleManager`, a SQLAlchemy/psycopg TimescaleDB adapter
  with hypertable creation, idempotent inserts, bulk `COPY`, filters, and range
  reads.
- `manager/interval_base.IntervalTimeSeriesManager`, which is specific to
  `timestamp + full_symbol` interval data.
- `manager/kline/KLineManager`, which builds domain table names and validates
  K-line columns.
- `MetadataSql`, which manages ordinary PostgreSQL instrument metadata.

Yield curves are not interval K-lines. Their identity is a stable curve ID,
and their points are keyed by observation time, curve, tenor, and source. A
yield-curve manager
should therefore reuse `TimescaleManager` directly rather than overloading
`IntervalTimeSeriesManager`.

## Approach selection

Three storage shapes were considered:

1. **Wide rows per curve family.** This is convenient for spreadsheets but
   makes tenor sets rigid, causes schema changes for new maturities, and creates
   sparse columns across providers.
2. **One hypertable per curve or curve family.** This isolates data but creates
   table and retention-policy sprawl and makes cross-curve queries awkward.
3. **Normalized definitions plus one long-form point hypertable.** This was
   selected. It adds a join for descriptive attributes, but supports arbitrary
   curves and tenors, efficient time/range filtering, idempotent ingestion,
   and uniform cross-curve analytics.

## Data model

Use the existing TimescaleDB schema (`timescale_schema`, default `tseries`)
for time-series points. Curve definitions may live in the normal SQL schema
because they are low-volume mutable metadata:

```sql
CREATE TABLE public.yield_curves (
    curve_id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    code                  TEXT NOT NULL UNIQUE,
    name                  TEXT NOT NULL,
    country_code          CHAR(2),
    issuer_type           TEXT NOT NULL,
    credit_rating         TEXT,
    currency              CHAR(3) NOT NULL,
    curve_type            TEXT NOT NULL,
    compounding           TEXT,
    day_count             TEXT,
    source                TEXT NOT NULL,
    timezone              TEXT NOT NULL,
    effective_from        DATE,
    effective_to          DATE,
    is_active             BOOLEAN NOT NULL DEFAULT TRUE,
    created_at            TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT localtimestamp,
    updated_at            TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT localtimestamp
);

CREATE TABLE public.yield_curve_nodes (
    curve_id              BIGINT NOT NULL REFERENCES public.yield_curves(curve_id),
    node_order            INTEGER NOT NULL,
    tenor_code            TEXT NOT NULL,
    tenor_days            INTEGER,
    tenor_months          INTEGER,
    PRIMARY KEY (curve_id, tenor_code)
);

CREATE TABLE tseries.yield_curve_points (
    observed_at           TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    curve_id              BIGINT NOT NULL,
    tenor_code            TEXT NOT NULL,
    tenor_days            INTEGER,
    yield_value           DOUBLE PRECISION NOT NULL,
    source                TEXT NOT NULL,
    quality               TEXT,
    ingested_at           TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    PRIMARY KEY (
        observed_at,
        curve_id,
        tenor_code,
        source
    )
);

SELECT create_hypertable(
    'tseries.yield_curve_points',
    'observed_at',
    if_not_exists => TRUE
);

CREATE INDEX IF NOT EXISTS idx_ycp_curve_time
    ON tseries.yield_curve_points (curve_id, observed_at DESC);

CREATE INDEX IF NOT EXISTS idx_ycp_curve_tenor_time
    ON tseries.yield_curve_points (
        curve_id, tenor_code, observed_at DESC
    );
```

The exact dimension constraints should initially be application-validated
enumerations rather than PostgreSQL enum types, allowing new providers and
curve types without enum migrations.

### Identity and dimensions

`curve_id` is the only point-level relationship to a curve definition. The
human-readable `code` is unique and stable, for example:

- `US_TREASURY_PAR`
- `CN_TREASURY_PAR`
- `US_CORPORATE_AAA`
- `CN_CORPORATE_AAA`

`curve_type` distinguishes the semantic series, for example `PAR`, `ZERO`,
`FORWARD`, `DISCOUNT_FACTOR`, `SPREAD`, or `OIS`. Country, issuer type, rating,
currency, source, and semantic type must not be inferred from `code` during
queries.

`tenor_code` is the provider-independent label. `tenor_days` is an approximate
normalized ordering/filter field; it is not used for exact maturity
interpolation. Curves whose instruments have date-specific maturities must
either use a canonical tenor convention documented in `yield_curve_nodes` or
store the actual maturity date in a future additive column/table.

### Values and timestamps

- Store rates as decimal values, for example 4.25% is stored as `0.0425`.
  `YieldUnit` is explicit at the write boundary. `DECIMAL` is the default;
  callers may explicitly pass `PERCENT` and the manager will divide by 100.
  Ambiguous decimal values with an absolute value greater than 1 are rejected
  to prevent accidental storage of `4.25`.
- Store timestamps as `TIMESTAMP WITHOUT TIME ZONE`, matching the current
  TimescaleDB manager. `observed_at` must be interpreted using the metadata
  curve's `timezone`.
- Store `ingested_at` as a local `TIMESTAMP WITHOUT TIME ZONE`; the manager
  supplies it during upsert by removing timezone information without converting
  the wall-clock value.
- `observed_at` uses the curve's local market convention. `ingested_at` uses the
  application's local clock. Neither value is normalized to UTC.
- An empty or null `yield_value` is rejected rather than representing a
  missing node. Missing tenors simply have no point row.

### Corrections

Corrections are idempotent replacements: if a provider republishes the same
`(observed_at, curve_id, tenor_code, source)`, the row is updated in place. The
system does not retain the rejected historical value.

The primary key includes source because one curve may be cross-checked across
providers. When a read omits `source`, the manager uses the source stored on the
curve definition. A caller may explicitly select another point source. It must
never silently combine sources for one logical curve.

## Code structure

Add:

```text
trade_database_manager/
    manager/
        yield_curve/
            __init__.py
            yield_curve_timescale.py
            typedefs.py
```

`manager/yield_curve/typedefs.py` defines typed input contracts:

- `YieldUnit` (`DECIMAL`, `PERCENT`)
- `CurveType`
- `IssuerType`
- `ObservationQuality`
- `YieldCurveDefinition`
- `YieldCurvePoint`

`YieldCurveManager` in `yield_curve_timescale.py` owns domain validation and
coordinates the metadata SQL manager with `TimescaleManager`. It is not a
generic curve-construction engine.

Public methods:

```python
class YieldCurveManager:
    def initialize(self) -> None: ...

    def create_curve(
        self, definition: YieldCurveDefinition
    ) -> int: ...

    def upsert_curve(
        self, definition: YieldCurveDefinition
    ) -> int: ...

    def list_curves(self, **filters) -> pd.DataFrame: ...

    def upsert_nodes(
        self, curve: int | str, nodes: pd.DataFrame
    ) -> int: ...

    def upsert_points(
        self,
        curve: int | str,
        df: pd.DataFrame,
        *,
        source: str | None = None,
        unit: YieldUnit = YieldUnit.DECIMAL,
    ) -> int: ...

    def read_range(
        self,
        curves: int | str | Sequence[int | str],
        *,
        start_time=None,
        end_time=None,
        tenors: Sequence[str] | None = None,
        source: str | None = None,
        timezone: str | None = None,
    ) -> pd.DataFrame: ...

    def read_latest(
        self,
        curves: int | str | Sequence[int | str],
        *,
        tenors: Sequence[str] | None = None,
        source: str | None = None,
        as_of=None,
        snapshot_mode: Literal["strict"] = "strict",
        timezone: str | None = None,
    ) -> pd.DataFrame: ...
```

`read_range()` returns a MultiIndex of `observed_at`, `curve_code`, and
`tenor_code`. `read_latest()` returns a strict same-observation-time snapshot.
`snapshot_mode` is included in the public signature now as a forward-compatible
constraint and initially accepts only `"strict"` so callers cannot accidentally
receive points from different observation times.

The manager remains a singleton only if that matches the package's established
public convention; the database manager itself and schema helpers must remain
safe for repeated initialization.

## Integration with existing managers

`TimescaleManager.create_table()` can express the required composite key by
passing `observed_at` as the designated timestamp and `curve_id`,
`tenor_code`, and `source` as deduplication/symbol columns. The existing
`insert()` path also uses those values for `ON CONFLICT`, including bulk
`COPY`. Add a focused schema helper only if integration uncovers an issue with:

- a composite primary key of timestamp, curve, tenor, and source,
- a foreign-key-free hypertable in one schema referencing metadata in another,
- multiple composite query indexes,
- strict-snapshot window queries.

Do not change `IntervalTimeSeriesManager` because its public contract is
K-line/interval-specific. If repeated validation or DataFrame conversion logic
emerges, extract that later; the first implementation should not broaden the
base class speculatively.

Export `YieldCurveManager` from `trade_database_manager.manager` alongside
`KLineManager` and `MetadataSql`.

## Query behavior

### Latest accepted curve

For each curve at the requested `as_of`, select its greatest `observed_at` for
the chosen source, then select all requested tenors observed at that exact time:

```sql
WITH latest_observation AS (
    SELECT curve_id, MAX(observed_at) AS observed_at
    FROM tseries.yield_curve_points AS p
    WHERE curve_id = ANY(:curve_ids)
      AND observed_at <= :as_of
      AND source = :source
    GROUP BY curve_id
)
SELECT p.*
FROM tseries.yield_curve_points AS p
JOIN latest_observation AS l
  ON l.curve_id = p.curve_id
 AND l.observed_at = p.observed_at
WHERE p.source = :source
  AND p.tenor_code = ANY(:tenor_codes);
```

The optional tenor filter must be applied after the latest timestamp is chosen;
otherwise a missing tenor could pull an older timestamp into the snapshot.

### Snapshot consistency

Consumers must choose whether "latest curve" means:

- **independent-latest:** newest point per tenor, useful for monitoring.
- **strict snapshot:** only tenors at the exact newest `observed_at`.

The initial manager supports strict snapshots only. A separate independent-
latest method may be added in a future design if that behavior becomes useful.

## Storage lifecycle

- Define retention from the application's required history horizon. Replaced
  vendor values are not recoverable from this schema by design.
- Add compression only after validating query patterns and TimescaleDB version
  compatibility.
- Partition and compression keys must include `curve_id` and retain the
  `observed_at` time dimension.
- Use `curve_id` and `observed_at DESC` as the primary access path.
- Keep vendor/source metadata stable; corrections replace the same point, while
  a materially different methodology creates a new `curve_id`.

## Validation and tests

Focused tests should cover:

1. Two curves with different tenor sets are stored without DDL.
2. Republishing one provider point updates the existing row without duplication.
3. Omitting `source` uses the curve definition's source.
4. Strict snapshots do not combine points from different observation times.
5. Source selection is explicit and cannot mix providers silently.
6. Percent values reject or clearly convert the wrong unit convention.
7. Bulk upsert remains idempotent and preserves extra point metadata.
8. `TimescaleManager` identifier validation is still applied to user input.
9. Timezone conversion at the API boundary follows the curve definition.

## Rollout

1. Add schema initialization and manager types.
2. Add metadata and point read/write methods.
3. Add source-default and strict-snapshot queries.
4. Add focused tests with no database dependency plus one integration fixture.
5. Update `README.md` and add `docs/data_organization/yield_curves.md`.
6. Load one government and one corporate curve before expanding providers.

## Open implementation calls

The following are implementation details that do not change the storage
approach:

- Use one `SqlManager` instance for metadata and `TimescaleManager` for points.
- Resolve curve codes to IDs with one cached metadata query, invalidating on
  definition upsert.
- Batch code/ID resolution to avoid per-row lookups.
- Represent point input as a flat DataFrame for writes and indexed DataFrame
  for reads, matching the existing package style.
- Add PostgreSQL check constraints only when allowed values are stable; use
  application validation for fast-evolving taxonomies.
