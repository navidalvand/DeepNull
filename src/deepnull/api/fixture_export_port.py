"""Operator export adapter for the physically isolated synthetic forecast ledger."""

from datetime import datetime
from hashlib import sha256
from typing import Final

from sqlalchemy import Engine

from deepnull.api.evidence_csv import (
    ExportGrant,
    ExportQuery,
    ExportReadPort,
    ExportRefused,
    ExportRow,
    validate_range,
)
from deepnull.api.fixture_forecast_port import FixtureForecastReader
from deepnull.api.forecast_history import ArchiveRead, ForecastFilters, ForecastReadRecord
from deepnull.api.schemas import DataMode
from deepnull.clock import as_utc
from deepnull.domain.forecast import ForecastStatus

_MAX_FIXTURE_EXPORT_ROWS: Final = 200

FIXTURE_EXPORT_POLICY_VERSION: Final = "deepnull.synthetic-forecast-export.v1"
FIXTURE_EXPORT_POLICY_SHA256: Final = sha256(
    (
        f"{FIXTURE_EXPORT_POLICY_VERSION}\n"
        "operator-only;physical-fixture-ledger;synthetic-fixture-no-signal-only;"
        "exact-forecast-id-and-outcome-revision;summary-only;"
        f"fixed-server-cutoff;half-open-max-90-utc-days;max-{_MAX_FIXTURE_EXPORT_ROWS}-rows;no-truncation"
    ).encode("ascii")
).hexdigest()


def _grant(record: ForecastReadRecord, cutoff: datetime) -> ExportRow:
    forecast, outcome = record.forecast, record.outcome
    if (
        record.cohort != "FIXTURE"
        or forecast.status is not ForecastStatus.NO_SIGNAL
        or forecast.policy_version != "fixture-ledger-v1"
        or forecast.model_bundle is not None
        or forecast.feature_version is not None
        or forecast.calibration_version is not None
        or record.evidence
        or record.invalidations
        or forecast.issued_at > cutoff
        or (outcome is not None and outcome.resolved_at > cutoff)
    ):
        # The restricted reader shows the latest stored outcome, not arbitrary
        # historical revisions. If it advanced after the cutoff, refuse rather
        # than invent a pending outcome or silently drop a matching row.
        raise ExportRefused("evidence export lacks bounded synthetic fixture provenance")
    return ExportRow(
        record=record,
        grant=ExportGrant(
            forecast_id=forecast.forecast_id,
            outcome_revision=outcome.revision if outcome is not None else None,
            authorized=True,
            source_rights_sha256=FIXTURE_EXPORT_POLICY_SHA256,
        ),
    )


def fixture_export_port(engine: Engine) -> ExportReadPort:
    """For explicit server composition with operator auth, not an entitlement by itself.

    No general ForecastReadPort or source configuration can be supplied. The
    restricted reader authenticates the exact API database role and attests a
    physically distinct fixture database; its ledger enforces fixture-only
    provenance for observations. The digest identifies that synthetic summary
    policy, not provider terms or a grant for AUTHENTIC data.
    """
    archive = FixtureForecastReader(engine)

    def read(query: ExportQuery, data_mode: DataMode, cutoff: datetime) -> tuple[ExportRow, ...]:
        if data_mode != "FIXTURE":
            raise ExportRefused("the synthetic evidence policy only permits fixture data")
        start, stop, now = map(as_utc, (query.from_at, query.to_at, cutoff))
        validate_range(start, stop, now)
        limit = min(query.limit, _MAX_FIXTURE_EXPORT_ROWS)
        records = archive.list_forecasts(
            ArchiveRead(
                data_mode="FIXTURE",
                filters=ForecastFilters.model_validate(
                    {
                        "from": start,
                        "to": stop,
                        "status": query.status,
                        "bundle": query.model,
                        "resolved_state": None,
                        "limit": limit,
                    }
                ),
                after=None,
                maximum_rows=limit + 1,
                visible_cohorts=("FIXTURE",),
            )
        )
        if len(records) > limit:
            raise ExportRefused("evidence export exceeds the row bound")
        return tuple(_grant(record, now) for record in records)

    return read
