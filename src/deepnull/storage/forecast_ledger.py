"""Private fixture-only forecast ledger. No model, worker or publication path."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Final, Literal
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from sqlalchemy import Connection, Engine, RowMapping, text
from sqlalchemy.exc import SQLAlchemyError

from deepnull.clock import as_utc
from deepnull.domain.forecast import Direction
from deepnull.storage.postgres import _check_fixture, _is_api_connection_ready

_ASSET: Final = "GOLD_18K_IRR_PER_GRAM"
_GRIDS: Final = (5, 10, 15, 30, 60)


class FixtureLedgerError(ValueError):
    """Invalid mode or fixture ledger operation."""


class FixtureOutcomeReason(StrEnum):
    BASE_UNAVAILABLE = "BASE_UNAVAILABLE"
    TARGET_UNAVAILABLE = "TARGET_UNAVAILABLE"
    SESSION_UNKNOWN = "SESSION_UNKNOWN"
    MARKET_CLOSED = "MARKET_CLOSED"
    SOURCE_CONFLICT = "SOURCE_CONFLICT"


@dataclass(frozen=True, slots=True)
class FixtureSlotFence:
    slot_id: UUID
    owner: UUID
    generation: int


@dataclass(frozen=True, slots=True)
class FixtureForecastRow:
    slot_id: UUID
    asset_id: Literal["GOLD_18K_IRR_PER_GRAM"]
    as_of: datetime
    target_at: datetime
    grid_minutes: int
    slot_state: Literal["SCHEDULED", "RUNNING", "FINAL", "MISSED", "CLOSED"]
    forecast_id: UUID | None
    issued_at: datetime | None
    forecast_status: Literal["NO_SIGNAL"] | None
    reasons: tuple[str, ...]
    outcome_status: Literal["PENDING", "UNRESOLVED", "RESOLVED"] | None
    outcome_revision: int | None
    resolved_at: datetime | None
    actual_return: float | None
    label: Direction | None
    horizon_error_us: int | None
    outcome_reason: FixtureOutcomeReason | None
    reference_price_irr: Decimal | None
    reference_quote_at: datetime | None
    actual_base_price_irr: Decimal | None
    actual_base_quote_at: datetime | None
    actual_target_price_irr: Decimal | None
    actual_target_quote_at: datetime | None
    data_mode: Literal["FIXTURE"] = "FIXTURE"


def _authorized_fixture_migrator(conn: Connection) -> None:
    if conn.closed or conn.invalidated or not conn.in_transaction():
        raise FixtureLedgerError("Fixture ledger mutation requires an explicit transaction")
    _check_fixture(conn)
    correct: bool = conn.execute(
        text("""
      SELECT session_user='deepnull_migrate' AND current_user=session_user
    """)
    ).scalar_one()
    if correct is not True:
        raise FixtureLedgerError("Fixture ledger mutation requires the dedicated migrator")


def _valid_uuid(value: object) -> bool:
    return isinstance(value, UUID) and value.int != 0


def schedule_fixture_slot(conn: Connection, as_of: datetime, *, grid_minutes: int) -> UUID:
    """Create one idempotent slot for this asset, elapsed cutoff, and fixture grid."""
    instant = as_utc(as_of)
    if (
        type(grid_minutes) is not int
        or grid_minutes not in _GRIDS
        or instant.second
        or instant.microsecond
    ):
        raise FixtureLedgerError("Fixture slot needs a supported grid and whole-minute UTC cutoff")
    _authorized_fixture_migrator(conn)
    slot_id = uuid5(
        NAMESPACE_URL, f"urn:deepnull:fixture-slot:{_ASSET}:{instant.isoformat()}:{grid_minutes}"
    )
    params = {
        "id": slot_id,
        "asset": _ASSET,
        "as_of": instant,
        "target_at": instant + timedelta(hours=1),
        "grid": grid_minutes,
    }
    conn.execute(
        text("""
      INSERT INTO deepnull_private.forecast_slots (slot_id,asset_id,as_of,target_at,grid_minutes,state)
      VALUES (:id,:asset,:as_of,:target_at,:grid,'SCHEDULED')
      ON CONFLICT (asset_id,grid_minutes,as_of) DO NOTHING
    """),
        params,
    )
    selected: UUID = conn.execute(
        text("""
      SELECT slot_id FROM deepnull_private.forecast_slots
      WHERE (asset_id,grid_minutes,as_of)=(:asset,:grid,:as_of)
    """),
        params,
    ).scalar_one()
    return selected


def claim_fixture_slot(
    conn: Connection, slot_id: UUID, owner: UUID, *, lease_seconds: int
) -> FixtureSlotFence | None:
    """Acquire one supported isolated fixture slot, never a live scheduling operation."""
    if (
        not _valid_uuid(slot_id)
        or not _valid_uuid(owner)
        or type(lease_seconds) is not int
        or not 1 <= lease_seconds <= 300
    ):
        raise FixtureLedgerError("Invalid fixture slot lease")
    _authorized_fixture_migrator(conn)
    generation: int | None = conn.execute(
        text("""
      WITH ready AS (
        SELECT slot_id FROM deepnull_private.forecast_slots WHERE slot_id=:slot AND generation<3
          AND (state='SCHEDULED' OR (state='RUNNING' AND lease_until<=clock_timestamp()))
        FOR UPDATE SKIP LOCKED
      )
      UPDATE deepnull_private.forecast_slots AS s
      SET state='RUNNING',owner=:owner,generation=s.generation+1,
        lease_until=clock_timestamp()+make_interval(secs=>:seconds)
      FROM ready WHERE s.slot_id=ready.slot_id RETURNING s.generation
    """),
        {"slot": slot_id, "owner": owner, "seconds": lease_seconds},
    ).scalar_one_or_none()
    return None if generation is None else FixtureSlotFence(slot_id, owner, generation)


def finalize_fixture_no_signal(
    conn: Connection,
    fence: FixtureSlotFence,
    *,
    reference_quote_id: UUID | None = None,
    session_id: UUID | None = None,
) -> UUID:
    """Append an abstention and finalize atomically in the caller's transaction."""
    if (
        not isinstance(fence, FixtureSlotFence)
        or not _valid_uuid(fence.slot_id)
        or not _valid_uuid(fence.owner)
        or type(fence.generation) is not int
        or not 1 <= fence.generation <= 3
        or (reference_quote_id is None) != (session_id is None)
        or any(
            value is not None and not _valid_uuid(value)
            for value in (reference_quote_id, session_id)
        )
    ):
        raise FixtureLedgerError(
            "Fixture finalization requires a fence and paired reference/session evidence"
        )
    _authorized_fixture_migrator(conn)
    forecast = uuid4()
    ids = {
        "id": forecast,
        "slot": fence.slot_id,
        "owner": fence.owner,
        "generation": fence.generation,
        "ref": reference_quote_id,
        "session": session_id,
    }
    inserted: UUID | None = conn.execute(
        text("""
      INSERT INTO deepnull_private.forecasts
        (forecast_id,slot_id,asset_id,as_of,target_at,grid_minutes,generation,lease_owner,
         reference_quote_id,session_id,reasons)
      SELECT :id,s.slot_id,s.asset_id,s.as_of,s.target_at,s.grid_minutes,:generation,:owner,
        :ref,:session,ARRAY['NO_APPROVED_MODEL'] FROM deepnull_private.forecast_slots s
      WHERE s.slot_id=:slot RETURNING forecast_id
    """),
        ids,
    ).scalar_one_or_none()
    if inserted is None:
        raise FixtureLedgerError("Fixture slot is unavailable")
    finalized: UUID | None = conn.execute(
        text("""
      UPDATE deepnull_private.forecast_slots SET state='FINAL',owner=NULL,lease_until=NULL
      WHERE slot_id=:slot AND owner=:owner AND generation=:generation RETURNING slot_id
    """),
        ids,
    ).scalar_one_or_none()
    if finalized is None:
        raise FixtureLedgerError("Fixture slot fence was lost; roll back the transaction")
    return inserted


def append_fixture_outcome(
    conn: Connection,
    forecast_id: UUID,
    *,
    revision: int,
    target_quote_id: UUID | None = None,
    reason: FixtureOutcomeReason | None = None,
) -> UUID:
    """Append factual fixture resolution or explicit non-resolution, never a prediction."""
    if (
        not _valid_uuid(forecast_id)
        or type(revision) is not int
        or revision < 1
        or (target_quote_id is None) == (reason is None)
        or (target_quote_id is not None and not _valid_uuid(target_quote_id))
        or (reason is not None and not isinstance(reason, FixtureOutcomeReason))
    ):
        raise FixtureLedgerError(
            "Supply either one fixture target quote ID or an unresolved reason"
        )
    _authorized_fixture_migrator(conn)
    new_id: UUID | None = conn.execute(
        text("""
      INSERT INTO deepnull_private.outcomes
        (outcome_id,forecast_id,revision,status,base_quote_id,target_quote_id,reason)
      SELECT :id,f.forecast_id,:revision,:status,f.reference_quote_id,:target,:reason
      FROM deepnull_private.forecasts f WHERE f.forecast_id=:forecast RETURNING outcome_id
    """),
        {
            "id": uuid4(),
            "forecast": forecast_id,
            "revision": revision,
            "status": "RESOLVED" if target_quote_id is not None else "UNRESOLVED",
            "target": target_quote_id,
            "reason": reason.value if reason is not None else None,
        },
    ).scalar_one_or_none()
    if new_id is None:
        raise FixtureLedgerError("Fixture forecast cannot be found")
    return new_id


def _project(row: RowMapping) -> FixtureForecastRow:
    return FixtureForecastRow(
        slot_id=row.slot_id,
        asset_id=row.asset_id,
        as_of=as_utc(row.as_of),
        target_at=as_utc(row.target_at),
        grid_minutes=row.grid_minutes,
        slot_state=row.slot_state,
        forecast_id=row.forecast_id,
        issued_at=as_utc(row.issued_at) if row.issued_at is not None else None,
        forecast_status=row.forecast_status,
        reasons=tuple(row.reasons or ()),
        outcome_status=row.outcome_status,
        outcome_revision=row.outcome_revision,
        resolved_at=as_utc(row.resolved_at) if row.resolved_at is not None else None,
        actual_return=row.actual_return,
        label=Direction(row.label) if row.label is not None else None,
        horizon_error_us=row.horizon_error_us,
        outcome_reason=FixtureOutcomeReason(row.outcome_reason)
        if row.outcome_reason is not None
        else None,
        reference_price_irr=row.reference_price_irr,
        reference_quote_at=as_utc(row.reference_quote_at)
        if row.reference_quote_at is not None
        else None,
        actual_base_price_irr=row.actual_base_price_irr,
        actual_base_quote_at=as_utc(row.actual_base_quote_at)
        if row.actual_base_quote_at is not None
        else None,
        actual_target_price_irr=row.actual_target_price_irr,
        actual_target_quote_at=as_utc(row.actual_target_quote_at)
        if row.actual_target_quote_at is not None
        else None,
    )


def read_fixture_forecast_ledger(
    engine: Engine,
    *,
    limit: int = 50,
    slot_id: UUID | None = None,
    forecast_id: UUID | None = None,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
    after: tuple[datetime, UUID] | None = None,
    finalized_only: bool = False,
    outcome_state: Literal["PENDING", "RESOLVED", "UNRESOLVED"] | None = None,
) -> tuple[FixtureForecastRow, ...]:
    """Bounded fixture projection; requires physical fixture DB and exact API login.

    The optional UTC window is half-open and at most 90 days. The descending
    (as_of, forecast_id) cursor is available only for finalized records. The
    extra row beyond 200 is reserved for pagination lookahead by the API.
    """
    if (
        type(limit) is not int
        or not 1 <= limit <= 201
        or outcome_state not in (None, "PENDING", "RESOLVED", "UNRESOLVED")
        or type(finalized_only) is not bool
        or any(value is not None and not _valid_uuid(value) for value in (slot_id, forecast_id))
        or (start_at is None) != (end_at is None)
        or (
            after is not None
            and (
                not finalized_only
                or not isinstance(after, tuple)
                or len(after) != 2
                or not isinstance(after[0], datetime)
                or not _valid_uuid(after[1])
            )
        )
    ):
        raise FixtureLedgerError("Invalid fixture forecast projection bounds")
    lower = as_utc(start_at) if start_at is not None else None
    upper = as_utc(end_at) if end_at is not None else None
    if (
        lower is not None
        and upper is not None
        and not timedelta() < upper - lower <= timedelta(days=90)
    ):
        raise FixtureLedgerError("Fixture forecast window must be positive and at most 90 days")
    after_time, after_id = (as_utc(after[0]), after[1]) if after is not None else (None, None)
    with engine.connect() as conn:
        try:
            trusted = _is_api_connection_ready(conn, fixture_mode=True)
        except SQLAlchemyError as exc:
            raise FixtureLedgerError(
                "Fixture forecast projection requires the authenticated fixture reader"
            ) from exc
        if not trusted:
            raise FixtureLedgerError(
                "Fixture forecast projection requires the authenticated fixture reader"
            )
        _check_fixture(conn)
        matched = conn.execute(
            text("""
            SELECT * FROM public.api_fixture_forecast_ledger
            WHERE (CAST(:slot AS uuid) IS NULL OR slot_id=:slot)
              AND (CAST(:forecast AS uuid) IS NULL OR forecast_id=:forecast)
              AND (CAST(:start_at AS timestamptz) IS NULL OR (as_of>=:start_at AND as_of<:end_at))
              AND (NOT :only_finalized OR forecast_id IS NOT NULL)
              AND (CAST(:outcome_state AS text) IS NULL OR outcome_status=:outcome_state)
              AND (CAST(:after_time AS timestamptz) IS NULL OR (as_of,forecast_id)<(:after_time,:after_id))
            ORDER BY as_of DESC, forecast_id DESC NULLS LAST, slot_id DESC LIMIT :limit
        """),
            {
                "slot": slot_id,
                "forecast": forecast_id,
                "start_at": lower,
                "end_at": upper,
                "only_finalized": finalized_only,
                "outcome_state": outcome_state,
                "after_time": after_time,
                "after_id": after_id,
                "limit": limit,
            },
        ).mappings()
        return tuple(_project(row) for row in matched)
