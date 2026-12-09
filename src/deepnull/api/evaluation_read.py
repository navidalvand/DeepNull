"""Private read-only access to precomputed, separately labeled evaluation reports."""

import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from itertools import pairwise
from typing import Annotated, Final, Literal, Self
from uuid import UUID

from pydantic import Field, computed_field, model_validator

from deepnull.api.forecast_history import FiniteNumber, Identifier, ReadDTO, UTCStamp
from deepnull.api.read_paging import DateQuery, ReadRefused, bound_page, dates
from deepnull.api.schemas import DTO, DataMode, Envelope

type Cohort = Literal["DEVELOPMENT", "LOCKED_HOLDOUT", "PROSPECTIVE", "FIXTURE_QA"]
type StoredCohort = Cohort | Literal["SHADOW", "REPLAY"]
type Count = Annotated[int, Field(strict=True, ge=0, le=1_000_000_000)]
type Ratio = Annotated[FiniteNumber, Field(ge=0, le=1)]
type ConfusionRow = tuple[Count, Count, Count]
_RATIO_TOLERANCE: Final = 1e-12


class EvaluationQuery(DateQuery):
    bundle_id: Identifier | None = None
    cohort: Cohort | None = None
    limit: Annotated[int, Field(ge=1, le=200)] = 50


class EvaluationFilters(DTO):
    from_at: UTCStamp = Field(alias="from")
    to_at: UTCStamp = Field(alias="to")
    bundle_id: Identifier | None
    cohort: Cohort
    limit: Annotated[int, Field(ge=1, le=200)]


class Counts(ReadDTO):
    scheduled: Count
    eligible: Count
    issued: Count
    accepted: Count
    resolved: Count
    unresolved: Count
    scored: Count
    non_overlapping_resolved: Count
    sessions: Count

    @model_validator(mode="after")
    def check_counts(self) -> Self:
        if (
            not 0 <= self.accepted <= self.issued <= self.eligible <= self.scheduled
            or self.resolved + self.unresolved > self.eligible
            or self.scored > min(self.issued, self.resolved)
            or self.non_overlapping_resolved > self.resolved
        ):
            raise ValueError("Inconsistent report denominators")
        return self


class ClassRecall(ReadDTO):
    up: Ratio | None
    flat: Ratio | None
    down: Ratio | None


class ClassPrecision(ClassRecall):
    """Precision by predicted class; null when that column has no predictions."""


class ConfusionMatrix(ReadDTO):
    """Actual rows and unique-argmax prediction columns, both UP, FLAT, DOWN."""

    class_order: tuple[Literal["UP"], Literal["FLAT"], Literal["DOWN"]]
    counts: tuple[ConfusionRow, ConfusionRow, ConfusionRow]
    hard_scored: Count

    @model_validator(mode="after")
    def verify_total(self) -> Self:
        if sum(sum(row) for row in self.counts) != self.hard_scored:
            raise ValueError("Confusion counts disagree with hard-scored rows")
        return self

    def agrees_with(self, recall: ClassRecall, precision: ClassPrecision) -> bool:
        actual = (recall.up, recall.flat, recall.down)
        predicted = (precision.up, precision.flat, precision.down)
        return all(
            _ratio_agrees(r, self.counts[i][i], sum(self.counts[i]))
            and _ratio_agrees(p, self.counts[i][i], sum(row[i] for row in self.counts))
            for i, (r, p) in enumerate(zip(actual, predicted, strict=True))
        )


def _ratio_agrees(measured: float | None, hits: int, observations: int) -> bool:
    if observations == 0:
        return measured is None
    return measured is not None and math.isclose(
        measured, hits / observations, rel_tol=0.0, abs_tol=_RATIO_TOLERANCE
    )


class ReliabilityBin(ReadDTO):
    lower: Ratio
    upper: Ratio
    count: Count
    mean_confidence: Ratio | None
    accuracy: Ratio | None

    @model_validator(mode="after")
    def check_bin(self) -> Self:
        if (
            not self.lower < self.upper
            or (
                (self.count > 0) != (self.mean_confidence is not None and self.accuracy is not None)
            )
            or (self.count == 0 and (self.mean_confidence is not None or self.accuracy is not None))
        ):
            raise ValueError("Inconsistent reliability bin evidence")
        if (
            self.mean_confidence is not None
            and not self.lower <= self.mean_confidence <= self.upper
        ):
            raise ValueError("Mean confidence outside the measurement bucket")
        return self


class Interval(ReadDTO):
    method: Literal[
        "PAIRED_SESSION_BOOTSTRAP", "PAIRED_DAY_BOOTSTRAP", "PAIRED_TIME_BLOCK_BOOTSTRAP"
    ]
    metric: Literal["PAIRED_LOG_LOSS_DELTA"]
    estimate: FiniteNumber
    lower: FiniteNumber
    upper: FiniteNumber
    confidence_level: Annotated[Ratio, Field(gt=0, lt=1)]
    samples: Annotated[Count, Field(ge=2)]

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if not self.lower <= self.upper:
            raise ValueError("Invalid uncertainty interval bounds")
        return self


class MeasuredMetrics(ReadDTO):
    log_loss: Annotated[FiniteNumber, Field(ge=0)]
    brier: Annotated[FiniteNumber, Field(ge=0, le=2)]
    macro_f1: Ratio | None = None
    balanced_accuracy: Ratio | None = None
    ece: Ratio | None = None
    class_recall: ClassRecall | None = None
    class_precision: ClassPrecision | None = None
    confusion_matrix: ConfusionMatrix | None = None
    reliability: Annotated[tuple[ReliabilityBin, ...], Field(max_length=20)] = ()

    @model_validator(mode="after")
    def verify_hard_classification(self) -> Self:
        matrix, precision, recall = self.confusion_matrix, self.class_precision, self.class_recall
        if matrix is None and precision is None:
            return self  # Existing completed records may not carry this measurement.
        if (
            matrix is None
            or precision is None
            or recall is None
            or not matrix.agrees_with(recall, precision)
        ):
            raise ValueError("Incomplete or inconsistent hard classification metrics")
        return self


class CompletedReport(ReadDTO):
    report_id: UUID
    bundle_id: Identifier
    baseline_id: Identifier | None = None
    report_version: Identifier
    methodology_version: Identifier
    period_start: UTCStamp
    period_end: UTCStamp
    completed_at: UTCStamp
    counts: Counts
    metrics: MeasuredMetrics
    uncertainty: Interval | None = None

    @model_validator(mode="after")
    def measured_only(self) -> Self:
        bins = self.metrics.reliability
        bin_total = sum(item.count for item in bins)
        matrix = self.metrics.confusion_matrix
        if (
            not self.period_start < self.period_end <= self.completed_at
            or self.counts.scored < 1
            or bin_total > self.counts.scored
            or (
                matrix is not None
                and (
                    matrix.hard_scored > self.counts.scored
                    or (bins and bin_total != matrix.hard_scored)
                )
            )
            or any(left.upper > right.lower for left, right in pairwise(bins))
            or (
                self.uncertainty is not None
                and (self.uncertainty.samples > self.counts.scored or self.baseline_id is None)
            )
        ):
            raise ValueError("Invalid completed evaluation evidence")
        return self

    @computed_field
    def eligible_coverage(self) -> float:
        """Accepted divided by eligible; scored evidence proves this denominator positive."""
        return self.counts.accepted / self.counts.eligible


class EvaluationReadRecord(ReadDTO):
    report: CompletedReport
    cohort: StoredCohort
    data_mode: DataMode
    read_permitted: Annotated[bool, Field(strict=True)]

    @model_validator(mode="after")
    def fixture_hard_detail_only(self) -> Self:
        if self.report.metrics.confusion_matrix is not None and (
            self.data_mode != "FIXTURE" or self.cohort != "FIXTURE_QA"
        ):
            raise ValueError("Hard classification detail requires the fixture QA cohort")
        return self


class EvaluationPage(Envelope):
    generated_at: UTCStamp
    status: Literal["RESEARCH_ONLY", "NO_COMPLETED_REPORT"]
    filters: EvaluationFilters
    items: Annotated[tuple[CompletedReport, ...], Field(max_length=200)]


@dataclass(frozen=True, slots=True, kw_only=True)
class EvaluationRead:
    filters: EvaluationFilters
    data_mode: DataMode
    cutoff: datetime
    maximum_rows: int


type EvaluationReadPort = Callable[[EvaluationRead], tuple[EvaluationReadRecord, ...]]


def evaluation_page(
    query: EvaluationQuery,
    *,
    cutoff: datetime,
    data_mode: DataMode,
    port: EvaluationReadPort | None,
) -> EvaluationPage:
    start, end = dates(query, cutoff)
    cohort = query.cohort or ("FIXTURE_QA" if data_mode == "FIXTURE" else "DEVELOPMENT")
    filters = EvaluationFilters.model_validate(
        {
            "from": start,
            "to": end,
            "bundle_id": query.bundle_id,
            "cohort": cohort,
            "limit": query.limit,
        }
    )
    request = EvaluationRead(
        filters=filters, data_mode=data_mode, cutoff=cutoff, maximum_rows=query.limit + 1
    )
    applicable = (cohort == "FIXTURE_QA") == (data_mode == "FIXTURE")
    raw = port(request) if port is not None and applicable else ()
    bound_page(raw, request.maximum_rows)
    items: list[CompletedReport] = []
    ids: set[UUID] = set()
    last: tuple[datetime, int] | None = None
    for candidate in raw:
        if not isinstance(candidate, EvaluationReadRecord):
            raise ValueError("Unexpected evaluation projection")
        if (
            not candidate.read_permitted
            or candidate.data_mode != data_mode
            or candidate.cohort != cohort
        ):
            continue
        row = EvaluationReadRecord.model_validate(candidate).report
        key = (row.completed_at, row.report_id.int)
        if (
            row.report_id in ids
            or (last is not None and key >= last)
            or not start <= row.period_start < row.period_end <= end
            or row.completed_at > cutoff
            or (query.bundle_id is not None and row.bundle_id != query.bundle_id)
        ):
            raise ValueError("Unexpected report window, ordering or fitted bundle")
        ids.add(row.report_id)
        last = key
        items.append(row)
    if len(items) > query.limit:
        raise ReadRefused("REPORT_LIMIT_EXCEEDED")
    return EvaluationPage(
        server_time=cutoff,
        generated_at=cutoff,
        data_mode=data_mode,
        status="RESEARCH_ONLY" if items else "NO_COMPLETED_REPORT",
        filters=filters,
        items=tuple(items),
    )
