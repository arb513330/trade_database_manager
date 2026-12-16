import pandas as pd

from trade_database_manager.core.timescale.timescalemanager import TimescaleManager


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
    assert calls["sql"].index("latest_observation") < calls["sql"].rindex('"tenor_code" IN')
