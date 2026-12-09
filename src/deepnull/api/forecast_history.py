"""Private forecast archive contract. No prediction, storage write, or admin action."""

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Annotated, Final, Literal, Protocol, Self, cast
from uuid import UUID

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BeforeValidator,
    ConfigDict,
    Field,
    model_validator,
)

from deepnull.api.cursor import CursorCodec, CursorError, PageBoundary, PageScope, filter_digest
from deepnull.api.schemas import DTO, DataMode, Envelope
from deepnull.clock import HORIZON, as_utc
from deepnull.domain.assets import positive_price
from deepnull.domain.forecast import Direction, ForecastStatus, Probabilities, Reason

MaxRows: Final = 200
_ARCHIVE_WINDOW: Final = timedelta(days=90)
_DEFAULT_WINDOW: Final = timedelta(days=30)
_UTC_INPUT = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)"
)
type Identifier = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}$")]
type Money = Annotated[str, Field(pattern=r"^[0-9]{1,20}(\.[0-9]{1,10})?$")]
type FiniteNumber = Annotated[float, Field(strict=True, allow_inf_nan=False)]
type ProbabilityNumber = Annotated[float, Field(strict=True, ge=0, le=1, allow_inf_nan=False)]
type VisibleCohort = Literal["PUBLISHED", "RESEARCH", "FIXTURE"]
type ForecastCohort = VisibleCohort | Literal["SHADOW", "REPLAY"]
type ResolutionState = Literal["PENDING", "RESOLVED", "UNRESOLVED"]
type HistoryErrorCode = Literal["INVALID_RANGE", "INVALID_CURSOR"]


class HistoryRequestError(ValueError):
    def __init__(self, code: HistoryErrorCode) -> None:
        self.code = code
        super().__init__(code)


def _utc_query(value: object) -> object:
    if not isinstance(value, str) or _UTC_INPUT.fullmatch(value) is None:
        raise ValueError("Use an explicit UTC date-time with Z or +00:00")
    return value


type UTCQuery = Annotated[AwareDatetime, BeforeValidator(_utc_query)]
type UTCStamp = Annotated[AwareDatetime, AfterValidator(as_utc)]


class ForecastQuery(DTO):
    from_at: UTCQuery | None = Field(
        default=None, alias="from", description="Inclusive UTC timestamp; repeat on continuation"
    )
    to_at: UTCQuery | None = Field(
        default=None, alias="to", description="Exclusive UTC timestamp; repeat on continuation"
    )
    status: ForecastStatus | None = None
    bundle: Identifier | None = None
    resolved_state: ResolutionState | None = None
    cursor: (
        Annotated[
            str,
            Field(
                min_length=1,
                max_length=768,
                description="Repeat the previous from, to, limit and all non-null filters",
            ),
        ]
        | None
    ) = None
    limit: Annotated[int, Field(ge=1, le=MaxRows)] = 50


class ForecastFilters(DTO):
    from_at: UTCStamp = Field(alias="from")
    to_at: UTCStamp = Field(alias="to")
    status: ForecastStatus | None
    bundle: Identifier | None
    resolved_state: ResolutionState | None
    limit: Annotated[int, Field(ge=1, le=MaxRows)]


class ReadDTO(DTO):
    model_config = ConfigDict(revalidate_instances="always")


class ForecastProbabilities(ReadDTO):
    up: ProbabilityNumber
    flat: ProbabilityNumber
    down: ProbabilityNumber

    def domain(self) -> Probabilities:
        return Probabilities(self.up, self.flat, self.down)

    @model_validator(mode="after")
    def validates_sum(self) -> Self:
        self.domain()
        return self


class ArchiveForecast(ReadDTO):
    forecast_id: UUID
    asset_id: Literal["GOLD_18K_IRR_PER_GRAM"] = "GOLD_18K_IRR_PER_GRAM"
    currency: Literal["IRR"] = "IRR"
    unit: Literal["IRR_PER_GRAM"] = "IRR_PER_GRAM"
    as_of: UTCStamp
    issued_at: UTCStamp
    target_at: UTCStamp
    horizon_minutes: Literal[60] = 60
    grid_minutes: Literal[5, 10, 15, 30, 60]
    status: ForecastStatus
    reference_price_irr: Money | None
    reference_quote_at: UTCStamp | None
    probabilities: ForecastProbabilities | None = None
    direction: Direction | None = None
    confidence: ProbabilityNumber | None = None
    flat_threshold_log_return: Annotated[float, Field(strict=True, gt=0, lt=1)] = 0.002
    model_bundle: Identifier | None = None
    feature_version: Identifier | None = None
    calibration_version: Identifier | None = None
    policy_version: Identifier
    reason_codes: Annotated[tuple[Reason, ...], Field(max_length=len(Reason))] = ()

    @model_validator(mode="after")
    def validate_evidence(self) -> Self:
        if (
            self.target_at - self.as_of != HORIZON
            or self.issued_at < self.as_of
            or (self.reference_price_irr is None) != (self.reference_quote_at is None)
            or (self.reference_quote_at is not None and self.reference_quote_at > self.as_of)
            or self.reason_codes
            != tuple(reason for reason in Reason if reason in self.reason_codes)
        ):
            raise ValueError("Invalid archive forecast timing or evidence")
        if self.reference_price_irr is not None:
            positive_price(Decimal(self.reference_price_irr))
        p = self.probabilities.domain() if self.probabilities is not None else None
        if self.confidence != (p.confidence if p is not None else None) or (
            p is not None and (self.model_bundle is None or self.calibration_version is None)
        ):
            raise ValueError("Invalid confidence or probability provenance")
        if self.status is ForecastStatus.SIGNAL:
            if (
                self.issued_at >= self.target_at
                or p is None
                or self.direction is None
                or self.direction is not p.unique_argmax
                or self.reference_price_irr is None
                or self.reason_codes
            ):
                raise ValueError("A historical signal requires complete approved evidence")
        elif self.direction is not None:
            raise ValueError("Only a recorded signal may expose a signal direction")
        elif self.status is ForecastStatus.NO_SIGNAL and not self.reason_codes:
            raise ValueError("Recorded abstention requires at least one reason")
        return self


type OutcomeReason = Literal[
    "SESSION_UNKNOWN", "MARKET_CLOSED", "BASE_UNAVAILABLE", "TARGET_UNAVAILABLE", "SOURCE_CONFLICT"
]


class ArchivedOutcome(ReadDTO):
    state: Literal["RESOLVED", "UNRESOLVED"]
    revision: Annotated[int, Field(strict=True, ge=1)]
    resolved_at: UTCStamp
    actual_direction: Direction | None = None
    actual_log_return: FiniteNumber | None = None
    actual_base_quote_at: UTCStamp | None = None
    actual_target_quote_at: UTCStamp | None = None
    actual_base_price_irr: Money | None = None
    actual_target_price_irr: Money | None = None
    horizon_error_seconds: Annotated[FiniteNumber, Field(ge=-300, le=300)] | None = None
    reason_codes: Annotated[tuple[OutcomeReason, ...], Field(max_length=5)] = ()

    @model_validator(mode="after")
    def validate_resolution(self) -> Self:
        values = (
            self.actual_direction,
            self.actual_log_return,
            self.actual_base_quote_at,
            self.actual_target_quote_at,
            self.actual_base_price_irr,
            self.actual_target_price_irr,
            self.horizon_error_seconds,
        )
        if self.state == "UNRESOLVED":
            if any(value is not None for value in values) or not self.reason_codes:
                raise ValueError("Unresolved outcome has reasons, not results")
        elif any(value is None for value in values) or self.reason_codes:
            raise ValueError("Resolved outcome requires complete observed evidence")
        else:
            assert (
                self.actual_base_price_irr is not None and self.actual_target_price_irr is not None
            )
            positive_price(Decimal(self.actual_base_price_irr))
            positive_price(Decimal(self.actual_target_price_irr))
        return self


class ArchiveEvidence(ReadDTO):
    kind: Literal["OBSERVATION", "NEWS_EVENT", "QUALITY_POLICY"]
    evidence_id: UUID
    available_at: UTCStamp


class ArchiveInvalidation(ReadDTO):
    invalidated_at: UTCStamp
    reason: Literal["SOURCE_CONFLICT", "DATA_STALE", "MODE_CHANGED", "MODEL_REVOKED"]


class ForecastReadRecord(ReadDTO):
    """Trusted projection port output, not raw records or private provider configuration."""

    cohort: ForecastCohort
    forecast: ArchiveForecast
    outcome: ArchivedOutcome | None = None
    evidence: Annotated[tuple[ArchiveEvidence, ...], Field(max_length=32)] = ()
    invalidations: Annotated[tuple[ArchiveInvalidation, ...], Field(max_length=25)] = ()

    @model_validator(mode="after")
    def validate_record(self) -> Self:
        f, o = self.forecast, self.outcome
        if (
            (f.status is ForecastStatus.SIGNAL and self.cohort not in {"PUBLISHED", "SHADOW"})
            or any(item.available_at > f.as_of for item in self.evidence)
            or any(item.invalidated_at < f.issued_at for item in self.invalidations)
        ):
            raise ValueError("Inconsistent forecast archive cohort or provenance")
        if o is not None:
            if o.resolved_at < f.target_at:
                raise ValueError("Outcome resolved before its target")
            if o.state == "RESOLVED":
                assert o.actual_base_quote_at is not None and o.actual_target_quote_at is not None
                assert o.actual_base_price_irr is not None and o.actual_target_price_irr is not None
                if (
                    o.actual_base_quote_at != f.reference_quote_at
                    or f.reference_price_irr is None
                    or Decimal(o.actual_base_price_irr) != Decimal(f.reference_price_irr)
                    or not o.actual_base_quote_at <= o.actual_target_quote_at <= o.resolved_at
                    or (o.actual_target_quote_at - f.target_at).total_seconds()
                    != o.horizon_error_seconds
                ):
                    raise ValueError("Outcome does not match the recorded forecast")
        return self

    @property
    def resolved_state(self) -> ResolutionState:
        return self.outcome.state if self.outcome is not None else "PENDING"


class ForecastSummary(ArchiveForecast):
    archive_cohort: VisibleCohort
    outcome_state: ResolutionState


class ForecastPage(DTO):
    schema_version: Literal[1] = 1
    generated_at: UTCStamp
    data_mode: DataMode
    mode: Literal["COLLECT_ONLY"] = "COLLECT_ONLY"
    items: Annotated[tuple[ForecastSummary, ...], Field(max_length=MaxRows)]
    next_cursor: str | None
    filters: ForecastFilters


class ForecastDetail(Envelope):
    forecast: ForecastSummary
    outcome: ArchivedOutcome | None
    evidence: Annotated[tuple[ArchiveEvidence, ...], Field(max_length=32)]
    invalidations: Annotated[tuple[ArchiveInvalidation, ...], Field(max_length=25)]


@dataclass(frozen=True, slots=True, kw_only=True)
class ArchiveRead:
    """Port must filter on READ visibility before fetching limit+1 rows, not after."""

    data_mode: DataMode
    filters: ForecastFilters
    after: PageBoundary | None
    maximum_rows: int
    visible_cohorts: tuple[VisibleCohort, ...]


class ForecastReadPort(Protocol):
    def list_forecasts(self, request: ArchiveRead, /) -> tuple[ForecastReadRecord, ...]: ...

    def get_forecast(
        self,
        forecast_id: UUID,
        /,
        *,
        data_mode: DataMode,
        visible_cohorts: tuple[VisibleCohort, ...],
        cutoff: datetime,
    ) -> ForecastReadRecord | None: ...


def _visible_cohorts(mode: DataMode) -> tuple[VisibleCohort, ...]:
    return ("FIXTURE",) if mode == "FIXTURE" else ("PUBLISHED", "RESEARCH")


def _normalize_query(query: ForecastQuery, cutoff: datetime) -> ForecastFilters:
    try:
        until = as_utc(query.to_at) if query.to_at is not None else cutoff
        start = as_utc(query.from_at) if query.from_at is not None else until - _DEFAULT_WINDOW
        if until > cutoff or not timedelta(0) < until - start <= _ARCHIVE_WINDOW:
            raise ValueError
    except (ValueError, OverflowError):
        raise HistoryRequestError("INVALID_RANGE") from None
    return ForecastFilters.model_validate(
        {
            "from": start,
            "to": until,
            "status": query.status,
            "bundle": query.bundle,
            "resolved_state": query.resolved_state,
            "limit": query.limit,
        }
    )


def _normalize(record: ForecastReadRecord, cutoff: datetime) -> ForecastReadRecord:
    """Revalidate all typed boundaries and canonicalize offset timestamps to Z."""
    safe = ForecastReadRecord.model_validate(record)
    if (
        safe.forecast.issued_at > cutoff
        or (safe.outcome is not None and safe.outcome.resolved_at > cutoff)
        or any(event.invalidated_at > cutoff for event in safe.invalidations)
    ):
        raise ValueError("Future-dated archive record")
    return safe


def _summary(record: ForecastReadRecord) -> ForecastSummary:
    return ForecastSummary(
        **record.forecast.model_dump(),
        archive_cohort=cast(VisibleCohort, record.cohort),
        outcome_state=record.resolved_state,
    )


def _digest(filters: ForecastFilters, mode: DataMode) -> str:
    payload = {
        **filters.model_dump(mode="json", by_alias=True),
        "data_mode": mode,
        "visibility": "owner-read-archive-v1",
        "order": "as_of_desc,forecast_id_desc",
    }
    return filter_digest(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii"))


def forecast_page(
    query: ForecastQuery,
    *,
    cutoff: datetime,
    data_mode: DataMode,
    codec: CursorCodec | None,
    port: ForecastReadPort | None,
) -> ForecastPage:
    filters = _normalize_query(query, cutoff)
    digest = _digest(filters, data_mode)
    after: PageBoundary | None = None
    if query.cursor is not None:
        if codec is None or query.from_at is None or query.to_at is None:
            raise HistoryRequestError("INVALID_CURSOR")
        try:
            after = codec.open(
                query.cursor, scope=PageScope.FORECASTS, filters_sha256=digest, now=cutoff
            )
        except CursorError:
            raise HistoryRequestError("INVALID_CURSOR") from None
        if not filters.from_at <= after.at < filters.to_at:
            raise HistoryRequestError("INVALID_CURSOR")
    visible = _visible_cohorts(data_mode)
    request = ArchiveRead(
        data_mode=data_mode,
        filters=filters,
        after=after,
        maximum_rows=query.limit + 1,
        visible_cohorts=visible,
    )
    raw = port.list_forecasts(request) if port is not None else ()
    if not isinstance(raw, tuple) or len(raw) > request.maximum_rows:
        raise ValueError("Archive backend exceeded its page contract")
    items: list[ForecastSummary] = []
    previous = (after.at, after.entity_id.int) if after is not None else None
    seen: set[UUID] = set()
    for candidate in raw:
        if not isinstance(candidate, ForecastReadRecord):
            raise ValueError("Invalid archive backend record")
        if candidate.cohort not in visible:
            continue
        row = _normalize(candidate, cutoff)
        f = row.forecast
        key = (f.as_of, f.forecast_id.int)
        if (
            (previous is not None and key >= previous)
            or f.forecast_id in seen
            or not filters.from_at <= f.as_of < filters.to_at
            or (filters.status is not None and f.status is not filters.status)
            or (filters.bundle is not None and f.model_bundle != filters.bundle)
            or (filters.resolved_state is not None and row.resolved_state != filters.resolved_state)
        ):
            raise ValueError("Archive backend violated its scoped ordering or filters")
        seen.add(f.forecast_id)
        previous = key
        items.append(_summary(row))
    next_cursor = None
    if len(items) > query.limit:
        if codec is None:
            raise ValueError("Paging key is unavailable")
        last = items[query.limit - 1]
        next_cursor = codec.seal(
            PageBoundary(at=last.as_of, entity_id=last.forecast_id),
            scope=PageScope.FORECASTS,
            filters_sha256=digest,
            now=cutoff,
        )
    return ForecastPage(
        generated_at=cutoff,
        data_mode=data_mode,
        items=tuple(items[: query.limit]),
        next_cursor=next_cursor,
        filters=filters,
    )


def forecast_details(
    forecast_id: UUID, *, cutoff: datetime, data_mode: DataMode, port: ForecastReadPort | None
) -> ForecastDetail | None:
    if port is None:
        return None
    visible = _visible_cohorts(data_mode)
    cutoff = as_utc(cutoff)
    candidate = port.get_forecast(
        forecast_id, data_mode=data_mode, visible_cohorts=visible, cutoff=cutoff
    )
    if candidate is None:
        return None
    if not isinstance(candidate, ForecastReadRecord):
        raise ValueError("Invalid archive backend record")
    if candidate.cohort not in visible:
        return None
    row = _normalize(candidate, cutoff)
    if row.forecast.forecast_id != forecast_id:
        raise ValueError("Forecast archive identity mismatch")
    return ForecastDetail(
        server_time=cutoff,
        data_mode=data_mode,
        forecast=_summary(row),
        outcome=row.outcome,
        evidence=row.evidence,
        invalidations=row.invalidations,
    )
