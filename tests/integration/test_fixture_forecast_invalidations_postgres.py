"""Native PostgreSQL tests for the physical fixture-only forecast event ledger."""

import json
import os
import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection, Engine, make_url, text
from sqlalchemy.exc import DBAPIError

from deepnull import cli
from deepnull.api.fixture_forecast_port import FixtureForecastReader
from deepnull.api.main import create_app
from deepnull.clock import utc_iso
from deepnull.storage import is_api_ready, read_fixture_latest
from deepnull.storage.forecast_invalidations import (
    FixtureInvalidationReason,
    FixtureInvalidationRow,
    FixtureInvalidationWrite,
    append_fixture_forecast_invalidation,
    read_fixture_forecast_detail,
)
from deepnull.storage.forecast_ledger import (
    FixtureLedgerError,
    FixtureOutcomeReason,
    append_fixture_outcome,
    claim_fixture_slot,
    finalize_fixture_no_signal,
    read_fixture_forecast_ledger,
    schedule_fixture_slot,
)
from deepnull.storage.postgres import SCHEMA_REVISION, make_engine

pytestmark = pytest.mark.integration
_TABLE = "deepnull_private.forecast_events"
_VIEW = "public.api_fixture_forecast_invalidations"
_REASON = FixtureInvalidationReason.DATA_STALE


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
        # Migration and role provisioning belong to the independently guarded harness.
        with owner.connect() as conn:
            assert (
                conn.execute(
                    text("""
                SELECT current_database()=:database AND public.dn_fixture_db()=:fixture
                  AND session_user='deepnull_migrate' AND current_user=session_user
                  AND (SELECT array_agg(version_num::text) FROM public.alembic_version)
                      = ARRAY[CAST(:revision AS text)]
                  AND pg_catalog.to_regclass('deepnull_private.forecast_events') IS NOT NULL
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
def fixture_db() -> Iterator[_Roles]:
    with _profile(fixture_mode=True) as cohort:
        yield cohort


def _schedule(conn: Connection) -> UUID:
    origin = datetime(1980, 1, 1, tzinfo=UTC) + timedelta(minutes=uuid4().int % 5_000_000)
    return schedule_fixture_slot(conn, origin, grid_minutes=30)


def _forecast(conn: Connection, *, with_outcome: bool = False) -> UUID:
    slot = _schedule(conn)
    fence = claim_fixture_slot(conn, slot, uuid4(), lease_seconds=20)
    assert fence is not None
    forecast = finalize_fixture_no_signal(conn, fence)
    if with_outcome:
        append_fixture_outcome(
            conn, forecast, revision=1, reason=FixtureOutcomeReason.BASE_UNAVAILABLE
        )
    return forecast


def _clock(engine: Engine) -> datetime:
    with engine.connect() as conn:
        return conn.execute(text("SELECT clock_timestamp()")).scalar_one()


def _direct(conn: Connection, forecast: UUID) -> UUID:
    return conn.execute(
        text(f"""
          INSERT INTO {_TABLE}(event_id,forecast_id,reason)
          VALUES (:event,:forecast,'DATA_STALE') RETURNING event_id
        """),
        {"event": uuid4(), "forecast": forecast},
    ).scalar_one()


def _row_snapshots(conn: Connection, forecast_id: UUID) -> tuple[object, object]:
    return (
        conn.execute(
            text(
                "SELECT to_jsonb(f) FROM deepnull_private.forecasts f WHERE forecast_id=:forecast"
            ),
            {"forecast": forecast_id},
        ).scalar_one(),
        conn.execute(
            text("SELECT to_jsonb(o) FROM deepnull_private.outcomes o WHERE forecast_id=:forecast"),
            {"forecast": forecast_id},
        ).scalar_one_or_none(),
    )


def test_actual_fixture_event_reaches_exact_api_detail_without_rewriting_history(
    fixture_db: _Roles, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = fixture_db.owner.url
    compose_alias = target.host == "db"
    with fixture_db.owner.begin() as conn:
        if not compose_alias:
            address, port = conn.exec_driver_sql(
                "SELECT pg_catalog.host(pg_catalog.inet_server_addr()), pg_catalog.inet_server_port()"
            ).one()
            assert address in {"127.0.0.1", "::1"} and port == (target.port or 5432)
            assert target.host in {address, "localhost"}
            # Use exactly the peer reached by the harness, not a second resolution of localhost.
            target = target.set(host=address, port=port)
        forecast = _forecast(conn, with_outcome=True)
        originals = _row_snapshots(conn, forecast)
    before_event = _clock(fixture_db.owner)
    monkeypatch.setenv("DEEPNULL_PROFILE", "test")
    monkeypatch.setenv("DEEPNULL_FIXTURE_MODE", "true")
    monkeypatch.setenv("DEEPNULL_DATABASE_URL", target.render_as_string(hide_password=False))
    args = [
        "fixtures",
        "invalidate",
        "--forecast",
        str(forecast),
        "--reason",
        "DATA_STALE",
    ]
    assert cli.main(args) == 2
    unconfirmed = capsys.readouterr()
    assert not unconfirmed.out and "and --confirm" in unconfirmed.err
    if compose_alias:
        # The disposable CI database is reached through its internal Compose alias.
        # The product CLI must still refuse it, even with explicit confirmation.
        assert cli.main([*args, "--confirm"]) == 2
        refusal = capsys.readouterr()
        assert not refusal.out and refusal.err == (
            "deepnull: fixture invalidation requires explicit fixture mode "
            "and a local dedicated migrator URL\n"
        )
        empty = read_fixture_forecast_detail(
            fixture_db.api, forecast_id=forecast, cutoff=_clock(fixture_db.owner)
        )
        assert empty is not None and not empty.invalidations
        with fixture_db.owner.connect() as conn:
            assert _row_snapshots(conn, forecast) == originals

        written = append_fixture_forecast_invalidation(
            fixture_db.owner, forecast_id=forecast, reason=_REASON
        )
        replayed = append_fixture_forecast_invalidation(
            fixture_db.owner, forecast_id=forecast, reason=_REASON
        )
        assert written.status == "APPENDED" and replayed.status == "ALREADY_PRESENT"
        assert written.forecast_id == replayed.forecast_id == forecast
        assert (
            written.event_id == replayed.event_id and written.invalidation == replayed.invalidation
        )
        assert written.invalidation.reason is _REASON
        recorded_at = utc_iso(written.invalidation.invalidated_at)
    else:
        assert cli.main([*args, "--confirm"]) == 0
        printed = capsys.readouterr()
        assert not printed.err
        event = json.loads(printed.out)
        recorded_at = event["recorded_at"]
        assert event == {
            "status": "APPENDED",
            "forecast_id": str(forecast),
            "reason": "DATA_STALE",
            "recorded_at": recorded_at,
        }
        assert cli.main([*args, "--confirm"]) == 0
        replayed_cli = capsys.readouterr()
        assert not replayed_cli.err
        assert json.loads(replayed_cli.out) == event | {"status": "ALREADY_PRESENT"}
    assert before_event < datetime.fromisoformat(recorded_at)

    token = "fixture-invalidation-e2e-synthetic-reader"
    endpoint = f"/v1/forecasts/{forecast}"
    now = _clock(fixture_db.owner)
    assert is_api_ready(fixture_db.api, fixture_mode=True)
    reader = FixtureForecastReader(fixture_db.api)
    projected = reader.get_forecast(
        forecast, data_mode="FIXTURE", visible_cohorts=("FIXTURE",), cutoff=now
    )
    assert projected is not None
    assert len(projected.invalidations) == 1
    with TestClient(
        create_app(
            ready=lambda: is_api_ready(fixture_db.api, fixture_mode=True),
            read_token=token,
            fixture_mode=True,
            fixture_reader=lambda: read_fixture_latest(fixture_db.api),
            forecast_reader=reader,
            clock=lambda: now,
        )
    ) as client:
        assert client.get(endpoint).status_code == 401
        response = client.get(endpoint, headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 200
    body = response.json()
    assert body["data_mode"] == "FIXTURE" and body["forecast"]["status"] == "NO_SIGNAL"
    assert body["forecast"]["forecast_id"] == str(forecast)
    assert body["outcome"]["state"] == "UNRESOLVED"
    assert body["invalidations"] == [{"invalidated_at": recorded_at, "reason": "DATA_STALE"}]
    with fixture_db.owner.connect() as conn:
        assert _row_snapshots(conn, forecast) == originals


def test_append_and_read_exact_bounded_event_set_preserve_forecast_and_outcome(
    fixture_db: _Roles,
) -> None:
    with fixture_db.owner.begin() as conn:
        forecast = _forecast(conn, with_outcome=True)
        other = _forecast(conn)
        before = _row_snapshots(conn, forecast)
    original = read_fixture_forecast_ledger(
        fixture_db.api, forecast_id=forecast, finalized_only=True, limit=1
    )[0]
    assert original.outcome_status == "UNRESOLVED"
    assert original.issued_at is not None
    written = tuple(
        append_fixture_forecast_invalidation(fixture_db.owner, forecast_id=forecast, reason=reason)
        for reason in FixtureInvalidationReason
    )
    assert all(result.status == "APPENDED" and result.forecast_id == forecast for result in written)
    earliest = written[0].invalidation.invalidated_at
    assert earliest > original.issued_at and earliest.tzinfo == UTC
    before_issue = original.issued_at - timedelta(microseconds=1)
    assert (
        read_fixture_forecast_detail(fixture_db.api, forecast_id=forecast, cutoff=before_issue)
        is None
    )
    detail = read_fixture_forecast_detail(fixture_db.api, forecast_id=forecast, cutoff=earliest)
    assert detail is not None and detail.forecast == original
    assert detail.invalidations == (written[0].invalidation,)
    full = read_fixture_forecast_detail(
        fixture_db.api, forecast_id=forecast, cutoff=_clock(fixture_db.owner)
    )
    assert full is not None and full.forecast == original
    assert full.invalidations == tuple(item.invalidation for item in written)
    assert len(full.invalidations) == 4
    empty = read_fixture_forecast_detail(
        fixture_db.api, forecast_id=other, cutoff=_clock(fixture_db.owner)
    )
    assert empty is not None and empty.invalidations == ()
    retry = append_fixture_forecast_invalidation(
        fixture_db.owner, forecast_id=forecast, reason=written[0].invalidation.reason
    )
    assert retry.status == "ALREADY_PRESENT"
    assert (retry.event_id, retry.invalidation) == (written[0].event_id, written[0].invalidation)
    with fixture_db.owner.connect() as conn:
        assert _row_snapshots(conn, forecast) == before
        events = conn.execute(
            text(f"""
              SELECT event_id,event_type,actor_db_role,recorded_at,reason
              FROM {_TABLE} WHERE forecast_id=:forecast ORDER BY recorded_at,reason COLLATE "C"
            """),
            {"forecast": forecast},
        ).all()
        assert tuple(events) == tuple(
            (
                item.event_id,
                "INVALIDATED",
                "deepnull_migrate",
                item.invalidation.invalidated_at,
                item.invalidation.reason.value,
            )
            for item in written
        )


def test_wrong_role_scope_cutoff_or_clock_refused(roles: _Roles) -> None:
    fid = uuid4()
    for engine in (roles.worker, roles.api):
        with pytest.raises(FixtureLedgerError):
            append_fixture_forecast_invalidation(engine, forecast_id=fid, reason=_REASON)
    for engine in (roles.owner, roles.worker):
        with pytest.raises(FixtureLedgerError):
            read_fixture_forecast_detail(engine, forecast_id=fid, cutoff=_clock(roles.owner))
    if not roles.fixture_mode:
        with pytest.raises(FixtureLedgerError):
            append_fixture_forecast_invalidation(roles.owner, forecast_id=fid, reason=_REASON)
        with pytest.raises(FixtureLedgerError):
            read_fixture_forecast_detail(roles.api, forecast_id=fid, cutoff=_clock(roles.owner))
        with roles.owner.begin() as conn, pytest.raises(DBAPIError) as err:
            _direct(conn, fid)
        assert getattr(err.value.orig, "sqlstate", None) == "42501"
    else:
        with pytest.raises(FixtureLedgerError, match="future"):
            read_fixture_forecast_detail(
                roles.api, forecast_id=fid, cutoff=_clock(roles.owner) + timedelta(minutes=1)
            )
        assert (
            read_fixture_forecast_detail(roles.api, forecast_id=fid, cutoff=_clock(roles.owner))
            is None
        )
        with pytest.raises(FixtureLedgerError):
            read_fixture_forecast_detail(roles.api, forecast_id=fid, cutoff=datetime(2001, 1, 1))
        with pytest.raises(FixtureLedgerError):
            append_fixture_forecast_invalidation(roles.owner, forecast_id=fid, reason=_REASON)


def test_disallowed_acl_and_minimal_fixture_read_projection(roles: _Roles) -> None:
    for engine in (roles.api, roles.worker):
        with engine.connect() as conn:
            # PostgreSQL may reject a join-view DELETE during rewrite rather
            # than report its ACL, so test effective view ACLs directly.
            assert (
                conn.execute(
                    text(f"""
              SELECT NOT has_table_privilege(current_user,'{_VIEW}',
                'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER,SELECT WITH GRANT OPTION')
              AND NOT has_any_column_privilege(current_user,'{_VIEW}','INSERT,UPDATE,REFERENCES')
            """)
                ).scalar_one()
                is True
            )
        operations = [
            f"SELECT * FROM {_TABLE}",
            f"INSERT INTO {_TABLE}(event_id,forecast_id,reason) VALUES (gen_random_uuid(),gen_random_uuid(),'DATA_STALE')",
            f"TRUNCATE {_TABLE}",
        ]
        if engine is roles.worker:
            operations.append(f"SELECT * FROM {_VIEW}")
        for stmt in operations:
            with engine.begin() as conn:
                conn.exec_driver_sql("SET TRANSACTION READ WRITE")
                assert conn.execute(text("SELECT session_user")).scalar_one() == engine.url.username
                assert conn.exec_driver_sql("SHOW transaction_read_only").scalar_one() == "off"
                with pytest.raises(DBAPIError) as exc:
                    conn.exec_driver_sql(stmt)
                assert getattr(exc.value.orig, "sqlstate", None) == "42501"
                conn.rollback()
    with roles.api.connect() as conn:
        check = conn.execute(text(f"SELECT * FROM {_VIEW} WHERE false"))
        assert list(check.keys()) == ["forecast_id", "invalidated_at", "reason"]
        if not roles.fixture_mode:
            assert conn.exec_driver_sql(f"SELECT count(*) FROM {_VIEW}").scalar_one() == 0
    with roles.owner.connect() as conn:
        assert (
            conn.execute(
                text(f"""
          SELECT NOT EXISTS(
            SELECT FROM pg_class c CROSS JOIN LATERAL
              aclexplode(coalesce(c.relacl,acldefault('r',c.relowner))) a
            WHERE c.oid IN ('{_TABLE}'::regclass,'{_VIEW}'::regclass) AND a.grantee=0
          )
        """)
            ).scalar_one()
            is True
        )


def test_unfinalized_tampered_or_mutating_records_refused(fixture_db: _Roles) -> None:
    with fixture_db.owner.begin() as conn:
        unfinalized_slot = _schedule(conn)
        forecast = _forecast(conn)
    operations = (
        (
            f"INSERT INTO {_TABLE}(event_id,forecast_id,reason) VALUES (:event,:slot,'DATA_STALE')",
            "23514",
        ),
        (
            f"INSERT INTO {_TABLE}(event_id,forecast_id,reason) VALUES (:event,:forecast,'OUTSIDE_ENUM')",
            "23514",
        ),
        (
            f"""
          INSERT INTO {_TABLE}(event_id,forecast_id,reason,recorded_at,actor_db_role)
          VALUES (:event,:forecast,'DATA_STALE','1900-01-01T00:00:00Z','deepnull_migrate')
        """,
            "23514",
        ),
        (
            f"""
          INSERT INTO {_TABLE}(event_id,forecast_id,reason,event_type)
          VALUES (:event,:forecast,'DATA_STALE','SIGNAL')
        """,
            "23514",
        ),
        (f"UPDATE {_TABLE} SET reason='MODE_CHANGED' WHERE false", "55000"),
        (f"DELETE FROM {_TABLE} WHERE false", "55000"),
        (f"TRUNCATE {_TABLE}", "55000"),
    )
    for stmt, sqlstate in operations:
        with fixture_db.owner.begin() as conn, pytest.raises(DBAPIError) as exc:
            conn.execute(
                text(stmt), {"forecast": forecast, "slot": unfinalized_slot, "event": uuid4()}
            )
        assert getattr(exc.value.orig, "sqlstate", None) == sqlstate
    with fixture_db.owner.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
        with pytest.raises(DBAPIError) as exc:
            _direct(conn, forecast)
        assert getattr(exc.value.orig, "sqlstate", None) == "42501"


def test_concurrent_exact_retries_preserve_one_event(fixture_db: _Roles) -> None:
    with fixture_db.owner.begin() as conn:
        forecast = _forecast(conn)
    ready = Barrier(2, timeout=5)

    def contender() -> FixtureInvalidationWrite:
        ready.wait()
        return append_fixture_forecast_invalidation(
            fixture_db.owner, forecast_id=forecast, reason=_REASON
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = [pool.submit(contender) for _ in range(2)]
        left, right = a.result(timeout=10), b.result(timeout=10)
    assert {left.status, right.status} == {"APPENDED", "ALREADY_PRESENT"}
    assert (left.event_id, left.invalidation) == (right.event_id, right.invalidation)
    with fixture_db.owner.connect() as conn:
        assert (
            conn.execute(
                text(f"SELECT count(*) FROM {_TABLE} WHERE forecast_id=:forecast"),
                {"forecast": forecast},
            ).scalar_one()
            == 1
        )


def test_uncommitted_and_rolled_back_events_are_not_read(fixture_db: _Roles) -> None:
    with fixture_db.owner.begin() as conn:
        forecast = _forecast(conn)
    with fixture_db.owner.connect() as writer, writer.begin() as tx:
        event = _direct(writer, forecast)
        marked_at = writer.execute(
            text(f"SELECT recorded_at FROM {_TABLE} WHERE event_id=:event"), {"event": event}
        ).scalar_one()
        detail = read_fixture_forecast_detail(
            fixture_db.api, forecast_id=forecast, cutoff=marked_at
        )
        assert detail is not None and detail.invalidations == ()
        tx.rollback()
    cutoff = _clock(fixture_db.owner)
    invariant = read_fixture_forecast_detail(fixture_db.api, forecast_id=forecast, cutoff=cutoff)
    assert invariant is not None and not invariant.invalidations
    with fixture_db.owner.begin() as conn:
        committed = _direct(conn, forecast)
        recorded_at = conn.execute(
            text(f"SELECT recorded_at FROM {_TABLE} WHERE event_id=:event"), {"event": committed}
        ).scalar_one()
    assert committed != event
    detail = read_fixture_forecast_detail(fixture_db.api, forecast_id=forecast, cutoff=recorded_at)
    assert detail is not None and detail.invalidations == (
        FixtureInvalidationRow(recorded_at, _REASON),
    )


def test_cutoff_before_known_outcome_refuses_instead_of_fabricating_pending(
    fixture_db: _Roles,
) -> None:
    with fixture_db.owner.begin() as conn:
        forecast = _forecast(conn)
    prior = _clock(fixture_db.owner)
    with fixture_db.owner.begin() as conn:
        append_fixture_outcome(
            conn, forecast, revision=1, reason=FixtureOutcomeReason.BASE_UNAVAILABLE
        )
    with pytest.raises(FixtureLedgerError, match="Unverifiable fixture detail evidence at cutoff"):
        read_fixture_forecast_detail(fixture_db.api, forecast_id=forecast, cutoff=prior)
