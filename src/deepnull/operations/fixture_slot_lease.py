"""One exact disposable fixture queue lease. No handler, settlement or runtime entry point."""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final
from uuid import UUID, uuid4

from sqlalchemy import Engine, RowMapping, text
from sqlalchemy.exc import SQLAlchemyError

from deepnull.clock import HORIZON, as_utc
from deepnull.domain.assets import Asset
from deepnull.domain.observations import DataOrigin
from deepnull.operations.fixture_slot_enqueue import FixtureSlotEnqueueResult
from deepnull.operations.slot_plan import PlannedSlot, PlanState
from deepnull.storage.jobs import (
    JobRun,
    JobState,
    JobStoreError,
    JobType,
    _fixture_scheduler_clock,
    fixture_worker_transport_allowed,
)
from deepnull.storage.postgres import make_engine

_QUEUE = re.compile(r"deepnull_test_queue_[a-z0-9][a-z0-9_]*")
_KEY = re.compile(r"[A-Za-z0-9_.:-]{1,160}")
_GOLD: Final = Asset.GOLD_18K_IRR_PER_GRAM
_ZERO: Final = timedelta()
_CLAIM = text("""
    SELECT job_id, job_key, job_type, scope_key, scheduled_at, deadline_at,
           state, generation, attempt, max_attempts, owner, started_at,
           lease_until, next_retry_at, error_code, finished_at, duration_ms, completion_fence_at
    FROM deepnull_job_api.claim_fixture_forecast_slot(
        CAST(:job_id AS uuid), CAST(:scope AS text), CAST(:cutoff AS timestamptz),
        CAST(:deadline AS timestamptz), CAST(:owner AS uuid), CAST(:seconds AS integer)
    )
""")


class FixtureSlotLeaseError(JobStoreError):
    """No verified lease receipt. An ambiguous operation must not be blindly retried."""


@dataclass(frozen=True, slots=True)
class FixtureSlotLeaseReceipt:
    """A committed test-queue transition snapshot, not an execution or settlement fence."""

    job_id: UUID
    cutoff: datetime
    deadline_at: datetime
    started_at: datetime
    lease_until: datetime


def _utc(value: object) -> datetime:
    if type(value) is not datetime or value.utcoffset() != _ZERO:
        raise FixtureSlotLeaseError("Exact UTC fixture times are required")
    return as_utc(value)


def _candidate(receipt: FixtureSlotEnqueueResult) -> JobRun:
    if not isinstance(receipt, FixtureSlotEnqueueResult) or receipt.status != "RECORDED":
        raise FixtureSlotLeaseError("An exact queued fixture receipt is required")
    plan, job = receipt.plan, receipt.job
    if (
        not isinstance(plan, PlannedSlot)
        or not isinstance(job, JobRun)
        or plan.origin is not DataOrigin.FIXTURE
        or plan.asset is not _GOLD
        or plan.state is not PlanState.PENDING
        or type(plan.grid_minutes) is not int
        or plan.grid_minutes not in (5, 10, 15, 30, 60)
        or not isinstance(job.job_id, UUID)
        or job.job_id.int == 0
        or not isinstance(job.job_key, str)
        or _KEY.fullmatch(job.job_key) is None
        or job.job_type is not JobType.FORECAST_SLOT
        or job.scope_key != f"fixture:forecast:{_GOLD.value}:g{plan.grid_minutes}"
        or job.state is not JobState.QUEUED
        or type(job.attempt) is not int
        or type(job.generation) is not int
        or type(job.max_attempts) is not int
        or (job.attempt, job.generation, job.max_attempts) != (0, 0, 1)
        or any(
            field is not None
            for field in (
                job.owner,
                job.lease_until,
                job.next_retry_at,
                job.error_code,
                job.finished_at,
                job.duration_ms,
            )
        )
    ):
        raise FixtureSlotLeaseError("An exact queued fixture receipt is required")
    cutoff, deadline = _utc(plan.cutoff), _utc(plan.deadline_at)
    if (
        cutoff.second
        or cutoff.microsecond
        or not _ZERO < deadline - cutoff <= timedelta(seconds=60)
        or cutoff + HORIZON != _utc(plan.target_at)
        or cutoff != _utc(job.scheduled_at)
        or deadline != _utc(job.deadline_at)
    ):
        raise FixtureSlotLeaseError("The stored fixture slot does not match its queued plan")
    return job


def _confirmation(
    row: RowMapping, job: JobRun, owner: UUID, seconds: int, checked_at: datetime
) -> FixtureSlotLeaseReceipt:
    started, expiry = _utc(row["started_at"]), _utc(row["lease_until"])
    if (
        row["job_id"] != job.job_id
        or row["job_key"] != job.job_key
        or row["job_type"] != JobType.FORECAST_SLOT.value
        or row["scope_key"] != job.scope_key
        or _utc(row["scheduled_at"]) != job.scheduled_at
        or _utc(row["deadline_at"]) != job.deadline_at
        or row["state"] != JobState.RUNNING.value
        or row["owner"] != owner
        or any(
            type(row[key]) is not int or row[key] != 1
            for key in ("generation", "attempt", "max_attempts")
        )
        or any(
            row[key] is not None
            for key in ("next_retry_at", "error_code", "finished_at", "duration_ms")
        )
        or not max(job.scheduled_at, checked_at) <= started < job.deadline_at
        or expiry != min(job.deadline_at, started + timedelta(seconds=seconds))
        or _utc(row["completion_fence_at"]) != expiry
    ):
        raise FixtureSlotLeaseError("The database did not return the exact fixture lease")
    return FixtureSlotLeaseReceipt(job.job_id, job.scheduled_at, job.deadline_at, started, expiry)


def claim_fixture_forecast_lease(
    engine: Engine, receipt: FixtureSlotEnqueueResult, *, lease_seconds: int = 15
) -> FixtureSlotLeaseReceipt | None:
    """Claim exactly one named fixture row, or return None without claiming any other.

    Trusted in-process QA use only. Create a fresh connection from the validated
    URL rather than inheriting a pool, connection creator or Engine listeners.
    Both client and SQL check the active worker and schema in the claim
    transaction. The SQL claim and deferred commit fence are authoritative.
    No retry, and no authority to execute later; the lease may already be
    expiring by the time the caller observes the committed snapshot.
    """
    url = engine.url
    if not fixture_worker_transport_allowed(url) or not _QUEUE.fullmatch(url.database or ""):
        raise FixtureSlotLeaseError("A dedicated local fixture test-queue database is required")
    if type(lease_seconds) is not int or not 1 <= lease_seconds <= 300:
        raise FixtureSlotLeaseError("The fixture lease must be from one to 300 seconds")
    try:
        job = _candidate(receipt)
        owner = uuid4()
        dedicated = make_engine(url.set(port=url.port or 5432), dedicated=True)
        try:
            with dedicated.begin() as conn:
                checked_at = _fixture_scheduler_clock(conn)
                row = (
                    conn.execute(
                        _CLAIM,
                        {
                            "job_id": job.job_id,
                            "scope": job.scope_key,
                            "cutoff": job.scheduled_at,
                            "deadline": job.deadline_at,
                            "owner": owner,
                            "seconds": lease_seconds,
                        },
                    )
                    .mappings()
                    .one_or_none()
                )
                result = (
                    _confirmation(row, job, owner, lease_seconds, checked_at)
                    if row is not None
                    else None
                )
        finally:
            dedicated.dispose()
        return result
    except FixtureSlotLeaseError:
        raise
    except (SQLAlchemyError, JobStoreError, KeyError, ValueError, OverflowError):
        raise FixtureSlotLeaseError(
            "Fixture lease was refused or its commit was not verified; inspect before retrying"
        ) from None
