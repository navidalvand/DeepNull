"""Synthetic market artifact and generated calendar cues used only for offline QA."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from deepnull.domain.forecast import Direction
from deepnull.features.fixture_dataset import write_fixture_dataset
from deepnull.models import (
    CatBoostConfig,
    CatBoostVariant,
    FeatureColumn,
    FeatureFamily,
    FeatureMatrix,
    TrainingMatrix,
    fit_catboost,
)
from deepnull.news.aggregate import WINDOWS_MINUTES, CoverageState
from deepnull.storage.manifests import DataMode, canonical_json
from deepnull.storage.parquet import DatasetArtifact, FeatureRecord, read_verified_dataset
from deepnull.training import benchmark_news_fixture as suite
from deepnull.training.benchmark_fixture import FixtureBenchmarkError, run_fixture_benchmark

_CODE = "a" * 40


@pytest.fixture(scope="module")
def artifact(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, DatasetArtifact]:
    for module in ("catboost", "polars", "sklearn"):
        pytest.importorskip(module)
    root = tmp_path_factory.mktemp("fixture-news-dev")
    return root, write_fixture_dataset(root, _CODE)


def test_native_e03_and_e02_reproduce_on_exact_core_dev_origins(
    artifact: tuple[Path, DatasetArtifact],
) -> None:
    root, dataset = artifact
    report = suite.run_news_fixture_benchmark(root, dataset.dataset_id, code_commit=_CODE)
    assert canonical_json(report) == canonical_json(
        suite.run_news_fixture_benchmark(root, dataset.dataset_id, code_commit=_CODE)
    )
    baseline = run_fixture_benchmark(root, dataset.dataset_id, code_commit=_CODE)
    assert report["split_sha256"] == baseline["split_sha256"]
    assert [row["validation"] for row in report["folds"]] == [
        row["validation"] for row in baseline["folds"]
    ]
    assert [row["train"] for row in report["folds"]] == [row["train"] for row in baseline["folds"]]
    assert report["matched_development_oof"]["E02"] == baseline["development_oof"]["catboost_cross"]
    assert (
        report["non_overlapping_development_oof"]["E02"]
        == baseline["non_overlapping_development_oof"]["catboost_cross"]
    )
    assert report["feature_order"]["E03"] == (
        *report["feature_order"]["E02"],
        *(f.name for f in suite._FIELDS),
    )
    pairs = report["paired_fixture_day_bootstrap"]
    assert pairs["reference"] == "E02" and pairs["candidate"] == "E03"
    assert pairs["n_matched_origins"] == pairs["n_origins"] > pairs["n_sessions"] >= 2
    assert pairs["replicates_used"] == 512 and pairs["lower"] <= pairs["upper"]
    assert pairs["n_missing_pairs"] == 0
    assert set(report["matched_development_oof"]) == {"E02", "E03"}
    for score in report["matched_development_oof"].values():
        assert score["probability_scored"] == pairs["n_origins"]
        assert score["log_loss"] >= 0 and score["policy"]["selected"] == 0
    for score in report["non_overlapping_development_oof"].values():
        assert 0 < score["probability_scored"] < pairs["n_origins"]
    for counts in report["fixture_news_validation_window_counts"].values():
        assert sum(counts.values()) == pairs["n_origins"]
        assert all(counts[status] > 0 for status in ("COMPLETE", "PARTIAL", "UNAVAILABLE"))
    assert suite._digest(report["news_feature_manifest"]) == report["news_feature_manifest_sha256"]
    assert (
        report["news_feature_manifest"]["algorithm"] == "UTC_ONLY_NOT_DERIVED_FROM_MARKET_OR_LABELS"
    )
    assert (
        report["fixture_artifact_read_scope"] == "WHOLE_SYNTHETIC_ARTIFACT_INCLUDING_TAIL_VALIDATED"
    )
    assert report["synthetic_tail_payload_consumed_by_harness"] is False
    assert report["authentic_locked_holdout_read"] is False
    assert report["publication_mode"] == "COLLECT_ONLY" and report["status"] == "RESEARCH_ONLY"
    assert all(
        report[k] is False
        for k in (
            "holdout_scored",
            "calibration_scored",
            "market_claim_permitted",
            "real_news_used",
            "admitted",
            "model_artifact_written",
        )
    )


def test_synthetic_news_record_boundary_and_future_perturbation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    day = date(2025, 1, 2)
    events = suite._calendar_events(day)
    first, future = events[0], events[-1]
    before = first.recorded_at - timedelta(microseconds=1)
    assert suite._fixture_news_row(before).lineage == ()
    after = suite._fixture_news_row(first.recorded_at)
    assert (
        after.lineage
        and after.lineage[0][:2] == first.event_key
        and first.recorded_at < future.recorded_at
    )
    schedule = suite._calendar_events
    monkeypatch.setattr(
        suite,
        "_calendar_events",
        lambda d: (
            (first, replace(future, recorded_at=future.recorded_at + timedelta(hours=8)))
            if d == day
            else schedule(d)
        ),
    )
    assert suite._fixture_news_row(first.recorded_at) == after


@pytest.mark.parametrize(
    ("hour", "minute", "coverage", "flags"),
    [
        (12, 30, CoverageState.UNAVAILABLE, (0, 0)),
        (9, 0, CoverageState.PARTIAL, (0, 1)),
    ],
)
def test_unknown_or_partial_windows_never_become_zero_counts(
    hour: int, minute: int, coverage: CoverageState, flags: tuple[int, int]
) -> None:
    row = suite._fixture_news_row(datetime(2025, 1, 2, hour, minute, tzinfo=UTC))
    assert row.coverage == (coverage,) * len(WINDOWS_MINUTES)
    stride = len(suite._FIELDS) // len(WINDOWS_MINUTES)
    for i in range(0, len(row.values), stride):
        assert row.values[i : i + 2] == flags
        assert row.values[i + 2 : i + stride] == (None,) * (stride - 2)
    assert row.lineage == ()


def test_empty_complete_fixture_feed_is_allowed_to_be_observed_zero() -> None:
    row = suite._fixture_news_row(datetime(2025, 1, 2, 7, 30, tzinfo=UTC))
    assert row.coverage == (CoverageState.COMPLETE,) * len(WINDOWS_MINUTES)
    assert row.values[:4] == (1, 0, 0, 0) and row.lineage == ()


def test_no_sealed_features_or_labels_reach_models_or_news_generator(
    artifact: tuple[Path, DatasetArtifact],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, dataset = artifact
    _, rows = read_verified_dataset(root, mode=DataMode.FIXTURE, dataset_id=dataset.dataset_id)
    tail = (len(rows) * 20 + 99) // 100
    horizon = rows[-tail].origin_utc

    class HeldOut(FeatureRecord):
        def __getattribute__(self, name: str) -> object:
            if name in {"features", "label"}:
                pytest.fail("sealed holdout payload entered the benchmark")
            return super().__getattribute__(name)

    guarded = tuple(
        HeldOut(
            origin_utc=r.origin_utc,
            mode=r.mode,
            features={},
            snapshot_sha256=r.snapshot_sha256,
            source_ids=r.source_ids,
        )
        for r in rows[-tail:]
    )
    monkeypatch.setattr(
        suite, "read_verified_dataset", lambda *args, **kwargs: (dataset, rows[:-tail] + guarded)
    )
    seen: list[datetime] = []
    generator = suite._fixture_news_row

    def generate(at: datetime):
        assert at < horizon
        seen.append(at)
        return generator(at)

    monkeypatch.setattr(suite, "_fixture_news_row", generate)
    report = suite.run_news_fixture_benchmark(root, dataset.dataset_id, code_commit=_CODE)
    assert len(set(seen)) == report["news_feature_rows"]
    assert (
        max(seen).isoformat().replace("+00:00", "Z")
        < report["split_manifest"]["calibration"]["raw_start"]
    )
    assert report["split_manifest"]["sealed_holdout"]["count"] == len(guarded)


def test_mixed_or_unknown_provenance_never_reaches_estimator(
    artifact: tuple[Path, DatasetArtifact], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, dataset = artifact
    _, rows = read_verified_dataset(root, mode=DataMode.FIXTURE, dataset_id=dataset.dataset_id)
    bad = (*rows[:-1], replace(rows[-1], mode=DataMode.AUTHENTIC))
    monkeypatch.setattr(suite, "read_verified_dataset", lambda *a, **k: (dataset, bad))
    monkeypatch.setattr(
        suite, "fit_catboost", lambda *a, **k: pytest.fail("train on unverified data")
    )
    with pytest.raises(FixtureBenchmarkError, match="verified synthetic"):
        suite.run_news_fixture_benchmark(root, dataset.dataset_id, code_commit=_CODE)
    with pytest.raises(FixtureBenchmarkError, match="Git commit SHA"):
        suite.run_news_fixture_benchmark(root, dataset.dataset_id, code_commit="HEAD")


def test_e03_requires_news_and_previous_variants_keep_their_projection() -> None:
    pytest.importorskip("catboost")
    columns = (
        FeatureColumn("gold_price", FeatureFamily.GOLD),
        FeatureColumn("usd_price", FeatureFamily.CROSS_MARKET),
        FeatureColumn("news_clusters", FeatureFamily.NEWS),
    )
    x = tuple((float(i), float(i + 1), float(i % 2)) for i in range(9))
    training = TrainingMatrix(FeatureMatrix(columns, x), tuple(Direction) * 3)
    config = CatBoostConfig(iterations=2, depth=2)
    for variant, expected in (
        (CatBoostVariant.GOLD_ONLY, ("gold_price",)),
        (CatBoostVariant.CROSS_MARKET, ("gold_price", "usd_price")),
        (CatBoostVariant.CROSS_MARKET_NEWS, ("gold_price", "usd_price", "news_clusters")),
    ):
        assert fit_catboost(training, variant, config).feature_names == expected
    no_news = TrainingMatrix(
        FeatureMatrix(columns[:-1], tuple(row[:-1] for row in x)), tuple(Direction) * 3
    )
    with pytest.raises(ValueError, match="missing required feature family"):
        fit_catboost(no_news, CatBoostVariant.CROSS_MARKET_NEWS, config)
