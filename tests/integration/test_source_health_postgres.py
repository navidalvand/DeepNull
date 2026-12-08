"""Private source admission on disposable PostgreSQL; no provider credentials or traffic."""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, Engine, make_url, text
from sqlalchemy.exc import DBAPIError

from deepnull.domain.assets import Asset
from deepnull.storage.postgres import make_engine
from deepnull.storage.source_health import SourceAdmission, SourceHealthError, read_source_health

pytestmark = pytest.mark.integration
_ROOT = Path(__file__).resolve().parents[2]
_VIEW = "public.api_source_admissions"
_GOLD = Asset.GOLD_18K_IRR_PER_GRAM
_USD = Asset.USD_IRR_FREE
_XAU = Asset.XAUUSD_USD_PER_TROY_OZ
_DUMMY_PRIVATE = "synthetic-private-value-not-for-projection"


@dataclass(frozen=True)
class Readers:
    admin: Engine
    worker: Engine
    api: Engine
    fixture_mode: bool


def _config(conn: Connection) -> Config:
    config = Config(str(_ROOT / "alembic.ini"))
    config.attributes["connection"] = conn
    return config


@pytest.fixture(scope="module", params=[True, False], ids=["fixture", "auth-shaped"])
def readers(request: pytest.FixtureRequest) -> Iterator[Readers]:
    fixture_mode: bool = request.param
    prefix = "DEEPNULL_TEST" if fixture_mode else "DEEPNULL_TEST_AUTH"
    admin_key = "DEEPNULL_TEST_DATABASE_URL" if fixture_mode else f"{prefix}_MIGRATE_DATABASE_URL"
    conf = [
        os.getenv(key)
        for key in (admin_key, f"{prefix}_WORKER_DATABASE_URL", f"{prefix}_API_DATABASE_URL")
    ]
    if not all(conf):
        pytest.skip("Set all three dedicated disposable PostgreSQL role URLs for this cohort")
    admin_url, worker_url, api_url = [make_url(url) for url in conf if url is not None]
    pattern = (
        r"deepnull_test(?:_[a-z0-9_]+)?" if fixture_mode else r"deepnull_collectcheck_[a-z0-9_]+"
    )
    if (
        not re.fullmatch(pattern, admin_url.database or "")
        or any(
            url.database != admin_url.database
            or url.host not in ("db", "127.0.0.1", "::1", "localhost")
            for url in (admin_url, worker_url, api_url)
        )
        or [u.username for u in (admin_url, worker_url, api_url)]
        != ["deepnull_migrate", "deepnull_worker", "deepnull_api"]
    ):
        pytest.fail("Use only a disposable database with three dedicated logins")
    admin, worker, api = (make_engine(url) for url in (admin_url, worker_url, api_url))
    try:
        # Never modify an unverified physical database even if the DSN is labeled as a test.
        with admin.begin() as conn:
            assert conn.execute(
                text("SELECT current_database()=:db AND session_user='deepnull_migrate'"),
                {"db": admin_url.database},
            ).scalar_one()
            command.upgrade(_config(conn), "head")
            assert conn.execute(text("SELECT public.dn_fixture_db()")).scalar_one() is fixture_mode
        yield Readers(admin, worker, api, fixture_mode)
    finally:
        for engine in (admin, worker, api):
            engine.dispose()


def _add_source(
    conn: Connection,
    source: str,
    *,
    enabled: bool = True,
    status: str = "APPROVED",
    terms: str | None = f"https://example.invalid/{_DUMMY_PRIVATE}",
    fixture: bool = False,
) -> None:
    params = {
        "source": source,
        "name": _DUMMY_PRIVATE,
        "enabled": enabled,
        "rights": status,
        "terms": terms,
        "origin": "FIXTURE" if fixture else "AUTHENTIC",
    }
    conn.execute(
        text(
            "INSERT INTO public.source_groups(group_id,name,lineage_notes) VALUES (:source,:name,:name)"
        ),
        params,
    )
    conn.execute(
        text("""
          INSERT INTO public.sources(source_id,group_id,name,config_version,enabled,rights_status,terms_url,origin_kind)
          VALUES (:source,:source,:name,:name,:enabled,:rights,:terms,:origin)
        """),
        params,
    )


def _map(
    conn: Connection,
    source: str,
    asset: Asset = _GOLD,
    *,
    unit: str = "TMN_PER_GRAM",
    window: str = "CURRENT",
) -> None:
    # SQL timestamps stay stable across the entire test, not attached to any observation.
    span = {
        "CURRENT": ("2000-01-01T00:00:00Z", None),
        "FUTURE": ("2999-01-01T00:00:00Z", None),
        "EXPIRED": ("1999-01-01T00:00:00Z", "2000-01-01T00:00:00Z"),
    }
    start, end = span[window]
    mapping = uuid4()
    conn.execute(
        text("""
          INSERT INTO public.source_symbols
            (id,source_id,asset_id,provider_symbol,provider_unit,valid_from,valid_until,mapping_version)
          VALUES (:id,:source,:asset,:symbol,:unit,:start,:end,'synthetic-v1')
        """),
        {
            "id": mapping,
            "source": source,
            "asset": asset.value,
            "symbol": f"{_DUMMY_PRIVATE}-{mapping.hex}",
            "unit": unit,
            "start": start,
            "end": end,
        },
    )


def _delete(conn: Connection, sources: tuple[str, ...]) -> None:
    for source in sources:
        args = {"source": source}
        for table in ("source_symbols", "source_watermarks", "sources"):
            conn.execute(text(f"DELETE FROM public.{table} WHERE source_id=:source"), args)
        conn.execute(text("DELETE FROM public.source_groups WHERE group_id=:source"), args)


def test_same_session_requires_auth_role_and_physical_cohort(readers: Readers) -> None:
    with pytest.raises(SourceHealthError, match="dedicated cohort reader"):
        read_source_health(readers.api, fixture_mode=not readers.fixture_mode)
    for engine in (readers.worker, readers.admin):
        with pytest.raises(SourceHealthError):
            read_source_health(engine, fixture_mode=readers.fixture_mode)
    with pytest.raises(SourceHealthError, match="Invalid source-health cohort"):
        read_source_health(readers.api, fixture_mode=1)  # type: ignore[arg-type]


def test_projection_has_exact_acl_and_no_sensitive_columns(readers: Readers) -> None:
    with readers.api.connect() as conn:
        assert list(conn.execute(text(f"SELECT * FROM {_VIEW} LIMIT 0")).keys()) == [
            "source_id",
            "asset_ids",
            "admission",
            "rights",
        ]
    with readers.admin.connect() as conn:
        assert conn.execute(
            text("""
              SELECT c.relkind='v' AND c.reloptions @> ARRAY['security_barrier=true']::text[]
                AND r.rolname='deepnull_migrate'
              FROM pg_class c JOIN pg_roles r ON r.oid=c.relowner
              WHERE c.oid=to_regclass(:view)
            """),
            {"view": _VIEW},
        ).scalar_one()
        assert conn.execute(
            text("""
              SELECT has_table_privilege('deepnull_api',:view,'SELECT')
                AND NOT has_any_column_privilege('deepnull_api',:view,'SELECT WITH GRANT OPTION')
                AND NOT has_any_column_privilege('deepnull_worker',:view,'SELECT')
                AND NOT has_table_privilege('deepnull_api',:view,'INSERT,UPDATE,DELETE,TRUNCATE')
            """),
            {"view": _VIEW},
        ).scalar_one()
    with pytest.raises(DBAPIError) as denied_worker, readers.worker.connect() as conn:
        conn.execute(text(f"SELECT * FROM {_VIEW}"))
    assert getattr(denied_worker.value.orig, "sqlstate", None) == "42501"
    for table in (
        "sources",
        "source_groups",
        "source_symbols",
        "ingest_runs",
        "source_watermarks",
        "market_observations",
    ):
        with pytest.raises(DBAPIError) as denied_api, readers.api.connect() as conn:
            conn.execute(text(f"SELECT * FROM public.{table} LIMIT 0"))
        assert getattr(denied_api.value.orig, "sqlstate", None) == "42501"


def test_rejects_acl_drift_in_protected_and_exposed_columns(readers: Readers) -> None:
    with readers.admin.begin() as conn:
        conn.execute(text("GRANT SELECT(terms_url) ON public.sources TO deepnull_api"))
    try:
        with pytest.raises(SourceHealthError):
            read_source_health(readers.api, fixture_mode=readers.fixture_mode)
    finally:
        with readers.admin.begin() as conn:
            conn.execute(text("REVOKE SELECT(terms_url) ON public.sources FROM deepnull_api"))
    with readers.admin.begin() as conn:
        conn.execute(text(f"GRANT SELECT(source_id) ON {_VIEW} TO deepnull_worker"))
    try:
        with pytest.raises(SourceHealthError):
            read_source_health(readers.api, fixture_mode=readers.fixture_mode)
    finally:
        with readers.admin.begin() as conn:
            conn.execute(text(f"REVOKE SELECT(source_id) ON {_VIEW} FROM deepnull_worker"))
    read_source_health(readers.api, fixture_mode=readers.fixture_mode)


def test_fixture_cohort_is_explicit_and_never_uses_capture(readers: Readers) -> None:
    if readers.fixture_mode:
        expected = SourceAdmission("fixture:p01", (_GOLD, _USD, _XAU), "FIXTURE_ONLY", "FIXTURE")
        assert expected in read_source_health(readers.api, fixture_mode=True)
        archive = "fixture:archive-demo:v1"
        extra = f"fixture:qa-unreviewed-{uuid4().hex[:8]}"
        own = [extra]
        try:
            with readers.admin.begin() as conn:
                if (
                    conn.execute(
                        text("SELECT 1 FROM public.sources WHERE source_id=:id"), {"id": archive}
                    ).scalar_one_or_none()
                    is None
                ):
                    _add_source(conn, archive, status="FIXTURE", terms=None, fixture=True)
                    own.append(archive)
                _add_source(conn, extra, status="FIXTURE", terms=None, fixture=True)
                _map(conn, extra)
            loaded = read_source_health(readers.api, fixture_mode=True)
            assert loaded == (
                SourceAdmission("fixture:archive-demo:v1", (_GOLD,), "FIXTURE_ONLY", "FIXTURE"),
                expected,
            )
        finally:
            with readers.admin.begin() as conn:
                _delete(conn, tuple(own))
    else:
        assert all(
            entry.admission == "ADMITTED" and not entry.source_id.startswith("fixture:")
            for entry in read_source_health(readers.api, fixture_mode=False)
        )


@pytest.mark.parametrize("readers", [False], indirect=True, ids=["auth-shaped"])
def test_authentic_projection_tracks_admission_not_backfill_or_quota(readers: Readers) -> None:
    tag = f"qa-health-{uuid4().hex[:8]}"
    good, duplicate, retired, no_terms, disabled, malformed = (
        f"{tag}-{suffix}"
        for suffix in ("good", "duplicates", "retired", "no-terms", "disabled", "Bad")
    )
    candidates = (good, duplicate, retired, no_terms, disabled, malformed)
    try:
        with readers.admin.begin() as conn:
            for source in (good, duplicate, retired, malformed):
                _add_source(conn, source)
            _add_source(conn, no_terms, terms=None)
            _add_source(conn, disabled, enabled=False, status="DENIED")
            for source in (good, duplicate, no_terms, disabled, malformed):
                _map(conn, source)
            _map(conn, duplicate, _USD, unit="IRR_PER_USD")
            _map(conn, duplicate)  # Two distinct provider symbols, one canonical asset.
            _map(conn, duplicate, _XAU, unit="IRR_PER_USD")  # A noncanonical provider unit.
            _map(conn, retired, window="EXPIRED")
            _map(conn, retired, window="FUTURE")
        before = read_source_health(readers.api, fixture_mode=False)
        own = tuple(row for row in before if row.source_id.startswith(tag))
        assert own == (
            SourceAdmission(duplicate, (_GOLD, _USD), "ADMITTED", "APPROVED_INTERNAL"),
            SourceAdmission(good, (_GOLD,), "ADMITTED", "APPROVED_INTERNAL"),
        )
        assert set(asdict(own[0])) == {"source_id", "assets", "admission", "rights"}
        with readers.worker.begin() as conn:
            # Successful historical progress with fresh-looking timestamps, arbitrary
            # cursor/state and failures must neither improve nor degrade live health.
            conn.execute(
                text("""
                  INSERT INTO public.source_watermarks
                    (source_id,stream_key,cursor,last_event_at,last_success_at,failure_count,state)
                  VALUES (:source,'market:historical:v1',:secret,clock_timestamp(),
                    clock_timestamp(),73,:secret)
                """),
                {"source": good, "secret": _DUMMY_PRIVATE},
            )
        assert read_source_health(readers.api, fixture_mode=False) == before
        with readers.admin.begin() as conn:
            conn.execute(
                text("UPDATE public.sources SET enabled=false WHERE source_id=:id"), {"id": good}
            )
        assert all(
            row.source_id != good for row in read_source_health(readers.api, fixture_mode=False)
        )
    finally:
        with readers.admin.begin() as conn:
            _delete(conn, candidates)


@pytest.mark.parametrize("readers", [False], indirect=True, ids=["auth-shaped"])
def test_projection_is_bounded_and_never_returns_a_truncated_prefix(readers: Readers) -> None:
    candidates = tuple(f"qa-bound-{uuid4().hex}" for _ in range(61))
    try:
        with readers.admin.begin() as conn:
            for source in candidates:
                _add_source(conn, source)
                _map(conn, source)
        with pytest.raises(SourceHealthError, match="exceeded its bound"):
            read_source_health(readers.api, fixture_mode=False)
    finally:
        with readers.admin.begin() as conn:
            _delete(conn, candidates)


def test_disposable_fixture_only_downgrade(readers: Readers) -> None:
    with readers.admin.connect() as conn:
        tx = conn.begin()
        try:
            if readers.fixture_mode:
                command.downgrade(_config(conn), "p09_0008")
                assert conn.execute(text(f"SELECT to_regclass('{_VIEW}') IS NULL")).scalar_one()
                command.upgrade(_config(conn), "p09_0009")
                assert conn.execute(text(f"SELECT to_regclass('{_VIEW}') IS NOT NULL")).scalar_one()
            else:
                with pytest.raises(DBAPIError, match="Downgrade restricted to disposable"):
                    command.downgrade(_config(conn), "p09_0008")
        finally:
            tx.rollback()
    read_source_health(readers.api, fixture_mode=readers.fixture_mode)


def test_source_admission_through_actual_protected_api(
    readers: Readers, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    from deepnull.api.main import app_from_env
    from deepnull.storage import load_fixture

    synthetic_auth_id = "qa-source-api-" + uuid4().hex[:8]
    if readers.fixture_mode:
        load_fixture(readers.admin)
    else:
        with readers.admin.begin() as conn:
            _add_source(conn, synthetic_auth_id)
            _map(conn, synthetic_auth_id)
    try:
        # Dedicated credentials are generated by the disposable harness, never included in output.
        reader_value = "synthetic-source-test-reader-only"
        monkeypatch.setenv("DEEPNULL_PROFILE", "test")
        monkeypatch.setenv("DEEPNULL_FIXTURE_MODE", str(readers.fixture_mode).lower())
        monkeypatch.setenv("DEEPNULL_MODE", "COLLECT_ONLY")
        monkeypatch.setenv(
            "DEEPNULL_DATABASE_URL", readers.api.url.render_as_string(hide_password=False)
        )
        monkeypatch.setenv("DEEPNULL_READ_TOKEN", reader_value)
        monkeypatch.delenv("DEEPNULL_SOURCE_REGISTRY", raising=False)
        monkeypatch.delenv("DEEPNULL_CURSOR_KEY", raising=False)
        with TestClient(app_from_env()) as client:
            assert client.get("/v1/sources").status_code == 401
            response = client.get(
                "/v1/sources",
                headers={"Authorization": f"Bearer {reader_value}"},
                params={"asset": _GOLD.value},
            )
            assert response.status_code == 200 and _DUMMY_PRIVATE not in response.text
            report = response.json()
            by_id = {row["source_id"]: row for row in report["items"]}
            if readers.fixture_mode:
                assert report["data_mode"] == "FIXTURE" and report["status"] == "FIXTURE_ONLY"
                row = by_id["fixture:p01"]
                assert row["admission"] == "FIXTURE_ONLY" and row["rights"] == "FIXTURE"
                assert row["degradation"] == ["FIXTURE_ONLY"]
            else:
                assert report["data_mode"] == "AUTHENTIC"
                assert report["status"] == "SOURCE_HEALTH_UNAVAILABLE"
                row = by_id[synthetic_auth_id]
                assert row["admission"] == "ADMITTED" and row["rights"] == "APPROVED_INTERNAL"
                assert row["degradation"] == ["NOT_MONITORED"]
            assert row["health"] == "UNKNOWN"
            assert all(
                row[field] is None
                for field in ("observed_at", "last_success_at", "quota_status", "error_category")
            )
    finally:
        if not readers.fixture_mode:
            with readers.admin.begin() as conn:
                args = {"source": synthetic_auth_id}
                conn.execute(
                    text("DELETE FROM public.source_symbols WHERE source_id=:source"), args
                )
                conn.execute(text("DELETE FROM public.sources WHERE source_id=:source"), args)
                conn.execute(text("DELETE FROM public.source_groups WHERE group_id=:source"), args)
