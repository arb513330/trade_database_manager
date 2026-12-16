from __future__ import annotations

from collections.abc import Sequence
from typing import Literal

import pandas as pd
from sqlalchemy import BIGINT, BOOLEAN, CHAR, DATE, TEXT, TIMESTAMP, Column, MetaData, Table, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError

from ...core.sql.sqlmanager import SqlManager
from ...core.timescale.timescalemanager import TimescaleManager
from .typedefs import (
    ObservationQuality,
    YieldCurveDefinition,
    YieldUnit,
    _required_text,
    normalize_local_naive,
    normalize_yield_values,
    validate_curve_point_frame,
)

_POINT_COLUMNS = [
    "observed_at", "curve_id", "tenor_code", "tenor_days",
    "yield_value", "source", "quality", "ingested_at",
]


class YieldCurveManager:
    _instance = None
    _sql_manager: SqlManager | None = None
    _timescale_manager: TimescaleManager | None = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._sql_manager = SqlManager()
            cls._timescale_manager = TimescaleManager()
            cls._instance._curve_id_cache = {}
        return cls._instance

    @property
    def _sm(self) -> SqlManager:
        return self._sql_manager

    @property
    def _tm(self) -> TimescaleManager:
        return self._timescale_manager

    def initialize(self) -> None:
        with self._sm.engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS yield_curves (
                        curve_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                        code TEXT NOT NULL UNIQUE,
                        name TEXT NOT NULL,
                        country_code CHAR(2),
                        issuer_type TEXT NOT NULL,
                        credit_rating TEXT,
                        currency CHAR(3) NOT NULL,
                        curve_type TEXT NOT NULL,
                        compounding TEXT,
                        day_count TEXT,
                        source TEXT NOT NULL,
                        timezone TEXT NOT NULL,
                        effective_from DATE,
                        effective_to DATE,
                        is_active BOOLEAN NOT NULL DEFAULT TRUE,
                        created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT localtimestamp,
                        updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT localtimestamp
                    )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS yield_curve_nodes (
                        curve_id BIGINT NOT NULL REFERENCES yield_curves(curve_id),
                        node_order INTEGER NOT NULL,
                        tenor_code TEXT NOT NULL,
                        tenor_days INTEGER,
                        tenor_months INTEGER,
                        PRIMARY KEY (curve_id, tenor_code)
                    )
                    """
                )
            )

        self._tm.create_table(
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
        self._tm.ensure_index(
            "yield_curve_points",
            ["curve_id", "observed_at"],
            name="idx_ycp_curve_time",
            order_by={"curve_id": "ASC", "observed_at": "DESC"},
        )
        self._tm.ensure_index(
            "yield_curve_points",
            ["curve_id", "tenor_code", "observed_at"],
            name="idx_ycp_curve_tenor_time",
            order_by={"curve_id": "ASC", "tenor_code": "ASC", "observed_at": "DESC"},
        )

    @staticmethod
    def _curve_values(definition: YieldCurveDefinition) -> dict:
        return {
            "code": definition.code,
            "name": definition.name,
            "country_code": definition.country_code,
            "issuer_type": definition.issuer_type.value,
            "credit_rating": definition.credit_rating,
            "currency": definition.currency,
            "curve_type": definition.curve_type.value,
            "compounding": definition.compounding,
            "day_count": definition.day_count,
            "source": definition.source,
            "timezone": definition.timezone,
            "effective_from": definition.effective_from,
            "effective_to": definition.effective_to,
            "is_active": definition.is_active,
        }

    def _invalidate_curve_cache(self) -> None:
        self._curve_id_cache.clear()

    @staticmethod
    def _yield_curves_table() -> Table:
        return Table(
            "yield_curves",
            MetaData(),
            Column("curve_id", BIGINT),
            Column("code", TEXT),
            Column("name", TEXT),
            Column("country_code", CHAR(2)),
            Column("issuer_type", TEXT),
            Column("credit_rating", TEXT),
            Column("currency", CHAR(3)),
            Column("curve_type", TEXT),
            Column("compounding", TEXT),
            Column("day_count", TEXT),
            Column("source", TEXT),
            Column("timezone", TEXT),
            Column("effective_from", DATE),
            Column("effective_to", DATE),
            Column("is_active", BOOLEAN),
            Column("created_at", TIMESTAMP(timezone=False)),
            Column("updated_at", TIMESTAMP(timezone=False)),
        )

    def create_curve(self, definition: YieldCurveDefinition) -> int:
        values = self._curve_values(definition)
        try:
            with self._sm.engine.begin() as conn:
                curve_id = conn.execute(
                    text(
                        """
                        INSERT INTO yield_curves (
                            code, name, country_code, issuer_type, credit_rating,
                            currency, curve_type, compounding, day_count, source, timezone,
                            effective_from, effective_to, is_active
                        ) VALUES (
                            :code, :name, :country_code, :issuer_type, :credit_rating,
                            :currency, :curve_type, :compounding, :day_count, :source, :timezone,
                            :effective_from, :effective_to, :is_active
                        )
                        RETURNING curve_id
                        """
                    ),
                    values,
                ).scalar_one()
        except IntegrityError as exc:
            message = str(getattr(exc, "orig", exc)).lower()
            if "yield_curves_code_key" in message or (
                "unique constraint" in message and "yield_curves" in message and "(code)" in message
            ):
                raise ValueError(f"{definition.code} already exists") from exc
            raise

        self._invalidate_curve_cache()
        return int(curve_id)

    def upsert_curve(self, definition: YieldCurveDefinition) -> int:
        values = self._curve_values(definition)
        table = self._yield_curves_table()
        with self._sm.engine.begin() as conn:
            insert_stmt = pg_insert(table).values(**values)
            update_values = {k: v for k, v in values.items() if k != "code"} | {"updated_at": text("localtimestamp")}
            stmt = (
                insert_stmt.on_conflict_do_update(index_elements=[table.c.code], set_=update_values)
                .returning(table.c.curve_id)
            )
            curve_id = conn.execute(stmt).scalar_one()
        self._invalidate_curve_cache()
        return int(curve_id)

    def list_curves(self, **filters) -> pd.DataFrame:
        return self._sm.read_data("yield_curves", filter_fields=filters or None)

    def _resolve_curve_id(self, curve: int | str) -> int:
        if isinstance(curve, int):
            return int(curve)
        code = curve.strip().upper()
        if code in self._curve_id_cache:
            return self._curve_id_cache[code]
        frame = self._sm.read_data(
            "yield_curves",
            query_fields=["curve_id", "code"],
            filter_fields={"code": [code]},
        )
        if frame.empty:
            raise ValueError(f"Unknown curve code: {code}")
        record = frame.to_dict("records")[0]
        curve_id = int(record["curve_id"])
        self._curve_id_cache[code] = curve_id
        return curve_id

    def upsert_nodes(self, curve: int | str, nodes: pd.DataFrame) -> int:
        curve_id = self._resolve_curve_id(curve)
        payload = nodes.copy()
        if "tenor_code" not in payload.columns:
            if payload.index.name != "tenor_code":
                raise ValueError("nodes must include tenor_code column or index")
            payload = payload.reset_index()
        payload["tenor_code"] = payload["tenor_code"].map(lambda value: _required_text(value, "tenor_code").upper())
        payload["curve_id"] = curve_id

        columns = ["curve_id", "node_order", "tenor_code", "tenor_days", "tenor_months"]
        payload = payload[[column for column in columns if column in payload.columns]]
        payload = payload.set_index(["curve_id", "tenor_code"])
        return self._sm.insert("yield_curve_nodes", payload, upsert=True)

    def _resolve_curve_reference(self, curve: int | str) -> tuple[int, str | None, str | None]:
        if isinstance(curve, int):
            frame = self._sm.read_data(
                "yield_curves",
                query_fields=["curve_id", "source", "timezone"],
                filter_fields={"curve_id": [int(curve)]},
            )
            if frame.empty:
                raise ValueError(f"Unknown curve id: {curve}")
            record = frame.to_dict("records")[0]
            return int(record["curve_id"]), record.get("source"), record.get("timezone")

        code = curve.strip().upper()
        frame = self._sm.read_data(
            "yield_curves",
            query_fields=["curve_id", "code", "source", "timezone"],
            filter_fields={"code": [code]},
        )
        if frame.empty:
            raise ValueError(f"Unknown curve code: {code}")
        record = frame.to_dict("records")[0]
        curve_id = int(record["curve_id"])
        self._curve_id_cache[code] = curve_id
        return curve_id, record.get("source"), record.get("timezone")

    @staticmethod
    def _normalize_curve_inputs(curves: int | str | Sequence[int | str]) -> list[int | str]:
        if isinstance(curves, (str, int)):
            normalized = [curves]
        else:
            normalized = list(curves)
        if not normalized:
            raise ValueError("curves must not be empty")
        return normalized

    def _load_curve_definitions(self, curves: int | str | Sequence[int | str]) -> pd.DataFrame:
        normalized = self._normalize_curve_inputs(curves)
        curve_ids = [int(curve) for curve in normalized if isinstance(curve, int)]
        curve_codes = [str(curve).strip().upper() for curve in normalized if not isinstance(curve, int)]

        clauses = []
        if curve_ids:
            clauses.append(("curve_id", curve_ids))
        if curve_codes:
            clauses.append(("code", curve_codes))

        frames: list[pd.DataFrame] = []
        for field, values in clauses:
            frame = self._sm.read_data(
                "yield_curves",
                query_fields=["curve_id", "code", "source", "timezone"],
                filter_fields={field: values},
            )
            if not frame.empty:
                frames.append(frame)
        if not frames:
            missing = normalized[0]
            if isinstance(missing, int):
                raise ValueError(f"Unknown curve id: {missing}")
            raise ValueError(f"Unknown curve code: {str(missing).strip().upper()}")

        combined = pd.concat(frames, ignore_index=True).drop_duplicates(subset=["curve_id"])
        by_id = {int(row["curve_id"]): row for _, row in combined.iterrows()}
        by_code = {str(row["code"]).strip().upper(): row for _, row in combined.iterrows()}

        resolved_rows = []
        for curve in normalized:
            if isinstance(curve, int):
                row = by_id.get(int(curve))
                if row is None:
                    raise ValueError(f"Unknown curve id: {curve}")
            else:
                code = str(curve).strip().upper()
                row = by_code.get(code)
                if row is None:
                    raise ValueError(f"Unknown curve code: {code}")
                self._curve_id_cache[code] = int(row["curve_id"])
            resolved_rows.append(row)
        return pd.DataFrame(resolved_rows).drop_duplicates(subset=["curve_id"])

    @staticmethod
    def _resolve_effective_source(definitions: pd.DataFrame, source: str | None) -> str:
        if source is not None:
            if not isinstance(source, str):
                raise ValueError("source is required and must be a non-empty string")
            explicit = source.strip()
            if explicit == "":
                raise ValueError("source is required and must be a non-empty string")
            return explicit
        defaults: set[str] = set()
        for value in definitions["source"].tolist():
            if not isinstance(value, str) or value.strip() == "":
                raise ValueError("Curves must resolve to a single source when source is omitted")
            defaults.add(value.strip())
        if len(defaults) != 1:
            raise ValueError("Curves must resolve to a single source when source is omitted")
        return next(iter(defaults))

    @staticmethod
    def _normalize_tenors(tenors: Sequence[str] | None) -> list[str] | None:
        if tenors is None:
            return None
        if isinstance(tenors, str):
            tenors = [tenors]
        normalized = [str(tenor).strip().upper() for tenor in tenors]
        return [tenor for tenor in normalized if tenor]

    @staticmethod
    def _normalize_observation_time(value, curve_timezone: str | None) -> pd.Timestamp:
        timestamp = pd.Timestamp(value)
        if pd.isna(timestamp):
            raise ValueError("observed_at must not be null")
        if timestamp.tzinfo is not None and timestamp.utcoffset() is not None:
            zone = getattr(timestamp.tzinfo, "key", None) or getattr(timestamp.tzinfo, "zone", None)
            zone = zone or str(timestamp.tzinfo)
            if not isinstance(curve_timezone, str) or zone != curve_timezone.strip():
                raise ValueError("observed_at timezone must match the curve timezone")
        return normalize_local_naive(timestamp)

    @staticmethod
    def _validate_naive_bound(value, name: str) -> None:
        if value is not None:
            timestamp = pd.Timestamp(value)
            if timestamp.tzinfo is not None and timestamp.utcoffset() is not None:
                raise ValueError(f"{name} must be timezone-naive")

    @staticmethod
    def _apply_timezone_conversion(
        frame: pd.DataFrame,
        definitions: pd.DataFrame,
        timezone: str | None,
    ) -> pd.DataFrame:
        normalized = frame.copy()
        normalized["observed_at"] = pd.to_datetime(normalized["observed_at"])
        if timezone is None or normalized.empty:
            return normalized

        timezone_map = {
            int(row["curve_id"]): str(row["timezone"]).strip()
            for _, row in definitions.iterrows()
            if isinstance(row.get("timezone"), str) and str(row.get("timezone")).strip() != ""
        }
        converted_values = []
        for _, row in normalized.iterrows():
            curve_id = int(row["curve_id"])
            source_timezone = timezone_map.get(curve_id)
            if source_timezone is None:
                raise ValueError(f"Missing timezone metadata for curve_id={curve_id}")
            converted_values.append(pd.Timestamp(row["observed_at"]).tz_localize(source_timezone).tz_convert(timezone))
        normalized["observed_at"] = converted_values
        return normalized

    @staticmethod
    def _shape_read_result(frame: pd.DataFrame, definitions: pd.DataFrame) -> pd.DataFrame:
        base_columns = ["observed_at", "curve_id", "tenor_code"]
        value_columns = [column for column in frame.columns if column not in base_columns]
        if frame.empty:
            empty = pd.DataFrame(columns=value_columns)
            empty.index = pd.MultiIndex.from_arrays([[], [], []], names=["observed_at", "curve_code", "tenor_code"])
            return empty

        merged = frame.merge(definitions[["curve_id", "code"]], on="curve_id", how="left")
        merged = merged.rename(columns={"code": "curve_code"})
        merged["tenor_code"] = merged["tenor_code"].astype(str).str.strip().str.upper()
        value_columns = [column for column in merged.columns if column not in base_columns + ["curve_code"]]
        shaped = merged.set_index(["observed_at", "curve_code", "tenor_code"]).sort_index()
        return shaped[value_columns]

    def upsert_points(
        self,
        curve: int | str,
        df: pd.DataFrame,
        *,
        source: str | None = None,
        unit: YieldUnit = YieldUnit.DECIMAL,
    ) -> int:
        curve_id, default_source, curve_timezone = self._resolve_curve_reference(curve)
        canonical = validate_curve_point_frame(df)
        normalized = canonical.copy()
        normalized["curve_id"] = curve_id
        normalized["tenor_code"] = normalized["tenor_code"].map(lambda value: _required_text(value, "tenor_code").upper())
        normalized["yield_value"] = normalize_yield_values(normalized["yield_value"], unit)
        normalized["observed_at"] = normalized["observed_at"].map(
            lambda value: self._normalize_observation_time(value, curve_timezone)
        )
        resolved_source = source if source is not None else default_source
        if not isinstance(resolved_source, str):
            raise ValueError("source is required and must be a non-empty string")
        effective_source = resolved_source.strip()
        if effective_source == "":
            raise ValueError("source is required and must be a non-empty string")
        normalized["source"] = effective_source
        normalized["ingested_at"] = normalize_local_naive(pd.Timestamp.now())

        if "quality" in normalized.columns:
            normalized["quality"] = normalized["quality"].map(
                lambda value: None
                if pd.isna(value)
                else value.value if isinstance(value, ObservationQuality)
                else ObservationQuality(str(value).strip().upper()).value
            )

        ordered_columns = ["observed_at", "curve_id", "tenor_code", "yield_value", "source", "ingested_at"]
        if "tenor_days" in normalized.columns:
            ordered_columns.insert(3, "tenor_days")
        if "quality" in normalized.columns:
            ordered_columns.append("quality")
        normalized = normalized[ordered_columns].drop_duplicates(
            subset=["observed_at", "curve_id", "tenor_code", "source"], keep="last"
        )

        return self._tm.insert(
            "yield_curve_points",
            normalized,
            designated_timestamp="observed_at",
            symbol_columns=["curve_id", "tenor_code", "source"],
        )

    def read_range(
        self,
        curves: int | str | Sequence[int | str],
        *,
        start_time=None,
        end_time=None,
        tenors: Sequence[str] | None = None,
        source: str | None = None,
        timezone: str | None = None,
    ) -> pd.DataFrame:
        self._validate_naive_bound(start_time, "start_time")
        self._validate_naive_bound(end_time, "end_time")
        definitions = self._load_curve_definitions(curves)
        effective_source = self._resolve_effective_source(definitions, source)
        filter_fields = {
            "curve_id": sorted({int(curve_id) for curve_id in definitions["curve_id"].tolist()}),
            "source": effective_source,
        }
        normalized_tenors = self._normalize_tenors(tenors)
        if normalized_tenors is not None:
            filter_fields["tenor_code"] = normalized_tenors

        result = self._tm.read_range_data(
            "yield_curve_points",
            query_fields=_POINT_COLUMNS,
            start_time=start_time,
            end_time=end_time,
            time_column="observed_at",
            filter_fields=filter_fields,
            timezone=timezone,
        )
        converted = self._apply_timezone_conversion(result, definitions, timezone)
        return self._shape_read_result(converted, definitions)

    def read_latest(
        self,
        curves: int | str | Sequence[int | str],
        *,
        tenors: Sequence[str] | None = None,
        source: str | None = None,
        as_of=None,
        snapshot_mode: Literal["strict"] = "strict",
        timezone: str | None = None,
    ) -> pd.DataFrame:
        if snapshot_mode != "strict":
            raise ValueError("Only strict snapshot_mode is supported")

        self._validate_naive_bound(as_of, "as_of")
        definitions = self._load_curve_definitions(curves)
        effective_source = self._resolve_effective_source(definitions, source)
        snapshot_filter_fields = {
            "curve_id": sorted({int(curve_id) for curve_id in definitions["curve_id"].tolist()}),
            "source": effective_source,
        }
        point_filter_fields = {"source": effective_source}
        normalized_tenors = self._normalize_tenors(tenors)
        if normalized_tenors is not None:
            point_filter_fields["tenor_code"] = normalized_tenors

        result = self._tm.read_latest_snapshot(
            "yield_curve_points",
            group_columns=["curve_id"],
            query_fields=_POINT_COLUMNS,
            snapshot_filter_fields=snapshot_filter_fields,
            point_filter_fields=point_filter_fields,
            as_of=as_of,
            timestamp_column="observed_at",
            timezone=timezone,
        )
        converted = self._apply_timezone_conversion(result, definitions, timezone)
        return self._shape_read_result(converted, definitions)
