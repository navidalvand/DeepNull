"""Authenticated PostgreSQL leases and actual role-bootstrap audit on synthetic jobs."""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, Engine, make_url, text
from sqlalchemy.exc import DBAPIError

from deepnull.storage import make_engine
from deepnull.storage.jobs import (
    JobErrorCode,
    JobFence,
    JobState,
    JobStoreError,
    JobType,
    LeaseLost,
    SchedulerLost,
    claim_job,
    complete_job,
    fail_job,
    is_lease_loss,
    scheduler_connection,
)
from deepnull.storage.postgres import SCHEMA_REVISION

pytestmark = pytest.mark.integration
_ROOT = Path(__file__).resolve().parents[2]


def _config(conn: Connection) -> Config:
    config = Config(str(_ROOT / "alembic.ini"))
    config.attributes["connection"] = conn
    return config


def _attest_test_login(conn: Connection, role: str) -> None:
    name = conn.engine.url.database
    if os.getenv("DEEPNULL_PROFILE") != "test" or not re.fullmatch(
        r"deepnull_test(?:_[a-z0-9_]+)?", name or ""
    ):
        pytest.fail(
            "Job lease integration requires the test profile and a disposable database name"
        )
    trusted: bool = conn.execute(
        text("""
          SELECT db.datname=:db AND session_user=:role AND current_user=session_user
             AND pg_catalog.pg_get_userbyid(db.datdba)='deepnull_migrate'
             AND r.rolcanlogin AND NOT (
               r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication
               OR r.rolbypassrls OR r.rolinherit
             ) AND NOT EXISTS (SELECT FROM pg_catalog.pg_auth_members m WHERE m.member=r.oid)
          FROM pg_catalog.pg_database db
          JOIN pg_catalog.pg_roles r ON r.rolname=session_user
          WHERE db.datname=pg_catalog.current_database()
        """),
        {"db": name, "role": role},
    ).scalar_one()
    if trusted is not True:
        pytest.fail("Job lease integration requires an attested disposable DB and dedicated login")


def _require_fixture_profile(conn: Connection) -> None:
    if conn.execute(text("SELECT public.dn_fixture_db()")).scalar_one() is not True:
        pytest.fail("Job lease integration requires the physical fixture database profile")


# PostgreSQL reserves OIDs below FirstNormalObjectId (16384) for bootstrap
# objects; ordinary user DDL allocates at or above it. Shared dependencies
# are scoped to this DB so unrelated cluster roles/databases are not probed.
_FIRST_NORMAL_OID = 16384
_BLANK_TEST_DATABASE = text("""
  SELECT (SELECT array_agg(nspname::text ORDER BY nspname::text COLLATE "C")
          FROM pg_catalog.pg_namespace)
         = ARRAY['information_schema','pg_catalog','pg_toast','public']::text[]
    AND (SELECT array_agg(extname::text) FROM pg_catalog.pg_extension)=ARRAY['plpgsql']::text[]
    AND NOT EXISTS (SELECT FROM pg_catalog.pg_depend WHERE objid>=:first_normal_oid)
    AND NOT EXISTS (
      SELECT FROM pg_catalog.pg_shdepend AS obj
      JOIN pg_catalog.pg_database AS db ON db.oid=obj.dbid
      WHERE db.datname=pg_catalog.current_database() AND obj.objid>=:first_normal_oid
    )
    AND NOT EXISTS (
      SELECT FROM pg_catalog.pg_class WHERE oid>=:first_normal_oid
      UNION ALL SELECT FROM pg_catalog.pg_proc WHERE oid>=:first_normal_oid
      UNION ALL SELECT FROM pg_catalog.pg_type WHERE oid>=:first_normal_oid
      UNION ALL SELECT FROM pg_catalog.pg_cast WHERE oid>=:first_normal_oid
      UNION ALL SELECT FROM pg_catalog.pg_language WHERE oid>=:first_normal_oid
    )
""")


def _prepare_test_schema(conn: Connection) -> None:
    _attest_test_login(conn, "deepnull_migrate")
    # The physical-mode helper is installed by the first migration. Its
    # absence alone never authorizes touching a populated, unrecognized DB.
    if conn.execute(
        text("SELECT pg_catalog.to_regprocedure('public.dn_fixture_db()') IS NOT NULL")
    ).scalar_one():
        _require_fixture_profile(conn)
    elif (
        conn.execute(_BLANK_TEST_DATABASE, {"first_normal_oid": _FIRST_NORMAL_OID}).scalar_one()
        is not True
    ):
        pytest.fail("Job lease integration refuses a nonblank unrecognized test database")
    command.upgrade(_config(conn), "head")
    _require_fixture_profile(conn)
    if conn.execute(text("SELECT version_num FROM public.alembic_version")).scalars().all() != [
        SCHEMA_REVISION
    ]:
        pytest.fail("Job lease integration requires the expected Alembic head")


@contextmanager
def _rollback(engine: Engine) -> Iterator[Connection]:
    with engine.connect() as conn, conn.begin() as txn:
        try:
            _attest_test_login(conn, "deepnull_migrate")
            _require_fixture_profile(conn)
            yield conn
        finally:
            txn.rollback()


@pytest.fixture(scope="module")
def databases() -> Iterator[tuple[Engine, Engine, Engine]]:
    names = (
        "DEEPNULL_TEST_DATABASE_URL",
        "DEEPNULL_TEST_WORKER_DATABASE_URL",
        "DEEPNULL_TEST_API_DATABASE_URL",
    )
    configured = [os.getenv(name) for name in names]
    if not all(configured):
        pytest.skip("Set dedicated fixture migrator, worker and API database URLs")
    admin_url, worker_url, api_url = [make_url(url) for url in configured if url is not None]
    if (
        not re.fullmatch(r"deepnull_test(?:_[a-z0-9_]+)?", admin_url.database or "")
        or any(
            url.database != admin_url.database
            or url.host not in ("db", "127.0.0.1", "::1", "localhost")
            or (url.host, url.port or 5432) != (admin_url.host, admin_url.port or 5432)
            for url in (admin_url, worker_url, api_url)
        )
        or [u.username for u in (admin_url, worker_url, api_url)]
        != ["deepnull_migrate", "deepnull_worker", "deepnull_api"]
    ):
        pytest.fail("Use only a disposable fixture database with three dedicated logins")
    admin, worker, api = (make_engine(url) for url in (admin_url, worker_url, api_url))
    try:
        for engine, role in ((worker, "deepnull_worker"), (api, "deepnull_api")):
            with engine.connect() as conn:
                _attest_test_login(conn, role)
        with admin.begin() as conn:
            _prepare_test_schema(conn)
        yield admin, worker, api
    finally:
        for engine in (admin, worker, api):
            engine.dispose()


def test_schema_preflight_does_not_migrate_or_change_populated_unrecognized_db(
    databases: tuple[Engine, Engine, Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    admin, _worker, _api = databases
    # Emulate an unrecognized populated DB within the attested disposable
    # fixture's rollback transaction. Both the temporary marker and rename
    # are removed by rollback, and no existing data is dropped or modified.
    with _rollback(admin) as conn:
        conn.exec_driver_sql(
            "ALTER FUNCTION public.dn_fixture_db() RENAME TO qa_hidden_fixture_profile"
        )
        conn.exec_driver_sql("CREATE TABLE public.qa_unrecognized_shape (value text NOT NULL)")
        conn.execute(
            text("INSERT INTO public.qa_unrecognized_shape VALUES (:marker)"),
            {"marker": "synthetic marker preserved"},
        )

        def unexpected_upgrade(*_args: object, **_kwargs: object) -> None:
            pytest.fail("unrecognized populated test database reached migration")

        monkeypatch.setattr(command, "upgrade", unexpected_upgrade)
        with pytest.raises(pytest.fail.Exception, match="refuses a nonblank unrecognized"):
            _prepare_test_schema(conn)
        assert conn.execute(
            text("SELECT value FROM public.qa_unrecognized_shape")
        ).scalar_one() == ("synthetic marker preserved")
        assert conn.execute(
            text("SELECT version_num FROM public.alembic_version")
        ).scalar_one() == (SCHEMA_REVISION)


def test_schema_preflight_accepts_warm_recognized_fixture(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    admin, _worker, _api = databases
    with _rollback(admin) as conn:
        _prepare_test_schema(conn)


def _now(engine: Engine) -> datetime:
    with engine.connect() as conn:
        return conn.execute(text("SELECT clock_timestamp()")).scalar_one()


def _near(engine: Engine) -> tuple[datetime, datetime]:
    now = _now(engine)
    return now - timedelta(seconds=1), now + timedelta(seconds=30)


def _delay(engine: Engine, seconds: float) -> None:
    with engine.connect() as conn:
        conn.execute(text("SELECT pg_sleep(:seconds)"), {"seconds": seconds})


def _assert_state(error: pytest.ExceptionInfo[DBAPIError], expected: str) -> None:
    assert getattr(error.value.orig, "sqlstate", None) == expected


def test_scheduler_session_exclusivity_idempotence_and_reacquire(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    _admin, worker, _api = databases
    start, deadline = _near(worker)
    scope = f"qa-scheduler:{uuid4().hex}"
    zone = timezone(timedelta(hours=3, minutes=30))
    with scheduler_connection(worker) as first:
        assert first is not None
        with scheduler_connection(worker) as busy:
            assert busy is None
        job = first.enqueue(JobType.MAINTENANCE, scope, start, deadline)
        duplicate = first.enqueue(
            JobType.MAINTENANCE, scope, start.astimezone(zone), deadline.astimezone(zone)
        )
        assert job == duplicate and job.state is JobState.QUEUED and job.generation == 0
        with pytest.raises(DBAPIError, match="frozen schedule") as conflict:
            first.enqueue(JobType.MAINTENANCE, scope, start, deadline, max_attempts=2)
        _assert_state(conflict, "23505")
        first._conn.invalidate()
        with pytest.raises(SchedulerLost):
            first.enqueue(JobType.MAINTENANCE, scope, start, deadline)
        with scheduler_connection(worker) as replacement:
            assert replacement is not None
            assert replacement.enqueue(JobType.MAINTENANCE, scope, start, deadline) == job
    with pytest.raises(SchedulerLost):
        first.reconcile()
    lease = claim_job(worker, JobType.MAINTENANCE, uuid4(), lease_seconds=10)
    assert lease is not None and lease.job.job_id == job.job_id
    with worker.begin() as conn:
        complete_job(conn, lease.fence)


def test_claim_skips_locked_rows_and_racing_same_scope_is_bounded(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    admin, worker, _api = databases
    start, deadline = _near(worker)
    a = f"qa-locked:{uuid4().hex}"
    b = f"qa-available:{uuid4().hex}"
    with scheduler_connection(worker) as scheduler:
        assert scheduler is not None
        blocked = scheduler.enqueue(
            JobType.SOURCE_HEALTH, a, start - timedelta(seconds=1), deadline
        )
        ready = scheduler.enqueue(JobType.SOURCE_HEALTH, b, start, deadline)
        later = scheduler.enqueue(
            JobType.SOURCE_HEALTH, b, start + timedelta(milliseconds=5), deadline
        )
    with admin.begin() as conn:
        conn.execute(
            text("SELECT job_id FROM deepnull_private.job_runs WHERE job_id=:id FOR UPDATE"),
            {"id": blocked.job_id},
        )
        with ThreadPoolExecutor(max_workers=2) as pool:
            candidates = list(
                pool.map(
                    lambda _: claim_job(worker, JobType.SOURCE_HEALTH, uuid4(), lease_seconds=10),
                    range(2),
                )
            )
        live = [lease for lease in candidates if lease is not None]
        assert len(live) == 1 and live[0].job.job_id == ready.job_id
        assert claim_job(worker, JobType.SOURCE_HEALTH, uuid4(), lease_seconds=10) is None
    with worker.begin() as conn:
        complete_job(conn, live[0].fence)
    next_job = claim_job(worker, JobType.SOURCE_HEALTH, uuid4(), lease_seconds=10)
    assert next_job is not None and next_job.job.job_id == blocked.job_id
    last_job = claim_job(worker, JobType.SOURCE_HEALTH, uuid4(), lease_seconds=10)
    assert last_job is not None and last_job.job.job_id == later.job_id
    for lease in (next_job, last_job):
        with worker.begin() as conn:
            complete_job(conn, lease.fence)


def test_expired_worker_wrong_owner_and_old_generation_fail_fence(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    admin, worker, _api = databases
    start, deadline = _near(worker)
    with scheduler_connection(worker) as scheduler:
        assert scheduler is not None
        job = scheduler.enqueue(JobType.MARKET_POLL, f"qa-fence:{uuid4().hex}", start, deadline)
    first = claim_job(worker, JobType.MARKET_POLL, uuid4(), lease_seconds=1)
    assert first is not None and first.fence.generation == 1
    with pytest.raises(LeaseLost), worker.begin() as conn:
        complete_job(conn, replace(first.fence, owner=uuid4()))
    _delay(admin, 1.05)
    with pytest.raises(LeaseLost), worker.begin() as conn:
        complete_job(conn, first.fence)
    second = claim_job(worker, JobType.MARKET_POLL, uuid4(), lease_seconds=10)
    assert second is not None and second.job.attempt == 2 and second.fence.generation == 2
    with pytest.raises(LeaseLost), worker.begin() as conn:
        complete_job(conn, replace(second.fence, generation=1))
    with worker.begin() as conn:
        complete_job(conn, second.fence)
    assert claim_job(worker, JobType.MARKET_POLL, uuid4(), lease_seconds=10) is None
    with admin.connect() as conn:
        rows = conn.execute(
            text("""
            SELECT from_state,to_state,generation,owner FROM deepnull_private.job_run_events
            WHERE job_id=:id ORDER BY event_id
        """),
            {"id": job.job_id},
        ).all()
    assert rows == [
        (None, "QUEUED", 0, None),
        ("QUEUED", "RUNNING", 1, first.fence.owner),
        ("RUNNING", "RUNNING", 2, second.fence.owner),
        ("RUNNING", "SUCCEEDED", 2, second.fence.owner),
    ]


def test_late_commit_rolls_back_settlement_and_other_writes(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    admin, worker, _api = databases
    start, deadline = _near(worker)
    with scheduler_connection(worker) as scheduler:
        assert scheduler is not None
        job = scheduler.enqueue(
            JobType.EVALUATION_ROLLUP, f"qa-commit:{uuid4().hex}", start, deadline
        )
    leased = claim_job(worker, JobType.EVALUATION_ROLLUP, uuid4(), lease_seconds=1)
    assert leased is not None
    marker = uuid4()
    with (
        pytest.raises(DBAPIError, match="lease expired before commit") as expired,
        worker.begin() as conn,
    ):
        complete_job(conn, leased.fence)
        conn.execute(
            text("""
          INSERT INTO public.data_quality_issues(issue_id,rule_code,severity,observed_at)
          VALUES (:marker,'TEST_ONLY','INFO',clock_timestamp())
        """),
            {"marker": marker},
        )
        conn.execute(text("SELECT pg_sleep(1.1)"))
    assert is_lease_loss(expired.value)
    with admin.connect() as conn:
        assert (
            conn.execute(
                text("SELECT state FROM deepnull_private.job_runs WHERE job_id=:id"),
                {"id": job.job_id},
            ).scalar_one()
            == "RUNNING"
        )
        assert not conn.execute(
            text("SELECT EXISTS(SELECT FROM public.data_quality_issues WHERE issue_id=:id)"),
            {"id": marker},
        ).scalar_one()
    replacement = claim_job(worker, JobType.EVALUATION_ROLLUP, uuid4(), lease_seconds=10)
    assert replacement is not None and replacement.fence.generation == 2
    with worker.begin() as conn:
        complete_job(conn, replacement.fence)


def test_retry_delay_and_attempt_exhaustion(databases: tuple[Engine, Engine, Engine]) -> None:
    admin, worker, _api = databases
    start, deadline = _near(worker)
    with scheduler_connection(worker) as scheduler:
        assert scheduler is not None
        scheduler.enqueue(
            JobType.NEWS_POLL, f"qa-retry:{uuid4().hex}", start, deadline, max_attempts=2
        )
    first = claim_job(worker, JobType.NEWS_POLL, uuid4(), lease_seconds=10)
    assert first is not None
    with pytest.raises(JobStoreError), worker.begin() as conn:
        fail_job(conn, first.fence, error=JobErrorCode.INTERNAL, retry_seconds=1)
    with worker.begin() as conn:
        assert (
            fail_job(conn, first.fence, error=JobErrorCode.TIMEOUT, retry_seconds=1)
            is JobState.RETRY
        )
    assert claim_job(worker, JobType.NEWS_POLL, uuid4(), lease_seconds=10) is None
    _delay(admin, 1.05)
    second = claim_job(worker, JobType.NEWS_POLL, uuid4(), lease_seconds=10)
    assert second is not None and second.job.attempt == 2
    with worker.begin() as conn:
        assert (
            fail_job(conn, second.fence, error=JobErrorCode.TRANSIENT, retry_seconds=1)
            is JobState.FAILED
        )
    assert claim_job(worker, JobType.NEWS_POLL, uuid4(), lease_seconds=10) is None


def test_missed_deadline_and_bounded_reconciliation(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    admin, worker, _api = databases
    now = _now(worker)
    with scheduler_connection(worker) as scheduler:
        assert scheduler is not None
        miss = scheduler.enqueue(
            JobType.FORECAST_SLOT,
            f"qa-no-catchup:{uuid4().hex}",
            now - timedelta(minutes=2),
            now - timedelta(minutes=1),
        )
        assert miss.state is JobState.MISSED and miss.error_code is JobErrorCode.DEADLINE_EXCEEDED
        early = scheduler.enqueue(
            JobType.FORECAST_SLOT,
            f"qa-queued-close:{uuid4().hex}",
            now - timedelta(seconds=1),
            now + timedelta(seconds=1),
        )
        exhausted = scheduler.enqueue(
            JobType.RESOLVE_OUTCOMES,
            f"qa-run-expire:{uuid4().hex}",
            now - timedelta(seconds=1),
            now + timedelta(seconds=30),
            max_attempts=1,
        )
        overdue = claim_job(worker, JobType.RESOLVE_OUTCOMES, uuid4(), lease_seconds=1)
        assert overdue is not None and overdue.job.job_id == exhausted.job_id
        _delay(admin, 1.1)
        assert claim_job(worker, JobType.FORECAST_SLOT, uuid4(), lease_seconds=10) is None
        batch = scheduler.reconcile(max_jobs=1)
        assert (
            len(batch) == 1
            and batch[0].job_id == early.job_id
            and batch[0].state is JobState.MISSED
        )
        second = scheduler.reconcile()
        assert len(second) == 1 and second[0].job_id == exhausted.job_id
        assert (
            second[0].state is JobState.FAILED
            and second[0].error_code is JobErrorCode.LEASE_EXPIRED
        )


def test_direct_role_and_sql_bounds(databases: tuple[Engine, Engine, Engine]) -> None:
    admin, worker, api = databases
    for engine, stmt in (
        (api, "SELECT * FROM deepnull_job_api.claim_job('maintenance',gen_random_uuid(),1)"),
        (worker, "SELECT * FROM deepnull_private.job_runs"),
        (worker, "SELECT * FROM deepnull_private.job_run_events"),
        (worker, "SELECT * FROM deepnull_job_api.reconcile_jobs(100)"),
        (
            worker,
            "SELECT * FROM deepnull_job_api.enqueue_job(gen_random_uuid(),'maintenance','qa',now(),now()+interval '1 minute',1)",
        ),
    ):
        with pytest.raises(DBAPIError) as error, engine.begin() as conn:
            conn.execute(text(stmt))
        _assert_state(error, "42501")
    with pytest.raises(JobStoreError), scheduler_connection(admin):
        pass
    with pytest.raises(JobStoreError):
        claim_job(worker, JobType.MAINTENANCE, uuid4(), lease_seconds=301)
    with pytest.raises(DBAPIError, match="lease bounds") as error, worker.begin() as conn:
        conn.execute(
            text("SELECT * FROM deepnull_job_api.claim_job('maintenance',gen_random_uuid(),301)")
        )
    _assert_state(error, "22023")
    with worker.connect() as conn, pytest.raises(JobStoreError):
        complete_job(conn, JobFence(uuid4(), uuid4(), 1))


@pytest.fixture
def audit_sql() -> str:
    compose_path = _ROOT / "compose.yaml"
    if not compose_path.is_file():
        pytest.fail("The checked-in Compose file must be mounted for exact bootstrap audit")
    compose = yaml.safe_load(compose_path.read_text())
    block = compose["services"]["db-roles"]["command"][0]
    found = re.findall(r"DO \$\$\$\$ BEGIN.*?END \$\$\$\$;", block, flags=re.DOTALL)
    if len(found) != 2:
        pytest.fail("Cannot uniquely identify the two Compose role-audit blocks")
    return "\n".join(found).replace("$$$$", "$$")


def _prepare_bootstrap_audit(conn: Connection) -> None:
    name = conn.engine.url.database
    assert name and re.fullmatch(r"deepnull_test(?:_[a-z0-9_]+)?", name)
    conn.exec_driver_sql(f"REVOKE TEMPORARY ON DATABASE {name} FROM PUBLIC")


@pytest.mark.parametrize("old_schema", [True, False])
def test_exact_compose_audit_accepts_p01_and_the_scoped_worker_functions(
    databases: tuple[Engine, Engine, Engine],
    audit_sql: str,
    old_schema: bool,
) -> None:
    admin, _worker, _api = databases
    with _rollback(admin) as conn:
        if old_schema:
            command.downgrade(_config(conn), "p01_0001")
        _prepare_bootstrap_audit(conn)
        conn.exec_driver_sql(audit_sql)


@pytest.mark.parametrize(
    "tamper",
    [
        "ALTER FUNCTION deepnull_job_api.claim_job(text,uuid,integer) RESET search_path",
        "GRANT EXECUTE ON FUNCTION deepnull_job_api.claim_job(text,uuid,integer) TO PUBLIC",
        "GRANT EXECUTE ON FUNCTION deepnull_job_api.claim_job(text,uuid,integer) TO deepnull_api",
        "GRANT EXECUTE ON FUNCTION deepnull_job_api.claim_job(text,uuid,integer) TO deepnull_worker WITH GRANT OPTION",
        "GRANT USAGE ON SCHEMA deepnull_job_api TO PUBLIC",
        "GRANT SELECT ON deepnull_private.job_runs TO deepnull_worker",
        "CREATE FUNCTION deepnull_job_api.claim_job(text,uuid,bigint) RETURNS integer "
        "LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$ SELECT 1 $$; "
        "REVOKE ALL ON FUNCTION deepnull_job_api.claim_job(text,uuid,bigint) FROM PUBLIC; "
        "GRANT EXECUTE ON FUNCTION deepnull_job_api.claim_job(text,uuid,bigint) TO deepnull_worker",
    ],
)
def test_exact_compose_audit_rejects_tampered_search_path_privileges_and_overload(
    databases: tuple[Engine, Engine, Engine],
    audit_sql: str,
    tamper: str,
) -> None:
    admin, _worker, _api = databases
    with _rollback(admin) as conn:
        _prepare_bootstrap_audit(conn)
        conn.exec_driver_sql(tamper)
        with pytest.raises(DBAPIError, match="Unsafe existing DeepNull privileges"):
            conn.exec_driver_sql(audit_sql)


def test_database_caps_active_queue_but_retains_idempotent_and_missed_records(
    databases: tuple[Engine, Engine, Engine],
) -> None:
    admin, worker, _api = databases
    now = _now(worker)
    start, deadline = now + timedelta(minutes=5), now + timedelta(minutes=6)
    group = f"qa-cap:{uuid4().hex}"
    try:
        with scheduler_connection(worker) as scheduler:
            assert scheduler is not None
            first = scheduler.enqueue(JobType.NEWS_ENRICH, f"{group}:0", start, deadline)
            for i in range(1, 100):
                scheduler.enqueue(JobType.NEWS_ENRICH, f"{group}:{i}", start, deadline)
            with pytest.raises(DBAPIError, match="queue is full") as saturated:
                scheduler.enqueue(JobType.NEWS_ENRICH, f"{group}:100", start, deadline)
            _assert_state(saturated, "54000")
            assert scheduler.enqueue(JobType.NEWS_ENRICH, f"{group}:0", start, deadline) == first
            missed = scheduler.enqueue(
                JobType.FORECAST_SLOT,
                f"{group}:missed",
                now - timedelta(seconds=10),
                now - timedelta(seconds=5),
            )
            assert missed.state is JobState.MISSED
    finally:
        # Keep the capacity regression order-independent in the disposable
        # shared test database. Touch only this UUID prefix's synthetic jobs.
        with admin.begin() as conn:
            _attest_test_login(conn, "deepnull_migrate")
            _require_fixture_profile(conn)
            conn.execute(
                text("""
                UPDATE deepnull_private.job_runs
                SET state='MISSED',finished_at=clock_timestamp(),error_code='DEADLINE_EXCEEDED'
                WHERE scope_key LIKE :scope AND job_type='news_enrich' AND state='QUEUED'
            """),
                {"scope": group + ":%"},
            )
