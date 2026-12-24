from types import SimpleNamespace

import numpy as np
import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.types import Date, DateTime

from trade_database_manager.core.sql.sqlmanager import SqlManager
from trade_database_manager.core.sql.utils import reflected_column_types
from trade_database_manager.core.timescale.timescalemanager import TimescaleManager


def _sqlite_engine_with_temporal_columns():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE events ("
                "timestamp DATETIME, "
                "full_symbol TEXT, "
                "next_open_date DATE, "
                "expires_at DATETIME"
                ")"
            )
        )
    return engine


def _capture_to_sql_dtype(monkeypatch):
    captured = {}

    def fake_to_sql(self, *args, **kwargs):
        captured["dtype"] = kwargs.get("dtype")
        return len(self)

    monkeypatch.setattr(pd.DataFrame, "to_sql", fake_to_sql)
    return captured


def test_reflected_column_types_restores_temporal_types_for_missing_values():
    engine = _sqlite_engine_with_temporal_columns()
    df = pd.DataFrame(
        {
            "next_open_date": pd.Series([None, None], dtype=object),
            "expires_at": pd.Series([pd.NaT, pd.NaT], dtype="datetime64[ns]"),
            "ignored": [1, 2],
        }
    )

    dtypes = reflected_column_types(engine, "events", df)

    assert isinstance(dtypes["next_open_date"], Date)
    assert isinstance(dtypes["expires_at"], DateTime)
    assert "ignored" not in dtypes

    df.loc[:, ["next_open_date", "expires_at"]].to_sql(
        "events",
        engine,
        if_exists="append",
        index=False,
        dtype=dtypes,
    )
    rows = pd.read_sql_query("SELECT next_open_date, expires_at FROM events", engine)
    assert rows.isna().all().all()


def test_timescalemanager_copy_values_normalize_nat_to_sql_null():
    manager = object.__new__(TimescaleManager)

    assert manager._prepare_copy_value(pd.NaT) is None
    assert manager._prepare_copy_value(np.datetime64("NaT", "ns")) is None


def test_sqlmanager_insert_passes_reflected_types_to_to_sql(monkeypatch):
    engine = _sqlite_engine_with_temporal_columns()
    manager = object.__new__(SqlManager)
    manager.engine = engine
    manager._inspector = SimpleNamespace(has_table=lambda _table_name: True)
    captured = _capture_to_sql_dtype(monkeypatch)
    df = pd.DataFrame(
        {
            "next_open_date": pd.Series([None, None], dtype=object),
            "expires_at": pd.Series([pd.NaT, pd.NaT], dtype="datetime64[ns]"),
        },
        index=pd.Index(["A", "B"], name="full_symbol"),
    )

    manager.insert("events", df)

    assert isinstance(captured["dtype"]["next_open_date"], Date)
    assert isinstance(captured["dtype"]["expires_at"], DateTime)


def test_timescalemanager_insert_passes_reflected_types_to_to_sql(monkeypatch):
    engine = _sqlite_engine_with_temporal_columns()
    manager = object.__new__(TimescaleManager)
    manager._engine = engine
    manager._schema = None
    manager._table_exists_cache = {}
    monkeypatch.setattr(manager, "_ensure_environment", lambda: None)
    monkeypatch.setattr(manager, "_cached_table_exists", lambda _table_name: True)
    captured = _capture_to_sql_dtype(monkeypatch)
    df = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(["2026-12-24", "2026-12-25"]),
            "full_symbol": ["A", "B"],
            "next_open_date": pd.Series([None, None], dtype=object),
            "expires_at": pd.Series([pd.NaT, pd.NaT], dtype="datetime64[ns]"),
        }
    )

    manager.insert(
        "events",
        df,
        designated_timestamp="timestamp",
        symbol_columns=["full_symbol"],
    )

    assert isinstance(captured["dtype"]["next_open_date"], Date)
    assert isinstance(captured["dtype"]["expires_at"], DateTime)
