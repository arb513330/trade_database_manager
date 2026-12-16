# Yield-curve final fix report

## Changes

- Isolated integration tests in a newly created, short UUID schema; cleanup
  checks the schema's PostgreSQL OID and refuses to drop a replacement. A
  separate disposable database with TimescaleDB already installed is required;
  the normal database name and connection-target overrides are rejected.
- Reject missing required text and tenor keys. Preserve decimal units and
  local wall-clock timestamps; reject observations in a different timezone and
  reject timezone-aware read bounds.
- Make empty tenor filters match nothing, keep the last duplicate point in a
  batch, accept quality enums, and include all point metadata in reads.
- Correct the corporate curve example and document the tightened semantics.

## Verification

Using `F:\Applications\miniconda3\envs\vnpy13\python.exe`:

- `-m pytest tests\test_yield_curve_manager.py tests\test_timescalemanager_latest_snapshot.py tests\test_yield_curve_timescale_integration.py -q`:
  **116 passed, 1 skipped in 0.93s**.
- `-m ruff check trade_database_manager`: **All checks passed!**
- `-m compileall -q trade_database_manager`: **exit 0**.
- `git diff --check`: **exit 0**.

## Caveats

- The disposable integration URL was explicitly unset for verification; the
  real PostgreSQL/TimescaleDB integration test was skipped and no database
  was contacted. Running it requires an explicitly supplied disposable
  database, a preinstalled TimescaleDB extension, and access to its public
  functions.
- The pre-existing unstaged change to `task-2-report.md` was left untouched.
