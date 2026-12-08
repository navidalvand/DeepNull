"""Synthetic, private offline dataset tests; no data or Parquet files in Git."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from deepnull.domain.forecast import Direction
from deepnull.storage import parquet as writer
from deepnull.storage.manifests import (
    ArtifactError,
    DataMode,
    DatasetProvenance,
    FeatureField,
    FrozenSplit,
    SourceProvenance,
    canonical_json,
)
from deepnull.storage.parquet import (
    FeatureRecord,
    LabelRecord,
    read_verified_dataset,
    verify_dataset,
    write_dataset,
)

_T = datetime(2000, 1, 1, 8, tzinfo=UTC)
_H = timedelta(hours=1)
_FX = "fixture:fx"
_GOLD = "fixture:benchmark"
_FIELDS = (
    FeatureField(name="fx_return", unit="log_ratio", nullable=True),
    FeatureField(name="gold_age", unit="seconds"),
)


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def _provenance() -> DatasetProvenance:
    return DatasetProvenance(
        mode=DataMode.FIXTURE,
        sources=(
            SourceProvenance(
                source_id=_GOLD,
                group_id="fixture:qa",
                version="a1",
                input_sha256=_sha("synthetic-gold"),
                permitted_use="FIXTURE_ONLY",
                target_eligible=True,
            ),
            SourceProvenance(
                source_id=_FX,
                group_id="fixture:qa",
                version="b1",
                input_sha256=_sha("synthetic-fx"),
                permitted_use="FIXTURE_ONLY",
            ),
        ),
        calendar_version="qa-calendar",
        calendar_sha256=_sha("calendar"),
        feature_version="qa-features",
        feature_spec_sha256=_sha("feature-spec"),
        label_version="qa-labels",
        label_spec_sha256=_sha("label-spec"),
        cutoff_policy="qa-cutoff",
        cutoff_policy_sha256=_sha("cutoff"),
        availability_policy="FIXTURE",
        code_commit="a" * 40,
        grid_minutes=30,
    )


def _row(origin: datetime, *, label: bool = True) -> FeatureRecord:
    return FeatureRecord(
        origin_utc=origin,
        mode=DataMode.FIXTURE,
        features={"gold_age": 10.0, "fx_return": None},
        snapshot_sha256=_sha("snapshot:" + origin.isoformat()),
        source_ids=(_FX, _GOLD),
        label=LabelRecord(
            target_at=origin + _H,
            actual_target_at=origin + _H + timedelta(microseconds=5),
            label_available_at=origin + _H + timedelta(minutes=5),
            direction=Direction.UP,
            log_return=0.004,
            horizon_error_us=5,
            source_id=_GOLD,
            base_payload_sha256=_sha("qa-base"),
            target_payload_sha256=_sha("qa-target"),
        )
        if label
        else None,
    )


def _ml() -> None:
    pytest.importorskip("polars")


def test_offline_import_does_not_load_polars() -> None:
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import deepnull.storage.parquet,sys; assert 'polars' not in sys.modules",
        ],
        check=True,
        timeout=15,
    )


def test_reserved_columns_and_rights_requirements() -> None:
    for name in ("target_at", "actual_return", "label", "future_value", "empty space"):
        with pytest.raises(ValidationError):
            FeatureField(name=name, unit="unit")
    for url in (
        None,
        "http://example.invalid",
        "https://user:pass@example.invalid",
        "https://x.invalid/?key=secret",
    ):
        with pytest.raises(ValidationError):
            SourceProvenance(
                source_id="demo",
                group_id="demo",
                version="v1",
                input_sha256=_sha("payload"),
                permitted_use="PRIVATE_RESEARCH",
                terms_url=url,
            )
    with pytest.raises(ValidationError, match="Fixture"):
        SourceProvenance(
            source_id="fixture:wrong",
            group_id="demo",
            version="v1",
            input_sha256=_sha("payload"),
            permitted_use="PRIVATE_RESEARCH",
            terms_url="https://example.invalid/terms",
        )
    with pytest.raises(ValidationError, match="Fixture and authentic"):
        DatasetProvenance.model_validate(
            {
                **_provenance().model_dump(),
                "sources": (
                    SourceProvenance(
                        source_id="demo",
                        group_id="demo",
                        version="v1",
                        input_sha256=_sha("payload"),
                        permitted_use="PRIVATE_RESEARCH",
                        terms_url="https://demo.invalid/terms",
                        target_eligible=True,
                    ),
                ),
            }
        )


def test_byte_determinism_roundtrip_and_separate_labels(tmp_path: Path) -> None:
    _ml()
    import polars as pl

    rows = (_row(_T + 4 * _H, label=False), _row(_T))
    splits = (
        FrozenSplit(name="holdout", starts_at=_T + 3 * _H, ends_at=_T + 5 * _H),
        FrozenSplit(
            name="development",
            starts_at=_T - _H,
            ends_at=_T + timedelta(minutes=30),
            embargo_seconds=3900,
        ),
    )
    first = write_dataset(
        tmp_path, provenance=_provenance(), fields=_FIELDS, rows=rows, splits=splits
    )
    root2 = tmp_path / "repeat"
    root2.mkdir()
    second = write_dataset(
        root2,
        provenance=_provenance(),
        fields=_FIELDS,
        rows=tuple(reversed(rows)),
        splits=tuple(reversed(splits)),
    )
    assert first.dataset_id == second.dataset_id
    assert first == verify_dataset(tmp_path, mode=DataMode.FIXTURE, dataset_id=first.dataset_id)
    assert first.manifest.feature_file == second.manifest.feature_file
    assert first.manifest.label_file == second.manifest.label_file
    assert first.manifest.feature_file.rows == 2 and first.manifest.label_file is not None
    assert first.manifest.label_file.rows == 1
    assert first.manifest.min_origin_utc == _T
    assert first.manifest.max_origin_utc == _T + 4 * _H
    assert [(s.interval.name, s.rows, s.labeled_rows) for s in first.manifest.splits] == [
        ("development", 1, 1),
        ("holdout", 1, 0),
    ]
    dataset = tmp_path / first.relative_directory
    assert set(os.listdir(dataset)) == {"features.parquet", "labels.parquet", "manifest.json"}
    for path in dataset.iterdir():
        assert path.stat().st_mode & 0o777 == 0o400
    assert hashlib.sha256((dataset / "manifest.json").read_bytes()).hexdigest() == first.dataset_id
    assert pl.read_parquet_schema(dataset / "features.parquet") == {
        "origin_utc": pl.Datetime("us", "UTC"),
        "snapshot_sha256": pl.String,
        "source_ids": pl.List(pl.String),
        "fx_return": pl.Float64,
        "gold_age": pl.Float64,
    }
    assert pl.read_parquet(dataset / "labels.parquet").get_column("horizon_error_us").to_list() == [
        5
    ]
    assert first.manifest.provenance.export_permitted is False
    # Change an outcome only. The feature artifact digest must remain identical.
    drawn = replace(
        rows[1], label=replace(rows[1].label, direction=Direction.DOWN, log_return=-0.004)
    )
    changed = write_dataset(
        tmp_path, provenance=_provenance(), fields=_FIELDS, rows=(rows[0], drawn), splits=splits
    )
    assert changed.dataset_id != first.dataset_id
    assert changed.manifest.feature_file == first.manifest.feature_file


def test_repeated_concurrent_publish_and_label_absence(tmp_path: Path) -> None:
    _ml()
    rows = (_row(_T, label=False),)

    def publish(_: int) -> str:
        return write_dataset(
            tmp_path, provenance=_provenance(), fields=_FIELDS, rows=rows
        ).dataset_id

    with ThreadPoolExecutor(max_workers=4) as pool:
        identities = set(pool.map(publish, range(8)))
    assert len(identities) == 1
    artifact = verify_dataset(tmp_path, mode=DataMode.FIXTURE, dataset_id=identities.pop())
    namespace = tmp_path / artifact.relative_directory.parent
    assert [p.name for p in namespace.iterdir()] == [artifact.relative_directory.name]
    assert artifact.manifest.label_file is None
    assert not (tmp_path / artifact.relative_directory / "labels.parquet").exists()


def test_refuse_remapping_fixture_into_authentic_namespace(tmp_path: Path) -> None:
    _ml()
    article = write_dataset(tmp_path, provenance=_provenance(), fields=_FIELDS, rows=(_row(_T),))
    original = tmp_path / article.relative_directory
    fake = tmp_path / "features" / "authentic" / original.name
    fake.parent.mkdir(0o700)
    original.rename(fake)
    with pytest.raises(ArtifactError, match="different data mode"):
        read_verified_dataset(tmp_path, mode=DataMode.AUTHENTIC, dataset_id=article.dataset_id)
    with pytest.raises(ArtifactError, match="source provenance"):
        write_dataset(
            tmp_path,
            provenance=_provenance(),
            fields=_FIELDS,
            rows=(replace(_row(_T), mode=DataMode.AUTHENTIC),),
        )


def test_safe_paths_permissions_and_existing_destination(tmp_path: Path) -> None:
    _ml()
    row = _row(_T)
    artifact = write_dataset(tmp_path, provenance=_provenance(), fields=_FIELDS, rows=(row,))
    data = tmp_path / artifact.relative_directory
    empty = tmp_path / "empty-root"
    empty.mkdir()
    (empty / "features").mkdir(0o700)
    (empty / "features" / "fixture").mkdir(0o700)
    (empty / artifact.relative_directory).mkdir(0o700)
    with pytest.raises(ArtifactError, match="safely completed"):
        write_dataset(empty, provenance=_provenance(), fields=_FIELDS, rows=(row,))
    assert not list((empty / artifact.relative_directory).iterdir())
    assert len(list((empty / "features" / "fixture").iterdir())) == 1
    link = tmp_path / "link"
    link.symlink_to(empty, target_is_directory=True)
    with pytest.raises(ArtifactError):
        write_dataset(link, provenance=_provenance(), fields=_FIELDS, rows=(row,))
    with pytest.raises(ArtifactError):
        verify_dataset(tmp_path, mode=DataMode.FIXTURE, dataset_id="../features")
    parquet = data / "features.parquet"
    broken = data / "old"
    parquet.rename(broken)
    parquet.symlink_to(broken)
    with pytest.raises(ArtifactError, match="unexpected entries"):
        verify_dataset(tmp_path, mode=DataMode.FIXTURE, dataset_id=artifact.dataset_id)
    parquet.unlink()
    broken.rename(parquet)
    parquet.chmod(0o644)
    with pytest.raises(ArtifactError, match="permissions"):
        verify_dataset(tmp_path, mode=DataMode.FIXTURE, dataset_id=artifact.dataset_id)


def test_failed_write_never_publishes_and_corruption_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ml()
    artifact = write_dataset(tmp_path, provenance=_provenance(), fields=_FIELDS, rows=(_row(_T),))
    with monkeypatch.context() as patch:

        def fail(*args: object, **kwargs: object) -> None:
            raise OSError("QA injected filesystem failure")

        patch.setattr(writer, "_publish", fail)
        with pytest.raises(ArtifactError, match="safely completed"):
            write_dataset(tmp_path, provenance=_provenance(), fields=_FIELDS, rows=(_row(_T + _H),))
    directory = tmp_path / artifact.relative_directory
    assert list(directory.parent.iterdir()) == [directory]
    path = directory / "features.parquet"
    original = path.read_bytes()
    path.chmod(0o600)
    path.write_bytes(original[:10] + bytes([original[10] ^ 1]) + original[11:])
    path.chmod(0o400)
    with pytest.raises(ArtifactError, match="checksum"):
        verify_dataset(tmp_path, mode=DataMode.FIXTURE, dataset_id=artifact.dataset_id)


@pytest.mark.parametrize(
    "reason",
    [
        "nan",
        "infinity",
        "missing",
        "extra",
        "nullable",
        "wrong_source",
        "duplicate",
        "naive",
        "wrong_label",
    ],
)
def test_invalid_content_not_published(tmp_path: Path, reason: str) -> None:
    _ml()
    good = _row(_T)
    assert good.label is not None
    incompatible = {
        "nan": (replace(good, features={"gold_age": float("nan"), "fx_return": None}),),
        "infinity": (replace(good, features={"gold_age": float("inf"), "fx_return": None}),),
        "missing": (replace(good, features={"gold_age": 10.0}),),
        "extra": (replace(good, features={**good.features, "future_direction": 0.0}),),
        "nullable": (replace(good, features={"gold_age": None, "fx_return": 0.0}),),
        "wrong_source": (replace(good, source_ids=("authentic-issuer",)),),
        "duplicate": (good, replace(good, origin_utc=_T.astimezone(timezone(timedelta(hours=3))))),
        "naive": (replace(good, origin_utc=_T.replace(tzinfo=None)),),
        "wrong_label": (replace(good, label=replace(good.label, source_id=_FX)),),
    }
    with pytest.raises(ArtifactError):
        write_dataset(tmp_path, provenance=_provenance(), fields=_FIELDS, rows=incompatible[reason])
    assert not list(tmp_path.iterdir())


def test_split_overlap_horizon_and_tolerance_rejected(tmp_path: Path) -> None:
    _ml()
    data = (_row(_T), _row(_T + _H))
    dev = FrozenSplit(name="dev", starts_at=_T, ends_at=_T + timedelta(minutes=30))
    holdout = FrozenSplit(name="holdout", starts_at=_T + _H, ends_at=_T + 2 * _H)
    with pytest.raises(ArtifactError, match="leaks a target window"):
        write_dataset(
            tmp_path, provenance=_provenance(), fields=_FIELDS, rows=data, splits=(dev, holdout)
        )
    assert data[0].label is not None
    bad = replace(data[0], label=replace(data[0].label, target_at=_T + _H + timedelta(seconds=1)))
    with pytest.raises(ArtifactError, match="label horizon"):
        write_dataset(tmp_path, provenance=_provenance(), fields=_FIELDS, rows=(bad,))


def test_rehashed_noncanonical_manifest_is_rejected(tmp_path: Path) -> None:
    _ml()
    result = write_dataset(tmp_path, provenance=_provenance(), fields=_FIELDS, rows=(_row(_T),))
    dataset = tmp_path / result.relative_directory
    manifest = dataset / "manifest.json"
    changed = json.dumps(json.loads(manifest.read_bytes()), indent=2).encode()
    manifest.chmod(0o600)
    manifest.write_bytes(changed)
    manifest.chmod(0o400)
    digest = hashlib.sha256(changed).hexdigest()
    dataset.rename(dataset.with_name("dataset=" + digest))
    with pytest.raises(ArtifactError, match="not canonical"):
        verify_dataset(tmp_path, mode=DataMode.FIXTURE, dataset_id=digest)


def test_rehashed_parquet_still_rejects_noncanonical_order(tmp_path: Path) -> None:
    _ml()
    import polars as pl

    artifact = write_dataset(
        tmp_path, provenance=_provenance(), fields=_FIELDS, rows=(_row(_T), _row(_T + _H))
    )
    path = tmp_path / artifact.relative_directory
    labels = path / "labels.parquet"
    frame = pl.read_parquet(labels).reverse()
    labels.chmod(0o600)
    frame.write_parquet(labels)
    blob = labels.read_bytes()
    labels.chmod(0o400)
    manifest_path = path / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    manifest["label_file"]["sha256"] = hashlib.sha256(blob).hexdigest()
    manifest["label_file"]["size_bytes"] = len(blob)
    raw = canonical_json(manifest)
    manifest_path.chmod(0o600)
    manifest_path.write_bytes(raw)
    manifest_path.chmod(0o400)
    digest = hashlib.sha256(raw).hexdigest()
    path.rename(path.with_name("dataset=" + digest))
    with pytest.raises(ArtifactError, match="Label origins must be strictly increasing"):
        verify_dataset(tmp_path, mode=DataMode.FIXTURE, dataset_id=digest)


def test_same_names_do_not_allow_symlink_or_hardlink(tmp_path: Path) -> None:
    _ml()
    artifact = write_dataset(tmp_path, provenance=_provenance(), fields=_FIELDS, rows=(_row(_T),))
    original = tmp_path / artifact.relative_directory / "features.parquet"
    external = tmp_path / "elsewhere"
    original.rename(external)
    original.symlink_to(external)
    with pytest.raises(ArtifactError, match="unsafe"):
        verify_dataset(tmp_path, mode=DataMode.FIXTURE, dataset_id=artifact.dataset_id)
    original.unlink()
    os.link(external, original)
    with pytest.raises(ArtifactError, match="permissions"):
        verify_dataset(tmp_path, mode=DataMode.FIXTURE, dataset_id=artifact.dataset_id)


def test_checked_read_preserves_revision_availability_and_reuses_loaded_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ml()
    import polars as pl

    row = _row(_T)
    assert row.label is not None
    eastern = timezone(timedelta(hours=3, minutes=30))
    exact = row.label.label_available_at + timedelta(microseconds=123)
    artifact = write_dataset(
        tmp_path,
        provenance=_provenance(),
        fields=_FIELDS,
        rows=(
            replace(row, label=replace(row.label, label_available_at=exact.astimezone(eastern))),
        ),
    )
    shifted = write_dataset(
        tmp_path,
        provenance=_provenance(),
        fields=_FIELDS,
        rows=(
            replace(row, label=replace(row.label, label_available_at=exact + timedelta(seconds=1))),
        ),
    )
    assert artifact.manifest.feature_file == shifted.manifest.feature_file
    assert artifact.manifest.label_file != shifted.manifest.label_file
    assert artifact.dataset_id != shifted.dataset_id
    opened: list[str] = []
    original_read = pl.read_parquet

    def track(source: object, *args: object, **kwargs: object) -> pl.DataFrame:
        opened.append("read")
        return original_read(source, *args, **kwargs)

    monkeypatch.setattr(pl, "read_parquet", track)
    checked, rows = read_verified_dataset(
        tmp_path, mode=DataMode.FIXTURE, dataset_id=artifact.dataset_id
    )
    assert checked == artifact
    assert opened == ["read", "read"]
    assert checked.manifest.format_version == 2
    assert len(rows) == 1 and rows[0].label is not None
    assert rows[0].label.label_available_at.tzinfo is UTC
    assert rows[0].label.label_available_at == exact
    assert rows[0].features == row.features
    assert "label_available_at" not in rows[0].features
    with pytest.raises(TypeError):
        rows[0].features["gold_age"] = 12.0


@pytest.mark.parametrize("offset_us", [-300_000_000, -1])
def test_label_revision_cannot_predate_maturity(tmp_path: Path, offset_us: int) -> None:
    _ml()
    row = _row(_T)
    assert row.label is not None
    timestamp = row.label.label_available_at + timedelta(microseconds=offset_us)
    invalid = replace(row, label=replace(row.label, label_available_at=timestamp))
    with pytest.raises(ArtifactError, match="window matures"):
        write_dataset(tmp_path, provenance=_provenance(), fields=_FIELDS, rows=(invalid,))
    assert not list(tmp_path.iterdir())


def test_label_availability_must_carry_timezone(tmp_path: Path) -> None:
    _ml()
    row = _row(_T)
    assert row.label is not None
    invalid = replace(
        row,
        label=replace(
            row.label, label_available_at=row.label.label_available_at.replace(tzinfo=None)
        ),
    )
    with pytest.raises(ArtifactError, match="valid timezone"):
        write_dataset(tmp_path, provenance=_provenance(), fields=_FIELDS, rows=(invalid,))


@pytest.mark.parametrize("embargo_seconds", [0, 3900])
def test_exact_label_availability_at_purge_boundary_is_rejected(
    tmp_path: Path,
    embargo_seconds: int,
) -> None:
    _ml()
    row = _row(_T)
    assert row.label is not None
    next_at = _T + 4 * _H
    boundary = next_at - timedelta(seconds=embargo_seconds)
    early = replace(
        row, label=replace(row.label, label_available_at=boundary - timedelta(microseconds=1))
    )
    late = replace(row, label=replace(row.label, label_available_at=boundary))
    dev = FrozenSplit(
        name="dev",
        starts_at=_T,
        ends_at=_T + timedelta(minutes=30),
        embargo_seconds=embargo_seconds,
    )
    holdout = FrozenSplit(name="holdout", starts_at=next_at, ends_at=next_at + _H)
    training = write_dataset(
        tmp_path,
        provenance=_provenance(),
        fields=_FIELDS,
        rows=(early, _row(next_at)),
        splits=(dev, holdout),
    )
    assert training.manifest.splits[0].labeled_rows == 1
    # The target window matured nearly three hours before the split. Only this
    # late corrected outcome's exact availability can make it ineligible.
    with pytest.raises(ArtifactError, match="late label"):
        write_dataset(
            tmp_path,
            provenance=_provenance(),
            fields=_FIELDS,
            rows=(late, _row(next_at)),
            splits=(dev, holdout),
        )


def test_legacy_manifest_and_label_column_absence_fail_closed(tmp_path: Path) -> None:
    _ml()
    import polars as pl

    artifact = write_dataset(tmp_path, provenance=_provenance(), fields=_FIELDS, rows=(_row(_T),))
    path = tmp_path / artifact.relative_directory
    manifest = json.loads((path / "manifest.json").read_bytes())

    def republish_for_test(previous: Path) -> tuple[Path, str]:
        raw = canonical_json(manifest)
        json_path = previous / "manifest.json"
        json_path.chmod(0o600)
        json_path.write_bytes(raw)
        json_path.chmod(0o400)
        digest = hashlib.sha256(raw).hexdigest()
        new_path = previous.with_name(f"dataset={digest}")
        previous.rename(new_path)
        return new_path, digest

    manifest["format_version"] = 1
    path, digest = republish_for_test(path)
    with pytest.raises(ArtifactError, match="Invalid dataset manifest"):
        read_verified_dataset(tmp_path, mode=DataMode.FIXTURE, dataset_id=digest)
    labels = path / "labels.parquet"
    frame = pl.read_parquet(labels).drop("label_available_at")
    labels.chmod(0o600)
    frame.write_parquet(labels)
    blob = labels.read_bytes()
    labels.chmod(0o400)
    manifest["format_version"] = 2
    manifest["label_file"]["sha256"] = hashlib.sha256(blob).hexdigest()
    manifest["label_file"]["size_bytes"] = len(blob)
    _, digest = republish_for_test(path)
    with pytest.raises(ArtifactError, match="physical schema"):
        read_verified_dataset(tmp_path, mode=DataMode.FIXTURE, dataset_id=digest)


def test_checked_read_fails_if_descriptor_changes_during_decode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ml()
    import polars as pl

    artifact = write_dataset(tmp_path, provenance=_provenance(), fields=_FIELDS, rows=(_row(_T),))
    featured = tmp_path / artifact.relative_directory / "features.parquet"
    original = pl.read_parquet

    def change_file_metadata(source: object, *args: object, **kwargs: object) -> pl.DataFrame:
        frame = original(source, *args, **kwargs)
        meta = featured.stat()
        os.utime(featured, ns=(meta.st_atime_ns, meta.st_mtime_ns + 1_000_000_000))
        return frame

    monkeypatch.setattr(pl, "read_parquet", change_file_metadata)
    with pytest.raises(ArtifactError, match="changed during checked read"):
        read_verified_dataset(tmp_path, mode=DataMode.FIXTURE, dataset_id=artifact.dataset_id)
