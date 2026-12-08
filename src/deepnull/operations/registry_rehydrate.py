"""Read-only replay of one APPROVED lifecycle against protected commitments.

The caller authenticates the database snapshot/current head, trust enrollment,
immutable manifest and original frozen split metadata. This code opens no files,
queries no database, consumes no held labels and never changes a pointer. A
successful replay verifies identity and closed evidence references, not source
truth, legal rights, a one-shot holdout unlock authorization, model artifacts,
health or permission to serve/roll back. Actual provider lateness and terminal
label revision adjudication must be attested by the admitted data adapter.
"""

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, cast
from uuid import UUID

from deepnull.clock import HORIZON, as_utc
from deepnull.domain.observations import DataOrigin
from deepnull.models.registry_policy import (
    Action,
    Actor,
    BundleManifest,
    Candidate,
    Change,
    Command,
    OwnerApproval,
    Preregistration,
    ProspectiveReport,
    Review,
    ReviewKind,
    Scope,
    Stage,
    admit_shadow,
    approve_candidate,
    register_candidate,
    validate_candidate,
)
from deepnull.operations.signed_receipts import (
    ReceiptPurpose,
    ReceiptTrust,
    VerifiedReceipt,
    verify_receipt,
)
from deepnull.training.frozen_split_commitment import OfflineSplitEvidence, offline_split_sha256

_MAX_SUMMARY_BYTES: Final = 1_048_576
_DB_ROLE: Final = "deepnull_migrate"
_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
_US: Final = timedelta(microseconds=1)


class RehydrationRefused(ValueError):
    """Fixed diagnostic: no path, actor, receipt or report details."""


@dataclass(frozen=True, slots=True, kw_only=True)
class HoldoutDecision:
    access_id: UUID
    report_sha256: str
    review_receipt_sha256: str
    cohort_sha256: str


@dataclass(frozen=True, slots=True, kw_only=True)
class ApprovalDecision:
    prospective_sha256: str
    prospective_receipt_sha256: str
    shadow_ledger_sha256: str
    owner_receipt_sha256: str
    eligible_sessions: int
    nonoverlapping_matured: int


@dataclass(frozen=True, slots=True, kw_only=True)
class LifecycleRow:
    event_sha256: str
    bundle_sha256: str
    generation: int
    previous_sha256: str | None
    state_sha256: str
    action: Action
    stage: Stage
    actor: Actor
    reason_sha256: str
    evidence_sha256: str | None
    action_at: datetime
    recorded_at: datetime
    recorded_by_db_role: str
    pointer_guard_sha256: str | None = None
    holdout: HoldoutDecision | None = None
    approval: ApprovalDecision | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class CommittedHoldout:
    """Joined protected holdout_accesses/results; excludes outcomes and row contents."""

    access_id: UUID
    asset_id: str
    grid_minutes: int
    origin_kind: str
    first_origin: datetime
    last_origin: datetime
    origin_count: int
    origins_sha256: str
    dataset_sha256: str
    split_sha256: str
    preregistration_sha256: str
    comparison_sha256: str
    preregistered_at: datetime
    reserved_at: datetime
    reserved_by_db_role: str
    result_status: str
    result_actor: str
    result_report_sha256: str
    result_review_receipt_sha256: str
    result_recorded_at: datetime
    result_recorded_by_db_role: str


@dataclass(frozen=True, slots=True, kw_only=True)
class ProspectiveContent:
    """Decision metadata from the reviewed prospective summary, not shadow rows."""

    shadow_ledger_sha256: str
    first_origin: datetime
    last_matured_origin: datetime
    eligible_sessions: int
    eligible_origins: int
    matured: int
    nonoverlapping_matured: int


@dataclass(frozen=True, slots=True, kw_only=True)
class LifecycleEvidence:
    preregistration_receipt: bytes
    holdout_review_receipt: bytes
    prospective_review_receipt: bytes
    owner_approval_receipt: bytes
    holdout_summary: bytes  # admitted aggregate summary only, never raw outcomes
    prospective_summary: bytes
    prospective: ProspectiveContent


@dataclass(frozen=True, slots=True, kw_only=True)
class LifecycleSnapshot:
    manifest: BundleManifest
    preregistration: Preregistration
    submitting_actor: str  # immutable model_bundles.submitting_actor
    events: tuple[LifecycleRow, ...]  # exact complete head, never filtered from a retired chain
    holdout: CommittedHoldout


def _must(check: bool, message: str) -> None:
    if not check:
        raise RehydrationRefused(message)


def _command(row: LifecycleRow, expected_generation: int) -> Command:
    return Command(
        actor=row.actor,
        expected_generation=expected_generation,
        reason_sha256=row.reason_sha256,
        at=row.action_at,
    )


def _matches(change: Change[Candidate], row: LifecycleRow) -> None:
    state, event = change.state, change.event
    _must(
        state.manifest.sha256 == row.bundle_sha256
        and state.generation == row.generation
        and state.stage is row.stage
        and event.action is row.action
        and event.sha256 == row.event_sha256
        and event.before_sha256 == row.previous_sha256
        and event.after_sha256 == row.state_sha256
        and event.evidence_sha256 == row.evidence_sha256
        and event.pointer_guard_sha256 == row.pointer_guard_sha256,
        "stored lifecycle event disagrees with exact replay",
    )


def _summary(raw: bytes, digest: str) -> None:
    _must(
        isinstance(raw, bytes)
        and 1 <= len(raw) <= _MAX_SUMMARY_BYTES
        and hashlib.sha256(raw).hexdigest() == digest,
        "reviewed summary bytes disagree with the signed report digest",
    )


def _preregister(
    receipt: VerifiedReceipt, manifest: BundleManifest, prereg: Preregistration
) -> None:
    asset_id, horizon, grid, track = manifest.scope.key
    _must(
        receipt.actor == prereg.owner
        and receipt.signed_at == prereg.frozen_at
        and receipt.statement["asset_id"] == asset_id
        and receipt.statement["horizon_minutes"] == horizon
        and receipt.statement["grid_minutes"] == grid
        and receipt.statement["track"] == track
        and receipt.statement["dataset_sha256"] == manifest.data_sha256
        and receipt.statement["split_sha256"] == prereg.split_sha256
        and receipt.statement["acceptance_sha256"] == prereg.acceptance_sha256
        and receipt.statement["min_eligible_sessions"] == prereg.min_eligible_sessions
        and receipt.statement["min_nonoverlapping_matured"] == prereg.min_nonoverlapping_matured,
        "owner preregistration disagrees with immutable policy or scope",
    )


def _mature_at(origin: datetime, split: OfflineSplitEvidence) -> datetime:
    # The committed split covers this minimum; provider-specific lateness may
    # further delay finalization and is not inferable from a cohort commitment.
    return origin + HORIZON + timedelta(minutes=split.policy.tolerance_minutes)


def _holdout_commitment(
    *,
    snapshot: LifecycleSnapshot,
    split: OfflineSplitEvidence,
    register: LifecycleRow,
    validation: LifecycleRow,
    decision: HoldoutDecision,
) -> None:
    db = snapshot.holdout
    prereg, manifest = snapshot.preregistration, snapshot.manifest
    asset, _, grid, _ = manifest.scope.key
    seal = split.holdout
    first, last = as_utc(seal.first), as_utc(seal.last)
    _must(
        split.data_mode == "AUTHENTIC"
        and offline_split_sha256(split) == prereg.split_sha256 == db.split_sha256
        and split.dataset_sha256 == manifest.data_sha256 == db.dataset_sha256
        and manifest.preregistration_sha256 == prereg.sha256 == db.preregistration_sha256
        and db.comparison_sha256 == manifest.sha256
        and db.asset_id == asset
        and type(db.grid_minutes) is int
        and db.grid_minutes == grid
        and db.origin_kind == "AUTHENTIC"
        and type(seal.count) is int
        and type(db.origin_count) is int
        and seal.count == db.origin_count > 0
        and first == as_utc(db.first_origin)
        and last == as_utc(db.last_origin)
        and first <= last
        and (first == last) == (seal.count == 1)
        and seal.origins_sha256 == db.origins_sha256,
        "sealed holdout origins disagree with the committed reservation",
    )
    # Match the p08_0007 database commitment, also calculated by storage.registry.
    raw = "|".join(
        (
            "deepnull.holdout-cohort.v1",
            asset,
            str(grid),
            manifest.data_sha256,
            prereg.split_sha256,
            prereg.sha256,
            seal.origins_sha256,
            str(seal.count),
            str((first - _EPOCH) // _US),
            str((last - _EPOCH) // _US),
        )
    ).encode("ascii")
    reserved, result_at = as_utc(db.reserved_at), as_utc(db.result_recorded_at)
    _must(
        hashlib.sha256(raw).hexdigest() == decision.cohort_sha256
        and db.access_id == decision.access_id
        and prereg.frozen_at == as_utc(db.preregistered_at)
        and as_utc(register.recorded_at) < reserved < result_at <= as_utc(validation.action_at)
        and _mature_at(last, split) <= reserved
        and db.reserved_by_db_role == db.result_recorded_by_db_role == _DB_ROLE
        and db.result_status == "PASS"
        and db.result_actor == validation.actor.subject
        and db.result_report_sha256 == decision.report_sha256
        and db.result_review_receipt_sha256 == decision.review_receipt_sha256,
        "locked holdout reservation/result or committed chronology does not match",
    )


def _review(receipt: VerifiedReceipt, kind: ReviewKind) -> Review:
    fields = receipt.statement  # already canonical, flat and shape-checked by signature verifier
    return Review(
        reviewer=receipt.actor,
        kind=kind,
        bundle_sha256=cast(str, fields["bundle_sha256"]),
        report_sha256=cast(str, fields["report_sha256"]),
        input_sha256=cast(str, fields["input_sha256"]),
        attestation_sha256=receipt.receipt_sha256,
        created_at=datetime.fromisoformat(cast(str, fields["created_at"])),
        reviewed_at=receipt.signed_at,
        passed=cast(bool, fields["passed"]),
    )


def rehydrate_approved(
    *,
    scope: Scope,
    bundle_sha256: str,
    approved_head_sha256: str,
    snapshot: LifecycleSnapshot,
    frozen_split: OfflineSplitEvidence,
    evidence: LifecycleEvidence,
    trust: ReceiptTrust,
    observed_at: datetime,
) -> Candidate:
    """Recreate exactly four immutable events; mismatched or older heads fail closed.

    The expected scope/bundle/head/time must come from an authenticated current
    read, not the evidence being verified. A later mutation must recheck the
    current database head/pointer and use independent fresh health and CAS.
    """
    try:
        return _rehydrate(
            scope=scope,
            bundle_sha256=bundle_sha256,
            approved_head_sha256=approved_head_sha256,
            snapshot=snapshot,
            frozen_split=frozen_split,
            evidence=evidence,
            trust=trust,
            observed_at=as_utc(observed_at),
        )
    except RehydrationRefused:
        raise
    except (ValueError, OverflowError):
        raise RehydrationRefused("protected lifecycle evidence failed verification") from None


def _rehydrate(
    *,
    scope: Scope,
    bundle_sha256: str,
    approved_head_sha256: str,
    snapshot: LifecycleSnapshot,
    frozen_split: OfflineSplitEvidence,
    evidence: LifecycleEvidence,
    trust: ReceiptTrust,
    observed_at: datetime,
) -> Candidate:
    manifest, prereg = snapshot.manifest, snapshot.preregistration
    _must(
        manifest.scope == scope
        and manifest.sha256 == bundle_sha256
        and manifest.origin is DataOrigin.OBSERVED
        and not manifest.research_only
        and prereg.sha256 == manifest.preregistration_sha256,
        "protected catalog does not match this authentic bundle and scope",
    )
    rows = snapshot.events
    _must(type(rows) is tuple and len(rows) == 4, "complete approved lifecycle is required")
    register, validation, shadow, approve = rows
    _must(
        approve.state_sha256 == approved_head_sha256
        and register.actor.subject == snapshot.submitting_actor
        and validation.holdout is not None
        and approve.approval is not None,
        "missing or mismatched immutable approved head or decision evidence",
    )
    holdout = validation.holdout
    approval = approve.approval
    assert holdout is not None and approval is not None
    last_recorded = prereg.frozen_at
    for generation, row in enumerate(rows, start=1):
        action_at, recorded_at = as_utc(row.action_at), as_utc(row.recorded_at)
        _must(
            type(row.generation) is int
            and row.generation == generation
            and row.bundle_sha256 == bundle_sha256
            and row.recorded_by_db_role == _DB_ROLE
            and last_recorded <= action_at <= recorded_at <= observed_at
            and (row.holdout is not None) == (generation == 2)
            and (row.approval is not None) == (generation == 4),
            "lifecycle generation, evidence placement or physical chronology is inconsistent",
        )
        last_recorded = recorded_at

    def verify(raw: bytes, digest: str, purpose: ReceiptPurpose) -> VerifiedReceipt:
        return verify_receipt(
            raw, expected_sha256=digest, purpose=purpose, trust=trust, at=observed_at
        )

    prereg_receipt = verify(
        evidence.preregistration_receipt, prereg.owner_receipt_sha256, ReceiptPurpose.PREREGISTER
    )
    _preregister(prereg_receipt, manifest, prereg)
    registered = register_candidate(manifest, prereg, _command(register, 0))
    _matches(registered, register)
    _holdout_commitment(
        snapshot=snapshot,
        split=frozen_split,
        register=register,
        validation=validation,
        decision=holdout,
    )
    holdout_receipt = verify(
        evidence.holdout_review_receipt,
        holdout.review_receipt_sha256,
        ReceiptPurpose.HOLDOUT_REVIEW,
    )
    holdout_review = _review(holdout_receipt, ReviewKind.HOLDOUT)
    _summary(evidence.holdout_summary, holdout.report_sha256)
    _must(
        holdout_receipt.statement["access_id"] == str(holdout.access_id)
        and holdout_receipt.statement["holdout_cohort_sha256"] == holdout.cohort_sha256
        and holdout_review.report_sha256 == holdout.report_sha256
        and as_utc(snapshot.holdout.reserved_at)
        <= holdout_review.created_at
        <= holdout_review.reviewed_at
        <= as_utc(snapshot.holdout.result_recorded_at),
        "authenticated holdout review does not name this committed cohort and time",
    )
    validated = validate_candidate(registered.state, holdout_review, _command(validation, 1))
    _matches(validated, validation)
    shadowed = admit_shadow(validated.state, _command(shadow, 2))
    _matches(shadowed, shadow)
    prospective_receipt = verify(
        evidence.prospective_review_receipt,
        approval.prospective_receipt_sha256,
        ReceiptPurpose.PROSPECTIVE_REVIEW,
    )
    prospective_review = _review(prospective_receipt, ReviewKind.PROSPECTIVE)
    _summary(evidence.prospective_summary, prospective_review.report_sha256)
    content = evidence.prospective
    report = ProspectiveReport(
        review=prospective_review,
        shadow_ledger_sha256=content.shadow_ledger_sha256,
        first_origin=content.first_origin,
        last_matured_origin=content.last_matured_origin,
        eligible_sessions=content.eligible_sessions,
        eligible_origins=content.eligible_origins,
        matured=content.matured,
        nonoverlapping_matured=content.nonoverlapping_matured,
    )
    _must(
        _mature_at(report.last_matured_origin, frozen_split) <= prospective_review.created_at,
        "prospective final origin has not reached frozen maturity tolerance",
    )
    _must(
        report.sha256 == approval.prospective_sha256
        and report.shadow_ledger_sha256 == approval.shadow_ledger_sha256
        and type(approval.eligible_sessions) is int
        and report.eligible_sessions == approval.eligible_sessions
        and type(approval.nonoverlapping_matured) is int
        and report.nonoverlapping_matured == approval.nonoverlapping_matured
        and as_utc(shadow.recorded_at) <= report.first_origin,
        "reviewed prospective projection disagrees with committed shadow evidence",
    )
    owner_receipt = verify(
        evidence.owner_approval_receipt, approval.owner_receipt_sha256, ReceiptPurpose.APPROVE
    )
    owner = OwnerApproval(
        owner=owner_receipt.actor,
        bundle_sha256=cast(str, owner_receipt.statement["bundle_sha256"]),
        prospective_sha256=cast(str, owner_receipt.statement["prospective_sha256"]),
        receipt_sha256=owner_receipt.receipt_sha256,
        at=owner_receipt.signed_at,
    )
    approved = approve_candidate(shadowed.state, report, owner, _command(approve, 3))
    _matches(approved, approve)
    _must(
        approved.state.stage is Stage.APPROVED and approved.state.sha256 == approved_head_sha256,
        "replayed approval does not match the exact protected head",
    )
    return approved.state
