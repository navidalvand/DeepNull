"""Compose only the physically isolated fixture ledger into private archive reads."""

from datetime import datetime
from decimal import Decimal
from typing import cast
from uuid import UUID

from sqlalchemy import Engine

from deepnull.api.forecast_history import (
    ArchivedOutcome,
    ArchiveForecast,
    ArchiveInvalidation,
    ArchiveRead,
    ForecastReadRecord,
    VisibleCohort,
)
from deepnull.api.schemas import DataMode
from deepnull.clock import as_utc
from deepnull.config import Grid
from deepnull.domain.forecast import ForecastStatus, Reason
from deepnull.storage.forecast_ledger import FixtureForecastRow, read_fixture_forecast_ledger


def _money(value: Decimal | None) -> str | None:
    return format(value, "f") if value is not None else None


def _archived(row: FixtureForecastRow) -> ForecastReadRecord:
    if (
        row.data_mode != "FIXTURE"
        or row.forecast_id is None
        or row.issued_at is None
        or row.forecast_status != "NO_SIGNAL"
    ):
        raise ValueError("fixture archive requires a recorded no-signal decision")
    reasons = {Reason(reason) for reason in row.reasons}
    forecast = ArchiveForecast(
        forecast_id=row.forecast_id,
        as_of=row.as_of,
        target_at=row.target_at,
        grid_minutes=cast(Grid, row.grid_minutes),
        issued_at=row.issued_at,
        status=ForecastStatus.NO_SIGNAL,
        reference_price_irr=_money(row.reference_price_irr),
        reference_quote_at=row.reference_quote_at,
        policy_version="fixture-ledger-v1",
        reason_codes=tuple(reason for reason in Reason if reason in reasons),
    )
    outcome = None
    state = row.outcome_status
    if state == "UNRESOLVED" or state == "RESOLVED":
        if row.outcome_revision is None or row.resolved_at is None:
            raise ValueError("fixture outcome lacks immutable revision evidence")
        outcome = ArchivedOutcome(
            state=state,
            revision=row.outcome_revision,
            resolved_at=row.resolved_at,
            actual_direction=row.label,
            actual_log_return=row.actual_return,
            actual_base_quote_at=row.actual_base_quote_at,
            actual_target_quote_at=row.actual_target_quote_at,
            actual_base_price_irr=_money(row.actual_base_price_irr),
            actual_target_price_irr=_money(row.actual_target_price_irr),
            horizon_error_seconds=(
                row.horizon_error_us / 1_000_000 if row.horizon_error_us is not None else None
            ),
            reason_codes=(row.outcome_reason.value,) if row.outcome_reason is not None else (),
        )
    return ForecastReadRecord(cohort="FIXTURE", forecast=forecast, outcome=outcome)


class FixtureForecastReader:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def list_forecasts(self, request: ArchiveRead, /) -> tuple[ForecastReadRecord, ...]:
        if request.data_mode != "FIXTURE" or request.visible_cohorts != ("FIXTURE",):
            return ()
        if request.filters.bundle is not None or request.filters.status not in (
            None,
            ForecastStatus.NO_SIGNAL,
        ):
            return ()
        boundary = request.after
        rows = read_fixture_forecast_ledger(
            self._engine,
            start_at=request.filters.from_at,
            end_at=request.filters.to_at,
            limit=request.maximum_rows,
            finalized_only=True,
            outcome_state=request.filters.resolved_state,
            after=(boundary.at, boundary.entity_id) if boundary is not None else None,
        )
        return tuple(_archived(row) for row in rows)

    def get_forecast(
        self,
        forecast_id: UUID,
        /,
        *,
        data_mode: DataMode,
        visible_cohorts: tuple[VisibleCohort, ...],
        cutoff: datetime,
    ) -> ForecastReadRecord | None:
        if data_mode != "FIXTURE" or visible_cohorts != ("FIXTURE",):
            return None
        from deepnull.storage.forecast_invalidations import (
            FixtureForecastDetail,
            FixtureInvalidationReason,
            FixtureInvalidationRow,
            read_fixture_forecast_detail,
        )

        cutoff = as_utc(cutoff)
        detail = read_fixture_forecast_detail(self._engine, forecast_id=forecast_id, cutoff=cutoff)
        if detail is None:
            return None
        if (
            not isinstance(detail, FixtureForecastDetail)
            or not isinstance(detail.forecast, FixtureForecastRow)
            or type(detail.invalidations) is not tuple
            or len(detail.invalidations) > len(FixtureInvalidationReason)
        ):
            raise ValueError("Invalid fixture forecast detail")
        raw = detail.forecast
        if (
            raw.forecast_id != forecast_id
            or raw.asset_id != "GOLD_18K_IRR_PER_GRAM"
            or raw.slot_state != "FINAL"
            or raw.outcome_status not in {"PENDING", "UNRESOLVED", "RESOLVED"}
            or (
                raw.outcome_status == "PENDING"
                and (raw.outcome_revision is not None or raw.resolved_at is not None)
            )
        ):
            raise ValueError("Fixture forecast detail is outside the requested record")
        record = _archived(raw)
        issued_at = record.forecast.issued_at
        if issued_at > cutoff or (
            record.outcome is not None and record.outcome.resolved_at > cutoff
        ):
            raise ValueError("Fixture forecast detail is outside the requested cutoff")
        invalidations: list[ArchiveInvalidation] = []
        previous: tuple[datetime, str] | None = None
        reasons: set[FixtureInvalidationReason] = set()
        for event in detail.invalidations:
            if not isinstance(event, FixtureInvalidationRow) or not isinstance(
                event.reason, FixtureInvalidationReason
            ):
                raise ValueError("Invalid fixture forecast invalidation")
            stamp = as_utc(event.invalidated_at)
            key = (stamp, event.reason.value)
            if (
                not issued_at < stamp <= cutoff
                or event.reason in reasons
                or (previous is not None and key <= previous)
            ):
                raise ValueError("Fixture invalidation is outside the requested cutoff or order")
            invalidations.append(
                ArchiveInvalidation.model_validate(
                    {
                        "invalidated_at": stamp,
                        "reason": event.reason.value,
                    }
                )
            )
            reasons.add(event.reason)
            previous = key
        return ForecastReadRecord(
            cohort="FIXTURE",
            forecast=record.forecast,
            outcome=record.outcome,
            invalidations=tuple(invalidations),
        )
