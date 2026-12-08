"""Synthetic offline calibration only; no holdout inference or serving artifact."""

import json
from dataclasses import replace
from hashlib import sha256

import pytest

from deepnull.domain.forecast import Direction
from deepnull.features.fixture_dataset import write_fixture_dataset
from deepnull.models.catboost import CatBoostVariant
from deepnull.storage.manifests import DataMode, canonical_json
from deepnull.storage.parquet import FeatureRecord, read_verified_dataset
from deepnull.training import calibrate_fixture as harness
from deepnull.training.benchmark_fixture import run_fixture_benchmark
from deepnull.training.calibrate_fixture import FixtureCalibrationError, calibrate_fixture

_CODE = "a" * 40
_CAL_CODE = "c" * 40


@pytest.fixture(scope="module")
def source(tmp_path_factory):
    pytest.importorskip("polars")
    pytest.importorskip("catboost")
    pytest.importorskip("sklearn")
    root = tmp_path_factory.mktemp("fixture-calibration")
    artifact = write_fixture_dataset(root, _CODE)
    report = run_fixture_benchmark(root, artifact.dataset_id, code_commit=_CODE)
    return root, artifact, canonical_json(report)


def _call(
    source, *, payload=None, expected=None, variant=CatBoostVariant.GOLD_ONLY, code=_CAL_CODE
):
    root, artifact, receipt = source
    data = receipt if payload is None else payload
    digest = sha256(data).hexdigest() if expected is None else expected
    return calibrate_fixture(
        root,
        artifact.dataset_id,
        benchmark_report=data,
        benchmark_sha256=digest,
        experiment=variant,
        code_commit=code,
    )


@pytest.mark.parametrize("variant", [CatBoostVariant.GOLD_ONLY, CatBoostVariant.CROSS_MARKET])
def test_native_semantics_replay_exact_but_cbm_bytes_are_run_scoped(source, variant):
    root, artifact, receipt = source
    before = {str(p.relative_to(root)) for p in root.rglob("*")}
    r1 = _call(source, payload=receipt + b"\n", variant=variant)
    r2 = _call(source, payload=receipt + b"\n", variant=variant)
    doc = json.loads(r1.report_bytes)
    assert r1.report_sha256 == sha256(r1.report_bytes).hexdigest()
    assert r1.reproducibility_sha256 == r2.reproducibility_sha256 == doc["reproducibility_sha256"]
    assert (
        doc["calibration"]["calibration_samples_sha256"]
        == json.loads(r2.report_bytes)["calibration"]["calibration_samples_sha256"]
    )
    assert doc["model_sha256"] == r1.model_sha256 == doc["calibration"]["model_sha256"]
    assert doc["native_byte_reproducibility"] == "NOT_GUARANTEED_CATBOOST_EMBEDS_RUN_METADATA"
    assert doc["native_model_bytes"] > 0
    assert doc["data_mode"] == "FIXTURE" and doc["status"] == "RESEARCH_ONLY"
    assert doc["dataset_id"] == artifact.dataset_id and doc["experiment"] == variant.value
    assert doc["source_benchmark_sha256"] == sha256(receipt + b"\n").hexdigest()
    assert all(
        not doc[k]
        for k in (
            "holdout_scored",
            "holdout_payload_consumed_by_harness",
            "admitted",
            "market_claim_permitted",
            "model_artifact_written",
        )
    )
    diag = doc["calibration"]
    assert diag["class_order"] == ["UP", "FLAT", "DOWN"]
    assert (
        diag["rows"] == sum(diag["class_counts"]) == doc["native_roundtrip_logit_parity_rows"] == 12
    )
    assert min(diag["class_counts"]) >= diag["min_per_class"] == 3
    assert (
        diag["fit_last"]
        < diag["calibration_first"]
        <= diag["calibration_last"]
        < diag["holdout_start_exclusive"]
    )
    assert diag["calibration_log_loss_after"] <= diag["calibration_log_loss_before"]
    assert {str(p.relative_to(root)) for p in root.rglob("*")} == before


def test_reserved_payload_is_never_seen_by_calibration_or_native_predictor(source, monkeypatch):
    root, artifact, receipt = source
    _, rows = read_verified_dataset(root, mode=DataMode.FIXTURE, dataset_id=artifact.dataset_id)
    split = json.loads(receipt)["split_manifest"]
    reserved = split["sealed_holdout"]["count"]

    class Sentinel(FeatureRecord):
        def __getattribute__(self, attr):
            if attr in {"features", "label"}:
                pytest.fail("sealed holdout payload escaped into harness")
            return super().__getattribute__(attr)

    guarded = tuple(
        Sentinel(
            origin_utc=r.origin_utc,
            mode=r.mode,
            features={},
            snapshot_sha256=r.snapshot_sha256,
            source_ids=r.source_ids,
        )
        for r in rows[-reserved:]
    )
    monkeypatch.setattr(
        harness, "read_verified_dataset", lambda *_, **__: (artifact, rows[:-reserved] + guarded)
    )
    native_fit, native_load = harness.fit_catboost, harness.load_native
    seen = []

    class EstimatorGuard:
        def __init__(self, native):
            self.native = native

        @property
        def feature_names(self):
            return self.native.feature_names

        def native_bytes(self):
            return self.native.native_bytes()

        def predict_logits(self, features):
            assert len(features.rows) == split["calibration"]["kept"]
            seen.append("calibration")
            return self.native.predict_logits(features)

    def fit(training, *args, **kwargs):
        assert len(training.features.rows) == split["final_fit"]["kept"]
        assert set(training.labels) == set(Direction)
        seen.append("final_fit")
        return EstimatorGuard(native_fit(training, *args, **kwargs))

    monkeypatch.setattr(harness, "fit_catboost", fit)
    monkeypatch.setattr(
        harness, "load_native", lambda *args, **kw: EstimatorGuard(native_load(*args, **kw))
    )
    assert json.loads(_call(source).report_bytes)["holdout_scored"] is False
    assert seen == ["final_fit", "calibration", "calibration"]


@pytest.mark.parametrize(
    "change,match",
    [
        ({"data_mode": "AUTHENTIC"}, "data_mode"),
        ({"holdout_scored": True}, "holdout_scored"),
        ({"split_manifest": {}}, "split_manifest"),
        ({"features_sha256": "x"}, "features_sha256"),
        ({"label_spec_sha256": "bad"}, "label_spec_sha256"),
        ({"schema_version": True}, "schema_version"),
        ({"orchestration_sha256": "changed"}, "orchestration_sha256"),
        ({"recipe_sha256": "changed"}, "recipe_sha256"),
        ({"dependencies": {}}, "dependencies"),
        ({"catboost_parameters": {}}, "catboost_parameters"),
        ({"code_commit": "HEAD"}, "pinned code"),
        ({"folds": []}, "fold evidence"),
        ({"development_oof": {}}, "development totals"),
    ],
)
def test_altered_report_refused_before_any_fit(source, monkeypatch, change, match):
    _, _, receipt = source
    monkeypatch.setattr(
        harness,
        "fit_catboost",
        lambda *_, **__: pytest.fail("unverified receipt reached native fit"),
    )
    with pytest.raises(FixtureCalibrationError, match=match):
        _call(source, payload=canonical_json(json.loads(receipt) | change))


def test_fold_membership_and_missing_model_scores_refused(source, monkeypatch):
    _, _, receipt = source
    monkeypatch.setattr(
        harness,
        "fit_catboost",
        lambda *_, **__: pytest.fail("incomplete dev receipt reached native fit"),
    )
    for key in ("train", "scores"):
        altered = json.loads(receipt)
        altered["folds"][0][key] = {}
        with pytest.raises(FixtureCalibrationError, match=r"cohort|complete"):
            _call(source, payload=canonical_json(altered))


@pytest.mark.parametrize(
    "data",
    [
        b"[]",
        b'{"value":NaN}',
        b'{"a":1,"a":1}',
        b'{"value": "whitespace"}',
        b"\xff",
        b"{}\n\n",
        b"x" * (512 * 1024 + 1),
    ],
)
def test_receipt_requires_bounded_canonical_finite_json_before_read(source, monkeypatch, data):
    monkeypatch.setattr(
        harness,
        "read_verified_dataset",
        lambda *_, **__: pytest.fail("rejected report touched dataset"),
    )
    with pytest.raises(FixtureCalibrationError, match=r"canonical|oversized"):
        _call(source, payload=data)


def test_refuses_unpinned_inputs_and_unsupported_or_corrupt_fixture(source, monkeypatch, tmp_path):
    for checksum in ("f" * 64, "not-a-sha", "ف" * 64):
        with pytest.raises(FixtureCalibrationError, match="SHA-256"):
            _call(source, expected=checksum)
    with pytest.raises(FixtureCalibrationError, match="E01 or E02"):
        _call(source, variant="E00")
    with pytest.raises(FixtureCalibrationError, match="pinned calibration code"):
        _call(source, code="HEAD")
    _, artifact, receipt = source
    with pytest.raises(FixtureCalibrationError, match="verified fixture"):
        _call((tmp_path, artifact, receipt))
    root, artifact, receipt = source
    _, records = read_verified_dataset(root, mode=DataMode.FIXTURE, dataset_id=artifact.dataset_id)
    mixed = (replace(records[0], mode=DataMode.AUTHENTIC), *records[1:])
    monkeypatch.setattr(harness, "read_verified_dataset", lambda *_, **__: (artifact, mixed))
    with pytest.raises(FixtureCalibrationError, match="unsupported immutable fixture"):
        _call(source)


def test_core_calibration_rejects_new_news_variant_before_binding_or_dataset(source, monkeypatch):
    for name in ("_read_report", "read_verified_dataset", "fit_catboost"):
        monkeypatch.setattr(
            harness, name, lambda *_, **__: pytest.fail("unsupported E03 reached core calibration")
        )
    with pytest.raises(FixtureCalibrationError, match="expected E01 or E02"):
        _call(source, variant=CatBoostVariant.CROSS_MARKET_NEWS)


def test_fails_closed_when_fixture_class_support_is_thin_or_native_bytes_disagree(
    source, monkeypatch
):
    with monkeypatch.context() as scoped:
        scoped.setattr(harness, "_MIN_FIXTURE_SUPPORT_PER_CLASS", 10)
        scoped.setattr(
            harness,
            "fit_catboost",
            lambda *_, **__: pytest.fail("insufficient labels reached native fit"),
        )
        with pytest.raises(FixtureCalibrationError, match="minimum support"):
            _call(source)

    class BrokenNative:
        def predict_logits(self, features):
            return ()

    monkeypatch.setattr(harness, "load_native", lambda *_, **__: BrokenNative())
    with pytest.raises(FixtureCalibrationError, match="native calibration-logit parity"):
        _call(source)


def test_duplicate_origins_and_wrong_fold_ordinals_refuse_before_native_fit(source, monkeypatch):
    root, artifact, receipt = source
    _, rows = read_verified_dataset(root, mode=DataMode.FIXTURE, dataset_id=artifact.dataset_id)
    with monkeypatch.context() as scoped:
        scoped.setattr(
            harness, "read_verified_dataset", lambda *_, **__: (artifact, (rows[1], *rows[1:]))
        )
        with pytest.raises(FixtureCalibrationError, match="duplicate fixture origin"):
            _call(source)
    altered = json.loads(receipt)
    altered["folds"][0]["fold"] = True
    with pytest.raises(FixtureCalibrationError, match="frozen order"):
        _call(source, payload=canonical_json(altered))
