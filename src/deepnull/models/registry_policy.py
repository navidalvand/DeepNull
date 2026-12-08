"""Pure V3 bundle lifecycle and whole-pointer compare-and-swap policy (DN-029).

These transformations are not durable writes, signature checks, or publication authorization.
The adapter must authenticate actor/evidence/manifest, load authoritative state, and atomically
compare generations, lock and recheck all candidate/pointer event guards against authoritative
state, write state/pointer, and append the returned event. DN-028 must seal whole split access across candidates before the one-time holdout
comparison; absence of a local cache hit is not permission to rerun it. System mode and issuance
gates are independent. Never project these DTOs from client JSON.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Final

from deepnull.clock import HORIZON, as_utc, utc_iso
from deepnull.config import Grid
from deepnull.domain.observations import DataOrigin

_MAX_GENERATION: Final = (1 << 63) - 1
_MAX_HEALTH_AGE: Final = timedelta(minutes=5)


class RegistryRefused(ValueError):
    """The operation is ineligible; caller must not persist a mutation."""


def _digest(payload: object) -> str:
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()


def _require_sha(*values: str) -> None:
    if any(
        not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value) for value in values
    ):
        raise RegistryRefused("expected canonical SHA-256 evidence")


def _count(value: object, *, minimum: int = 0) -> bool:
    return type(value) is int and minimum <= value <= _MAX_GENERATION


class Role(StrEnum):
    ENGINEER = "ENGINEER"
    REVIEWER = "REVIEWER"
    OPERATOR = "OPERATOR"
    OWNER = "OWNER"


class Track(StrEnum):
    MARKET_ONLY = "MARKET_ONLY"
    AUGMENTED = "AUGMENTED"


class Stage(StrEnum):
    CANDIDATE = "CANDIDATE"
    VALIDATED = "VALIDATED"
    SHADOW = "SHADOW"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    RETIRED = "RETIRED"


class ReviewKind(StrEnum):
    HOLDOUT = "LOCKED_HOLDOUT"
    PROSPECTIVE = "PROSPECTIVE_SHADOW"


class Action(StrEnum):
    REGISTER = "REGISTER"
    VALIDATE = "VALIDATE"
    ADMIT_SHADOW = "ADMIT_SHADOW"
    APPROVE = "APPROVE"
    REJECT = "REJECT"
    RETIRE = "RETIRE"
    SELECT = "SELECT"
    PAUSE = "PAUSE"
    ROLLBACK = "ROLLBACK"
    RESUME = "RESUME"


@dataclass(frozen=True, slots=True, kw_only=True)
class Actor:
    subject: str  # canonical stable principal, not display name
    role: Role

    def __post_init__(self) -> None:
        if not isinstance(self.role, Role) or not re.fullmatch(
            r"[a-z0-9][a-z0-9_.:@-]{0,95}", self.subject
        ):
            raise RegistryRefused("invalid actor or role")


@dataclass(frozen=True, slots=True, kw_only=True)
class Command:
    actor: Actor
    expected_generation: int
    reason_sha256: str
    at: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "at", as_utc(self.at))
        _require_sha(self.reason_sha256)
        if not _count(self.expected_generation):
            raise RegistryRefused("invalid expected generation")


@dataclass(frozen=True, slots=True, kw_only=True)
class Scope:
    """The registry currently supports only GOLD_18K_IRR_PER_GRAM + 60 elapsed minutes."""

    grid_minutes: Grid
    track: Track

    def __post_init__(self) -> None:
        if (
            type(self.grid_minutes) is not int
            or self.grid_minutes not in (5, 10, 15, 30, 60)
            or not isinstance(self.track, Track)
        ):
            raise RegistryRefused("invalid pointer scope")

    @property
    def key(self) -> tuple[str, int, int, str]:
        return "GOLD_18K_IRR_PER_GRAM", 60, self.grid_minutes, self.track.value


@dataclass(frozen=True, slots=True, kw_only=True)
class Preregistration:
    """Acceptance policy and untouched split approved before any locked evaluation."""

    frozen_at: datetime
    owner: Actor
    owner_receipt_sha256: str
    acceptance_sha256: str
    split_sha256: str
    min_eligible_sessions: int = 30
    min_nonoverlapping_matured: int = 200

    def __post_init__(self) -> None:
        object.__setattr__(self, "frozen_at", as_utc(self.frozen_at))
        _require_sha(self.owner_receipt_sha256, self.acceptance_sha256, self.split_sha256)
        if self.owner.role is not Role.OWNER:
            raise RegistryRefused("preregistration requires owner acceptance")
        if not _count(self.min_eligible_sessions, minimum=30) or not _count(
            self.min_nonoverlapping_matured, minimum=200
        ):
            raise RegistryRefused("prospective sample floors cannot be reduced")

    @property
    def sha256(self) -> str:
        return _digest(
            (
                "deepnull.preregistration.v1",
                utc_iso(self.frozen_at),
                self.owner.subject,
                self.owner_receipt_sha256,
                self.acceptance_sha256,
                self.split_sha256,
                self.min_eligible_sessions,
                self.min_nonoverlapping_matured,
            )
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class BundleManifest:
    scope: Scope
    origin: DataOrigin
    research_only: bool
    model_sha256: str
    feature_sha256: str
    calibration_sha256: str
    policy_sha256: str
    data_sha256: str
    preregistration_sha256: str
    build_sha256: str  # commit, dependencies, configuration, local runtime, licensing manifest

    def __post_init__(self) -> None:
        _require_sha(
            self.model_sha256,
            self.feature_sha256,
            self.calibration_sha256,
            self.policy_sha256,
            self.data_sha256,
            self.preregistration_sha256,
            self.build_sha256,
        )
        if (
            not isinstance(self.origin, DataOrigin)
            or type(self.research_only) is not bool
            or (self.origin is DataOrigin.FIXTURE and not self.research_only)
        ):
            raise RegistryRefused("fixture bundles must be explicitly research-only")

    @property
    def sha256(self) -> str:
        return _digest(
            (
                "deepnull.whole-bundle.v1",
                self.scope.key,
                self.origin.value,
                self.research_only,
                self.model_sha256,
                self.feature_sha256,
                self.calibration_sha256,
                self.policy_sha256,
                self.data_sha256,
                self.preregistration_sha256,
                self.build_sha256,
            )
        )

    @property
    def holdout_input_sha256(self) -> str:
        """The signed holdout report must name the exact dataset and frozen preregistered split."""
        return _digest(("deepnull.holdout-input.v1", self.data_sha256, self.preregistration_sha256))


@dataclass(frozen=True, slots=True, kw_only=True)
class Review:
    """An independently authenticated verdict for one whole bundle and report."""

    reviewer: Actor
    kind: ReviewKind
    bundle_sha256: str
    report_sha256: str
    input_sha256: str  # part of the authenticated signed statement, not inferred from a hash
    attestation_sha256: str
    created_at: datetime
    reviewed_at: datetime
    passed: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "created_at", as_utc(self.created_at))
        object.__setattr__(self, "reviewed_at", as_utc(self.reviewed_at))
        _require_sha(
            self.bundle_sha256, self.report_sha256, self.input_sha256, self.attestation_sha256
        )
        if (
            self.reviewer.role is not Role.REVIEWER
            or not isinstance(self.kind, ReviewKind)
            or type(self.passed) is not bool
            or self.created_at > self.reviewed_at
        ):
            raise RegistryRefused("independent reviewer and chronological report required")

    @property
    def sha256(self) -> str:
        return _digest(
            (
                "deepnull.independent-review.v2",
                self.reviewer.subject,
                self.kind.value,
                self.bundle_sha256,
                self.report_sha256,
                self.input_sha256,
                self.attestation_sha256,
                utc_iso(self.created_at),
                utc_iso(self.reviewed_at),
                self.passed,
            )
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class ProspectiveReport:
    review: Review
    shadow_ledger_sha256: str  # immutable scheduled/issued/resolved record manifest, not replay
    first_origin: datetime
    last_matured_origin: datetime
    eligible_sessions: int
    eligible_origins: int
    matured: int
    nonoverlapping_matured: int

    def __post_init__(self) -> None:
        _require_sha(self.shadow_ledger_sha256)
        for field in ("first_origin", "last_matured_origin"):
            object.__setattr__(self, field, as_utc(getattr(self, field)))
        if (
            self.review.kind is not ReviewKind.PROSPECTIVE
            or not all(
                _count(n, minimum=1)
                for n in (
                    self.eligible_sessions,
                    self.eligible_origins,
                    self.matured,
                    self.nonoverlapping_matured,
                )
            )
            or not self.eligible_sessions <= self.eligible_origins
            or not self.nonoverlapping_matured <= self.matured <= self.eligible_origins
            or not self.first_origin <= self.last_matured_origin
            or self.review.created_at - self.last_matured_origin < HORIZON
            or (self.last_matured_origin - self.first_origin) // HORIZON
            < self.nonoverlapping_matured - 1
        ):
            raise RegistryRefused("invalid prospective chronology or denominators")

    @property
    def projection_sha256(self) -> str:
        """What the review signs: exact live ledger, period, and all decision inputs."""
        return _digest(
            (
                "deepnull.prospective-projection.v1",
                self.shadow_ledger_sha256,
                utc_iso(self.first_origin),
                utc_iso(self.last_matured_origin),
                self.eligible_sessions,
                self.eligible_origins,
                self.matured,
                self.nonoverlapping_matured,
            )
        )

    @property
    def sha256(self) -> str:
        return _digest(("deepnull.prospective.v2", self.review.sha256, self.projection_sha256))


@dataclass(frozen=True, slots=True, kw_only=True)
class OwnerApproval:
    owner: Actor
    bundle_sha256: str
    prospective_sha256: str
    receipt_sha256: str
    at: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "at", as_utc(self.at))
        _require_sha(self.bundle_sha256, self.prospective_sha256, self.receipt_sha256)
        if self.owner.role is not Role.OWNER:
            raise RegistryRefused("explicit owner approval required")

    @property
    def sha256(self) -> str:
        return _digest(
            (
                "deepnull.owner-approval.v1",
                self.owner.subject,
                self.bundle_sha256,
                self.prospective_sha256,
                self.receipt_sha256,
                utc_iso(self.at),
            )
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class Candidate:
    manifest: BundleManifest
    preregistration: Preregistration
    submitted_by: Actor
    registered_at: datetime
    updated_at: datetime
    generation: int = 1
    stage: Stage = Stage.CANDIDATE
    holdout_review: Review | None = None
    shadow_started_at: datetime | None = None
    prospective: ProspectiveReport | None = None
    approval: OwnerApproval | None = None

    @property
    def sha256(self) -> str:
        return _digest(
            (
                "deepnull.lifecycle.v2",
                self.manifest.sha256,
                self.preregistration.sha256,
                self.submitted_by.subject,
                self.submitted_by.role.value,
                utc_iso(self.registered_at),
                utc_iso(self.updated_at),
                self.generation,
                self.stage.value,
                self.holdout_review.sha256 if self.holdout_review is not None else None,
                utc_iso(self.shadow_started_at) if self.shadow_started_at is not None else None,
                self.prospective.sha256 if self.prospective is not None else None,
                self.approval.sha256 if self.approval is not None else None,
            )
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class RegistryEvent:
    action: Action
    command: Command
    before_sha256: str | None
    after_sha256: str
    evidence_sha256: str | None
    candidate_guard_sha256: str | None = None  # lock/recheck generation and full candidate digest
    pointer_guard_sha256: str | None = None  # reject retirement racing a pointer selection

    @property
    def sha256(self) -> str:
        return _digest(
            (
                "deepnull.registry-event.v2",
                self.action.value,
                self.command.actor.subject,
                self.command.actor.role.value,
                self.command.expected_generation,
                self.command.reason_sha256,
                utc_iso(self.command.at),
                self.before_sha256,
                self.after_sha256,
                self.evidence_sha256,
                self.candidate_guard_sha256,
                self.pointer_guard_sha256,
            )
        )


@dataclass(frozen=True, slots=True)
class Change[T]:
    state: T
    event: RegistryEvent


def _assert_command(command: Command, generation: int, updated_at: datetime, *roles: Role) -> None:
    if command.actor.role not in roles:
        raise RegistryRefused("actor role is not authorized")
    if command.expected_generation != generation or generation == _MAX_GENERATION:
        raise RegistryRefused("stale or exhausted generation")
    if command.at < updated_at:
        raise RegistryRefused("command predates current state")


def _event(
    action: Action, command: Command, before: str | None, after: str, evidence: str | None
) -> RegistryEvent:
    return RegistryEvent(
        action=action,
        command=command,
        before_sha256=before,
        after_sha256=after,
        evidence_sha256=evidence,
    )


def register_candidate(
    manifest: BundleManifest, preregistration: Preregistration, command: Command
) -> Change[Candidate]:
    """Propose a new row; the adapter must enforce that the bundle identity does not yet exist."""
    _assert_command(command, 0, preregistration.frozen_at, Role.ENGINEER, Role.OWNER)
    if manifest.preregistration_sha256 != preregistration.sha256:
        raise RegistryRefused("bundle is not bound to this preregistration")
    state = Candidate(
        manifest=manifest,
        preregistration=preregistration,
        submitted_by=command.actor,
        registered_at=command.at,
        updated_at=command.at,
    )
    return Change(
        state, _event(Action.REGISTER, command, None, state.sha256, preregistration.sha256)
    )


def _qualifiable(state: Candidate) -> None:
    if state.manifest.research_only or state.manifest.origin is not DataOrigin.OBSERVED:
        raise RegistryRefused("fixture and research-only candidates cannot be promoted")
    if state.manifest.preregistration_sha256 != state.preregistration.sha256:
        raise RegistryRefused("unbound preregistration")


def _review(
    state: Candidate,
    report: Review,
    *,
    expected_input: str,
    earliest: datetime,
    now: datetime,
    require_pass: bool = True,
) -> None:
    if (
        report.bundle_sha256 != state.manifest.sha256
        or report.input_sha256 != expected_input
        or (require_pass and not report.passed)
        or report.reviewer.subject
        in (state.submitted_by.subject, state.preregistration.owner.subject)
        or not earliest < report.created_at <= report.reviewed_at <= now
    ):
        raise RegistryRefused(
            "independent review must bind this bundle and evidence, and pass where required"
        )


def _candidate_change(
    action: Action, before: Candidate, after: Candidate, command: Command, evidence: str | None
) -> Change[Candidate]:
    updated = replace(after, generation=before.generation + 1, updated_at=command.at)
    return Change(updated, _event(action, command, before.sha256, updated.sha256, evidence))


def validate_candidate(state: Candidate, holdout: Review, command: Command) -> Change[Candidate]:
    _assert_command(command, state.generation, state.updated_at, Role.REVIEWER)
    _qualifiable(state)
    if (
        state.stage is not Stage.CANDIDATE
        or command.actor != holdout.reviewer
        or holdout.kind is not ReviewKind.HOLDOUT
    ):
        raise RegistryRefused("validation requires candidate and its independent holdout reviewer")
    _review(
        state,
        holdout,
        expected_input=state.manifest.holdout_input_sha256,
        earliest=state.registered_at,
        now=command.at,
        require_pass=False,
    )
    # Persist a genuine negative result too. It is not retryable for this candidate.
    return _candidate_change(
        Action.VALIDATE if holdout.passed else Action.REJECT,
        state,
        replace(
            state,
            stage=Stage.VALIDATED if holdout.passed else Stage.REJECTED,
            holdout_review=holdout,
        ),
        command,
        holdout.sha256,
    )


def admit_shadow(state: Candidate, command: Command) -> Change[Candidate]:
    _assert_command(command, state.generation, state.updated_at, Role.OPERATOR, Role.OWNER)
    _qualifiable(state)
    if (
        state.stage is not Stage.VALIDATED
        or state.holdout_review is None
        or state.holdout_review.kind is not ReviewKind.HOLDOUT
    ):
        raise RegistryRefused("shadow admission requires validated independent holdout evidence")
    _review(
        state,
        state.holdout_review,
        expected_input=state.manifest.holdout_input_sha256,
        earliest=state.registered_at,
        now=command.at,
    )
    return _candidate_change(
        Action.ADMIT_SHADOW,
        state,
        replace(state, stage=Stage.SHADOW, shadow_started_at=command.at),
        command,
        state.holdout_review.sha256,
    )


def _prospective_review(state: Candidate, report: ProspectiveReport, now: datetime) -> None:
    if (
        state.holdout_review is None
        or state.holdout_review.kind is not ReviewKind.HOLDOUT
        or state.shadow_started_at is None
        or not state.shadow_started_at <= report.first_origin
        or report.eligible_sessions < state.preregistration.min_eligible_sessions
        or report.nonoverlapping_matured < state.preregistration.min_nonoverlapping_matured
        or report.review.report_sha256 == state.holdout_review.report_sha256
        or report.review.attestation_sha256 == state.holdout_review.attestation_sha256
    ):
        raise RegistryRefused(
            "preregistered and independently reviewed prospective evidence required"
        )
    _review(
        state,
        state.holdout_review,
        expected_input=state.manifest.holdout_input_sha256,
        earliest=state.registered_at,
        now=state.shadow_started_at,
    )
    _review(
        state,
        report.review,
        expected_input=report.projection_sha256,
        earliest=state.shadow_started_at,
        now=now,
    )


def _owner_approval(
    state: Candidate,
    report: ProspectiveReport,
    approval: OwnerApproval,
    owner: Actor,
    now: datetime,
) -> None:
    if (
        approval.owner != owner
        or owner != state.preregistration.owner
        or approval.bundle_sha256 != state.manifest.sha256
        or approval.prospective_sha256 != report.sha256
        or approval.receipt_sha256 == state.preregistration.owner_receipt_sha256
        or not report.review.reviewed_at <= approval.at <= now
    ):
        raise RegistryRefused(
            "post-review owner approval must bind this exact prospective evidence"
        )


def approve_candidate(
    state: Candidate, report: ProspectiveReport, approval: OwnerApproval, command: Command
) -> Change[Candidate]:
    """Record eligibility; do not activate any pointer or change system publication mode."""
    _assert_command(command, state.generation, state.updated_at, Role.OWNER)
    _qualifiable(state)
    if state.stage is not Stage.SHADOW:
        raise RegistryRefused("only a shadow candidate may be approved")
    _prospective_review(state, report, command.at)
    _owner_approval(state, report, approval, command.actor, command.at)
    return _candidate_change(
        Action.APPROVE,
        state,
        replace(state, stage=Stage.APPROVED, prospective=report, approval=approval),
        command,
        approval.sha256,
    )


def end_candidate(
    state: Candidate,
    command: Command,
    *,
    current_pointer: Pointer | None = None,
) -> Change[Candidate]:
    """Reject qualifying attempts; retire an approved bundle only when it is off-pointer."""
    _assert_command(command, state.generation, state.updated_at, Role.OWNER, Role.OPERATOR)
    if state.stage in (Stage.REJECTED, Stage.RETIRED):
        raise RegistryRefused("terminal lifecycle state")
    is_approved = state.stage is Stage.APPROVED
    if is_approved and (
        current_pointer is None
        or current_pointer.scope != state.manifest.scope
        or current_pointer.updated_at > command.at
        or current_pointer.active_sha256 == state.manifest.sha256
    ):
        raise RegistryRefused("retirement requires an authenticated current off-pointer snapshot")
    change = _candidate_change(
        Action.RETIRE if is_approved else Action.REJECT,
        state,
        replace(state, stage=Stage.RETIRED if is_approved else Stage.REJECTED),
        command,
        None,
    )
    if is_approved and current_pointer is not None:
        return Change(
            change.state, replace(change.event, pointer_guard_sha256=current_pointer.sha256)
        )
    return change


@dataclass(frozen=True, slots=True, kw_only=True)
class BundleHealth:
    """Verified checksum, compatibility and drift evidence for the entire exact bundle."""

    bundle_sha256: str
    report_sha256: str
    checked_at: datetime
    healthy: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "checked_at", as_utc(self.checked_at))
        _require_sha(self.bundle_sha256, self.report_sha256)
        if type(self.healthy) is not bool:
            raise RegistryRefused("explicit health assessment required")

    @property
    def sha256(self) -> str:
        return _digest(
            (
                "deepnull.bundle-health.v1",
                self.bundle_sha256,
                self.report_sha256,
                utc_iso(self.checked_at),
                self.healthy,
            )
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class Pointer:
    scope: Scope
    updated_at: datetime
    active_sha256: str | None = None
    previous_approved_sha256: str | None = None
    generation: int = 0
    paused: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "updated_at", as_utc(self.updated_at))
        for sha in (self.active_sha256, self.previous_approved_sha256):
            if sha is not None:
                _require_sha(sha)
        if (
            not _count(self.generation)
            or type(self.paused) is not bool
            or (
                self.active_sha256 is None
                and (not self.paused or self.previous_approved_sha256 is not None)
            )
            or (
                self.previous_approved_sha256 is not None
                and self.active_sha256 == self.previous_approved_sha256
            )
        ):
            raise RegistryRefused("invalid pointer state")

    @property
    def sha256(self) -> str:
        return _digest(
            (
                "deepnull.whole-pointer.v1",
                self.scope.key,
                utc_iso(self.updated_at),
                self.active_sha256,
                self.previous_approved_sha256,
                self.generation,
                self.paused,
            )
        )


def _healthy(pointer: Pointer, candidate: Candidate, health: BundleHealth, now: datetime) -> None:
    _qualifiable(candidate)
    if (
        candidate.manifest.scope != pointer.scope
        or candidate.stage is not Stage.APPROVED
        or candidate.approval is None
        or candidate.prospective is None
        or candidate.updated_at > now
        or not health.healthy
        or health.bundle_sha256 != candidate.manifest.sha256
        or not timedelta(0) <= now - health.checked_at <= _MAX_HEALTH_AGE
    ):
        raise RegistryRefused(
            "exact compatible, independently approved and freshly healthy whole bundle required"
        )
    _prospective_review(candidate, candidate.prospective, candidate.updated_at)
    _owner_approval(
        candidate,
        candidate.prospective,
        candidate.approval,
        candidate.preregistration.owner,
        candidate.updated_at,
    )


def _pointer_change(
    action: Action,
    before: Pointer,
    after: Pointer,
    command: Command,
    evidence: str | None = None,
    *,
    guard: Candidate | None = None,
) -> Change[Pointer]:
    updated = replace(after, generation=before.generation + 1, updated_at=command.at)
    event = _event(action, command, before.sha256, updated.sha256, evidence)
    return Change(
        updated, replace(event, candidate_guard_sha256=guard.sha256) if guard is not None else event
    )


def select_pointer(
    pointer: Pointer, candidate: Candidate, health: BundleHealth, command: Command
) -> Change[Pointer]:
    """Propose atomic selection of an already approved bundle; never unpause/publish implicitly."""
    _assert_command(command, pointer.generation, pointer.updated_at, Role.OWNER)
    if command.actor != candidate.preregistration.owner:
        raise RegistryRefused("only the authorizing owner may select this bundle")
    _healthy(pointer, candidate, health, command.at)
    if pointer.active_sha256 == candidate.manifest.sha256:
        raise RegistryRefused("bundle is already selected")
    return _pointer_change(
        Action.SELECT,
        pointer,
        replace(
            pointer,
            active_sha256=candidate.manifest.sha256,
            previous_approved_sha256=pointer.active_sha256,
            paused=True,
        ),
        command,
        health.sha256,
        guard=candidate,
    )


def pause_pointer(pointer: Pointer, command: Command) -> Change[Pointer]:
    _assert_command(command, pointer.generation, pointer.updated_at, Role.OWNER, Role.OPERATOR)
    if pointer.paused:
        raise RegistryRefused("pointer is already paused")
    return _pointer_change(Action.PAUSE, pointer, replace(pointer, paused=True), command)


def rollback_pointer(
    pointer: Pointer, previous: Candidate, health: BundleHealth, command: Command
) -> Change[Pointer]:
    _assert_command(command, pointer.generation, pointer.updated_at, Role.OWNER, Role.OPERATOR)
    if not pointer.paused or previous.manifest.sha256 != pointer.previous_approved_sha256:
        raise RegistryRefused("rollback requires pause and the exact historically previous pointer")
    _healthy(pointer, previous, health, command.at)
    # Do not silently make an incident's displaced bundle the next rollback candidate.
    return _pointer_change(
        Action.ROLLBACK,
        pointer,
        replace(pointer, active_sha256=previous.manifest.sha256, previous_approved_sha256=None),
        command,
        health.sha256,
        guard=previous,
    )


def resume_pointer(
    pointer: Pointer, active: Candidate, health: BundleHealth, command: Command
) -> Change[Pointer]:
    """Propose unlatching the pointer only; the system publication mode remains separate."""
    _assert_command(command, pointer.generation, pointer.updated_at, Role.OWNER)
    if (
        not pointer.paused
        or active.manifest.sha256 != pointer.active_sha256
        or command.actor != active.preregistration.owner
    ):
        raise RegistryRefused("only the exact paused, selected pointer may resume")
    _healthy(pointer, active, health, command.at)
    return _pointer_change(
        Action.RESUME, pointer, replace(pointer, paused=False), command, health.sha256, guard=active
    )
