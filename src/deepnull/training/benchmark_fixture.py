"""Offline-only P04 wiring check: synthetic observations, no holdout scoring or activation."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from importlib.metadata import PackageNotFoundError, version
from importlib.resources import files
from pathlib import Path
from statistics import median
from typing import Final, Protocol

from deepnull.clock import as_utc, utc_iso
from deepnull.domain.forecast import Direction, ForecastStatus, Probabilities, classify_return
from deepnull.evaluation.metrics import (
    Eligibility,
    EvaluationSlot,
    PairedPrediction,
    Resolution,
    Scorecard,
    evaluate,
    paired_session_bootstrap,
)
from deepnull.models import (
    CatBoostConfig,
    CatBoostVariant,
    Estimator,
    FeatureColumn,
    FeatureFamily,
    FeatureMatrix,
    TrainingMatrix,
    fit_catboost,
    fit_economic_reference,
    fit_logistic,
    fit_persistence,
    fit_prior,
)
from deepnull.storage.manifests import ArtifactError, DataMode, canonical_json
from deepnull.storage.parquet import DatasetArtifact, FeatureRecord, read_verified_dataset
from deepnull.training.splits import Partition, SplitPolicy, freeze_splits

SEED: Final = 1337
_MAX_FIXTURE_ROWS: Final = 2_000
_REV = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
_CLASS_ORDER: Final = tuple(Direction)
_WINDOWS: Final = (15, 30, 60, 120, 240)
_MARKETS: Final = ("gold", "usd", "xau")
_REQUIRED_V1: Final = frozenset(
    {
        *(f"{market}_{item}" for market in _MARKETS for item in ("price", "age_seconds")),
        *(f"{market}_return_{w}m" for market in _MARKETS for w in _WINDOWS),
        "economic_reference_18k",
        "premium_log",
        "session_elapsed_seconds",
        "session_remaining_seconds",
    }
)
_OPTIONAL_USDT: Final = frozenset(
    {"usdt_price", "usdt_age_seconds", *(f"usdt_return_{w}m" for w in _WINDOWS)}
)
_ECONOMIC_FIELDS: Final = frozenset({"economic_reference_18k", "premium_log"})
_REFERENCE: Final = "prior"  # Fixed QA comparator, not a certified strongest control.
_BOOTSTRAP_REPLICATES: Final = 512
_BOOTSTRAP_CONFIDENCE: Final = 0.95
_REGIME_FIELD: Final = "gold_return_60m"
_REGIMES: Final = ("LOW_PROXY", "HIGH_PROXY", "UNKNOWN")
Matrix = tuple[tuple[float | None, ...], ...]


class FixtureBenchmarkError(ValueError):
    """Refused rather than reporting any unverifiable benchmark."""


@dataclass(frozen=True, slots=True)
class Recipe:
    key: str
    experiment: str
    fields: tuple[str, ...]


class Predictor(Protocol):
    def __call__(self, x: Matrix, /) -> tuple[Probabilities, ...]: ...


class Trainer(Protocol):
    def __call__(
        self, recipe: Recipe, x: Matrix, y: tuple[Direction, ...], *, seed: int
    ) -> Predictor: ...


class _LabelTimes(Mapping[datetime, datetime]):
    """Expose revision availability lazily; splitter never requests holdout labels."""

    def __init__(self, records: Mapping[datetime, FeatureRecord]) -> None:
        self._records = records

    def __getitem__(self, key: datetime) -> datetime:
        label = self._records[key].label
        if label is None:
            raise KeyError(key)
        return label.label_available_at

    def __len__(self) -> int:
        return sum(1 for _ in self)

    def __iter__(self) -> Iterator[datetime]:
        for origin, record in self._records.items():
            if record.label is not None:
                yield origin


def _recipes(fields: tuple[str, ...]) -> tuple[Recipe, ...]:
    actual = frozenset(fields)
    if actual not in (_REQUIRED_V1, _REQUIRED_V1 | _OPTIONAL_USDT):
        raise FixtureBenchmarkError("Benchmark requires the known fixture market-v1 feature schema")
    gold = tuple(x for x in fields if x.startswith("gold_"))
    cross = tuple(x for x in fields if not x.startswith("session_"))
    economic = tuple(x for x in fields if x in _ECONOMIC_FIELDS)
    return (
        Recipe("prior", "E00", ()),
        Recipe("persistence", "E00", ()),
        Recipe("logistic", "E00", fields),
        Recipe("economic_reference", "E00", economic),
        Recipe("catboost_gold", "E01", gold),
        Recipe("catboost_cross", "E02", cross),
    )


def _family(field: str) -> FeatureFamily:
    if field.startswith("gold_"):
        return FeatureFamily.GOLD
    if field in _ECONOMIC_FIELDS:
        return FeatureFamily.ECONOMIC
    if field.startswith(("usd_", "xau_", "usdt_")):
        return FeatureFamily.CROSS_MARKET
    return FeatureFamily.CONTEXT


def _fit(recipe: Recipe, x: Matrix, y: tuple[Direction, ...], *, seed: int) -> Predictor:
    columns = tuple(FeatureColumn(name, _family(name)) for name in recipe.fields)
    # The backend requires a nonempty schema even for feature-free controls.
    # This shape-only column is always null and never comes from the artifact.
    constant = not columns
    if constant:
        columns = (FeatureColumn("unused_for_constant_control", FeatureFamily.CONTEXT),)

    def matrix(rows: Matrix) -> FeatureMatrix:
        return FeatureMatrix(columns, tuple((None,) for _ in rows) if constant else rows)

    training = TrainingMatrix(matrix(x), y)
    model: Estimator
    if recipe.key == "prior":
        model = fit_prior(training)
    elif recipe.key == "persistence":
        model = fit_persistence(training)
    elif recipe.key == "logistic":
        model = fit_logistic(training)
    elif recipe.key == "economic_reference":
        model = fit_economic_reference(training)
    elif recipe.key in {"catboost_gold", "catboost_cross"}:
        variant = (
            CatBoostVariant.GOLD_ONLY
            if recipe.key == "catboost_gold"
            else CatBoostVariant.CROSS_MARKET
        )
        model = fit_catboost(training, variant, config=CatBoostConfig(seed=seed))
    else:
        raise FixtureBenchmarkError("Unknown frozen model recipe")

    def predict(rows: Matrix, /) -> tuple[Probabilities, ...]:
        return tuple(Probabilities(*values) for values in model.predict_proba(matrix(rows)))

    return predict


def _score(slots: tuple[EvaluationSlot, ...]) -> dict[str, object]:
    score: Scorecard = evaluate(slots, confidence_thresholds=(0.5, 0.65))
    result = asdict(score)
    # Research-only records are not accepted policy decisions. Confidence
    # thresholds remain explicitly uncalibrated software test diagnostics.
    result["threshold_sensitivity"] = [
        {
            **asdict(point),
            "coverage": point.coverage,
            "accuracy": point.accuracy,
            "risk": point.risk,
        }
        for point in score.threshold_sensitivity
    ]
    return result


def _fields(features: tuple[str, ...], rows: tuple[FeatureRecord, ...]) -> Matrix:
    return tuple(tuple(row.features[field] for field in features) for row in rows)


def _classes(rows: tuple[FeatureRecord, ...]) -> tuple[Direction, ...]:
    result: list[Direction] = []
    for row in rows:
        if row.label is None:
            raise FixtureBenchmarkError("Frozen cohort includes an unresolved fixture label")
        # fixture-label-v1 freezes delta=0.002. Reject a misclassified
        # resolved label before the training or reporting path can use it.
        label = row.label
        if classify_return(Decimal(str(label.log_return))) is not label.direction:
            raise FixtureBenchmarkError(
                "Resolved fixture direction disagrees with pinned log-return policy"
            )
        result.append(label.direction)
    return tuple(result)


def _subset(
    part: Partition, records: Mapping[datetime, FeatureRecord]
) -> tuple[FeatureRecord, ...]:
    return tuple(records[origin] for origin in part.origins)


def _fold_metadata(part: Partition, labels: tuple[Direction, ...]) -> dict[str, object]:
    counts = Counter(labels)
    return {
        "from": utc_iso(part.origins[0]),
        "through": utc_iso(part.origins[-1]),
        "next_boundary": utc_iso(part.boundary),
        "row_count": len(part.origins),
        "class_counts": {d.value: counts[d] for d in _CLASS_ORDER},
        "embargoed": part.embargoed,
        "unresolved": part.unresolved,
        "late": part.late,
        "origins_sha256": _digest([utc_iso(origin) for origin in part.origins]),
    }


def _digest(obj: object) -> str:
    return hashlib.sha256(canonical_json(obj)).hexdigest()


def _regime_value(row: FeatureRecord) -> float | None:
    value = row.features[_REGIME_FIELD]
    if value is not None and (type(value) not in (int, float) or not math.isfinite(value)):
        raise FixtureBenchmarkError("Non-finite or invalid fixture regime feature")
    return abs(value) if value is not None else None


def _training_regime(train: tuple[FeatureRecord, ...]) -> tuple[float | None, int]:
    values = tuple(value for row in train if (value := _regime_value(row)) is not None)
    return (median(values) if values else None), len(values)


def _assign_regime(row: FeatureRecord, threshold: float | None) -> str:
    value = _regime_value(row)
    if value is None or threshold is None:
        return "UNKNOWN"
    return "LOW_PROXY" if value <= threshold else "HIGH_PROXY"


def _cohort_stats(slots: Sequence[EvaluationSlot]) -> dict[str, object]:
    class_counts = Counter(slot.actual for slot in slots)
    return {
        "n_eligible_origins": len(slots),
        "origins_sha256": _digest([slot.origin_id for slot in slots]),
        "actual_class_counts": {
            direction.value: class_counts[direction] for direction in _CLASS_ORDER
        },
    }


def _paired_report(
    all_slots: Mapping[str, Sequence[EvaluationSlot]], fixture_days: Mapping[str, str]
) -> dict[str, object]:
    reference = all_slots[_REFERENCE]
    block_membership: list[tuple[str, str]] = []
    for slot in reference:
        fixture_day = fixture_days.get(slot.origin_id)
        if fixture_day is None:
            raise FixtureBenchmarkError("Missing fixture bootstrap block identity")
        block_membership.append((slot.origin_id, fixture_day))
    comparisons: dict[str, object] = {}
    for key, slots in all_slots.items():
        if len(slots) != len(reference):
            raise FixtureBenchmarkError("Paired fixture comparison must use identical origins")
        pairs: list[PairedPrediction] = []
        for control, candidate, (_, block) in zip(reference, slots, block_membership, strict=True):
            if (
                candidate.origin_id != control.origin_id
                or candidate.actual is not control.actual
                or candidate.actual is None
                or candidate.probabilities is None
                or control.probabilities is None
            ):
                raise FixtureBenchmarkError(
                    "Paired fixture comparison must use identical resolved origins"
                )
            pairs.append(
                PairedPrediction(
                    candidate.origin_id,
                    block,
                    candidate.actual,
                    candidate.probabilities,
                    control.probabilities,
                )
            )
        result = paired_session_bootstrap(
            pairs,
            seed=SEED,
            replicates=_BOOTSTRAP_REPLICATES,
            confidence_level=_BOOTSTRAP_CONFIDENCE,
        )
        comparisons[key] = {
            **asdict(result),
            "n_eligible_origins": len(reference),
            "n_missing_pairs": len(reference) - result.n_origins,
            "interval_status": "COMPUTED_FIXTURE_ONLY"
            if result.lower is not None
            else "INSUFFICIENT_BLOCKS",
        }
    return {
        **_cohort_stats(reference),
        "block_membership_sha256": _digest(block_membership),
        "fixture_day_block_counts": dict(
            sorted(Counter(block for _, block in block_membership).items())
        ),
        "comparisons": comparisons,
    }


def _regime_report(
    all_slots: Mapping[str, Sequence[EvaluationSlot]], regime_by_origin: Mapping[str, str]
) -> dict[str, object]:
    grouped: dict[str, object] = {}
    for regime in _REGIMES:
        cohort = [
            slot for slot in all_slots[_REFERENCE] if regime_by_origin[slot.origin_id] == regime
        ]
        scores: dict[str, object] = {}
        for key, slots in all_slots.items():
            score = evaluate(slot for slot in slots if regime_by_origin[slot.origin_id] == regime)
            scores[key] = {
                "n_eligible_origins": score.eligible,
                "n_probability_scored": score.probability_scored,
                "n_predictions_missing": score.missing_prediction_eligible,
                "log_loss": score.log_loss,
                "brier": score.brier,
            }
        grouped[regime] = {**_cohort_stats(cohort), "scores": scores}
    return grouped


def _dependencies() -> dict[str, str]:
    try:
        return {pkg: version(pkg) for pkg in ("polars", "scikit-learn", "catboost")}
    except PackageNotFoundError as e:
        raise FixtureBenchmarkError(
            "Install the optional ml extra to run the fixture benchmark"
        ) from e


def _execute(
    artifact: DatasetArtifact,
    records: tuple[FeatureRecord, ...],
    *,
    code_commit: str,
    trainer: Trainer,
    dependencies: Mapping[str, str],
) -> dict[str, object]:
    manifest = artifact.manifest
    p = manifest.provenance
    if not _REV.fullmatch(code_commit):
        raise FixtureBenchmarkError("Expected the benchmark code Git commit SHA")
    if (
        p.mode is not DataMode.FIXTURE
        or p.availability_policy != "FIXTURE"
        or any(record.mode is not DataMode.FIXTURE for record in records)
    ):
        raise FixtureBenchmarkError("Only verified fixture artifacts are supported")
    if (
        artifact.dataset_id != manifest.dataset_id
        or p.feature_version != "market-v1"
        or p.label_version != "fixture-label-v1"
        or p.grid_minutes != 30
        or manifest.label_file is None
        or not 1 <= manifest.feature_file.rows == len(records) <= _MAX_FIXTURE_ROWS
        or p.target_tolerance_seconds % 60
    ):
        raise FixtureBenchmarkError(
            "Missing or unsupported fixture data, feature schema or threshold"
        )
    if manifest.splits:
        # Do not silently substitute a new plan for an artifact's declared split.
        raise FixtureBenchmarkError(
            "Fixture benchmark does not replace an artifact's declared split"
        )
    recipes = _recipes(tuple(field.name for field in manifest.features))
    rows = {record.origin_utc: record for record in records}
    if len(rows) != len(records):
        raise FixtureBenchmarkError("Duplicate fixture origin")
    policy = SplitPolicy(
        tolerance_minutes=p.target_tolerance_seconds // 60,
        embargo_minutes=60 + p.target_tolerance_seconds // 60,
    )
    plan = freeze_splits(
        rows,
        dataset_sha256=artifact.dataset_id,
        data_mode="FIXTURE",
        label_available_at=_LabelTimes(rows),
        policy=policy,
    )
    folds: list[dict[str, object]] = []
    all_slots: dict[str, list[EvaluationSlot]] = {recipe.key: [] for recipe in recipes}
    used: set[datetime] = set()
    fixture_days: dict[str, str] = {}
    regimes: dict[str, str] = {}
    for number, fold in enumerate(plan.folds, start=1):
        train = _subset(fold.train, rows)
        validation = _subset(fold.validation, rows)
        if used.intersection(fold.validation.origins):
            raise FixtureBenchmarkError("Development validation origins overlap")
        used.update(fold.validation.origins)
        targets, expected = _classes(train), _classes(validation)
        if set(targets) != set(_CLASS_ORDER):
            raise FixtureBenchmarkError("Each development training fold requires all three classes")
        threshold, observed_train = _training_regime(train)
        assigned = Counter[str]()
        for row in validation:
            origin_id = utc_iso(row.origin_utc)
            # This explicit synthetic day grouping is not a real-market session calendar.
            fixture_days[origin_id] = f"fixture-utc-day:{as_utc(row.origin_utc).date().isoformat()}"
            regimes[origin_id] = _assign_regime(row, threshold)
            assigned[regimes[origin_id]] += 1
        scores: dict[str, object] = {}
        for recipe in recipes:
            model = trainer(recipe, _fields(recipe.fields, train), targets, seed=SEED)
            predictions = model(_fields(recipe.fields, validation))
            if len(predictions) != len(validation):
                raise FixtureBenchmarkError(
                    "Candidates must score the identical development origins"
                )
            slots = tuple(
                EvaluationSlot(
                    origin_id=utc_iso(row.origin_utc),
                    eligibility=Eligibility.ELIGIBLE,
                    resolution=Resolution.RESOLVED,
                    actual=actual,
                    status=ForecastStatus.RESEARCH_ONLY,
                    probabilities=prediction,
                )
                for row, actual, prediction in zip(validation, expected, predictions, strict=True)
            )
            if any(slot.probabilities is None for slot in slots):
                raise FixtureBenchmarkError("Incomplete fixture candidate probabilities")
            all_slots[recipe.key].extend(slots)
            scores[recipe.key] = _score(slots)
        folds.append(
            {
                "fold": number,
                "train": _fold_metadata(fold.train, targets),
                "validation": _fold_metadata(fold.validation, expected),
                "regime": {
                    "training_median": threshold,
                    "training_nonnull": observed_train,
                    "training_missing": len(train) - observed_train,
                    "validation_counts": {regime: assigned[regime] for regime in _REGIMES},
                },
                "scores": scores,
            }
        )
    retained_nonoverlap: set[str] = set()
    expires = None
    for origin in sorted(used):
        if expires is None or origin > expires:
            retained_nonoverlap.add(utc_iso(origin))
            expires = origin + timedelta(minutes=60, seconds=p.target_tolerance_seconds)
    suite = [
        {"key": recipe.key, "experiment": recipe.experiment, "features": list(recipe.fields)}
        for recipe in recipes
    ]
    model_code = {
        file: hashlib.sha256(files("deepnull.models").joinpath(file).read_bytes()).hexdigest()
        for file in ("baseline.py", "catboost.py")
    }
    catboost_config = asdict(CatBoostConfig(seed=SEED))
    fit_spec = {
        "seed": SEED,
        "catboost": catboost_config,
        "model_source_sha256": model_code,
        "models": suite,
    }
    code_hashes = {
        file: hashlib.sha256(files(module).joinpath(file).read_bytes()).hexdigest()
        for module, file in (
            ("deepnull.training", "benchmark_fixture.py"),
            ("deepnull.training", "splits.py"),
            ("deepnull.evaluation", "metrics.py"),
        )
    }
    split_manifest = json.loads(plan.manifest_bytes())
    nonoverlap_slots = {
        key: tuple(slot for slot in slots if slot.origin_id in retained_nonoverlap)
        for key, slots in all_slots.items()
    }
    comparison_policy = {
        "reference": _REFERENCE,
        "reference_selection": "FIXED_TRAIN_DISTRIBUTION_PRIOR_FOR_QA_NOT_CERTIFIED_STRONGEST",
        "purpose": "SYNTHETIC_DIAGNOSTIC_NOT_ADMISSION_EVIDENCE",
        "cohort": "PURGED_DEVELOPMENT_OUT_OF_FOLD_ONLY",
        "difference": "REFERENCE_MINUS_CANDIDATE_LOG_LOSS",
        "block_id": "FIXTURE_UTC_DAY_ONLY_NOT_AUTHENTIC_MARKET_SESSION",
        "bootstrap": "PAIRED_WHOLE_BLOCK_ROW_WEIGHTED_PERCENTILE",
        "seed": SEED,
        "replicates": _BOOTSTRAP_REPLICATES,
        "confidence_level": _BOOTSTRAP_CONFIDENCE,
        "regime": {
            "field": _REGIME_FIELD,
            "proxy": "ABS_TRAILING_60_MINUTE_GOLD_LOG_RETURN_NOT_REALIZED_VOLATILITY",
            "threshold": "FINITE_NON_NULL_MEDIAN_ON_EACH_FOLD_TRAIN_ONLY",
            "tie_rule": "AT_OR_BELOW_MEDIAN_IS_LOW_PROXY",
            "missing_rule": "NULL_FEATURE_OR_UNFIT_TRAIN_THRESHOLD_IS_UNKNOWN",
        },
    }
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
        "dataset_code_commit": p.code_commit,
        "code_commit": code_commit,
        "orchestration_sha256": code_hashes["benchmark_fixture.py"],
        "split_implementation_sha256": code_hashes["splits.py"],
        "metric_implementation_sha256": code_hashes["metrics.py"],
        "features_sha256": manifest.feature_file.sha256,
        "labels_sha256": manifest.label_file.sha256,
        "feature_spec_sha256": p.feature_spec_sha256,
        "label_spec_sha256": p.label_spec_sha256,
        "split_sha256": plan.sha256,
        "split_manifest": split_manifest,
        "class_order": [d.value for d in _CLASS_ORDER],
        "recipe_sha256": _digest(fit_spec),
        "model_source_sha256": model_code,
        "catboost_parameters": catboost_config,
        "seed": SEED,
        "dependencies": dict(dependencies),
        "candidates": suite,
        "folds": folds,
        "development_oof": {key: _score(tuple(slots)) for key, slots in all_slots.items()},
        "non_overlapping_development_oof": {
            key: _score(slots) for key, slots in nonoverlap_slots.items()
        },
        "comparison_policy": comparison_policy,
        "comparison_policy_sha256": _digest(comparison_policy),
        "paired_development_oof": _paired_report(all_slots, fixture_days),
        "paired_non_overlapping_development_oof": _paired_report(nonoverlap_slots, fixture_days),
        "regime_development_oof": _regime_report(all_slots, regimes),
    }


def run_fixture_benchmark(
    artifact_root: Path, dataset_id: str, *, code_commit: str, trainer: Trainer = _fit
) -> dict[str, object]:
    """Only checksum-pinned fixture namespaces can reach model fit or scoring."""
    try:
        artifact, records = read_verified_dataset(
            artifact_root, mode=DataMode.FIXTURE, dataset_id=dataset_id
        )
        return _execute(
            artifact,
            records,
            code_commit=code_commit,
            trainer=trainer,
            dependencies=_dependencies(),
        )
    except (ArtifactError, ImportError) as e:
        raise FixtureBenchmarkError(
            "Cannot load a verified fixture with the optional ml extra"
        ) from e
