"""Rehearse file-only recovery of a freshly trained synthetic CPU CatBoost model.

The receipt is test evidence, not a signed/admitted release bundle. No dataset,
calibrator, model pointer, database, calendar, configuration or deployment is
restored here. Only this test's own independently pinned bytes can be loaded.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import platform
import stat
from dataclasses import asdict, dataclass, replace
from importlib.metadata import version
from importlib.resources import files
from pathlib import Path
from typing import Final

import pytest

from deepnull.domain.observations import DataOrigin
from deepnull.models import catboost
from deepnull.models.baseline import (
    CLASS_ORDER,
    FeatureColumn,
    FeatureFamily,
    FeatureMatrix,
    TrainingMatrix,
)
from deepnull.models.registry_policy import BundleManifest, Scope, Track
from deepnull.storage.local_evidence import read_pinned_report
from deepnull.storage.manifests import canonical_json
from deepnull.storage.native_model_evidence import (
    NativeModelCommitment,
    NativeModelEvidenceRefused,
    NativeModelRole,
    inspect_native_model,
)
from deepnull.storage.registry_evidence import (
    RegistryEvidenceRefused,
    RegistryEvidenceRole,
    read_registry_evidence,
)

_COLUMNS: Final = (
    FeatureColumn("gold_return_60m", FeatureFamily.GOLD),
    FeatureColumn("gold_velocity_30m", FeatureFamily.GOLD),
)
_VARIANT: Final = catboost.CatBoostVariant.GOLD_ONLY
_CONFIG: Final = catboost.CatBoostConfig(depth=3, iterations=12, seed=2036, threads=1)
_SCOPE: Final = Scope(grid_minutes=30, track=Track.MARKET_ONLY)
_PARITY: Final = FeatureMatrix(
    _COLUMNS,
    ((-0.0071, -0.0031), (-0.00015, 0.00017), (0.0083, 0.0043), (0.00033, None)),
)


@dataclass(frozen=True)
class _FileProof:
    relative: Path
    sha256: str
    size_bytes: int


@dataclass(frozen=True)
class _Recovery:
    original: Path
    archive: Path
    trained: catboost.CatBoostEstimator
    manifest: BundleManifest
    expected: NativeModelCommitment
    receipt: _FileProof
    model: _FileProof
    training_rows: int


class _RecoveryRefused(ValueError):
    """The test-local receipt does not agree with the exact recovery evidence."""


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _training() -> TrainingMatrix:
    # Explicit software inputs and labels, never financial observations/ground
    # truth. Nothing from the held-aside inference rows is fitted or scored.
    offsets = (0.006, 0.0, -0.006)
    rows = tuple(
        (offset + turn * 0.00004, offset / 2 - turn * 0.00002)
        for turn in range(12)
        for offset in offsets
    )
    assert set(rows).isdisjoint(_PARITY.rows)
    return TrainingMatrix(FeatureMatrix(_COLUMNS, rows), CLASS_ORDER * 12)


def _contract() -> dict[str, object]:
    return {
        "schema": "deepnull.fixture-native-recovery-feature-contract.v1",
        "variant": _VARIANT.value,
        "type": "ordered-finite-numeric-or-missing",
        "columns": [{"name": value.name, "family": value.family.value} for value in _COLUMNS],
        "class_order": [value.value for value in CLASS_ORDER],
    }


def _private(path: Path) -> Path:
    path.mkdir(mode=0o700)
    assert stat.S_IMODE(path.lstat().st_mode) == 0o700
    return path


def _write(path: Path, payload: bytes) -> None:
    with path.open("xb") as handle:
        handle.write(payload)
        handle.flush()
        os.fchmod(handle.fileno(), 0o400)
        os.fsync(handle.fileno())


def _stage(root: Path, proof: _FileProof, payload: bytes) -> Path:
    # Only the two producer-selected fixed layouts are ever staged. Never
    # interpret a restored receipt as instructions for extracting members.
    destination = root
    for part in proof.relative.parts[:-1]:
        destination = _private(destination / part)
    path = destination / proof.relative.name
    assert (len(payload), _sha(payload)) == (proof.size_bytes, proof.sha256)
    _write(path, payload)
    return path


def _checked_file(root: Path, proof: _FileProof) -> bytes:
    info = (root / proof.relative).lstat()
    assert stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    assert info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o400
    raw = read_pinned_report(root / proof.relative, proof.sha256)
    assert len(raw) == info.st_size == proof.size_bytes
    return raw


def _copy(source: Path, target: Path, recovery: _Recovery) -> None:
    for proof in (recovery.receipt, recovery.model):
        _stage(target, proof, _checked_file(source, proof))


def _assert_disjoint(*paths: Path) -> None:
    entries = [path.lstat() for path in paths]
    assert len({(entry.st_dev, entry.st_ino) for entry in entries}) == len(paths)


@pytest.fixture(scope="module")
def recovery(tmp_path_factory: pytest.TempPathFactory) -> _Recovery:
    pytest.importorskip("catboost")
    data = _training()
    trained = catboost.fit_catboost(data, _VARIANT, _CONFIG)
    native = trained.native_bytes()
    model_sha = _sha(native)
    contract = _contract()
    build = {
        "engine": "CatBoost",
        "catboost": version("catboost"),
        "python": platform.python_version(),
        "machine": platform.machine(),
        "device": "CPU",
        "config": asdict(_CONFIG),
        "native_recipe_sha256": _sha(files("deepnull.models").joinpath("catboost.py").read_bytes()),
    }
    dataset_sha = _sha(canonical_json({"rows": data.features.rows, "labels": data.labels}))
    feature_sha = _sha(canonical_json(contract))
    excluded = {"calibration": "NOT_RUN", "policy": "NOT_ATTACHED", "preregistration": "NOT_RUN"}

    def not_present(key: str) -> str:
        # BundleManifest is the existing typed checksum scope. These distinct
        # sentinels deliberately assert absence, not missing approval evidence.
        return _sha(
            canonical_json(["deepnull.fixture-native-recovery-exclusion.v1", key, excluded[key]])
        )

    manifest = BundleManifest(
        scope=_SCOPE,
        origin=DataOrigin.FIXTURE,
        research_only=True,
        model_sha256=model_sha,
        feature_sha256=feature_sha,
        data_sha256=dataset_sha,
        build_sha256=_sha(canonical_json(build)),
        calibration_sha256=not_present("calibration"),
        policy_sha256=not_present("policy"),
        preregistration_sha256=not_present("preregistration"),
    )
    expected = NativeModelCommitment(
        role=NativeModelRole.ORIGINAL_CATBOOST_CBM,
        scope=_SCOPE,
        origin=manifest.origin,
        bundle_sha256=manifest.sha256,
        model_sha256=model_sha,
    )
    model = _FileProof(
        Path(expected.role.value, "fixture", expected.bundle_sha256, f"{model_sha}.cbm"),
        model_sha,
        len(native),
    )
    receipt_bytes = canonical_json(
        {
            "schema": "deepnull.fixture-native-recovery-receipt.v1",
            "purpose": "SYNTHETIC_SOFTWARE_VERIFICATION_ONLY",
            "data_mode": "FIXTURE",
            "research_only": True,
            "serving_eligible": False,
            "scope": _SCOPE.key,
            "bundle_sha256": manifest.sha256,
            "build": build,
            "build_sha256": manifest.build_sha256,
            "feature_contract": contract,
            "feature_contract_sha256": feature_sha,
            "synthetic_training_sha256": dataset_sha,
            "synthetic_training_rows": len(data.labels),
            "held_aside_inputs_sha256": _sha(canonical_json(_PARITY.rows)),
            "held_aside_rows": len(_PARITY.rows),
            "model": {"format": "CBM", "sha256": model_sha, "size_bytes": model.size_bytes},
            "excluded": excluded,
        }
    )
    receipt_sha = _sha(receipt_bytes)
    receipt = _FileProof(
        Path(RegistryEvidenceRole.RECEIPT.value, receipt_sha), receipt_sha, len(receipt_bytes)
    )
    parent = tmp_path_factory.mktemp("isolated-fixture-native-model")
    original, archive = (_private(parent / name) for name in ("original", "archive"))
    state = _Recovery(
        original, archive, trained, manifest, expected, receipt, model, len(data.labels)
    )
    _stage(original, receipt, receipt_bytes)
    _stage(original, model, native)
    _copy(original, archive, state)
    return state


def _verified_model(root: Path, state: _Recovery) -> catboost.CatBoostEstimator:
    # Commitments stay with the trusted producer fixture, not the recovered
    # directory. Check both kinds of object before asking CatBoost to parse.
    receipt = read_registry_evidence(
        root, role=RegistryEvidenceRole.RECEIPT, expected_sha256=state.receipt.sha256
    )
    document = json.loads(receipt)
    if (
        len(receipt) != state.receipt.size_bytes
        or canonical_json(document) != receipt
        or document["bundle_sha256"] != state.manifest.sha256
        or document["feature_contract"] != _contract()
        or document["feature_contract_sha256"] != state.manifest.feature_sha256
        or document["model"]
        != {
            "format": "CBM",
            "sha256": state.model.sha256,
            "size_bytes": state.model.size_bytes,
        }
    ):
        raise _RecoveryRefused("Recovered fixture receipt differs from the original commitment")
    evidence = inspect_native_model(root, manifest=state.manifest, expected=state.expected)
    if evidence.deserialized or evidence.size_bytes != state.model.size_bytes:
        raise _RecoveryRefused("Recovered fixture model size differs from the original commitment")
    # Revalidate the exact immutably pinned bytes after metadata verification.
    # This file is the trusted test producer's original, not unchecked CBM input.
    payload = read_pinned_report(root / state.model.relative, state.model.sha256)
    if len(payload) != evidence.size_bytes:
        raise _RecoveryRefused("Recovered fixture model byte count changed after inspection")
    return catboost.load_native(
        payload,
        expected_sha256=state.model.sha256,
        schema=_COLUMNS,
        variant=_VARIANT,
        threads=_CONFIG.threads,
    )


def test_trusted_cpu_cbm_restore_matches_file_and_inference_contract(
    recovery: _Recovery, tmp_path: Path
) -> None:
    restored = _private(tmp_path / "restored")
    _copy(recovery.archive, restored, recovery)
    roots = (recovery.original, recovery.archive, restored)
    _assert_disjoint(*roots)
    expected_members = {recovery.receipt.relative, recovery.model.relative}
    for root in roots:
        assert {
            path.relative_to(root) for path in root.rglob("*") if path.is_file()
        } == expected_members
        assert not (root / "native-models" / "authentic").exists()
    for proof in (recovery.receipt, recovery.model):
        _assert_disjoint(*(root / proof.relative.parent for root in roots))
        _assert_disjoint(*(root / proof.relative for root in roots))
        original, archived, copied = (_checked_file(root, proof) for root in roots)
        assert original == archived == copied

    original_model = _verified_model(recovery.original, recovery)
    offline = recovery.original.with_name("original-offline")
    recovery.original.rename(offline)
    try:
        assert not recovery.original.exists()
        restored_model = _verified_model(restored, recovery)
    finally:
        offline.rename(recovery.original)

    expected_names = tuple(column.name for column in _COLUMNS)
    assert original_model.feature_names == restored_model.feature_names == expected_names
    probas = restored_model.predict_proba(_PARITY)
    logits = restored_model.predict_logits(_PARITY)
    assert (
        probas == original_model.predict_proba(_PARITY) == recovery.trained.predict_proba(_PARITY)
    )
    assert (
        logits == original_model.predict_logits(_PARITY) == recovery.trained.predict_logits(_PARITY)
    )
    assert len(probas) == len(logits) == len(_PARITY.rows)
    assert len(set(probas)) > 1
    for p, raw in zip(probas, logits, strict=True):
        assert len(p) == 3 and all(math.isfinite(value) for value in raw.values())
        assert all(0 <= value <= 1 for value in p) and math.isclose(
            math.fsum(p), 1.0, abs_tol=1e-12
        )
    with pytest.raises(ValueError, match="schema or order"):
        restored_model.predict_proba(
            FeatureMatrix(tuple(reversed(_COLUMNS)), tuple(row[::-1] for row in _PARITY.rows))
        )

    print(
        "DEEPNULL_FIXTURE_MODEL_RESTORE "
        + canonical_json(
            {
                "schema": "deepnull.fixture-model-restore-witness.v1",
                "scope": "FIXTURE_CBM_AND_RECEIPT_ONLY",
                "catboost": version("catboost"),
                "python": platform.python_version(),
                "device": "CPU",
                "threads": _CONFIG.threads,
                "fixture_bundle_sha256": recovery.manifest.sha256,
                "feature_contract_sha256": recovery.manifest.feature_sha256,
                "native_recipe_sha256": _sha(
                    files("deepnull.models").joinpath("catboost.py").read_bytes()
                ),
                "native_file_sha256": recovery.model.sha256,
                "native_file_size_bytes": recovery.model.size_bytes,
                "receipt_sha256": recovery.receipt.sha256,
                "receipt_size_bytes": recovery.receipt.size_bytes,
                "training_rows": recovery.training_rows,
                "held_aside_rows": len(_PARITY.rows),
                "class_order": [value.value for value in CLASS_ORDER],
                "ordered_features": expected_names,
                "source_archive_restored_distinct": True,
                "original_path_unavailable_during_restore_check": True,
                "exact_byte_parity": True,
                "exact_raw_probability_and_logit_parity": True,
                "calibration_or_skill_claim": False,
            }
        ).decode("ascii")
    )


@pytest.mark.parametrize(
    "damage",
    ["wrong-size", "same-size", "symlink", "nonregular", "receipt-pin", "receipt-modified"],
)
def test_failed_native_fixture_recovery_never_invokes_deserializer(
    recovery: _Recovery, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    root = _private(tmp_path / "refused")
    _copy(recovery.archive, root, recovery)
    item = root / recovery.model.relative
    pin = recovery.receipt.sha256
    if damage == "receipt-pin":
        state = replace(recovery, receipt=replace(recovery.receipt, sha256="f" * 64))
        assert state.receipt.sha256 != pin
    elif damage == "receipt-modified":
        state = recovery
        receipt_path = root / state.receipt.relative
        raw = _checked_file(root, state.receipt)
        receipt_path.unlink()
        # A same-size edit at the intact trusted lookup path must fail its digest,
        # not merely fail to find a differently named object.
        _write(receipt_path, raw.replace(b"SYNTHETIC_SOFTWARE", b"SYNTHETIC_HARDWARE", 1))
        assert receipt_path.stat().st_size == state.receipt.size_bytes
    else:
        state = recovery
        if damage in ("wrong-size", "same-size"):
            raw = _checked_file(root, recovery.model)
            item.unlink()
            _write(
                item,
                raw[:-1] if damage == "wrong-size" else raw[:-1] + bytes([raw[-1] ^ 1]),
            )
        elif damage == "symlink":
            item.unlink()
            item.symlink_to(recovery.archive / recovery.model.relative)
        else:
            assert damage == "nonregular"
            item.unlink()
            item.mkdir(mode=0o700)

    def never_load(*args: object, **kwargs: object) -> catboost.CatBoostEstimator:
        pytest.fail("unverified restoration reached native deserialization")

    monkeypatch.setattr(catboost, "load_native", never_load)
    expected_error = (
        RegistryEvidenceRefused if damage.startswith("receipt-") else NativeModelEvidenceRefused
    )
    diagnostic = {
        "wrong-size": "digest does not match",
        "same-size": "digest does not match",
        "receipt-modified": "checksum disagrees",
    }.get(damage, "missing or unsafe")
    with pytest.raises(expected_error, match=diagnostic):
        _verified_model(root, state)
    for proof in (recovery.receipt, recovery.model):
        _checked_file(recovery.archive, proof)
