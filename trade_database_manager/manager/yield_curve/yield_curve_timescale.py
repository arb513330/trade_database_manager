from __future__ import annotations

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
    normalize_local_naive,
    normalize_yield_values,
    validate_curve_point_frame,
)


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
        payload["tenor_code"] = payload["tenor_code"].astype(str).str.strip().str.upper()
        payload["curve_id"] = curve_id

        columns = ["curve_id", "node_order", "tenor_code", "tenor_days", "tenor_months"]
        payload = payload[[column for column in columns if column in payload.columns]]
        payload = payload.set_index(["curve_id", "tenor_code"])
        return self._sm.insert("yield_curve_nodes", payload, upsert=True)

    def _resolve_curve_reference(self, curve: int | str) -> tuple[int, str | None]:
        if isinstance(curve, int):
            frame = self._sm.read_data(
                "yield_curves",
                query_fields=["curve_id", "source"],
                filter_fields={"curve_id": [int(curve)]},
            )
            if frame.empty:
                raise ValueError(f"Unknown curve id: {curve}")
            record = frame.to_dict("records")[0]
            return int(record["curve_id"]), record.get("source")

        code = curve.strip().upper()
        frame = self._sm.read_data(
            "yield_curves",
            query_fields=["curve_id", "code", "source"],
            filter_fields={"code": [code]},
        )
        if frame.empty:
            raise ValueError(f"Unknown curve code: {code}")
        record = frame.to_dict("records")[0]
        curve_id = int(record["curve_id"])
        self._curve_id_cache[code] = curve_id
        return curve_id, record.get("source")

    def upsert_points(
        self,
        curve: int | str,
        df: pd.DataFrame,
        *,
        source: str | None = None,
        unit: YieldUnit = YieldUnit.DECIMAL,
    ) -> int:
        curve_id, default_source = self._resolve_curve_reference(curve)
        canonical = validate_curve_point_frame(df)
        normalized = canonical.copy()
        normalized["curve_id"] = curve_id
        normalized["tenor_code"] = normalized["tenor_code"].astype(str).str.strip().str.upper()
        normalized["yield_value"] = normalize_yield_values(normalized["yield_value"], unit)
        normalized["observed_at"] = normalized["observed_at"].map(normalize_local_naive)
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
                else ObservationQuality(str(value).strip().upper()).value
            )

        ordered_columns = ["observed_at", "curve_id", "tenor_code", "yield_value", "source", "ingested_at"]
        if "tenor_days" in normalized.columns:
            ordered_columns.insert(3, "tenor_days")
        if "quality" in normalized.columns:
            ordered_columns.append("quality")
        normalized = normalized[ordered_columns]

        return self._tm.insert(
            "yield_curve_points",
            normalized,
            designated_timestamp="observed_at",
            symbol_columns=["curve_id", "tenor_code", "source"],
        )
