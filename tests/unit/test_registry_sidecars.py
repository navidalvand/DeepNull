"""Synthetic ephemeral signed sidecar replays; never load actual held labels or owner keys."""

import json
from dataclasses import dataclass, replace
from pathlib import Path

import pytest
from test_registry_rehydrate import _Case, _day, _hash, _receipt
from test_registry_rehydrate import case as case
from test_registry_rehydrate import signers as signers

from deepnull.domain.observations import DataOrigin
from deepnull.models.registry_policy import Stage, Track
from deepnull.operations import registry_sidecars
from deepnull.operations.registry_rehydrate import ProspectiveContent
from deepnull.operations.registry_sidecars import (
    RegistrySidecarAudit,
    RegistrySidecarsRefused,
    audit_registry_sidecars,
)
from deepnull.operations.registry_snapshot import CatalogCommitments, RegistrySnapshot
from deepnull.operations.signed_receipts import ReceiptPurpose, ReceiptTrust
from deepnull.storage.registry_evidence import RegistryEvidenceRole, read_registry_evidence
from deepnull.training.splits import FrozenSplits


def _put(root: Path, role: RegistryEvidenceRole, raw: bytes) -> str:
    digest = _hash(raw)
    path = root / role.value / digest
    path.write_bytes(raw)
    path.chmod(0o400)
    return digest


@dataclass(frozen=True, slots=True)
class _PrivateFiles:
    root: Path
    snapshot: RegistrySnapshot
    case: _Case

    def audit(
        self,
        *,
        snapshot: RegistrySnapshot | None = None,
        preregistration_ref: str | None = None,
        frozen_split: FrozenSplits | None = None,
        prospective: ProspectiveContent | None = None,
        trust: ReceiptTrust | None = None,
    ) -> RegistrySidecarAudit:
        return audit_registry_sidecars(
            self.root,
            snapshot=self.snapshot if snapshot is None else snapshot,
            preregistration_receipt_sha256=self.case.final.preregistration.owner_receipt_sha256
            if preregistration_ref is None
            else preregistration_ref,
            frozen_split=self.case.split if frozen_split is None else frozen_split,
            prospective=self.case.evidence.prospective if prospective is None else prospective,
            trust=self.case.trust if trust is None else trust,
        )


@pytest.fixture
def evidence_store(tmp_path: Path, case: _Case) -> _PrivateFiles:
    root = tmp_path / "trusted-synthetic-objects"
    root.mkdir(mode=0o700)
    for role in RegistryEvidenceRole:
        (root / role.value).mkdir(mode=0o700)
    for receipt in (
        case.evidence.preregistration_receipt,
        case.evidence.holdout_review_receipt,
        case.evidence.prospective_review_receipt,
        case.evidence.owner_approval_receipt,
    ):
        _put(root, RegistryEvidenceRole.RECEIPT, receipt)
    for report in (case.evidence.holdout_summary, case.evidence.prospective_summary):
        _put(root, RegistryEvidenceRole.EVALUATION_SUMMARY, report)
    prereg = case.final.preregistration
    register, validate, shadow, approve = case.snapshot.events
    return _PrivateFiles(
        root,
        RegistrySnapshot(
            scope=case.scope,
            actor="postgres:deepnull_migrate",
            observed_at=_day(100),
            pointer_generation=15,
            pointer_sha256=_hash(b"synthetic paused pointer snapshot"),
            approved_head_sha256=case.final.sha256,
            catalog=CatalogCommitments(
                manifest=case.final.manifest,
                submitting_actor=case.final.submitted_by.subject,
                preregistered_owner=prereg.owner.subject,
                preregistered_at=prereg.frozen_at,
                split_sha256=prereg.split_sha256,
                min_eligible_sessions=prereg.min_eligible_sessions,
                min_nonoverlapping_matured=prereg.min_nonoverlapping_matured,
            ),
            events=(register, validate, shadow, approve),
            holdout=case.snapshot.holdout,
            holdout_unlock_authorization_sha256="c" * 64,  # commitment only: no such file exists
        ),
        case,
    )


def test_exact_private_store_and_real_ed25519_replay_only(
    evidence_store: _PrivateFiles, monkeypatch: pytest.MonkeyPatch
) -> None:
    accesses: list[tuple[RegistryEvidenceRole, str]] = []

    def track(root: Path, *, role: RegistryEvidenceRole, expected_sha256: str) -> bytes:
        assert root == evidence_store.root
        accesses.append((role, expected_sha256))
        return read_registry_evidence(root, role=role, expected_sha256=expected_sha256)

    monkeypatch.setattr(registry_sidecars, "read_registry_evidence", track)
    before = {path.relative_to(evidence_store.root) for path in evidence_store.root.rglob("*")}
    audit = evidence_store.audit()
    snapshot, case = evidence_store.snapshot, evidence_store.case
    assert audit.replayed_head_sha256 == snapshot.approved_head_sha256 == case.final.sha256
    assert audit.bundle_sha256 == case.final.manifest.sha256
    assert audit.pointer_sha256 == snapshot.pointer_sha256
    assert audit.pointer_generation == snapshot.pointer_generation
    assert audit.status == "REPLAY_VERIFIED_OFFLINE" and not audit.changed
    assert set(audit.blockers) == {
        "UNVERIFIED_HOLDOUT_UNLOCK_AUTHORIZATION",
        "UNVERIFIED_ACCEPTANCE_POLICY_BODY",
        "UNVERIFIED_WHOLE_BUNDLE_ARTIFACTS",
        "NO_FRESH_VERIFIED_BUNDLE_HEALTH",
        "NO_CURRENT_POINTER_MUTATION_FENCE",
    }
    assert not hasattr(audit, "candidate")
    assert accesses == [
        (RegistryEvidenceRole.RECEIPT, _hash(case.evidence.preregistration_receipt)),
        (RegistryEvidenceRole.RECEIPT, _hash(case.evidence.prospective_review_receipt)),
        (RegistryEvidenceRole.RECEIPT, _hash(case.evidence.holdout_review_receipt)),
        (RegistryEvidenceRole.RECEIPT, _hash(case.evidence.owner_approval_receipt)),
        (RegistryEvidenceRole.EVALUATION_SUMMARY, _hash(case.evidence.holdout_summary)),
        (RegistryEvidenceRole.EVALUATION_SUMMARY, _hash(case.evidence.prospective_summary)),
    ]
    assert snapshot.holdout_unlock_authorization_sha256 not in {digest for _, digest in accesses}
    assert {
        path.relative_to(evidence_store.root) for path in evidence_store.root.rglob("*")
    } == before


@pytest.mark.parametrize(
    "modified", ["actor", "scope", "fixture", "head", "retired", "split", "report"]
)
def test_no_object_reads_when_protected_context_disagrees(
    evidence_store: _PrivateFiles, modified: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        registry_sidecars, "read_registry_evidence", lambda *a, **k: pytest.fail("unexpected read")
    )
    snapshot = evidence_store.snapshot
    split = evidence_store.case.split
    manifest = snapshot.catalog.manifest
    register, validate, shadow, approve = snapshot.events
    match modified:
        case "actor":
            snapshot = replace(snapshot, actor="postgres:deepnull_api")
        case "scope":
            snapshot = replace(snapshot, scope=replace(snapshot.scope, track=Track.AUGMENTED))
        case "fixture":
            snapshot = replace(
                snapshot,
                catalog=replace(
                    snapshot.catalog,
                    manifest=replace(manifest, origin=DataOrigin.FIXTURE, research_only=True),
                ),
            )
        case "head":
            snapshot = replace(snapshot, approved_head_sha256="a" * 64)
        case "retired":
            snapshot = replace(
                snapshot, events=(register, validate, shadow, replace(approve, stage=Stage.RETIRED))
            )
        case "split":
            split = replace(split, dataset_sha256="a" * 64)
        case "report":
            snapshot = replace(
                snapshot, holdout=replace(snapshot.holdout, result_report_sha256="a" * 64)
            )
    with pytest.raises(RegistrySidecarsRefused):
        evidence_store.audit(snapshot=snapshot, frozen_split=split)


def test_original_preregistration_must_be_exact_not_any_signed_owner_claim(
    evidence_store: _PrivateFiles, signers: tuple[Path, Path, ReceiptTrust]
) -> None:
    statement = json.loads(evidence_store.case.evidence.preregistration_receipt)["statement"]
    fields = {k: v for k, v in statement.items() if k not in {"schema", "signed_at"}}
    altered = _receipt(
        signers, ReceiptPurpose.PREREGISTER, _day(1), fields | {"acceptance_sha256": "a" * 64}
    )
    alternate_ref = _put(evidence_store.root, RegistryEvidenceRole.RECEIPT, altered)
    with pytest.raises(RegistrySidecarsRefused, match="original signed preregistration"):
        evidence_store.audit(preregistration_ref=alternate_ref)


def test_signed_but_wrong_prospective_reference_is_never_opened(
    evidence_store: _PrivateFiles,
    signers: tuple[Path, Path, ReceiptTrust],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alternative = b"synthetic unapproved but otherwise private report"
    alternative_id = _put(evidence_store.root, RegistryEvidenceRole.EVALUATION_SUMMARY, alternative)
    fields = json.loads(evidence_store.case.evidence.prospective_review_receipt)["statement"]
    claims = {k: v for k, v in fields.items() if k not in {"schema", "signed_at"}}
    unrelated = _receipt(
        signers,
        ReceiptPurpose.PROSPECTIVE_REVIEW,
        _day(43),
        claims | {"report_sha256": alternative_id},
    )
    ref = _put(evidence_store.root, RegistryEvidenceRole.RECEIPT, unrelated)
    snapshot = evidence_store.snapshot
    register, validate, shadow, approve = snapshot.events
    assert approve.approval is not None
    edited = replace(approve, approval=replace(approve.approval, prospective_receipt_sha256=ref))
    snapshot = replace(snapshot, events=(register, validate, shadow, edited))

    def forbid(*args: object, role: RegistryEvidenceRole, expected_sha256: str) -> bytes:
        assert role is RegistryEvidenceRole.RECEIPT
        assert expected_sha256 != alternative_id
        return read_registry_evidence(
            evidence_store.root, role=role, expected_sha256=expected_sha256
        )

    monkeypatch.setattr(registry_sidecars, "read_registry_evidence", forbid)
    with pytest.raises(RegistrySidecarsRefused, match="signed prospective projection"):
        evidence_store.audit(snapshot=snapshot)


def test_prospective_caller_facts_are_rejected_unless_signed_projection_matches(
    evidence_store: _PrivateFiles,
) -> None:
    content = replace(evidence_store.case.evidence.prospective, matured=216)
    with pytest.raises(RegistrySidecarsRefused, match="signed prospective projection"):
        evidence_store.audit(prospective=content)


@pytest.mark.parametrize(
    "target",
    ["prospective_summary", "owner_approval_receipt", "holdout_summary", "holdout_review_receipt"],
)
def test_changed_file_bytes_do_not_replay_and_errors_are_redacted(
    evidence_store: _PrivateFiles, target: str
) -> None:
    raw = getattr(evidence_store.case.evidence, target)
    role = (
        RegistryEvidenceRole.RECEIPT
        if target.endswith("receipt")
        else RegistryEvidenceRole.EVALUATION_SUMMARY
    )
    path = evidence_store.root / role.value / _hash(raw)
    path.chmod(0o600)
    path.write_bytes(b"synthetic secret diagnostic marker")
    path.chmod(0o400)
    with pytest.raises(RegistrySidecarsRefused, match="failed offline verification") as error:
        evidence_store.audit()
    assert str(path) not in str(error.value)
    assert "secret diagnostic marker" not in str(error.value)
    assert error.value.__cause__ is None and error.value.__suppress_context__


def test_revoked_attestation_and_dangling_report_reference_fail_closed(
    evidence_store: _PrivateFiles,
) -> None:
    owner, reviewer = evidence_store.case.trust.keys
    with pytest.raises(RegistrySidecarsRefused):
        evidence_store.audit(trust=ReceiptTrust(keys=(owner, replace(reviewer, revoked=True))))
    summary_id = _hash(evidence_store.case.evidence.prospective_summary)
    path = evidence_store.root / RegistryEvidenceRole.EVALUATION_SUMMARY.value / summary_id
    path.unlink()
    with pytest.raises(RegistrySidecarsRefused, match="failed offline verification"):
        evidence_store.audit()
    assert not path.exists()


def test_missing_validation_commitment_does_not_attempt_sidecars(
    evidence_store: _PrivateFiles, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        registry_sidecars, "read_registry_evidence", lambda *a, **k: pytest.fail("unexpected read")
    )
    snapshot = evidence_store.snapshot
    register, validate, shadow, approve = snapshot.events
    snapshot = replace(
        snapshot, events=(register, replace(validate, holdout=None), shadow, approve)
    )
    with pytest.raises(RegistrySidecarsRefused, match="protected review or owner commitment"):
        evidence_store.audit(snapshot=snapshot)


@pytest.mark.parametrize("purpose", [ReceiptPurpose.HOLDOUT_REVIEW, ReceiptPurpose.APPROVE])
def test_even_valid_signatures_for_the_wrong_locked_report_or_owner_context_are_not_read_grants(
    evidence_store: _PrivateFiles,
    signers: tuple[Path, Path, ReceiptTrust],
    purpose: ReceiptPurpose,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = evidence_store.snapshot
    register, validate, shadow, approve = snapshot.events
    if purpose is ReceiptPurpose.HOLDOUT_REVIEW:
        original = evidence_store.case.evidence.holdout_review_receipt
        fields = json.loads(original)["statement"]
        claims = {k: v for k, v in fields.items() if k not in {"schema", "signed_at"}}
        new = _receipt(signers, purpose, _day(5), claims | {"holdout_cohort_sha256": "a" * 64})
        ref = _put(evidence_store.root, RegistryEvidenceRole.RECEIPT, new)
        assert validate.holdout is not None
        validate = replace(validate, holdout=replace(validate.holdout, review_receipt_sha256=ref))
        snapshot = replace(
            snapshot, holdout=replace(snapshot.holdout, result_review_receipt_sha256=ref)
        )
    else:
        original = evidence_store.case.evidence.owner_approval_receipt
        fields = json.loads(original)["statement"]
        claims = {k: v for k, v in fields.items() if k not in {"schema", "signed_at"}}
        new = _receipt(signers, purpose, _day(44), claims | {"prospective_sha256": "a" * 64})
        ref = _put(evidence_store.root, RegistryEvidenceRole.RECEIPT, new)
        assert approve.approval is not None
        approve = replace(approve, approval=replace(approve.approval, owner_receipt_sha256=ref))
    snapshot = replace(snapshot, events=(register, validate, shadow, approve))

    def no_summary(root: Path, *, role: RegistryEvidenceRole, expected_sha256: str) -> bytes:
        assert role is RegistryEvidenceRole.RECEIPT
        return read_registry_evidence(root, role=role, expected_sha256=expected_sha256)

    monkeypatch.setattr(registry_sidecars, "read_registry_evidence", no_summary)
    with pytest.raises(
        RegistrySidecarsRefused, match=r"(signed locked review|signed owner approval)"
    ):
        evidence_store.audit(snapshot=snapshot)
