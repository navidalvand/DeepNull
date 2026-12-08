"""QA artifacts and metrics never leave the fixture lane."""

import hashlib
from dataclasses import replace
from pathlib import Path

import pytest

from deepnull.domain.forecast import Direction, Probabilities
from deepnull.features.fixture_dataset import write_fixture_dataset
from deepnull.storage.manifests import DataMode, canonical_json
from deepnull.storage.parquet import DatasetArtifact, FeatureRecord, read_verified_dataset
from deepnull.training import benchmark_fixture
from deepnull.training.benchmark_fixture import (
    SEED,
    FixtureBenchmarkError,
    Matrix,
    Predictor,
    Recipe,
    run_fixture_benchmark,
)

_CODE = "a" * 40
_KEYS = {
    "prior": "E00",
    "persistence": "E00",
    "logistic": "E00",
    "economic_reference": "E00",
    "catboost_gold": "E01",
    "catboost_cross": "E02",
}


@pytest.fixture
def artifact(tmp_path: Path) -> DatasetArtifact:
    pytest.importorskip("polars")
    pytest.importorskip("catboost")
    pytest.importorskip("sklearn")
    return write_fixture_dataset(tmp_path, _CODE)


def _forbidden_trainer(*args: object, **kwargs: object) -> Predictor:
    pytest.fail("No estimator should see an unverified dataset")


def _trainer(recipe: Recipe, x: Matrix, y: tuple[Direction, ...], *, seed: int) -> Predictor:
    assert recipe.key in _KEYS and len(x) == len(y) and seed == SEED
    assert all(len(row) == len(recipe.fields) for row in x)
    return lambda rows: (Probabilities(0.7, 0.1, 0.2),) * len(rows)


def test_native_fixture_run_is_reproducible_and_uses_same_oof_origins(
    tmp_path: Path, artifact: DatasetArtifact
) -> None:
    report = run_fixture_benchmark(tmp_path, artifact.dataset_id, code_commit=_CODE)
    assert canonical_json(report) == canonical_json(
        run_fixture_benchmark(tmp_path, artifact.dataset_id, code_commit=_CODE)
    )
    assert report["data_mode"] == "FIXTURE" and report["publication_mode"] == "COLLECT_ONLY"
    assert report["status"] == "RESEARCH_ONLY"
    assert all(
        report[k] is False
        for k in (
            "holdout_scored",
            "calibration_scored",
            "market_claim_permitted",
            "model_artifact_written",
            "admitted",
        )
    )
    assert report["class_order"] == ["UP", "FLAT", "DOWN"]
    assert {row["key"]: row["experiment"] for row in report["candidates"]} == _KEYS
    assert report["dataset_id"] == artifact.dataset_id
    assert report["labels_sha256"] == artifact.manifest.label_file.sha256
    assert report["features_sha256"] == artifact.manifest.feature_file.sha256
    assert (
        report["split_sha256"]
        == hashlib.sha256(canonical_json(report["split_manifest"])).hexdigest()
    )
    folds = report["folds"]
    assert len(folds) == 5
    assert all(
        fold["train"]["through"] < fold["validation"]["from"]
        and fold["validation"]["through"] < report["split_manifest"]["sealed_holdout"]["first"]
        for fold in folds
    )
    all_scores = report["development_oof"]
    nonoverlap = report["non_overlapping_development_oof"]
    assert set(all_scores) == set(nonoverlap) == set(_KEYS)
    sizes = {score["probability_scored"] for score in all_scores.values()}
    short_sizes = {score["probability_scored"] for score in nonoverlap.values()}
    assert len(sizes) == len(short_sizes) == 1
    assert 0 < short_sizes.pop() < sizes.pop()
    assert all(score["policy"]["selected"] == 0 for score in all_scores.values())
    assert all(score["log_loss"] is not None for score in all_scores.values())
    assert all(p.is_dir() for p in (tmp_path / "features").iterdir())
    assert tuple(p.name for p in tmp_path.iterdir()) == ("features",)


def test_holdout_value_and_label_access_are_forbidden_at_harness_boundary(
    tmp_path: Path, artifact: DatasetArtifact, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, rows = read_verified_dataset(tmp_path, mode=DataMode.FIXTURE, dataset_id=artifact.dataset_id)

    # Share immutable origin IDs, but any access to reserved payloads inside the
    # benchmark itself fails the test independently of downstream fit logic.
    class GuardedRecord(FeatureRecord):
        def __getattribute__(self, attr: str) -> object:
            if attr in {"features", "label"}:
                pytest.fail("Benchmark inspected reserved holdout values")
            return object.__getattribute__(self, attr)

    holdout = (len(rows) * 20 + 99) // 100
    guarded = tuple(
        GuardedRecord(
            origin_utc=row.origin_utc,
            mode=row.mode,
            features={},
            snapshot_sha256=row.snapshot_sha256,
            source_ids=row.source_ids,
        )
        for row in rows[-holdout:]
    )
    monkeypatch.setattr(
        benchmark_fixture,
        "read_verified_dataset",
        lambda *a, **k: (artifact, rows[:-holdout] + guarded),
    )
    report = run_fixture_benchmark(
        tmp_path, artifact.dataset_id, code_commit=_CODE, trainer=_trainer
    )
    assert report["split_manifest"]["sealed_holdout"]["count"] == len(guarded)
    assert report["holdout_scored"] is False


def test_rejects_replaced_bytes_without_running_model(
    tmp_path: Path, artifact: DatasetArtifact
) -> None:
    victim = tmp_path / artifact.relative_directory / "labels.parquet"
    victim.chmod(0o600)
    with victim.open("ab") as file:
        file.write(b"changed")
    victim.chmod(0o400)
    with pytest.raises(FixtureBenchmarkError, match="verified fixture"):
        run_fixture_benchmark(
            tmp_path, artifact.dataset_id, code_commit=_CODE, trainer=_forbidden_trainer
        )


def test_does_not_read_authentic_namespace(tmp_path: Path, artifact: DatasetArtifact) -> None:
    fixture = tmp_path / "features" / "fixture"
    fixture.rename(fixture.with_name("authentic"))
    with pytest.raises(FixtureBenchmarkError, match="verified fixture"):
        run_fixture_benchmark(
            tmp_path, artifact.dataset_id, code_commit=_CODE, trainer=_forbidden_trainer
        )


def test_wrong_origin_rejected_in_memory(
    tmp_path: Path, artifact: DatasetArtifact, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, rows = read_verified_dataset(tmp_path, mode=DataMode.FIXTURE, dataset_id=artifact.dataset_id)
    altered = (replace(rows[0], mode=DataMode.AUTHENTIC), *rows[1:])
    monkeypatch.setattr(
        benchmark_fixture, "read_verified_dataset", lambda *a, **k: (artifact, altered)
    )
    with pytest.raises(FixtureBenchmarkError, match="Only verified fixture artifacts"):
        run_fixture_benchmark(
            tmp_path, artifact.dataset_id, code_commit=_CODE, trainer=_forbidden_trainer
        )


def test_wrong_prediction_denominator_fails_instead_of_skipping_candidates(
    tmp_path: Path, artifact: DatasetArtifact
) -> None:
    def short(*args: object, **kwargs: object) -> Predictor:
        return lambda rows: ()

    with pytest.raises(FixtureBenchmarkError, match="identical development origins"):
        run_fixture_benchmark(tmp_path, artifact.dataset_id, code_commit=_CODE, trainer=short)


def test_code_provenance_must_be_a_git_sha(tmp_path: Path, artifact: DatasetArtifact) -> None:
    with pytest.raises(FixtureBenchmarkError, match="Git commit SHA"):
        run_fixture_benchmark(
            tmp_path, artifact.dataset_id, code_commit="HEAD", trainer=_forbidden_trainer
        )


def test_mislabeled_development_observation_is_not_trained(
    tmp_path: Path, artifact: DatasetArtifact, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, rows = read_verified_dataset(tmp_path, mode=DataMode.FIXTURE, dataset_id=artifact.dataset_id)
    row = rows[0]
    assert row.label is not None
    bad = replace(
        row,
        label=replace(
            row.label,
            direction=Direction.UP if row.label.direction is not Direction.UP else Direction.DOWN,
        ),
    )
    monkeypatch.setattr(
        benchmark_fixture, "read_verified_dataset", lambda *a, **k: (artifact, (bad, *rows[1:]))
    )
    with pytest.raises(FixtureBenchmarkError, match="pinned log-return policy"):
        run_fixture_benchmark(
            tmp_path, artifact.dataset_id, code_commit=_CODE, trainer=_forbidden_trainer
        )
