"""Join authenticated private DB commitments to original offline evidence bytes.

This is not a loader for trust, frozen split metadata or provider truth. The
caller authenticates those inputs, the snapshot and the private root. No held
outcomes are opened or final evaluation repeated. Signatures verify statements,
not their truth; a successful replay is a non-authorizing offline audit only.
"""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, cast

from deepnull.domain.observations import DataOrigin
from deepnull.models.registry_policy import (
    Preregistration,
    ProspectiveReport,
    ReviewKind,
    Scope,
    Stage,
)
from deepnull.operations.registry_rehydrate import (
    LifecycleEvidence,
    LifecycleSnapshot,
    ProspectiveContent,
    _review,
    rehydrate_approved,
)
from deepnull.operations.registry_snapshot import RegistrySnapshot
from deepnull.operations.signed_receipts import ReceiptPurpose, ReceiptTrust, verify_receipt
from deepnull.storage.registry_evidence import RegistryEvidenceRole, read_registry_evidence
from deepnull.training.frozen_split_commitment import (
    FrozenSplitCommitment,
    OfflineSplitEvidence,
    offline_split_sha256,
)
from deepnull.training.splits import FrozenSplits

_SHA = re.compile(r"[a-f0-9]{64}")
type Blocker = Literal[
    "UNVERIFIED_HOLDOUT_UNLOCK_AUTHORIZATION",
    "UNVERIFIED_ACCEPTANCE_POLICY_BODY",
    "UNVERIFIED_WHOLE_BUNDLE_ARTIFACTS",
    "NO_FRESH_VERIFIED_BUNDLE_HEALTH",
    "NO_CURRENT_POINTER_MUTATION_FENCE",
]
_BLOCKERS: Final[tuple[Blocker, ...]] = (
    "UNVERIFIED_HOLDOUT_UNLOCK_AUTHORIZATION",
    "UNVERIFIED_ACCEPTANCE_POLICY_BODY",
    "UNVERIFIED_WHOLE_BUNDLE_ARTIFACTS",
    "NO_FRESH_VERIFIED_BUNDLE_HEALTH",
    "NO_CURRENT_POINTER_MUTATION_FENCE",
)


class RegistrySidecarsRefused(ValueError):
    """Fixed offline audit error; never discloses paths or raw evidence."""


@dataclass(frozen=True, slots=True, kw_only=True)
class RegistrySidecarAudit:
    scope: Scope
    bundle_sha256: str
    replayed_head_sha256: str
    pointer_sha256: str
    pointer_generation: int
    status: Literal["REPLAY_VERIFIED_OFFLINE"] = "REPLAY_VERIFIED_OFFLINE"
    changed: Literal[False] = False
    blockers: tuple[Blocker, ...] = _BLOCKERS


def _must(check: bool, diagnostic: str) -> None:
    if not check:
        raise RegistrySidecarsRefused(diagnostic)


def _audit_inputs(
    snapshot: RegistrySnapshot,
    frozen_split: OfflineSplitEvidence,
    preregistration_receipt_sha256: str,
) -> None:
    catalog = snapshot.catalog
    manifest = catalog.manifest
    _must(
        snapshot.actor == "postgres:deepnull_migrate"
        and snapshot.changed is False
        and type(snapshot.pointer_generation) is int
        and 1 <= snapshot.pointer_generation < (1 << 63)
        and _SHA.fullmatch(snapshot.pointer_sha256) is not None
        and _SHA.fullmatch(snapshot.approved_head_sha256) is not None
        and _SHA.fullmatch(preregistration_receipt_sha256) is not None
        and snapshot.scope == manifest.scope
        and manifest.origin is DataOrigin.OBSERVED
        and not manifest.research_only
        and type(snapshot.events) is tuple
        and len(snapshot.events) == 4
        and snapshot.events[-1].stage is Stage.APPROVED
        and snapshot.events[-1].state_sha256 == snapshot.approved_head_sha256
        and all(row.bundle_sha256 == manifest.sha256 for row in snapshot.events),
        "offline audit requires an exact protected authentic approval snapshot",
    )
    _must(
        frozen_split.data_mode == "AUTHENTIC"
        and offline_split_sha256(frozen_split)
        == catalog.split_sha256
        == snapshot.holdout.split_sha256
        and frozen_split.dataset_sha256 == manifest.data_sha256 == snapshot.holdout.dataset_sha256
        and snapshot.holdout.comparison_sha256 == manifest.sha256
        and snapshot.holdout.preregistration_sha256 == manifest.preregistration_sha256,
        "frozen metadata does not match the protected authentic split and bundle",
    )


def audit_registry_sidecars(
    root: Path,
    *,
    snapshot: RegistrySnapshot,
    preregistration_receipt_sha256: str,
    frozen_split: OfflineSplitEvidence,
    prospective: ProspectiveContent,
    trust: ReceiptTrust,
) -> RegistrySidecarAudit:
    """Audit the exact approved head offline; return no candidate or activation authority.

    The original preregistration object address is absent from the SQL catalog
    and supplied out of band. Its bytes, signer, claims and digest must all
    match the independently pinned preregistration. The typed prospective
    metadata is not accepted unless covered by the signed review projection
    and protected APPROVE commitments. No unlock receipt type exists here.
    """
    if (
        not isinstance(snapshot, RegistrySnapshot)
        or not isinstance(trust, ReceiptTrust)
        or not isinstance(frozen_split, (FrozenSplits, FrozenSplitCommitment))
        or not isinstance(prospective, ProspectiveContent)
    ):
        raise RegistrySidecarsRefused(
            "protected snapshot, metadata and offline enrollment are required"
        )
    try:
        return _audit(
            root, snapshot, preregistration_receipt_sha256, frozen_split, prospective, trust
        )
    except RegistrySidecarsRefused:
        raise
    except (ValueError, TypeError, OverflowError):
        raise RegistrySidecarsRefused(
            "bounded original sidecars failed offline verification"
        ) from None


def _audit(
    root: Path,
    snapshot: RegistrySnapshot,
    preregistration_receipt_sha256: str,
    frozen_split: OfflineSplitEvidence,
    prospective: ProspectiveContent,
    trust: ReceiptTrust,
) -> RegistrySidecarAudit:
    _audit_inputs(snapshot, frozen_split, preregistration_receipt_sha256)
    _, validation, _, approved = snapshot.events
    holdout = validation.holdout
    approval = approved.approval
    if holdout is None or approval is None:
        raise RegistrySidecarsRefused("protected review or owner commitment is missing")
    catalog = snapshot.catalog
    manifest = catalog.manifest
    _must(
        snapshot.holdout.access_id == holdout.access_id
        and snapshot.holdout.result_report_sha256 == holdout.report_sha256
        and snapshot.holdout.result_review_receipt_sha256 == holdout.review_receipt_sha256,
        "protected holdout references do not agree",
    )

    def receipt(digest: str) -> bytes:
        return read_registry_evidence(
            root, role=RegistryEvidenceRole.RECEIPT, expected_sha256=digest
        )

    def summary(digest: str) -> bytes:
        return read_registry_evidence(
            root, role=RegistryEvidenceRole.EVALUATION_SUMMARY, expected_sha256=digest
        )

    prereg_raw = receipt(preregistration_receipt_sha256)
    prereg_signed = verify_receipt(
        prereg_raw,
        expected_sha256=preregistration_receipt_sha256,
        purpose=ReceiptPurpose.PREREGISTER,
        trust=trust,
        at=snapshot.observed_at,
    )
    fields = prereg_signed.statement
    preregistration = Preregistration(
        frozen_at=prereg_signed.signed_at,
        owner=prereg_signed.actor,
        owner_receipt_sha256=prereg_signed.receipt_sha256,
        acceptance_sha256=cast(str, fields["acceptance_sha256"]),
        split_sha256=cast(str, fields["split_sha256"]),
        min_eligible_sessions=cast(int, fields["min_eligible_sessions"]),
        min_nonoverlapping_matured=cast(int, fields["min_nonoverlapping_matured"]),
    )
    # The catalog has no original receipt/address or acceptance text. Only a
    # verified receipt that reproduces its exact semantic hash is accepted.
    _must(
        preregistration.sha256 == manifest.preregistration_sha256
        and preregistration.owner.subject == catalog.preregistered_owner
        and preregistration.frozen_at == catalog.preregistered_at
        and preregistration.split_sha256 == catalog.split_sha256
        and preregistration.min_eligible_sessions == catalog.min_eligible_sessions
        and preregistration.min_nonoverlapping_matured == catalog.min_nonoverlapping_matured
        and (fields["asset_id"], fields["horizon_minutes"], fields["grid_minutes"], fields["track"])
        == snapshot.scope.key
        and fields["dataset_sha256"] == manifest.data_sha256,
        "original signed preregistration does not match protected catalog commitments",
    )
    prospective_raw = receipt(approval.prospective_receipt_sha256)
    verified = verify_receipt(
        prospective_raw,
        expected_sha256=approval.prospective_receipt_sha256,
        purpose=ReceiptPurpose.PROSPECTIVE_REVIEW,
        trust=trust,
        at=snapshot.observed_at,
    )
    review = _review(verified, ReviewKind.PROSPECTIVE)
    projection = ProspectiveReport(
        review=review,
        shadow_ledger_sha256=prospective.shadow_ledger_sha256,
        first_origin=prospective.first_origin,
        last_matured_origin=prospective.last_matured_origin,
        eligible_sessions=prospective.eligible_sessions,
        eligible_origins=prospective.eligible_origins,
        matured=prospective.matured,
        nonoverlapping_matured=prospective.nonoverlapping_matured,
    )
    # There is no prospective report SHA column. Authorize the exact lookup
    # from independently signed content only AFTER it agrees with the DB's
    # prospective commitment and exact typed summary decision projection.
    _must(
        review.bundle_sha256 == manifest.sha256
        and review.reviewer.subject not in (catalog.submitting_actor, catalog.preregistered_owner)
        and review.passed
        and review.input_sha256 == projection.projection_sha256
        and projection.sha256 == approval.prospective_sha256
        and projection.shadow_ledger_sha256 == approval.shadow_ledger_sha256
        and projection.eligible_sessions == approval.eligible_sessions
        and projection.nonoverlapping_matured == approval.nonoverlapping_matured,
        "signed prospective projection does not authorize this report reference",
    )
    holdout_raw = receipt(holdout.review_receipt_sha256)
    locked = verify_receipt(
        holdout_raw,
        expected_sha256=holdout.review_receipt_sha256,
        purpose=ReceiptPurpose.HOLDOUT_REVIEW,
        trust=trust,
        at=snapshot.observed_at,
    )
    holdout_review = _review(locked, ReviewKind.HOLDOUT)
    _must(
        holdout_review.reviewer == validation.actor
        and holdout_review.reviewer.subject
        not in (catalog.submitting_actor, catalog.preregistered_owner)
        and holdout_review.passed
        and holdout_review.bundle_sha256 == manifest.sha256
        and holdout_review.input_sha256 == manifest.holdout_input_sha256
        and holdout_review.report_sha256 == holdout.report_sha256
        and locked.statement["access_id"] == str(holdout.access_id)
        and locked.statement["holdout_cohort_sha256"] == holdout.cohort_sha256
        and snapshot.holdout.reserved_at
        <= holdout_review.created_at
        <= holdout_review.reviewed_at
        <= snapshot.holdout.result_recorded_at
        <= validation.action_at,
        "signed locked review does not authorize this report reference",
    )
    owner_raw = receipt(approval.owner_receipt_sha256)
    owner = verify_receipt(
        owner_raw,
        expected_sha256=approval.owner_receipt_sha256,
        purpose=ReceiptPurpose.APPROVE,
        trust=trust,
        at=snapshot.observed_at,
    )
    _must(
        owner.actor == preregistration.owner == approved.actor
        and owner.statement["bundle_sha256"] == manifest.sha256
        and owner.statement["prospective_sha256"] == projection.sha256
        and review.reviewed_at <= owner.signed_at <= approved.action_at,
        "original signed owner approval does not name this decision",
    )
    # Both summaries are only now eligible for exact object reads; one-shot
    # authorization remains absent and no outcomes can be opened by this port.
    evidence = LifecycleEvidence(
        preregistration_receipt=prereg_raw,
        holdout_review_receipt=holdout_raw,
        prospective_review_receipt=prospective_raw,
        owner_approval_receipt=owner_raw,
        holdout_summary=summary(holdout.report_sha256),
        prospective_summary=summary(review.report_sha256),
        prospective=prospective,
    )
    verified_state = rehydrate_approved(
        scope=snapshot.scope,
        bundle_sha256=manifest.sha256,
        approved_head_sha256=snapshot.approved_head_sha256,
        snapshot=LifecycleSnapshot(
            manifest=manifest,
            preregistration=preregistration,
            submitting_actor=catalog.submitting_actor,
            events=snapshot.events,
            holdout=snapshot.holdout,
        ),
        frozen_split=frozen_split,
        evidence=evidence,
        trust=trust,
        observed_at=snapshot.observed_at,
    )
    _must(
        verified_state.stage is Stage.APPROVED
        and verified_state.manifest == manifest
        and verified_state.preregistration == preregistration
        and verified_state.sha256 == snapshot.approved_head_sha256,
        "offline replay does not match the exact protected approval",
    )
    return RegistrySidecarAudit(
        scope=snapshot.scope,
        bundle_sha256=manifest.sha256,
        replayed_head_sha256=verified_state.sha256,
        pointer_sha256=snapshot.pointer_sha256,
        pointer_generation=snapshot.pointer_generation,
    )
