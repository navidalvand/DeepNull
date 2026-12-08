"""Compose only the physically isolated fixture ledger into private archive reads."""

from decimal import Decimal
from typing import cast
from uuid import UUID

from sqlalchemy import Engine

from deepnull.api.forecast_history import (
    ArchivedOutcome,
    ArchiveForecast,
    ArchiveRead,
    ForecastReadRecord,
    VisibleCohort,
)
from deepnull.api.schemas import DataMode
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
    ) -> ForecastReadRecord | None:
        if data_mode != "FIXTURE" or visible_cohorts != ("FIXTURE",):
            return None
        rows = read_fixture_forecast_ledger(
            self._engine, forecast_id=forecast_id, finalized_only=True, limit=1
        )
        return _archived(rows[0]) if rows else None
