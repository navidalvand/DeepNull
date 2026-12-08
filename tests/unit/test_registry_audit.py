"""Stub only the PostgreSQL boundary; receipts/store/split replay use real synthetic bytes."""

from collections.abc import Iterator
from dataclasses import asdict, dataclass, replace
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import Engine, create_engine
from test_registry_rehydrate import _hash
from test_registry_rehydrate import case as case
from test_registry_rehydrate import signers as signers
from test_registry_sidecars import _PrivateFiles
from test_registry_sidecars import evidence_store as evidence_store
from test_registry_trust_config import _doc, _key_rows

from deepnull.models.registry_policy import Scope, Track
from deepnull.operations import registry_audit
from deepnull.operations.registry_audit import (
    RegistryAuditInputs,
    RegistryAuditRefused,
    RegistryAuditResult,
    audit_registry_rollback,
)
from deepnull.operations.registry_sidecars import RegistrySidecarAudit, RegistrySidecarsRefused
from deepnull.operations.registry_snapshot import RegistrySnapshotRefused
from deepnull.operations.rollback_preflight import (
    PreflightStatus,
    RollbackPreflight,
    RollbackPreflightError,
)

_OTHER = "a" * 64


@dataclass(frozen=True, slots=True)
class _Context:
    store: _PrivateFiles
    engine: Engine
    preflight: RollbackPreflight
    inputs: RegistryAuditInputs

    def audit(
        self,
        *,
        scope: Scope | None = None,
        bundle: str | None = None,
        generation: int | None = None,
        inputs: RegistryAuditInputs | None = None,
    ) -> RegistryAuditResult:
        return audit_registry_rollback(
            self.engine,
            scope=self.preflight.scope if scope is None else scope,
            previous_bundle_sha256=self.preflight.requested_bundle_sha256
            if bundle is None
            else bundle,
            expected_generation=self.store.snapshot.pointer_generation
            if generation is None
            else generation,
            inputs=self.inputs if inputs is None else inputs,
        )


@pytest.fixture
def context(evidence_store: _PrivateFiles, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Context]:
    root, snapshot, case = evidence_store.root, evidence_store.snapshot, evidence_store.case
    public_trust = _doc(_key_rows(case.trust))
    inputs = RegistryAuditInputs(
        evidence_root=root,
        public_trust_bytes=public_trust,
        expected_trust_sha256=_hash(public_trust),
        frozen_split_bytes=case.split.manifest_bytes(),
        preregistration_receipt_sha256=case.final.preregistration.owner_receipt_sha256,
        prospective=case.evidence.prospective,
    )
    preflight = RollbackPreflight(
        status="BLOCKED_EVIDENCE",
        scope=snapshot.scope,
        actor="postgres:deepnull_migrate",
        observed_at=snapshot.observed_at - timedelta(microseconds=1),
        generation=snapshot.pointer_generation,
        requested_bundle_sha256=snapshot.catalog.manifest.sha256,
        previous_bundle_sha256=snapshot.catalog.manifest.sha256,
        pointer_sha256=snapshot.pointer_sha256,
        approved_head_sha256=snapshot.approved_head_sha256,
        approved_at=snapshot.events[-1].action_at,
    )
    # No actual database in this unit layer; guard against accidental dialing.
    engine = create_engine(
        "postgresql+psycopg://deepnull_migrate@127.0.0.1:1/deepnull_collectcheck_mock_only"
    )
    monkeypatch.setattr(engine, "connect", lambda: pytest.fail("unit must not connect"))
    monkeypatch.setattr(registry_audit, "inspect_registry_rollback", lambda *_a, **_kw: preflight)
    monkeypatch.setattr(registry_audit, "read_registry_snapshot", lambda *_a, **_kw: snapshot)
    try:
        yield _Context(evidence_store, engine, preflight, inputs)
    finally:
        engine.dispose()


def test_offline_entry_point_real_signatures_store_and_split_with_exact_database_fences(
    context: _Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    preflight, snapshot = context.preflight, context.store.snapshot

    def assert_preflight(engine: Engine, **kwargs: object) -> RollbackPreflight:
        calls.append("preflight")
        assert engine is context.engine
        assert kwargs == {
            "scope": snapshot.scope,
            "previous_bundle_sha256": snapshot.catalog.manifest.sha256,
            "expected_generation": snapshot.pointer_generation,
        }
        return preflight

    def assert_snapshot(engine: Engine, **kwargs: object):
        calls.append("read exact snapshot")
        assert engine is context.engine
        assert kwargs == {
            "scope": snapshot.scope,
            "previous_bundle_sha256": snapshot.catalog.manifest.sha256,
            "expected_pointer_generation": snapshot.pointer_generation,
            "expected_pointer_sha256": snapshot.pointer_sha256,
            "expected_approved_head_sha256": snapshot.approved_head_sha256,
        }
        return snapshot

    monkeypatch.setattr(registry_audit, "inspect_registry_rollback", assert_preflight)
    monkeypatch.setattr(registry_audit, "read_registry_snapshot", assert_snapshot)
    result = context.audit()
    assert calls == ["preflight", "read exact snapshot"]
    assert result.status == "REPLAY_VERIFIED_OFFLINE" and not result.changed
    assert result.preflight_status == "BLOCKED_EVIDENCE"
    assert result.observed_at == snapshot.observed_at
    assert result.requested_bundle_sha256 == snapshot.catalog.manifest.sha256
    assert result.pointer_sha256 == snapshot.pointer_sha256
    assert result.replayed_head_sha256 == snapshot.approved_head_sha256
    assert result.frozen_split_sha256 == snapshot.catalog.split_sha256
    assert result.scope == snapshot.scope
    assert set(result.blockers) == {
        "UNVERIFIED_HOLDOUT_UNLOCK_AUTHORIZATION",
        "UNVERIFIED_ACCEPTANCE_POLICY_BODY",
        "UNVERIFIED_WHOLE_BUNDLE_ARTIFACTS",
        "NO_FRESH_VERIFIED_BUNDLE_HEALTH",
        "NO_CURRENT_POINTER_MUTATION_FENCE",
    }
    assert set(asdict(result)) == {
        "scope",
        "status",
        "preflight_status",
        "observed_at",
        "requested_bundle_sha256",
        "pointer_generation",
        "pointer_sha256",
        "replayed_head_sha256",
        "frozen_split_sha256",
        "blockers",
        "changed",
    }
    for private in (
        context.inputs.evidence_root.name,
        "synthetic.owner",
        "synthetic.owner-preregistration",
    ):
        assert private not in repr(result)
        assert private not in repr(context.inputs)


@pytest.mark.parametrize(
    "status",
    [
        "NO_SCOPE",
        "EMPTY_POINTER",
        "GENERATION_MISMATCH",
        "POINTER_NOT_PAUSED",
        "NO_PREVIOUS_BUNDLE",
        "PREVIOUS_BUNDLE_MISMATCH",
        "PRIOR_NOT_APPROVED",
    ],
)
def test_ineligible_preflight_never_loads_snapshot_trust_split_or_private_files(
    context: _Context, monkeypatch: pytest.MonkeyPatch, status: PreflightStatus
) -> None:
    refused = lambda *_a, **_kw: pytest.fail("later stage was touched on ineligible preflight")  # noqa: E731
    monkeypatch.setattr(
        registry_audit,
        "inspect_registry_rollback",
        lambda *_a, **_kw: replace(context.preflight, status=status),
    )
    for stage in (
        "read_registry_snapshot",
        "parse_registry_trust_config",
        "parse_frozen_split_commitment",
        "audit_registry_sidecars",
    ):
        monkeypatch.setattr(registry_audit, stage, refused)
    result = context.audit()
    assert result.status == "PREFLIGHT_BLOCKED" and not result.changed
    assert result.preflight_status == status
    assert result.replayed_head_sha256 is None and result.frozen_split_sha256 is None


@pytest.mark.parametrize(
    "stage", ["physically wrong role", "preflight-lookup", "snapshot-lookup", "sidecar-replay"]
)
def test_lower_level_errors_are_fixed_and_sanitized(
    context: _Context, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    if stage == "physically wrong role":
        from deepnull.operations.rollback_preflight import inspect_registry_rollback

        monkeypatch.setattr(registry_audit, "inspect_registry_rollback", inspect_registry_rollback)
        monkeypatch.setattr(context.engine, "url", context.engine.url.set(username="deepnull_api"))
        diagnostic = "authentic protected registry preflight"
    else:
        if stage == "preflight-lookup":
            target = "inspect_registry_rollback"
            problem = RollbackPreflightError("synthetic path and SQL credentials marker")
            diagnostic = "authentic protected registry preflight"
        elif stage == "snapshot-lookup":
            target = "read_registry_snapshot"
            problem = RegistrySnapshotRefused("synthetic path and SQL credentials marker")
            diagnostic = "protected pointer or lifecycle snapshot"
        else:
            target = "audit_registry_sidecars"
            problem = RegistrySidecarsRefused("synthetic path and SQL credentials marker")
            diagnostic = "original signed sidecars"

        def fail(*_: object, **_kwargs: object) -> None:
            raise problem

        monkeypatch.setattr(registry_audit, target, fail)
    with pytest.raises(RegistryAuditRefused, match=diagnostic) as result:
        context.audit()
    assert "credentials marker" not in str(result.value)
    assert result.value.__cause__ is None and result.value.__suppress_context__


@pytest.mark.parametrize(
    "what",
    [
        "role",
        "scope",
        "bundle",
        "missing-head",
        "wrong-generation",
        "wrong-prior",
        "missing-pointer",
    ],
)
def test_preflight_context_cannot_be_substituted_after_authentication(
    context: _Context, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    preflight = context.preflight
    match what:
        case "role":
            preflight = replace(preflight, actor="postgres:deepnull_api")
        case "scope":
            preflight = replace(preflight, scope=replace(preflight.scope, track=Track.AUGMENTED))
        case "bundle":
            preflight = replace(preflight, requested_bundle_sha256=_OTHER)
        case "missing-head":
            preflight = replace(preflight, approved_head_sha256=None)
        case "wrong-generation":
            preflight = replace(preflight, generation=999)
        case "wrong-prior":
            preflight = replace(preflight, previous_bundle_sha256=_OTHER)
        case "missing-pointer":
            preflight = replace(preflight, pointer_sha256=None)
    monkeypatch.setattr(registry_audit, "inspect_registry_rollback", lambda *_a, **_kw: preflight)
    monkeypatch.setattr(
        registry_audit,
        "read_registry_snapshot",
        lambda *_a, **_kw: pytest.fail("mismatch loaded snapshot"),
    )
    with pytest.raises(RegistryAuditRefused):
        context.audit()


@pytest.mark.parametrize(
    "what", ["role", "scope", "bundle", "head", "generation", "pointer", "earlier"]
)
def test_reconfirmed_snapshot_must_match_exact_pointer_and_head_before_sidecars(
    context: _Context, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    snapshot = context.store.snapshot
    match what:
        case "role":
            snapshot = replace(snapshot, actor="postgres:deepnull_api")
        case "scope":
            snapshot = replace(snapshot, scope=replace(snapshot.scope, track=Track.AUGMENTED))
        case "bundle":
            snapshot = replace(
                snapshot,
                catalog=replace(
                    snapshot.catalog,
                    manifest=replace(snapshot.catalog.manifest, model_sha256=_OTHER),
                ),
            )
        case "head":
            snapshot = replace(snapshot, approved_head_sha256=_OTHER)
        case "generation":
            snapshot = replace(snapshot, pointer_generation=999)
        case "pointer":
            snapshot = replace(snapshot, pointer_sha256=_OTHER)
        case "earlier":
            snapshot = replace(
                snapshot, observed_at=context.preflight.observed_at - timedelta(microseconds=1)
            )
    monkeypatch.setattr(registry_audit, "read_registry_snapshot", lambda *_a, **_kw: snapshot)
    monkeypatch.setattr(
        registry_audit,
        "audit_registry_sidecars",
        lambda *_a, **_kw: pytest.fail("pin mismatch opened evidence"),
    )
    with pytest.raises(RegistryAuditRefused, match="snapshot does not match"):
        context.audit()


@pytest.mark.parametrize(
    "what", ["trust", "split", "bundle-input", "role-pin", "root", "generation"]
)
def test_invalid_trust_split_or_input_fails_without_reading_private_objects(
    context: _Context, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    proof = context.inputs
    bundle = generation = None
    if what == "trust":
        proof = replace(proof, expected_trust_sha256=_OTHER)
    elif what == "split":
        proof = replace(
            proof, frozen_split_bytes=proof.frozen_split_bytes.replace(b"AUTHENTIC", b"FIXTURE", 1)
        )
    elif what == "bundle-input":
        bundle = "bundle is not a digest"
    elif what == "role-pin":
        proof = replace(proof, preregistration_receipt_sha256="unknown-role")
    elif what == "root":
        proof = replace(proof, evidence_root=Path("inferred-relative-root"))
    else:
        generation = True
    monkeypatch.setattr(
        registry_audit,
        "audit_registry_sidecars",
        lambda *_a, **_kw: pytest.fail("bad pin opened evidence"),
    )
    with pytest.raises(RegistryAuditRefused, match=r"(exact scope|split bytes did not verify)"):
        context.audit(inputs=proof, bundle=bundle, generation=generation)


def test_wrong_prospective_projection_or_report_corruption_does_not_replay(
    context: _Context,
) -> None:
    wrong = replace(context.inputs.prospective, matured=context.inputs.prospective.matured + 1)
    with pytest.raises(RegistryAuditRefused, match="signed sidecars"):
        context.audit(inputs=replace(context.inputs, prospective=wrong))
    target = (
        context.inputs.evidence_root
        / "summaries"
        / _hash(context.store.case.evidence.prospective_summary)
    )
    target.chmod(0o600)
    target.write_bytes(b"not a matching prospective summary")
    target.chmod(0o400)
    with pytest.raises(RegistryAuditRefused, match="signed sidecars"):
        context.audit()


def test_offline_replay_target_must_match_postverification(
    context: _Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshot = context.store.snapshot
    result = RegistrySidecarAudit(
        scope=snapshot.scope,
        bundle_sha256=snapshot.catalog.manifest.sha256,
        replayed_head_sha256=_OTHER,
        pointer_sha256=snapshot.pointer_sha256,
        pointer_generation=snapshot.pointer_generation,
    )
    monkeypatch.setattr(registry_audit, "audit_registry_sidecars", lambda *_a, **_kw: result)
    with pytest.raises(RegistryAuditRefused, match="replay did not match"):
        context.audit()
