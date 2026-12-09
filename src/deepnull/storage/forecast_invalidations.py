"""Offline-only fixture invalidation writer and exact causal detail projection."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Final, Literal
from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import SQLAlchemyError

from deepnull.clock import as_utc
from deepnull.storage.forecast_ledger import FixtureForecastRow, FixtureLedgerError, _project
from deepnull.storage.postgres import SCHEMA_REVISION, _check_fixture, _is_api_connection_ready

_MAX_EVENTS: Final = 4


class FixtureInvalidationReason(StrEnum):
    SOURCE_CONFLICT = "SOURCE_CONFLICT"
    DATA_STALE = "DATA_STALE"
    MODE_CHANGED = "MODE_CHANGED"
    MODEL_REVOKED = "MODEL_REVOKED"


@dataclass(frozen=True, slots=True)
class FixtureInvalidationRow:
    invalidated_at: datetime
    reason: FixtureInvalidationReason


@dataclass(frozen=True, slots=True)
class FixtureInvalidationWrite:
    event_id: UUID
    forecast_id: UUID
    status: Literal["APPENDED", "ALREADY_PRESENT"]
    invalidation: FixtureInvalidationRow


@dataclass(frozen=True, slots=True)
class FixtureForecastDetail:
    forecast: FixtureForecastRow
    invalidations: tuple[FixtureInvalidationRow, ...]


_OWNER_SCOPE = text("""
  SELECT SESSION_USER='deepnull_migrate' AND CURRENT_USER=SESSION_USER
    AND (SELECT pg_catalog.array_agg(version_num::text) FROM public.alembic_version)
        = ARRAY[CAST(:revision AS text)]
""")
_INSERT = text("""
  INSERT INTO deepnull_private.forecast_events(event_id,forecast_id,reason)
  VALUES (:event,:forecast,:reason)
  ON CONFLICT (forecast_id,reason) DO NOTHING
  RETURNING event_id,recorded_at
""")
_EXISTING = text("""
  SELECT event_id,recorded_at FROM deepnull_private.forecast_events
  WHERE forecast_id=:forecast AND reason=:reason
""")
_CLOCK = text("SELECT CAST(:cutoff AS timestamptz)<=pg_catalog.clock_timestamp()")
_DETAIL = text("""
  SELECT f.*, i.event_times, i.event_reasons
  FROM public.api_fixture_forecast_ledger f
  CROSS JOIN LATERAL (
    SELECT
      array_agg(e.invalidated_at ORDER BY e.invalidated_at,e.reason COLLATE "C") AS event_times,
      array_agg(e.reason ORDER BY e.invalidated_at,e.reason COLLATE "C") AS event_reasons
    FROM public.api_fixture_forecast_invalidations e
    WHERE e.forecast_id=f.forecast_id AND e.invalidated_at<=:cutoff
  ) i
  WHERE f.forecast_id=:forecast AND f.data_mode='FIXTURE'
    AND f.slot_state='FINAL' AND f.forecast_status='NO_SIGNAL' AND f.issued_at<=:cutoff
""")


def _valid_uuid(value: object) -> bool:
    return type(value) is UUID and value.int != 0


def _bounded_transaction(conn: Connection) -> None:
    conn.exec_driver_sql("SET LOCAL statement_timeout = '5000ms'")
    conn.exec_driver_sql("SET LOCAL lock_timeout = '2500ms'")
    conn.exec_driver_sql("SET LOCAL idle_in_transaction_session_timeout = '7500ms'")
    conn.exec_driver_sql("SET LOCAL TIME ZONE 'UTC'")


def append_fixture_forecast_invalidation(
    engine: Engine,
    *,
    forecast_id: UUID,
    reason: FixtureInvalidationReason,
) -> FixtureInvalidationWrite:
    """Append one closed reason to one fixture forecast, without modifying its record.

    Caller is the trusted fixture operator using a dedicated short-lived
    migrator engine, not an API/worker role. Exact retries, even concurrent,
    return the same immutable event ID and time. No authentic scope is allowed.
    """
    if not _valid_uuid(forecast_id) or not isinstance(reason, FixtureInvalidationReason):
        raise FixtureLedgerError(
            "An exact fixture forecast and allowed invalidation reason are required"
        )
    if engine.url.drivername != "postgresql+psycopg" or engine.url.username != "deepnull_migrate":
        raise FixtureLedgerError("Invalidation requires a dedicated fixture migrator")
    try:
        with (
            engine.connect().execution_options(isolation_level="READ COMMITTED") as conn,
            conn.begin(),
        ):
            _bounded_transaction(conn)
            _check_fixture(conn)
            if conn.execute(_OWNER_SCOPE, {"revision": SCHEMA_REVISION}).scalar_one() is not True:
                raise FixtureLedgerError(
                    "Invalidation requires a fixture migrator and exact schema"
                )
            params = {"event": uuid4(), "forecast": forecast_id, "reason": reason.value}
            inserted = conn.execute(_INSERT, params).one_or_none()
            if inserted is None:
                # A concurrent same-reason insert can commit while ON CONFLICT
                # waits. This separate READ COMMITTED statement sees that row.
                found = conn.execute(_EXISTING, params).one()
                status: Literal["APPENDED", "ALREADY_PRESENT"] = "ALREADY_PRESENT"
            else:
                found = inserted
                status = "APPENDED"
            event_id, recorded_at = found
            if type(event_id) is not UUID or not isinstance(recorded_at, datetime):
                raise FixtureLedgerError("Unverifiable invalidation evidence")
            result = FixtureInvalidationWrite(
                event_id, forecast_id, status, FixtureInvalidationRow(as_utc(recorded_at), reason)
            )
    except FixtureLedgerError:
        raise
    except (SQLAlchemyError, ValueError):
        raise FixtureLedgerError(
            "Fixture invalidation was refused or could not be verified"
        ) from None
    return result


def read_fixture_forecast_detail(
    engine: Engine, *, forecast_id: UUID, cutoff: datetime
) -> FixtureForecastDetail | None:
    """Project one physically fixture record and up to four known invalidations.

    The exact forecast and DB-recorded events share one read snapshot. The
    cutoff caps recorded event instants; it is not proof of when any earlier
    transaction committed. No history-list/export or authentic path is added.
    """
    if not _valid_uuid(forecast_id) or not isinstance(cutoff, datetime):
        raise FixtureLedgerError("An exact fixture forecast and aware cutoff are required")
    try:
        as_of = as_utc(cutoff)
        with (
            engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn,
            conn.begin(),
        ):
            conn.exec_driver_sql("SET TRANSACTION READ ONLY")
            _bounded_transaction(conn)
            if not _is_api_connection_ready(conn, fixture_mode=True):
                raise FixtureLedgerError(
                    "Forecast detail requires the authenticated fixture reader"
                )
            _check_fixture(conn)
            params = {"forecast": forecast_id, "cutoff": as_of}
            if conn.execute(_CLOCK, params).scalar_one() is not True:
                raise FixtureLedgerError("Fixture detail cutoff cannot be in the future")
            stored = conn.execute(_DETAIL, params).mappings().one_or_none()
            if stored is None:
                return None
            row = _project(stored)
            times, reasons = tuple(stored.event_times or ()), tuple(stored.event_reasons or ())
            if (
                row.forecast_id != forecast_id
                or row.issued_at is None
                or row.issued_at > as_of
                or (row.resolved_at is not None and row.resolved_at > as_of)
                or len(times) != len(reasons)
                or len(times) > _MAX_EVENTS
            ):
                raise FixtureLedgerError("Unverifiable fixture detail evidence at cutoff")
            events = tuple(
                FixtureInvalidationRow(as_utc(at), FixtureInvalidationReason(reason))
                for at, reason in zip(times, reasons, strict=True)
            )
            if (
                len({event.reason for event in events}) != len(events)
                or any(not row.issued_at < event.invalidated_at <= as_of for event in events)
                or tuple(sorted(events, key=lambda e: (e.invalidated_at, e.reason.value))) != events
            ):
                raise FixtureLedgerError("Unverifiable fixture invalidation evidence at cutoff")
            return FixtureForecastDetail(row, events)
    except FixtureLedgerError:
        raise
    except (SQLAlchemyError, ValueError):
        raise FixtureLedgerError("Fixture detail could not be verified") from None
