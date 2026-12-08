"""Pure evidence manifest for an offline disposable fixture restore rehearsal.

The caller authenticates the fixed backup manifest and gathers fingerprints
from the exact artifacts used in the rehearsal. A matching declaration does
not inspect bytes, perform a backup or restore, attest retention or access,
certify RPO/RTO, or authorize any deployment action.
"""

import hashlib
import hmac
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Final, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from deepnull.clock import as_utc, utc_iso
from deepnull.domain.observations import DataOrigin

MAX_FIXTURE_DUMP_BYTES: Final = 512 * 1024 * 1024
MAX_COMPONENT_MANIFEST_BYTES: Final = 1024 * 1024
_SHA = re.compile(r"[a-f0-9]{64}")
_REVISION = re.compile(r"p[0-9]{2}_[0-9]{4}")


class EvidenceErrorCode(StrEnum):
    INVALID_IDENTITY = "INVALID_IDENTITY"
    INVALID_TIME = "INVALID_TIME"
    INVALID_COMPONENT = "INVALID_COMPONENT"
    INVALID_COMPONENT_SET = "INVALID_COMPONENT_SET"
    UNPINNED_MANIFEST = "UNPINNED_MANIFEST"
    NON_DISJOINT_RESTORE = "NON_DISJOINT_RESTORE"
    COMPONENT_MISMATCH = "COMPONENT_MISMATCH"
    ENVIRONMENT_MISMATCH = "ENVIRONMENT_MISMATCH"
    READER_EVIDENCE_MISMATCH = "READER_EVIDENCE_MISMATCH"


class FixtureBackupEvidenceError(ValueError):
    """Fixed safe diagnostic; never serialize a submitted identity or a path."""

    def __init__(self, code: EvidenceErrorCode) -> None:
        self.code = code
        super().__init__(code.value)


class BackupComponent(StrEnum):
    POSTGRES_CUSTOM_DUMP = "POSTGRES_CUSTOM_DUMP"
    ARTIFACT_MANIFEST = "ARTIFACT_MANIFEST"
    CALENDAR_MANIFEST = "CALENDAR_MANIFEST"
    CONFIG_MANIFEST = "CONFIG_MANIFEST"


class FixtureBackupScope(StrEnum):
    DATABASE_ONLY = "DATABASE_ONLY"
    DATABASE_AND_COMPONENT_MANIFESTS = "DATABASE_AND_COMPONENT_MANIFESTS"


def _sha(value: object) -> bool:
    return type(value) is str and _SHA.fullmatch(value) is not None


def _id(value: object) -> bool:
    return type(value) is UUID and value.int != 0


def _time(value: datetime) -> datetime:
    if type(value) is not datetime or type(value.tzinfo) not in (timezone, ZoneInfo):
        raise FixtureBackupEvidenceError(EvidenceErrorCode.INVALID_TIME)
    try:
        normalized = as_utc(value)
        # ZoneInfo permits constructing nonexistent DST wall times. Only
        # instants retaining their wall clock and offset after a UTC round trip
        # are valid, including both explicitly selected instants in a fold.
        local = normalized.astimezone(value.tzinfo)
        round_trips = (
            local.replace(tzinfo=None) == value.replace(tzinfo=None)
            and local.utcoffset() == value.utcoffset()
        )
    except (ValueError, TypeError, OverflowError):
        raise FixtureBackupEvidenceError(EvidenceErrorCode.INVALID_TIME) from None
    if not round_trips:
        raise FixtureBackupEvidenceError(EvidenceErrorCode.INVALID_TIME)
    return normalized


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def _same(actual: str, expected: str) -> bool:
    return hmac.compare_digest(actual, expected)


@dataclass(frozen=True, slots=True, kw_only=True)
class ComponentFingerprint:
    """Length and exact byte digest; never a file reference or semantic proof."""

    component: BackupComponent
    size_bytes: int
    sha256: str

    def __post_init__(self) -> None:
        if not isinstance(self.component, BackupComponent) or not _sha(self.sha256):
            raise FixtureBackupEvidenceError(EvidenceErrorCode.INVALID_COMPONENT)
        cap = (
            MAX_FIXTURE_DUMP_BYTES
            if self.component is BackupComponent.POSTGRES_CUSTOM_DUMP
            else MAX_COMPONENT_MANIFEST_BYTES
        )
        if type(self.size_bytes) is not int or not 1 <= self.size_bytes <= cap:
            raise FixtureBackupEvidenceError(EvidenceErrorCode.INVALID_COMPONENT)

    def wire(self) -> tuple[str, int, str]:
        return self.component.value, self.size_bytes, self.sha256


def _components(
    scope: FixtureBackupScope, rows: tuple[ComponentFingerprint, ...]
) -> tuple[ComponentFingerprint, ...]:
    if (
        not isinstance(scope, FixtureBackupScope)
        or type(rows) is not tuple
        or not 1 <= len(rows) <= len(BackupComponent)
        or any(type(row) is not ComponentFingerprint for row in rows)
    ):
        raise FixtureBackupEvidenceError(EvidenceErrorCode.INVALID_COMPONENT_SET)
    names = {row.component for row in rows}
    required = (
        {BackupComponent.POSTGRES_CUSTOM_DUMP}
        if scope is FixtureBackupScope.DATABASE_ONLY
        else set(BackupComponent)
    )
    if names != required or len(names) != len(rows):
        raise FixtureBackupEvidenceError(EvidenceErrorCode.INVALID_COMPONENT_SET)
    return tuple(sorted(rows, key=lambda row: row.component.value))


def _identity(
    fixture_id: UUID,
    origin: DataOrigin,
    postgres_major: int,
    schema_revision: str,
    read_sha256: str,
) -> None:
    if (
        not _id(fixture_id)
        or origin is not DataOrigin.FIXTURE
        or type(postgres_major) is not int
        or not 16 <= postgres_major <= 99
        or type(schema_revision) is not str
        or not _REVISION.fullmatch(schema_revision)
        or not _sha(read_sha256)
    ):
        raise FixtureBackupEvidenceError(EvidenceErrorCode.INVALID_IDENTITY)


@dataclass(frozen=True, slots=True, kw_only=True)
class FixtureBackupManifest:
    """Caller-pinned source snapshot and its fixed component inventory.

    ``reader_evidence_sha256`` commits to a canonical fixture projection and
    privilege-check transcript comparable across instances, not raw records,
    secrets, a DSN, or environmental names. Timestamps are attested inputs.
    """

    source_fixture_id: UUID  # opaque rehearsal identity, never a DB identifier/DSN
    postgres_major: int
    schema_revision: str
    source_cutoff_at: datetime
    backup_started_at: datetime
    snapshot_at: datetime
    backup_completed_at: datetime
    reader_evidence_sha256: str
    scope: FixtureBackupScope
    components: tuple[ComponentFingerprint, ...]
    origin: Literal[DataOrigin.FIXTURE] = DataOrigin.FIXTURE

    def __post_init__(self) -> None:
        _identity(
            self.source_fixture_id,
            self.origin,
            self.postgres_major,
            self.schema_revision,
            self.reader_evidence_sha256,
        )
        cutoff, started, snapshot, completed = map(
            _time,
            (
                self.source_cutoff_at,
                self.backup_started_at,
                self.snapshot_at,
                self.backup_completed_at,
            ),
        )
        if not (cutoff <= snapshot and started <= snapshot <= completed):
            raise FixtureBackupEvidenceError(EvidenceErrorCode.INVALID_TIME)
        object.__setattr__(self, "source_cutoff_at", cutoff)
        object.__setattr__(self, "backup_started_at", started)
        object.__setattr__(self, "snapshot_at", snapshot)
        object.__setattr__(self, "backup_completed_at", completed)
        object.__setattr__(self, "components", _components(self.scope, self.components))

    def canonical_bytes(self) -> bytes:
        return _canonical(
            {
                "schema": "deepnull.fixture-backup-manifest.v1",
                "origin": self.origin.value,
                "source_fixture_id": self.source_fixture_id.hex,
                "postgres_major": self.postgres_major,
                "schema_revision": self.schema_revision,
                "source_cutoff_at": utc_iso(self.source_cutoff_at),
                "backup_started_at": utc_iso(self.backup_started_at),
                "snapshot_at": utc_iso(self.snapshot_at),
                "backup_completed_at": utc_iso(self.backup_completed_at),
                "reader_evidence_sha256": self.reader_evidence_sha256,
                "scope": self.scope.value,
                "components": tuple(row.wire() for row in self.components),
            }
        )

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.canonical_bytes()).hexdigest()


@dataclass(frozen=True, slots=True, kw_only=True)
class FixtureRestoreEvidence:
    """Caller-observed evidence, not execution of a restore or privilege check.

    Component fingerprints describe the exact supplied dump and checked
    manifest bytes, not a second potentially different PostgreSQL dump.
    """

    backup_manifest_sha256: str
    target_fixture_id: UUID
    postgres_major: int
    schema_revision: str
    restore_started_at: datetime
    restore_completed_at: datetime
    verified_at: datetime
    reader_evidence_sha256: str
    scope: FixtureBackupScope
    components: tuple[ComponentFingerprint, ...]
    origin: Literal[DataOrigin.FIXTURE] = DataOrigin.FIXTURE

    def __post_init__(self) -> None:
        _identity(
            self.target_fixture_id,
            self.origin,
            self.postgres_major,
            self.schema_revision,
            self.reader_evidence_sha256,
        )
        if not _sha(self.backup_manifest_sha256):
            raise FixtureBackupEvidenceError(EvidenceErrorCode.UNPINNED_MANIFEST)
        started, completed, verified = map(
            _time, (self.restore_started_at, self.restore_completed_at, self.verified_at)
        )
        if not started <= completed <= verified:
            raise FixtureBackupEvidenceError(EvidenceErrorCode.INVALID_TIME)
        object.__setattr__(self, "restore_started_at", started)
        object.__setattr__(self, "restore_completed_at", completed)
        object.__setattr__(self, "verified_at", verified)
        object.__setattr__(self, "components", _components(self.scope, self.components))

    def canonical_bytes(self) -> bytes:
        return _canonical(
            {
                "schema": "deepnull.fixture-restore-evidence.v1",
                "origin": self.origin.value,
                "backup_manifest_sha256": self.backup_manifest_sha256,
                "target_fixture_id": self.target_fixture_id.hex,
                "postgres_major": self.postgres_major,
                "schema_revision": self.schema_revision,
                "restore_started_at": utc_iso(self.restore_started_at),
                "restore_completed_at": utc_iso(self.restore_completed_at),
                "verified_at": utc_iso(self.verified_at),
                "reader_evidence_sha256": self.reader_evidence_sha256,
                "scope": self.scope.value,
                "components": tuple(row.wire() for row in self.components),
            }
        )

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.canonical_bytes()).hexdigest()


@dataclass(frozen=True, slots=True, kw_only=True)
class FixtureRestoreComparison:
    backup_manifest_sha256: str
    restore_evidence_sha256: str
    scope: FixtureBackupScope
    compared_as_of: datetime
    status: Literal["MATCHED_DECLARED_FIXTURE_EVIDENCE"] = field(
        default="MATCHED_DECLARED_FIXTURE_EVIDENCE", init=False
    )
    production_authorized: Literal[False] = field(default=False, init=False)
    rpo_rto_certified: Literal[False] = field(default=False, init=False)


def compare_fixture_restore(
    manifest: FixtureBackupManifest,
    evidence: FixtureRestoreEvidence,
    *,
    expected_manifest_sha256: str,
    as_of: datetime,
) -> FixtureRestoreComparison:
    """Compare independently pinned declarations; nothing is fetched or restored."""
    if (
        type(manifest) is not FixtureBackupManifest
        or type(evidence) is not FixtureRestoreEvidence
        or not _sha(expected_manifest_sha256)
    ):
        raise FixtureBackupEvidenceError(EvidenceErrorCode.UNPINNED_MANIFEST)
    manifest_sha256 = manifest.sha256
    if not _same(manifest_sha256, expected_manifest_sha256) or not _same(
        manifest_sha256, evidence.backup_manifest_sha256
    ):
        raise FixtureBackupEvidenceError(EvidenceErrorCode.UNPINNED_MANIFEST)
    if manifest.source_fixture_id == evidence.target_fixture_id:
        raise FixtureBackupEvidenceError(EvidenceErrorCode.NON_DISJOINT_RESTORE)
    cutoff = _time(as_of)
    if evidence.restore_started_at < manifest.backup_completed_at or evidence.verified_at > cutoff:
        raise FixtureBackupEvidenceError(EvidenceErrorCode.INVALID_TIME)
    if (manifest.postgres_major, manifest.schema_revision) != (
        evidence.postgres_major,
        evidence.schema_revision,
    ):
        raise FixtureBackupEvidenceError(EvidenceErrorCode.ENVIRONMENT_MISMATCH)
    if manifest.scope is not evidence.scope or manifest.components != evidence.components:
        raise FixtureBackupEvidenceError(EvidenceErrorCode.COMPONENT_MISMATCH)
    if not _same(manifest.reader_evidence_sha256, evidence.reader_evidence_sha256):
        raise FixtureBackupEvidenceError(EvidenceErrorCode.READER_EVIDENCE_MISMATCH)
    return FixtureRestoreComparison(
        backup_manifest_sha256=manifest_sha256,
        restore_evidence_sha256=evidence.sha256,
        scope=manifest.scope,
        compared_as_of=cutoff,
    )
