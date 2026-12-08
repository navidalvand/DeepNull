"""Pure one-grid forecast slot planning. A plan is never a job, lease or forecast."""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Final

from deepnull.clock import as_utc, target_at
from deepnull.config import Grid
from deepnull.domain.assets import Asset
from deepnull.domain.forecast import Reason
from deepnull.domain.observations import DataOrigin
from deepnull.features.calendar import CalendarVersion, MarketCalendar, SessionState
from deepnull.policy.quality import VerifiedCadence, calendar_revision_sha256

MAX_PLANNED_SLOTS: Final = 100  # no more than one bounded queue's worth of grid estimates
_GOLD: Final = Asset.GOLD_18K_IRR_PER_GRAM
_ZERO: Final = timedelta()
_US: Final = timedelta(microseconds=1)
_SOURCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}")
_SHA = re.compile(r"[a-f0-9]{64}")


class PlanState(StrEnum):
    UPCOMING = "UPCOMING"
    PENDING = "PENDING"  # within timing window only, not authorized or guaranteed available
    MISSED = "MISSED"  # schedule-only view: no data about any previously issued record
    MARKET_CLOSED = "MARKET_CLOSED"
    SESSION_UNKNOWN = "SESSION_UNKNOWN"


@dataclass(frozen=True, slots=True)
class PlannedSlot:
    origin: DataOrigin
    asset: Asset
    grid_minutes: Grid
    cutoff: datetime
    target_at: datetime
    deadline_at: datetime
    state: PlanState
    cadence_sha256: str
    calendar_version: str | None
    calendar_sha256: str | None
    checked_calendar_sha256: str | None  # optional report-time pending recheck

    @property
    def reason(self) -> Reason | None:
        return {
            PlanState.MISSED: Reason.MISSED_SLOT,
            PlanState.MARKET_CLOSED: Reason.MARKET_CLOSED,
            PlanState.SESSION_UNKNOWN: Reason.SESSION_UNKNOWN,
        }.get(self.state)


def _negative_assessment(session: SessionState) -> PlanState | None:
    if session is SessionState.CLOSED:
        return PlanState.MARKET_CLOSED
    return PlanState.SESSION_UNKNOWN if session is SessionState.UNKNOWN else None


def plan_slots(
    *,
    starts_at: datetime,
    ends_at: datetime,
    report_at: datetime,
    cadence: VerifiedCadence,
    calendar: MarketCalendar | None,
    origin: DataOrigin = DataOrigin.FIXTURE,
    calendar_source_id: str | None = None,
    max_issue_delay: timedelta = timedelta(seconds=30),
    verified_observed_calendar_sha256: frozenset[str] = frozenset(),
) -> tuple[PlannedSlot, ...]:
    """Plan a finite half-open UTC window on one caller-provided phase anchor.

    This is a schedule-only view: a hypothetical open slot past deadline is
    MISSED without claiming that no prior durable issuance actually exists.
    Reconcile with the durable ledger before storing or executing anything.
    No new source or calendar is verified here; for OBSERVED planning the
    trusted caller must pin the exact already-admitted calendar revision(s).
    """
    if (
        not isinstance(cadence, VerifiedCadence)
        or not isinstance(origin, DataOrigin)
        or (calendar is not None and not isinstance(calendar, MarketCalendar))
        or not isinstance(max_issue_delay, timedelta)
        or not _ZERO < max_issue_delay <= timedelta(seconds=60)
        or (
            calendar_source_id is not None
            and (
                not isinstance(calendar_source_id, str)
                or _SOURCE.fullmatch(calendar_source_id) is None
                or calendar_source_id.casefold().startswith("fixture:")
                != (origin is DataOrigin.FIXTURE)
            )
        )
        or type(verified_observed_calendar_sha256) is not frozenset
        or len(verified_observed_calendar_sha256) > MAX_PLANNED_SLOTS
        or any(
            not isinstance(digest, str) or _SHA.fullmatch(digest) is None
            for digest in verified_observed_calendar_sha256
        )
        or (origin is DataOrigin.FIXTURE and verified_observed_calendar_sha256)
    ):
        raise ValueError(
            "slot planning requires a bounded, explicitly scoped cadence and calendar policy"
        )
    start, stop, now = map(as_utc, (starts_at, ends_at, report_at))
    if stop <= start:
        raise ValueError("slot planning requires a nonempty half-open window")
    step = timedelta(minutes=cadence.grid_minutes)
    shift = (cadence.anchor - start) % step
    if shift >= stop - start:
        return ()
    first = start + shift
    count = (stop - first - _US) // step + 1
    if count > MAX_PLANNED_SLOTS:
        raise ValueError("slot planning window exceeds the fixed grid row bound")
    try:
        target_at(first + step * (count - 1))
    except OverflowError:
        raise ValueError("slot planning window cannot support the full forecast horizon") from None
    cadence_sha = cadence.sha256
    fingerprints: dict[str, str] = {}

    def view(known_at: datetime) -> tuple[CalendarVersion | None, str | None]:
        version = calendar.asof(known_at, origin=origin) if calendar is not None else None
        if version is None:
            return None, None
        digest = fingerprints.get(version.version)
        if digest is None:
            digest = calendar_revision_sha256(version)
            fingerprints[version.version] = digest
        if origin is DataOrigin.OBSERVED and digest not in verified_observed_calendar_sha256:
            return None, None
        return version, digest

    def blocked(
        version: CalendarVersion | None, cutoff: datetime, target: datetime
    ) -> PlanState | None:
        if version is None:
            return PlanState.SESSION_UNKNOWN
        return _negative_assessment(
            version.assess_span(
                asset=_GOLD, source_id=calendar_source_id, starts_at=cutoff, ends_at=target
            ).state
        )

    slots: list[PlannedSlot] = []
    for i in range(count):
        cutoff = first + i * step
        target, deadline = target_at(cutoff), cutoff + max_issue_delay
        initial, initial_digest = view(min(cutoff, now))
        state = blocked(initial, cutoff, target)
        checked_digest = None
        if state is None:
            if now < cutoff:
                state = PlanState.UPCOMING
            elif now >= deadline:  # mirrors queue's strict deadline_at > now
                state = PlanState.MISSED
            else:
                # Current knowledge can veto a pending slot but never make an
                # originally closed/unknown cutoff retrospectively eligible.
                checked, checked_digest = view(now)
                state = blocked(checked, cutoff, target) or PlanState.PENDING
        slots.append(
            PlannedSlot(
                origin,
                _GOLD,
                cadence.grid_minutes,
                cutoff,
                target,
                deadline,
                state,
                cadence_sha,
                initial.version if initial is not None else None,
                initial_digest,
                checked_digest,
            )
        )
    return tuple(slots)
