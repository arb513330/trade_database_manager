import re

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


def test_latest_snapshot_keeps_double_digit_filter_tokens_unique(monkeypatch):
    manager = object.__new__(TimescaleManager)
    calls = {}
    monkeypatch.setattr(manager, "_ensure_environment", lambda: None)
    monkeypatch.setattr(manager, "_q", lambda name: f'"tseries"."{name}"')
    monkeypatch.setattr(
        manager,
        "_read_sql",
        lambda sql, params: calls.update(sql=sql, params=params) or pd.DataFrame(),
    )

    snapshot_ids = list(range(1, 13))
    point_tenors = [f"{index}Y" for index in range(1, 13)]

    manager.read_latest_snapshot(
        "yield_curve_points",
        group_columns=["curve_id"],
        snapshot_filter_fields={"curve_id": snapshot_ids},
        point_filter_fields={"tenor_code": point_tenors},
        as_of=pd.Timestamp("2026-12-15 16:00"),
        timestamp_column="observed_at",
    )

    snapshot_tokens = set(re.findall(r":(s\d+)\b", calls["sql"]))
    point_tokens = set(re.findall(r":(q\d+)\b", calls["sql"]))

    assert len(snapshot_tokens) == 13
    assert len(point_tokens) == 12
    assert snapshot_tokens.isdisjoint(point_tokens)
    assert len(calls["params"]) == 25
    assert [calls["params"][f"s{index}"] for index in range(12)] == snapshot_ids
    assert [calls["params"][f"q{index}"] for index in range(12)] == point_tenors


def test_empty_point_filters_generate_false_predicate(monkeypatch):
    manager = object.__new__(TimescaleManager)
    calls = []
    monkeypatch.setattr(manager, "_ensure_environment", lambda: None)
    monkeypatch.setattr(manager, "_q", lambda name: f'"tseries"."{name}"')
    monkeypatch.setattr(manager, "_read_sql", lambda sql, params: calls.append(sql) or pd.DataFrame())
    manager.read_range_data("points", time_column="observed_at", filter_fields={"tenor_code": []})
    manager.read_latest_snapshot("points", ["curve_id"], point_filter_fields={"tenor_code": []})
    assert "WHERE FALSE" in calls[0]
    assert calls[1].endswith("WHERE FALSE")
