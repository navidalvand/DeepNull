"""One private fixture scheduling handoff, with no job claim or forecast writer."""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, Literal

from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from deepnull.clock import as_utc
from deepnull.domain.assets import Asset
from deepnull.domain.observations import DataOrigin
from deepnull.features.calendar import MarketCalendar
from deepnull.operations.slot_plan import PlannedSlot, PlanState, plan_slots
from deepnull.policy.quality import VerifiedCadence
from deepnull.storage.jobs import (
    JobRun,
    JobStoreError,
    JobType,
    fixture_worker_transport_allowed,
    scheduler_connection,
)

_FIXTURE_SOURCE = re.compile(r"fixture:[a-z0-9][A-Za-z0-9_.:-]{0,87}")
_ONE_MICROSECOND: Final = timedelta(microseconds=1)


class FixtureSlotEnqueueError(JobStoreError):
    """No usable fixture scheduling receipt was returned."""


@dataclass(frozen=True, slots=True)
class FixtureSlotEnqueueResult:
    status: Literal["RECORDED", "NOT_PENDING", "SCHEDULER_BUSY"]
    plan: PlannedSlot | None = None
    job: JobRun | None = None


def enqueue_fixture_forecast_at(
    engine: Engine,
    *,
    cutoff: datetime,
    cadence: VerifiedCadence,
    fixture_calendar: MarketCalendar,
    fixture_source_id: str,
    max_issue_delay: timedelta = timedelta(seconds=30),
) -> FixtureSlotEnqueueResult:
    """Record at most one due job in an explicit local fixture database.

    This is a fixture diagnostic port, not a scheduling loop or permission
    to run a worker. The caller's calendar supplies synthetic assertions,
    not provider or financial evidence. The clock is never caller-supplied.
    A receipt may contain an existing job or one the DB marked MISSED while
    time elapsed between planning and enqueueing; it is not a forecast.
    """
    if not fixture_worker_transport_allowed(engine.url):
        raise FixtureSlotEnqueueError("A dedicated local fixture worker database is required")
    if (
        not isinstance(cutoff, datetime)
        or not isinstance(cadence, VerifiedCadence)
        or not isinstance(fixture_calendar, MarketCalendar)
        or not isinstance(fixture_source_id, str)
        or _FIXTURE_SOURCE.fullmatch(fixture_source_id) is None
        or not isinstance(max_issue_delay, timedelta)
        or not timedelta() < max_issue_delay <= timedelta(seconds=60)
    ):
        raise FixtureSlotEnqueueError(
            "An exact fixture cadence, calendar and deadline are required"
        )
    try:
        fixed = as_utc(cutoff)
        if fixed.second or fixed.microsecond or not cadence.includes(fixed):
            raise FixtureSlotEnqueueError("The fixture cutoff must be an exact whole-minute phase")
        stop = fixed + _ONE_MICROSECOND
        with scheduler_connection(engine, fixture_only=True) as scheduler:
            if scheduler is None:
                return FixtureSlotEnqueueResult("SCHEDULER_BUSY")
            now = scheduler.fixture_database_now()
            (plan,) = plan_slots(
                starts_at=fixed,
                ends_at=stop,
                report_at=now,
                cadence=cadence,
                calendar=fixture_calendar,
                origin=DataOrigin.FIXTURE,
                calendar_source_id=fixture_source_id,
                max_issue_delay=max_issue_delay,
            )
            if plan.state is not PlanState.PENDING:
                return FixtureSlotEnqueueResult("NOT_PENDING", plan=plan)
            # Do not key on source, calendar revision or custody hash. A policy
            # change must not mint a second logical asset/grid/cutoff job.
            scope = f"fixture:forecast:{Asset.GOLD_18K_IRR_PER_GRAM.value}:g{cadence.grid_minutes}"
            job = scheduler.enqueue(
                JobType.FORECAST_SLOT, scope, fixed, plan.deadline_at, max_attempts=1
            )
            return FixtureSlotEnqueueResult("RECORDED", plan=plan, job=job)
    except FixtureSlotEnqueueError:
        raise
    except (SQLAlchemyError, JobStoreError, ValueError, OverflowError):
        raise FixtureSlotEnqueueError(
            "Fixture scheduling refused or not verified; inspect the exact slot before retrying"
        ) from None
