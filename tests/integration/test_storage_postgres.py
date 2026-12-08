"""Use the real PostgreSQL server; no sqlite, monkeypatching of SQL or silent passes."""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, Engine, create_engine, event, make_url, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from deepnull.storage import (
    FixtureBoundaryError,
    is_api_ready,
    is_ready,
    load_fixture,
    make_engine,
    read_fixture_latest,
)

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def db() -> Iterator[Engine]:
    url = os.getenv("DEEPNULL_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set DEEPNULL_TEST_DATABASE_URL to execute real PostgreSQL integration")
    if not re.fullmatch(r"deepnull_test(?:_[a-z0-9_]+)?", make_url(url).database or ""):
        pytest.fail("Integration tests require a dedicated deepnull_test database")
    engine = make_engine(url)
    try:
        config = Config(str(ROOT / "alembic.ini"))
        with engine.begin() as conn:
            config.attributes["connection"] = conn
            command.upgrade(config, "head")
        yield engine
    finally:
        engine.dispose()


@contextmanager
def isolated(db: Engine) -> Iterator[Connection]:
    with db.connect() as conn, conn.begin() as transaction:
        try:
            yield conn
        finally:
            transaction.rollback()


def test_g1_ready_and_rollback_at_last_write(db: Engine) -> None:
    assert is_ready(db)
    # The module fixture enforces a disposable database name before any DDL.
    # Reset it through the real migration path so this test works in any suite order.
    config = Config(str(ROOT / "alembic.ini"))
    with db.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "base")
        command.upgrade(config, "head")
        assert conn.execute(text("SELECT count(*) FROM market_observations")).scalar_one() == 0

    def fail_commit(*args: object) -> None:
        raise RuntimeError("fixture-transaction-rollback-test")

    event.listen(db, "commit", fail_commit)
    try:
        with pytest.raises(RuntimeError, match="rollback-test"):
            load_fixture(db)
    finally:
        event.remove(db, "commit", fail_commit)
    with db.connect() as conn:
        for table in ("ingest_runs", "market_observations", "source_watermarks"):
            assert conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one() == 0


def test_g1_fixture_roundtrip_and_concurrent_idempotency(db: Engine) -> None:
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: load_fixture(db), range(8)))
    assert all(r["source_id"] == "fixture:p01" and r["mode"] == "FIXTURE" for r in results)
    assert sum(r["inserted"] for r in results) in (0, 3)  # may have already been loaded
    assert load_fixture(db)["inserted"] == 0
    quotes = read_fixture_latest(db)
    assert [(r["asset_id"], r["price"]) for r in quotes] == [
        ("GOLD_18K_IRR_PER_GRAM", "101.0100000001"),
        ("USD_IRR_FREE", "12.3400000000"),
        ("XAUUSD_USD_PER_TROY_OZ", "3.4560000000"),
    ]
    assert all(
        r["available_at"] == r["event_at"] == "2000-01-01T12:00:00Z"
        and r["origin_kind"] == "FIXTURE"
        for r in quotes
    )
    with db.connect() as conn:
        assert (
            conn.execute(
                text(
                    "SELECT cursor FROM source_watermarks WHERE source_id='fixture:p01' AND stream_key='market:fixture:v1'"
                )
            ).scalar_one()
            == "p01-v1"
        )


@pytest.mark.parametrize(
    "column,value",
    [
        ("price", "'-1'::numeric"),
        ("price", "'NaN'::numeric"),
        ("price_unit", "'IRR_PER_USD'"),
        ("raw_value", "'NaN'::numeric"),
        ("quality", "'UNVERIFIED'"),
        ("revision", "0"),
        ("availability_basis", "'INVENTED'"),
        ("flags", "'{}'::jsonb"),
        ("available_at", "ingested_at - interval '1 second'"),
        ("event_at", "'infinity'::timestamptz"),
        ("payload_hash", "'not-a-hash'"),
        ("run_id", "'00000000-0000-0000-0000-000000000000'::uuid"),
    ],
)
def test_db_rejects_bad_observations(db: Engine, column: str, value: str) -> None:
    load_fixture(db)
    columns = [
        "observation_id",
        "source_id",
        "asset_id",
        "run_id",
        "event_key",
        "revision",
        "event_at",
        "available_at",
        "ingested_at",
        "availability_basis",
        "raw_value",
        "raw_unit",
        "price",
        "price_unit",
        "kind",
        "payload_hash",
        "quality",
        "flags",
    ]
    replacements = {"observation_id": ":id", "event_key": ":key", column: value}
    statement = text(
        "INSERT INTO market_observations ("
        + ",".join(columns)
        + ") SELECT "
        + ",".join(replacements.get(c, c) for c in columns)
        + " FROM market_observations WHERE asset_id='GOLD_18K_IRR_PER_GRAM' LIMIT 1"
    )
    with isolated(db) as conn, pytest.raises(IntegrityError):
        conn.execute(statement, {"id": uuid4(), "key": uuid4().hex})


def test_db_revision_filter_does_not_resurrect_invalid_quote(db: Engine) -> None:
    load_fixture(db)
    columns = [
        "observation_id",
        "source_id",
        "asset_id",
        "run_id",
        "event_key",
        "revision",
        "event_at",
        "available_at",
        "ingested_at",
        "availability_basis",
        "raw_value",
        "raw_unit",
        "price",
        "price_unit",
        "kind",
        "payload_hash",
        "quality",
        "flags",
    ]
    repl = {
        "observation_id": ":id",
        "revision": "revision+1",
        "quality": "'QUARANTINED'",
        "payload_hash": ":hash",
    }
    stmt = text(
        "INSERT INTO market_observations ("
        + ",".join(columns)
        + ") SELECT "
        + ",".join(repl.get(c, c) for c in columns)
        + " FROM market_observations WHERE asset_id='GOLD_18K_IRR_PER_GRAM' AND revision=1"
    )
    with isolated(db) as conn:
        conn.execute(stmt, {"id": uuid4(), "hash": "b" * 64})
        assert (
            conn.execute(
                text(
                    "SELECT count(*) FROM api_fixture_latest WHERE asset_id='GOLD_18K_IRR_PER_GRAM'"
                )
            ).scalar_one()
            == 0
        )


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE market_observations SET revision=revision WHERE false",
        "DELETE FROM ingest_runs WHERE false",
        "TRUNCATE market_observations CASCADE",
    ],
)
def test_db_immutable_ledgers(db: Engine, statement: str) -> None:
    with isolated(db) as conn, pytest.raises(DBAPIError, match="immutable ledger") as error:
        conn.execute(text(statement))
    assert getattr(error.value.orig, "sqlstate", None) == "55000"


def test_fixture_db_rejects_authentic_source(db: Engine) -> None:
    with isolated(db) as conn, pytest.raises(IntegrityError):
        conn.execute(
            text("""INSERT INTO sources(source_id,group_id,name,config_version,rights_status,origin_kind)
          VALUES ('test-genuine-source','fixture:p01','test','v1','UNKNOWN','AUTHENTIC')""")
        )


def test_symbol_mapping_nonoverlap(db: Engine) -> None:
    sql = text("""INSERT INTO source_symbols
      (id,source_id,asset_id,provider_symbol,provider_unit,valid_from,valid_until,mapping_version)
      VALUES (:id,'fixture:p01','USD_IRR_FREE',:symbol,'IRR_PER_USD',:start,:end,:version)""")
    sym = uuid4().hex
    with isolated(db) as conn:
        for start, end, version in (
            ("2000-01-01", "2000-02-01", "1"),
            ("2000-02-01", "2000-03-01", "2"),
        ):
            conn.execute(
                sql, {"id": uuid4(), "symbol": sym, "start": start, "end": end, "version": version}
            )
        with pytest.raises(IntegrityError):
            conn.execute(
                sql,
                {
                    "id": uuid4(),
                    "symbol": sym,
                    "start": "2000-01-31",
                    "end": "2000-02-02",
                    "version": "3",
                },
            )


def test_api_is_scoped_to_allowlisted_views(db: Engine) -> None:
    with db.connect() as conn:
        if not conn.execute(
            text("SELECT EXISTS(SELECT FROM pg_roles WHERE rolname='deepnull_api')")
        ).scalar_one():
            pytest.skip("Provision deepnull_api before migration to run role checks")
        for table in (
            "market_observations",
            "sources",
            "ingest_runs",
            "source_watermarks",
            "alembic_version",
        ):
            assert not conn.execute(
                text(
                    "SELECT has_table_privilege('deepnull_api',:table,'SELECT,INSERT,UPDATE,DELETE')"
                ),
                {"table": table},
            ).scalar_one()
        for view in ("api_fixture_latest", "api_schema_status"):
            assert conn.execute(
                text("SELECT has_table_privilege('deepnull_api',:view,'SELECT')"), {"view": view}
            ).scalar_one()
            assert not conn.execute(
                text("SELECT has_table_privilege('deepnull_api',:view,'INSERT,UPDATE,DELETE')"),
                {"view": view},
            ).scalar_one()


@pytest.mark.parametrize(
    "url",
    [
        "sqlite://",
        "postgresql+asyncpg://host/db",
        "postgresql://host",
        "postgresql://host/test?options=abc",
    ],
)
def test_driver_and_dsn_scope(url: str) -> None:
    with pytest.raises(ValueError):
        make_engine(url)


def test_migration_rollback_empty_disposable_only(db: Engine) -> None:
    # No destructive operations on a database with stored market data. Verify reversible
    # DDL in an ordinary transaction and roll it back instead, preserving all rows.
    config = Config(str(ROOT / "alembic.ini"))
    with db.connect() as conn, conn.begin() as transaction:
        config.attributes["connection"] = conn
        command.downgrade(config, "base")
        assert conn.execute(
            text("SELECT to_regclass('public.market_observations') IS NULL")
        ).scalar_one()
        command.upgrade(config, "head")
        assert conn.execute(text("SELECT count(*) FROM market_observations")).scalar_one() == 0
        transaction.rollback()
    assert is_ready(db)


@pytest.mark.parametrize("name", ["deepnull_authentic", "deepnull_test_other_connection"])
def test_fixture_blocks_wrong_physical_database(db: Engine, name: str) -> None:
    # A connection proxy/driver may route to a different DB than the requested
    # name. Exercise both guards with a real server connection, not mocked SQL.
    actual_url = db.url.set(drivername="postgresql").render_as_string(hide_password=False)
    wrong = create_engine(db.url.set(database=name), creator=lambda: psycopg.connect(actual_url))
    try:
        with pytest.raises(FixtureBoundaryError):
            read_fixture_latest(wrong)
        with pytest.raises(FixtureBoundaryError):
            load_fixture(wrong)
    finally:
        wrong.dispose()


def test_not_ready_with_other_schema_or_unreadable_view(
    db: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("deepnull.storage.postgres.SCHEMA_REVISION", "future_revision")
    assert not is_ready(db)
    # A nonexistent database fails connection readiness; app does not leak DB details.
    unavailable = make_engine(
        db.url.set(database=f"dn_missing_{uuid4().hex}").render_as_string(hide_password=False)
    )
    try:
        assert not is_ready(unavailable)
        assert not is_api_ready(unavailable, fixture_mode=True)
    finally:
        unavailable.dispose()


def test_migration_role_is_not_safe_for_serving(db: Engine) -> None:
    assert is_ready(db)
    assert not is_api_ready(db, fixture_mode=True)


def test_api_attestation_both_database_profiles(db: Engine) -> None:
    # CI can supply the actual API credentials. Real negative checks must not
    # run as a migration superuser using SET ROLE.
    api_url = os.getenv("DEEPNULL_TEST_API_DATABASE_URL")
    if not api_url:
        pytest.skip("Set DEEPNULL_TEST_API_DATABASE_URL to verify authenticated API login")
    if make_url(api_url).database != db.url.database:
        pytest.fail("API integration DSN must name the same dedicated test database")
    api = make_engine(api_url)
    try:
        assert is_api_ready(api, fixture_mode=True)
        assert not is_api_ready(api, fixture_mode=False)
        # A misconfigured API grant breaks readiness even for the correctly named login.
        with db.begin() as conn:
            conn.execute(text("GRANT SELECT(price) ON market_observations TO deepnull_api"))
        try:
            assert not is_api_ready(api, fixture_mode=True)
        finally:
            with db.begin() as conn:
                conn.execute(text("REVOKE SELECT(price) ON market_observations FROM deepnull_api"))
        assert is_api_ready(api, fixture_mode=True)
    finally:
        api.dispose()
