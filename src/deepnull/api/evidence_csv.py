"""Render only trusted, rights-checked summaries. Never authorize an HTTP caller."""

import csv
import io
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import islice
from typing import Annotated
from uuid import UUID

from pydantic import Field, ValidationError

from deepnull.api.forecast_history import ForecastReadRecord, Identifier, UTCQuery
from deepnull.api.schemas import DTO, DataMode
from deepnull.clock import as_utc, utc_iso
from deepnull.domain.forecast import ForecastStatus

MAX_EXPORT_ROWS = 10_000
_MAX_BYTES = 16_000_000
_SHA = re.compile(r"[a-f0-9]{64}")
_COLUMNS = (
    "data_mode",
    "cohort",
    "forecast_id",
    "asset_id",
    "price_unit",
    "as_of_utc",
    "issued_at_utc",
    "target_at_utc",
    "status",
    "direction",
    "reason_codes",
    "reference_price_irr",
    "model_bundle",
    "feature_version",
    "calibration_version",
    "policy_version",
    "outcome_state",
    "outcome_revision",
    "outcome_resolved_at_utc",
    "actual_target_price_irr",
    "actual_direction",
    "actual_log_return",
    "source_rights_sha256",
)
_UNSAFE_LEADING = ("=", "+", "-", "@", "\uff1d", "\uff0b", "\uff0d", "\uff20")


class ExportRefused(ValueError):
    """Fixed diagnostic. Never expose a row or entitlement payload in errors."""


class ExportQuery(DTO):
    from_at: UTCQuery = Field(alias="from")
    to_at: UTCQuery = Field(alias="to")
    model: Identifier | None = None
    status: ForecastStatus | None = None
    limit: Annotated[int, Field(ge=1, le=MAX_EXPORT_ROWS)] = MAX_EXPORT_ROWS


@dataclass(frozen=True, slots=True, kw_only=True)
class ExportGrant:
    """Trusted entitlement projection for this exact stored record and revision.

    The caller must enforce operator scope and source permissions server-side
    before constructing it. A digest is provenance, not a proof of permission.
    """

    forecast_id: UUID
    outcome_revision: int | None
    authorized: bool
    source_rights_sha256: str


@dataclass(frozen=True, slots=True)
class ExportRow:
    record: ForecastReadRecord
    grant: ExportGrant


type ExportReadPort = Callable[[ExportQuery, DataMode, datetime], Iterable[ExportRow]]


def validate_range(start: datetime, stop: datetime, now: datetime) -> None:
    if not start < stop <= now or stop - start > timedelta(days=90):
        raise ExportRefused("invalid evidence export range")


def export_from_port(
    port: ExportReadPort, query: ExportQuery, *, data_mode: DataMode, cutoff: datetime
) -> bytes:
    """A server-injected port must bind permits to the exact returned row and revision."""

    def matching() -> Iterable[ExportRow]:
        for row in port(query, data_mode, cutoff):
            if (
                not isinstance(row, ExportRow)
                or (query.status is not None and row.record.forecast.status is not query.status)
                or (query.model is not None and row.record.forecast.model_bundle != query.model)
            ):
                raise ExportRefused("evidence export row does not match the authorized selection")
            yield row

    return render_evidence_csv(
        matching(),
        data_mode=data_mode,
        from_at=query.from_at,
        to_at=query.to_at,
        server_time=cutoff,
        limit=query.limit,
    )


def csv_text(value: str | None) -> str:
    """Neutralize spreadsheet interpretability of any text cell used in export."""
    if value is None:
        return ""
    if not isinstance(value, str) or "\0" in value:
        raise ExportRefused("invalid evidence text")
    if value.startswith(("\r", "\n", "\t")) or value.lstrip().startswith(_UNSAFE_LEADING):
        return "'" + value
    return value


def render_evidence_csv(
    rows: Iterable[ExportRow],
    *,
    data_mode: DataMode,
    from_at: datetime,
    to_at: datetime,
    server_time: datetime,
    limit: int = MAX_EXPORT_ROWS,
) -> bytes:
    """All-or-nothing limits/rights; no truncation, live lookups, or raw source fields."""
    start, stop, now = map(as_utc, (from_at, to_at, server_time))
    validate_range(start, stop, now)
    if (
        data_mode not in ("AUTHENTIC", "FIXTURE")
        or type(limit) is not int
        or not 1 <= limit <= MAX_EXPORT_ROWS
    ):
        raise ExportRefused("invalid evidence export range")
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(_COLUMNS)
    seen: set[UUID] = set()
    prior: tuple[datetime, int] | None = None
    for i, row in enumerate(islice(rows, limit + 1)):
        if i >= limit:
            raise ExportRefused("evidence export exceeds the row bound")
        if not isinstance(row, ExportRow) or not isinstance(row.grant, ExportGrant):
            raise ExportRefused("invalid evidence export source")
        try:
            record = ForecastReadRecord.model_validate(row.record)
        except ValidationError:
            raise ExportRefused("invalid evidence export record") from None
        f, o, grant = record.forecast, record.outcome, row.grant
        stamp = (f.as_of, f.forecast_id.int)
        if (
            grant.authorized is not True
            or not isinstance(grant.source_rights_sha256, str)
            or not _SHA.fullmatch(grant.source_rights_sha256)
            or grant.forecast_id != f.forecast_id
            or (grant.outcome_revision is not None and type(grant.outcome_revision) is not int)
            or grant.outcome_revision != (o.revision if o is not None else None)
            or record.cohort
            not in (("FIXTURE",) if data_mode == "FIXTURE" else ("PUBLISHED", "RESEARCH"))
            or not start <= f.as_of < stop
            or f.issued_at > now
            or (o is not None and o.resolved_at > now)
            or f.forecast_id in seen
            or (prior is not None and stamp >= prior)
        ):
            raise ExportRefused("evidence export lacks lawful bounded provenance")
        prior = stamp
        seen.add(f.forecast_id)
        writer.writerow(
            [
                data_mode,
                record.cohort,
                str(f.forecast_id),
                f.asset_id,
                f.unit,
                utc_iso(f.as_of),
                utc_iso(f.issued_at),
                utc_iso(f.target_at),
                f.status.value,
                f.direction.value if f.direction is not None else "",
                ";".join(r.value for r in f.reason_codes),
                f.reference_price_irr or "",
                csv_text(f.model_bundle),
                csv_text(f.feature_version),
                csv_text(f.calibration_version),
                csv_text(f.policy_version),
                o.state if o is not None else "PENDING",
                o.revision if o is not None else "",
                utc_iso(o.resolved_at) if o is not None else "",
                o.actual_target_price_irr if o is not None else "",
                o.actual_direction.value
                if o is not None and o.actual_direction is not None
                else "",
                o.actual_log_return if o is not None else "",
                grant.source_rights_sha256,
            ]
        )
    payload = buffer.getvalue().encode("utf-8")
    if len(payload) > _MAX_BYTES:
        raise ExportRefused("evidence export exceeds the byte bound")
    return payload
