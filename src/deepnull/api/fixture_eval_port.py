"""Read a pinned native fixture benchmark in memory. No file, network, or activation path."""

import hashlib
import hmac
import json
import math
import re
from datetime import date, datetime, timedelta
from typing import Annotated, Final, Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, ConfigDict, Field

from deepnull.api.evaluation_read import (
    ClassPrecision,
    ClassRecall,
    CompletedReport,
    ConfusionMatrix,
    Counts,
    EvaluationRead,
    EvaluationReadPort,
    EvaluationReadRecord,
    Interval,
    MeasuredMetrics,
    ReliabilityBin,
)
from deepnull.clock import as_utc, utc_iso

_MAX_BYTES: Final = 1_048_576
_BOOTSTRAP_REPLICATES: Final = 512
_BOOTSTRAP_CONFIDENCE: Final = 0.95
_SHA = re.compile(r"[0-9a-f]{64}")
_KEYS: Final = frozenset(
    {"prior", "persistence", "logistic", "economic_reference", "catboost_gold", "catboost_cross"}
)
_CLASSES: Final = ("UP", "FLAT", "DOWN")
_FLAGS: Final = (
    "holdout_scored",
    "calibration_scored",
    "market_claim_permitted",
    "model_artifact_written",
    "admitted",
)
type _N = Annotated[int, Field(ge=0, le=2000)]
type _R = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]


class FixtureEvaluationRefused(ValueError):
    """The supplied bytes cannot be treated as completed fixture evidence."""


class _Input(BaseModel):
    model_config = ConfigDict(strict=True)


class _Selection(_Input):
    selected: _N


class _Class(_Input):
    direction: Literal["UP", "FLAT", "DOWN"]
    support: _N
    predicted: _N
    recall: _R | None
    precision: _R | None


class _Score(_Input):
    all_slots: _N
    closed: _N
    other_ineligible: _N
    eligible: _N
    issued_eligible: _N
    resolved_eligible: _N
    unresolved_eligible: _N
    pending_eligible: _N
    no_signal_eligible: _N
    missing_prediction_eligible: _N
    valid_prediction_eligible: _N
    probability_scored: _N
    hard_scored: _N
    policy: _Selection

    def verify(self, cohort_rows: int) -> None:
        if (
            cohort_rows == 0
            or not self.all_slots
            == self.eligible
            == self.issued_eligible
            == self.resolved_eligible
            == self.valid_prediction_eligible
            == self.probability_scored
            == cohort_rows
            or self.hard_scored > cohort_rows
            or any(
                (
                    self.closed,
                    self.other_ineligible,
                    self.unresolved_eligible,
                    self.pending_eligible,
                    self.no_signal_eligible,
                    self.missing_prediction_eligible,
                    self.policy.selected,
                )
            )
        ):
            raise FixtureEvaluationRefused(
                "Fixture benchmark scorecard disagrees with its matched OOF cohort"
            )


class _HardScore(_Score):
    # Native core v2 always records these together; a partial v2 score is invalid.
    confusion: Annotated[
        list[Annotated[list[_N], Field(min_length=3, max_length=3)]],
        Field(min_length=3, max_length=3),
    ]
    class_scores: Annotated[list[_Class], Field(min_length=3, max_length=3)]

    def classification(self) -> tuple[ClassRecall, ClassPrecision, ConfusionMatrix]:
        if tuple(item.direction for item in self.class_scores) != _CLASSES or any(
            item.support != sum(self.confusion[i])
            or item.predicted != sum(row[i] for row in self.confusion)
            for i, item in enumerate(self.class_scores)
        ):
            raise FixtureEvaluationRefused(
                "Fixture confusion rows or columns disagree with recorded class counts"
            )
        matrix = ConfusionMatrix.model_validate(
            {"class_order": _CLASSES, "counts": self.confusion, "hard_scored": self.hard_scored}
        )
        up, flat, down = (item.recall for item in self.class_scores)
        recall = ClassRecall(up=up, flat=flat, down=down)
        up, flat, down = (item.precision for item in self.class_scores)
        precision = ClassPrecision(up=up, flat=flat, down=down)
        if not matrix.agrees_with(recall, precision):
            raise FixtureEvaluationRefused(
                "Fixture class precision or recall disagrees with hard-scored denominators"
            )
        return recall, precision, matrix


class _FullScore(_HardScore):
    log_loss: Annotated[float, Field(ge=0, allow_inf_nan=False)]
    brier: Annotated[float, Field(ge=0, le=2, allow_inf_nan=False)]
    macro_f1: _R | None
    balanced_accuracy: _R | None
    ece: _R | None
    reliability: Annotated[list[ReliabilityBin], Field(max_length=20)]

    def metrics(self) -> MeasuredMetrics:
        if sum(item.count for item in self.reliability) != self.hard_scored:
            raise FixtureEvaluationRefused(
                "Fixture reliability counts disagree with hard-scored rows"
            )
        recall, precision, matrix = self.classification()
        return MeasuredMetrics(
            log_loss=self.log_loss,
            brier=self.brier,
            macro_f1=self.macro_f1,
            balanced_accuracy=self.balanced_accuracy,
            ece=self.ece,
            class_recall=recall,
            class_precision=precision,
            confusion_matrix=matrix,
            reliability=tuple(self.reliability),
        )


class _Pair(_Input):
    interval_status: Literal["COMPUTED_FIXTURE_ONLY", "INSUFFICIENT_BLOCKS"]
    n_origins: _N
    n_eligible_origins: _N
    n_missing_pairs: _N
    n_sessions: _N
    replicates_used: Annotated[int, Field(ge=0, le=10_000)]
    candidate_loss: Annotated[float, Field(ge=0, allow_inf_nan=False)]
    control_loss: Annotated[float, Field(ge=0, allow_inf_nan=False)]
    mean_log_loss_gain: Annotated[float, Field(allow_inf_nan=False)]
    lower: Annotated[float, Field(allow_inf_nan=False)] | None
    upper: Annotated[float, Field(allow_inf_nan=False)] | None
    confidence_level: Annotated[float, Field(gt=0, lt=1, allow_inf_nan=False)]

    def interval(
        self, *, sample_size: int, n_blocks: int, loss: float, reference: float
    ) -> Interval | None:
        if (
            self.n_origins != sample_size
            or self.n_eligible_origins != sample_size
            or self.n_missing_pairs != 0
            or self.n_sessions != n_blocks
            or self.candidate_loss != loss
            or self.control_loss != reference
            or self.confidence_level != _BOOTSTRAP_CONFIDENCE
            or not math.isclose(self.mean_log_loss_gain, reference - loss, abs_tol=1e-12)
        ):
            raise FixtureEvaluationRefused(
                "Fixture paired evidence disagrees with its OOF scorecard"
            )
        if self.interval_status == "INSUFFICIENT_BLOCKS":
            if (
                n_blocks >= 2
                or self.lower is not None
                or self.upper is not None
                or self.replicates_used != 0
            ):
                raise FixtureEvaluationRefused("Unexpected interval on insufficient fixture blocks")
            return None
        if (
            self.lower is None
            or self.upper is None
            or self.replicates_used != _BOOTSTRAP_REPLICATES
        ):
            raise FixtureEvaluationRefused("Missing completed fixture bootstrap bounds")
        return Interval(
            method="PAIRED_DAY_BOOTSTRAP",
            metric="PAIRED_LOG_LOSS_DELTA",
            estimate=self.mean_log_loss_gain,
            lower=self.lower,
            upper=self.upper,
            confidence_level=self.confidence_level,
            samples=n_blocks,
        )


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise FixtureEvaluationRefused("Expected a fixture benchmark JSON object")
    return value


def _keys(value: object) -> dict[str, object]:
    result = _object(value)
    if set(result) != _KEYS:
        raise FixtureEvaluationRefused("Unexpected core fixture candidate set")
    return result


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise FixtureEvaluationRefused("Duplicate fixture evaluation JSON key")
    return result


def _finite_float(value: str) -> float:
    result = float(value)
    if not math.isfinite(result):
        raise FixtureEvaluationRefused("Non-finite fixture evaluation JSON number")
    return result


def _sha(value: object) -> str:
    if not isinstance(value, str) or _SHA.fullmatch(value) is None:
        raise FixtureEvaluationRefused("Missing or invalid pinned fixture evaluation SHA-256")
    return value


def _canonical_sha(obj: object) -> str:
    data = json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("ascii")
    return hashlib.sha256(data).hexdigest()


def _utc(value: object) -> datetime:
    if not isinstance(value, str):
        raise FixtureEvaluationRefused("Expected a canonical fixture benchmark UTC timestamp")
    parsed = as_utc(datetime.fromisoformat(value))
    if utc_iso(parsed) != value:
        raise FixtureEvaluationRefused("Expected a canonical fixture benchmark UTC timestamp")
    return parsed


def _n(value: object) -> int:
    if type(value) is not int or not 1 <= value <= 2_000:
        raise FixtureEvaluationRefused("Invalid completed fixture cohort count")
    return value


def _period(doc: dict[str, object], split: dict[str, object]) -> tuple[datetime, datetime, int]:
    folds, frozen = doc.get("folds"), split.get("folds")
    if (
        not isinstance(folds, list)
        or not isinstance(frozen, list)
        or len(folds) != 5
        or len(frozen) != 5
    ):
        raise FixtureEvaluationRefused("Expected the fixture development fold manifests")
    start: datetime | None = None
    last: datetime | None = None
    count = 0
    cal = _utc(_object(split.get("calibration")).get("raw_start"))
    holdout = _utc(_object(split.get("sealed_holdout")).get("first"))
    for i, (fold, pinned) in enumerate(zip(folds, frozen, strict=True), start=1):
        entry = _object(fold)
        val = _object(entry.get("validation"))
        stamp = _object(_object(pinned).get("validation"))
        left, right = _utc(val.get("from")), _utc(val.get("through"))
        kept = _n(val.get("row_count"))
        if (
            type(entry.get("fold")) is not int
            or entry.get("fold") != i
            or left > right
            or (last is not None and left <= last)
            or not right < _utc(stamp.get("boundary_exclusive")) <= cal < holdout
            or val.get("from") != stamp.get("first_kept")
            or val.get("through") != stamp.get("last_kept")
            or kept != _n(stamp.get("kept"))
            or _sha(val.get("origins_sha256")) != _sha(stamp.get("kept_origins_sha256"))
        ):
            raise FixtureEvaluationRefused(
                "Fixture validation range disagrees with frozen split membership"
            )
        if start is None:
            start = left
        last = right
        count += kept
    assert start is not None and last is not None
    return start, last + timedelta(microseconds=1), _n(count)


def _cohort(raw: object, *, start: datetime, end: datetime) -> tuple[dict[str, object], int, int]:
    cohort = _object(raw)
    count = _n(cohort.get("n_eligible_origins"))
    _sha(cohort.get("origins_sha256"))
    _sha(cohort.get("block_membership_sha256"))
    blocks = _object(cohort.get("fixture_day_block_counts"))
    prefix = "fixture-utc-day:"
    if sum(_n(value) for value in blocks.values()) != count:
        raise FixtureEvaluationRefused("Fixture day counts disagree with the paired cohort")
    for label in blocks:
        if not label.startswith(prefix):
            raise FixtureEvaluationRefused("Expected synthetic UTC day blocks only")
        stamp = date.fromisoformat(label[len(prefix) :])
        if (
            label != prefix + stamp.isoformat()
            or not start.date() <= stamp <= (end - timedelta(microseconds=1)).date()
        ):
            raise FixtureEvaluationRefused("Fixture day block outside the evaluation period")
    return _keys(cohort.get("comparisons")), count, len(blocks)


def _records(
    doc: dict[str, object], digest: str, completed: datetime
) -> tuple[EvaluationReadRecord, ...]:
    qualifiers = {
        "data_mode": "FIXTURE",
        "publication_mode": "COLLECT_ONLY",
        "status": "RESEARCH_ONLY",
        "purpose": "SYNTHETIC_SOFTWARE_VERIFICATION_ONLY",
        "suite": "core",
        "split": "dev",
        "primary_metric": "multiclass_log_loss",
        "class_order": list(_CLASSES),
    }
    if (
        type(doc.get("schema_version")) is not int
        or doc.get("schema_version") != 2
        or any(doc.get(field) != required for field, required in qualifiers.items())
        or any(doc.get(flag) is not False for flag in _FLAGS)
        or doc.get("uncalibrated") is not True
    ):
        raise FixtureEvaluationRefused(
            "Expected a completed, uncalibrated fixture core dev benchmark only"
        )
    split, method = _object(doc.get("split_manifest")), _object(doc.get("comparison_policy"))
    method_sha = _sha(doc.get("comparison_policy_sha256"))
    if (
        split.get("schema") != "deepnull.temporal-split.v2"
        or split.get("data_mode") != "FIXTURE"
        or split.get("dataset_sha256") != _sha(doc.get("dataset_id"))
        or _canonical_sha(split) != _sha(doc.get("split_sha256"))
        or _canonical_sha(method) != method_sha
        or method.get("reference") != "prior"
        or method.get("reference_selection")
        != "FIXED_TRAIN_DISTRIBUTION_PRIOR_FOR_QA_NOT_CERTIFIED_STRONGEST"
        or method.get("purpose") != "SYNTHETIC_DIAGNOSTIC_NOT_ADMISSION_EVIDENCE"
        or method.get("replicates") != _BOOTSTRAP_REPLICATES
        or method.get("confidence_level") != _BOOTSTRAP_CONFIDENCE
        or method.get("block_id") != "FIXTURE_UTC_DAY_ONLY_NOT_AUTHENTIC_MARKET_SESSION"
        or method.get("cohort") != "PURGED_DEVELOPMENT_OUT_OF_FOLD_ONLY"
        or method.get("difference") != "REFERENCE_MINUS_CANDIDATE_LOG_LOSS"
        or method.get("bootstrap") != "PAIRED_WHOLE_BLOCK_ROW_WEIGHTED_PERCENTILE"
    ):
        raise FixtureEvaluationRefused(
            "Fixture split or comparison methodology could not be verified"
        )
    start, end, rows = _period(doc, split)
    paired, oof, sessions = _cohort(doc.get("paired_development_oof"), start=start, end=end)
    _, nonoverlap, _ = _cohort(
        doc.get("paired_non_overlapping_development_oof"), start=start, end=end
    )
    if not 1 <= nonoverlap <= oof == rows:
        raise FixtureEvaluationRefused("Unexpected matched/resolved fixture cohort denominators")
    all_scores = {
        key: _FullScore.model_validate(value)
        for key, value in _keys(doc.get("development_oof")).items()
    }
    non_scores = _keys(doc.get("non_overlapping_development_oof"))
    ids = {key: f"fixture-{key}-{digest}" for key in _KEYS}
    out: list[EvaluationReadRecord] = []
    for key, score in all_scores.items():
        score.verify(oof)
        subset = _HardScore.model_validate(non_scores[key])
        subset.verify(nonoverlap)
        _, _, subset_matrix = subset.classification()
        if any(
            part > whole
            for row, full_row in zip(subset_matrix.counts, score.confusion, strict=True)
            for part, whole in zip(row, full_row, strict=True)
        ):
            raise FixtureEvaluationRefused(
                "Fixture non-overlapping confusion is not a subset of the full OOF confusion"
            )
        interval = _Pair.model_validate(paired[key]).interval(
            sample_size=oof,
            n_blocks=sessions,
            loss=score.log_loss,
            reference=all_scores["prior"].log_loss,
        )
        out.append(
            EvaluationReadRecord(
                cohort="FIXTURE_QA",
                data_mode="FIXTURE",
                read_permitted=True,
                report=CompletedReport(
                    report_id=uuid5(NAMESPACE_URL, f"deepnull:fixture-evaluation:{digest}/{key}"),
                    bundle_id=ids[key],
                    baseline_id=ids["prior"] if key != "prior" else None,
                    report_version=f"fixture-core-dev-v2-{digest}",
                    methodology_version=f"fixture-uncalibrated-oof-v2-{method_sha}",
                    period_start=start,
                    period_end=end,
                    completed_at=completed,
                    counts=Counts(
                        scheduled=score.all_slots,
                        eligible=score.eligible,
                        issued=score.issued_eligible,
                        accepted=score.policy.selected,
                        resolved=score.resolved_eligible,
                        unresolved=score.unresolved_eligible,
                        scored=score.probability_scored,
                        non_overlapping_resolved=subset.resolved_eligible,
                        sessions=sessions,
                    ),
                    metrics=score.metrics(),
                    uncertainty=interval if key != "prior" else None,
                ),
            )
        )
    return tuple(sorted(out, key=lambda row: row.report.report_id.int, reverse=True))


def fixture_evaluation_port(
    content: bytes | None,
    *,
    expected_sha256: str | None = None,
    completed_at: datetime | None = None,
) -> EvaluationReadPort | None:
    """Project a trusted SHA-pinned benchmark; bind only on physical fixture opt-in.

    Identity fields are local research IDs scoped to the report bytes, never
    registry IDs. `completed_at` is an externally attested UTC timestamp, not
    inferred from filesystem state. OOF `issued` counts offline predictions and
    `sessions` counts the fixed synthetic UTC-day blocks, not live operations.
    No report and no metadata is explicit absence; partial/error input is refused.
    """
    if content is None and expected_sha256 is None and completed_at is None:
        return None
    if type(content) is not bytes or not 1 <= len(content) <= _MAX_BYTES or completed_at is None:
        raise FixtureEvaluationRefused(
            "Provide bounded fixture benchmark bytes and trusted completion time"
        )
    digest = _sha(expected_sha256)
    if not hmac.compare_digest(hashlib.sha256(content).hexdigest(), digest):
        raise FixtureEvaluationRefused("Fixture evaluation does not match the pinned SHA-256")
    try:
        doc = _object(
            json.loads(
                content.decode("utf-8"),
                object_pairs_hook=_unique,
                parse_constant=_finite_float,
                parse_float=_finite_float,
            )
        )
        records = _records(doc, digest, as_utc(completed_at))
    except FixtureEvaluationRefused:
        raise
    except (ValueError, RecursionError, OverflowError) as exc:
        raise FixtureEvaluationRefused(
            "Invalid fixture evaluation content or completion time"
        ) from exc

    def read(request: EvaluationRead) -> tuple[EvaluationReadRecord, ...]:
        if request.data_mode != "FIXTURE" or request.filters.cohort != "FIXTURE_QA":
            return ()
        return tuple(
            row
            for row in records
            if request.filters.from_at
            <= row.report.period_start
            < row.report.period_end
            <= request.filters.to_at
            and row.report.completed_at <= request.cutoff
            and request.filters.bundle_id in (None, row.report.bundle_id)
        )[: request.maximum_rows]

    return read
