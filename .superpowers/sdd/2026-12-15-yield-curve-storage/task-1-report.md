# Task 1: Yield-Curve Domain Contracts

## Implemented
- Added `trade_database_manager/manager/yield_curve/typedefs.py` with frozen domain dataclasses and constrained string enums.
- Added canonical point-frame, local-naive timestamp, and decimal-rate normalization helpers.
- Added package exports in `trade_database_manager/manager/yield_curve/__init__.py`.
- Expanded `tests/test_yield_curve_manager.py` to cover public contracts, node normalization, local timestamps, and quality labels.

## Files
- `trade_database_manager/manager/yield_curve/__init__.py`
- `trade_database_manager/manager/yield_curve/typedefs.py`
- `tests/test_yield_curve_manager.py`
- `.superpowers/sdd/2026-12-15-yield-curve-storage/task-1-report.md`

## RED/GREEN Evidence
- RED: the focused test command initially could not start because pytest/pandas were absent from the system Python; after provisioning Python 3.12 and dependencies, the implementation was added.
- GREEN: `python -m pytest tests/test_yield_curve_manager.py -q` passed all 6 focused tests.
- Full-suite attempt: 13 tests passed and 2 failed in existing `test_sqlmanager_insert_chunking.py` because `SqlManager._estimate_insert_chunk_size` is absent. A separate normal full-suite collection also exposed an environment-specific hard-coded `build/lib` test path shadowing this worktree's package.

## Self-review
- The implemented names/signatures match Task 1: all four enums/types, both dataclasses, and both normalization functions plus frame validation are public from the yield-curve package.
- Decimal invariant is enforced for decimal values and percent conversion; timezone-aware timestamps lose zone metadata with wall-clock values unchanged.
- Country/currency lengths, required definition fields, enum normalization, node tenor normalization, required frame columns, and null key/value checks are covered.
- Changes remain scoped to Task 1 and do not modify the specification or plan.

## Concerns
- The repository's full suite has 2 unrelated baseline failures for missing SQL chunk-estimation APIs.
- The hard-coded build-library path in `tests/test_sqlmanager_batching.py` may shadow this worktree during collection in this environment.
