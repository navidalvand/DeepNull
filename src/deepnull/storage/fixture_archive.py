"""Opt-in synthetic archive demo, never a market capture or scheduling path."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Final, Literal, TypedDict
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import Connection, Engine, text

from deepnull.clock import utc_iso
from deepnull.storage.forecast_ledger import (
    FixtureLedgerError,
    FixtureOutcomeReason,
    _authorized_fixture_migrator,
    append_fixture_outcome,
    claim_fixture_slot,
    finalize_fixture_no_signal,
    schedule_fixture_slot,
)
from deepnull.storage.postgres import SCHEMA_REVISION

_SOURCE: Final = "fixture:archive-demo:v1"
_VERSION: Final = "archive-demo-v1"
_ASSET: Final = "GOLD_18K_IRR_PER_GRAM"
_START: Final = datetime(2000, 1, 1, tzinfo=UTC)
_END: Final = _START + timedelta(hours=6)
_CUTOFFS: Final = (_START, _START + timedelta(hours=2), _START + timedelta(hours=4))
_TARGET: Final = _CUTOFFS[2] + timedelta(hours=1, seconds=-12)
_BASE_PRICE: Final = Decimal("100000.1250000000")
_TARGET_PRICE: Final = Decimal("100405.5000000000")
type ArchiveOutcomeState = Literal["PENDING", "UNRESOLVED", "RESOLVED"]
_STATES: Final[tuple[ArchiveOutcomeState, ...]] = ("PENDING", "UNRESOLVED", "RESOLVED")


def _uuid(key: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"urn:deepnull:{_SOURCE}:{key}")


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("ascii")).hexdigest()


_RUN: Final = _uuid("ingest")
_SESSION: Final = _uuid("genuine-qa-calendar")
_KNOWN_AT: Final = _START - timedelta(hours=8)
_CALENDAR_SHA: Final = _sha(
    f"{_VERSION}|{_SOURCE}|{_ASSET}|OPEN|{utc_iso(_KNOWN_AT)}|{utc_iso(_START)}|{utc_iso(_END)}"
)
_SCENARIO_SHA: Final = _sha(
    f"{_CALENDAR_SHA}|30m|abstain|pending,unresolved,resolved"
    f"|{utc_iso(_CUTOFFS[2])}|{_BASE_PRICE}|{utc_iso(_TARGET)}|{_TARGET_PRICE}"
)


class FixtureArchiveDemoItem(TypedDict):
    slot_id: str
    forecast_id: str
    as_of: str
    outcome_state: ArchiveOutcomeState


class FixtureArchiveDemo(TypedDict):
    data_mode: Literal["FIXTURE"]
    publication_mode: Literal["COLLECT_ONLY"]
    source_id: str
    created: bool
    as_of_from: str
    as_of_to_exclusive: str
    items: list[FixtureArchiveDemoItem]


def _quote(conn: Connection, key: str, event_at: datetime, price: Decimal) -> UUID:
    quote_id = _uuid(key)
    conn.execute(
        text("""
          INSERT INTO public.market_observations
            (observation_id,source_id,asset_id,run_id,event_key,revision,event_at,available_at,
             ingested_at,availability_basis,raw_value,raw_unit,price,price_unit,kind,payload_hash,quality)
          VALUES (:id,:source,:asset,:run,:key,1,:event,:event,:event,
             'LIVE_OBSERVED',:price,'IRR_PER_GRAM',:price,'IRR_PER_GRAM','QUOTE',:sha,'VALID')
        """),
        {
            "id": quote_id,
            "source": _SOURCE,
            "asset": _ASSET,
            "run": _RUN,
            "key": f"{_VERSION}:{key}",
            "event": event_at,
            "price": price,
            "sha": _sha(f"{_SCENARIO_SHA}|{key}|{utc_iso(event_at)}|{price}"),
        },
    )
    return quote_id


def _write_demo(conn: Connection) -> None:
    # Metadata from an unrelated fixture may already own the same logical
    # cutoff. Lock the tiny offline fixture ledger before looking so even an
    # independent migrator transaction cannot race this collision check.
    conn.execute(text("LOCK TABLE deepnull_private.forecast_slots IN SHARE ROW EXCLUSIVE MODE"))
    occupied: bool = conn.execute(
        text("""
          SELECT EXISTS(SELECT FROM deepnull_private.forecast_slots
            WHERE asset_id=:asset AND grid_minutes=30 AND as_of = ANY(:cutoffs))
        """),
        {"asset": _ASSET, "cutoffs": list(_CUTOFFS)},
    ).scalar_one()
    if occupied:
        raise FixtureLedgerError("The demo cutoffs already belong to another fixture archive")
    conn.execute(
        text("""
      INSERT INTO public.source_groups(group_id,name,lineage_notes)
      VALUES (:source,'Synthetic archive demonstration','Deterministic QA only; not market data')
    """),
        {"source": _SOURCE},
    )
    conn.execute(
        text("""
      INSERT INTO public.sources(source_id,group_id,name,config_version,enabled,rights_status,origin_kind)
      VALUES (:source,:source,'Synthetic archive demonstration',:version,true,'FIXTURE','FIXTURE')
    """),
        {"source": _SOURCE, "version": _VERSION},
    )
    conn.execute(
        text("""
      INSERT INTO public.ingest_runs
        (run_id,source_id,started_at,finished_at,status,raw_sha256,counts)
      VALUES (:run,:source,:start,:finish,'SUCCESS',:sha,jsonb_build_object('synthetic',true,'observations',2))
    """),
        {"run": _RUN, "source": _SOURCE, "start": _START, "finish": _TARGET, "sha": _SCENARIO_SHA},
    )
    conn.execute(
        text("""
      INSERT INTO deepnull_private.market_calendar_versions(calendar_version,origin_kind,known_at,calendar_sha256)
      VALUES (:version,'FIXTURE',:at,:sha)
    """),
        {"version": _VERSION, "at": _KNOWN_AT, "sha": _CALENDAR_SHA},
    )
    conn.execute(
        text("""
      INSERT INTO deepnull_private.market_sessions
        (session_id,asset_id,source_id,starts_at,ends_at,calendar_version,state)
      VALUES (:id,:asset,:source,:start,:end,:version,'OPEN')
    """),
        {
            "id": _SESSION,
            "asset": _ASSET,
            "source": _SOURCE,
            "start": _START,
            "end": _END,
            "version": _VERSION,
        },
    )
    conn.execute(
        text("""
      UPDATE deepnull_private.market_calendar_versions
      SET sealed_at=clock_timestamp() WHERE calendar_version=:version
    """),
        {"version": _VERSION},
    )
    base = _quote(conn, "base", _CUTOFFS[2], _BASE_PRICE)
    target = _quote(conn, "target", _TARGET, _TARGET_PRICE)
    for i, cutoff in enumerate(_CUTOFFS):
        slot = schedule_fixture_slot(conn, cutoff, grid_minutes=30)
        fence = claim_fixture_slot(conn, slot, _uuid("migrator"), lease_seconds=60)
        if fence is None:
            raise FixtureLedgerError("Could not claim the isolated fixture demo slot")
        forecast = finalize_fixture_no_signal(
            conn,
            fence,
            reference_quote_id=base if i == 2 else None,
            session_id=_SESSION if i == 2 else None,
        )
        if i == 1:
            append_fixture_outcome(
                conn, forecast, revision=1, reason=FixtureOutcomeReason.BASE_UNAVAILABLE
            )
        elif i == 2:
            append_fixture_outcome(conn, forecast, revision=1, target_quote_id=target)


def _check_projection(conn: Connection) -> list[FixtureArchiveDemoItem]:
    rows = conn.execute(
        text("""
      SELECT slot_id,forecast_id,as_of,outcome_status,outcome_revision,reference_price_irr,
        actual_base_price_irr,actual_target_price_irr,label,horizon_error_us,outcome_reason
      FROM public.api_fixture_forecast_ledger
      WHERE asset_id=:asset AND grid_minutes=30 AND as_of = ANY(:cutoffs)
        AND slot_state='FINAL' AND forecast_status='NO_SIGNAL' AND data_mode='FIXTURE'
      ORDER BY as_of
    """),
        {"asset": _ASSET, "cutoffs": list(_CUTOFFS)},
    ).all()
    if (
        len(rows) != len(_STATES)
        or tuple(row.outcome_status for row in rows) != _STATES
        or tuple(row.as_of for row in rows) != _CUTOFFS
        or any(row.forecast_id is None for row in rows)
        or rows[0].outcome_revision is not None
        or any(row.reference_price_irr is not None for row in rows[:2])
        or rows[1].outcome_revision != 1
        or rows[1].outcome_reason != FixtureOutcomeReason.BASE_UNAVAILABLE.value
        or rows[2].outcome_revision != 1
        or rows[2].reference_price_irr != _BASE_PRICE
        or rows[2].actual_base_price_irr != _BASE_PRICE
        or rows[2].actual_target_price_irr != _TARGET_PRICE
        or rows[2].label != "UP"
        or rows[2].horizon_error_us != -12_000_000
    ):
        raise FixtureLedgerError("The stored synthetic archive demo does not match its version")
    return [
        {
            "slot_id": str(row.slot_id),
            "forecast_id": str(row.forecast_id),
            "as_of": utc_iso(row.as_of),
            "outcome_state": state,
        }
        for row, state in zip(rows, _STATES, strict=True)
    ]


def seed_fixture_archive(engine: Engine) -> FixtureArchiveDemo:
    """Atomically create or verify the three obsolete archives in a fixture DB.

    No worker, provider, market-current, or publication operations are called.
    A retry returns the original IDs rather than inserting any new revisions.
    """
    with (
        engine.connect().execution_options(isolation_level="READ COMMITTED") as conn,
        conn.begin(),
    ):
        _authorized_fixture_migrator(conn)
        allowed: bool = conn.execute(
            text("""
          SELECT NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)
            AND NOT EXISTS (SELECT FROM pg_catalog.pg_auth_members m WHERE m.member=r.oid)
          FROM pg_catalog.pg_roles r WHERE r.rolname=session_user
        """)
        ).scalar_one()
        if allowed is not True:
            raise FixtureLedgerError(
                "The synthetic archive demo requires a restricted fixture migrator"
            )
        version: str | None = conn.execute(
            text("SELECT version_num FROM public.api_schema_status")
        ).scalar_one_or_none()
        if version != SCHEMA_REVISION:
            raise FixtureLedgerError("Migrate the fixture database before seeding the archive demo")
        conn.execute(text("SELECT pg_catalog.pg_advisory_xact_lock(72508830,4)"))
        existing = conn.execute(
            text("""
          SELECT source_id,raw_sha256,status FROM public.ingest_runs WHERE run_id=:run
        """),
            {"run": _RUN},
        ).one_or_none()
        created = existing is None
        if created:
            _write_demo(conn)
        elif existing != (_SOURCE, _SCENARIO_SHA, "SUCCESS"):
            raise FixtureLedgerError(
                "The archive demo ingest key belongs to different fixture evidence"
            )
        items = _check_projection(conn)
        return {
            "data_mode": "FIXTURE",
            "publication_mode": "COLLECT_ONLY",
            "source_id": _SOURCE,
            "created": created,
            "as_of_from": utc_iso(_START),
            "as_of_to_exclusive": utc_iso(_END),
            "items": items,
        }
