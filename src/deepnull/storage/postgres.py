"""P01 PostgreSQL read/fixture vertical slice. No training or network providers."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Final, Literal, TypedDict
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import URL, Connection, Engine, create_engine, make_url, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool

SCHEMA_REVISION: Final = "p09_0016"
FIXTURE_SOURCE: Final = "fixture:p01"

# Deliberately ancient, synthetic QA points. They cannot represent today's market.
_SAMPLE: Final = (
    ("GOLD_18K_IRR_PER_GRAM", "IRR_PER_GRAM", Decimal("101.0100000001")),
    ("USD_IRR_FREE", "IRR_PER_USD", Decimal("12.34")),
    ("XAUUSD_USD_PER_TROY_OZ", "USD_PER_TROY_OZ", Decimal("3.456")),
)
_SAMPLE_TIME: Final = datetime(2000, 1, 1, 12, 0, tzinfo=UTC)


class FixtureBoundaryError(ValueError):
    """The operation was refused because this database is not a fixture target."""


class FixtureQuote(TypedDict):
    asset_id: str
    source_id: str
    unit: str
    price: str
    event_at: str
    available_at: str
    origin_kind: Literal["FIXTURE"]


class FixtureLoadResult(TypedDict):
    mode: Literal["FIXTURE"]
    source_id: str
    inserted: int


def make_engine(db_url: str | URL, *, dedicated: bool = False) -> Engine:
    """Bound connection, pool and statement wait. Never echo parameters or credentials."""
    url = make_url(db_url)
    if url.drivername not in ("postgresql", "postgresql+psycopg") or not url.database:
        raise ValueError("An explicit PostgreSQL database using the psycopg driver is required")
    # Disallow URL query parameters that would override the selected PostgreSQL
    # database, role, startup options or credentials through libpq.
    if url.query.keys() - {"sslmode", "sslrootcert", "sslcert", "sslkey", "application_name"}:
        raise ValueError("Unsupported database URL connection option")
    driver_url = url.set(drivername="postgresql+psycopg")
    connect_args = {
        "connect_timeout": 3,
        "options": "-c timezone=UTC -c statement_timeout=15000 -c lock_timeout=5000"
        " -c search_path=public,pg_catalog",
    }
    if dedicated:
        return create_engine(
            driver_url, hide_parameters=True, poolclass=NullPool, connect_args=connect_args
        )
    return create_engine(
        driver_url,
        hide_parameters=True,
        pool_size=4,
        max_overflow=0,
        pool_timeout=3,
        pool_pre_ping=True,
        connect_args=connect_args,
    )


def is_ready(engine: Engine) -> bool:
    """Schema mismatch, missing role grant or connection failure means unready."""
    try:
        with engine.connect() as conn:
            revisions: Sequence[str] = (
                conn.execute(text("SELECT version_num FROM public.api_schema_status"))
                .scalars()
                .all()
            )
            if revisions != [SCHEMA_REVISION]:
                return False
            conn.execute(text("SELECT asset_id,price FROM public.api_fixture_latest LIMIT 0"))
    except SQLAlchemyError:
        return False
    return True


def _is_api_connection_ready(conn: Connection, *, fixture_mode: bool) -> bool:
    """Attest the specific connection that will read private fixture views.

    Check both the authenticated and effective role: switching to a reader from a
    privileged session would allow the session to restore those privileges. Treat
    any role membership as unreviewed privilege; the dedicated API login needs none.
    """
    stmt = text("""
      SELECT session_user = 'deepnull_api' AND current_user = session_user
        AND NOT (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls)
        AND NOT EXISTS (SELECT FROM pg_catalog.pg_auth_members WHERE member=r.oid)
        AND current_database()=:db AND public.dn_fixture_db()=:fixture_mode
        AND NOT has_schema_privilege(current_user,'public','CREATE')
        AND NOT EXISTS (
          SELECT FROM pg_catalog.pg_namespace n WHERE n.nspname IN ('deepnull_private','deepnull_job_api')
            AND has_schema_privilege(current_user,n.oid,'CREATE,USAGE'))
        AND NOT has_database_privilege(current_user,current_database(),'CREATE')
        AND (SELECT array_agg(version_num::text) FROM public.api_schema_status)=ARRAY[CAST(:revision AS text)]
        AND NOT EXISTS (SELECT asset_id,price FROM public.api_fixture_latest WHERE false)
        AND NOT EXISTS (SELECT slot_id,forecast_status FROM public.api_fixture_forecast_ledger WHERE false)
        AND NOT EXISTS (SELECT forecast_id,invalidated_at FROM public.api_fixture_forecast_invalidations WHERE false)
        AND NOT EXISTS (SELECT source_id FROM public.api_fixture_series_sources WHERE false)
        AND NOT EXISTS (SELECT event_at,price FROM public.api_fixture_series_points WHERE false)
        AND NOT EXISTS (SELECT starts_at,open_price FROM public.api_fixture_series_bars WHERE false)
        AND NOT EXISTS (SELECT source_id,asset_ids FROM public.api_source_admissions WHERE false)
        AND NOT EXISTS (
          SELECT FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
          WHERE n.nspname IN ('public','deepnull_private','deepnull_job_api')
            AND c.relkind IN ('r','p','v','m','f','S')
            AND (c.relowner=r.oid OR
              CASE WHEN c.relkind='S' THEN
                has_sequence_privilege(current_user,c.oid,'USAGE,SELECT,UPDATE')
              WHEN n.nspname='public' AND c.relname IN (
                'api_fixture_latest','api_schema_status','api_fixture_forecast_ledger',
                'api_fixture_series_sources','api_fixture_series_points','api_fixture_series_bars',
                'api_source_admissions','api_fixture_forecast_invalidations') THEN
                has_table_privilege(current_user,c.oid,'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
                OR has_any_column_privilege(current_user,c.oid,'INSERT,UPDATE,REFERENCES')
                OR has_table_privilege(current_user,c.oid,'SELECT WITH GRANT OPTION')
              ELSE has_table_privilege(current_user,c.oid,'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
                OR has_any_column_privilege(current_user,c.oid,'SELECT,INSERT,UPDATE,REFERENCES')
              END))
      FROM pg_catalog.pg_roles r WHERE r.rolname=current_user
    """)
    return (
        conn.execute(
            stmt,
            {
                "db": conn.engine.url.database,
                "fixture_mode": fixture_mode,
                "revision": SCHEMA_REVISION,
            },
        ).scalar_one()
        is True
    )


def is_api_ready(engine: Engine, *, fixture_mode: bool) -> bool:
    """A migrated database is not necessarily a safe API connection."""
    try:
        with engine.connect() as conn:
            return _is_api_connection_ready(conn, fixture_mode=fixture_mode)
    except SQLAlchemyError:
        return False


def _check_fixture(conn: Connection) -> None:
    name = conn.engine.url.database
    if not name or not re.fullmatch(r"deepnull_(?:fixture|test(?:_[a-z0-9_]+)?)", name):
        raise FixtureBoundaryError("Fixture operation requires a dedicated fixture/test database")
    if not conn.execute(
        text("SELECT current_database()=:name AND public.dn_fixture_db()"), {"name": name}
    ).scalar_one():
        raise FixtureBoundaryError("Connected PostgreSQL database did not attest fixture scope")


def _fixture_id(key: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"urn:deepnull:p01:fixture:{key}")


def load_fixture(engine: Engine) -> FixtureLoadResult:
    """One deterministic transaction: run, three revisions and a committed cursor."""
    inserted = 0
    run = _fixture_id("run:v1")
    with engine.begin() as conn:
        _check_fixture(conn)
        # Repeated or concurrent restarts share a unique run. No mutation of history.
        prepared = conn.execute(
            text("""
            INSERT INTO public.ingest_runs
              (run_id,source_id,started_at,finished_at,status,cursor_after,counts)
            VALUES (:run,:source,:at,:at,'SUCCESS','p01-v1','{"observations": 3}')
            ON CONFLICT (run_id) DO NOTHING RETURNING run_id
            """),
            {
                "run": run,
                "source": FIXTURE_SOURCE,
                "at": _SAMPLE_TIME,
            },
        ).scalar_one_or_none()
        if prepared is not None:
            for asset, unit, value in _SAMPLE:
                key = f"p01-v1:{asset}"
                digest = hashlib.sha256(
                    f"{key}|{unit}|{value}|{_SAMPLE_TIME.isoformat()}".encode()
                ).hexdigest()
                conn.execute(
                    text("""
                    INSERT INTO public.market_observations
                      (observation_id,source_id,asset_id,run_id,event_key,revision,event_at,
                       available_at,ingested_at,availability_basis,raw_value,raw_unit,price,
                       price_unit,kind,payload_hash,quality,flags)
                    VALUES (:id,:source,:asset,:run,:key,1,:at,:at,:at,'LIVE_OBSERVED',
                       :value,:unit,:value,:unit,'QUOTE',:hash,'VALID','["FIXTURE"]')
                """),
                    {
                        "id": _fixture_id(key),
                        "source": FIXTURE_SOURCE,
                        "asset": asset,
                        "run": run,
                        "key": key,
                        "at": _SAMPLE_TIME,
                        "value": value,
                        "unit": unit,
                        "hash": digest,
                    },
                )
                inserted += 1
            conn.execute(
                text("""
                INSERT INTO public.source_watermarks
                  (source_id,stream_key,cursor,last_event_at,last_success_at,state)
                VALUES (:source,'market:fixture:v1','p01-v1',:at,:at,'COMPLETE')
            """),
                {"source": FIXTURE_SOURCE, "at": _SAMPLE_TIME},
            )
    return {"mode": "FIXTURE", "source_id": FIXTURE_SOURCE, "inserted": inserted}


def read_fixture_latest(engine: Engine) -> list[FixtureQuote]:
    with engine.connect() as conn:
        _check_fixture(conn)
        rows = conn.execute(
            text("""
            SELECT asset_id,source_id,unit,price,event_at,available_at,origin_kind
            FROM public.api_fixture_latest ORDER BY asset_id
        """)
        )
        return [
            FixtureQuote(
                asset_id=r.asset_id,
                source_id=r.source_id,
                unit=r.unit,
                price=format(r.price, "f"),
                event_at=r.event_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                available_at=r.available_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                origin_kind="FIXTURE",
            )
            for r in rows
        ]
