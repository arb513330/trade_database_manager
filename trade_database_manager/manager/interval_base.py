# @Time    : 2026/8/5
# @Author  : YQ Tsui
# @File    : interval_base.py
# @Purpose : Base class for interval-based time-series data management

from collections.abc import Sequence
from datetime import timedelta

import pandas as pd

from ..core.timescale.timescalemanager import TimescaleManager


class IntervalTimeSeriesManager:
    """Manage interval timeseries data, such as K-lines in TimescaleDB, one table per inst_type + interval.

    Table format: ``{inst_type}_{interval}`` inside the configured TimescaleDB schema,
    e.g. ``tseries.FUT_1m``, ``tseries.STK_1d``.

    This is a singleton class. Just call ``IntervalTimeSeriesManager()`` to get the instance.

    :ivar TimescaleManager qm: The underlying TimescaleDB connection manager.
    """

    _instance = None
    _qm = None

    def __new__(cls):
        if not isinstance(cls._instance, cls):
            cls._instance = super(IntervalTimeSeriesManager, cls).__new__(cls)
            cls._qm = TimescaleManager()
            cls._instance.qm = cls._qm
        return cls._instance

    def create_table(
        self,
        table_name: str,
        fields: Sequence[tuple[str, type]],
        chunk_time_interval: timedelta | None = None,
        compression_segment_by: Sequence[str] | None = None,
        compression_order_by: Sequence[tuple[str, str]] | None = None,
        compression_after: timedelta | None = None,
        compression_schedule_interval: timedelta | None = None,
    ):
        key_cols = [("timestamp", pd.Timestamp), ("full_symbol", str)]
        columns = key_cols + [f for f in fields if f[0] not in {"timestamp", "full_symbol"}]
        self.qm.create_table(
            table_name=table_name,
            columns=columns,
            designated_timestamp="timestamp",
            dedup_keys=["timestamp", "full_symbol"],
            symbol_columns=["full_symbol"],
            indexed_columns=["full_symbol"],
            chunk_time_interval=chunk_time_interval,
            compression_segment_by=compression_segment_by,
            compression_order_by=compression_order_by,
            compression_after=compression_after,
            compression_schedule_interval=compression_schedule_interval,
        )

    def add_columns(self, table_name: str, fields: Sequence[tuple[str, type]]) -> None:
        if not self.qm.table_exists(table_name):
            raise ValueError(f"Table {table_name} does not exist. Please create it first.")
        extra_fields = [f for f in fields if f[0] not in {"timestamp", "full_symbol"}]
        if not extra_fields:
            return
        self.qm.add_columns(table_name=table_name, columns=extra_fields)

    def upsert(self, table_name: str, df: pd.DataFrame):
        assert isinstance(df.index, pd.MultiIndex) and set(df.index.names) == {
            "timestamp",
            "full_symbol",
        }, "DataFrame index must be a MultiIndex with timestamp and full_symbol"
        if df.index.to_frame(index=False).isna().any().any():
            raise ValueError(
                "DataFrame index contains NaN in timestamp/full_symbol; "
                "remove or fill missing index values before upsert"
            )

        if not self.qm.table_exists(table_name):
            raise ValueError(f"Table {table_name} does not exist. Please create it first.")

        df_flat = df.reset_index()
        self.qm.insert(
            table_name,
            df_flat,
            designated_timestamp="timestamp",
            symbol_columns=["full_symbol"],
        )

    def read_range(
        self,
        table_name: str,
        symbols: list[str] = None,
        start_time=None,
        end_time=None,
        columns: list[str] = None,
        timezone: str | None = None,
    ) -> pd.DataFrame:
        filter_fields = {"full_symbol": symbols} if symbols else None
        if columns is not None:
            seen = {"timestamp", "full_symbol"}
            query_fields = ["timestamp", "full_symbol"] + [c for c in columns if c not in seen]
        else:
            query_fields = "*"
        result = self.qm.read_range_data(
            table_name,
            query_fields=query_fields,
            start_time=start_time,
            end_time=end_time,
            time_column="timestamp",
            filter_fields=filter_fields,
            timezone=timezone,
        )
        if not result.empty and {"timestamp", "full_symbol"}.issubset(result.columns):
            result = result.dropna(subset=["timestamp", "full_symbol"])
        if not result.empty and "timestamp" in result.columns and "full_symbol" in result.columns:
            result = result.set_index(["timestamp", "full_symbol"])
        return result

    def read_newest(
        self,
        table_name: str,
        symbols: list[str] = None,
        columns: list[str] = None,
        search_start=None,
        timezone: str | None = None,
    ) -> pd.DataFrame:
        filter_fields = {"full_symbol": symbols} if symbols else None
        if columns is not None:
            seen = {"timestamp", "full_symbol"}
            query_fields = ["timestamp", "full_symbol"] + [c for c in columns if c not in seen]
        else:
            query_fields = "*"
        result = self.qm.latest_on(
            table_name,
            query_fields=query_fields,
            partition_by="full_symbol",
            timestamp_column="timestamp",
            filter_fields=filter_fields,
            search_start=search_start,
            timezone=timezone,
        )
        if not result.empty and {"timestamp", "full_symbol"}.issubset(result.columns):
            result = result.dropna(subset=["timestamp", "full_symbol"])
        if not result.empty and "timestamp" in result.columns and "full_symbol" in result.columns:
            result["timestamp"] = pd.to_datetime(result["timestamp"])
            result = result.set_index("full_symbol").rename(columns={"timestamp": "latest_timestamp"})

        return result
