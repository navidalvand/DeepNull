"""QA artifacts and metrics never leave the fixture lane."""

import hashlib
from dataclasses import replace
from pathlib import Path

import pytest

from deepnull.clock import utc_iso
from deepnull.domain.forecast import Direction, ForecastStatus, Probabilities
from deepnull.evaluation.metrics import Eligibility, EvaluationSlot, Resolution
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
    assert report["schema_version"] == 2
    policy = report["comparison_policy"]
    assert policy["reference"] == "prior"
    assert policy["block_id"] == "FIXTURE_UTC_DAY_ONLY_NOT_AUTHENTIC_MARKET_SESSION"
    assert report["comparison_policy_sha256"] == hashlib.sha256(canonical_json(policy)).hexdigest()
    for key, scored in (
        ("paired_development_oof", all_scores),
        ("paired_non_overlapping_development_oof", nonoverlap),
    ):
        paired = report[key]
        assert set(paired["comparisons"]) == set(_KEYS)
        assert paired["n_eligible_origins"] == scored["prior"]["probability_scored"]
        assert sum(paired["actual_class_counts"].values()) == paired["n_eligible_origins"]
        assert sum(paired["fixture_day_block_counts"].values()) == paired["n_eligible_origins"]
        assert all(day.startswith("fixture-utc-day:") for day in paired["fixture_day_block_counts"])
        assert len(paired["block_membership_sha256"]) == 64
        for model, result in paired["comparisons"].items():
            assert (
                result["n_origins"]
                == result["n_eligible_origins"]
                == scored[model]["probability_scored"]
            )
            assert result["n_missing_pairs"] == 0
            assert result["n_sessions"] == len(paired["fixture_day_block_counts"])
            assert (
                result["n_sessions"] >= 2 and result["interval_status"] == "COMPUTED_FIXTURE_ONLY"
            )
            assert (
                result["lower"] <= result["upper"]
                and result["replicates_used"] == policy["replicates"]
            )
            assert result["candidate_loss"] == scored[model]["log_loss"]
            assert result["control_loss"] == scored["prior"]["log_loss"]
            assert result["mean_log_loss_gain"] == pytest.approx(
                result["control_loss"] - result["candidate_loss"]
            )
        prior = paired["comparisons"]["prior"]
        assert prior["lower"] == prior["upper"] == prior["mean_log_loss_gain"] == 0
    regimes = report["regime_development_oof"]
    assert set(regimes) == {"LOW_PROXY", "HIGH_PROXY", "UNKNOWN"}
    assert all(group["n_eligible_origins"] > 0 for group in regimes.values())
    assert (
        sum(group["n_eligible_origins"] for group in regimes.values())
        == all_scores["prior"]["probability_scored"]
    )
    for group in regimes.values():
        assert sum(group["actual_class_counts"].values()) == group["n_eligible_origins"]
        assert set(group["scores"]) == set(_KEYS)
        assert all(
            result["n_eligible_origins"]
            == result["n_probability_scored"]
            == group["n_eligible_origins"]
            and result["n_predictions_missing"] == 0
            for result in group["scores"].values()
        )
    for fold in folds:
        assert (
            fold["regime"]["training_nonnull"] + fold["regime"]["training_missing"]
            == fold["train"]["row_count"]
        )
        assert sum(fold["regime"]["validation_counts"].values()) == fold["validation"]["row_count"]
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


def test_validation_only_changes_cannot_refit_its_regime_threshold(
    tmp_path: Path, artifact: DatasetArtifact, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = run_fixture_benchmark(
        tmp_path, artifact.dataset_id, code_commit=_CODE, trainer=_trainer
    )
    fold = report["folds"][0]
    before = fold["regime"]
    _, rows = read_verified_dataset(tmp_path, mode=DataMode.FIXTURE, dataset_id=artifact.dataset_id)
    sentinel = next(
        row
        for row in rows
        if fold["validation"]["from"] <= utc_iso(row.origin_utc) <= fold["validation"]["through"]
        and row.features["gold_return_60m"] is not None
        and abs(row.features["gold_return_60m"]) <= before["training_median"]
    )
    altered = tuple(
        replace(row, features=row.features | {"gold_return_60m": 5.0}) if row is sentinel else row
        for row in rows
    )
    monkeypatch.setattr(
        benchmark_fixture, "read_verified_dataset", lambda *a, **k: (artifact, altered)
    )
    changed = run_fixture_benchmark(
        tmp_path, artifact.dataset_id, code_commit=_CODE, trainer=_trainer
    )["folds"][0]["regime"]
    assert changed["training_median"] == before["training_median"]
    assert changed["training_nonnull"] == before["training_nonnull"]
    assert changed["validation_counts"]["LOW_PROXY"] == before["validation_counts"]["LOW_PROXY"] - 1
    assert (
        changed["validation_counts"]["HIGH_PROXY"] == before["validation_counts"]["HIGH_PROXY"] + 1
    )


def test_unfitted_regime_threshold_and_unscored_input_are_distinct(
    tmp_path: Path, artifact: DatasetArtifact
) -> None:
    _, rows = read_verified_dataset(tmp_path, mode=DataMode.FIXTURE, dataset_id=artifact.dataset_id)
    sample = next(row for row in rows if row.features["gold_return_60m"] is not None)
    missing = replace(sample, features=sample.features | {"gold_return_60m": None})
    threshold, count = benchmark_fixture._training_regime((missing,))
    assert threshold is None and count == 0
    assert benchmark_fixture._assign_regime(sample, threshold) == "UNKNOWN"
    assert benchmark_fixture._assign_regime(missing, 0.1) == "UNKNOWN"
    invalid = replace(sample, features=sample.features | {"gold_return_60m": float("inf")})
    with pytest.raises(FixtureBenchmarkError, match="regime feature"):
        benchmark_fixture._assign_regime(invalid, 0.1)


def test_matched_comparison_refuses_invalid_pairs_and_reports_too_few_blocks() -> None:
    first = EvaluationSlot(
        "o1",
        Eligibility.ELIGIBLE,
        Resolution.RESOLVED,
        Direction.UP,
        ForecastStatus.RESEARCH_ONLY,
        Probabilities(0.7, 0.2, 0.1),
    )
    good = {"prior": [first], "model": [first]}
    report = benchmark_fixture._paired_report(good, {"o1": "fixture-day"})["comparisons"]
    assert report["model"]["interval_status"] == "INSUFFICIENT_BLOCKS"
    assert report["model"]["lower"] is None and report["model"]["replicates_used"] == 0
    with pytest.raises(FixtureBenchmarkError, match="block identity"):
        benchmark_fixture._paired_report(good, {})
    with pytest.raises(FixtureBenchmarkError, match="identical origins"):
        benchmark_fixture._paired_report({"prior": [first], "model": []}, {"o1": "fixture-day"})
    for varied in (
        replace(first, origin_id="o2"),
        replace(first, actual=Direction.DOWN),
        replace(first, probabilities=None),
    ):
        with pytest.raises(FixtureBenchmarkError, match="identical resolved origins"):
            benchmark_fixture._paired_report(
                {"prior": [first], "model": [varied]}, {"o1": "fixture-day"}
            )
