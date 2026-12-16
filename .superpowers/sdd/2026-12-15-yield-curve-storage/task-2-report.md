# Task 2 Report

## RED
- Initial NOT NULL test could not collect in the first project virtualenv because it lacked project dependencies.
- The Timescale test suite initially used an environment with incomplete package resolution; the local modules were then preloaded for valid execution.
- Before implementation, the snapshot test could not pass because `read_latest_snapshot` was absent.

## GREEN
- `tests/test_timescalemanager_latest_snapshot.py`: 2 passed.
- Full suite: 15 passed, 2 failed.
- The two full-suite failures are existing SQL batching tests expecting `_estimate_insert_chunk_size`, which is absent from `SqlManager`; they are unrelated to the Timescale changes.

## Changes
- Added optional `not_null_columns` table-creation support.
- Added strict `read_latest_snapshot` with separate snapshot and point filter parameter stages.
- Added focused snapshot SQL-shape and NOT NULL tests.

## Fix Round 1

### Changes
- Replaced cross-stage placeholder renaming in `read_latest_snapshot` with separate `s` and `q` parameter namespaces.
- Removed `str.replace` rewriting of generated filter tokens.
- Added a regression test with 12 snapshot values and 12 point values, covering double-digit placeholder indexes and asserting SQL tokens and parameter values are unique and correct.

### Command
```text
python -m pytest tests/test_timescalemanager_latest_snapshot.py -q
```

### Exact output
```text
F:\Applications\inkscape\bin\python.exe: No module named pytest
```
