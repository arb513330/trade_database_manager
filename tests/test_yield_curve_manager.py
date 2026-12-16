import pandas as pd
import pytest
import numpy as np
from sqlalchemy.exc import IntegrityError
from zoneinfo import ZoneInfo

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
from trade_database_manager.manager.yield_curve.yield_curve_timescale import YieldCurveManager


def test_yield_curve_manager_is_exported_from_public_package():
    from trade_database_manager.manager import YieldCurveManager as PublicYieldCurveManager

    assert PublicYieldCurveManager.__name__ == "YieldCurveManager"


class _FakeResult:
    def __init__(self, value):
        self._value = value

    def scalar_one(self):
        return self._value


class _FakeConnection:
    def __init__(self, fake_sql):
        self._fake_sql = fake_sql
        self.raise_integrity_error = False
        self.integrity_error_message = "duplicate key value violates unique constraint \"yield_curves_code_key\""
        self.returning_curve_id = 7

    def execute(self, statement, params=None):
        self._fake_sql.executed_statements.append((statement, params))
        if params and "source" in params:
            self._fake_sql.last_curve_values = params
        if self.raise_integrity_error:
            raise IntegrityError("insert", params, orig=Exception(self.integrity_error_message))
        return _FakeResult(self.returning_curve_id)


class _FakeBegin:
    def __init__(self, connection):
        self._connection = connection

    def __enter__(self):
        return self._connection

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False


class _FakeEngine:
    def __init__(self, fake_sql):
        self._connection = _FakeConnection(fake_sql)

    def begin(self):
        return _FakeBegin(self._connection)


class _FakeSqlManager:
    def __init__(self):
        self.executed_statements = []
        self.last_curve_values = {}
        self.insert_calls = []
        self.read_data_calls = []
        self.read_data_return = pd.DataFrame()
        self.engine = _FakeEngine(self)

    def insert(self, table_name, df, upsert=True, **kwargs):
        self.insert_calls.append({"table_name": table_name, "df": df.copy(), "upsert": upsert, "kwargs": kwargs})
        return len(df)

    def read_data(self, table_name, query_fields="*", filter_fields=None, unique=False):
        self.read_data_calls.append(
            {
                "table_name": table_name,
                "query_fields": query_fields,
                "filter_fields": filter_fields,
                "unique": unique,
            }
        )
        return self.read_data_return.copy()


class _FakeTimescaleManager:
    def __init__(self):
        from unittest.mock import MagicMock

        self.create_table = MagicMock()
        self.ensure_index = MagicMock()
        self.inserted = {}
        self.last_insert_kwargs = {}
        self.insert_calls = []
        self.range_filter_fields = None
        self.range_query_fields = None
        self.range_bounds = None
        self.latest_snapshot_call = None
        self.read_range_return = pd.DataFrame(
            [{"observed_at": pd.Timestamp("2026-12-15 16:00"), "curve_id": 7, "tenor_code": "5Y", "yield_value": 0.0425}]
        )
        self.read_latest_return = pd.DataFrame(
            [{"observed_at": pd.Timestamp("2026-12-15 16:00"), "curve_id": 7, "tenor_code": "5Y", "yield_value": 0.0425}]
        )

    def insert(self, table_name, df, **kwargs):
        self.insert_calls.append({"table_name": table_name, "df": df.copy(), "kwargs": dict(kwargs)})
        self.inserted[table_name] = df.copy()
        self.last_insert_kwargs[table_name] = kwargs
        return len(df)

    def read_range_data(
        self,
        table_name,
        query_fields="*",
        start_time=None,
        end_time=None,
        time_column=None,
        filter_fields=None,
        sample_by=None,
        timezone=None,
    ):
        self.range_filter_fields = filter_fields
        self.range_query_fields = query_fields
        self.range_bounds = (start_time, end_time)
        return self.read_range_return.copy()

    def read_latest_snapshot(
        self,
        table_name,
        group_columns,
        query_fields="*",
        snapshot_filter_fields=None,
        point_filter_fields=None,
        as_of=None,
        timestamp_column="timestamp",
        timezone=None,
    ):
        self.latest_snapshot_call = {
            "table_name": table_name,
            "group_columns": group_columns,
            "query_fields": query_fields,
            "snapshot_filter_fields": snapshot_filter_fields,
            "point_filter_fields": point_filter_fields,
            "as_of": as_of,
            "timestamp_column": timestamp_column,
            "timezone": timezone,
        }
        return self.read_latest_return.copy()


@pytest.fixture
def curve_definition():
    return YieldCurveDefinition(
        code="US_TREASURY_PAR",
        name="US Treasury Par",
        country_code="US",
        issuer_type=IssuerType.SOVEREIGN,
        currency="USD",
        curve_type=CurveType.PAR,
        source="provider_a",
        timezone="America/New_York",
    )


@pytest.fixture
def yield_curve_manager(monkeypatch):
    fake_sql = _FakeSqlManager()
    fake_timescale = _FakeTimescaleManager()
    YieldCurveManager._instance = None
    monkeypatch.setattr("trade_database_manager.manager.yield_curve.yield_curve_timescale.SqlManager", lambda: fake_sql)
    monkeypatch.setattr(
        "trade_database_manager.manager.yield_curve.yield_curve_timescale.TimescaleManager",
        lambda: fake_timescale,
    )
    manager = YieldCurveManager()
    return manager, fake_sql, fake_timescale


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


@pytest.mark.parametrize("field", ["code", "name", "country_code", "currency", "source", "timezone"])
@pytest.mark.parametrize("value", [None, pd.NA, np.nan, "", "  "])
def test_curve_definition_rejects_missing_required_text(curve_definition, field, value):
    with pytest.raises(ValueError, match=field):
        YieldCurveDefinition(**{**curve_definition.__dict__, field: value})


@pytest.mark.parametrize("value", [None, pd.NA, np.nan, "", "  "])
def test_curve_node_rejects_missing_tenor(value):
    with pytest.raises(ValueError, match="tenor_code"):
        YieldCurveNode(node_order=0, tenor_code=value)


def test_normalize_yield_values_uses_decimal_storage():
    values = pd.Series([4.25, 3.5])
    assert normalize_yield_values(values, YieldUnit.PERCENT).tolist() == [0.0425, 0.035]
    with pytest.raises(ValueError, match="decimal"):
        normalize_yield_values(values, YieldUnit.DECIMAL)


def test_yield_value_unit_limits_apply_symmetrically():
    assert normalize_yield_values([-1, 1], YieldUnit.DECIMAL).tolist() == [-1, 1]
    assert normalize_yield_values([-100, 100], YieldUnit.PERCENT).tolist() == [-1, 1]
    for value in [-1.01, 1.01]:
        with pytest.raises(ValueError, match="decimal"):
            normalize_yield_values([value], YieldUnit.DECIMAL)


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


def test_initialize_creates_exact_three_tables(yield_curve_manager):
    manager, fake_sql, fake_timescale = yield_curve_manager

    manager.initialize()

    ddl_sql = "\n".join(str(statement) for statement, _ in fake_sql.executed_statements)
    assert "yield_curves" in ddl_sql
    assert "yield_curve_nodes" in ddl_sql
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


def test_upsert_curve_uses_definition_source_as_default(yield_curve_manager, curve_definition):
    manager, fake_sql, _ = yield_curve_manager

    curve_id = manager.create_curve(curve_definition)

    assert curve_id == 7
    assert fake_sql.last_curve_values["source"] == "provider_a"


def test_create_curve_does_not_replace_existing_code(yield_curve_manager, curve_definition):
    manager, fake_sql, _ = yield_curve_manager
    fake_sql.engine._connection.raise_integrity_error = True

    with pytest.raises(ValueError, match="already exists"):
        manager.create_curve(curve_definition)


def test_upsert_curve_invalidates_curve_code_cache(yield_curve_manager, curve_definition):
    manager, fake_sql, _ = yield_curve_manager
    fake_sql.read_data_return = pd.DataFrame([{"curve_id": 7, "code": "US_TREASURY_PAR"}])

    assert manager._resolve_curve_id("US_TREASURY_PAR") == 7
    assert len(fake_sql.read_data_calls) == 1

    updated = YieldCurveDefinition(
        **{
            **curve_definition.__dict__,
            "name": "US Treasury Par Updated",
        }
    )
    manager.upsert_curve(updated)
    fake_sql.read_data_return = pd.DataFrame([{"curve_id": 8, "code": "US_TREASURY_PAR"}])

    assert manager._resolve_curve_id("US_TREASURY_PAR") == 8
    assert len(fake_sql.read_data_calls) == 2


def test_upsert_nodes_resolves_curve_code(yield_curve_manager):
    manager, fake_sql, _ = yield_curve_manager
    fake_sql.read_data_return = pd.DataFrame([{"curve_id": 7, "code": "US_TREASURY_PAR"}])
    nodes = pd.DataFrame(
        [{"node_order": 0, "tenor_days": 365}, {"node_order": 1, "tenor_days": 730}],
        index=pd.Index(["1Y", "2Y"], name="tenor_code"),
    )

    inserted = manager.upsert_nodes("US_TREASURY_PAR", nodes)

    assert inserted == 2
    assert len(fake_sql.read_data_calls) == 1
    assert fake_sql.read_data_calls[0]["filter_fields"] == {"code": ["US_TREASURY_PAR"]}


def valid_points(**overrides):
    base = {
        "observed_at": pd.Timestamp("2026-12-15 16:00"),
        "tenor_code": "5Y",
        "tenor_days": 1825,
        "yield_value": 0.0425,
    }
    base.update(overrides)
    return pd.DataFrame([base])


def test_upsert_points_uses_definition_source_and_adds_ingestion_time(yield_curve_manager):
    manager, fake_sql, fake_timescale = yield_curve_manager
    fake_sql.read_data_return = pd.DataFrame([{"curve_id": 7, "code": "US_TREASURY_PAR", "source": "provider_a"}])
    points = valid_points()

    assert manager.upsert_points("US_TREASURY_PAR", points) == 1
    inserted = fake_timescale.inserted["yield_curve_points"]
    assert inserted.loc[0, "source"] == "provider_a"
    assert inserted.loc[0, "curve_id"] == 7
    assert inserted.loc[0, "yield_value"] == 0.0425
    assert pd.isna(inserted.loc[0, "ingested_at"].tz)
    assert fake_timescale.last_insert_kwargs["yield_curve_points"] == {
        "designated_timestamp": "observed_at",
        "symbol_columns": ["curve_id", "tenor_code", "source"],
    }


def test_upsert_points_converts_explicit_percent_input(yield_curve_manager):
    manager, fake_sql, fake_timescale = yield_curve_manager
    fake_sql.read_data_return = pd.DataFrame([{"curve_id": 7, "code": "US_TREASURY_PAR", "source": "provider_a"}])

    manager.upsert_points("US_TREASURY_PAR", valid_points(yield_value=4.25), unit=YieldUnit.PERCENT)

    assert fake_timescale.inserted["yield_curve_points"].loc[0, "yield_value"] == 0.0425


def test_upsert_points_rejects_ambiguous_decimal_input(yield_curve_manager):
    manager, fake_sql, _ = yield_curve_manager
    fake_sql.read_data_return = pd.DataFrame([{"curve_id": 7, "code": "US_TREASURY_PAR", "source": "provider_a"}])

    with pytest.raises(ValueError, match="decimal"):
        manager.upsert_points("US_TREASURY_PAR", valid_points(yield_value=4.25))


def test_upsert_points_accepts_explicit_source_override(yield_curve_manager):
    manager, fake_sql, fake_timescale = yield_curve_manager
    fake_sql.read_data_return = pd.DataFrame([{"curve_id": 7, "code": "US_TREASURY_PAR", "source": "provider_a"}])

    manager.upsert_points("US_TREASURY_PAR", valid_points(), source="provider_override")

    assert fake_timescale.inserted["yield_curve_points"].loc[0, "source"] == "provider_override"


@pytest.mark.parametrize("bad_source", [pd.NA, np.nan])
def test_upsert_points_rejects_missing_source_override_values(yield_curve_manager, bad_source):
    manager, fake_sql, _ = yield_curve_manager
    fake_sql.read_data_return = pd.DataFrame([{"curve_id": 7, "code": "US_TREASURY_PAR", "source": "provider_a"}])

    with pytest.raises(ValueError, match="source is required"):
        manager.upsert_points("US_TREASURY_PAR", valid_points(), source=bad_source)


@pytest.mark.parametrize("bad_source", [pd.NA, np.nan])
def test_upsert_points_rejects_missing_definition_source_values(yield_curve_manager, bad_source):
    manager, fake_sql, _ = yield_curve_manager
    fake_sql.read_data_return = pd.DataFrame([{"curve_id": 7, "code": "US_TREASURY_PAR", "source": bad_source}])

    with pytest.raises(ValueError, match="source is required"):
        manager.upsert_points("US_TREASURY_PAR", valid_points())


def test_upsert_points_converts_same_zone_observed_at_to_local_naive(yield_curve_manager):
    manager, fake_sql, fake_timescale = yield_curve_manager
    fake_sql.read_data_return = _curve_records_with_source()

    manager.upsert_points("US_TREASURY_PAR", valid_points(observed_at=pd.Timestamp("2026-12-15 16:00:00", tz="America/New_York")))

    observed_at = fake_timescale.inserted["yield_curve_points"].loc[0, "observed_at"]
    assert observed_at.tzinfo is None
    assert str(observed_at) == "2026-12-15 16:00:00"


@pytest.mark.parametrize("observed_at", [
    pd.Timestamp("2026-12-15 16:00:00", tz="Asia/Shanghai"),
    pd.Timestamp("2026-12-15 16:00:00", tz="America/Toronto"),
    "2026-12-15T16:00:00+00:00",
])
def test_upsert_points_rejects_other_zone_observations(yield_curve_manager, observed_at):
    manager, fake_sql, fake_timescale = yield_curve_manager
    fake_sql.read_data_return = _curve_records_with_source()
    with pytest.raises(ValueError, match="timezone"):
        manager.upsert_points("US_TREASURY_PAR", valid_points(observed_at=observed_at))
    assert not fake_timescale.insert_calls


def test_upsert_points_accepts_mixed_same_zone_and_naive_observations(yield_curve_manager):
    manager, fake_sql, fake_timescale = yield_curve_manager
    fake_sql.read_data_return = _curve_records_with_source()
    points = pd.DataFrame([
        {"observed_at": pd.Timestamp("2026-07-15 16:00", tz=ZoneInfo("America/New_York")),
         "tenor_code": "1Y", "yield_value": 0.03},
        {"observed_at": "2026-12-15 16:00", "tenor_code": "5Y", "yield_value": 0.04},
    ])
    manager.upsert_points("US_TREASURY_PAR", points)
    observed = fake_timescale.inserted["yield_curve_points"]["observed_at"]
    assert observed.tolist() == [pd.Timestamp("2026-07-15 16:00"), pd.Timestamp("2026-12-15 16:00")]
    assert observed.dt.tz is None


def test_upsert_points_requires_zone_metadata_for_aware_observations(yield_curve_manager):
    manager, fake_sql, fake_timescale = yield_curve_manager
    fake_sql.read_data_return = pd.DataFrame([{"curve_id": 7, "code": "US_TREASURY_PAR", "source": "provider_a"}])
    with pytest.raises(ValueError, match="timezone"):
        manager.upsert_points("US_TREASURY_PAR", valid_points(observed_at=pd.Timestamp("2026-12-15", tz="UTC")))
    assert not fake_timescale.insert_calls


@pytest.mark.parametrize("value", [None, pd.NA, np.nan, "", "  "])
def test_upsert_nodes_rejects_missing_tenor(yield_curve_manager, value):
    manager, fake_sql, _ = yield_curve_manager
    fake_sql.read_data_return = _curve_records_with_source()
    with pytest.raises(ValueError, match="tenor_code"):
        manager.upsert_nodes("US_TREASURY_PAR", pd.DataFrame([{"node_order": 0, "tenor_code": value}]))
    assert not fake_sql.insert_calls


@pytest.mark.parametrize("value", [None, pd.NA, np.nan, "", "  "])
def test_upsert_points_rejects_missing_tenor(yield_curve_manager, value):
    manager, fake_sql, fake_timescale = yield_curve_manager
    fake_sql.read_data_return = _curve_records_with_source()
    with pytest.raises(ValueError, match="tenor_code"):
        manager.upsert_points("US_TREASURY_PAR", valid_points(tenor_code=value))
    assert not fake_timescale.insert_calls


def test_upsert_points_deduplicates_normalized_keys_keeping_last(yield_curve_manager):
    manager, fake_sql, fake_timescale = yield_curve_manager
    fake_sql.read_data_return = _curve_records_with_source()
    points = pd.DataFrame([
        {"observed_at": "2026-12-15 16:00", "tenor_code": " 5y", "yield_value": 0.0425, "tenor_days": 1800},
        {"observed_at": "2026-12-15 16:00:00", "tenor_code": "1Y", "yield_value": 0.03, "tenor_days": 365},
        {"observed_at": pd.Timestamp("2026-12-15 16:00"), "tenor_code": "5Y", "yield_value": 0.041, "tenor_days": 1825},
    ])
    assert manager.upsert_points("US_TREASURY_PAR", points) == 2
    inserted = fake_timescale.inserted["yield_curve_points"].set_index("tenor_code")
    assert inserted.loc["5Y", "yield_value"] == 0.041
    assert inserted.loc["5Y", "tenor_days"] == 1825
    assert inserted.loc["1Y", "yield_value"] == 0.03


def test_upsert_points_accepts_quality_enum_in_object_column(yield_curve_manager):
    manager, fake_sql, fake_timescale = yield_curve_manager
    fake_sql.read_data_return = _curve_records_with_source()
    points = pd.concat([valid_points(), valid_points(tenor_code="1Y"), valid_points(tenor_code="2Y")], ignore_index=True)
    points["quality"] = pd.Series([ObservationQuality.ACTUAL, " estimated ", None], dtype=object)
    assert isinstance(points.loc[0, "quality"], ObservationQuality)
    manager.upsert_points("US_TREASURY_PAR", points)
    quality = fake_timescale.inserted["yield_curve_points"]["quality"].tolist()
    assert quality[:2] == ["ACTUAL", "ESTIMATED"]
    assert pd.isna(quality[2])


def test_upsert_points_repeated_same_key_writes_keep_upsert_contract(yield_curve_manager):
    manager, fake_sql, fake_timescale = yield_curve_manager
    fake_sql.read_data_return = pd.DataFrame([{"curve_id": 7, "code": "US_TREASURY_PAR", "source": "provider_a"}])

    manager.upsert_points("US_TREASURY_PAR", valid_points(yield_value=0.0425))
    manager.upsert_points("US_TREASURY_PAR", valid_points(yield_value=0.0410))

    assert len(fake_timescale.insert_calls) == 2
    first = fake_timescale.insert_calls[0]
    second = fake_timescale.insert_calls[1]
    assert first["kwargs"] == {"designated_timestamp": "observed_at", "symbol_columns": ["curve_id", "tenor_code", "source"]}
    assert second["kwargs"] == {"designated_timestamp": "observed_at", "symbol_columns": ["curve_id", "tenor_code", "source"]}
    key_cols = ["observed_at", "curve_id", "tenor_code", "source"]
    assert first["df"].loc[0, key_cols].to_dict() == second["df"].loc[0, key_cols].to_dict()
    assert second["df"].loc[0, "yield_value"] == 0.041


def test_create_curve_reraises_non_unique_integrity_error(yield_curve_manager, curve_definition):
    manager, fake_sql, _ = yield_curve_manager
    fake_sql.engine._connection.raise_integrity_error = True
    fake_sql.engine._connection.integrity_error_message = "insert or update on table violates foreign key constraint"

    with pytest.raises(IntegrityError):
        manager.create_curve(curve_definition)


def _curve_records_with_source(source="provider_a"):
    return pd.DataFrame(
        [
            {"curve_id": 7, "code": "US_TREASURY_PAR", "source": source, "timezone": "America/New_York"},
        ]
    )


def test_read_range_uses_curve_definition_source(yield_curve_manager):
    manager, fake_sql, fake_timescale = yield_curve_manager
    fake_sql.read_data_return = _curve_records_with_source()

    manager.read_range("US_TREASURY_PAR")

    assert fake_timescale.range_filter_fields == {"curve_id": [7], "source": "provider_a"}


def test_read_range_rejects_mixed_default_sources(yield_curve_manager):
    manager, fake_sql, _ = yield_curve_manager
    fake_sql.read_data_return = pd.DataFrame(
        [
            {"curve_id": 7, "code": "US_TREASURY_PAR", "source": "provider_a", "timezone": "America/New_York"},
            {"curve_id": 8, "code": "CN_TREASURY_PAR", "source": "provider_b", "timezone": "Asia/Shanghai"},
        ]
    )

    with pytest.raises(ValueError, match="single source"):
        manager.read_range(["US_TREASURY_PAR", "CN_TREASURY_PAR"])


@pytest.mark.parametrize("bad_source", [None, "", "   "])
def test_read_range_rejects_missing_or_blank_default_source(yield_curve_manager, bad_source):
    manager, fake_sql, _ = yield_curve_manager
    fake_sql.read_data_return = pd.DataFrame(
        [
            {"curve_id": 7, "code": "US_TREASURY_PAR", "source": "provider_a", "timezone": "America/New_York"},
            {"curve_id": 8, "code": "CN_TREASURY_PAR", "source": bad_source, "timezone": "Asia/Shanghai"},
        ]
    )

    with pytest.raises(ValueError, match="single source"):
        manager.read_range(["US_TREASURY_PAR", "CN_TREASURY_PAR"])


def test_read_latest_passes_tenor_filter_as_point_filter(yield_curve_manager):
    manager, fake_sql, fake_timescale = yield_curve_manager
    fake_sql.read_data_return = _curve_records_with_source()

    manager.read_latest("US_TREASURY_PAR", tenors=["1Y", "5Y"])

    call = fake_timescale.latest_snapshot_call
    assert call["snapshot_filter_fields"] == {"curve_id": [7], "source": "provider_a"}
    assert call["point_filter_fields"] == {"source": "provider_a", "tenor_code": ["1Y", "5Y"]}


def test_read_latest_treats_string_tenor_as_single_filter(yield_curve_manager):
    manager, fake_sql, fake_timescale = yield_curve_manager
    fake_sql.read_data_return = _curve_records_with_source()

    manager.read_latest("US_TREASURY_PAR", tenors="5Y")

    assert fake_timescale.latest_snapshot_call["point_filter_fields"] == {"source": "provider_a", "tenor_code": ["5Y"]}


def test_read_latest_rejects_non_strict_snapshot_mode(yield_curve_manager):
    manager, fake_sql, _ = yield_curve_manager
    fake_sql.read_data_return = _curve_records_with_source()

    with pytest.raises(ValueError, match="strict"):
        manager.read_latest("US_TREASURY_PAR", snapshot_mode="independent-latest")


def test_read_range_preserves_local_naive_time_by_default(yield_curve_manager):
    manager, fake_sql, _ = yield_curve_manager
    fake_sql.read_data_return = _curve_records_with_source()

    result = manager.read_range("US_TREASURY_PAR")
    assert result.index.get_level_values("observed_at").tz is None


def test_read_range_returns_expected_multiindex(yield_curve_manager):
    manager, fake_sql, _ = yield_curve_manager
    fake_sql.read_data_return = _curve_records_with_source()

    result = manager.read_range("US_TREASURY_PAR")

    assert list(result.index.names) == ["observed_at", "curve_code", "tenor_code"]
    assert result.index.get_level_values("curve_code")[0] == "US_TREASURY_PAR"


def test_read_range_empty_result_preserves_value_columns(yield_curve_manager):
    manager, fake_sql, fake_timescale = yield_curve_manager
    fake_sql.read_data_return = _curve_records_with_source()
    fake_timescale.read_range_return = pd.DataFrame(
        columns=["observed_at", "curve_id", "tenor_code", "yield_value", "source", "quality"]
    )

    result = manager.read_range("US_TREASURY_PAR")

    assert result.empty
    assert list(result.index.names) == ["observed_at", "curve_code", "tenor_code"]
    assert list(result.columns) == ["yield_value", "source", "quality"]


@pytest.mark.parametrize("method,argument", [
    ("read_range", "start_time"), ("read_range", "end_time"), ("read_latest", "as_of")
])
@pytest.mark.parametrize("bound", [
    pd.Timestamp("2026-12-15", tz="America/New_York"), "2026-12-15T16:00:00+08:00"
])
def test_read_rejects_aware_time_bounds(yield_curve_manager, method, argument, bound):
    manager, fake_sql, fake_timescale = yield_curve_manager
    fake_sql.read_data_return = _curve_records_with_source()
    with pytest.raises(ValueError, match="timezone-naive"):
        getattr(manager, method)("US_TREASURY_PAR", **{argument: bound})
    assert fake_timescale.range_filter_fields is None
    assert fake_timescale.latest_snapshot_call is None


def test_read_passes_naive_bounds_unchanged(yield_curve_manager):
    manager, fake_sql, fake_timescale = yield_curve_manager
    fake_sql.read_data_return = _curve_records_with_source()
    start = pd.Timestamp("2026-12-15 09:00")
    end = pd.Timestamp("2026-12-15 16:00")
    manager.read_range("US_TREASURY_PAR", start_time=start, end_time=end)
    manager.read_latest("US_TREASURY_PAR", as_of=end)
    assert fake_timescale.range_bounds == (start, end)
    assert fake_timescale.latest_snapshot_call["as_of"] == end


@pytest.mark.parametrize("method", ["read_range", "read_latest"])
def test_read_empty_tenors_matches_no_points(yield_curve_manager, method):
    manager, fake_sql, fake_timescale = yield_curve_manager
    fake_sql.read_data_return = _curve_records_with_source()
    getattr(manager, method)("US_TREASURY_PAR", tenors=[])
    filters = (fake_timescale.range_filter_fields if method == "read_range"
               else fake_timescale.latest_snapshot_call["point_filter_fields"])
    assert filters["tenor_code"] == []


@pytest.mark.parametrize("method", ["read_range", "read_latest"])
def test_reads_request_and_return_all_point_metadata(yield_curve_manager, method):
    manager, fake_sql, fake_timescale = yield_curve_manager
    fake_sql.read_data_return = _curve_records_with_source()
    frame = pd.DataFrame([{
        "observed_at": pd.Timestamp("2026-12-15 16:00"), "curve_id": 7, "tenor_code": "5Y",
        "tenor_days": 1825, "yield_value": 0.0425, "source": "provider_a", "quality": "ACTUAL",
        "ingested_at": pd.Timestamp("2026-12-15 16:01"),
    }])
    fake_timescale.read_range_return = frame
    fake_timescale.read_latest_return = frame
    result = getattr(manager, method)("US_TREASURY_PAR")
    fields = (fake_timescale.range_query_fields if method == "read_range"
              else fake_timescale.latest_snapshot_call["query_fields"])
    assert set(fields) == set(frame.columns)
    assert result.iloc[0]["tenor_days"] == 1825
    assert result.iloc[0]["ingested_at"] == pd.Timestamp("2026-12-15 16:01")
