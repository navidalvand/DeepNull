"""Disable-only audit and ingest barrier using only disposable native PostgreSQL."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from queue import Queue
from time import monotonic, sleep
from uuid import UUID, uuid4

import psycopg
import pytest
from sqlalchemy import Connection, Engine, create_engine, make_url, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

from deepnull.operations.source_ops import (
    SourceDisableError,
    SourceVersionMismatch,
    disable_market_source,
)
from deepnull.storage.postgres import SCHEMA_REVISION, make_engine

pytestmark = pytest.mark.integration
_LEDGER = "deepnull_private.market_source_disable_events"
_FUNCTION = "deepnull_private.disable_market_source"
_CONFIG = "a" * 64
_REASON = "c" * 64
_STREAM = "quote:opscheck-v1"
_GOLD = "GOLD_18K_IRR_PER_GRAM"


@dataclass(frozen=True)
class _Roles:
    owner: Engine
    worker: Engine
    api: Engine
    fixture_mode: bool


@contextmanager
def _profile(*, fixture_mode: bool) -> Iterator[_Roles]:
    prefix = "DEEPNULL_TEST" if fixture_mode else "DEEPNULL_TEST_AUTH"
    owner_var = "DEEPNULL_TEST_DATABASE_URL" if fixture_mode else f"{prefix}_MIGRATE_DATABASE_URL"
    conf = (
        os.getenv(owner_var),
        os.getenv(f"{prefix}_WORKER_DATABASE_URL"),
        os.getenv(f"{prefix}_API_DATABASE_URL"),
    )
    if not all(conf):
        pytest.skip("Set all three dedicated disposable database role URLs for this cohort")
    urls = [make_url(url) for url in conf if url is not None]
    pattern = (
        r"deepnull_test(?:_[a-z0-9_]+)?" if fixture_mode else r"deepnull_collectcheck_[a-z0-9_]+"
    )
    if (
        re.fullmatch(pattern, urls[0].database or "") is None
        or any(
            url.database != urls[0].database
            or url.host not in ("db", "127.0.0.1", "::1", "localhost")
            for url in urls
        )
        or [u.username for u in urls] != ["deepnull_migrate", "deepnull_worker", "deepnull_api"]
    ):
        pytest.fail("Only dedicated disposable database hosts, names and role logins are allowed")
    owner, worker, api = (make_engine(url, dedicated=True) for url in urls)
    try:
        # The checks session provisions and migrates; this test never provisions
        # roles or migrates any database, even with misleading configured URLs.
        with owner.connect() as conn:
            assert (
                conn.execute(
                    text("""
                SELECT current_database()=:database AND public.dn_fixture_db()=:fixture
                  AND session_user='deepnull_migrate' AND current_user=session_user
                  AND (SELECT array_agg(version_num::text) FROM public.alembic_version)
                      = ARRAY[CAST(:revision AS text)]
                  AND pg_catalog.to_regprocedure(
                    'deepnull_private.disable_market_source(text,text,text)') IS NOT NULL
                """),
                    {
                        "database": urls[0].database,
                        "fixture": fixture_mode,
                        "revision": SCHEMA_REVISION,
                    },
                ).scalar_one()
                is True
            )
        yield _Roles(owner, worker, api, fixture_mode)
    finally:
        for engine in (owner, worker, api):
            engine.dispose()


@pytest.fixture(scope="module", params=[False, True], ids=["auth-shaped", "fixture"])
def roles(request: pytest.FixtureRequest) -> Iterator[_Roles]:
    with _profile(fixture_mode=request.param) as cohort:
        yield cohort


@pytest.fixture(scope="module")
def auth() -> Iterator[_Roles]:
    with _profile(fixture_mode=False) as cohort:
        yield cohort


def _source(conn: Connection, *, config: str = _CONFIG, enabled: bool = True) -> str:
    source = f"dn-opscheck-{uuid4().hex[:16]}"
    conn.execute(
        text("""
          INSERT INTO public.source_groups(group_id,name,lineage_notes)
          VALUES (:source,'ephemeral signed PostgreSQL QA','synthetic; not a licensed provider')
        """),
        {"source": source},
    )
    conn.execute(
        text("""
          INSERT INTO public.sources
            (source_id,group_id,name,config_version,enabled,rights_status,terms_url,origin_kind)
          VALUES (:source,:source,'synthetic QA',:version,:enabled,'APPROVED',
                  'https://example.invalid/synthetic-tests-not-provider-terms','AUTHENTIC')
        """),
        {"source": source, "version": config, "enabled": enabled},
    )
    return source


def _epoch(conn: Connection, source: str) -> UUID:
    mapping = uuid4()
    conn.execute(
        text("""
          INSERT INTO public.source_symbols
            (id,source_id,asset_id,provider_symbol,provider_unit,valid_from,mapping_version)
          VALUES (:mapping,:source,:gold,'synthetic-gold','TMN_PER_GRAM',
                  clock_timestamp()-interval '10 minutes','qa-v1')
        """),
        {"mapping": mapping, "source": source, "gold": _GOLD},
    )
    conn.execute(
        text("""
          INSERT INTO deepnull_private.market_live_admission_epochs
            (source_id,stream_key,generation,state,source_config_sha256,rights_evidence_sha256,
             mapping_id,max_event_age_seconds)
          VALUES (:source,:stream,1,'APPROVED',:config,:rights,:mapping,45)
        """),
        {
            "mapping": mapping,
            "source": source,
            "stream": _STREAM,
            "config": _CONFIG,
            "rights": "b" * 64,
        },
    )
    return mapping


def _run(conn: Connection, source: str) -> UUID:
    assert conn.execute(text("SELECT session_user")).scalar_one() == "deepnull_worker"
    run = uuid4()
    conn.execute(
        text("""
          INSERT INTO public.ingest_runs
            (run_id,source_id,started_at,finished_at,status,counts)
          VALUES (:run,:source,statement_timestamp(),statement_timestamp(),'SUCCESS',
                  jsonb_build_object('source_config_version',CAST(:version AS text)))
        """),
        {"run": run, "source": source, "version": _CONFIG},
    )
    return run


def _observation(conn: Connection, source: str, run: UUID) -> UUID:
    obs = uuid4()
    conn.execute(
        text("""
          INSERT INTO public.market_observations
            (observation_id,source_id,asset_id,run_id,event_key,revision,event_at,available_at,
             ingested_at,availability_basis,raw_value,raw_unit,price,price_unit,kind,payload_hash,quality)
          VALUES (:obs,:source,:asset,:run,'explicitly-synthetic-qa-key',1,
                  statement_timestamp()-interval '2 hours',statement_timestamp(),statement_timestamp(),
                  'UNKNOWN',3.4,'IRR_PER_GRAM',3.4,'IRR_PER_GRAM','QUOTE',:sha,'VALID')
        """),
        {"obs": obs, "source": source, "asset": _GOLD, "run": run, "sha": "d" * 64},
    )
    return obs


def _enabled(conn: Connection, source: str) -> bool:
    return conn.execute(
        text("SELECT enabled FROM public.sources WHERE source_id=:source"),
        {"source": source},
    ).scalar_one()


def _count(conn: Connection, source: str) -> int:
    return conn.execute(
        text(f"SELECT count(*) FROM {_LEDGER} WHERE source_id=:source"), {"source": source}
    ).scalar_one()


def _call(conn: Connection, source: str, *, config: str = _CONFIG) -> str:
    return conn.execute(
        text(f"SELECT result_status FROM {_FUNCTION}(:source,:config,:reason)"),
        {"source": source, "config": config, "reason": _REASON},
    ).scalar_one()


def _pid(conn: Connection) -> int:
    return conn.execute(text("SELECT pg_backend_pid()")).scalar_one()


def test_actual_cli_disables_exact_source_once_and_checks_private_audit(
    auth: _Roles, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from deepnull import cli

    with auth.owner.begin() as conn:
        source_id = _source(conn)
    monkeypatch.setenv("DEEPNULL_PROFILE", "test")
    monkeypatch.setenv("DEEPNULL_FIXTURE_MODE", "false")
    monkeypatch.setenv(
        "DEEPNULL_SOURCE_OPS_DATABASE_URL", auth.owner.url.render_as_string(hide_password=False)
    )
    incident = "DN-034.fixture-only"
    command = [
        "ops",
        "disable-source",
        "--source",
        source_id,
        "--expect-config-version",
        _CONFIG,
        "--reason",
        incident,
    ]
    assert cli.main(command) == 2
    refused = capsys.readouterr()
    assert refused.out == "" and incident not in refused.err
    with auth.owner.connect() as conn:
        assert _enabled(conn, source_id) and _count(conn, source_id) == 0

    assert cli.main([*command, "--confirm"]) == 0
    observed = capsys.readouterr()
    assert observed.err == "" and incident not in observed.out
    result = json.loads(observed.out)
    assert result["status"] == "DISABLED"
    assert result["scope"] == "PRIVATE_SOURCE_DISABLE_ONLY"
    assert result["source_id"] == source_id and result["changed"] is True
    assert result["publication_mode_changed"] is False
    with auth.owner.connect() as conn:
        assert not _enabled(conn, source_id) and _count(conn, source_id) == 1
        sha, reason = conn.execute(
            text(f"SELECT event_sha256,reason_sha256 FROM {_LEDGER} WHERE source_id=:source"),
            {"source": source_id},
        ).one()
        assert result["event_sha256"] == sha
        assert (
            reason
            == hashlib.sha256(
                b"deepnull.ops.disable-source\0" + incident.encode("ascii")
            ).hexdigest()
        )

    assert cli.main([*command, "--confirm"]) == 0
    retried = json.loads(capsys.readouterr().out)
    assert retried["status"] == "ALREADY_DISABLED" and retried["event_sha256"] is None
    with auth.owner.connect() as conn:
        assert _count(conn, source_id) == 1


def _await_db_lock(engine: Engine, waiter: int, blocker: int) -> None:
    deadline = monotonic() + 2.0
    with engine.connect() as conn:
        while monotonic() < deadline:
            if conn.execute(
                text("SELECT CAST(:blocker AS integer)=ANY(pg_blocking_pids(:waiter))"),
                {"blocker": blocker, "waiter": waiter},
            ).scalar_one():
                return
            sleep(0.01)
    pytest.fail("Expected PostgreSQL admission row lock was not observed")


def test_audited_disable_preserves_history_revokes_epoch_and_is_repeat_safe(auth: _Roles) -> None:
    with auth.owner.begin() as conn:
        source = _source(conn)
        neighbor = _source(conn)
        mapping = _epoch(conn, source)
        before = (
            conn.execute(
                text("SELECT * FROM public.sources WHERE source_id=:source"), {"source": source}
            )
            .mappings()
            .one()
        )
    with auth.worker.begin() as conn:
        run = _run(conn, source)
        obs = _observation(conn, source, run)

    result = disable_market_source(
        auth.owner,
        source_id=source,
        expected_config_version=_CONFIG,
        reason_sha256=_REASON,
        confirm=True,
    )
    assert result.changed and result.status == "DISABLED"
    assert result.recorded_at is not None and result.recorded_at.tzinfo == UTC
    assert result.actor == "postgres:deepnull_migrate"
    with auth.owner.connect() as conn:
        after = (
            conn.execute(
                text("SELECT * FROM public.sources WHERE source_id=:source"), {"source": source}
            )
            .mappings()
            .one()
        )
        assert dict(after) == (dict(before) | {"enabled": False})
        assert _enabled(conn, neighbor) is True
        event = (
            conn.execute(
                text(f"SELECT * FROM {_LEDGER} WHERE source_id=:source"), {"source": source}
            )
            .mappings()
            .one()
        )
        assert (
            event["source_config_version"],
            event["enabled_before"],
            event["enabled_after"],
            event["actor_db_role"],
            event["reason_sha256"],
            event["recorded_at"],
        ) == (_CONFIG, True, False, "deepnull_migrate", _REASON, result.recorded_at)
        elapsed = result.recorded_at - datetime(1970, 1, 1, tzinfo=UTC)
        us = elapsed.days * 86_400_000_000 + elapsed.seconds * 1_000_000 + elapsed.microseconds
        canonical = json.dumps(
            [
                "deepnull.market-source-disable.v1",
                str(event["event_id"]),
                source,
                _CONFIG,
                True,
                False,
                "deepnull_migrate",
                _REASON,
                us,
            ]
        ).encode("ascii")
        assert hashlib.sha256(canonical).hexdigest() == result.event_sha256 == event["event_sha256"]
        assert conn.execute(
            text("""
            SELECT generation,state,mapping_id FROM deepnull_private.market_live_admission_epochs
            WHERE source_id=:source ORDER BY generation
            """),
            {"source": source},
        ).all() == [(1, "APPROVED", mapping), (2, "REVOKED", mapping)]
        assert conn.execute(
            text("""
            SELECT observation_id,availability_basis,run_id FROM public.market_observations
            WHERE source_id=:source
            """),
            {"source": source},
        ).one() == (obs, "UNKNOWN", run)
    repeat = disable_market_source(
        auth.owner,
        source_id=source,
        expected_config_version=_CONFIG,
        reason_sha256="e" * 64,
        confirm=True,
    )
    assert not repeat.changed and repeat.status == "ALREADY_DISABLED"
    assert repeat.event_sha256 is None and repeat.recorded_at is None
    with pytest.raises(SourceVersionMismatch, match="configuration changed"):
        disable_market_source(
            auth.owner,
            source_id=source,
            expected_config_version="stale-version",
            reason_sha256=_REASON,
            confirm=True,
        )
    with auth.owner.connect() as conn:
        assert _count(conn, source) == 1
        assert (
            conn.execute(
                text(
                    "SELECT count(*) FROM deepnull_private.market_live_admission_epochs WHERE source_id=:source"
                ),
                {"source": source},
            ).scalar_one()
            == 2
        )


def test_stale_missing_or_unconfirmed_never_mutates(auth: _Roles) -> None:
    with auth.owner.begin() as conn:
        source = _source(conn, config="Exact-A")
    for candidate, version, reason, confirm, error in (
        (source, "exact-A", _REASON, True, SourceVersionMismatch),
        (source, "Exact-A", _REASON, False, SourceDisableError),
        (source, "Exact-A", "raw incident", True, SourceDisableError),
        (source, "Exact-A ", _REASON, True, SourceDisableError),
        (f"{source}-missing", "Exact-A", _REASON, True, SourceDisableError),
        ("Fixture:p01", "Exact-A", _REASON, True, SourceDisableError),
        ("fixture:p01", "Exact-A", _REASON, True, SourceDisableError),
        ("synthetic:archive", "Exact-A", _REASON, True, SourceDisableError),
        ("test.feed", "Exact-A", _REASON, True, SourceDisableError),
        ("mock-feed", "Exact-A", _REASON, True, SourceDisableError),
    ):
        with pytest.raises(error):
            disable_market_source(
                auth.owner,
                source_id=candidate,
                expected_config_version=version,
                reason_sha256=reason,
                confirm=confirm,
            )
    for invalid in ("fixture:p01", "synthetic-archive", "test.feed", "with spaces", "Fixture:mask"):
        with auth.owner.begin() as conn, pytest.raises(DBAPIError) as exc:
            _call(conn, invalid)
        assert getattr(exc.value.orig, "sqlstate", None) == "22023"
    with auth.owner.connect() as conn:
        assert _enabled(conn, source) and _count(conn, source) == 0


def test_port_denies_roles_and_revalidates_physical_database(roles: _Roles) -> None:
    source = "fixture:p01" if roles.fixture_mode else "dn-opscheck-not-present"
    for engine in (roles.worker, roles.api):
        with pytest.raises(SourceDisableError):
            disable_market_source(
                engine,
                source_id="dn-opscheck-not-present",
                expected_config_version=_CONFIG,
                reason_sha256=_REASON,
                confirm=True,
            )
        # Exercise privilege denial, not simply API's default read-only transaction.
        for statement in (
            f"SELECT * FROM {_FUNCTION}('dn-opscheck-not-present','{_CONFIG}','{_REASON}')",
            f"SELECT * FROM {_LEDGER}",
            f"TRUNCATE {_LEDGER}",
            "UPDATE public.sources SET enabled=true WHERE false",
        ):
            with engine.begin() as conn:
                conn.exec_driver_sql("SET TRANSACTION READ WRITE")
                assert conn.execute(text("SELECT session_user")).scalar_one() == engine.url.username
                assert conn.exec_driver_sql("SHOW transaction_read_only").scalar_one() == "off"
                with pytest.raises(DBAPIError) as exc:
                    conn.exec_driver_sql(statement)
                assert getattr(exc.value.orig, "sqlstate", None) == "42501"
                conn.rollback()
    with roles.owner.connect() as conn:
        assert not conn.execute(
            text(f"""
          SELECT EXISTS (
            SELECT FROM pg_proc p CROSS JOIN LATERAL
              aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
            WHERE p.oid='{_FUNCTION}(text,text,text)'::regprocedure AND a.grantee=0
            UNION ALL
            SELECT FROM pg_class t CROSS JOIN LATERAL
              aclexplode(coalesce(t.relacl,acldefault('r',t.relowner))) a
            WHERE t.oid='{_LEDGER}'::regclass AND a.grantee=0
          )
        """)
        ).scalar_one()
    if roles.fixture_mode:
        with roles.owner.begin() as conn, pytest.raises(DBAPIError) as error:
            _call(conn, source, config="p01-v1")
        assert getattr(error.value.orig, "sqlstate", None) == "42501"
        with pytest.raises(SourceDisableError, match="exact schema"):
            disable_market_source(
                roles.owner,
                source_id="dn-opscheck-not-present",
                expected_config_version=_CONFIG,
                reason_sha256=_REASON,
                confirm=True,
            )
        with roles.owner.connect() as conn:
            assert _enabled(conn, source) and _count(conn, source) == 0


def test_source_scope_rolls_back_both_flag_and_epoch_and_audit(auth: _Roles) -> None:
    with auth.owner.begin() as conn:
        source = _source(conn)
        _epoch(conn, source)
    with auth.owner.connect() as conn, conn.begin() as tx:
        assert _call(conn, source) == "DISABLED"
        assert not _enabled(conn, source) and _count(conn, source) == 1
        tx.rollback()
    with auth.owner.connect() as conn:
        assert _enabled(conn, source) and _count(conn, source) == 0
        assert conn.execute(
            text("""
              SELECT generation,state FROM deepnull_private.market_live_admission_epochs
              WHERE source_id=:source ORDER BY generation
            """),
            {"source": source},
        ).all() == [(1, "APPROVED")]
    with auth.owner.begin() as conn:
        assert _call(conn, source) == "DISABLED"
    for change in (
        f"UPDATE {_LEDGER} SET reason_sha256=repeat('f',64) WHERE false",
        f"DELETE FROM {_LEDGER} WHERE false",
        f"TRUNCATE {_LEDGER}",
    ):
        with auth.owner.begin() as conn, pytest.raises(DBAPIError) as exc:
            conn.exec_driver_sql(change)
        assert getattr(exc.value.orig, "sqlstate", None) == "55000"


def test_audit_insert_failure_does_not_strand_disable_or_epoch_revocation(auth: _Roles) -> None:
    with auth.owner.begin() as conn:
        source = _source(conn)
        _epoch(conn, source)
    with auth.owner.begin() as owner:
        # Force the audit INSERT to fail after the source update and epoch revoke.
        # The constraint exists only in this test's explicit owning transaction.
        owner.exec_driver_sql(
            f"ALTER TABLE {_LEDGER} ADD CONSTRAINT qa_refuse_audit "
            f"CHECK(reason_sha256<>'{_REASON}') NOT VALID"
        )
        with owner.begin_nested() as failed:
            with pytest.raises(DBAPIError) as error:
                _call(owner, source)
            assert getattr(error.value.orig, "sqlstate", None) == "23514"
            assert error.value.orig.diag.constraint_name == "qa_refuse_audit"
            failed.rollback()
        assert _enabled(owner, source) and _count(owner, source) == 0
        assert owner.execute(
            text("""
            SELECT generation,state FROM deepnull_private.market_live_admission_epochs
            WHERE source_id=:source
            """),
            {"source": source},
        ).one() == (1, "APPROVED")
        owner.exec_driver_sql(f"ALTER TABLE {_LEDGER} DROP CONSTRAINT qa_refuse_audit")
    with auth.owner.begin() as conn:
        assert _call(conn, source) == "DISABLED"


def test_read_write_attestation_rejects_mismatched_engine_and_old_schema(
    auth: _Roles, monkeypatch: pytest.MonkeyPatch
) -> None:
    with auth.owner.begin() as conn:
        source = _source(conn)
    # Lie in the SQLAlchemy URL while using a real alternate physical connection.
    wrong_db = create_engine(
        auth.owner.url.set(database="wrong_database"),
        poolclass=NullPool,
        creator=lambda: psycopg.connect(
            auth.owner.url.set(drivername="postgresql").render_as_string(hide_password=False)
        ),
    )
    try:
        for suspicious in (wrong_db, auth.owner):
            if suspicious is auth.owner:
                monkeypatch.setattr("deepnull.operations.source_ops.SCHEMA_REVISION", "p05_0011")
            with pytest.raises(SourceDisableError, match="exact schema"):
                disable_market_source(
                    suspicious,
                    source_id=source,
                    expected_config_version=_CONFIG,
                    reason_sha256=_REASON,
                    confirm=True,
                )
    finally:
        wrong_db.dispose()
    with auth.owner.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
        with pytest.raises(DBAPIError) as exc:
            _call(conn, source)
        assert getattr(exc.value.orig, "sqlstate", None) == "42501"
    with auth.owner.connect() as conn:
        assert _enabled(conn, source) and _count(conn, source) == 0


def test_disable_waits_for_existing_ingest_then_blocks_later_ingest(auth: _Roles) -> None:
    with auth.owner.begin() as conn:
        source = _source(conn)
    starting: Queue[int] = Queue()

    def disable() -> str:
        with auth.owner.begin() as conn:
            starting.put(_pid(conn))
            return _call(conn, source)

    def rejected_ingest() -> str:
        with auth.worker.begin() as conn:
            starting.put(_pid(conn))
            before = conn.exec_driver_sql("SHOW lock_timeout").scalar_one()
            assert before
            try:
                _run(conn, later)
            except DBAPIError as exc:
                conn.rollback()
                return str(getattr(exc.orig, "sqlstate", None))
        pytest.fail("An ingest after the committed disable was unexpectedly allowed")

    with ThreadPoolExecutor(max_workers=1) as pool:
        with auth.worker.begin() as writer:
            old_run = _run(writer, source)
            waiting = pool.submit(disable)
            _await_db_lock(auth.owner, starting.get(timeout=5), _pid(writer))
            assert not waiting.done()
        assert waiting.result(timeout=5) == "DISABLED"
        with auth.owner.connect() as conn:
            assert not _enabled(conn, source)
            assert (
                conn.execute(
                    text("SELECT run_id FROM public.ingest_runs WHERE source_id=:source"),
                    {"source": source},
                ).scalar_one()
                == old_run
            )

        with auth.owner.begin() as conn:
            later = _source(conn)
        with auth.owner.begin() as operator:
            assert _call(operator, later) == "DISABLED"
            waiting_ingest = pool.submit(rejected_ingest)
            _await_db_lock(auth.owner, starting.get(timeout=5), _pid(operator))
            assert not waiting_ingest.done()
        assert waiting_ingest.result(timeout=5) == "42501"
        with auth.owner.connect() as conn:
            assert not _enabled(conn, later) and _count(conn, later) == 1
            assert (
                conn.execute(
                    text("SELECT count(*) FROM public.ingest_runs WHERE source_id=:source"),
                    {"source": later},
                ).scalar_one()
                == 0
            )


def test_waiting_cas_uses_latest_config_and_wrong_session_timezone_is_safe(auth: _Roles) -> None:
    with auth.owner.begin() as conn:
        source = _source(conn)
    starting: Queue[int] = Queue()

    def disable_with_old_version() -> str:
        with auth.owner.begin() as conn:
            starting.put(_pid(conn))
            try:
                _call(conn, source)
            except DBAPIError as exc:
                conn.rollback()
                return str(getattr(exc.orig, "sqlstate", None))
        pytest.fail("Expected stale CAS to refuse after observing committed new configuration")

    with ThreadPoolExecutor(max_workers=1) as pool:
        with auth.owner.begin() as editor:
            editor.execute(
                text("UPDATE public.sources SET config_version='V-next' WHERE source_id=:source"),
                {"source": source},
            )
            waiting = pool.submit(disable_with_old_version)
            _await_db_lock(auth.owner, starting.get(timeout=5), _pid(editor))
        assert waiting.result(timeout=5) == "40001"
    with auth.owner.begin() as conn:
        assert _enabled(conn, source) and _count(conn, source) == 0
        conn.exec_driver_sql("SET LOCAL TIME ZONE 'Asia/Tehran'")
        db_before = conn.execute(text("SELECT clock_timestamp()")).scalar_one()
        assert _call(conn, source, config="V-next") == "DISABLED"
        assert conn.exec_driver_sql("SHOW TimeZone").scalar_one() == "Asia/Tehran"
        stamped = conn.execute(
            text(f"SELECT recorded_at FROM {_LEDGER} WHERE source_id=:source"), {"source": source}
        ).scalar_one()
        db_after = conn.execute(text("SELECT clock_timestamp()")).scalar_one()
        assert db_before <= stamped <= db_after
        assert stamped.utcoffset() == timedelta(hours=3, minutes=30)
