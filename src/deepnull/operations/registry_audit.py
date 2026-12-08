"""One read-only offline audit of an exact paused registry predecessor.

The caller supplies a trusted local object root, the current independent
public enrollment pin, explicit original split/preregistration evidence and
typed prospective metadata. Physically protected database reads independently
anchor the pointer, candidate and split. Nothing here opens held outcomes,
verifies current health, unlocks a holdout, activates a model or writes state.
"""

import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Final, Literal

from sqlalchemy import Engine

from deepnull.models.registry_policy import Scope
from deepnull.operations.registry_rehydrate import ProspectiveContent
from deepnull.operations.registry_sidecars import Blocker as SidecarBlocker
from deepnull.operations.registry_sidecars import RegistrySidecarsRefused, audit_registry_sidecars
from deepnull.operations.registry_snapshot import RegistrySnapshotRefused, read_registry_snapshot
from deepnull.operations.registry_trust_config import (
    RegistryTrustConfigRefused,
    parse_registry_trust_config,
)
from deepnull.operations.rollback_preflight import Blocker as PreflightBlocker
from deepnull.operations.rollback_preflight import (
    PreflightStatus,
    RollbackPreflightError,
    inspect_registry_rollback,
)
from deepnull.training.frozen_split_commitment import (
    FrozenSplitCommitmentRefused,
    parse_frozen_split_commitment,
)

_SHA = re.compile(r"[a-f0-9]{64}")
_DB_PRINCIPAL: Final = "postgres:deepnull_migrate"
_MAX_GENERATION: Final = (1 << 63) - 1


class RegistryAuditRefused(ValueError):
    """Fixed offline stage error, never a path, credential, signature or raw report."""


@dataclass(frozen=True, slots=True, kw_only=True)
class RegistryAuditInputs:
    """Explicit host-controlled inputs; no config discovery or caller-derived trust pin."""

    evidence_root: Path = field(repr=False)
    public_trust_bytes: bytes = field(repr=False)
    expected_trust_sha256: str = field(repr=False)
    frozen_split_bytes: bytes = field(repr=False)
    preregistration_receipt_sha256: str = field(repr=False)
    prospective: ProspectiveContent = field(repr=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class RegistryAuditResult:
    scope: Scope
    status: Literal["PREFLIGHT_BLOCKED", "REPLAY_VERIFIED_OFFLINE"]
    preflight_status: PreflightStatus
    observed_at: datetime  # database snapshot time, never an assertion of current health
    requested_bundle_sha256: str
    pointer_generation: int | None
    pointer_sha256: str | None
    replayed_head_sha256: str | None = None
    frozen_split_sha256: str | None = None
    blockers: tuple[PreflightBlocker | SidecarBlocker, ...] = ()
    changed: Literal[False] = False


def _digest(value: object) -> bool:
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


def audit_registry_rollback(
    engine: Engine,
    *,
    scope: Scope,
    previous_bundle_sha256: str,
    expected_generation: int,
    inputs: RegistryAuditInputs,
) -> RegistryAuditResult:
    """Reconfirm the protected predecessor and replay verified sidecars offline.

    Expected generation is the pointer generation, not a lifecycle row number.
    A mismatched stage raises a fixed-scope error. Ordinary ineligible pointer
    states are returned without reading any sidecars or parsing trust inputs.
    Optional deployment dependencies are the existing PostgreSQL migrator and
    offline OpenSSH verifier. This is not a production rollback entry point.
    """
    if (
        not isinstance(scope, Scope)
        or type(expected_generation) is not int
        or not 0 <= expected_generation <= _MAX_GENERATION
        or not _digest(previous_bundle_sha256)
        or not isinstance(inputs, RegistryAuditInputs)
        or not isinstance(inputs.evidence_root, Path)
        or not inputs.evidence_root.is_absolute()
        or not _digest(inputs.expected_trust_sha256)
        or not _digest(inputs.preregistration_receipt_sha256)
        or not isinstance(inputs.prospective, ProspectiveContent)
    ):
        raise RegistryAuditRefused(
            "exact scope, generation and trusted offline input references are required"
        )
    try:
        preflight = inspect_registry_rollback(
            engine,
            scope=scope,
            previous_bundle_sha256=previous_bundle_sha256,
            expected_generation=expected_generation,
        )
    except RollbackPreflightError:
        raise RegistryAuditRefused("authentic protected registry preflight was refused") from None
    if (
        preflight.scope != scope
        or preflight.actor != _DB_PRINCIPAL
        or preflight.requested_bundle_sha256 != previous_bundle_sha256
        or preflight.changed is not False
    ):
        raise RegistryAuditRefused("protected registry preflight did not match the requested scope")
    if preflight.status != "BLOCKED_EVIDENCE":
        return RegistryAuditResult(
            scope=scope,
            status="PREFLIGHT_BLOCKED",
            preflight_status=preflight.status,
            observed_at=preflight.observed_at,
            requested_bundle_sha256=previous_bundle_sha256,
            pointer_generation=preflight.generation,
            pointer_sha256=preflight.pointer_sha256,
            blockers=preflight.blockers,
        )
    pointer_sha = preflight.pointer_sha256
    head_sha = preflight.approved_head_sha256
    if (
        expected_generation == 0
        or preflight.generation != expected_generation
        or preflight.previous_bundle_sha256 != previous_bundle_sha256
        or pointer_sha is None
        or head_sha is None
        or not _digest(pointer_sha)
        or not _digest(head_sha)
    ):
        raise RegistryAuditRefused(
            "protected preflight lacks exact pointer and approved-head commitments"
        )
    try:
        snapshot = read_registry_snapshot(
            engine,
            scope=scope,
            previous_bundle_sha256=previous_bundle_sha256,
            expected_pointer_generation=expected_generation,
            expected_pointer_sha256=pointer_sha,
            expected_approved_head_sha256=head_sha,
        )
    except RegistrySnapshotRefused:
        raise RegistryAuditRefused(
            "exact protected pointer or lifecycle snapshot was refused"
        ) from None
    if (
        snapshot.scope != scope
        or snapshot.actor != _DB_PRINCIPAL
        or snapshot.changed is not False
        or snapshot.pointer_generation != expected_generation
        or snapshot.pointer_sha256 != pointer_sha
        or snapshot.approved_head_sha256 != head_sha
        or snapshot.catalog.manifest.sha256 != previous_bundle_sha256
        or snapshot.observed_at < preflight.observed_at
    ):
        raise RegistryAuditRefused(
            "protected snapshot does not match the pinned preflight commitments"
        )
    try:
        trust = parse_registry_trust_config(
            inputs.public_trust_bytes, expected_sha256=inputs.expected_trust_sha256
        )
        split = parse_frozen_split_commitment(
            inputs.frozen_split_bytes,
            expected_sha256=snapshot.catalog.split_sha256,
            expected_dataset_sha256=snapshot.catalog.manifest.data_sha256,
            expected_mode="AUTHENTIC",
        )
    except (FrozenSplitCommitmentRefused, RegistryTrustConfigRefused):
        raise RegistryAuditRefused(
            "protected public trust or frozen split bytes did not verify"
        ) from None
    try:
        evidence = audit_registry_sidecars(
            inputs.evidence_root,
            snapshot=snapshot,
            preregistration_receipt_sha256=inputs.preregistration_receipt_sha256,
            frozen_split=split,
            prospective=inputs.prospective,
            trust=trust,
        )
    except RegistrySidecarsRefused:
        raise RegistryAuditRefused(
            "original signed sidecars did not replay the exact approval"
        ) from None
    if (
        evidence.scope != scope
        or evidence.status != "REPLAY_VERIFIED_OFFLINE"
        or evidence.changed is not False
        or evidence.bundle_sha256 != previous_bundle_sha256
        or evidence.pointer_generation != expected_generation
        or evidence.pointer_sha256 != pointer_sha
        or evidence.replayed_head_sha256 != head_sha
    ):
        raise RegistryAuditRefused("offline replay did not match the exact protected approval")
    return RegistryAuditResult(
        scope=scope,
        status="REPLAY_VERIFIED_OFFLINE",
        preflight_status=preflight.status,
        observed_at=snapshot.observed_at,
        requested_bundle_sha256=previous_bundle_sha256,
        pointer_generation=expected_generation,
        pointer_sha256=pointer_sha,
        replayed_head_sha256=head_sha,
        frozen_split_sha256=split.verified_sha256,
        blockers=evidence.blockers,
    )
