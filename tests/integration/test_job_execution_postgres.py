"""Execution of one preclaimed synthetic maintenance attempt on disposable PostgreSQL."""

import os
import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import (
    Connection,
    Engine,
    Integer,
    Transaction,
    cast,
    column,
    exists,
    func,
    insert,
    literal,
    make_url,
    select,
    table,
    text,
    type_coerce,
)
from sqlalchemy.engine import Dialect
from sqlalchemy.types import TypeDecorator

from deepnull.operations import job_execution
from deepnull.operations.job_execution import (
    JobCancellation,
    JobCommit,
    JobStatement,
    JobStatementRefused,
    JobStatementResult,
    RetryableJobWrite,
    run_claimed_job,
)
from deepnull.storage import make_engine
from deepnull.storage.jobs import (
    JobLease,
    JobState,
    JobStoreError,
    JobType,
    LeaseLost,
    claim_job,
    scheduler_connection,
)

pytestmark = pytest.mark.integration
_ROOT = Path(__file__).resolve().parents[2]
_KIND = JobType.MAINTENANCE
_QA_MARKERS = table(
    "data_quality_issues",
    column("issue_id"),
    column("rule_code"),
    column("severity"),
    column("observed_at"),
    schema="public",
)


def _migrate(connection: Connection) -> None:
    config = Config(str(_ROOT / "alembic.ini"))
    config.attributes["connection"] = connection
    command.upgrade(config, "head")


@pytest.fixture(scope="module")
def auth_db() -> Iterator[tuple[Engine, Engine]]:
    admin_dsn = os.getenv("DEEPNULL_TEST_AUTH_MIGRATE_DATABASE_URL")
    worker_dsn = os.getenv("DEEPNULL_TEST_WORKER_DATABASE_URL")
    if not admin_dsn or not worker_dsn:
        pytest.skip("Set disposable authentic-shaped migrator and fixture worker DSNs")
    admin_url, worker_url = map(make_url, (admin_dsn, worker_dsn))
    if (
        not re.fullmatch(r"deepnull_collectcheck_[a-z0-9_]+", admin_url.database or "")
        or not re.fullmatch(r"deepnull_test(?:_[a-z0-9_]+)?", worker_url.database or "")
        or admin_url.host not in ("db", "127.0.0.1", "::1", "localhost")
        or (admin_url.host, admin_url.port) != (worker_url.host, worker_url.port)
        or (admin_url.username, worker_url.username) != ("deepnull_migrate", "deepnull_worker")
    ):
        pytest.fail("Use only dedicated roles on a disposable authentic-shaped database")
    admin, worker = (
        make_engine(x) for x in (admin_url, worker_url.set(database=admin_url.database))
    )
    try:
        with admin.begin() as conn:
            assert conn.execute(
                text("SELECT current_database()=:db AND current_user='deepnull_migrate'"),
                {"db": admin_url.database},
            ).scalar_one()
            _migrate(conn)
            assert conn.execute(text("SELECT public.dn_fixture_db() IS FALSE")).scalar_one()
        yield admin, worker
    finally:
        worker.dispose()
        admin.dispose()


def _claim(worker: Engine, *, duration: int = 20) -> JobLease:
    lease = claim_job(worker, _KIND, uuid4(), lease_seconds=duration)
    assert lease is not None
    return lease


def _job(
    worker: Engine, *, duration: int = 20, deadline: float = 30, attempts: int = 3
) -> JobLease:
    with worker.connect() as conn:
        now: datetime = conn.execute(text("SELECT clock_timestamp()")).scalar_one()
    with scheduler_connection(worker) as handle:
        assert handle is not None
        job = handle.enqueue(
            _KIND,
            f"qa-execute:{uuid4().hex}",
            now - timedelta(seconds=1),
            now + timedelta(seconds=deadline),
            max_attempts=attempts,
        )
    lease = _claim(worker, duration=duration)
    assert lease.job.job_id == job.job_id
    return lease


def _run(
    worker: Engine, lease: JobLease, write: JobCommit, cancel: JobCancellation | None = None
) -> JobState:
    return run_claimed_job(
        worker,
        lease,
        expected_type=_KIND,
        expected_scope=lease.job.scope_key,
        write=write,
        cancellation=cancel if cancel is not None else JobCancellation(),
    )


def _mark(write: JobStatement, marker: UUID) -> JobStatementResult:
    return write(
        insert(_QA_MARKERS).values(
            issue_id=marker,
            rule_code="DN_JOB_EXECUTION_QA",
            severity="INFO",
            observed_at=func.clock_timestamp(),
        )
    )


def _mark_only(write: JobStatement, marker: UUID) -> None:
    _mark(write, marker)


def _stored(admin: Engine, lease: JobLease, marker: UUID) -> tuple[str, str | None, bool]:
    with admin.connect() as conn:
        row = conn.execute(
            text("""
              SELECT state,error_code,EXISTS(SELECT FROM public.data_quality_issues WHERE issue_id=:m)
              FROM deepnull_private.job_runs WHERE job_id=:job
            """),
            {"job": lease.job.job_id, "m": marker},
        ).one()
        return row[0], row[1], row[2]


def _delay(engine: Engine, seconds: float) -> None:
    with engine.connect() as conn:
        conn.execute(text("SELECT pg_sleep(:seconds)"), {"seconds": seconds})


def test_normal_commit_is_atomic_and_not_redelivered(auth_db: tuple[Engine, Engine]) -> None:
    admin, worker = auth_db
    lease, marker = _job(worker), uuid4()
    observed: list[JobStatementResult] = []

    def write(execute: JobStatement) -> None:
        written = _mark(execute, marker)
        observed.append(written)
        # Both write/read outputs are plain detached values, not SQLAlchemy or
        # driver handles. The read can see its own pending marker.
        selected = execute(select(exists().where(_QA_MARKERS.c.issue_id == marker)), max_rows=1)
        observed.append(selected)
        assert written == JobStatementResult(rowcount=1)
        assert selected == JobStatementResult(rows=((True,),))
        for result in (written, selected):
            assert type(result) is JobStatementResult and type(result.rows) is tuple
            assert not any(
                hasattr(result, name) for name in ("connection", "cursor", "fetchall", "commit")
            )
            retained_field = "rowcount"
            with pytest.raises(FrozenInstanceError):
                setattr(result, retained_field, 5)
        assert type(selected.rows[0]) is tuple
        assert _stored(admin, lease, marker) == ("RUNNING", None, False)

    assert _run(worker, lease, write) is JobState.SUCCEEDED, observed
    assert _stored(admin, lease, marker) == ("SUCCEEDED", None, True)
    with pytest.raises(LeaseLost):
        _run(worker, lease, lambda stmt: pytest.fail("settled work must not invoke the writer"))
    assert claim_job(worker, _KIND, uuid4(), lease_seconds=10) is None


@pytest.mark.parametrize("during_write", [False, True])
def test_cancellation_never_commits_outputs(
    auth_db: tuple[Engine, Engine], during_write: bool
) -> None:
    admin, worker = auth_db
    lease, marker, stop = _job(worker), uuid4(), JobCancellation()
    wrote, may_return = Event(), Event()

    def write(execute: JobStatement) -> None:
        _mark(execute, marker)
        wrote.set()
        assert may_return.wait(1.5)

    if during_write:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(_run, worker, lease, write, stop)
            try:
                assert wrote.wait(1)
                stop.cancel()
            finally:
                may_return.set()
            assert pending.result(timeout=3) is JobState.FAILED
    else:
        stop.cancel()
        assert _run(worker, lease, write, stop) is JobState.FAILED
    assert wrote.is_set() == during_write
    assert _stored(admin, lease, marker) == ("FAILED", "CANCELED", False)


def test_expired_deadline_discards_before_handler_and_never_catches_up(
    auth_db: tuple[Engine, Engine],
) -> None:
    admin, worker = auth_db
    lease, marker = _job(worker, deadline=1), uuid4()
    _delay(admin, 1.06)
    with pytest.raises(LeaseLost):
        _run(worker, lease, lambda _: pytest.fail("late preparation must not invoke writer"))
    assert _stored(admin, lease, marker) == ("RUNNING", None, False)
    assert claim_job(worker, _KIND, uuid4(), lease_seconds=10) is None
    with scheduler_connection(worker) as handle:
        assert handle is not None
        assert any(
            row.job_id == lease.job.job_id and row.state is JobState.MISSED
            for row in handle.reconcile()
        )
    assert _stored(admin, lease, marker) == ("MISSED", "DEADLINE_EXCEEDED", False)


def test_old_generation_never_invokes_write_and_replacement_can_commit(
    auth_db: tuple[Engine, Engine],
) -> None:
    admin, worker = auth_db
    old, marker = _job(worker, duration=1), uuid4()
    _delay(admin, 1.06)
    active = _claim(worker)
    assert active.job.job_id == old.job.job_id and active.fence.generation == 2
    with pytest.raises(LeaseLost):
        _run(worker, old, lambda _: pytest.fail("the stale attempt must not invoke the writer"))
    assert _stored(admin, old, marker) == ("RUNNING", None, False)
    assert _run(worker, active, lambda execute: _mark_only(execute, marker)) is JobState.SUCCEEDED
    assert _stored(admin, active, marker) == ("SUCCEEDED", None, True)


def test_server_deferred_fence_rolls_back_both_writes_even_after_handler_finishes(
    auth_db: tuple[Engine, Engine],
) -> None:
    admin, worker = auth_db
    lease, marker = _job(worker, duration=1), uuid4()
    finished = []

    def write(execute: JobStatement) -> None:
        _mark(execute, marker)
        execute(select(func.pg_sleep(1.08)), max_rows=1)
        finished.append(True)

    with pytest.raises(LeaseLost, match="output transaction committed"):
        _run(worker, lease, write)
    assert finished == [True]
    assert _stored(admin, lease, marker) == ("RUNNING", None, False)
    replacement = _claim(worker)
    assert replacement.job.job_id == lease.job.job_id and replacement.fence.generation == 2
    assert _run(worker, replacement, lambda _: None) is JobState.SUCCEEDED


def test_scope_and_database_role_guards_stop_before_write(auth_db: tuple[Engine, Engine]) -> None:
    admin, worker = auth_db
    lease, marker = _job(worker), uuid4()
    for wrong, kind, scope in (
        (lease, JobType.MARKET_POLL, lease.job.scope_key),
        (lease, _KIND, "other-synthetic-scope"),
        (replace(lease, fence=replace(lease.fence, owner=uuid4())), _KIND, lease.job.scope_key),
    ):
        with pytest.raises(JobStoreError, match="authorized handler"):
            run_claimed_job(
                worker,
                wrong,
                expected_type=kind,
                expected_scope=scope,
                write=lambda _: pytest.fail("wrong binding must not invoke the writer"),
                cancellation=JobCancellation(),
            )
    with pytest.raises(JobStoreError, match="dedicated worker"):
        _run(admin, lease, lambda _: pytest.fail("wrong role must not invoke the writer"))
    assert _stored(admin, lease, marker) == ("RUNNING", None, False)
    assert _run(worker, lease, lambda execute: _mark_only(execute, marker)) is JobState.SUCCEEDED


def test_transient_failure_rolls_back_and_retries_only_with_new_claim(
    auth_db: tuple[Engine, Engine],
) -> None:
    admin, worker = auth_db
    lease, marker = _job(worker, attempts=2), uuid4()

    def fail(execute: JobStatement) -> None:
        _mark(execute, marker)
        raise RetryableJobWrite("discarded internal details")

    assert _run(worker, lease, fail) is JobState.RETRY
    assert _stored(admin, lease, marker) == ("RETRY", "TRANSIENT", False)
    assert claim_job(worker, _KIND, uuid4(), lease_seconds=10) is None
    _delay(admin, 1.05)
    next_attempt = _claim(worker)
    assert next_attempt.job.job_id == lease.job.job_id and next_attempt.fence.generation == 2
    assert _run(worker, next_attempt, fail) is JobState.FAILED
    assert _stored(admin, next_attempt, marker) == ("FAILED", "TRANSIENT", False)
    assert claim_job(worker, _KIND, uuid4(), lease_seconds=10) is None


@pytest.mark.parametrize(
    "failure",
    [
        "timeout",
        "elapsed_budget",
        "statement_limit",
        "unexpected",
        "invalid_statement",
        "swallowed_sql",
        "raw_sql",
    ],
)
def test_output_tail_failures_rollback_without_partial_success(
    auth_db: tuple[Engine, Engine], failure: str
) -> None:
    admin, worker = auth_db
    lease, marker = _job(worker, attempts=1), uuid4()

    def write(execute: JobStatement) -> None:
        _mark(execute, marker)
        if failure == "timeout":
            execute(select(func.pg_sleep(2)), max_rows=1)
        elif failure == "elapsed_budget":
            execute(select(func.pg_sleep(1.05)), max_rows=1)
            execute(select(func.pg_sleep(1.05)), max_rows=1)
        elif failure == "statement_limit":
            for _ in range(16):
                execute(select(literal(1)), max_rows=1)
        elif failure == "invalid_statement":
            execute(select(cast(literal("qa"), Integer)), max_rows=1)
        elif failure == "swallowed_sql":
            for _ in range(2):
                # This must not turn a PostgreSQL rollback into reported success.
                with suppress(JobStatementRefused):
                    execute(select(cast(literal("qa"), Integer)), max_rows=1)
        elif failure == "raw_sql":
            execute(text("SELECT 1"))
        else:
            raise RuntimeError("discarded internal details")

    assert _run(worker, lease, write) is JobState.FAILED
    code = "TIMEOUT" if failure in {"timeout", "elapsed_budget"} else "INTERNAL"
    assert _stored(admin, lease, marker) == ("FAILED", code, False)


def test_autocommit_cannot_record_a_separate_success(auth_db: tuple[Engine, Engine]) -> None:
    admin, worker = auth_db
    lease, marker = _job(worker), uuid4()
    autocommit = worker.execution_options(isolation_level="AUTOCOMMIT")
    with pytest.raises(JobStoreError, match="requires an explicit PostgreSQL transaction"):
        _run(autocommit, lease, lambda _: pytest.fail("must refuse autocommit before handler"))
    with pytest.raises(JobStoreError, match="cannot stream transaction results"):
        _run(
            worker.execution_options(stream_results=True),
            lease,
            lambda _: pytest.fail("must refuse stream before handler"),
        )
    assert _stored(admin, lease, marker) == ("RUNNING", None, False)
    assert _run(worker, lease, lambda execute: _mark_only(execute, marker)) is JobState.SUCCEEDED


def test_monotonic_cap_is_rechecked_in_commit_gate(
    auth_db: tuple[Engine, Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    admin, worker = auth_db
    lease, marker = _job(worker, attempts=1), uuid4()
    tick = [0.0]
    original_commit = JobCancellation._commit

    def resume_late(token: JobCancellation, tx: Transaction, until: float) -> None:
        # Advance only after the output writer's final check, before entering
        # the gated commit path. The DB lease itself remains live in this test.
        tick[0] = until
        original_commit(token, tx, until)

    monkeypatch.setattr(job_execution, "monotonic", lambda: tick[0])
    monkeypatch.setattr(JobCancellation, "_commit", resume_late)
    assert _run(worker, lease, lambda execute: _mark_only(execute, marker)) is JobState.FAILED
    assert _stored(admin, lease, marker) == ("FAILED", "TIMEOUT", False)


class _FailDuringMaterialization(TypeDecorator[int]):
    impl = Integer
    cache_ok = True

    def process_result_value(self, value: int | None, dialect: Dialect) -> int | None:
        if value == 2:
            raise ValueError("synthetic result decoder error after SQL execution")
        return value


def test_swallowed_fetch_exception_after_sql_still_rolls_back(
    auth_db: tuple[Engine, Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    admin, worker = auth_db
    lease, marker = _job(worker, attempts=1), uuid4()
    caught: list[str] = []
    processed: list[int | None] = []
    original_decoder = _FailDuringMaterialization.process_result_value

    def decoder(
        self: _FailDuringMaterialization, value: int | None, dialect: Dialect
    ) -> int | None:
        processed.append(value)
        return original_decoder(self, value, dialect)

    monkeypatch.setattr(_FailDuringMaterialization, "process_result_value", decoder)

    def write(execute: JobStatement) -> None:
        _mark(execute, marker)
        try:
            execute(
                select(type_coerce(func.generate_series(1, 2), _FailDuringMaterialization())),
                max_rows=2,
            )
        except JobStatementRefused as exc:
            assert exc.__context__ is None and not hasattr(exc, "orig")
            caught.append(str(exc))

    assert _run(worker, lease, write) is JobState.FAILED
    assert processed == [1, 2]
    assert caught == ["worker statement refused"]
    assert _stored(admin, lease, marker) == ("FAILED", "INTERNAL", False)


@pytest.mark.parametrize(
    "not_allowed",
    [
        "oversized",
        "unbounded",
        "over_hard_cap",
        "stream",
        "yield_per",
        "returning",
        "nonscalar",
        "wide_cell",
    ],
)
def test_rejected_read_or_result_never_allows_partial_commit(
    auth_db: tuple[Engine, Engine], not_allowed: str
) -> None:
    admin, worker = auth_db
    lease, marker = _job(worker, attempts=1), uuid4()
    caught: list[str] = []

    def write(execute: JobStatement) -> None:
        _mark(execute, marker)
        try:
            if not_allowed == "unbounded":
                execute(select(literal(1)))
            elif not_allowed == "over_hard_cap":
                execute(select(literal(1)), max_rows=33)
            elif not_allowed == "oversized":
                execute(select(func.generate_series(1, 3)), max_rows=2)
            elif not_allowed == "stream":
                execute(select(literal(1)).execution_options(stream_results=True), max_rows=1)
            elif not_allowed == "yield_per":
                execute(select(literal(1)).execution_options(yield_per=1), max_rows=1)
            elif not_allowed == "returning":
                execute(insert(_QA_MARKERS).returning(_QA_MARKERS.c.issue_id))
            elif not_allowed == "nonscalar":
                execute(
                    select(func.array_append(func.string_to_array(literal("1"), ","), "2")),
                    max_rows=1,
                )
            else:
                execute(select(func.repeat("x", 4097)), max_rows=1)
        except JobStatementRefused as exc:
            caught.append(str(exc))

    assert _run(worker, lease, write) is JobState.FAILED
    assert caught == ["worker statement refused"]
    assert _stored(admin, lease, marker) == ("FAILED", "INTERNAL", False)
