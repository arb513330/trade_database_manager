import pandas as pd
import pytest

from trade_database_manager.manager.yield_curve.typedefs import (
    CurveType,
    IssuerType,
    ObservationQuality,
    YieldCurveNode,
    YieldCurveDefinition,
    YieldUnit,
    normalize_local_naive,
    normalize_yield_values,
    validate_curve_point_frame,
)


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
        validate_curve_point_frame(
            pd.DataFrame(
                {
                    "observed_at": [pd.Timestamp("2026-12-15")],
                    "yield_value": [0.0425],
                }
            )
        )


def test_yield_curve_node_normalizes_tenor_code():
    node = YieldCurveNode(node_order=0, tenor_code=" 1y ")
    assert node.tenor_code == "1Y"


def test_normalize_local_naive_preserves_wall_clock_time():
    aware = pd.Timestamp("2026-12-15 09:30:00", tz="America/New_York")
    assert normalize_local_naive(aware).tzinfo is None
    assert str(normalize_local_naive(aware)) == "2026-12-15 09:30:00"


def test_observation_quality_is_constrained_label():
    assert ObservationQuality.ACTUAL.value == "ACTUAL"
