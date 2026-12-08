"""Offline E01/E02 calibration on a pinned fixture and a pinned dev benchmark receipt.

The caller authenticates the benchmark receipt provenance (v2 checksums are not signatures).
The ordinary fixture loader verifies the complete synthetic artifact; the harness consumes
only calendar metadata for the reserved holdout and never predicts or scores those origins.
No model bytes, probabilities or promotion record are written for serving.
"""

import hashlib
import hmac
import json
import re
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime
from importlib.resources import files
from pathlib import Path
from typing import Final

from deepnull.clock import utc_iso
from deepnull.domain.forecast import Direction
from deepnull.models.baseline import FeatureColumn, FeatureMatrix, TrainingMatrix
from deepnull.models.calibration import CalibrationRow, fit_temperature
from deepnull.models.catboost import CatBoostConfig, CatBoostVariant, fit_catboost, load_native
from deepnull.storage.manifests import ArtifactError, DataMode, canonical_json
from deepnull.storage.parquet import DatasetArtifact, FeatureRecord, read_verified_dataset
from deepnull.training import benchmark_fixture as bench
from deepnull.training.splits import FrozenSplits, SplitPolicy, freeze_splits

_MAX_BENCHMARK_BYTES: Final = 512 * 1024
_SHA256: Final = re.compile(r"[0-9a-f]{64}")
_MIN_FIXTURE_SUPPORT_PER_CLASS: Final = 3  # software fixture only, not a financial support floor
_CORE_EXPERIMENTS: Final = (CatBoostVariant.GOLD_ONLY, CatBoostVariant.CROSS_MARKET)


class FixtureCalibrationError(ValueError):
    """Offline calibration was not attempted or did not produce trustworthy fixture evidence."""


@dataclass(frozen=True, slots=True)
class FixtureCalibrationResult:
    report_bytes: bytes
    model_sha256: str
    reproducibility_sha256: str

    @property
    def report_sha256(self) -> str:
        return _sha(self.report_bytes)


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _file_sha(module: str, filename: str) -> str:
    return _sha(files(module).joinpath(filename).read_bytes())


def _read_report(raw: bytes, expected_sha: str) -> dict[str, object]:
    if (
        type(raw) is not bytes
        or not 1 <= len(raw) <= _MAX_BENCHMARK_BYTES
        or not isinstance(expected_sha, str)
        or not _SHA256.fullmatch(expected_sha)
        or not hmac.compare_digest(_sha(raw), expected_sha)
    ):
        raise FixtureCalibrationError(
            "benchmark receipt is oversized, missing or fails SHA-256 verification"
        )
    try:
        document: object = json.loads(raw.decode("utf-8"))
        if not isinstance(document, dict) or canonical_json(document) != raw.removesuffix(b"\n"):
            raise FixtureCalibrationError("expected one canonical benchmark JSON object")
        return document
    except (ValueError, RecursionError, UnicodeError) as exc:
        raise FixtureCalibrationError(
            "expected one canonical finite benchmark JSON object"
        ) from exc


def _expected_fields(
    artifact: DatasetArtifact,
    recipes: tuple[bench.Recipe, ...],
    plan: FrozenSplits,
) -> dict[str, object]:
    manifest = artifact.manifest
    provenance = manifest.provenance
    assert manifest.label_file is not None
    default_config = asdict(CatBoostConfig(seed=bench.SEED))
    model_sources = {
        file: _file_sha("deepnull.models", file) for file in ("baseline.py", "catboost.py")
    }
    suite = [
        {"key": recipe.key, "experiment": recipe.experiment, "features": list(recipe.fields)}
        for recipe in recipes
    ]
    recipe_hash = _sha(
        canonical_json(
            {
                "seed": bench.SEED,
                "catboost": default_config,
                "model_source_sha256": model_sources,
                "models": suite,
            }
        )
    )
    return {
        "schema_version": 2,
        "data_mode": "FIXTURE",
        "publication_mode": "COLLECT_ONLY",
        "status": "RESEARCH_ONLY",
        "purpose": "SYNTHETIC_SOFTWARE_VERIFICATION_ONLY",
        "suite": "core",
        "split": "dev",
        "primary_metric": "multiclass_log_loss",
        "uncalibrated": True,
        "calibration_scored": False,
        "holdout_scored": False,
        "market_claim_permitted": False,
        "model_artifact_written": False,
        "admitted": False,
        "dataset_id": artifact.dataset_id,
        "dataset_code_commit": provenance.code_commit,
        "features_sha256": manifest.feature_file.sha256,
        "labels_sha256": manifest.label_file.sha256,
        "feature_spec_sha256": provenance.feature_spec_sha256,
        "label_spec_sha256": provenance.label_spec_sha256,
        "split_sha256": plan.sha256,
        "split_manifest": json.loads(plan.manifest_bytes()),
        "class_order": [value.value for value in Direction],
        "seed": bench.SEED,
        "candidates": suite,
        "catboost_parameters": default_config,
        "model_source_sha256": model_sources,
        "recipe_sha256": recipe_hash,
        "dependencies": bench._dependencies(),
        "orchestration_sha256": _file_sha("deepnull.training", "benchmark_fixture.py"),
        "split_implementation_sha256": _file_sha("deepnull.training", "splits.py"),
        "metric_implementation_sha256": _file_sha("deepnull.evaluation", "metrics.py"),
    }


def _partitions(
    artifact: DatasetArtifact,
    records: tuple[FeatureRecord, ...],
) -> tuple[FrozenSplits, dict[datetime, FeatureRecord], tuple[bench.Recipe, ...]]:
    manifest = artifact.manifest
    p = manifest.provenance
    if (
        p.mode is not DataMode.FIXTURE
        or p.availability_policy != "FIXTURE"
        or any(record.mode is not DataMode.FIXTURE for record in records)
        or artifact.dataset_id != manifest.dataset_id
        or p.feature_version != "market-v1"
        or p.label_version != "fixture-label-v1"
        or p.grid_minutes != 30
        or manifest.label_file is None
        or not 1 <= manifest.feature_file.rows == len(records) <= bench._MAX_FIXTURE_ROWS
        or p.target_tolerance_seconds % 60
        or manifest.splits
    ):
        raise FixtureCalibrationError(
            "missing or unsupported immutable fixture dataset, feature schema or threshold"
        )
    recipes = bench._recipes(tuple(field.name for field in manifest.features))
    rows = {record.origin_utc: record for record in records}
    if len(rows) != len(records):
        raise FixtureCalibrationError("duplicate fixture origin")
    tolerance = p.target_tolerance_seconds // 60
    policy = SplitPolicy(tolerance_minutes=tolerance, embargo_minutes=60 + tolerance)
    plan = freeze_splits(
        rows,
        dataset_sha256=artifact.dataset_id,
        data_mode="FIXTURE",
        label_available_at=bench._LabelTimes(rows),
        policy=policy,
    )
    return plan, rows, recipes


def _check_dev_evidence(
    report: dict[str, object], plan: FrozenSplits, recipe: bench.Recipe
) -> None:
    """Check receipt completeness and exact origin metadata without rescoring development."""
    folds = report.get("folds")
    aggregate = report.get("development_oof")
    if (
        not isinstance(folds, list)
        or len(folds) != len(plan.folds)
        or not isinstance(aggregate, dict)
    ):
        raise FixtureCalibrationError("missing completed development fold evidence")
    n_validation = 0
    for number, (received, expected) in enumerate(zip(folds, plan.folds, strict=True), start=1):
        if (
            not isinstance(received, dict)
            or type(received.get("fold")) is not int
            or received["fold"] != number
        ):
            raise FixtureCalibrationError("development folds do not match frozen order")
        for field, part in (("train", expected.train), ("validation", expected.validation)):
            cohort = received.get(field)
            if (
                not isinstance(cohort, dict)
                or type(cohort.get("row_count")) is not int
                or cohort["row_count"] != len(part.origins)
                or cohort.get("from") != utc_iso(part.origins[0])
                or cohort.get("through") != utc_iso(part.origins[-1])
                or cohort.get("next_boundary") != utc_iso(part.boundary)
                or cohort.get("origins_sha256")
                != _sha(canonical_json([utc_iso(t) for t in part.origins]))
            ):
                raise FixtureCalibrationError(
                    "development receipt disagrees with frozen cohort membership"
                )
        scores = received.get("scores")
        score = scores.get(recipe.key) if isinstance(scores, dict) else None
        count = len(expected.validation.origins)
        if (
            not isinstance(score, dict)
            or type(score.get("probability_scored")) is not int
            or score["probability_scored"] != count
        ):
            raise FixtureCalibrationError("selected recipe lacks complete development predictions")
        n_validation += count
    summary = aggregate.get(recipe.key)
    if (
        not isinstance(summary, dict)
        or type(summary.get("probability_scored")) is not int
        or summary["probability_scored"] != n_validation
    ):
        raise FixtureCalibrationError("selected recipe development totals disagree with folds")


def _execute(
    artifact: DatasetArtifact,
    records: tuple[FeatureRecord, ...],
    report_in: dict[str, object],
    *,
    benchmark_sha256: str,
    experiment: CatBoostVariant,
    code_commit: str,
) -> tuple[FixtureCalibrationResult, bytes]:
    plan, rows, recipes = _partitions(artifact, records)
    expected = _expected_fields(artifact, recipes, plan)
    benchmark_commit = report_in.get("code_commit")
    if not isinstance(benchmark_commit, str) or not bench._REV.fullmatch(benchmark_commit):
        raise FixtureCalibrationError("benchmark receipt lacks a pinned code commit SHA")
    for key, value in expected.items():
        # JSON serialization comparison preserves boolean/integer/type identity recursively.
        if canonical_json(report_in.get(key)) != canonical_json(value):
            raise FixtureCalibrationError(f"benchmark receipt has incompatible {key}")
    recipe = next(recipe for recipe in recipes if recipe.experiment == experiment.value)
    _check_dev_evidence(report_in, plan, recipe)
    train, calibration = bench._subset(plan.final_fit, rows), bench._subset(plan.calibration, rows)
    y_train, y_cal = bench._classes(train), bench._classes(calibration)
    counts = Counter(y_cal)
    if any(counts[d] < _MIN_FIXTURE_SUPPORT_PER_CLASS for d in Direction):
        raise FixtureCalibrationError(
            "fixture calibration block lacks minimum support for each class"
        )
    columns = tuple(FeatureColumn(name, bench._family(name)) for name in recipe.fields)
    training = TrainingMatrix(FeatureMatrix(columns, bench._fields(recipe.fields, train)), y_train)
    model = fit_catboost(training, experiment, config=CatBoostConfig(seed=bench.SEED))
    matrix = FeatureMatrix(columns, bench._fields(recipe.fields, calibration))
    logits = model.predict_logits(matrix)
    cbm = model.native_bytes()
    model_sha = _sha(cbm)
    reread = load_native(cbm, expected_sha256=model_sha, schema=columns, variant=experiment)
    if model.feature_names != recipe.fields or reread.predict_logits(matrix) != logits:
        raise FixtureCalibrationError(
            "native calibration-logit parity does not match the pinned recipe"
        )
    examples = []
    for record, scores, actual in zip(calibration, logits, y_cal, strict=True):
        label = record.label
        if label is None:
            raise FixtureCalibrationError("calibration row is missing its exact label revision")
        examples.append(
            CalibrationRow(
                as_of=record.origin_utc,
                label_available_at=label.label_available_at,
                logits=scores,
                actual=actual,
            )
        )
    fitted = fit_temperature(
        tuple(examples),
        splits=plan,
        model_sha256=model_sha,
        min_per_class=_MIN_FIXTURE_SUPPORT_PER_CLASS,
    )
    calibration_details = json.loads(fitted.manifest_bytes())
    # CatBoost embeds a per-fit GUID and timestamp in native CBM metadata. Report the exact
    # byte hash for this run, and a distinct repeatable digest for actual frozen semantics.
    semantic: dict[str, object] = {
        "schema_version": 1,
        "status": "RESEARCH_ONLY",
        "purpose": "SYNTHETIC_SOFTWARE_VERIFICATION_ONLY",
        "data_mode": "FIXTURE",
        "publication_mode": "COLLECT_ONLY",
        "suite": "core",
        "experiment": experiment.value,
        "model_recipe": recipe.key,
        "model_features": recipe.fields,
        "holdout_scored": False,
        "holdout_payload_consumed_by_harness": False,
        "calibration_scored": True,
        "calibration_score_scope": "OBJECTIVE_ON_CALIBRATOR_FIT_BLOCK_NOT_OUT_OF_SAMPLE",
        "model_artifact_written": False,
        "admitted": False,
        "market_claim_permitted": False,
        "source_benchmark_sha256": benchmark_sha256,
        "source_benchmark_code_commit": benchmark_commit,
        "calibration_code_commit": code_commit,
        "benchmark_recipe_sha256": expected["recipe_sha256"],
        "calibration_harness_sha256": _file_sha("deepnull.training", "calibrate_fixture.py"),
        "calibration_implementation_sha256": _file_sha("deepnull.models", "calibration.py"),
        "dependencies": expected["dependencies"],
        "dataset_id": artifact.dataset_id,
        "split_sha256": plan.sha256,
        "sealed_holdout_last": utc_iso(plan.holdout.last),
        "target_tolerance_seconds": artifact.manifest.provenance.target_tolerance_seconds,
        "fit": bench._fold_metadata(plan.final_fit, y_train),
        "calibration": {
            key: value for key, value in calibration_details.items() if key != "model_sha256"
        },
        "native_roundtrip_logit_parity_rows": len(logits),
    }
    replay_sha = _sha(canonical_json(semantic))
    output = semantic | {
        "calibration": calibration_details,
        "calibration_fit_sha256": fitted.sha256,
        "model_sha256": model_sha,
        "native_model_bytes": len(cbm),
        "native_byte_reproducibility": "NOT_GUARANTEED_CATBOOST_EMBEDS_RUN_METADATA",
        "reproducibility_sha256": replay_sha,
    }
    return FixtureCalibrationResult(canonical_json(output), model_sha, replay_sha), cbm


def _calibrate_fixture_native(
    artifact_root: Path,
    dataset_id: str,
    *,
    benchmark_report: bytes,
    benchmark_sha256: str,
    experiment: CatBoostVariant,
    code_commit: str,
) -> tuple[FixtureCalibrationResult, bytes]:
    """Private in-memory handoff; callers must preserve fixture and replay-only scope."""
    if (
        not isinstance(experiment, CatBoostVariant)
        or experiment not in _CORE_EXPERIMENTS
        or not isinstance(code_commit, str)
        or not bench._REV.fullmatch(code_commit)
    ):
        raise FixtureCalibrationError(
            "expected E01 or E02 and a pinned calibration code commit SHA"
        )
    parsed = _read_report(benchmark_report, benchmark_sha256)
    try:
        artifact, records = read_verified_dataset(
            artifact_root, mode=DataMode.FIXTURE, dataset_id=dataset_id
        )
        return _execute(
            artifact,
            records,
            parsed,
            benchmark_sha256=benchmark_sha256,
            experiment=experiment,
            code_commit=code_commit,
        )
    except (ArtifactError, ImportError) as exc:
        raise FixtureCalibrationError(
            "cannot load verified fixture or native locked ml dependencies"
        ) from exc


def calibrate_fixture(
    artifact_root: Path,
    dataset_id: str,
    *,
    benchmark_report: bytes,
    benchmark_sha256: str,
    experiment: CatBoostVariant,
    code_commit: str,
) -> FixtureCalibrationResult:
    """Calibrate only native E01/E02 fixture models from independently pinned input bytes."""
    result, _ = _calibrate_fixture_native(
        artifact_root,
        dataset_id,
        benchmark_report=benchmark_report,
        benchmark_sha256=benchmark_sha256,
        experiment=experiment,
        code_commit=code_commit,
    )
    return result
