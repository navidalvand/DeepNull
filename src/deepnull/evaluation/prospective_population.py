"""Audit one frozen prospective schedule; never authorize publication or model admission."""

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from itertools import groupby
from typing import Final
from uuid import UUID

from deepnull.clock import HORIZON, as_utc, target_at, utc_iso
from deepnull.domain.forecast import Direction, Probabilities, Reason
from deepnull.features.labels import OutcomeStatus

_MAX_SLOTS: Final = 50_000
_US: Final = timedelta(microseconds=1)
_ZERO: Final = timedelta()
MIN_ELIGIBLE_SESSIONS: Final = 30
MIN_NONOVERLAPPING_MATURED: Final = 200


class ProspectiveCohort(StrEnum):
    FIXTURE = "FIXTURE"
    AUTHENTIC_SHADOW = "AUTHENTIC_SHADOW"


class Issuance(StrEnum):
    PENDING = "PENDING"  # issue deadline still open
    MISSED = "MISSED"  # deadline closed without a usable result
    LATE = "LATE"  # computation recorded too late; never an issued forecast
    ABSTAINED = "ABSTAINED"  # timely, explicit NO_SIGNAL
    ISSUED = "ISSUED"  # timely private shadow/fixture forecast, never a published signal


def _valid_id(value: object) -> bool:
    return isinstance(value, UUID) and value.int != 0


def _sha(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


@dataclass(frozen=True, slots=True, kw_only=True)
class ProspectivePolicy:
    issue_delay: timedelta = timedelta(seconds=30)
    target_tolerance: timedelta = timedelta(minutes=5)
    lateness: timedelta = _ZERO

    def __post_init__(self) -> None:
        if (
            not all(
                isinstance(t, timedelta)
                for t in (self.issue_delay, self.target_tolerance, self.lateness)
            )
            or not _ZERO < self.issue_delay <= timedelta(seconds=60)
            or not _ZERO <= self.target_tolerance <= timedelta(minutes=5)
            or self.lateness < _ZERO
        ):
            raise ValueError("invalid frozen prospective timing policy")

    def matures(self, cutoff: datetime) -> datetime:
        return target_at(cutoff) + self.target_tolerance + self.lateness


@dataclass(frozen=True, slots=True, kw_only=True)
class ScheduledOrigin:
    slot_id: UUID
    session_id: UUID  # exact eligible calendar session, not a local date inferred here
    cutoff: datetime

    def __post_init__(self) -> None:
        if not _valid_id(self.slot_id) or not _valid_id(self.session_id):
            raise ValueError("non-nil immutable slot and session IDs required")
        object.__setattr__(self, "cutoff", as_utc(self.cutoff))


@dataclass(frozen=True, slots=True, kw_only=True)
class FrozenPopulation:
    """One fixed, caller-selected set of eligible origins for the 18K target."""

    frozen_at: datetime
    slots: tuple[ScheduledOrigin, ...]
    policy: ProspectivePolicy = ProspectivePolicy()
    cohort: ProspectiveCohort = ProspectiveCohort.FIXTURE

    def __post_init__(self) -> None:
        frozen = as_utc(self.frozen_at)
        if (
            not isinstance(self.cohort, ProspectiveCohort)
            or not isinstance(self.policy, ProspectivePolicy)
            or type(self.slots) is not tuple
            or len(self.slots) > _MAX_SLOTS
            or any(not isinstance(slot, ScheduledOrigin) for slot in self.slots)
        ):
            raise ValueError("bounded immutable cohort schedule required")
        ordered = tuple(sorted(self.slots, key=lambda x: x.cutoff))
        if (
            len({slot.slot_id for slot in ordered}) != len(ordered)
            or len({slot.cutoff for slot in ordered}) != len(ordered)
            or (ordered and frozen > ordered[0].cutoff)
        ):
            raise ValueError("schedule must precede evaluation and have unique slots and cutoffs")
        session_blocks = tuple(key for key, _ in groupby(ordered, key=lambda x: x.session_id))
        if len(set(session_blocks)) != len(session_blocks):
            raise ValueError("a calendar session cannot recur in separated schedule blocks")
        try:
            if ordered:
                self.policy.matures(ordered[-1].cutoff)
        except OverflowError:
            raise ValueError("schedule cannot form a full maturity window") from None
        object.__setattr__(self, "frozen_at", frozen)
        object.__setattr__(self, "slots", ordered)

    @property
    def sha256(self) -> str:
        p = self.policy
        return _digest(
            (
                "deepnull.prospective-schedule.v1",
                self.cohort.value,
                "GOLD_18K_IRR_PER_GRAM",
                HORIZON // _US,
                utc_iso(self.frozen_at),
                p.issue_delay // _US,
                p.target_tolerance // _US,
                p.lateness // _US,
                tuple(
                    (slot.slot_id.hex, slot.session_id.hex, utc_iso(slot.cutoff))
                    for slot in self.slots
                ),
            )
        )

    @property
    def nonoverlapping_slots(self) -> tuple[UUID, ...]:
        """Earliest-first on nominal closed intervals ending at target+tolerance."""
        retained: list[UUID] = []
        expires: datetime | None = None
        for slot in self.slots:
            if expires is None or slot.cutoff > expires:
                retained.append(slot.slot_id)
                expires = target_at(slot.cutoff) + self.policy.target_tolerance
        return tuple(retained)


@dataclass(frozen=True, slots=True, kw_only=True)
class OutcomeRevision:
    outcome_id: UUID
    revision: int
    status: OutcomeStatus
    resolved_at: datetime
    actual: Direction | None = None

    def __post_init__(self) -> None:
        if (
            not _valid_id(self.outcome_id)
            or type(self.revision) is not int
            or not 1 <= self.revision <= 2_147_483_647
            or not isinstance(self.status, OutcomeStatus)
            or self.status is OutcomeStatus.PENDING
            or (self.status is OutcomeStatus.RESOLVED) != isinstance(self.actual, Direction)
            or (self.status is OutcomeStatus.UNRESOLVED and self.actual is not None)
        ):
            raise ValueError("only resolved outcome revisions carry a real UP/FLAT/DOWN label")
        object.__setattr__(self, "resolved_at", as_utc(self.resolved_at))


@dataclass(frozen=True, slots=True, kw_only=True)
class SlotResult:
    slot_id: UUID
    cutoff: datetime
    target_at: datetime
    issuance: Issuance
    decision_at: datetime | None = None  # durable actual issue, failure, or late-computation time
    forecast_id: UUID | None = None
    probabilities: Probabilities | None = None
    reasons: tuple[Reason, ...] = ()
    outcome: OutcomeRevision | None = None  # absence is pending, including delayed resolution
    cohort: ProspectiveCohort = ProspectiveCohort.FIXTURE

    def __post_init__(self) -> None:
        cutoff, target = as_utc(self.cutoff), as_utc(self.target_at)
        decision = as_utc(self.decision_at) if self.decision_at is not None else None
        forecast = self.issuance in (Issuance.ISSUED, Issuance.ABSTAINED)
        if (
            not _valid_id(self.slot_id)
            or not isinstance(self.cohort, ProspectiveCohort)
            or not isinstance(self.issuance, Issuance)
            or target - cutoff != HORIZON
            or (decision is None) != (self.issuance is Issuance.PENDING)
            or (decision is not None and decision < cutoff)
            or forecast != _valid_id(self.forecast_id)
            or (not forecast and self.forecast_id is not None)
            or (
                self.probabilities is not None
                and (not forecast or not isinstance(self.probabilities, Probabilities))
            )
            or (self.issuance is Issuance.ISSUED and self.probabilities is None)
            or type(self.reasons) is not tuple
            or any(not isinstance(reason, Reason) for reason in self.reasons)
            or self.reasons != tuple(reason for reason in Reason if reason in self.reasons)
            or bool(self.reasons) != (self.issuance is Issuance.ABSTAINED)
            or (self.outcome is not None and not isinstance(self.outcome, OutcomeRevision))
        ):
            raise ValueError("slot result has inconsistent identity, horizon, or issuance evidence")
        object.__setattr__(self, "cutoff", cutoff)
        object.__setattr__(self, "target_at", target)
        object.__setattr__(self, "decision_at", decision)


@dataclass(frozen=True, slots=True, kw_only=True)
class CallerVerifiedShadow:
    """Caller has verified these exact commitments against durable authentic ledgers.

    This is not an attestation verifier, issuer, or public constructor for an
    untrusted transport. Verify authentic inputs, source rights, exact live
    issuance and outcome revisions, and preregistration before calling.
    """

    schedule_sha256: str
    results_sha256: str
    source_provenance_sha256: str
    shadow_started_at: datetime

    def __post_init__(self) -> None:
        if not all(
            _sha(x)
            for x in (self.schedule_sha256, self.results_sha256, self.source_provenance_sha256)
        ):
            raise ValueError("caller-verified authentic lineage commitments required")
        object.__setattr__(self, "shadow_started_at", as_utc(self.shadow_started_at))


@dataclass(frozen=True, slots=True)
class ProspectiveAudit:
    cohort: ProspectiveCohort
    as_of: datetime
    schedule_sha256: str
    results_sha256: str
    source_provenance_sha256: str | None
    first_origin: datetime | None
    last_matured_origin: datetime | None
    eligible_sessions: int  # represented by reached scheduled cutoffs, not closed sessions
    eligible_origins: int
    issue_pending: int
    missed: int
    late: int
    abstained: int
    issued: int
    pending_outcomes: int
    unresolved_outcomes: int
    resolved_outcomes: int
    matured: int  # timely issued forecasts past label maturity, even if not yet resolved
    matured_resolved: int
    nonoverlapping_slots: tuple[UUID, ...]
    nonoverlapping_matured: int
    nonoverlapping_matured_resolved: int
    issued_p95_seconds: (
        float | None
    )  # nearest rank on timely forecasts only; failures are explicit counts

    @property
    def sample_counts_floor_met(self) -> bool:
        """Counts only: synthetic, open sessions or wholly unlabeled forecasts may qualify.

        This flag cannot prove completed sessions, authenticity or statistical validation.
        """
        return (
            self.eligible_sessions >= MIN_ELIGIBLE_SESSIONS
            and self.nonoverlapping_matured >= MIN_NONOVERLAPPING_MATURED
        )

    @property
    def forecast_coverage(self) -> float | None:
        return self.issued / self.eligible_origins if self.eligible_origins else None

    @property
    def label_coverage_on_matured_forecasts(self) -> float | None:
        return self.matured_resolved / self.matured if self.matured else None


def _ordered_results(
    population: FrozenPopulation, results: tuple[SlotResult, ...], now: datetime
) -> tuple[SlotResult, ...]:
    if (
        type(results) is not tuple
        or len(results) != len(population.slots)
        or now < population.frozen_at
    ):
        raise ValueError("one immutable result is required per prospectively scheduled slot")
    if any(
        not isinstance(row, SlotResult) or row.cohort is not population.cohort for row in results
    ):
        raise ValueError("mixed or untyped prospective results")
    indexed = {row.slot_id: row for row in results}
    if len(indexed) != len(results):
        raise ValueError("duplicate prospective result")
    seen_forecasts: set[UUID] = set()
    seen_outcomes: set[UUID] = set()
    ordered: list[SlotResult] = []
    policy = population.policy
    for slot in population.slots:
        row = indexed.get(slot.slot_id)
        if row is None or slot.cutoff > now or row.cutoff != slot.cutoff:
            raise ValueError("result not bound to a scheduled slot reached by the report cutoff")
        deadline, decision = slot.cutoff + policy.issue_delay, row.decision_at
        if (
            (decision is None and now >= deadline)
            or (decision is not None and decision > now)
            or (
                decision is not None
                and (decision < deadline) != (row.issuance in (Issuance.ISSUED, Issuance.ABSTAINED))
            )
        ):
            raise ValueError("issuance evidence disagrees with frozen deadline or report cutoff")
        if row.forecast_id is not None:
            if row.forecast_id in seen_forecasts:
                raise ValueError("forecast IDs cannot be reused across slots")
            seen_forecasts.add(row.forecast_id)
        outcome = row.outcome
        if outcome is not None:
            if (
                not policy.matures(slot.cutoff) <= outcome.resolved_at <= now
                or outcome.outcome_id in seen_outcomes
            ):
                raise ValueError("outcome ID or maturity chronology is inconsistent")
            seen_outcomes.add(outcome.outcome_id)
        ordered.append(row)
    return tuple(ordered)


def _results_sha(schedule_sha256: str, now: datetime, ordered: tuple[SlotResult, ...]) -> str:
    body = []
    for row in ordered:
        o = row.outcome
        body.append(
            (
                row.slot_id.hex,
                row.issuance.value,
                utc_iso(row.decision_at) if row.decision_at else None,
                row.forecast_id.hex if row.forecast_id else None,
                row.probabilities.values() if row.probabilities else None,
                tuple(r.value for r in row.reasons),
                (
                    o.outcome_id.hex,
                    o.revision,
                    o.status.value,
                    utc_iso(o.resolved_at),
                    o.actual.value if o.actual else None,
                )
                if o
                else None,
            )
        )
    return _digest(("deepnull.prospective-results.v1", schedule_sha256, utc_iso(now), body))


def prospective_results_sha256(
    population: FrozenPopulation, results: tuple[SlotResult, ...], *, as_of: datetime
) -> str:
    """Canonical projection commitment; not itself proof of authentic custody."""
    now = as_utc(as_of)
    return _results_sha(population.sha256, now, _ordered_results(population, results, now))


def audit_population(
    population: FrozenPopulation,
    results: tuple[SlotResult, ...],
    *,
    as_of: datetime,
    verified_shadow: CallerVerifiedShadow | None = None,
) -> ProspectiveAudit:
    """Count the full bound schedule after all its cutoffs have been reached.

    This is not an interim report on a schedule with future planned cutoffs,
    and nominal intervals do not establish disjoint actual quote windows.
    No dropped origins, skill/approval inference, or re-selection after failures.
    """
    now = as_utc(as_of)
    retained = population.nonoverlapping_slots  # no result affects membership
    nonoverlap = frozenset(retained)
    records = _ordered_results(population, results, now)
    schedule_sha = population.sha256
    results_sha = _results_sha(schedule_sha, now, records)
    first = population.slots[0].cutoff if population.slots else None
    if population.cohort is ProspectiveCohort.AUTHENTIC_SHADOW:
        if (
            not isinstance(verified_shadow, CallerVerifiedShadow)
            or verified_shadow.schedule_sha256 != schedule_sha
            or verified_shadow.results_sha256 != results_sha
            or verified_shadow.shadow_started_at > (first if first is not None else now)
        ):
            raise ValueError(
                "authentic audit requires caller-verified exact prospective commitments"
            )
    elif verified_shadow is not None:
        raise ValueError("fixture audit cannot use authentic shadow provenance")

    issuance = Counter(row.issuance for row in records)
    mature, mature_resolved, selected_mature, selected_resolved = 0, 0, 0, 0
    resolved, unresolved = 0, 0
    max_mature: datetime | None = None
    delays: list[timedelta] = []
    for row in records:
        is_resolved = row.outcome is not None and row.outcome.status is OutcomeStatus.RESOLVED
        resolved += int(is_resolved)
        unresolved += int(row.outcome is not None and not is_resolved)
        if row.issuance is Issuance.ISSUED and row.decision_at is not None:
            delays.append(row.decision_at - row.cutoff)
            if population.policy.matures(row.cutoff) <= now:
                mature += 1
                mature_resolved += int(is_resolved)
                max_mature = row.cutoff
                if row.slot_id in nonoverlap:
                    selected_mature += 1
                    selected_resolved += int(is_resolved)

    return ProspectiveAudit(
        cohort=population.cohort,
        as_of=now,
        schedule_sha256=schedule_sha,
        results_sha256=results_sha,
        source_provenance_sha256=verified_shadow.source_provenance_sha256
        if verified_shadow
        else None,
        first_origin=first,
        last_matured_origin=max_mature,
        eligible_sessions=len({slot.session_id for slot in population.slots}),
        eligible_origins=len(records),
        issue_pending=issuance[Issuance.PENDING],
        missed=issuance[Issuance.MISSED],
        late=issuance[Issuance.LATE],
        abstained=issuance[Issuance.ABSTAINED],
        issued=issuance[Issuance.ISSUED],
        pending_outcomes=len(records) - resolved - unresolved,
        unresolved_outcomes=unresolved,
        resolved_outcomes=resolved,
        matured=mature,
        matured_resolved=mature_resolved,
        nonoverlapping_slots=retained,
        nonoverlapping_matured=selected_mature,
        nonoverlapping_matured_resolved=selected_resolved,
        issued_p95_seconds=sorted(delays)[(95 * len(delays) + 99) // 100 - 1].total_seconds()
        if delays
        else None,
    )
