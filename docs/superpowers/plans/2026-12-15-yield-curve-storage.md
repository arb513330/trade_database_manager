# Yield-Curve Storage Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a normalized yield-curve subsystem with PostgreSQL metadata, a TimescaleDB point hypertable, idempotent writes, and source-aware curve reads.

**Architecture:** `YieldCurveManager` coordinates metadata through `SqlManager` and point history through `TimescaleManager`. Curve definitions remain ordinary relational data; observations use one long-form hypertable keyed by observation time, curve, tenor, and source.

**Tech Stack:** Python 3.10+, Pandas 2+, SQLAlchemy, psycopg 3, PostgreSQL, TimescaleDB, pytest

**Spec:** `docs/superpowers/specs/2026-12-15-yield-curve-storage-design.md`

## Global Constraints

- Store rates as decimals, for example 4.25% is stored as `0.0425`.
- Store `observed_at` and `ingested_at` as local `TIMESTAMP WITHOUT TIME ZONE` values; do not normalize either value to UTC.
- If a read omits `source`, use the source stored on the curve definition; never mix sources in one read result.
- Corrections replace the row identified by `(observed_at, curve_id, tenor_code, source)` and do not preserve the rejected historical value.
- The initial `read_latest()` behavior is a strict same-observation-time snapshot per curve.
- Reuse `TimescaleManager`; do not modify or subclass `IntervalTimeSeriesManager`.

## Review Focus

- A missing `source` must resolve from one curve definition for every requested curve, and must fail clearly if definitions differ rather than combining providers.
- A tenor filter on `read_latest()` must be applied after choosing each curve's latest observation timestamp; otherwise a missing node can pull old data into the snapshot.
- Duplicate writes with the same point key must update the value and `ingested_at` without creating a second row.
- Decimal values and `YieldUnit` must be validated at the API boundary; default decimal input rejects `abs(value) > 1`, while an explicit `PERCENT` input is divided by 100.
- All tests must leave existing database content unchanged. Database integration tests may run only against a disposable test database explicitly supplied for that purpose.
- Timezone conversion must preserve the wall-clock observation semantics stored with the curve while still returning a predictable indexed Pandas result.

---

## File Structure

- `manager/yield_curve/typedefs.py`: yield-curve enums, definition/node/point contracts, and DataFrame shape validation.
- `manager/yield_curve/yield_curve_timescale.py`: schema initialization, metadata CRUD, node management, point upserts, and reads.
- `manager/yield_curve/__init__.py`: package export.
- `manager/__init__.py`: public package export.
- `core/timescale/timescalemanager.py`: non-key `NOT NULL` support plus one reusable strict-snapshot query helper.
- `tests/test_yield_curve_manager.py`: domain and manager unit tests with mocked SQL/Timescale managers.
- `tests/test_timescalemanager_latest_snapshot.py`: SQL-shape tests for strict latest snapshots.
- `docs/data_organization/yield_curves.md`: schema and API documentation.

### Task 1: Yield-Curve Domain Contracts

**Files:**
- Create: `trade_database_manager/manager/yield_curve/__init__.py`
- Create: `trade_database_manager/manager/yield_curve/typedefs.py`
- Test: `tests/test_yield_curve_manager.py`

**Interfaces:**
- Consumes: Python/Pandas types only.
- Produces: `YieldUnit`, `CurveType`, `IssuerType`, `ObservationQuality`, `YieldCurveDefinition`, `YieldCurveNode`, `validate_curve_point_frame(df)`, `normalize_local_naive(value)`, and `normalize_yield_values(values, unit)`.

- [ ] **Step 1: Write tests for the public domain contracts**

```python
def test_curve_definition_requires_dimensions():
    definition = YieldCurveDefinition(
        code="US_TREASURY_PAR",
        name="US Treasury Par",
        country_code="US",
        issuer_type=IssuerType.SOVEREIGN,
        currency="USD",
        curve_type=CurveType.PAR,
        source="provider_a",
        timezone="America/New_York",
    )
    assert definition.code == "US_TREASURY_PAR"


def test_normalize_yield_values_uses_decimal_storage():
    values = pd.Series([4.25, 3.5])
    assert normalize_yield_values(values, YieldUnit.PERCENT).tolist() == [0.0425, 0.035]
    with pytest.raises(ValueError, match="decimal"):
        normalize_yield_values(values, YieldUnit.DECIMAL)


def test_validate_curve_point_frame_requires_canonical_columns():
    with pytest.raises(ValueError, match="tenor_code"):
        validate_curve_point_frame(pd.DataFrame({"observed_at": [pd.Timestamp("2026-12-15")], "yield_value": [0.0425]}))
```

- [ ] **Step 2: Run the new tests and verify they fail**

Run: `python -m pytest tests/test_yield_curve_manager.py -q`

Expected: FAIL during import because `trade_database_manager.manager.yield_curve.typedefs` does not exist.

- [ ] **Step 3: Implement the contracts in `typedefs.py`**

Implement the exact produced types and functions. Use frozen dataclasses for definition/node values, `str, Enum` for constrained labels, uppercase/strip normalization in `__post_init__`, and validation that country/currency codes have the documented lengths. `YieldUnit` contains `DECIMAL` and `PERCENT`. `normalize_yield_values()` leaves decimal values unchanged only when every absolute value is at most `1`; it divides explicit percent values by `100` and permits the resulting decimal range. `validate_curve_point_frame()` requires `observed_at`, `tenor_code`, and `yield_value`, rejects null key/value cells, and returns a copy. `normalize_local_naive()` removes a timezone without converting the wall-clock value.

- [ ] **Step 4: Run the domain tests**

Run: `python -m pytest tests/test_yield_curve_manager.py -q`

Expected: PASS for the domain-contract tests.

- [ ] **Step 5: Commit the domain contracts**

```bash
git add trade_database_manager/manager/yield_curve tests/test_yield_curve_manager.py
git commit -m "feat: add yield curve domain contracts" -m "Co-authored-by: Copilot App <223556219+Copilot@users.noreply.github.com>"
```

### Task 2: Strict Snapshot Query Primitive

**Files:**
- Modify: `trade_database_manager/core/timescale/timescalemanager.py`
- Test: `tests/test_timescalemanager_latest_snapshot.py`

**Interfaces:**
- Consumes: existing `_q`, `_col`, `_build_where`, and `_read_sql` helpers.
- Produces:
  - `TimescaleManager.read_latest_snapshot(table_name, group_columns, query_fields="*", snapshot_filter_fields=None, point_filter_fields=None, as_of=None, timestamp_column="timestamp", timezone=None) -> pd.DataFrame`

- [ ] **Step 1: Write failing tests for explicit NOT NULL columns**

```python
def test_create_table_marks_non_key_value_column_not_null(monkeypatch):
    manager = object.__new__(TimescaleManager)
    calls = []
    monkeypatch.setattr(manager, "_schema", "tseries")
    monkeypatch.setattr(manager, "_ensure_environment", lambda: None)
    monkeypatch.setattr(manager, "_execute", lambda sql: calls.append(sql))

    manager.create_table(
        "yield_curve_points",
        [("observed_at", pd.Timestamp), ("curve_id", int), ("yield_value", float)],
        designated_timestamp="observed_at",
        dedup_keys=["curve_id"],
        not_null_columns=["yield_value"],
    )

    create_sql = next(sql for sql in calls if sql.startswith("CREATE TABLE"))
    assert '"yield_value" DOUBLE PRECISION NOT NULL' in create_sql
```

- [ ] **Step 2: Run the NOT NULL test and verify it fails**

Run: `python -m pytest tests/test_timescalemanager_latest_snapshot.py::test_create_table_marks_non_key_value_column_not_null -q`

Expected: FAIL because `TimescaleManager.create_table()` does not accept `not_null_columns`.

- [ ] **Step 3: Extend the table-creation contract**

Add `not_null_columns: Sequence[str] = ()` to `TimescaleManager.create_table()`. Validate each name and apply `NOT NULL` to every designated-key or explicitly requested column. Existing callers that omit the argument retain the current schema behavior.

- [ ] **Step 4: Run the NOT NULL test and verify it passes**

Run: `python -m pytest tests/test_timescalemanager_latest_snapshot.py::test_create_table_marks_non_key_value_column_not_null -q`

Expected: PASS.

- [ ] **Step 5: Write SQL-shape tests for strict snapshots**

```python
def test_latest_snapshot_chooses_time_before_filtering_tenors(monkeypatch):
    manager = object.__new__(TimescaleManager)
    calls = {}
    monkeypatch.setattr(manager, "_ensure_environment", lambda: None)
    monkeypatch.setattr(manager, "_q", lambda name: f'"tseries"."{name}"')
    monkeypatch.setattr(manager, "_read_sql", lambda sql, params: calls.update(sql=sql, params=params) or pd.DataFrame())

    manager.read_latest_snapshot(
        "yield_curve_points",
        group_columns=["curve_id"],
        snapshot_filter_fields={"curve_id": [7, 8], "source": "provider_a"},
        point_filter_fields={"source": "provider_a", "tenor_code": ["1Y", "5Y"]},
        as_of=pd.Timestamp("2026-12-15 16:00"),
        timestamp_column="observed_at",
    )

    assert "MAX(" in calls["sql"]
    assert calls["sql"].index('latest_observation') < calls["sql"].rindex('"tenor_code" IN')
```

- [ ] **Step 6: Run the snapshot test and verify it fails**

Run: `python -m pytest tests/test_timescalemanager_latest_snapshot.py -q`

Expected: FAIL because `read_latest_snapshot` does not exist.

- [ ] **Step 7: Implement `read_latest_snapshot(...)`**

Use two independently parameterized filter stages: `snapshot_filter_fields` for the latest-time CTE and `point_filter_fields` for returned points. Apply `as_of` only in the CTE. Join on all `group_columns` and the timestamp. Validate every identifier through the existing helpers.

- [ ] **Step 8: Run the Timescale extension tests**

Run: `python -m pytest tests/test_timescalemanager_latest_snapshot.py -q`

Expected: PASS, with SQL proving the tenor filter is outside the latest-observation CTE.

- [ ] **Step 9: Commit the Timescale extensions**

```bash
git add trade_database_manager/core/timescale/timescalemanager.py tests/test_timescalemanager_latest_snapshot.py
git commit -m "feat: extend timescale table and snapshot reads" -m "Co-authored-by: Copilot App <223556219+Copilot@users.noreply.github.com>"
```

### Task 3: Metadata and Point Schema Initialization

**Files:**
- Create: `trade_database_manager/manager/yield_curve/yield_curve_timescale.py`
- Test: `tests/test_yield_curve_manager.py`

**Interfaces:**
- Consumes: `SqlManager`, `TimescaleManager`, and Task 1 domain contracts.
- Produces:
  - `YieldCurveManager.initialize() -> None`
  - `YieldCurveManager.create_curve(definition: YieldCurveDefinition) -> int`
  - `YieldCurveManager.upsert_curve(definition: YieldCurveDefinition) -> int`
  - `YieldCurveManager.list_curves(**filters) -> pd.DataFrame`
  - `YieldCurveManager.upsert_nodes(curve: int | str, nodes: pd.DataFrame) -> int`

- [ ] **Step 1: Write failing initialization and metadata tests**

Use mocked `SqlManager` and `TimescaleManager` instances injected by monkeypatching the module-level constructors before singleton access:

```python
def test_initialize_creates_exact_three_tables(yield_curve_manager, fake_sql, fake_timescale):
    yield_curve_manager.initialize()
    sql = "\n".join(fake_sql.executed_sql)
    assert "yield_curves" in sql
    assert "yield_curve_nodes" in sql
    fake_timescale.create_table.assert_called_once_with(
        table_name="yield_curve_points",
        columns=[
            ("observed_at", pd.Timestamp),
            ("curve_id", int),
            ("tenor_code", str),
            ("tenor_days", int),
            ("yield_value", float),
            ("source", str),
            ("quality", str),
            ("ingested_at", pd.Timestamp),
        ],
        designated_timestamp="observed_at",
        dedup_keys=["curve_id", "tenor_code", "source"],
        symbol_columns=["curve_id", "tenor_code", "source"],
        indexed_columns=["curve_id", "source"],
        not_null_columns=["yield_value", "ingested_at"],
    )


def test_upsert_curve_uses_definition_source_as_default(yield_curve_manager, fake_sql):
    curve_id = yield_curve_manager.create_curve(curve_definition())
    assert curve_id == 7
    assert fake_sql.last_curve_values["source"] == "provider_a"


def test_create_curve_does_not_replace_existing_code(yield_curve_manager):
    with pytest.raises(ValueError, match="already exists"):
        yield_curve_manager.create_curve(curve_definition())
```

- [ ] **Step 2: Run the metadata tests and verify they fail**

Run: `python -m pytest tests/test_yield_curve_manager.py -q`

Expected: FAIL because `YieldCurveManager` does not exist.

- [ ] **Step 3: Implement idempotent schema initialization**

Create `yield_curves` and `yield_curve_nodes` with parameterless `CREATE TABLE IF NOT EXISTS` DDL through `SqlManager.engine.begin()`. Use a PostgreSQL identity `curve_id`, a unique `code`, and a composite node primary key. Create the point hypertable through `TimescaleManager.create_table()` using the exact call pinned by the test, then create the curve/time and curve/tenor/time indexes through `TimescaleManager.ensure_index()`.

- [ ] **Step 4: Implement metadata CRUD and curve resolution**

Implement the exact public signatures. `create_curve()` performs a plain PostgreSQL insert and translates a unique-key conflict into `ValueError("<code> already exists")`. `upsert_curve()` uses SQLAlchemy `postgresql.insert(yield_curves)` with `ON CONFLICT (code) DO UPDATE` and `RETURNING yield_curves.curve_id`. Execute both through `SqlManager.engine.begin()` because `curve_id` is database-generated and `SqlManager.insert()` is index-name driven. Use ordinary `SqlManager.insert()` for `yield_curve_nodes`, whose composite primary key is supplied in the DataFrame index. Cache code-to-ID lookups in one dictionary; invalidate the cache after `create_curve()` or `upsert_curve()`. Resolve a sequence in one batched `SqlManager.read_data()` call.

- [ ] **Step 5: Run metadata and schema tests**

Run: `python -m pytest tests/test_yield_curve_manager.py -q`

Expected: PASS for schema calls, curve insert/upsert, source defaults, cache invalidation, and node writes.

- [ ] **Step 6: Commit schema and metadata support**

```bash
git add trade_database_manager/manager/yield_curve/yield_curve_timescale.py tests/test_yield_curve_manager.py
git commit -m "feat: add yield curve metadata schema" -m "Co-authored-by: Copilot App <223556219+Copilot@users.noreply.github.com>"
```

### Task 4: Point Upsert and Validation

**Files:**
- Modify: `trade_database_manager/manager/yield_curve/yield_curve_timescale.py`
- Test: `tests/test_yield_curve_manager.py`

**Interfaces:**
- Consumes: Task 1 `validate_curve_point_frame()` and Task 3 `YieldCurveManager` metadata/source resolution.
- Produces: `YieldCurveManager.upsert_points(curve: int | str, df: pd.DataFrame, *, source: str | None = None, unit: YieldUnit = YieldUnit.DECIMAL) -> int`

- [ ] **Step 1: Write failing upsert tests**

```python
def test_upsert_points_uses_definition_source_and_adds_ingestion_time(yield_curve_manager, fake_timescale):
    points = pd.DataFrame({
        "observed_at": [pd.Timestamp("2026-12-15 16:00")],
        "tenor_code": ["5Y"],
        "tenor_days": [1825],
        "yield_value": [0.0425],
    })

    assert yield_curve_manager.upsert_points("US_TREASURY_PAR", points) == 1
    inserted = fake_timescale.inserted["yield_curve_points"]
    assert inserted.loc[0, "source"] == "provider_a"
    assert inserted.loc[0, "curve_id"] == 7
    assert inserted.loc[0, "yield_value"] == 0.0425
    assert pd.isna(inserted.loc[0, "ingested_at"].tz)


def test_upsert_points_converts_explicit_percent_input(yield_curve_manager, fake_timescale):
    points = valid_points(yield_value=4.25)
    yield_curve_manager.upsert_points("US_TREASURY_PAR", points, unit=YieldUnit.PERCENT)
    assert fake_timescale.inserted["yield_curve_points"].loc[0, "yield_value"] == 0.0425


def test_upsert_points_rejects_ambiguous_decimal_input(yield_curve_manager):
    with pytest.raises(ValueError, match="decimal"):
        yield_curve_manager.upsert_points("US_TREASURY_PAR", valid_points(yield_value=4.25))
```

- [ ] **Step 2: Run the point tests and verify they fail**

Run: `python -m pytest tests/test_yield_curve_manager.py -q`

Expected: FAIL because `upsert_points` is not implemented.

- [ ] **Step 3: Implement point normalization and insertion**

Resolve the curve and default source once, validate the canonical point columns, normalize `observed_at` and `ingested_at` as local-naive wall-clock values, normalize `yield_value` with the explicit `YieldUnit`, preserve optional `tenor_days` and `quality`, and call:

```python
self._timescale.insert(
    "yield_curve_points",
    normalized,
    designated_timestamp="observed_at",
    symbol_columns=["curve_id", "tenor_code", "source"],
)
```

The conversion happens only through `normalize_yield_values()`: explicit `PERCENT` input is divided by 100, while default `DECIMAL` input is stored unchanged and values above `1` are rejected.

- [ ] **Step 4: Run the point tests**

Run: `python -m pytest tests/test_yield_curve_manager.py -q`

Expected: PASS, including decimal storage, explicit percent conversion, idempotent-key arguments, source fallback, local-naive ingestion time, and malformed input failures.

- [ ] **Step 5: Commit point writes**

```bash
git add trade_database_manager/manager/yield_curve/yield_curve_timescale.py tests/test_yield_curve_manager.py
git commit -m "feat: add yield curve point upserts" -m "Co-authored-by: Copilot App <223556219+Copilot@users.noreply.github.com>"
```

### Task 5: Source-Aware Range and Latest Reads

**Files:**
- Modify: `trade_database_manager/manager/yield_curve/yield_curve_timescale.py`
- Test: `tests/test_yield_curve_manager.py`

**Interfaces:**
- Consumes: Task 3 curve resolution, Task 2 `read_latest_snapshot()`, and `TimescaleManager.read_range_data()`.
- Produces:
  - `YieldCurveManager.read_range(curves, *, start_time=None, end_time=None, tenors=None, source=None, timezone=None) -> pd.DataFrame`
  - `YieldCurveManager.read_latest(curves, *, tenors=None, source=None, as_of=None, snapshot_mode=Literal["strict"], timezone=None) -> pd.DataFrame`

- [ ] **Step 1: Write failing source and snapshot tests**

```python
def test_read_range_uses_curve_definition_source(yield_curve_manager, fake_timescale):
    yield_curve_manager.read_range("US_TREASURY_PAR")
    assert fake_timescale.range_filter_fields == {"curve_id": [7], "source": "provider_a"}


def test_read_range_rejects_mixed_default_sources(yield_curve_manager):
    with pytest.raises(ValueError, match="single source"):
        yield_curve_manager.read_range(["US_TREASURY_PAR", "CN_TREASURY_PAR"])


def test_read_latest_passes_tenor_filter_as_point_filter(yield_curve_manager, fake_timescale):
    yield_curve_manager.read_latest("US_TREASURY_PAR", tenors=["1Y", "5Y"])
    call = fake_timescale.latest_snapshot_call
    assert call["snapshot_filter_fields"] == {"curve_id": [7], "source": "provider_a"}
    assert call["point_filter_fields"] == {"source": "provider_a", "tenor_code": ["1Y", "5Y"]}


def test_read_latest_rejects_non_strict_snapshot_mode(yield_curve_manager):
    with pytest.raises(ValueError, match="strict"):
        yield_curve_manager.read_latest("US_TREASURY_PAR", snapshot_mode="independent-latest")


def test_read_range_preserves_local_naive_time_by_default(yield_curve_manager, fake_timescale):
    result = yield_curve_manager.read_range("US_TREASURY_PAR")
    assert result.index.get_level_values("observed_at").tz is None
```

- [ ] **Step 2: Run the read tests and verify they fail**

Run: `python -m pytest tests/test_yield_curve_manager.py -q`

Expected: FAIL because `read_range()` or `read_latest()` is not implemented.

- [ ] **Step 3: Implement curve/source resolution**

When `source` is omitted, load all selected curve definitions and require exactly one unique default source. If multiple curves have different defaults, raise `ValueError` directing the caller to pass an explicit source. Preserve the caller's selection as source even when it differs from a definition.

- [ ] **Step 4: Implement range and strict-latest result shaping**

Call the exact Task 2/Timescale interfaces, convert `observed_at` to Pandas datetime, join `curve_id` to `code`, and return a MultiIndex ordered as `observed_at`, `curve_code`, `tenor_code`. Leave timestamps local-naive by default. Only when `timezone` is explicitly provided, localize each curve's stored wall-clock value with the definition timezone and convert it to the requested timezone for display. Keep point columns in the value portion.

- [ ] **Step 5: Run the read tests**

Run: `python -m pytest tests/test_yield_curve_manager.py -q`

Expected: PASS, including source fallback, mixed-source rejection, strict-snapshot filter placement, and indexed output.

- [ ] **Step 6: Commit read behavior**

```bash
git add trade_database_manager/manager/yield_curve/yield_curve_timescale.py tests/test_yield_curve_manager.py
git commit -m "feat: add yield curve query APIs" -m "Co-authored-by: Copilot App <223556219+Copilot@users.noreply.github.com>"
```

### Task 6: Public Export and Data-Organization Documentation

**Files:**
- Modify: `trade_database_manager/manager/yield_curve/__init__.py`
- Modify: `trade_database_manager/manager/__init__.py`
- Create: `docs/data_organization/yield_curves.md`
- Create: `tests/test_yield_curve_timescale_integration.py`
- Test: `tests/test_yield_curve_manager.py`

**Interfaces:**
- Consumes: completed `YieldCurveManager` and domain contracts.
- Produces: `from trade_database_manager.manager import YieldCurveManager` and user-facing usage examples.

- [ ] **Step 1: Add a failing public import test**

```python
def test_yield_curve_manager_is_exported_from_public_package():
    from trade_database_manager.manager import YieldCurveManager

    assert YieldCurveManager.__name__ == "YieldCurveManager"
```

- [ ] **Step 2: Run the export test and verify it fails**

Run: `python -m pytest tests/test_yield_curve_manager.py::test_yield_curve_manager_is_exported_from_public_package -q`

Expected: FAIL because the package does not export `YieldCurveManager`.

- [ ] **Step 3: Add package exports**

Export `YieldCurveManager` from `manager/yield_curve/__init__.py` and `manager/__init__.py` in the same style as `KLineManager`.

- [ ] **Step 4: Write the data-organization guide**

Document the three tables, decimal storage convention (`0.0425` for 4.25%), local wall-clock timestamps, curve-code examples, source fallback rule, correction replacement behavior, strict-snapshot behavior, and one read/upsert example for a US Treasury curve and one example for a AAA corporate curve.

- [ ] **Step 5: Add an opt-in database integration test**

Create one test guarded by `TRADEDB_YIELD_CURVE_TEST_URL`. It must reject the URL if it equals the normal configured database URL, run all setup and cleanup inside a dedicated disposable database/schema, and skip without an explicit disposable test URL. The test creates a uniquely coded government curve, upserts one point, republishes a corrected value for the same key, verifies one row, and reads `read_latest()`. It must never run against or remove rows from existing database content.

- [ ] **Step 6: Run the focused suite and lint**

Run: `python -m pytest tests/test_yield_curve_manager.py tests/test_timescalemanager_latest_snapshot.py -q`

Expected: PASS.

Run: `python -m ruff check trade_database_manager/manager/yield_curve trade_database_manager/core/timescale/timescalemanager.py`

Expected: no lint errors.

- [ ] **Step 7: Commit exports and documentation**

```bash
git add trade_database_manager/manager tests/test_yield_curve_manager.py tests/test_yield_curve_timescale_integration.py docs/data_organization/yield_curves.md
git commit -m "docs: expose yield curve manager" -m "Co-authored-by: Copilot App <223556219+Copilot@users.noreply.github.com>"
```

### Task 7: End-to-End Regression Verification

**Files:**
- Modify: no files unless verification exposes a defect
- Test: complete focused test suite from Tasks 1-6

**Interfaces:**
- Consumes: all completed yield-curve tasks.
- Produces: evidence that the subsystem satisfies the approved spec without regressing Timescale behavior.

- [ ] **Step 1: Run all repository tests**

Run: `python -m pytest -q`

Expected: PASS.

- [ ] **Step 2: Run package compilation and lint**

Run: `python -m compileall -q trade_database_manager`

Expected: exit code 0.

Run: `python -m ruff check trade_database_manager`

Expected: no lint errors.

- [ ] **Step 3: Review the final diff against the spec**

Check each requirement in `docs/superpowers/specs/2026-12-15-yield-curve-storage-design.md`, confirm no unrelated files changed, and record any unperformed database integration test as an explicit limitation.

- [ ] **Step 4: Commit any verification-driven fixes**

If no defect was found, do not create an empty commit. Otherwise stage only the defect fix and its test:

```bash
git add <changed-files>
git commit -m "fix: close yield curve verification gap" -m "Co-authored-by: Copilot App <223556219+Copilot@users.noreply.github.com>"
```
