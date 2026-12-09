"""Read-only PostgreSQL evidence for bounded, explicit fixture feature replay."""

import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Final

from sqlalchemy import Engine, RowMapping, text
from sqlalchemy.exc import SQLAlchemyError

from deepnull.clock import as_utc
from deepnull.domain.assets import Asset, Unit, canonical_unit, positive_price
from deepnull.domain.observations import (
    AvailabilityBasis,
    DataOrigin,
    Observation,
    Quality,
    QuoteKind,
)
from deepnull.storage.jobs import _fixture_scheduler_clock, fixture_worker_transport_allowed
from deepnull.storage.postgres import make_engine

_MAX_ROWS: Final = 50_000
_MAX_ASSETS: Final = 4
_MAX_EVENT_KEY_BYTES: Final = 512
_MAX_UNIT_BYTES: Final = 32
_FIXTURE_SOURCE = re.compile(r"fixture:[a-z0-9][A-Za-z0-9_.:-]{0,87}")

type FixtureScope = tuple[Asset, str]


class FixtureFeatureReplayError(ValueError):
    """Fixed failure for an unsafe scope, unreadable input or invalid stored fact."""


_ADMITTED_SOURCES = text("""
  SELECT s.source_id FROM public.sources s
  WHERE s.source_id COLLATE "C"=ANY(CAST(:source_ids AS text[]))
    AND s.origin_kind='FIXTURE' AND s.rights_status='FIXTURE' AND s.enabled
""")
_OBSERVATIONS = text(f"""
  SELECT bounded.*
  FROM (
    SELECT o.asset_id, o.source_id,
           CASE WHEN pg_catalog.octet_length(o.event_key)<={_MAX_EVENT_KEY_BYTES}
                THEN o.event_key END AS event_key, o.revision,
           o.event_at, o.ingested_at, o.available_at, o.availability_basis, o.raw_value,
           CASE WHEN pg_catalog.octet_length(o.raw_unit)<={_MAX_UNIT_BYTES}
                THEN o.raw_unit END AS raw_unit, o.price,
           CASE WHEN pg_catalog.octet_length(o.price_unit)<={_MAX_UNIT_BYTES}
                THEN o.price_unit END AS price_unit,
           o.payload_hash, o.quality, o.kind
    FROM public.market_observations AS o
    JOIN ROWS FROM (
      pg_catalog.unnest(CAST(:assets AS text[])),
      pg_catalog.unnest(CAST(:sources AS text[]))
    ) AS requested(asset_id,source_id)
      ON o.asset_id COLLATE "C"=requested.asset_id AND o.source_id COLLATE "C"=requested.source_id
    WHERE o.available_at<=CAST(:cutoff AS timestamptz)
  ) AS bounded
  ORDER BY bounded.asset_id COLLATE "C",bounded.source_id COLLATE "C",
           bounded.event_key COLLATE "C",bounded.revision
  LIMIT {_MAX_ROWS + 1}
""")


def _required_scopes(scopes: tuple[FixtureScope, ...]) -> frozenset[FixtureScope]:
    if type(scopes) is not tuple or not 1 <= len(scopes) <= _MAX_ASSETS:
        raise FixtureFeatureReplayError("Specify between one and four explicit fixture scopes")
    if any(
        type(pair) is not tuple
        or len(pair) != 2
        or not isinstance(pair[0], Asset)
        or not isinstance(pair[1], str)
        or _FIXTURE_SOURCE.fullmatch(pair[1]) is None
        for pair in scopes
    ) or len({asset for asset, _ in scopes}) != len(scopes):
        raise FixtureFeatureReplayError("Each fixture asset requires one exact fixture source")
    return frozenset(scopes)


def _utc_cutoff(value: datetime) -> datetime:
    try:
        if not isinstance(value, datetime) or value.utcoffset() != timedelta(0):
            raise ValueError
        return as_utc(value)
    except (TypeError, ValueError, OverflowError):
        raise FixtureFeatureReplayError(
            "Fixture feature replay requires an explicit UTC cutoff"
        ) from None


def _string(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("non-text database field")
    return value


def _time(value: object) -> datetime:
    if not isinstance(value, datetime):
        raise ValueError("non-timestamp database field")
    return value


def _money(value: object) -> Decimal:
    if not isinstance(value, Decimal):
        raise ValueError("non-decimal database field")
    return positive_price(value)


def _to_observation(
    row: Mapping[str, object] | RowMapping, *, required: frozenset[FixtureScope], cutoff: datetime
) -> Observation:
    asset, source = Asset(_string(row["asset_id"])), _string(row["source_id"])
    rev = row["revision"]
    if (asset, source) not in required or type(rev) is not int:
        raise ValueError("unexpected scope or revision")
    event_key = _string(row["event_key"])
    if len(event_key.encode("utf-8")) > _MAX_EVENT_KEY_BYTES:
        raise ValueError("invalid stored event key size")
    fact = Observation(
        asset=asset,
        source_id=source,
        event_key=event_key,
        revision=rev,
        event_at=_time(row["event_at"]),
        ingested_at=_time(row["ingested_at"]),
        available_at=_time(row["available_at"]),
        basis=AvailabilityBasis(_string(row["availability_basis"])),
        raw_value=_money(row["raw_value"]),
        raw_unit=Unit(_string(row["raw_unit"])),
        payload_hash=_string(row["payload_hash"]),
        quality=Quality(_string(row["quality"])),
        kind=QuoteKind(_string(row["kind"])),
        origin=DataOrigin.FIXTURE,
    )
    if (
        fact.available_at > cutoff
        or Unit(_string(row["price_unit"])) is not canonical_unit(asset)
        or fact.price != _money(row["price"])
    ):
        raise ValueError("stored availability or canonical money contradicts the requested facts")
    return fact


def read_fixture_feature_observations(
    engine: Engine, *, scopes: tuple[FixtureScope, ...], cutoff: datetime
) -> tuple[Observation, ...]:
    """Return only known revisions in exact fixture scopes from one read snapshot.

    Do not resolve event time, quality, basis, or latest revision in SQL.
    Predecessors and moved corrections are necessary for point-in-time window
    comparisons. The stored availability cutoff is not proof of past commit
    visibility. This port is not used by runtime or authentic training.
    """
    required = _required_scopes(scopes)
    instant = _utc_cutoff(cutoff)
    if not fixture_worker_transport_allowed(engine.url):
        raise FixtureFeatureReplayError(
            "Fixture replay requires the dedicated local fixture worker"
        )
    unique_sources = {source for _, source in required}
    try:
        # Rebuild from the screened URL; no caller connection creator, settings
        # or pool/session state reach the diagnostic read. Do not inherit PGPORT.
        url = engine.url.set(port=engine.url.port or 5432)
        dedicated = make_engine(url, dedicated=True)
        try:
            with (
                dedicated.connect().execution_options(isolation_level="REPEATABLE READ") as conn,
                conn.begin(),
            ):
                conn.exec_driver_sql("SET TRANSACTION READ ONLY")
                conn.exec_driver_sql("SET LOCAL statement_timeout = '5000ms'")
                conn.exec_driver_sql("SET LOCAL lock_timeout = '750ms'")
                conn.exec_driver_sql("SET LOCAL idle_in_transaction_session_timeout = '7500ms'")
                if instant > _fixture_scheduler_clock(conn):
                    raise FixtureFeatureReplayError(
                        "Fixture feature cutoff cannot be in the future"
                    )
                observed: Sequence[str] = (
                    conn.execute(_ADMITTED_SOURCES, {"source_ids": sorted(unique_sources)})
                    .scalars()
                    .all()
                )
                if set(observed) != unique_sources:
                    raise FixtureFeatureReplayError(
                        "Each fixture source must be enabled and have fixture rights"
                    )
                rows = (
                    conn.execute(
                        _OBSERVATIONS,
                        {
                            "assets": [asset.value for asset, _ in scopes],
                            "sources": [source for _, source in scopes],
                            "cutoff": instant,
                        },
                    )
                    .mappings()
                    .all()
                )
                if len(rows) > _MAX_ROWS:
                    raise FixtureFeatureReplayError("Fixture feature replay exceeded the row bound")
                return tuple(
                    _to_observation(row, required=required, cutoff=instant) for row in rows
                )
        finally:
            dedicated.dispose()
    except FixtureFeatureReplayError:
        raise
    except (SQLAlchemyError, TypeError, ValueError, OverflowError, KeyError):
        raise FixtureFeatureReplayError(
            "Fixture feature observations could not be verified"
        ) from None
