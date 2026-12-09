"""Rehearse file-only restore of one fixed synthetic Parquet artifact.

No database, model, configuration, calendar file or deployment is recovered by
these tests. The copy helper is deliberately limited to the exact fixture files
generated in the test, not an archive extractor or a production restore tool.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Final

import pytest

from deepnull.features.fixture_dataset import write_fixture_dataset
from deepnull.storage.manifests import ArtifactError, DataMode
from deepnull.storage.parquet import DatasetArtifact, read_verified_dataset

# Fixed synthetic manifest input, not a checkout identity. Checks may run
# without Git metadata; record the actual executing commit out of band.
_SYNTHETIC_CODE_PIN: Final = "a" * 40
_FILES: Final = ("manifest.json", "features.parquet", "labels.parquet")
_FEATURES: Final = "features.parquet"
_LABELS: Final = "labels.parquet"


@dataclass(frozen=True)
class _FileProof:
    name: str
    sha256: str
    size_bytes: int


@dataclass(frozen=True)
class _FixtureBackup:
    original: Path
    archive: Path
    artifact: DatasetArtifact
    proof: tuple[_FileProof, ...]


def _private(path: Path) -> Path:
    path.mkdir(mode=0o700)
    assert stat.S_IMODE(path.lstat().st_mode) == 0o700
    return path


def _fingerprint(directory: Path) -> tuple[_FileProof, ...]:
    assert {child.name for child in directory.iterdir()} == set(_FILES)
    proof = []
    for name in _FILES:
        path = directory / name
        info = path.lstat()
        assert stat.S_ISREG(info.st_mode) and info.st_nlink == 1
        assert stat.S_IMODE(info.st_mode) == 0o400
        content = path.read_bytes()
        assert len(content) == info.st_size > 0
        proof.append(_FileProof(name, hashlib.sha256(content).hexdigest(), len(content)))
    return tuple(proof)


def _copy_fixed_fixture(source: Path, destination: Path, artifact: DatasetArtifact) -> Path:
    # Construct only the known fixture namespace, never unpack paths from bytes.
    assert artifact.relative_directory.parts == (
        "features",
        "fixture",
        f"dataset={artifact.dataset_id}",
    )
    features = _private(destination / "features")
    fixture = _private(features / "fixture")
    target = _private(fixture / f"dataset={artifact.dataset_id}")
    origin = source / artifact.relative_directory
    assert {child.name for child in origin.iterdir()} == set(_FILES)
    for name in _FILES:
        item = origin / name
        info = item.lstat()
        assert stat.S_ISREG(info.st_mode) and info.st_nlink == 1
        assert stat.S_IMODE(info.st_mode) == 0o400
        with item.open("rb") as reader, (target / name).open("xb") as writer:
            shutil.copyfileobj(reader, writer)
            writer.flush()
            os.fchmod(writer.fileno(), 0o400)
            os.fsync(writer.fileno())
    return target


def _assert_disjoint(*paths: Path) -> None:
    entries = [path.lstat() for path in paths]
    identifiers = {(entry.st_dev, entry.st_ino) for entry in entries}
    assert len(identifiers) == len(paths)


@pytest.fixture(scope="module")
def backup(tmp_path_factory: pytest.TempPathFactory) -> _FixtureBackup:
    pytest.importorskip("polars")
    parent = tmp_path_factory.mktemp("isolated-fixture-artifact-backup")
    original, archive = (_private(parent / name) for name in ("original", "archive"))
    artifact = write_fixture_dataset(original, _SYNTHETIC_CODE_PIN)
    directory = original / artifact.relative_directory
    proof = _fingerprint(directory)
    archived = _copy_fixed_fixture(original, archive, artifact)
    assert _fingerprint(archived) == proof
    _assert_disjoint(original, archive)
    for name in _FILES:
        _assert_disjoint(directory / name, archived / name)
    return _FixtureBackup(original, archive, artifact, proof)


def test_native_fixture_archive_restores_identical_bytes_and_checked_records(
    backup: _FixtureBackup, tmp_path: Path
) -> None:
    artifacts = backup.artifact
    dataset_id = artifacts.dataset_id
    original = backup.original / artifacts.relative_directory
    archived = backup.archive / artifacts.relative_directory
    restored_root = _private(tmp_path / "restored")
    restored = _copy_fixed_fixture(backup.archive, restored_root, artifacts)

    _assert_disjoint(backup.original, backup.archive, restored_root)
    _assert_disjoint(original, archived, restored)
    for name in _FILES:
        _assert_disjoint(original / name, archived / name, restored / name)
    assert _fingerprint(restored) == _fingerprint(archived) == backup.proof
    assert not (restored_root / "features" / "authentic").exists()

    before, original_rows = read_verified_dataset(
        backup.original, mode=DataMode.FIXTURE, dataset_id=dataset_id
    )
    # Make the original fixture path unavailable while the independent copy
    # is opened; a mistaken fallback to its path cannot make this test pass.
    offline = backup.original.with_name("original-offline")
    backup.original.rename(offline)
    try:
        assert not backup.original.exists()
        after, restored_rows = read_verified_dataset(
            restored_root, mode=DataMode.FIXTURE, dataset_id=dataset_id
        )
    finally:
        offline.rename(backup.original)
    assert before == after == artifacts
    assert original_rows == restored_rows and len(restored_rows) == 104
    assert all(
        row.mode is DataMode.FIXTURE
        and all(source.startswith("fixture:") for source in row.source_ids)
        and row.label is not None
        and row.label.source_id.startswith("fixture:")
        for row in restored_rows
    )
    expected_members = {entry.name: (entry.sha256, entry.size_bytes) for entry in backup.proof}
    assert expected_members["manifest.json"][0] == dataset_id
    assert after.manifest.provenance.code_commit == _SYNTHETIC_CODE_PIN
    assert after.manifest.provenance.availability_policy == "FIXTURE"
    files = (after.manifest.feature_file, after.manifest.label_file)
    assert all(
        entry is not None
        and expected_members[entry.path] == (entry.sha256, entry.size_bytes)
        and entry.rows == len(restored_rows)
        for entry in files
    )
    # Emitted only if pytest capture is explicitly turned off. No local paths.
    print(
        "DEEPNULL_FIXTURE_ARTIFACT_RESTORE "
        + json.dumps(
            {
                "schema": "deepnull.fixture-parquet-restore-witness.v1",
                "scope": "FIXTURE_PARQUET_ONLY",
                "dataset_id": dataset_id,
                "synthetic_fixture_code_pin": _SYNTHETIC_CODE_PIN,
                "parquet_writer": after.manifest.parquet_writer,
                "files": [asdict(entry) for entry in backup.proof],
                "source_archive_restored_distinct": True,
                "original_path_unavailable_during_restore_check": True,
                "byte_parity": True,
                "verified_typed_row_parity": True,
                "verified_rows": len(restored_rows),
                "verified_label_rows": sum(row.label is not None for row in restored_rows),
            },
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    )


@pytest.mark.parametrize(
    ("damage", "file", "diagnostic"),
    [
        ("symlink", _FEATURES, "unavailable or unsafe"),
        ("nonregular", _LABELS, "Unexpected artifact file type"),
        ("modified", _LABELS, "Parquet artifact checksum or size mismatch"),
    ],
)
def test_verified_reader_refuses_damaged_restored_fixture_members(
    backup: _FixtureBackup, tmp_path: Path, damage: str, file: str, diagnostic: str
) -> None:
    restored_root = _private(tmp_path / "damaged-restore")
    restored = _copy_fixed_fixture(backup.archive, restored_root, backup.artifact)
    target = restored / file
    if damage == "modified":
        size = target.stat().st_size
        target.chmod(0o600)
        with target.open("r+b") as output:
            output.seek(size // 2)
            original = output.read(1)
            assert len(original) == 1
            output.seek(-1, os.SEEK_CUR)
            output.write(bytes([original[0] ^ 1]))
        target.chmod(0o400)
        assert target.stat().st_size == size
    else:
        target.unlink()
        if damage == "symlink":
            target.symlink_to(backup.archive / backup.artifact.relative_directory / file)
        else:
            assert damage == "nonregular"
            target.mkdir(mode=0o700)

    with pytest.raises(ArtifactError, match=diagnostic):
        read_verified_dataset(
            restored_root, mode=DataMode.FIXTURE, dataset_id=backup.artifact.dataset_id
        )
    assert _fingerprint(backup.archive / backup.artifact.relative_directory) == backup.proof
