from types import SimpleNamespace

import pandas as pd

from trade_database_manager.core.sql.sqlmanager import SqlManager


def test_insert_chunk_size_is_reduced_for_large_string_rows():
    df = pd.DataFrame({
        "ticker": ["X" * 5_000_000 for _ in range(20)],
        "value": list(range(20)),
    })

    chunk_size = SqlManager._estimate_insert_chunk_size(df, 2048)
    assert chunk_size < 2048
    assert chunk_size >= 1


def test_insert_chunk_size_keeps_small_rows_large():
    df = pd.DataFrame({
        "ticker": ["ABC" for _ in range(20)],
        "value": list(range(20)),
    })

    chunk_size = SqlManager._estimate_insert_chunk_size(df, 2048)
    assert chunk_size == 2048


def test_sqlmanager_insert_uses_estimated_chunk_size(monkeypatch):
    manager = object.__new__(SqlManager)
    manager._inspector = SimpleNamespace(has_table=lambda _table_name: True)
    manager.engine = object()
    captured = {}

    def fake_to_sql(self, *args, **kwargs):
        captured["chunksize"] = kwargs["chunksize"]
        return len(self)

    monkeypatch.setattr(pd.DataFrame, "to_sql", fake_to_sql)
    monkeypatch.setattr(
        "trade_database_manager.core.sql.sqlmanager.reflected_column_types",
        lambda *_args: {},
    )
    monkeypatch.setattr(
        SqlManager,
        "_estimate_insert_chunk_size",
        staticmethod(lambda _df, _chunksize: 7),
    )

    manager.insert("events", pd.DataFrame({"value": [1, 2]}))

    assert captured["chunksize"] == 7
