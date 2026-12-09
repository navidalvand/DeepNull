"""Pinned offline fixture QA transport for the existing prospective population audit.

A matching byte digest is not proof of custody, provenance, forecast execution,
calibration or statistical skill. No authentic lane or approval is available here.
"""

import hashlib
import hmac
import json
import re
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Annotated, Final, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from deepnull.clock import as_utc, utc_iso
from deepnull.domain.forecast import Direction, Probabilities, Reason
from deepnull.evaluation.prospective_population import (
    FrozenPopulation,
    Issuance,
    OutcomeRevision,
    ProspectiveCohort,
    ProspectivePolicy,
    ScheduledOrigin,
    SlotResult,
    audit_population,
)
from deepnull.features.labels import OutcomeStatus

MAX_FIXTURE_AUDIT_BYTES: Final = 1_048_576
MAX_FIXTURE_PROSPECTIVE_SLOTS: Final = 2_000
_MAX_JSON_NESTING: Final = 8  # the versioned wire schema needs at most four containers
_MAX_FIXTURE_LATENESS_US: Final = 7 * 24 * 60 * 60 * 1_000_000
_SHA = re.compile(r"[0-9a-f]{64}")
type _Stamp = Annotated[str, Field(min_length=20, max_length=27)]
type _UUID = Annotated[str, Field(min_length=36, max_length=36)]
type _P = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]


class FixtureProspectiveRefused(ValueError):
    """Fixed safe diagnostics for malformed or inapplicable fixture evidence."""


class _Wire(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class _Policy(_Wire):
    issue_delay_us: Annotated[int, Field(gt=0, le=60_000_000)]
    target_tolerance_us: Annotated[int, Field(ge=0, le=300_000_000)]
    lateness_us: Annotated[int, Field(ge=0, le=_MAX_FIXTURE_LATENESS_US)]

    def domain(self) -> ProspectivePolicy:
        return ProspectivePolicy(
            issue_delay=timedelta(microseconds=self.issue_delay_us),
            target_tolerance=timedelta(microseconds=self.target_tolerance_us),
            lateness=timedelta(microseconds=self.lateness_us),
        )


class _Slot(_Wire):
    slot_id: _UUID
    session_id: _UUID
    cutoff: _Stamp

    def domain(self) -> ScheduledOrigin:
        return ScheduledOrigin(
            slot_id=_uuid(self.slot_id),
            session_id=_uuid(self.session_id),
            cutoff=_instant(self.cutoff),
        )


class _Probability(_Wire):
    up: _P
    flat: _P
    down: _P

    def domain(self) -> Probabilities:
        return Probabilities(self.up, self.flat, self.down)


class _Outcome(_Wire):
    outcome_id: _UUID
    revision: Annotated[int, Field(ge=1, le=2_147_483_647)]
    status: Literal["RESOLVED", "UNRESOLVED"]
    resolved_at: _Stamp
    actual: Literal["UP", "FLAT", "DOWN"] | None = None

    def domain(self) -> OutcomeRevision:
        return OutcomeRevision(
            outcome_id=_uuid(self.outcome_id),
            revision=self.revision,
            status=OutcomeStatus(self.status),
            resolved_at=_instant(self.resolved_at),
            actual=Direction(self.actual) if self.actual is not None else None,
        )


class _Result(_Wire):
    slot_id: _UUID
    cutoff: _Stamp
    target_at: _Stamp
    issuance: Literal["PENDING", "MISSED", "LATE", "ABSTAINED", "ISSUED"]
    decision_at: _Stamp | None = None
    forecast_id: _UUID | None = None
    probabilities: _Probability | None = None
    reasons: Annotated[list[str], Field(max_length=len(Reason))] = Field(default_factory=list)
    outcome: _Outcome | None = None

    def domain(self) -> SlotResult:
        return SlotResult(
            slot_id=_uuid(self.slot_id),
            cutoff=_instant(self.cutoff),
            target_at=_instant(self.target_at),
            issuance=Issuance(self.issuance),
            decision_at=_instant(self.decision_at) if self.decision_at is not None else None,
            forecast_id=_uuid(self.forecast_id) if self.forecast_id is not None else None,
            probabilities=self.probabilities.domain() if self.probabilities is not None else None,
            reasons=tuple(Reason(reason) for reason in self.reasons),
            outcome=self.outcome.domain() if self.outcome is not None else None,
            cohort=ProspectiveCohort.FIXTURE,
        )


class _Input(_Wire):
    schema_name: Literal["deepnull.fixture-prospective-input.v1"] = Field(alias="schema")
    cohort: Literal["FIXTURE"]
    frozen_at: _Stamp
    as_of: _Stamp
    policy: _Policy
    slots: Annotated[list[_Slot], Field(max_length=MAX_FIXTURE_PROSPECTIVE_SLOTS)]
    results: Annotated[list[_Result], Field(max_length=MAX_FIXTURE_PROSPECTIVE_SLOTS)]


def _instant(value: str) -> datetime:
    parsed = as_utc(datetime.fromisoformat(value))
    if utc_iso(parsed) != value:
        raise ValueError("expected a canonical UTC timestamp")
    return parsed


def _uuid(value: str) -> UUID:
    parsed = UUID(value)
    if parsed.int == 0 or str(parsed) != value:
        raise ValueError("expected a canonical non-nil UUID")
    return parsed


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate object key")
    return result


def _integer(value: str) -> int:
    if len(value) > 19:
        raise ValueError("overlong integer")
    return int(value)


def _floating(value: str) -> float:
    # Probabilities are the only floating fields. Validate the number before
    # rounding to binary64 so over/underflow cannot turn a bad token into 0 or 1.
    if len(value) > 64:
        raise ValueError("overlong probability")
    number = Decimal(value)
    if not number.is_finite() or not 0 <= number <= 1:
        raise ValueError("invalid probability")
    result = float(number)
    if result == 0 and number != 0:
        raise ValueError("unrepresentable probability")
    return result


def _nonfinite(_: str) -> None:
    raise ValueError("non-finite number")


def _check_nesting(raw: bytes) -> None:
    depth = 0
    in_string = escaped = False
    for byte in raw:
        if in_string:
            if escaped:
                escaped = False
            elif byte == 92:  # backslash
                escaped = True
            elif byte == 34:  # double quote
                in_string = False
        elif byte == 34:
            in_string = True
        elif byte in (91, 123):  # [ or {
            depth += 1
            if depth > _MAX_JSON_NESTING:
                raise ValueError("fixture JSON nested too deeply")
        elif byte in (93, 125):  # ] or }
            depth -= 1
            if depth < 0:
                raise ValueError("unbalanced fixture JSON")


def audit_fixture_prospective(raw: bytes, *, expected_sha256: str) -> dict[str, object]:
    """Verify an independently pinned fixture document and render its audit counts.

    The caller supplies the entire frozen schedule and declared evidence at one
    analysis cutoff. No records are discovered, generated, persisted or scored.
    """
    if type(raw) is not bytes or not 1 <= len(raw) <= MAX_FIXTURE_AUDIT_BYTES:
        raise FixtureProspectiveRefused("Fixture prospective document missing or over byte limit")
    if type(expected_sha256) is not str or _SHA.fullmatch(expected_sha256) is None:
        raise FixtureProspectiveRefused("An independent fixture SHA-256 pin is required")
    digest = hashlib.sha256(raw).hexdigest()
    if not hmac.compare_digest(digest, expected_sha256):
        raise FixtureProspectiveRefused("Fixture prospective document does not match its SHA-256")
    try:
        _check_nesting(raw)
        wire = _Input.model_validate(
            json.loads(
                raw.decode("utf-8"),
                object_pairs_hook=_unique,
                parse_int=_integer,
                parse_float=_floating,
                parse_constant=_nonfinite,
            )
        )
    except (ValueError, RecursionError, InvalidOperation):
        raise FixtureProspectiveRefused("Invalid fixture prospective document") from None
    try:
        population = FrozenPopulation(
            frozen_at=_instant(wire.frozen_at),
            slots=tuple(row.domain() for row in wire.slots),
            policy=wire.policy.domain(),
            cohort=ProspectiveCohort.FIXTURE,
        )
        measured = audit_population(
            population, tuple(row.domain() for row in wire.results), as_of=_instant(wire.as_of)
        )
    except (ValueError, OverflowError):
        raise FixtureProspectiveRefused("Inconsistent fixture prospective evidence") from None

    # Keep v1 fields explicit: new internal provenance or admission attributes
    # must never appear in this fixture-only report by default.
    audit = {
        "cohort": measured.cohort.value,
        "as_of": utc_iso(measured.as_of),
        "schedule_sha256": measured.schedule_sha256,
        "results_sha256": measured.results_sha256,
        "first_origin": utc_iso(measured.first_origin)
        if measured.first_origin is not None
        else None,
        "last_matured_origin": utc_iso(measured.last_matured_origin)
        if measured.last_matured_origin is not None
        else None,
        "eligible_sessions": measured.eligible_sessions,
        "eligible_origins": measured.eligible_origins,
        "issue_pending": measured.issue_pending,
        "missed": measured.missed,
        "late": measured.late,
        "abstained": measured.abstained,
        "issued": measured.issued,
        "pending_outcomes": measured.pending_outcomes,
        "unresolved_outcomes": measured.unresolved_outcomes,
        "resolved_outcomes": measured.resolved_outcomes,
        "matured": measured.matured,
        "matured_resolved": measured.matured_resolved,
        "nonoverlapping_slots": [str(slot) for slot in measured.nonoverlapping_slots],
        "nonoverlapping_matured": measured.nonoverlapping_matured,
        "nonoverlapping_matured_resolved": measured.nonoverlapping_matured_resolved,
        "issued_p95_seconds": measured.issued_p95_seconds,
        "forecast_coverage": measured.forecast_coverage,
        "label_coverage_on_matured_forecasts": measured.label_coverage_on_matured_forecasts,
    }
    return {
        "schema": "deepnull.fixture-prospective-audit.v1",
        "cohort": "FIXTURE",
        "status": "FIXTURE_QA",
        "publication_mode": "COLLECT_ONLY",
        "admission_granted": False,
        "input_sha256": digest,
        "audit": audit,
    }
