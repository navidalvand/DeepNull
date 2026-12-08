"""Synthetic schedule and result projections only; never financial evidence."""

from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta, timezone
from itertools import pairwise
from typing import cast
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from deepnull.clock import HORIZON
from deepnull.domain.forecast import Direction, Probabilities, Reason
from deepnull.evaluation.prospective_population import (
    CallerVerifiedShadow,
    FrozenPopulation,
    Issuance,
    OutcomeRevision,
    ProspectiveCohort,
    ProspectivePolicy,
    ScheduledOrigin,
    SlotResult,
    audit_population,
    prospective_results_sha256,
)
from deepnull.features.labels import OutcomeStatus

_BASE = datetime(2026, 1, 1, 9, tzinfo=UTC)
_MIN = timedelta(minutes=1)
_SEC = timedelta(seconds=1)
_US = timedelta(microseconds=1)
_POLICY = ProspectivePolicy(lateness=2 * _MIN)
_P = Probabilities(0.1, 0.8, 0.1)  # synthetic, not an actual forecast or calibration claim


def _slot(cutoff: datetime, i: int = 1, session: int = 1) -> ScheduledOrigin:
    return ScheduledOrigin(slot_id=UUID(int=i), session_id=UUID(int=1_000 + session), cutoff=cutoff)


def _population(
    *slots: ScheduledOrigin, cohort: ProspectiveCohort = ProspectiveCohort.FIXTURE
) -> FrozenPopulation:
    return FrozenPopulation(
        frozen_at=min((r.cutoff for r in slots), default=_BASE) - _MIN,
        slots=tuple(slots),
        policy=_POLICY,
        cohort=cohort,
    )


def _outcome(slot: ScheduledOrigin, actual: Direction | None = Direction.FLAT) -> OutcomeRevision:
    return OutcomeRevision(
        outcome_id=UUID(int=100_000 + slot.slot_id.int),
        revision=1,
        status=OutcomeStatus.RESOLVED if actual is not None else OutcomeStatus.UNRESOLVED,
        resolved_at=_POLICY.matures(slot.cutoff),
        actual=actual,
    )


def _result(
    slot: ScheduledOrigin,
    state: Issuance = Issuance.ISSUED,
    *,
    outcome: OutcomeRevision | None = None,
    cohort: ProspectiveCohort = ProspectiveCohort.FIXTURE,
) -> SlotResult:
    timely = state in (Issuance.ISSUED, Issuance.ABSTAINED)
    return SlotResult(
        slot_id=slot.slot_id,
        cutoff=slot.cutoff,
        target_at=slot.cutoff + HORIZON,
        issuance=state,
        decision_at=(slot.cutoff + (_SEC if timely else _POLICY.issue_delay))
        if state is not Issuance.PENDING
        else None,
        forecast_id=UUID(int=10_000 + slot.slot_id.int) if timely else None,
        probabilities=_P if state is Issuance.ISSUED else None,
        reasons=(Reason.LOW_CONFIDENCE,) if state is Issuance.ABSTAINED else (),
        outcome=outcome,
        cohort=cohort,
    )


def test_frozen_population_keeps_failures_and_independent_resolved_classes() -> None:
    # The origin exactly at the first target+tolerance is excluded; 1 us later can enter.
    a, b, c, d, e, f, g = tuple(
        _slot(t, i, 1 + (i >= 5))
        for i, t in enumerate(
            (
                _BASE,
                _BASE + 20 * _MIN,
                _BASE + 65 * _MIN,
                _BASE + 65 * _MIN + _US,
                _BASE + 140 * _MIN,
                _BASE + 210 * _MIN,
                _BASE + 220 * _MIN,
            ),
            1,
        )
    )
    population = _population(g, f, e, d, c, b, a)
    result = (
        _result(a, Issuance.MISSED),
        _result(b, outcome=_outcome(b)),
        _result(c, Issuance.ABSTAINED, outcome=_outcome(c)),
        _result(d, outcome=_outcome(d, None)),
        _result(e, Issuance.LATE),
        _result(f),  # issued but unmatured
        _result(g, Issuance.PENDING),
    )
    now = g.cutoff + _SEC
    audit = audit_population(population, result, as_of=now)
    assert audit.first_origin == a.cutoff and audit.last_matured_origin == d.cutoff
    assert (audit.eligible_sessions, audit.eligible_origins) == (2, 7)
    assert (audit.issue_pending, audit.missed, audit.late, audit.abstained, audit.issued) == (
        1,
        1,
        1,
        1,
        3,
    )
    assert (audit.pending_outcomes, audit.unresolved_outcomes, audit.resolved_outcomes) == (4, 1, 2)
    assert audit.nonoverlapping_slots == (a.slot_id, d.slot_id, e.slot_id, f.slot_id)
    assert (audit.matured, audit.matured_resolved) == (2, 1)
    assert (audit.nonoverlapping_matured, audit.nonoverlapping_matured_resolved) == (1, 0)
    assert audit.forecast_coverage == 3 / 7 and audit.label_coverage_on_matured_forecasts == 0.5
    assert audit.issued_p95_seconds == 1 and not audit.sample_counts_floor_met
    assert audit == audit_population(population, tuple(reversed(result)), as_of=now)
    assert result[2].outcome is not None and result[2].outcome.actual is Direction.FLAT
    assert result[2].issuance is Issuance.ABSTAINED and result[2].probabilities is None


def test_maturity_waits_exact_tolerance_and_lateness_without_fabricated_resolution() -> None:
    slot = _slot(_BASE)
    population = _population(slot)
    missed_by_one = _POLICY.matures(slot.cutoff) - _US
    pending = _result(slot)
    assert audit_population(population, (pending,), as_of=missed_by_one).matured == 0
    mature = audit_population(population, (pending,), as_of=missed_by_one + _US)
    assert mature.matured == mature.nonoverlapping_matured == 1
    assert mature.pending_outcomes == 1 and mature.label_coverage_on_matured_forecasts == 0
    mature_label = _result(slot, outcome=_outcome(slot))
    verified = audit_population(population, (mature_label,), as_of=missed_by_one + _US)
    assert verified.matured_resolved == verified.nonoverlapping_matured_resolved == 1
    assert verified.label_coverage_on_matured_forecasts == 1
    early = replace(mature_label, outcome=replace(_outcome(slot), resolved_at=missed_by_one))
    with pytest.raises(ValueError, match="maturity chronology"):
        audit_population(population, (early,), as_of=missed_by_one + _US)
    with pytest.raises(ValueError, match="maturity chronology"):
        audit_population(population, (mature_label,), as_of=missed_by_one)


def test_no_results_cannot_be_substituted_after_a_frozen_miss() -> None:
    a, b, c = (_slot(_BASE + t * _MIN, i) for i, t in enumerate((0, 30, 66), 1))
    now = c.cutoff + 2 * HORIZON
    population = _population(a, b, c)
    first = audit_population(
        population, (_result(a, Issuance.MISSED), _result(b), _result(c)), as_of=now
    )
    second = audit_population(
        population, (_result(a), _result(b, Issuance.MISSED), _result(c)), as_of=now
    )
    assert first.nonoverlapping_slots == second.nonoverlapping_slots == (a.slot_id, c.slot_id)
    assert (first.nonoverlapping_matured, second.nonoverlapping_matured) == (1, 2)
    assert (
        first.schedule_sha256 == second.schedule_sha256
        and first.results_sha256 != second.results_sha256
    )


@pytest.mark.parametrize(
    "count,sessions,expected", [(199, 30, False), (200, 29, False), (200, 30, True)]
)
def test_30_200_floor_is_not_resolution_or_performance(
    count: int, sessions: int, expected: bool
) -> None:
    # Deliberately only test arithmetic, without fabricated labels or partial results.
    slots = tuple(
        _slot(
            _BASE + session * timedelta(days=1) + i * 70 * _MIN, session * 100 + i + 1, session + 1
        )
        for session in range(sessions)
        for i in range(count // sessions + (session < count % sessions))
    )
    audit = audit_population(
        _population(*slots),
        tuple(_result(slot) for slot in slots),
        as_of=slots[-1].cutoff + 2 * HORIZON,
    )
    assert audit.cohort is ProspectiveCohort.FIXTURE
    assert audit.eligible_sessions == sessions and audit.nonoverlapping_matured == count
    assert audit.sample_counts_floor_met is expected
    assert audit.matured_resolved == audit.nonoverlapping_matured_resolved == 0
    assert audit.forecast_coverage == 1 and audit.label_coverage_on_matured_forecasts == 0


def test_calendar_and_report_timestamps_are_aware_and_utc_canonical() -> None:
    ny = ZoneInfo("America/New_York")
    origin = datetime(2026, 3, 8, 1, 30, tzinfo=ny)  # stride crosses spring DST transition
    slot = _slot(origin)
    result = _result(slot)
    assert result.target_at == datetime(2026, 3, 8, 7, 30, tzinfo=UTC)
    equivalent = _slot(origin.astimezone(timezone(timedelta(hours=3, minutes=30))))
    assert equivalent == slot and _population(equivalent).sha256 == _population(slot).sha256
    with pytest.raises(ValueError, match="timezone-aware"):
        _slot(origin.replace(tzinfo=None))
    with pytest.raises(ValueError, match="timezone-aware"):
        audit_population(_population(slot), (result,), as_of=origin.replace(tzinfo=None))
    with pytest.raises(FrozenInstanceError):
        field = "cutoff"
        setattr(slot, field, slot.cutoff + HORIZON)


def test_empty_schedule_is_explicit_unavailable_ratio_and_count() -> None:
    result = audit_population(_population(), (), as_of=_BASE)
    assert result.eligible_origins == result.eligible_sessions == result.matured == 0
    assert result.first_origin is None and result.last_matured_origin is None
    assert result.issued_p95_seconds is None
    assert result.forecast_coverage is result.label_coverage_on_matured_forecasts is None
    assert not result.sample_counts_floor_met


@pytest.mark.parametrize(
    "change",
    [
        "missing",
        "extra",
        "duplicate",
        "unknown_id",
        "wrong_cutoff",
        "list",
        "future_cutoff",
        "before_freeze",
        "mixed_cohort",
        "forecast_reuse",
        "outcome_reuse",
    ],
)
def test_no_partial_population_or_ambiguous_lineage(change: str) -> None:
    a, b, c = (_slot(_BASE + i * HORIZON, i + 1) for i in range(3))
    population = _population(a, b)
    now = c.cutoff + HORIZON
    ra, rb = _result(a, outcome=_outcome(a)), _result(b, outcome=_outcome(b))
    rows: tuple[SlotResult, ...] = (ra, rb)
    if change == "missing":
        rows = (ra,)
    elif change == "extra":
        rows += (_result(c),)
    elif change == "duplicate":
        rows = (ra, ra)
    elif change == "unknown_id":
        rows = (ra, _result(c))
    elif change == "wrong_cutoff":
        rows = (ra, replace(_result(c), slot_id=b.slot_id))
    elif change == "list":
        rows = cast(tuple[SlotResult, ...], [ra, rb])
    elif change == "future_cutoff":
        now = b.cutoff - _US
    elif change == "before_freeze":
        now = population.frozen_at - _US
    elif change == "mixed_cohort":
        rows = (ra, replace(rb, cohort=ProspectiveCohort.AUTHENTIC_SHADOW))
    elif change == "forecast_reuse":
        rows = (ra, replace(rb, forecast_id=ra.forecast_id))
    else:
        rows = (ra, replace(rb, outcome=replace(_outcome(b), outcome_id=_outcome(a).outcome_id)))
    with pytest.raises(ValueError):
        audit_population(population, rows, as_of=now)


@pytest.mark.parametrize(
    "change",
    [
        "early_pending",
        "late_pending",
        "expired_issued",
        "future_issue",
        "early_missed",
        "early_late",
    ],
)
def test_issue_deadline_states_and_no_future_decision(change: str) -> None:
    slot = _slot(_BASE)
    population = _population(slot)
    deadline = slot.cutoff + _POLICY.issue_delay
    now = deadline
    result = _result(slot)
    if change in {"early_pending", "late_pending"}:
        result = _result(slot, Issuance.PENDING)
        if change == "early_pending":
            accepted = audit_population(population, (result,), as_of=deadline - _US)
            assert accepted.issue_pending == 1
            return
    elif change == "expired_issued":
        result = replace(result, decision_at=deadline)
    elif change == "future_issue":
        now = slot.cutoff
    else:
        result = replace(
            _result(slot, Issuance.MISSED if change == "early_missed" else Issuance.LATE),
            decision_at=deadline - _US,
        )
    with pytest.raises(ValueError, match="deadline or report cutoff"):
        audit_population(population, (result,), as_of=now)


def test_authentic_projection_requires_exact_caller_verified_commitments() -> None:
    # Only a synthetic shape test; no artifact or signature here is genuine.
    mode = ProspectiveCohort.AUTHENTIC_SHADOW
    slot = _slot(_BASE)
    p = _population(slot, cohort=mode)
    results = (_result(slot, outcome=_outcome(slot), cohort=mode),)
    now = _BASE + 2 * HORIZON
    proof = CallerVerifiedShadow(
        schedule_sha256=p.sha256,
        results_sha256=prospective_results_sha256(p, results, as_of=now),
        source_provenance_sha256="b" * 64,
        shadow_started_at=slot.cutoff,
    )
    audit = audit_population(p, results, as_of=now, verified_shadow=proof)
    assert audit.cohort is mode and audit.source_provenance_sha256 == proof.source_provenance_sha256
    for wrong in (
        None,
        replace(proof, schedule_sha256="c" * 64),
        replace(proof, results_sha256="a" * 64),
        replace(proof, shadow_started_at=slot.cutoff + _US),
    ):
        with pytest.raises(ValueError, match="caller-verified"):
            audit_population(p, results, as_of=now, verified_shadow=wrong)
    with pytest.raises(ValueError, match="caller-verified"):
        audit_population(p, results, as_of=now + _US, verified_shadow=proof)
    replacement = replace(results[0], outcome=replace(_outcome(slot), revision=2))
    with pytest.raises(ValueError, match="caller-verified"):
        audit_population(p, (replacement,), as_of=now, verified_shadow=proof)
    with pytest.raises(ValueError, match="fixture audit"):
        audit_population(_population(slot), (_result(slot),), as_of=now, verified_shadow=proof)
    with pytest.raises(ValueError, match="lineage commitments"):
        replace(proof, source_provenance_sha256="not-a-digest")


def test_schedule_validation_and_result_invariants() -> None:
    slot = _slot(_BASE)
    with pytest.raises(ValueError, match="slot and session IDs"):
        replace(slot, slot_id=UUID(int=0))
    for slots, when in (
        ((slot, slot), _BASE),
        ((slot, _slot(_BASE, 2)), _BASE),
        ((slot,), _BASE + _US),
    ):
        with pytest.raises(ValueError, match="unique slots and cutoffs"):
            FrozenPopulation(frozen_at=when, slots=slots)
    with pytest.raises(ValueError, match="immutable cohort"):
        _population(*((slot,) * 50_001))
    with pytest.raises(ValueError, match="separated schedule blocks"):
        _population(slot, _slot(_BASE + 3 * HORIZON, 2, 2), _slot(_BASE + 4 * HORIZON, 3))
    with pytest.raises(ValueError, match="full maturity window"):
        _population(_slot(datetime.max.replace(tzinfo=UTC)))
    with pytest.raises(ValueError, match="timing policy"):
        ProspectivePolicy(target_tolerance=6 * _MIN)
    with pytest.raises(ValueError, match="timing policy"):
        ProspectivePolicy(issue_delay=timedelta())
    with pytest.raises(ValueError, match="timing policy"):
        ProspectivePolicy(lateness=-_US)
    row = _result(slot)
    for altered in (
        {"target_at": row.target_at - _US},
        {"forecast_id": None},
        {"decision_at": row.cutoff - _US},
        {"probabilities": None},
        {"reasons": (Reason.LOW_MARGIN,)},
        {"issuance": "NO_SIGNAL"},
    ):
        with pytest.raises(ValueError, match="identity, horizon, or issuance"):
            replace(row, **altered)  # deliberately malformed untrusted shapes
    with pytest.raises(ValueError, match="outcome revisions"):
        replace(_outcome(slot), actual=None)
    with pytest.raises(ValueError, match="outcome revisions"):
        replace(_outcome(slot), status=OutcomeStatus.UNRESOLVED)
    with pytest.raises(ValueError, match="outcome revisions"):
        replace(_outcome(slot), actual=cast(Direction, "NO_SIGNAL"))
    with pytest.raises(ValueError, match="outcome revisions"):
        replace(_outcome(slot), revision=0)


@given(st.lists(st.integers(0, 480), min_size=1, max_size=30, unique=True))
@settings(max_examples=35, deadline=None)
def test_membership_is_order_invariant_and_pairwise_nonoverlapping(offsets: list[int]) -> None:
    slots = tuple(_slot(_BASE + t * _MIN, i) for i, t in enumerate(offsets, 1))
    origin_by_id = {slot.slot_id: slot.cutoff for slot in slots}
    population = _population(*slots)
    assert population == _population(*reversed(slots))
    picked = [origin_by_id[x] for x in population.nonoverlapping_slots]
    assert picked[0] == min(origin_by_id.values())
    assert all(b > a + HORIZON + _POLICY.target_tolerance for a, b in pairwise(picked))
    for cutoff in origin_by_id.values():
        if cutoff not in picked:
            assert any(a < cutoff <= a + HORIZON + _POLICY.target_tolerance for a in picked)
