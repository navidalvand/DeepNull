"""Synthetic evidence records only. No backups, restores, credentials or databases."""

import hashlib
import itertools
import json
import os
import socket
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import cast
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given
from hypothesis import strategies as st

from deepnull.domain.observations import DataOrigin
from deepnull.operations.backup_manifest import (
    MAX_COMPONENT_MANIFEST_BYTES,
    MAX_FIXTURE_DUMP_BYTES,
    BackupComponent,
    ComponentFingerprint,
    EvidenceErrorCode,
    FixtureBackupEvidenceError,
    FixtureBackupManifest,
    FixtureBackupScope,
    FixtureRestoreEvidence,
    compare_fixture_restore,
)

_SOURCE = UUID("d30afe13-ed0d-47dc-9a7f-d904444934de")
_TARGET = UUID("76da5899-789f-477f-b999-a6a8e49f0fce")
_START = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
_MIN = timedelta(minutes=1)
_OBSERVED = _START + 7 * _MIN
_READ = "a" * 64
_DUMP = ComponentFingerprint(
    component=BackupComponent.POSTGRES_CUSTOM_DUMP, size_bytes=123, sha256="1" * 64
)
_ARTIFACTS = ComponentFingerprint(
    component=BackupComponent.ARTIFACT_MANIFEST, size_bytes=1234, sha256="2" * 64
)
_CALENDAR = ComponentFingerprint(
    component=BackupComponent.CALENDAR_MANIFEST, size_bytes=56, sha256="3" * 64
)
_CONFIG = ComponentFingerprint(
    component=BackupComponent.CONFIG_MANIFEST, size_bytes=7, sha256="4" * 64
)
_FULL = FixtureBackupScope.DATABASE_AND_COMPONENT_MANIFESTS
_DB_ONLY = FixtureBackupScope.DATABASE_ONLY


def _manifest(
    scope: FixtureBackupScope = _DB_ONLY,
    components: tuple[ComponentFingerprint, ...] | None = None,
) -> FixtureBackupManifest:
    return FixtureBackupManifest(
        source_fixture_id=_SOURCE,
        postgres_major=16,
        schema_revision="p01_0001",
        source_cutoff_at=_START - _MIN,
        backup_started_at=_START,
        snapshot_at=_START + _MIN,
        backup_completed_at=_START + 2 * _MIN,
        reader_evidence_sha256=_READ,
        scope=scope,
        components=(_DUMP,) if components is None else components,
    )


def _evidence(manifest: FixtureBackupManifest) -> FixtureRestoreEvidence:
    return FixtureRestoreEvidence(
        backup_manifest_sha256=manifest.sha256,
        target_fixture_id=_TARGET,
        postgres_major=manifest.postgres_major,
        schema_revision=manifest.schema_revision,
        restore_started_at=_START + 3 * _MIN,
        restore_completed_at=_START + 5 * _MIN,
        verified_at=_START + 6 * _MIN,
        reader_evidence_sha256=_READ,
        scope=manifest.scope,
        components=manifest.components,
    )


def test_exact_manifest_is_canonical_and_unqualified_evidence_is_never_certification() -> None:
    manifest = _manifest()
    evidence = _evidence(manifest)
    value = compare_fixture_restore(
        manifest, evidence, expected_manifest_sha256=manifest.sha256, as_of=_OBSERVED
    )
    assert value.status == "MATCHED_DECLARED_FIXTURE_EVIDENCE"
    assert value.production_authorized is False and value.rpo_rto_certified is False
    assert value.compared_as_of == _OBSERVED
    assert value.scope is _DB_ONLY
    assert value.backup_manifest_sha256 == hashlib.sha256(manifest.canonical_bytes()).hexdigest()
    assert value.restore_evidence_sha256 == hashlib.sha256(evidence.canonical_bytes()).hexdigest()
    expected_manifest = (
        '{"backup_completed_at":"2026-12-08T10:02:00Z","backup_started_at":"2026-12-08T10:00:00Z",'
        f'"components":[["POSTGRES_CUSTOM_DUMP",123,"{"1" * 64}"]],'
        f'"origin":"FIXTURE","postgres_major":16,"reader_evidence_sha256":"{"a" * 64}",'
        '"schema":"deepnull.fixture-backup-manifest.v1","schema_revision":"p01_0001",'
        '"scope":"DATABASE_ONLY","snapshot_at":"2026-12-08T10:01:00Z",'
        '"source_cutoff_at":"2026-12-08T09:59:00Z",'
        f'"source_fixture_id":"{_SOURCE.hex}"}}'
    ).encode("ascii")
    assert manifest.canonical_bytes() == expected_manifest
    evidence_fields = json.loads(evidence.canonical_bytes())
    assert evidence_fields["target_fixture_id"] == _TARGET.hex
    assert evidence_fields["backup_manifest_sha256"] == manifest.sha256
    assert evidence_fields["schema"] == "deepnull.fixture-restore-evidence.v1"
    assert (
        "production_authorized" not in evidence_fields
        and "rpo_rto_certified" not in evidence_fields
    )
    assert b"/" not in manifest.canonical_bytes() + evidence.canonical_bytes()
    with pytest.raises(FrozenInstanceError):
        manifest.reader_evidence_sha256 = "b" * 64
    with pytest.raises(FrozenInstanceError):
        evidence.components = ()
    with pytest.raises(ValueError):
        replace(value, production_authorized=True)


def test_inventory_order_is_irrelevant_but_every_fixed_component_is_required() -> None:
    rows = (_DUMP, _CALENDAR, _ARTIFACTS, _CONFIG)
    candidate = _manifest(_FULL, rows)
    evidence = _evidence(candidate)
    assert _manifest().sha256 != candidate.sha256
    for order in itertools.permutations(rows):
        same = _manifest(_FULL, order)
        verified = replace(evidence, components=tuple(reversed(order)))
        result = compare_fixture_restore(
            same, verified, expected_manifest_sha256=candidate.sha256, as_of=_OBSERVED
        )
        assert same.canonical_bytes() == candidate.canonical_bytes()
        assert result.restore_evidence_sha256 == evidence.sha256
        assert result.scope is _FULL
    assert [row.component for row in candidate.components] == [
        BackupComponent.ARTIFACT_MANIFEST,
        BackupComponent.CALENDAR_MANIFEST,
        BackupComponent.CONFIG_MANIFEST,
        BackupComponent.POSTGRES_CUSTOM_DUMP,
    ]


@pytest.mark.parametrize(
    ("scope", "components"),
    [
        (_DB_ONLY, ()),
        (_DB_ONLY, (_DUMP, _CONFIG)),
        (_DB_ONLY, (_DUMP, _DUMP)),
        (_DB_ONLY, (_CONFIG,)),
        (_DB_ONLY, [_DUMP]),
        (_DB_ONLY, ({"component": "POSTGRES_CUSTOM_DUMP"},)),
        (_FULL, (_DUMP, _CONFIG, _CALENDAR)),
        (_FULL, (_DUMP, _CALENDAR, _ARTIFACTS, _ARTIFACTS)),
        (_FULL, (_DUMP,) * 5),
        ("DATABASE_ONLY", (_DUMP,)),
    ],
)
def test_missing_extra_or_untyped_components_fail_closed(
    scope: FixtureBackupScope, components: tuple[ComponentFingerprint, ...]
) -> None:
    with pytest.raises(FixtureBackupEvidenceError, match=r"^INVALID_COMPONENT_SET$"):
        _manifest(scope, components)
    m = _manifest()
    with pytest.raises(FixtureBackupEvidenceError, match=r"^INVALID_COMPONENT_SET$"):
        replace(_evidence(m), scope=scope, components=components)


@pytest.mark.parametrize(
    "attrs",
    [
        {"component": "POSTGRES_CUSTOM_DUMP"},
        {"component": "../../tmp/path"},
        {"sha256": "A" * 64},
        {"sha256": "must-not-log-this-generic-credential-like-input"},
        {"sha256": "a" * 65},
        {"size_bytes": True},
        {"size_bytes": 0},
        {"size_bytes": -1},
        {"size_bytes": MAX_FIXTURE_DUMP_BYTES + 1},
    ],
)
def test_invalid_fingerprint_is_refused_without_input_text(attrs: dict[str, object]) -> None:
    with pytest.raises(FixtureBackupEvidenceError) as error:
        replace(_DUMP, **attrs)
    assert error.value.code is EvidenceErrorCode.INVALID_COMPONENT
    assert str(error.value) == "INVALID_COMPONENT"


def test_component_byte_caps_are_exact_and_manifest_cap_is_small() -> None:
    assert replace(_DUMP, size_bytes=MAX_FIXTURE_DUMP_BYTES).size_bytes == MAX_FIXTURE_DUMP_BYTES
    for row in (_ARTIFACTS, _CALENDAR, _CONFIG):
        assert (
            replace(row, size_bytes=MAX_COMPONENT_MANIFEST_BYTES).size_bytes
            == MAX_COMPONENT_MANIFEST_BYTES
        )
        with pytest.raises(FixtureBackupEvidenceError, match=r"^INVALID_COMPONENT$"):
            replace(row, size_bytes=MAX_COMPONENT_MANIFEST_BYTES + 1)


@pytest.mark.parametrize(
    "attrs",
    [
        {"origin": DataOrigin.OBSERVED},
        {"origin": "FIXTURE"},
        {"postgres_major": True},
        {"postgres_major": 15},
        {"postgres_major": 100},
        {"schema_revision": "production/secret-config"},
        {"schema_revision": "postgres://user:pw@example.invalid/db"},
        {"reader_evidence_sha256": "invalid-digest"},
    ],
)
def test_identities_are_strict_and_do_not_accept_paths_or_authentic_values(
    attrs: dict[str, object],
) -> None:
    m = _manifest()
    for value in (m, _evidence(m)):
        with pytest.raises(FixtureBackupEvidenceError, match=r"^INVALID_IDENTITY$"):
            replace(value, **attrs)
    with pytest.raises(FixtureBackupEvidenceError, match=r"^INVALID_IDENTITY$"):
        replace(m, source_fixture_id=UUID(int=0))
    with pytest.raises(FixtureBackupEvidenceError, match=r"^INVALID_IDENTITY$"):
        replace(_evidence(m), target_fixture_id=cast(UUID, "deepnull_fixture"))


@pytest.mark.parametrize(
    "attrs",
    [
        {"source_cutoff_at": _START + 2 * _MIN},
        {"backup_started_at": _START + 2 * _MIN},
        {"backup_completed_at": _START},
        {"source_cutoff_at": _START.replace(tzinfo=None)},
        {"snapshot_at": "2026-12-08 10:01"},
    ],
)
def test_impossible_backup_time_is_refused(attrs: dict[str, object]) -> None:
    with pytest.raises(FixtureBackupEvidenceError, match=r"^INVALID_TIME$"):
        replace(_manifest(), **attrs)


@pytest.mark.parametrize(
    "attrs",
    [
        {"verified_at": _START},
        {"restore_started_at": _START + 6 * _MIN},
        {"verified_at": _START.replace(tzinfo=None)},
    ],
)
def test_impossible_restore_time_is_refused(attrs: dict[str, object]) -> None:
    with pytest.raises(FixtureBackupEvidenceError, match=r"^INVALID_TIME$"):
        replace(_evidence(_manifest()), **attrs)


@pytest.mark.parametrize(
    ("attrs", "failure"),
    [
        ({"backup_manifest_sha256": "b" * 64}, EvidenceErrorCode.UNPINNED_MANIFEST),
        ({"target_fixture_id": _SOURCE}, EvidenceErrorCode.NON_DISJOINT_RESTORE),
        ({"restore_started_at": _START + _MIN}, EvidenceErrorCode.INVALID_TIME),
        ({"verified_at": _OBSERVED + _MIN}, EvidenceErrorCode.INVALID_TIME),
        ({"postgres_major": 17}, EvidenceErrorCode.ENVIRONMENT_MISMATCH),
        ({"schema_revision": "p09_0001"}, EvidenceErrorCode.ENVIRONMENT_MISMATCH),
        ({"reader_evidence_sha256": "b" * 64}, EvidenceErrorCode.READER_EVIDENCE_MISMATCH),
        ({"components": (replace(_DUMP, sha256="b" * 64),)}, EvidenceErrorCode.COMPONENT_MISMATCH),
        ({"components": (replace(_DUMP, size_bytes=124),)}, EvidenceErrorCode.COMPONENT_MISMATCH),
        (
            {"scope": _FULL, "components": (_DUMP, _ARTIFACTS, _CALENDAR, _CONFIG)},
            EvidenceErrorCode.COMPONENT_MISMATCH,
        ),
    ],
)
def test_nonmatching_declared_restore_fails_without_partial_success(
    attrs: dict[str, object], failure: EvidenceErrorCode
) -> None:
    m = _manifest()
    attempted = replace(_evidence(m), **attrs)
    with pytest.raises(FixtureBackupEvidenceError) as error:
        compare_fixture_restore(m, attempted, expected_manifest_sha256=m.sha256, as_of=_OBSERVED)
    assert error.value.code is failure


def test_pinned_manifest_is_independent_from_recomputed_self_assertion() -> None:
    m = _manifest()
    changed = replace(m, source_cutoff_at=m.source_cutoff_at - _MIN)
    with pytest.raises(FixtureBackupEvidenceError, match=r"^UNPINNED_MANIFEST$"):
        compare_fixture_restore(
            changed, _evidence(changed), expected_manifest_sha256=m.sha256, as_of=_OBSERVED
        )
    with pytest.raises(FixtureBackupEvidenceError, match=r"^UNPINNED_MANIFEST$"):
        compare_fixture_restore(m, _evidence(m), expected_manifest_sha256="bad", as_of=_OBSERVED)
    with pytest.raises(FixtureBackupEvidenceError, match=r"^UNPINNED_MANIFEST$"):
        compare_fixture_restore(
            m, cast(FixtureRestoreEvidence, {}), expected_manifest_sha256=m.sha256, as_of=_OBSERVED
        )
    with pytest.raises(FixtureBackupEvidenceError, match=r"^INVALID_TIME$"):
        compare_fixture_restore(
            m, _evidence(m), expected_manifest_sha256=m.sha256, as_of=_OBSERVED.replace(tzinfo=None)
        )


def test_invalid_evidence_pin_and_utc_overflow_have_fixed_diagnostics() -> None:
    m = _manifest()
    with pytest.raises(FixtureBackupEvidenceError, match=r"^UNPINNED_MANIFEST$"):
        replace(_evidence(m), backup_manifest_sha256="unknown")
    with pytest.raises(FixtureBackupEvidenceError, match=r"^INVALID_TIME$"):
        replace(m, source_cutoff_at=datetime(1, 1, 1, tzinfo=timezone(_MIN)))


def test_no_file_or_socket_access_takes_place(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*_args: object, **_kwargs: object) -> None:
        pytest.fail("pure comparison attempted file or socket access")

    monkeypatch.setattr(os, "open", forbidden)
    monkeypatch.setattr(Path, "open", forbidden)
    monkeypatch.setattr(socket, "socket", forbidden)
    m = _manifest()
    assert (
        compare_fixture_restore(
            m, _evidence(m), expected_manifest_sha256=m.sha256, as_of=_OBSERVED
        ).scope
        is _DB_ONLY
    )


@pytest.mark.parametrize("fold", [0, 1])
def test_nonexistent_zoneinfo_clock_time_cannot_enter_any_evidence(fold: int) -> None:
    zone = ZoneInfo("America/New_York")
    march_2026_gap = datetime(2026, 3, 8, 2, 30, tzinfo=zone, fold=fold)
    march_2027_gap = datetime(2027, 3, 14, 2, 30, tzinfo=zone, fold=fold)
    after_gap = datetime(2027, 3, 14, 5, 0, tzinfo=zone)
    m = _manifest()
    e = _evidence(m)
    # All three timestamps would otherwise fit the surrounding chronology.
    with pytest.raises(FixtureBackupEvidenceError, match=r"^INVALID_TIME$"):
        replace(m, source_cutoff_at=march_2026_gap)
    with pytest.raises(FixtureBackupEvidenceError, match=r"^INVALID_TIME$"):
        replace(
            e,
            restore_started_at=march_2027_gap,
            restore_completed_at=after_gap,
            verified_at=after_gap,
        )
    with pytest.raises(FixtureBackupEvidenceError, match=r"^INVALID_TIME$"):
        compare_fixture_restore(m, e, expected_manifest_sha256=m.sha256, as_of=march_2027_gap)


def test_valid_gap_edges_and_both_fold_instants_stay_distinct() -> None:
    zone = ZoneInfo("America/New_York")
    m = _manifest()
    before = datetime(2026, 3, 8, 1, 59, 59, 999999, tzinfo=zone)
    after = datetime(2026, 3, 8, 3, 0, tzinfo=zone)
    b, a = replace(m, source_cutoff_at=before), replace(m, source_cutoff_at=after)
    assert b.source_cutoff_at == datetime(2026, 3, 8, 6, 59, 59, 999999, tzinfo=UTC)
    assert a.source_cutoff_at - b.source_cutoff_at == timedelta(microseconds=1)
    folded = datetime(2026, 11, 1, 1, 30, tzinfo=zone)
    early = replace(m, source_cutoff_at=folded.replace(fold=0))
    late = replace(m, source_cutoff_at=folded.replace(fold=1))
    assert early.source_cutoff_at == datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    assert late.source_cutoff_at == datetime(2026, 11, 1, 6, 30, tzinfo=UTC)
    assert early.sha256 != late.sha256


@given(st.integers(min_value=-47, max_value=54))
def test_tz_normalization_is_canonical_for_both_manifests(offset_quarters: int) -> None:
    tz = timezone(timedelta(minutes=offset_quarters * 15))
    m = _manifest()
    d = _evidence(m)
    shifted = replace(
        m,
        source_cutoff_at=m.source_cutoff_at.astimezone(tz),
        backup_started_at=m.backup_started_at.astimezone(tz),
        snapshot_at=m.snapshot_at.astimezone(tz),
        backup_completed_at=m.backup_completed_at.astimezone(tz),
    )
    relocated = replace(
        d,
        restore_started_at=d.restore_started_at.astimezone(tz),
        restore_completed_at=d.restore_completed_at.astimezone(tz),
        verified_at=d.verified_at.astimezone(ZoneInfo("Asia/Tehran")),
    )
    assert m.canonical_bytes() == shifted.canonical_bytes()
    assert d.sha256 == relocated.sha256
    assert (
        compare_fixture_restore(
            shifted, relocated, expected_manifest_sha256=m.sha256, as_of=_OBSERVED.astimezone(tz)
        ).compared_as_of
        == _OBSERVED
    )
