from datetime import timedelta
from unittest.mock import MagicMock

import pandas as pd
import pytest

from trade_database_manager.core.timescale.timescalemanager import TimescaleManager
from trade_database_manager.manager.interval_base import IntervalTimeSeriesManager
from trade_database_manager.manager.kline.kline_timescale import KLINE_COMMON_COLUMNS, KLineManager
from trade_database_manager.manager.typedefs import Interval


@pytest.mark.parametrize(
    ("interval", "chunk_days", "compress_after_days"),
    [
        (Interval.MIN01, 7, 90),
        (Interval.MIN05, 35, 90),
        (Interval.MIN15, 105, 180),
        (Interval.MIN30, 210, 180),
        (Interval.HOUR01, 364, 365),
        (Interval.HOUR04, 364, 365),
        (Interval.DAY, 364, 365),
        (Interval.WEEK, 364, 365),
        (Interval.MONTH, 364, 365),
    ],
)
def test_kline_chunk_and_compression_defaults(interval, chunk_days, compress_after_days):
    assert KLineManager._chunk_time_interval(interval) == timedelta(days=chunk_days)
    assert KLineManager._compression_after(interval) == timedelta(days=compress_after_days)


def test_kline_create_table_configures_chunks_and_compression_policy():
    manager = object.__new__(KLineManager)
    manager._core = MagicMock()

    manager.create_table("STK", Interval.MIN01)

    manager._core.create_table.assert_called_once_with(
        "STK_MIN01",
        fields=KLINE_COMMON_COLUMNS,
        chunk_time_interval=timedelta(days=7),
        compression_segment_by=["full_symbol"],
        compression_order_by=[("timestamp", "DESC")],
        compression_after=timedelta(days=90),
        compression_schedule_interval=timedelta(days=1),
    )


def test_interval_manager_forwards_chunk_and_compression_options():
    manager = object.__new__(IntervalTimeSeriesManager)
    manager.qm = MagicMock()

    manager.create_table(
        "STK_DAY",
        [("close", float)],
        chunk_time_interval=timedelta(days=364),
        compression_segment_by=["full_symbol"],
        compression_order_by=[("timestamp", "DESC")],
        compression_after=timedelta(days=365),
        compression_schedule_interval=timedelta(days=1),
    )

    manager.qm.create_table.assert_called_once_with(
        table_name="STK_DAY",
        columns=[("timestamp", pd.Timestamp), ("full_symbol", str), ("close", float)],
        designated_timestamp="timestamp",
        dedup_keys=["timestamp", "full_symbol"],
        symbol_columns=["full_symbol"],
        indexed_columns=["full_symbol"],
        chunk_time_interval=timedelta(days=364),
        compression_segment_by=["full_symbol"],
        compression_order_by=[("timestamp", "DESC")],
        compression_after=timedelta(days=365),
        compression_schedule_interval=timedelta(days=1),
    )


def test_timescale_manager_create_table_sets_chunk_interval_and_columnstore(monkeypatch):
    manager = object.__new__(TimescaleManager)
    manager._schema = "tseries"
    calls = []
    monkeypatch.setattr(manager, "_ensure_environment", lambda: None)
    monkeypatch.setattr(manager, "_execute", calls.append)

    manager.create_table(
        "FUT_MIN01",
        [
            ("timestamp", pd.Timestamp),
            ("full_symbol", str),
            ("close", float),
        ],
        dedup_keys=["full_symbol"],
        symbol_columns=["full_symbol"],
        indexed_columns=["full_symbol"],
        chunk_time_interval=timedelta(days=7),
        compression_segment_by=["full_symbol"],
        compression_order_by=[("timestamp", "DESC")],
        compression_after=timedelta(days=90),
        compression_schedule_interval=timedelta(days=1),
    )

    hypertable_sql = next(sql for sql in calls if "create_hypertable" in sql)
    assert "chunk_time_interval => INTERVAL '7 days'" in hypertable_sql

    columnstore_sql = next(sql for sql in calls if sql.startswith("ALTER TABLE"))
    assert "timescaledb.enable_columnstore = true" in columnstore_sql
    assert "timescaledb.compress_segmentby = 'full_symbol'" in columnstore_sql
    assert "timescaledb.compress_orderby = '\"timestamp\" DESC'" in columnstore_sql

    policy_sql = next(sql for sql in calls if "add_columnstore_policy" in sql)
    assert policy_sql == (
        "CALL add_columnstore_policy('\"tseries\".\"FUT_MIN01\"'::regclass, "
        "after => INTERVAL '90 days', schedule_interval => INTERVAL '1 day', "
        "if_not_exists => true)"
    )


def test_timescale_manager_create_table_without_compression_keeps_legacy_behavior(monkeypatch):
    manager = object.__new__(TimescaleManager)
    manager._schema = "tseries"
    calls = []
    monkeypatch.setattr(manager, "_ensure_environment", lambda: None)
    monkeypatch.setattr(manager, "_execute", calls.append)

    manager.create_table(
        "plain_table",
        [("timestamp", pd.Timestamp), ("value", float)],
    )

    assert not any("chunk_time_interval" in sql for sql in calls)
    assert not any("enable_columnstore" in sql for sql in calls)
    assert not any("add_columnstore_policy" in sql for sql in calls)


def test_timescale_manager_rejects_schedule_without_compression_after(monkeypatch):
    manager = object.__new__(TimescaleManager)
    manager._schema = "tseries"
    monkeypatch.setattr(manager, "_ensure_environment", lambda: None)
    monkeypatch.setattr(manager, "_execute", lambda sql: None)

    with pytest.raises(ValueError, match="compression_schedule_interval requires compression_after"):
        manager.create_table(
            "bad_table",
            [("timestamp", pd.Timestamp), ("full_symbol", str)],
            compression_schedule_interval=timedelta(days=1),
        )


def test_timescale_manager_rejects_non_positive_compression_schedule(monkeypatch):
    manager = object.__new__(TimescaleManager)
    manager._schema = "tseries"
    monkeypatch.setattr(manager, "_ensure_environment", lambda: None)
    monkeypatch.setattr(manager, "_execute", lambda sql: None)

    with pytest.raises(ValueError, match="interval must be a positive timedelta"):
        manager.create_table(
            "bad_table",
            [("timestamp", pd.Timestamp), ("full_symbol", str)],
            compression_after=timedelta(days=90),
            compression_schedule_interval=timedelta(0),
        )
