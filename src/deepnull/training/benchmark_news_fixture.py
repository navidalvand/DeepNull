"""E02/E03 matched offline QA; synthetic calendar cues are not market news or validation.

The immutable reader physically reads and validates the whole pinned synthetic
artifact, including its reserved tail. The split planner only uses tail origin
metadata, and no tail labels or features enter fit, aggregation or scoring.
This path does not open or evaluate an authentic locked holdout.
"""

import hashlib
import json
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from importlib.metadata import version
from importlib.resources import files
from pathlib import Path
from typing import Final

from deepnull.clock import HORIZON, as_utc, utc_iso
from deepnull.domain.forecast import Direction, ForecastStatus, Probabilities
from deepnull.domain.observations import DataOrigin
from deepnull.evaluation.metrics import (
    Eligibility,
    EvaluationSlot,
    PairedPrediction,
    Resolution,
    paired_session_bootstrap,
)
from deepnull.models import (
    CatBoostConfig,
    CatBoostVariant,
    FeatureColumn,
    FeatureFamily,
    FeatureMatrix,
    TrainingMatrix,
    fit_catboost,
)
from deepnull.news.aggregate import (
    AGGREGATE_VERSION,
    WINDOWS_MINUTES,
    CoverageState,
    NewsCoverage,
    NewsEventRevision,
    aggregate_news,
)
from deepnull.news.normalize import Language, NewsInput, normalize_news
from deepnull.news.rules import ENCODER_VERSION, EventType, encode_rules
from deepnull.storage.manifests import DataMode
from deepnull.storage.parquet import DatasetArtifact, FeatureRecord, read_verified_dataset
from deepnull.training.benchmark_fixture import (
    _REV,
    SEED,
    FixtureBenchmarkError,
    _classes,
    _digest,
    _family,
    _fields,
    _fold_metadata,
    _LabelTimes,
    _recipes,
    _score,
    _subset,
)
from deepnull.training.splits import SplitPolicy, freeze_splits

_MAX_ROWS: Final = 2_000
_REPLICATES: Final = 512
_CONFIDENCE: Final = 0.95
_GROUP: Final = "fixture:qa-rules-calendar"
_DAY_SHIFT_MINUTES: Final = (5, 6)
_CLOCK_LAGS_MINUTES: Final = (
    1,
    2,
    3,
)  # article seen/available, annotation, durable synthetic record.
_PARTIAL_AT: Final = (9, 0)
_UNAVAILABLE_AT: Final = (12, 30)
_PARTIAL_GAP: Final = timedelta(minutes=7)
_TEMPLATES: Final = (
    (8 * 60 + 35, Language.EN, "Synthetic QA exercise: Federal Reserve policy calendar example"),
    (10 * 60 + 6, Language.FA, "نمونه آزمایشی ساختگی: بازار طلا"),
    (11 * 60 + 47, Language.EN, "Synthetic QA exercise: Iran sanctions calendar example"),
    (13 * 60 + 4, Language.FA, "نمونه آزمایشی ساختگی: فدرال رزرو"),
)
_TOPIC_FIELDS: Final = (EventType.FED_POLICY, EventType.GOLD_MARKET, EventType.SANCTIONS)
_FIELDS: Final = tuple(
    FeatureColumn(f"news_{field}_{minutes}m", FeatureFamily.NEWS)
    for minutes in WINDOWS_MINUTES
    for field in (
        "coverage_complete",
        "coverage_partial",
        "clusters",
        "groups",
        *(e.value.lower() for e in _TOPIC_FIELDS),
    )
)


@dataclass(frozen=True, slots=True)
class _NewsRow:
    values: tuple[float | None, ...]
    coverage: tuple[CoverageState, ...]
    lineage: tuple[tuple[str, str, int, str, int | None], ...]


def _calendar_events(day: date) -> tuple[NewsEventRevision, ...]:
    # ONLY the synthetic UTC calendar drives variant headlines or their times.
    # Nothing about market values, target returns or future labels is an input.
    midnight = datetime.combine(day, time(), tzinfo=UTC)
    shift = (day.toordinal() % _DAY_SHIFT_MINUTES[0]) * _DAY_SHIFT_MINUTES[1]
    events: list[NewsEventRevision] = []
    for index, (minute, language, title) in enumerate(_TEMPLATES):
        stamp = midnight + timedelta(minutes=minute + shift)
        seen, annotated, recorded = (stamp + timedelta(minutes=lag) for lag in _CLOCK_LAGS_MINUTES)
        input_news = NewsInput(
            source_id=f"fixture:qa-rules-{language.value}",
            publisher_group=_GROUP,
            article_id=f"qa-{day.isoformat()}-{index}",
            first_seen_at=seen,
            available_at=seen,
            published_at=stamp,
            title=title,
            language=language,
        )
        events.append(
            NewsEventRevision(
                annotation=encode_rules(
                    normalize_news(input_news), annotation_available_at=annotated
                ),
                recorded_at=recorded,
                origin=DataOrigin.FIXTURE,
            )
        )
    return tuple(events)


def _fixture_news_row(as_of: datetime) -> _NewsRow:
    cutoff = as_utc(as_of)
    start = cutoff - timedelta(minutes=max(WINDOWS_MINUTES))
    days = sorted({start.date(), cutoff.date()})
    state = (
        CoverageState.UNAVAILABLE
        if (cutoff.hour, cutoff.minute) == _UNAVAILABLE_AT
        else CoverageState.PARTIAL
        if (cutoff.hour, cutoff.minute) == _PARTIAL_AT
        else CoverageState.COMPLETE
    )
    coverage = NewsCoverage(
        state=state,
        origin=DataOrigin.FIXTURE,
        available_at=cutoff,
        publisher_groups=(_GROUP,),
        covered_from=start if state is not CoverageState.UNAVAILABLE else None,
        covered_until=(cutoff - (_PARTIAL_GAP if state is CoverageState.PARTIAL else timedelta()))
        if state is not CoverageState.UNAVAILABLE
        else None,
    )
    aggregate = aggregate_news(
        as_of=cutoff,
        origin=DataOrigin.FIXTURE,
        events=(event for day in days for event in _calendar_events(day)),
        coverage=(coverage,),
    )
    values: list[float | None] = []
    for window in aggregate.windows:
        complete = window.coverage is CoverageState.COMPLETE
        values.extend((float(complete), float(window.coverage is CoverageState.PARTIAL)))
        if complete:
            if (
                window.event_counts is None
                or window.relevant_clusters is None
                or window.publisher_group_count is None
            ):
                raise FixtureBenchmarkError(
                    "Incomplete features for a declared complete fixture scope"
                )
            counts = dict(window.event_counts)
            values.extend(
                (
                    float(window.relevant_clusters),
                    float(window.publisher_group_count),
                    *(float(counts[event]) for event in _TOPIC_FIELDS),
                )
            )
        else:
            # Unavailable evidence is not an observed zero for potentially relevant news.
            values.extend([None] * (2 + len(_TOPIC_FIELDS)))
    return _NewsRow(tuple(values), tuple(w.coverage for w in aggregate.windows), aggregate.lineage)


def _market_rows(
    artifact: DatasetArtifact, rows: tuple[FeatureRecord, ...]
) -> dict[datetime, FeatureRecord]:
    manifest = artifact.manifest
    p = manifest.provenance
    if (
        p.mode is not DataMode.FIXTURE
        or p.availability_policy != "FIXTURE"
        or any(row.mode is not DataMode.FIXTURE for row in rows)
        or artifact.dataset_id != manifest.dataset_id
        or manifest.label_file is None
        or manifest.splits
        or p.feature_version != "market-v1"
        or p.label_version != "fixture-label-v1"
        or p.calendar_version != "fixture-calendar-v2"
        or p.grid_minutes != 30
        or p.target_tolerance_seconds % 60
        or not 1 <= manifest.feature_file.rows == len(rows) <= _MAX_ROWS
    ):
        raise FixtureBenchmarkError(
            "News QA requires a verified synthetic 30m market artifact without an existing split"
        )
    by_origin = {row.origin_utc: row for row in rows}
    if len(by_origin) != len(rows):
        raise FixtureBenchmarkError("Duplicate eligible fixture benchmark origin")
    return by_origin


def _source_sha(package: str, filename: str) -> str:
    return hashlib.sha256(files(package).joinpath(filename).read_bytes()).hexdigest()


def _news_manifest(columns: tuple[str, ...]) -> dict[str, object]:
    return {
        "schema": "deepnull.synthetic-rules-calendar.v1",
        "data_mode": "FIXTURE",
        "algorithm": "UTC_ONLY_NOT_DERIVED_FROM_MARKET_OR_LABELS",
        "fixture_scope": _GROUP,
        "templates_sha256": _digest(_TEMPLATES),
        "day_ordinal_shift_modulus_and_step_minutes": _DAY_SHIFT_MINUTES,
        "synthetic_seen_annotation_record_delays_minutes": _CLOCK_LAGS_MINUTES,
        "outage_utc_hh_mm": _UNAVAILABLE_AT,
        "partial_utc_hh_mm": _PARTIAL_AT,
        "partial_coverage_gap_seconds": _PARTIAL_GAP.total_seconds(),
        "feature_order": columns,
        "windows_minutes": WINDOWS_MINUTES,
        "missingness": "NULL_COUNTS_AND_EXPLICIT_COVERAGE_FLAGS",
        "pressure": "NOT_MODELED_BY_LOCAL_RULES",
        "rules_version": ENCODER_VERSION,
        "aggregate_version": AGGREGATE_VERSION,
        "implementation_sha256": {
            name: _source_sha(package, name)
            for package, name in (
                ("deepnull.training", "benchmark_news_fixture.py"),
                ("deepnull.training", "benchmark_fixture.py"),
                ("deepnull.news", "normalize.py"),
                ("deepnull.news", "rules.py"),
                ("deepnull.news", "aggregate.py"),
            )
        },
    }


def _evaluate(
    artifact: DatasetArtifact, records: tuple[FeatureRecord, ...], code_commit: str
) -> dict[str, object]:
    manifest = artifact.manifest
    p = manifest.provenance
    rows = _market_rows(artifact, records)
    label_file = manifest.label_file
    assert label_file is not None  # enforced by the fixture artifact guard
    market_recipe = next(
        recipe
        for recipe in _recipes(tuple(field.name for field in manifest.features))
        if recipe.experiment == "E02"
    )
    source_columns = tuple(FeatureColumn(field, _family(field)) for field in market_recipe.fields)
    experiments = (CatBoostVariant.CROSS_MARKET, CatBoostVariant.CROSS_MARKET_NEWS)
    configs = CatBoostConfig(seed=SEED)
    tolerance = p.target_tolerance_seconds // 60
    policy = SplitPolicy(tolerance_minutes=tolerance, embargo_minutes=60 + tolerance)
    plan = freeze_splits(
        rows,
        dataset_sha256=artifact.dataset_id,
        data_mode="FIXTURE",
        label_available_at=_LabelTimes(rows),
        policy=policy,
    )
    eligible_dev = sorted(
        {t for fold in plan.folds for part in (fold.train, fold.validation) for t in part.origins}
    )
    news = {origin: _fixture_news_row(origin) for origin in eligible_dev}
    by_variant: dict[CatBoostVariant, list[EvaluationSlot]] = {e: [] for e in experiments}
    folds: list[dict[str, object]] = []
    seen: set[datetime] = set()

    def matrix(rows: tuple[FeatureRecord, ...], augmented: bool) -> FeatureMatrix:
        market = _fields(market_recipe.fields, rows)
        if not augmented:
            return FeatureMatrix(source_columns, market)
        return FeatureMatrix(
            source_columns + _FIELDS,
            tuple(
                (*values, *news[row.origin_utc].values)
                for row, values in zip(rows, market, strict=True)
            ),
        )

    for number, fold in enumerate(plan.folds, start=1):
        train, validation = _subset(fold.train, rows), _subset(fold.validation, rows)
        targets, outcomes = _classes(train), _classes(validation)
        if set(targets) != set(Direction) or seen.intersection(fold.validation.origins):
            raise FixtureBenchmarkError(
                "Fixture development folds require disjoint validation and train class support"
            )
        seen.update(fold.validation.origins)
        fold_scores: dict[str, object] = {}
        for variant in experiments:
            augmented = variant is CatBoostVariant.CROSS_MARKET_NEWS
            features_train = matrix(train, augmented)
            model = fit_catboost(TrainingMatrix(features_train, targets), variant, configs)
            if model.feature_names != tuple(column.name for column in features_train.columns):
                raise FixtureBenchmarkError(
                    "Native feature projection does not match the preregistered QA variant"
                )
            probabilities = model.predict_proba(matrix(validation, augmented))
            if len(probabilities) != len(validation):
                raise FixtureBenchmarkError(
                    "Fixture variants must score all identical validation origins"
                )
            slots = tuple(
                EvaluationSlot(
                    origin_id=utc_iso(row.origin_utc),
                    eligibility=Eligibility.ELIGIBLE,
                    resolution=Resolution.RESOLVED,
                    actual=actual,
                    status=ForecastStatus.RESEARCH_ONLY,
                    probabilities=Probabilities(*probs),
                )
                for row, actual, probs in zip(validation, outcomes, probabilities, strict=True)
            )
            by_variant[variant].extend(slots)
            fold_scores[variant.value] = _score(slots)
        folds.append(
            {
                "fold": number,
                "train": _fold_metadata(fold.train, targets),
                "validation": _fold_metadata(fold.validation, outcomes),
                "scores": fold_scores,
            }
        )

    ordered_validation = sorted(seen)
    market, augmented_scores = (tuple(by_variant[exp]) for exp in experiments)
    pairs: list[PairedPrediction] = []
    retained: set[str] = set()
    expiry: datetime | None = None
    for origin, base, extra in zip(ordered_validation, market, augmented_scores, strict=True):
        key = utc_iso(origin)
        if (
            base.origin_id != key
            or extra.origin_id != key
            or base.actual is None
            or base.actual is not extra.actual
            or base.probabilities is None
            or extra.probabilities is None
        ):
            raise FixtureBenchmarkError("Fixture variants diverged from the frozen matched cohort")
        pairs.append(
            PairedPrediction(
                key,
                f"fixture-utc-day:{origin.date().isoformat()}",
                base.actual,
                extra.probabilities,
                base.probabilities,
            )
        )
        if expiry is None or origin > expiry:
            retained.add(key)
            expiry = origin + HORIZON + timedelta(minutes=tolerance)

    news_manifest = _news_manifest(tuple(c.name for c in _FIELDS))
    availability = {
        str(minutes): dict(
            sorted(Counter(news[o].coverage[i].value for o in ordered_validation).items())
        )
        for i, minutes in enumerate(WINDOWS_MINUTES)
    }
    return {
        "schema": "deepnull.fixture-news-dev.v1",
        "data_mode": "FIXTURE",
        "publication_mode": "COLLECT_ONLY",
        "status": "RESEARCH_ONLY",
        "purpose": "SYNTHETIC_SOFTWARE_VERIFICATION_ONLY",
        "suite": "news",
        "split": "dev",
        "holdout_scored": False,
        "fixture_artifact_read_scope": "WHOLE_SYNTHETIC_ARTIFACT_INCLUDING_TAIL_VALIDATED",
        "synthetic_tail_payload_consumed_by_harness": False,
        "authentic_locked_holdout_read": False,
        "calibration_scored": False,
        "uncalibrated": True,
        "real_news_used": False,
        "market_claim_permitted": False,
        "model_artifact_written": False,
        "admitted": False,
        "dataset_id": artifact.dataset_id,
        "dataset_code_commit": p.code_commit,
        "code_commit": code_commit,
        "features_sha256": manifest.feature_file.sha256,
        "labels_sha256": label_file.sha256,
        "split_sha256": plan.sha256,
        "split_manifest": json.loads(plan.manifest_bytes()),
        "split_implementation_sha256": _source_sha("deepnull.training", "splits.py"),
        "class_order": [d.value for d in Direction],
        "seed": SEED,
        "parameters": asdict(configs),
        "catboost_version": version("catboost"),
        "catboost_implementation_sha256": _source_sha("deepnull.models", "catboost.py"),
        "metric_implementation_sha256": _source_sha("deepnull.evaluation", "metrics.py"),
        "feature_order": {
            "E02": market_recipe.fields,
            "E03": (*market_recipe.fields, *(c.name for c in _FIELDS)),
        },
        "news_feature_manifest": news_manifest,
        "news_feature_manifest_sha256": _digest(news_manifest),
        "news_feature_rows": len(news),
        "news_feature_rows_sha256": _digest([(utc_iso(o), asdict(news[o])) for o in eligible_dev]),
        "fixture_news_validation_window_counts": availability,
        "folds": folds,
        "matched_development_oof": {e.value: _score(tuple(v)) for e, v in by_variant.items()},
        "non_overlapping_development_oof": {
            e.value: _score(tuple(row for row in v if row.origin_id in retained))
            for e, v in by_variant.items()
        },
        "paired_fixture_day_bootstrap": {
            "reference": "E02",
            "candidate": "E03",
            "purpose": "SYNTHETIC_QA_NOT_STATISTICAL_ADMISSION",
            "block": "UTC_DAY_OF_SYNTHETIC_FIXTURE_NOT_AN_AUTHENTIC_MARKET_SESSION",
            "n_matched_origins": len(pairs),
            "n_missing_pairs": 0,
            "origins_sha256": _digest([r.origin_id for r in pairs]),
            **asdict(
                paired_session_bootstrap(
                    pairs, seed=SEED, replicates=_REPLICATES, confidence_level=_CONFIDENCE
                )
            ),
        },
    }


def run_news_fixture_benchmark(
    artifact_root: Path, dataset_id: str, *, code_commit: str
) -> dict[str, object]:
    """Only a pinned private fixture namespace can reach the causal QA models."""
    if not isinstance(code_commit, str) or not _REV.fullmatch(code_commit):
        raise FixtureBenchmarkError("Expected the fixture benchmark Git commit SHA")
    try:
        artifact, records = read_verified_dataset(
            artifact_root, mode=DataMode.FIXTURE, dataset_id=dataset_id
        )
        return _evaluate(artifact, records, code_commit)
    except FixtureBenchmarkError:
        raise
    except (ImportError, ValueError, OverflowError):
        raise FixtureBenchmarkError(
            "Verified fixture news benchmark was unavailable or invalid"
        ) from None
