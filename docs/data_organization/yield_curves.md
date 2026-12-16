# DATA ORGANIZATION - YIELD CURVES

Yield-curve storage uses three tables:

- `yield_curves`: curve metadata (`code`, country/currency, type, source, timezone, lifecycle fields).
- `yield_curve_nodes`: tenor catalog per curve (`curve_id`, `tenor_code`, ordering/day or month tenor dimensions).
- `tseries.yield_curve_points` (schema name configurable): time-series points keyed by
  `(observed_at, curve_id, tenor_code, source)`.

## Conventions

- **Yield value unit**: callers provide the correct decimal value and the
  manager stores it unchanged, e.g. **4.25% is supplied and stored as `0.0425`**.
- **Timestamp semantics**: `observed_at` and `ingested_at` are local wall-clock
  `TIMESTAMP WITHOUT TIME ZONE` values (naive timestamps). A timezone-aware
  observation is accepted only when its named timezone exactly matches the
  curve definition; the timezone is removed without converting the clock time.
  Range bounds and `as_of` must be timezone-naive local times.
- **Source fallback**: if `upsert_points(..., source=None)`, the manager uses the
  curve definition's `source`. If an explicit source is provided, it overrides the
  default for that write.
- **Correction behavior**: republishing the same key
  `(observed_at, curve_id, tenor_code, source)` replaces prior values via upsert.
  Within one batch, the last point with a given normalized key wins.
- **Strict snapshots**: `read_latest(..., snapshot_mode="strict")` returns points from
  one latest `observed_at` per curve (and filters tenors after selecting that timestamp).
  Omit `tenors` to include all tenors; an empty sequence matches none. Reads
  include `tenor_days` and `ingested_at` alongside the other point metadata.

## Example 1: US Treasury par curve

```python
import pandas as pd

from trade_database_manager.manager import YieldCurveManager
from trade_database_manager.manager.yield_curve import CurveType, IssuerType, YieldCurveDefinition

manager = YieldCurveManager()
manager.initialize()

manager.upsert_curve(
    YieldCurveDefinition(
        code="US_TREASURY_PAR",
        name="US Treasury Par",
        country_code="US",
        issuer_type=IssuerType.SOVEREIGN,
        currency="USD",
        curve_type=CurveType.PAR,
        source="UST_OFR",
        timezone="America/New_York",
    )
)

manager.upsert_points(
    "US_TREASURY_PAR",
    pd.DataFrame(
        [
            {"observed_at": "2026-12-15 16:00:00", "tenor_code": "2Y", "yield_value": 0.0412},
            {"observed_at": "2026-12-15 16:00:00", "tenor_code": "10Y", "yield_value": 0.0425},
        ]
    ),
)

latest = manager.read_latest("US_TREASURY_PAR")
```

In storage, `yield_value` for 10Y is `0.0425`.

## Example 2: AAA corporate curve with explicit source override

```python
import pandas as pd

from trade_database_manager.manager import YieldCurveManager
from trade_database_manager.manager.yield_curve import CurveType, IssuerType, YieldCurveDefinition

manager = YieldCurveManager()

manager.upsert_curve(
    YieldCurveDefinition(
        code="CN_AAA_CORP_SPOT",
        name="CN AAA Corporate Spot",
        country_code="CN",
        issuer_type=IssuerType.CORPORATE,
        credit_rating="AAA",
        currency="CNY",
        curve_type=CurveType.ZERO,
        source="CREDITCHINA",
        timezone="Asia/Shanghai",
    )
)

manager.upsert_points(
    "CN_AAA_CORP_SPOT",
    pd.DataFrame(
        [{"observed_at": "2026-12-15 15:30:00", "tenor_code": "5Y", "yield_value": 0.0288}]
    ),
    source="CNBOND",
)

curve_slice = manager.read_range("CN_AAA_CORP_SPOT", tenors=["5Y"], source="CNBOND")
```
