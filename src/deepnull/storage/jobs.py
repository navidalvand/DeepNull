"""Private queue primitives. Importing or opening a lease does not run a job handler."""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Final
from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, RowMapping, text
from sqlalchemy.exc import DBAPIError

from deepnull.clock import as_utc
from deepnull.storage.postgres import make_engine

_SCHEDULER_CLASS: Final = 72508831
_SCHEDULER_LOCK: Final = 1
_SCOPE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}")


class JobStoreError(ValueError):
    """Invalid or unauthorized worker operation."""


class SchedulerLost(JobStoreError):
    """Stop scheduling; a new dedicated scheduler connection is required."""


class LeaseLost(JobStoreError):
    """A different attempt owns this job or the deadline passed."""


class JobType(StrEnum):
    MARKET_POLL = "market_poll"
    NEWS_POLL = "news_poll"
    NEWS_ENRICH = "news_enrich"
    FORECAST_SLOT = "forecast_slot"
    RESOLVE_OUTCOMES = "resolve_outcomes"
    SOURCE_HEALTH = "source_health"
    EVALUATION_ROLLUP = "evaluation_rollup"
    MAINTENANCE = "maintenance"


class JobState(StrEnum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    RETRY = "RETRY"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    MISSED = "MISSED"


class JobErrorCode(StrEnum):
    TRANSIENT = "TRANSIENT"
    TIMEOUT = "TIMEOUT"
    INTERNAL = "INTERNAL"
    CANCELED = "CANCELED"
    LEASE_EXPIRED = "LEASE_EXPIRED"
    DEADLINE_EXCEEDED = "DEADLINE_EXCEEDED"


@dataclass(frozen=True, slots=True)
class JobRun:
    job_id: UUID
    job_key: str
    job_type: JobType
    scope_key: str
    scheduled_at: datetime
    deadline_at: datetime
    state: JobState
    generation: int
    attempt: int
    max_attempts: int
    owner: UUID | None
    lease_until: datetime | None
    next_retry_at: datetime | None
    error_code: JobErrorCode | None
    finished_at: datetime | None
    duration_ms: int | None


@dataclass(frozen=True, slots=True)
class JobFence:
    job_id: UUID
    owner: UUID
    generation: int


@dataclass(frozen=True, slots=True)
class JobLease:
    job: JobRun
    fence: JobFence


def _result(row: RowMapping) -> JobRun:
    return JobRun(
        job_id=row.job_id,
        job_key=row.job_key,
        job_type=JobType(row.job_type),
        scope_key=row.scope_key,
        scheduled_at=as_utc(row.scheduled_at),
        deadline_at=as_utc(row.deadline_at),
        state=JobState(row.state),
        generation=row.generation,
        attempt=row.attempt,
        max_attempts=row.max_attempts,
        owner=row.owner,
        lease_until=as_utc(row.lease_until) if row.lease_until is not None else None,
        next_retry_at=as_utc(row.next_retry_at) if row.next_retry_at is not None else None,
        error_code=JobErrorCode(row.error_code) if row.error_code is not None else None,
        finished_at=as_utc(row.finished_at) if row.finished_at is not None else None,
        duration_ms=row.duration_ms,
    )


def _worker_pid(conn: Connection) -> int:
    result = conn.execute(
        text("""
      SELECT pg_backend_pid() AS pid,
        current_database()=:database AND session_user='deepnull_worker'
          AND current_user=session_user AND NOT (
            r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls)
          AND NOT EXISTS (SELECT FROM pg_catalog.pg_auth_members m WHERE m.member=r.oid) AS trusted
      FROM pg_catalog.pg_roles r WHERE r.rolname=current_user
    """),
        {"database": conn.engine.url.database},
    ).one()
    if result.trusted is not True:
        raise JobStoreError("An authenticated dedicated worker database login is required")
    pid: int = result.pid
    return pid


def _bounded(value: object, lower: int, upper: int) -> bool:
    return type(value) is int and lower <= value <= upper


def _valid_uuid(value: object) -> bool:
    return isinstance(value, UUID) and value.int != 0


class Scheduler:
    """Single-consumer job scheduling operations on one pinned PostgreSQL session."""

    def __init__(self, conn: Connection, backend_pid: int) -> None:
        self._conn = conn
        self._backend_pid = backend_pid

    def _ensure_current(self) -> None:
        if (
            self._conn.closed
            or self._conn.invalidated
            or _worker_pid(self._conn) != self._backend_pid
        ):
            raise SchedulerLost("The active scheduler SQL connection was lost")

    def enqueue(
        self,
        job_type: JobType,
        scope_key: str,
        scheduled_at: datetime,
        deadline_at: datetime,
        *,
        max_attempts: int = 3,
    ) -> JobRun:
        if (
            not isinstance(job_type, JobType)
            or not isinstance(scope_key, str)
            or not _SCOPE.fullmatch(scope_key)
            or not _bounded(max_attempts, 1, 3)
        ):
            raise JobStoreError("Invalid job scope, type or attempt bound")
        scheduled, deadline = as_utc(scheduled_at), as_utc(deadline_at)
        if deadline <= scheduled:
            raise JobStoreError("Job deadline must be later than scheduled time")
        if self._conn.closed or self._conn.invalidated:
            raise SchedulerLost("The active scheduler SQL connection was lost")
        with self._conn.begin():
            self._ensure_current()
            row = (
                self._conn.execute(
                    text("""
                SELECT * FROM deepnull_job_api.enqueue_job(:id,:type,:scope,:scheduled,:deadline,:attempts)
            """),
                    {
                        "id": uuid4(),
                        "type": job_type.value,
                        "scope": scope_key,
                        "scheduled": scheduled,
                        "deadline": deadline,
                        "attempts": max_attempts,
                    },
                )
                .mappings()
                .one()
            )
            return _result(row)

    def reconcile(self, *, max_jobs: int = 100) -> tuple[JobRun, ...]:
        """Finalize bounded stale/exhausted jobs; eligible expired leases stay claimable."""
        if not _bounded(max_jobs, 1, 100):
            raise JobStoreError("Job reconciliation count must be between 1 and 100")
        if self._conn.closed or self._conn.invalidated:
            raise SchedulerLost("The active scheduler SQL connection was lost")
        with self._conn.begin():
            self._ensure_current()
            rows = self._conn.execute(
                text("SELECT * FROM deepnull_job_api.reconcile_jobs(:limit)"), {"limit": max_jobs}
            ).mappings()
            return tuple(_result(row) for row in rows)


@contextmanager
def scheduler_connection(engine: Engine) -> Iterator[Scheduler | None]:
    """Nonblocking exclusive scheduler; physical close always releases its lock.

    No pooling, retry or transparent scheduler reacquisition. A broken connection
    requires the caller to stop scheduling and enter a new context explicitly.
    """
    dedicated = make_engine(engine.url, dedicated=True)
    try:
        with dedicated.connect() as conn:
            with conn.begin():
                pid = _worker_pid(conn)
                locked: bool = conn.execute(
                    text("SELECT pg_try_advisory_lock(:classid,:key)"),
                    {"classid": _SCHEDULER_CLASS, "key": _SCHEDULER_LOCK},
                ).scalar_one()
            yield Scheduler(conn, pid) if locked else None
    finally:
        dedicated.dispose()


def claim_job(
    engine: Engine, job_type: JobType, owner: UUID, *, lease_seconds: int
) -> JobLease | None:
    """Claim at most one due job, skipping locked rows, and commit the claim."""
    if (
        not isinstance(job_type, JobType)
        or not _valid_uuid(owner)
        or not _bounded(lease_seconds, 1, 300)
    ):
        raise JobStoreError("Invalid job claim type, owner or lease duration")
    with engine.begin() as conn:
        _worker_pid(conn)
        row = (
            conn.execute(
                text("SELECT * FROM deepnull_job_api.claim_job(:type,:owner,:seconds)"),
                {"type": job_type.value, "owner": owner, "seconds": lease_seconds},
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return None
        job = _result(row)
        if job.owner != owner or job.state is not JobState.RUNNING or job.lease_until is None:
            raise JobStoreError("Database returned an invalid lease")
        return JobLease(job, JobFence(job.job_id, owner, job.generation))


def is_lease_loss(error: BaseException) -> bool:
    """Includes the deferred transaction-commit fence, which can fail at commit."""
    return isinstance(error, LeaseLost) or (
        isinstance(error, DBAPIError) and getattr(error.orig, "sqlstate", None) == "P0002"
    )


def _settle(
    conn: Connection,
    fence: JobFence,
    result: JobState,
    error: JobErrorCode | None,
    retry_seconds: int,
) -> JobState:
    if (
        not isinstance(fence, JobFence)
        or not _valid_uuid(fence.job_id)
        or not _valid_uuid(fence.owner)
        or not _bounded(fence.generation, 1, 3)
        or not _bounded(retry_seconds, 0, 300)
        or not conn.in_transaction()
    ):
        raise JobStoreError("Job settlement requires a valid fence and an explicit transaction")
    _worker_pid(conn)
    try:
        final: str = conn.execute(
            text("""
          SELECT deepnull_job_api.settle_job(:id,:owner,:generation,:result,:error,:retry_seconds)
        """),
            {
                "id": fence.job_id,
                "owner": fence.owner,
                "generation": fence.generation,
                "result": result.value,
                "error": error.value if error else None,
                "retry_seconds": retry_seconds,
            },
        ).scalar_one()
    except DBAPIError as exc:
        if is_lease_loss(exc):
            raise LeaseLost("Job no longer owns a timely lease; roll back the transaction") from exc
        raise
    return JobState(final)


def complete_job(conn: Connection, fence: JobFence) -> None:
    """Finalize within the same transaction as the caller's authorized writes.

    A LeaseLost or a deferred fence error at commit requires rolling back all
    accompanying work. This helper has no publication or provider privileges.
    """
    _settle(conn, fence, JobState.SUCCEEDED, None, 0)


def fail_job(
    conn: Connection, fence: JobFence, *, error: JobErrorCode, retry_seconds: int = 0
) -> JobState:
    """Finalize or schedule a bounded retry for transient, still-timely failures."""
    if error not in (
        JobErrorCode.TRANSIENT,
        JobErrorCode.TIMEOUT,
        JobErrorCode.INTERNAL,
        JobErrorCode.CANCELED,
    ):
        raise JobStoreError("Use a permitted worker failure code")
    if not isinstance(error, JobErrorCode) or (
        retry_seconds and error not in (JobErrorCode.TRANSIENT, JobErrorCode.TIMEOUT)
    ):
        raise JobStoreError("Only transient failures can retry")
    return _settle(conn, fence, JobState.FAILED, error, retry_seconds)
