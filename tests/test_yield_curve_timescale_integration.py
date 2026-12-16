import os
from urllib.parse import parse_qs, urlencode
from uuid import uuid4

import pandas as pd
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url

from trade_database_manager import config as tradedb_config
from trade_database_manager.manager.yield_curve import (
    CurveType,
    IssuerType,
    YieldCurveDefinition,
    YieldCurveManager,
)


def _configured_db_url() -> URL:
    cfg = tradedb_config.CONFIG
    return URL.create(
        "postgresql",
        username=cfg.get("username"),
        password=cfg.get("password"),
        host=cfg.get("sqlhost"),
        port=int(cfg.get("sqlport")),
        database=cfg.get("sqldbname"),
    )


def _canonical_url(url: URL) -> tuple:
    return (
        url.username,
        url.password,
        url.host,
        url.port,
        url.database,
        tuple(sorted((url.query or {}).items())),
    )


def _schema_from_url(test_url: URL) -> str | None:
    current_schema = test_url.query.get("currentSchema")
    if current_schema:
        return str(current_schema).strip()
    options = test_url.query.get("options")
    if not options:
        return None
    parsed = parse_qs(str(options), keep_blank_values=False)
    if "search_path" in parsed and parsed["search_path"]:
        return parsed["search_path"][0].strip()
    marker = "search_path="
    if marker not in str(options):
        return None
    return str(options).split(marker, maxsplit=1)[1].split()[0].strip()


def _build_config_from_url(test_url: URL, schema: str | None) -> dict:
    query = dict(test_url.query or {})
    db_name = test_url.database
    if query:
        db_name = f"{db_name}?{urlencode(query)}"
    cfg = dict(tradedb_config.CONFIG)
    cfg.update(
        {
            "username": test_url.username,
            "password": test_url.password,
            "sqlhost": test_url.host,
            "sqlport": str(test_url.port or 5432),
            "sqldbname": db_name,
        }
    )
    if schema:
        cfg["timescale_schema"] = schema
    return cfg


def _qualified_table(schema: str | None, table_name: str) -> str:
    if not schema:
        return f'"{table_name}"'
    return f'"{schema}"."{table_name}"'


@pytest.mark.integration
def test_yield_curve_upsert_and_latest_snapshot_requires_disposable_url(monkeypatch):
    test_url_raw = os.getenv("TRADEDB_YIELD_CURVE_TEST_URL")
    if not test_url_raw:
        pytest.skip("Set TRADEDB_YIELD_CURVE_TEST_URL to run disposable integration test")

    test_url = make_url(test_url_raw)
    normal_url = _configured_db_url()
    if _canonical_url(test_url) == _canonical_url(normal_url):
        raise ValueError("TRADEDB_YIELD_CURVE_TEST_URL must not equal the normal configured database URL")

    same_database = (
        test_url.host == normal_url.host
        and (test_url.port or 5432) == (normal_url.port or 5432)
        and test_url.database == normal_url.database
    )
    disposable_schema = _schema_from_url(test_url)
    if same_database and not disposable_schema:
        raise ValueError(
            "TRADEDB_YIELD_CURVE_TEST_URL must point to a disposable database or set a disposable schema "
            "(currentSchema or options=...search_path=...)."
        )

    schema = f"{(disposable_schema or 'yield_curve_it').replace('-', '_')}_{uuid4().hex[:8]}"
    query = dict(test_url.query or {})
    query["options"] = f"-csearch_path={schema}"
    isolated_url = test_url.set(query=query)
    config = _build_config_from_url(isolated_url, schema)

    for key, value in config.items():
        monkeypatch.setitem(tradedb_config.CONFIG, key, value)
    YieldCurveManager._instance = None
    YieldCurveManager._sql_manager = None
    YieldCurveManager._timescale_manager = None

    manager = YieldCurveManager()
    cleanup_engine = create_engine(isolated_url)
    try:
        manager.initialize()

        curve_code = f"IT_GOV_{uuid4().hex[:8].upper()}"
        definition = YieldCurveDefinition(
            code=curve_code,
            name="Integration Government Curve",
            country_code="US",
            issuer_type=IssuerType.SOVEREIGN,
            currency="USD",
            curve_type=CurveType.PAR,
            source="integration_provider",
            timezone="America/New_York",
        )
        manager.upsert_curve(definition)
        payload = pd.DataFrame(
            [{"observed_at": pd.Timestamp("2026-12-15 16:00:00"), "tenor_code": "5Y", "yield_value": 0.0425}]
        )
        manager.upsert_points(curve_code, payload)
        corrected = payload.copy()
        corrected.loc[0, "yield_value"] = 0.041
        manager.upsert_points(curve_code, corrected)

        latest = manager.read_latest(curve_code)
        assert len(latest) == 1
        assert latest.iloc[0]["yield_value"] == pytest.approx(0.041)

        sql_manager = manager._sm
        curve_row = sql_manager.read_data("yield_curves", filter_fields={"code": [curve_code]}).iloc[0]
        curve_id = int(curve_row["curve_id"])

        with sql_manager.engine.connect() as conn:
            row_count = conn.execute(
                text(
                    f"""
                    SELECT COUNT(*) AS c
                    FROM {_qualified_table(schema, "yield_curve_points")}
                    WHERE curve_id = :curve_id AND tenor_code = :tenor_code AND source = :source AND observed_at = :observed_at
                    """
                ),
                {
                    "curve_id": curve_id,
                    "tenor_code": "5Y",
                    "source": "integration_provider",
                    "observed_at": pd.Timestamp("2026-12-15 16:00:00"),
                },
            ).scalar_one()
        assert int(row_count) == 1
    finally:
        manager._sm.engine.dispose()
        manager._tm._engine.dispose()
        with cleanup_engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        cleanup_engine.dispose()

