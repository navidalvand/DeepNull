"""Exact fixture leasing using physically separate disposable queues."""

import os
import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier
from time import sleep
from uuid import UUID, uuid4

import pytest
import yaml
from sqlalchemy import Connection, Engine, Row, make_url, text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from deepnull.domain.assets import Asset
from deepnull.domain.observations import DataOrigin
from deepnull.features.calendar import CalendarVersion, MarketCalendar, MarketSession, SessionState
from deepnull.operations.fixture_slot_enqueue import enqueue_fixture_forecast_at
from deepnull.operations.fixture_slot_lease import (
    FixtureSlotLeaseError,
    claim_fixture_forecast_lease,
)
from deepnull.policy.quality import VerifiedCadence, calendar_revision_sha256
from deepnull.storage.jobs import (
    JobRun,
    JobType,
    fixture_worker_transport_allowed,
    scheduler_connection,
)
from deepnull.storage.postgres import SCHEMA_REVISION, make_engine

pytestmark = pytest.mark.integration
_ROOT = Path(__file__).resolve().parents[2]
_ROUTINE = "deepnull_job_api.claim_fixture_forecast_slot"
_SIGNATURE = f"{_ROUTINE}(uuid,text,timestamptz,timestamptz,uuid,integer)"
_PREFIX = "fixture:forecast:GOLD_18K_IRR_PER_GRAM:g"


@dataclass(frozen=True)
class _Cohorts:
    queue_owner: Engine
    queue_worker: Engine
    ordinary_owner: Engine
    ordinary_worker: Engine
    auth_owner: Engine
    auth_worker: Engine


@dataclass(frozen=True)
class _Request:
    job_id: UUID | None
    scope: str | None
    cutoff: datetime | None
    deadline: datetime | None
    owner: UUID | None
    seconds: int | None = 300


@pytest.fixture(scope="module")
def cohorts() -> Iterator[_Cohorts]:
    keys = (
        "DEEPNULL_TEST_QUEUE_MIGRATE_DATABASE_URL",
        "DEEPNULL_TEST_QUEUE_WORKER_DATABASE_URL",
        "DEEPNULL_TEST_DATABASE_URL",
        "DEEPNULL_TEST_WORKER_DATABASE_URL",
        "DEEPNULL_TEST_AUTH_MIGRATE_DATABASE_URL",
        "DEEPNULL_TEST_AUTH_WORKER_DATABASE_URL",
    )
    raw = [os.getenv(key) for key in keys]
    if all(value is None for value in raw):
        pytest.skip("Configure three disjoint disposable PostgreSQL profiles")
    if not all(raw) or os.getenv("DEEPNULL_PROFILE") != "test":
        pytest.fail("Use test profile and all dedicated disposable migration/worker URLs")
    try:
        urls = [make_url(value) for value in raw if value is not None]
    except (SQLAlchemyError, ValueError):
        pytest.fail("Disposable database URLs must be valid PostgreSQL URLs", pytrace=False)
    queue_name, ordinary_name, auth_name = (url.database or "" for url in urls[::2])
    if (
        not fixture_worker_transport_allowed(urls[1])
        or re.fullmatch(r"deepnull_test_queue_[a-z0-9][a-z0-9_]*", queue_name) is None
        or re.fullmatch(r"deepnull_test(?:_[a-z0-9_]+)?", ordinary_name) is None
        or ordinary_name.startswith("deepnull_test_queue_")
        or re.fullmatch(r"deepnull_collectcheck_[a-z0-9_]+", auth_name) is None
        or len({queue_name, ordinary_name, auth_name}) != 3
        or [url.database for url in urls]
        != [queue_name] * 2 + [ordinary_name] * 2 + [auth_name] * 2
        or [url.username for url in urls] != ["deepnull_migrate", "deepnull_worker"] * 3
        or any(
            url.drivername != "postgresql+psycopg"
            or url.query
            or not 1 <= len(url.database or "") <= 63
            or (url.port is not None and not 1 <= url.port <= 65535)
            or (url.host, url.port or 5432) != (urls[0].host, urls[0].port or 5432)
            for url in urls
        )
    ):
        pytest.fail("Use disjoint named disposable databases on one guarded local cluster")
    engines = [make_engine(url.set(port=url.port or 5432), dedicated=True) for url in urls]
    try:
        identities = []
        for index, engine in enumerate(engines):
            with engine.connect() as conn:
                actual = conn.execute(
                    text("""
                  SELECT db.oid,pg_catalog.pg_postmaster_start_time(),
                         pg_catalog.inet_server_addr(),pg_catalog.inet_server_port()
                  FROM pg_catalog.pg_database db
                  JOIN pg_catalog.pg_roles r ON r.rolname=SESSION_USER
                  WHERE db.datname=pg_catalog.current_database() AND db.datname=:name
                    AND SESSION_USER=:role AND CURRENT_USER=SESSION_USER
                    AND pg_catalog.pg_get_userbyid(db.datdba)='deepnull_migrate'
                    AND r.rolcanlogin AND NOT (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb
                        OR r.rolreplication OR r.rolbypassrls OR r.rolinherit)
                    AND NOT EXISTS (SELECT FROM pg_catalog.pg_auth_members m
                                    WHERE r.oid IN (m.member,m.roleid))
                    AND public.dn_fixture_db()=:fixture
                    AND (SELECT pg_catalog.array_agg(version_num::text) FROM public.api_schema_status)
                         = ARRAY[CAST(:revision AS text)]
                """),
                    {
                        "name": engine.url.database,
                        "role": engine.url.username,
                        "fixture": index < 4,
                        "revision": SCHEMA_REVISION,
                    },
                ).one()
                assert actual[2] is not None and actual[3] == engine.url.port
                identities.append(tuple(actual))
        assert all(identities[i] == identities[i + 1] for i in (0, 2, 4))
        assert len({item[0] for item in identities}) == 3
        assert len({item[1:] for item in identities}) == 1
        yield _Cohorts(*engines)
    finally:
        for engine in engines:
            engine.dispose()


def _due_minute(engine: Engine) -> datetime:
    with engine.connect() as conn:
        now: datetime = conn.execute(text("SELECT pg_catalog.clock_timestamp()")).scalar_one()
        cutoff = now.replace(second=0, microsecond=0)
        remaining = (cutoff + timedelta(minutes=1) - now).total_seconds()
        if remaining < 8:
            sleep(remaining + 0.05)
            now = conn.execute(text("SELECT pg_catalog.clock_timestamp()")).scalar_one()
            cutoff = now.replace(second=0, microsecond=0)
    return cutoff


def _enqueue(
    worker: Engine,
    scope: str,
    cutoff: datetime,
    *,
    max_attempts: int = 1,
    job_type: JobType = JobType.FORECAST_SLOT,
) -> JobRun:
    with scheduler_connection(worker, fixture_only=True) as scheduler:
        assert scheduler is not None
        return scheduler.enqueue(
            job_type, scope, cutoff, cutoff + timedelta(seconds=60), max_attempts=max_attempts
        )


def _request(job: JobRun) -> _Request:
    return _Request(job.job_id, job.scope_key, job.scheduled_at, job.deadline_at, uuid4())


def _call(conn: Connection, request: _Request) -> Row[tuple[object, ...]] | None:
    return conn.execute(
        text(f"""
      SELECT job_id,scope_key,state,generation,attempt,max_attempts,owner,started_at,lease_until,
             completion_fence_at
      FROM {_ROUTINE}(
        CAST(:id AS uuid),CAST(:scope AS text),CAST(:cutoff AS timestamptz),
        CAST(:deadline AS timestamptz),CAST(:owner AS uuid),CAST(:seconds AS integer)
      )
    """),
        {
            "id": request.job_id,
            "scope": request.scope,
            "cutoff": request.cutoff,
            "deadline": request.deadline,
            "owner": request.owner,
            "seconds": request.seconds,
        },
    ).one_or_none()


def _row(owner: Engine, job: JobRun) -> tuple[object, ...]:
    with owner.connect() as conn:
        return tuple(
            conn.execute(
                text("""
          SELECT to_jsonb(j), (SELECT count(*) FROM deepnull_private.job_run_events e
                              WHERE e.job_id=j.job_id)
          FROM deepnull_private.job_runs j WHERE j.job_id=:job
        """),
                {"job": job.job_id},
            ).one()
        )


def _audit_sql() -> str:
    compose = yaml.safe_load((_ROOT / "compose.yaml").read_text())
    block = compose["services"]["db-roles"]["command"][0]
    found = re.findall(r"DO \$\$\$\$ BEGIN.*?END \$\$\$\$;", block, flags=re.DOTALL)
    assert len(found) == 2
    return "\n".join(found).replace("$$$$", "$$")


def test_exact_routine_granted_only_in_the_reserved_fixture_database(cohorts: _Cohorts) -> None:
    for owner, worker, expected in (
        (cohorts.queue_owner, cohorts.queue_worker, True),
        (cohorts.ordinary_owner, cohorts.ordinary_worker, False),
        (cohorts.auth_owner, cohorts.auth_worker, False),
    ):
        with owner.begin() as conn:
            result = conn.execute(
                text(f"""
              SELECT has_function_privilege('deepnull_worker',p.oid,'EXECUTE'),
                     has_function_privilege('deepnull_worker',p.oid,'EXECUTE WITH GRANT OPTION'),
                     has_function_privilege('deepnull_api',p.oid,'EXECUTE'),
                     NOT EXISTS(SELECT FROM pg_catalog.aclexplode(p.proacl) a WHERE a.grantee=0),
                     p.prosecdef AND p.proconfig=ARRAY['search_path=pg_catalog, pg_temp']::text[]
              FROM pg_catalog.pg_proc p WHERE p.oid='{_SIGNATURE}'::regprocedure
            """)
            ).one()
            assert tuple(result) == (expected, False, False, True, True)
            conn.exec_driver_sql(_audit_sql())
        request = _Request(uuid4(), f"{_PREFIX}5", None, None, uuid4(), 10)
        if expected:
            with (
                worker.connect().execution_options(isolation_level="REPEATABLE READ") as conn,
                pytest.raises(DBAPIError) as err,
            ):
                _call(conn, request)
        else:
            with worker.begin() as conn, pytest.raises(DBAPIError) as err:
                _call(conn, request)
        assert getattr(err.value.orig, "sqlstate", None) == "42501"
        with worker.begin() as conn, pytest.raises(DBAPIError) as read_error:
            conn.execute(text("SELECT job_id FROM deepnull_private.job_runs WHERE false"))
        assert getattr(read_error.value.orig, "sqlstate", None) == "42501"
        # Ownership alone does not make the fixture operation callable.
        with owner.begin() as conn, pytest.raises(DBAPIError) as err:
            _call(conn, request)
        assert getattr(err.value.orig, "sqlstate", None) == "42501"


def test_compose_audit_does_not_allow_the_new_signature_on_ordinary_fixtures(
    cohorts: _Cohorts,
) -> None:
    # Only this disposable test transaction temporarily introduces drift.
    # No runtime bootstrap or grants are applied to another database.
    with cohorts.ordinary_owner.connect() as conn, conn.begin() as tx:
        conn.exec_driver_sql(f"GRANT EXECUTE ON FUNCTION {_SIGNATURE} TO deepnull_worker")
        with pytest.raises(DBAPIError, match="Unsafe existing DeepNull privileges"):
            conn.exec_driver_sql(_audit_sql())
        tx.rollback()


def test_exact_uuid_and_frozen_tuple_win_over_an_older_generic_distractor(
    cohorts: _Cohorts,
) -> None:
    cutoff = _due_minute(cohorts.queue_owner)
    distractor = _enqueue(
        cohorts.queue_worker,
        f"qa-lease-distractor:{uuid4().hex}",
        cutoff - timedelta(microseconds=1),
    )
    target = _enqueue(cohorts.queue_worker, f"{_PREFIX}5", cutoff)
    too_many_attempts = _enqueue(cohorts.queue_worker, f"{_PREFIX}10", cutoff, max_attempts=2)
    wrong_type = _enqueue(cohorts.queue_worker, f"{_PREFIX}5", cutoff, job_type=JobType.MAINTENANCE)
    requests = (
        replace(_request(target), scope=f"{_PREFIX}60"),
        replace(_request(target), cutoff=cutoff + timedelta(microseconds=1)),
        replace(_request(target), deadline=target.deadline_at - timedelta(microseconds=1)),
        replace(_request(target), job_id=None),
        replace(_request(target), owner=UUID(int=0)),
        replace(_request(target), seconds=301),
        _request(distractor),
        _request(too_many_attempts),
        _request(wrong_type),
    )
    untouched = (distractor, too_many_attempts, wrong_type)
    before = tuple(_row(cohorts.queue_owner, job) for job in (*untouched, target))
    with cohorts.queue_worker.begin() as conn:
        assert all(_call(conn, request) is None for request in requests)
    assert tuple(_row(cohorts.queue_owner, job) for job in (*untouched, target)) == before

    request = _request(target)
    with cohorts.queue_worker.begin() as conn:
        leased = _call(conn, request)
        assert leased is not None
        assert tuple(leased)[:7] == (
            target.job_id,
            target.scope_key,
            "RUNNING",
            1,
            1,
            1,
            request.owner,
        )
        assert leased.started_at.tzinfo == UTC and cutoff <= leased.started_at < target.deadline_at
        assert leased.lease_until == leased.completion_fence_at == target.deadline_at
        assert _call(conn, request) is None  # neither a duplicate nor a transfer within one tx
    with cohorts.queue_worker.begin() as conn:
        assert _call(conn, replace(request, owner=uuid4())) is None
    assert tuple(_row(cohorts.queue_owner, job) for job in untouched) == before[:3]
    stored, audit_count = _row(cohorts.queue_owner, target)
    assert stored["state"] == "RUNNING" and audit_count == before[-1][1] + 1


def test_locked_future_and_expired_exact_ids_leave_no_mutation(cohorts: _Cohorts) -> None:
    cutoff = _due_minute(cohorts.queue_owner)
    # The g15 handoff guard does not leave a durable job in this scope.
    target = _enqueue(cohorts.queue_worker, f"{_PREFIX}15", cutoff)
    future = _enqueue(cohorts.queue_worker, target.scope_key, cutoff + timedelta(minutes=2))
    past = _enqueue(cohorts.queue_worker, target.scope_key, cutoff - timedelta(minutes=2))
    before = tuple(_row(cohorts.queue_owner, item) for item in (target, future, past))
    with cohorts.queue_owner.begin() as locker:
        locker.execute(
            text("SELECT 1 FROM deepnull_private.job_runs WHERE job_id=:id FOR UPDATE"),
            {"id": target.job_id},
        ).one()
        with cohorts.queue_worker.begin() as worker:
            assert _call(worker, _request(target)) is None
    with cohorts.queue_owner.begin() as locker:
        locker.execute(
            text("SELECT pg_advisory_xact_lock(72508832,hashtext(:key))"),
            {"key": f"forecast_slot:{target.scope_key}"},
        )
        with cohorts.queue_worker.begin() as worker:
            assert _call(worker, _request(target)) is None
    with cohorts.queue_worker.begin() as worker:
        assert _call(worker, _request(future)) is None
        assert _call(worker, _request(past)) is None
    assert tuple(_row(cohorts.queue_owner, item) for item in (target, future, past)) == before


def test_expired_claim_commit_rolls_back_then_one_concurrent_worker_wins(cohorts: _Cohorts) -> None:
    cutoff = _due_minute(cohorts.queue_owner)
    target = _enqueue(cohorts.queue_worker, f"{_PREFIX}60", cutoff)
    before = _row(cohorts.queue_owner, target)
    request = _request(target)
    with cohorts.queue_worker.connect() as worker, worker.begin() as tx:
        provisional = _call(worker, replace(request, seconds=1))
        assert provisional is not None and provisional.lease_until < target.deadline_at
        with cohorts.queue_owner.connect() as independent:
            independent.execute(
                text("""
              SELECT pg_catalog.pg_sleep(greatest(0,extract(epoch FROM
                     (CAST(:lease_end AS timestamptz)-pg_catalog.clock_timestamp()))) +0.03)
            """),
                {"lease_end": provisional.lease_until},
            )
        with pytest.raises(DBAPIError, match="expired before commit") as err:
            tx.commit()
        assert getattr(err.value.orig, "sqlstate", None) == "P0002"
    assert _row(cohorts.queue_owner, target) == before

    start = Barrier(2, timeout=5)

    def contend() -> tuple[UUID, ...]:
        start.wait()
        with cohorts.queue_worker.begin() as worker:
            result = _call(worker, replace(request, owner=uuid4()))
            return (result.job_id,) if result is not None else ()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = (pool.submit(contend) for _ in range(2))
        obtained = first.result(timeout=10) + second.result(timeout=10)
    assert obtained == (target.job_id,)
    row, audit_count = _row(cohorts.queue_owner, target)
    assert row["state"] == "RUNNING" and row["generation"] == 1 and row["attempt"] == 1
    assert audit_count == before[1] + 1


def test_enqueue_receipt_leases_only_its_exact_test_job_through_the_adapter(
    cohorts: _Cohorts,
) -> None:
    # g10's other test leaves only an unclaimable (two-attempt) row. Take a
    # different real-minute origin if that case used this one; do not delete
    # records, fake the server clock, or consume the g30 enqueue suite's job.
    cutoff, scope = _due_minute(cohorts.queue_owner), f"{_PREFIX}10"
    with cohorts.queue_owner.connect() as conn:
        in_use, seconds_to_next = conn.execute(
            text("""
                SELECT EXISTS (
                    SELECT FROM deepnull_private.job_runs
                    WHERE job_type='forecast_slot' AND scope_key=:scope AND scheduled_at=:cutoff
                ), extract(epoch FROM (CAST(:cutoff AS timestamptz) + interval '1 minute'
                                     - pg_catalog.clock_timestamp()))
            """),
            {"scope": scope, "cutoff": cutoff},
        ).one()
    if in_use:
        sleep(min(60.0, max(0.0, float(seconds_to_next))) + 0.05)
        cutoff = _due_minute(cohorts.queue_owner)

    source = f"fixture:slot-lease-native:{uuid4().hex}"
    revision = CalendarVersion(
        version="native-fixture-slot-lease-adapter",
        known_at=cutoff - timedelta(hours=1),
        origin=DataOrigin.FIXTURE,
        sessions=(
            MarketSession(
                asset=Asset.GOLD_18K_IRR_PER_GRAM,
                source_id=source,
                starts_at=cutoff - timedelta(hours=1),
                ends_at=cutoff + timedelta(hours=2),
                state=SessionState.OPEN,
            ),
        ),
    )
    queued = enqueue_fixture_forecast_at(
        cohorts.queue_worker,
        cutoff=cutoff,
        cadence=VerifiedCadence(
            grid_minutes=10, anchor=cutoff, approval_sha256=calendar_revision_sha256(revision)
        ),
        fixture_calendar=MarketCalendar((revision,)),
        fixture_source_id=source,
        max_issue_delay=timedelta(minutes=1),
    )
    target = queued.job
    assert queued.status == "RECORDED" and target is not None
    assert target.scope_key == scope and target.state.value == "QUEUED"
    distractor = _enqueue(
        cohorts.queue_worker,
        f"qa-lease-adapter-distractor:{uuid4().hex}",
        cutoff - timedelta(microseconds=1),
    )

    def forecast_counts(owner: Engine) -> tuple[object, ...]:
        with owner.connect() as conn:
            return tuple(
                conn.execute(
                    text("""
                    SELECT (SELECT count(*) FROM deepnull_private.forecast_slots),
                           (SELECT count(*) FROM deepnull_private.forecasts),
                           (SELECT count(*) FROM deepnull_private.outcomes)
                """)
                ).one()
            )

    def queue_counts(owner: Engine) -> tuple[object, ...]:
        with owner.connect() as conn:
            return tuple(
                conn.execute(
                    text("""
                    SELECT (SELECT count(*) FROM deepnull_private.job_runs),
                           (SELECT count(*) FROM deepnull_private.job_run_events)
                """)
                ).one()
            )

    ordinary_before = queue_counts(cohorts.ordinary_owner)
    auth_before = queue_counts(cohorts.auth_owner)
    for engine in (cohorts.ordinary_worker, cohorts.auth_worker, cohorts.queue_owner):
        with pytest.raises(FixtureSlotLeaseError, match="dedicated local fixture test-queue"):
            claim_fixture_forecast_lease(engine, queued)
    assert queue_counts(cohorts.ordinary_owner) == ordinary_before
    assert queue_counts(cohorts.auth_owner) == auth_before
    before = forecast_counts(cohorts.queue_owner)
    distractor_before = _row(cohorts.queue_owner, distractor)
    _, initial_events = _row(cohorts.queue_owner, target)

    claim = claim_fixture_forecast_lease(cohorts.queue_worker, queued, lease_seconds=300)
    assert claim is not None and claim.job_id == target.job_id != distractor.job_id
    assert claim.cutoff == cutoff and cutoff <= claim.started_at < claim.deadline_at
    assert claim.lease_until == claim.deadline_at == target.deadline_at
    assert not hasattr(claim, "fence") and not hasattr(claim, "owner")
    assert claim_fixture_forecast_lease(cohorts.queue_worker, queued) is None
    assert _row(cohorts.queue_owner, distractor) == distractor_before
    assert forecast_counts(cohorts.queue_owner) == before

    stored, jobs_event_count = _row(cohorts.queue_owner, target)
    assert (stored["state"], stored["generation"], stored["attempt"]) == ("RUNNING", 1, 1)
    assert jobs_event_count == initial_events + 1
    with cohorts.queue_owner.connect() as conn:
        events = conn.execute(
            text("""
              SELECT from_state,to_state,generation
              FROM deepnull_private.job_run_events WHERE job_id=:job ORDER BY event_id
            """),
            {"job": target.job_id},
        ).all()
    assert events == [(None, "QUEUED", 0), ("QUEUED", "RUNNING", 1)]
