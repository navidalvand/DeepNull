"""Pinned native file metadata checks; all serialized artifacts are synthetic."""

import hashlib
import os
from dataclasses import replace
from pathlib import Path

import pytest

from deepnull.domain.forecast import Direction
from deepnull.domain.observations import DataOrigin
from deepnull.models import catboost
from deepnull.models.baseline import FeatureColumn, FeatureFamily, FeatureMatrix, TrainingMatrix
from deepnull.models.registry_policy import BundleManifest, Scope, Track
from deepnull.storage import native_model_evidence as native
from deepnull.storage.native_model_evidence import (
    NativeModelCommitment,
    NativeModelEvidenceRefused,
    NativeModelRole,
    inspect_native_model,
)
from deepnull.storage.registry_evidence import RegistryEvidenceRole

_SCOPE = Scope(grid_minutes=30, track=Track.MARKET_ONLY)
_OPAQUE = b"CBM1\x00\x00\x00\x00not-a-real-model-whose-byte-pin-only-is-correct"  # Test the limit of evidence.


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _commit(payload: bytes) -> tuple[BundleManifest, NativeModelCommitment]:
    m = BundleManifest(
        scope=_SCOPE,
        origin=DataOrigin.FIXTURE,
        research_only=True,
        model_sha256=_hash(payload),
        feature_sha256=_hash(b"fixture feature manifest"),
        calibration_sha256=_hash(b"fixture calibration"),
        policy_sha256=_hash(b"fixture policy"),
        data_sha256=_hash(b"synthetic metadata"),
        preregistration_sha256=_hash(b"fixture preregistration"),
        build_sha256=_hash(b"fixture build"),
    )
    expected = NativeModelCommitment(
        role=NativeModelRole.ORIGINAL_CATBOOST_CBM,
        scope=m.scope,
        origin=m.origin,
        bundle_sha256=m.sha256,
        model_sha256=m.model_sha256,
    )
    return m, expected


def _path(root: Path, expected: NativeModelCommitment) -> Path:
    for key in (expected.role.value, "fixture", expected.bundle_sha256):
        root.mkdir(mode=0o700, exist_ok=True)
        root /= key
    root.mkdir(mode=0o700, exist_ok=True)
    return root / (expected.model_sha256 + ".cbm")


def _put(path: Path, payload: bytes) -> None:
    path.write_bytes(payload)
    path.chmod(0o400)


def test_original_native_catboost_bytes_are_inspected_but_never_loaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("catboost")
    columns = (FeatureColumn("gold_return_60m", FeatureFamily.GOLD),)
    features = FeatureMatrix(columns, tuple((n / 1_000,) for n in range(-9, 9)))
    estimator = catboost.fit_catboost(
        TrainingMatrix(features, tuple(Direction) * 6),
        catboost.CatBoostVariant.GOLD_ONLY,
        catboost.CatBoostConfig(depth=2, iterations=2),
    )
    payload = estimator.native_bytes()  # freshly serialized in memory; no loading this payload
    assert payload[:4] == b"CBM1"
    assert native._MAX_BYTES == catboost._MAX_NATIVE_BYTES
    manifest, expected = _commit(payload)
    root = tmp_path / "private"
    _put(_path(root, expected), payload)
    monkeypatch.setattr(
        catboost, "load_native", lambda *a, **k: pytest.fail("must not deserialize")
    )
    item = inspect_native_model(root, manifest=manifest, expected=expected)
    assert item.commitment == expected and item.size_bytes == len(payload)
    assert item.status == "PINNED_BYTES_MATCH_CBM1_PREFIX" and item.deserialized is False


def test_a_valid_prefix_and_pin_do_not_prove_a_model_or_compatibility(tmp_path: Path) -> None:
    manifest, expected = _commit(_OPAQUE)
    root = tmp_path / "private"
    _put(_path(root, expected), _OPAQUE)
    outcome = inspect_native_model(root, manifest=manifest, expected=expected)
    assert outcome.status == "PINNED_BYTES_MATCH_CBM1_PREFIX" and not outcome.deserialized
    assert not hasattr(outcome, "approved") and not hasattr(outcome, "health")


@pytest.mark.parametrize(
    "data", [b"", b"CBM1", b"CBM1abc", b"\x80\x05pickle-is-not-read", b"ONNX-we-do-not-load"]
)
def test_only_nonempty_cbm_discriminator_accepted(tmp_path: Path, data: bytes) -> None:
    manifest, expected = _commit(data)
    root = tmp_path / "private"
    _put(_path(root, expected), data)
    with pytest.raises(NativeModelEvidenceRefused):
        inspect_native_model(root, manifest=manifest, expected=expected)


@pytest.mark.parametrize(
    "issue", ["checksum", "size", "file-mode", "root-mode", "hardlink", "fifo"]
)
def test_refuses_modified_unbounded_or_unsafe_inode(tmp_path: Path, issue: str) -> None:
    manifest, expected = _commit(_OPAQUE)
    root = tmp_path / "private"
    obj = _path(root, expected)
    if issue == "size":
        with obj.open("wb") as out:
            out.write(_OPAQUE)
            out.seek(native._MAX_BYTES)
            out.write(b"x")
        obj.chmod(0o400)
    elif issue == "fifo":
        os.mkfifo(obj, 0o400)
    else:
        _put(obj, _OPAQUE[:-1] + b"!" if issue == "checksum" else _OPAQUE)
        if issue == "file-mode":
            obj.chmod(0o600)
        elif issue == "root-mode":
            root.chmod(0o755)
        elif issue == "hardlink":
            (tmp_path / "alias").hardlink_to(obj)
    with pytest.raises(NativeModelEvidenceRefused) as refused:
        inspect_native_model(root, manifest=manifest, expected=expected)
    assert str(obj) not in str(refused.value) and expected.model_sha256 not in str(refused.value)


@pytest.mark.parametrize("issue", ["leaf", "bundle", "lane", "role", "root", "ancestor"])
def test_no_symlinks_through_any_part_of_the_private_tree(tmp_path: Path, issue: str) -> None:
    manifest, expected = _commit(_OPAQUE)
    outer = tmp_path / "parent"
    outer.mkdir(mode=0o700)
    root = outer / "private"
    obj = _path(root, expected)
    _put(obj, _OPAQUE)
    link = {
        "leaf": obj,
        "bundle": obj.parent,
        "lane": obj.parents[1],
        "role": obj.parents[2],
        "root": root,
        "ancestor": outer,
    }[issue]
    actual = link.with_name(link.name + "-original")
    link.rename(actual)
    link.symlink_to(actual, target_is_directory=issue != "leaf")
    with pytest.raises(NativeModelEvidenceRefused, match="missing or unsafe"):
        inspect_native_model(root, manifest=manifest, expected=expected)


def test_independent_candidate_scope_lane_and_pins_are_checked_before_file_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest, expected = _commit(_OPAQUE)
    monkeypatch.setattr(
        native, "_directory", lambda *a, **k: pytest.fail("mismatched evidence reached disk")
    )
    for changed in (
        replace(expected, scope=replace(_SCOPE, grid_minutes=60)),
        replace(expected, scope=replace(_SCOPE, track=Track.AUGMENTED)),
        replace(expected, origin=DataOrigin.OBSERVED),
        replace(expected, bundle_sha256=_hash(b"different candidate")),
        replace(expected, model_sha256=_hash(b"different model")),
    ):
        with pytest.raises(NativeModelEvidenceRefused, match="exact bundle scope"):
            inspect_native_model(tmp_path, manifest=manifest, expected=changed)
    for root in (Path("relative"), tmp_path / ".." / "private", Path("/")):
        with pytest.raises(NativeModelEvidenceRefused, match="explicit private root"):
            inspect_native_model(root, manifest=manifest, expected=expected)
    for fields in (
        dict(role="native-models"),
        dict(role=RegistryEvidenceRole.RECEIPT),
        dict(origin="FIXTURE"),
        dict(scope=object()),
        dict(bundle_sha256="../../probe"),
        dict(model_sha256="A" * 64),
    ):
        with pytest.raises(NativeModelEvidenceRefused, match="model role"):
            replace(expected, **fields)


def test_matching_bytes_under_another_candidate_scope_are_not_discovered(tmp_path: Path) -> None:
    manifest, expected = _commit(_OPAQUE)
    root = tmp_path / "private"
    _put(_path(root, expected), _OPAQUE)
    other_manifest = replace(manifest, scope=replace(_SCOPE, grid_minutes=60))
    other = replace(expected, scope=other_manifest.scope, bundle_sha256=other_manifest.sha256)
    with pytest.raises(NativeModelEvidenceRefused, match="missing or unsafe"):
        inspect_native_model(root, manifest=other_manifest, expected=other)
    assert not (root / "native-models" / "fixture" / other.bundle_sha256).exists()


def test_same_descriptor_bounded_stream_and_toctou_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = b"CBM1" + b"x" * (native._CHUNK * 2 + 11)
    manifest, expected = _commit(data)
    root = tmp_path / "private"
    obj = _path(root, expected)
    _put(obj, data)
    successor = obj.with_name("replacement")
    _put(successor, data)
    sys_read = os.read
    calls: list[tuple[int, int]] = []

    def read(fd: int, maximum: int) -> bytes:
        calls.append((fd, maximum))
        return sys_read(fd, maximum)

    monkeypatch.setattr(native.os, "read", read)
    assert inspect_native_model(root, manifest=manifest, expected=expected).size_bytes == len(data)
    assert len({fd for fd, _ in calls}) == 1
    assert [n for _, n in calls] == [4, native._CHUNK, native._CHUNK, 11, 1]

    def replaced(fd: int, maximum: int) -> bytes:
        if maximum == 4:
            successor.replace(obj)
        return sys_read(fd, maximum)

    monkeypatch.setattr(native.os, "read", replaced)
    with pytest.raises(NativeModelEvidenceRefused):
        inspect_native_model(root, manifest=manifest, expected=expected)


def test_object_swapped_between_screen_and_open_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest, expected = _commit(_OPAQUE)
    root = tmp_path / "private"
    obj = _path(root, expected)
    _put(obj, _OPAQUE)
    successor = obj.with_name("replacement")
    _put(successor, _OPAQUE)
    sys_open = os.open

    def reordered(name: str, flags: int, *args, **kwargs) -> int:
        if name == obj.name:
            successor.replace(obj)
        return sys_open(name, flags, *args, **kwargs)

    monkeypatch.setattr(native.os, "open", reordered)
    with pytest.raises(NativeModelEvidenceRefused, match="changed before verification"):
        inspect_native_model(root, manifest=manifest, expected=expected)


@pytest.mark.parametrize("drift", ["early EOF", "excess tail"])
def test_stream_length_disagreement_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drift: str
) -> None:
    manifest, expected = _commit(_OPAQUE)
    root = tmp_path / "private"
    _put(_path(root, expected), _OPAQUE)
    sys_read = os.read

    def unstable(fd: int, maximum: int) -> bytes:
        if drift == "early EOF" and maximum > 4:
            return b""
        if drift == "excess tail" and maximum == 1:
            return b"x"
        return sys_read(fd, maximum)

    monkeypatch.setattr(native.os, "read", unstable)
    with pytest.raises(NativeModelEvidenceRefused, match="changed while verifying"):
        inspect_native_model(root, manifest=manifest, expected=expected)
