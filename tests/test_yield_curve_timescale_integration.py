import os
import re
import sys
from contextlib import contextmanager
from urllib.parse import quote, urlencode
from unittest.mock import MagicMock
from uuid import uuid4

import pandas as pd
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.dialects import postgresql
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


def _validate_disposable_url(test_url: URL, normal_url: URL) -> None:
    if test_url.get_backend_name() != "postgresql" or not test_url.host or not test_url.database:
        raise ValueError("TRADEDB_YIELD_CURVE_TEST_URL must identify a disposable host and database")
    if test_url.database.casefold() == (normal_url.database or "").split("?", 1)[0].casefold():
        raise ValueError("TRADEDB_YIELD_CURVE_TEST_URL must not target the normal configured database")
    if {"host", "hostaddr", "port", "dbname", "service", "servicefile"} & set(test_url.query):
        raise ValueError("Connection target overrides are not allowed in TRADEDB_YIELD_CURVE_TEST_URL")


def _require_timescale_extension(engine) -> None:
    with engine.connect() as conn:
        installed = conn.execute(
            text("SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_extension WHERE extname = 'timescaledb')")
        ).scalar_one()
    if not installed:
        raise RuntimeError("The disposable database must already have the TimescaleDB extension installed")


@contextmanager
def _disposable_schema(engine):
    schema = f"yield_curve_it_{uuid4().hex}"
    quoted = engine.dialect.identifier_preparer.quote_identifier(schema)
    with engine.begin() as conn:
        conn.execute(text(f"CREATE SCHEMA {quoted}"))
        schema_oid = conn.execute(
            text("SELECT oid FROM pg_catalog.pg_namespace WHERE nspname = :schema"), {"schema": schema}
        ).scalar_one()
    try:
        yield schema
    finally:
        with engine.begin() as conn:
            current_oid = conn.execute(
                text("SELECT oid FROM pg_catalog.pg_namespace WHERE nspname = :schema"), {"schema": schema}
            ).scalar_one_or_none()
            if current_oid != schema_oid:
                raise RuntimeError("Disposable schema identity changed; refusing cleanup")
            conn.execute(text(f"DROP SCHEMA {quoted} CASCADE"))


def _build_config_from_url(test_url: URL, schema: str | None) -> dict:
    query = dict(test_url.query or {})
    db_name = test_url.database
    if query:
        db_name = f"{db_name}?{urlencode(query, doseq=True)}"
    cfg = dict(tradedb_config.CONFIG)
    cfg.update(
        {
            "username": quote(test_url.username, safe="") if test_url.username is not None else None,
            "password": quote(test_url.password, safe="") if test_url.password is not None else None,
            "sqlhost": f"[{test_url.host}]" if ":" in test_url.host else test_url.host,
            "sqlport": str(test_url.port or 5432),
            "sqldbname": db_name,
        }
    )
    if schema:
        cfg["timescale_schema"] = schema
    return cfg


def _qualified_table(schema: str | None, table_name: str) -> str:
    quote = postgresql.dialect().identifier_preparer.quote_identifier
    if not schema:
        return quote(table_name)
    return f"{quote(schema)}.{quote(table_name)}"


class _FakeSchemaEngine:
    def __init__(self, *, create_fails=False, replacement_oid=None, timescale_installed=True):
        self.dialect = postgresql.dialect()
        self.events = []
        self.created = False
        self.create_fails = create_fails
        self.replacement_oid = replacement_oid
        self.timescale_installed = timescale_installed

    def connect(self):
        return self.begin()

    def begin(self):
        engine = self

        class Transaction:
            def __enter__(self):
                engine.events.append(("begin", None))
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                engine.events.append(("rollback" if exc_type else "commit", None))

            def execute(self, statement, params=None):
                sql = str(statement)
                engine.events.append((sql, params))
                if sql.startswith("CREATE SCHEMA"):
                    if engine.create_fails:
                        raise RuntimeError("schema already exists")
                    engine.created = True
                result = MagicMock()
                oid = 42 if engine.replacement_oid is None or not engine.created else engine.replacement_oid
                if sql.startswith("SELECT oid") and sum(event[0].startswith("SELECT oid") for event in engine.events) == 1:
                    oid = 42
                result.scalar_one.return_value = engine.timescale_installed if sql.startswith("SELECT EXISTS") else oid
                result.scalar_one_or_none.return_value = oid
                return result

        return Transaction()

    def dispose(self):
        self.events.append(("dispose", None))


def test_disposable_schema_creation_and_cleanup_are_safe():
    engine = _FakeSchemaEngine()
    with _disposable_schema(engine) as schema:
        assert re.fullmatch(r"yield_curve_it_[0-9a-f]{32}", schema)
        assert len(schema.encode("utf-8")) < 63
        assert engine.events[-1][0] == "commit"
    statements = [event[0] for event in engine.events]
    assert f'CREATE SCHEMA "{schema}"' in statements
    assert f'DROP SCHEMA "{schema}" CASCADE' in statements
    assert statements.index(f'CREATE SCHEMA "{schema}"') < statements.index(f'DROP SCHEMA "{schema}" CASCADE')


def test_disposable_schema_never_drops_if_create_fails():
    engine = _FakeSchemaEngine(create_fails=True)
    with pytest.raises(RuntimeError, match="already exists"):
        with _disposable_schema(engine):
            pytest.fail("uncreated schema must not be used")
    assert not any(event[0].startswith("DROP SCHEMA") for event in engine.events)


def test_disposable_schema_never_drops_a_replacement():
    engine = _FakeSchemaEngine(replacement_oid=43)
    with pytest.raises(RuntimeError, match="schema"):
        with _disposable_schema(engine):
            pass
    assert not any(event[0].startswith("DROP SCHEMA") for event in engine.events)


def test_disposable_url_rejects_normal_database_even_with_different_user_and_schema():
    normal = make_url("postgresql://normal:password@db.example:5432/production")
    test = make_url("postgresql://other:password@db.example/production?options=-csearch_path%3Ddisposable")
    with pytest.raises(ValueError, match="normal configured database"):
        _validate_disposable_url(test, normal)


@pytest.mark.parametrize("override", ["host", "hostaddr", "port", "dbname", "service", "servicefile"])
def test_disposable_url_rejects_connection_target_overrides(override):
    normal = make_url("postgresql://user@db.example/production")
    test = make_url(f"postgresql://user@db.example/disposable?{override}=production")
    with pytest.raises(ValueError, match="overrides"):
        _validate_disposable_url(test, normal)


def test_qualified_table_quotes_identifiers():
    assert _qualified_table('schema"x', 'table"y') == '"schema""x"."table""y"'


def test_disposable_database_requires_preinstalled_timescale():
    engine = _FakeSchemaEngine(timescale_installed=False)
    with pytest.raises(RuntimeError, match="already have"):
        _require_timescale_extension(engine)
    assert not any(event[0].startswith("CREATE") for event in engine.events)


def test_disposable_config_preserves_connection_target_with_reserved_credentials():
    test_url = URL.create(
        "postgresql", username="test@user", password="a@b/?c", host="::1", database="disposable",
        query={"options": "-csearch_path=yield_curve_it_test,public"},
    )
    config = _build_config_from_url(test_url, "yield_curve_it_test")
    reconstructed = make_url(
        f"postgresql://{config['username']}:{config['password']}@{config['sqlhost']}:"
        f"{config['sqlport']}/{config['sqldbname']}"
    )
    assert reconstructed.username == test_url.username
    assert reconstructed.password == test_url.password
    assert reconstructed.host == test_url.host
    assert reconstructed.database == test_url.database
    assert reconstructed.query == test_url.query


def test_integration_creates_schema_before_manager_setup_and_cleans_on_failure(monkeypatch):
    module = sys.modules[__name__]
    engine = _FakeSchemaEngine()
    engine_urls = []
    monkeypatch.setenv("TRADEDB_YIELD_CURVE_TEST_URL", f"postgresql://tester:pw@db.example/disposable?currentSchema={'x' * 63}")
    monkeypatch.setattr(module, "_configured_db_url", lambda: make_url("postgresql://normal@db.example/production"))
    monkeypatch.setattr(module, "create_engine", lambda url: engine_urls.append(url) or engine)

    class FakeManager:
        _instance = None
        _sql_manager = None
        _timescale_manager = None

        def __init__(self):
            self._sm = MagicMock()
            self._tm = MagicMock()

        def initialize(self):
            assert engine.events[-1][0] == "commit"
            schema = tradedb_config.CONFIG["timescale_schema"]
            options = make_url(f"postgresql://host/{tradedb_config.CONFIG['sqldbname']}").query["options"]
            assert re.fullmatch(r"yield_curve_it_[0-9a-f]{32}", schema)
            assert options == f"-csearch_path={schema},public"
            raise RuntimeError("setup failed")

    monkeypatch.setattr(module, "YieldCurveManager", FakeManager)
    with pytest.raises(RuntimeError, match="setup failed"):
        test_yield_curve_upsert_and_latest_snapshot_requires_disposable_url(monkeypatch)
    assert engine_urls[0].drivername == "postgresql+psycopg"
    assert any(event[0].startswith("DROP SCHEMA") for event in engine.events)


@pytest.mark.integration
def test_yield_curve_upsert_and_latest_snapshot_requires_disposable_url(monkeypatch):
    test_url_raw = os.getenv("TRADEDB_YIELD_CURVE_TEST_URL")
    if not test_url_raw:
        pytest.skip("Set TRADEDB_YIELD_CURVE_TEST_URL to run disposable integration test")

    test_url = make_url(test_url_raw)
    normal_url = _configured_db_url()
    _validate_disposable_url(test_url, normal_url)
    query = dict(test_url.query or {})
    query.pop("currentSchema", None)
    query.pop("options", None)
    if test_url.drivername == "postgresql":
        test_url = test_url.set(drivername="postgresql+psycopg")
    cleanup_engine = create_engine(test_url.set(query=query))
    try:
        _require_timescale_extension(cleanup_engine)
        with _disposable_schema(cleanup_engine) as schema:
            isolated_url = test_url.set(query={**query, "options": f"-csearch_path={schema},public"})
            config = _build_config_from_url(isolated_url, schema)
            for key, value in config.items():
                monkeypatch.setitem(tradedb_config.CONFIG, key, value)
            monkeypatch.setattr(YieldCurveManager, "_instance", None)
            monkeypatch.setattr(YieldCurveManager, "_sql_manager", None)
            monkeypatch.setattr(YieldCurveManager, "_timescale_manager", None)

            manager = YieldCurveManager()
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
                corrected = pd.concat([payload, payload], ignore_index=True)
                corrected.loc[1, "yield_value"] = 0.041
                manager.upsert_points(curve_code, corrected)

                latest = manager.read_latest(curve_code)
                assert len(latest) == 1
                assert latest.iloc[0]["yield_value"] == pytest.approx(0.041)
                assert "tenor_days" in latest.columns and "ingested_at" in latest.columns
                assert latest.index.get_level_values("observed_at").tz is None
                assert manager.read_latest(curve_code, tenors=[]).empty
                assert manager.read_range(curve_code, tenors=[]).empty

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
    finally:
        cleanup_engine.dispose()

