"""Transactional historical checkpoint writer. Does not fetch or admit providers.

Callers must finish network work before entering a DB transaction. Pause the
worker before changing source rights/mappings, or coordinate administrative
changes using the same source-scoped advisory lock as the writer.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Final
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from sqlalchemy import Connection, Engine, RowMapping, text

from deepnull.domain.assets import canonical_unit
from deepnull.domain.observations import AvailabilityBasis, DataOrigin, Observation

MAX_BATCH_ROWS: Final = 500
_SHA256 = re.compile(r"[a-f0-9]{64}")


class MarketIngestError(ValueError):
    """The batch was refused without advancing its checkpoint."""


class CheckpointMismatch(MarketIngestError):
    """Read the current checkpoint before resuming the external fetch."""


@dataclass(frozen=True, slots=True, kw_only=True)
class MarketRow:
    observation: Observation
    provider_symbol: str
    mapping_version: str
    supersedes_payload_hash: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class MarketBatch:
    source_id: str
    stream_key: str
    cursor_before: str | None
    cursor_after: str
    source_config_version: str
    parser_version: str
    payload_sha256: str
    rows: tuple[MarketRow, ...]


@dataclass(frozen=True, slots=True)
class MarketCheckpoint:
    cursor: str | None
    last_event_at: datetime | None
    last_success_at: datetime | None


@dataclass(frozen=True, slots=True)
class MarketIngestResult:
    run_id: UUID
    inserted: int
    duplicates: int
    checkpoint: MarketCheckpoint
    replayed: bool


def _identifier(value: object, maximum: int) -> bool:
    # Limit storage and wire width, not just character count. Never echo provider strings.
    if not isinstance(value, str) or not 1 <= len(value) <= maximum:
        return False
    try:
        return bool(value.strip()) and len(value.encode("utf-8")) <= maximum and value.isprintable()
    except UnicodeError:
        return False


def _sha(value: object) -> bool:
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


def _validate_source(source: str, stream: str, version: str) -> None:
    if (
        not _identifier(source, 128)
        or source.startswith("fixture:")
        or not _identifier(stream, 128)
        or not _identifier(version, 128)
    ):
        raise MarketIngestError("Invalid source, stream or source configuration version")


def _validate(batch: MarketBatch) -> str:
    """Reject ambiguous pages before connecting; hash normalized interpretation."""
    _validate_source(batch.source_id, batch.stream_key, batch.source_config_version)
    if (
        not _identifier(batch.cursor_after, 512)
        or (batch.cursor_before is not None and not _identifier(batch.cursor_before, 512))
        or batch.cursor_before == batch.cursor_after
        or not _identifier(batch.parser_version, 128)
        or not _sha(batch.payload_sha256)
        or type(batch.rows) is not tuple
        or len(batch.rows) > MAX_BATCH_ROWS
    ):
        raise MarketIngestError("Invalid historical page, cursor, or payload metadata")
    manifest: list[tuple[str, ...]] = []
    events: set[tuple[str, str]] = set()
    for entry in batch.rows:
        if not isinstance(entry, MarketRow) or not isinstance(
            row := entry.observation, Observation
        ):
            raise MarketIngestError("A page requires typed observations")
        supersedes = entry.supersedes_payload_hash
        if (
            row.origin is not DataOrigin.OBSERVED
            or row.source_id != batch.source_id
            or not _identifier(row.event_key, 256)
            or not _identifier(entry.provider_symbol, 128)
            or not _identifier(entry.mapping_version, 128)
            or row.event_at > row.available_at
            or row.event_at > row.ingested_at
            or (
                row.basis is AvailabilityBasis.UNKNOWN
                and (row.available_at != row.ingested_at or row.revision != 1)
            )
            or (
                row.basis is AvailabilityBasis.PROVIDER_RELEASE
                and row.available_at > row.ingested_at
            )
            or (row.revision == 1 and supersedes is not None)
            or (row.revision > 1 and (not _sha(supersedes) or supersedes == row.payload_hash))
        ):
            raise MarketIngestError("Invalid observation provenance, availability, or correction")
        key = (row.asset.value, row.event_key)
        if key in events:
            raise MarketIngestError("A page must contain at most one observation per scoped event")
        events.add(key)
        # Receipt shifts on repeat downloads. Known publication/estimate times
        # are semantic metadata and cannot change on an idempotent retry.
        manifest.append(
            (
                *key,
                row.event_at.isoformat(),
                row.available_at.isoformat()
                if row.basis
                in (AvailabilityBasis.PROVIDER_RELEASE, AvailabilityBasis.CONSERVATIVE_ESTIMATE)
                else "",
                row.basis.value,
                format(row.raw_value, ".10f"),
                row.raw_unit.value,
                row.payload_hash,
                str(row.revision),
                row.quality.value,
                row.kind.value,
                entry.provider_symbol,
                entry.mapping_version,
                supersedes or "",
            )
        )
    return _digest(sorted(manifest))


def _digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, separators=(",", ":"), ensure_ascii=True).encode()
    ).hexdigest()


def _authorize_observed_worker(conn: Connection) -> None:
    safe: bool = conn.execute(
        text("""
      SELECT session_user='deepnull_worker' AND current_user=session_user
        AND NOT (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls)
        AND NOT EXISTS (SELECT FROM pg_catalog.pg_auth_members WHERE member=r.oid)
        AND current_database()=:db AND NOT public.dn_fixture_db()
        AND NOT has_schema_privilege(current_user,'public','CREATE')
        AND NOT has_database_privilege(current_user,current_database(),'CREATE')
      FROM pg_catalog.pg_roles r WHERE r.rolname=current_user
    """),
        {"db": conn.engine.url.database},
    ).scalar_one()
    if safe is not True:
        raise MarketIngestError("An authentic database and dedicated worker login are required")


def _admitted(conn: Connection, source: str, version: str) -> bool:
    return (
        conn.execute(
            text("""
        SELECT EXISTS (SELECT FROM public.sources WHERE source_id=:source
          AND config_version=:version AND enabled AND origin_kind='AUTHENTIC'
          AND rights_status='APPROVED' AND terms_url LIKE 'https://_%')
    """),
            {"source": source, "version": version},
        ).scalar_one()
        is True
    )


def _checkpoint(conn: Connection, source: str, stream: str) -> MarketCheckpoint:
    row = conn.execute(
        text("""
        SELECT cursor,last_event_at,last_success_at
        FROM public.source_watermarks WHERE source_id=:source AND stream_key=:stream
    """),
        {"source": source, "stream": stream},
    ).one_or_none()
    if row is None:
        return MarketCheckpoint(None, None, None)
    return MarketCheckpoint(row.cursor, row.last_event_at, row.last_success_at)


def read_market_checkpoint(
    engine: Engine, *, source_id: str, stream_key: str, source_config_version: str
) -> MarketCheckpoint:
    """Read only the explicit admitted stream. A missing cursor is a fresh import."""
    _validate_source(source_id, stream_key, source_config_version)
    with engine.connect() as conn:
        _authorize_observed_worker(conn)
        if not _admitted(conn, source_id, source_config_version):
            raise MarketIngestError("Source is not approved for this configuration")
        return _checkpoint(conn, source_id, stream_key)


def _run_id(batch: MarketBatch, manifest_hash: str) -> UUID:
    digest = _digest(
        (
            batch.source_id,
            batch.stream_key,
            batch.cursor_before,
            batch.cursor_after,
            batch.source_config_version,
            batch.parser_version,
            batch.payload_sha256,
            manifest_hash,
        )
    )
    return uuid5(NAMESPACE_URL, f"urn:deepnull:market:ingest:{digest}")


# SQL is fixed and receives bounded metadata as bind parameters. Read both latest
# and prior identical payload in one query; historic duplicate payloads stay no-ops.
_WANTED = text("""
  SELECT w.asset_id,w.event_key,
         latest.revision AS latest_revision,latest.payload_hash AS latest_hash,
         latest.available_at AS latest_available_at,
         seen.revision AS seen_revision,seen.event_at AS seen_event_at,
         seen.available_at AS seen_available_at,seen.availability_basis AS seen_basis,
         seen.raw_value AS seen_raw_value,seen.raw_unit AS seen_raw_unit,seen.kind AS seen_kind,
         seen.quality AS seen_quality, predecessor.payload_hash AS seen_supersedes,
         EXISTS(SELECT FROM public.source_symbols m JOIN public.assets a ON a.asset_id=m.asset_id
           WHERE m.source_id=:source AND m.asset_id=w.asset_id AND a.active
             AND m.provider_symbol=w.provider_symbol AND m.mapping_version=w.mapping_version
             AND m.provider_unit=w.raw_unit AND m.valid_from<=w.event_at
             AND (m.valid_until IS NULL OR w.event_at<m.valid_until)) AS mapped
  FROM jsonb_to_recordset(CAST(:wanted AS jsonb)) w(
    asset_id text,event_key text,payload_hash text,provider_symbol text,mapping_version text,
    raw_unit text,event_at timestamptz)
  LEFT JOIN LATERAL (
    SELECT revision,payload_hash,available_at FROM public.market_observations
    WHERE source_id=:source AND asset_id=w.asset_id AND event_key=w.event_key
    ORDER BY revision DESC LIMIT 1
  ) latest ON true
  LEFT JOIN public.market_observations seen ON seen.source_id=:source AND seen.asset_id=w.asset_id
    AND seen.event_key=w.event_key AND seen.payload_hash=w.payload_hash
  LEFT JOIN public.market_observations predecessor ON predecessor.source_id=seen.source_id
    AND predecessor.asset_id=seen.asset_id AND predecessor.event_key=seen.event_key
    AND predecessor.revision=seen.revision-1
""")


def _verify_duplicate(entry: MarketRow, info: RowMapping) -> None:
    row = entry.observation
    if (
        row.revision != info["seen_revision"]
        or entry.supersedes_payload_hash != info["seen_supersedes"]
        or row.event_at != info["seen_event_at"]
        or row.basis != info["seen_basis"]
        or row.raw_value != info["seen_raw_value"]
        or row.raw_unit != info["seen_raw_unit"]
        or row.kind != info["seen_kind"]
        or row.quality != info["seen_quality"]
        or (
            row.basis
            in (AvailabilityBasis.PROVIDER_RELEASE, AvailabilityBasis.CONSERVATIVE_ESTIMATE)
            and row.available_at != info["seen_available_at"]
        )
    ):
        raise MarketIngestError("Repeated payload conflicts with stored observation provenance")


def _insert_params(
    conn: Connection, batch: MarketBatch, run_id: UUID, now: datetime
) -> list[dict[str, object]]:
    keys = [
        {
            "asset_id": row.asset.value,
            "event_key": row.event_key,
            "payload_hash": row.payload_hash,
            "provider_symbol": entry.provider_symbol,
            "mapping_version": entry.mapping_version,
            "raw_unit": row.raw_unit.value,
            "event_at": row.event_at.isoformat(),
        }
        for entry in batch.rows
        for row in (entry.observation,)
    ]
    state = {
        (item.asset_id, item.event_key): item
        for item in conn.execute(
            _WANTED, {"source": batch.source_id, "wanted": json.dumps(keys)}
        ).mappings()
    }
    pending: list[dict[str, object]] = []
    for entry in batch.rows:
        row = entry.observation
        prior = state[row.asset.value, row.event_key]
        if not prior.mapped or row.ingested_at > now or row.available_at > now:
            raise MarketIngestError(
                "Observation has no effective mapping or is dated in the future"
            )
        if prior.seen_revision is not None:
            _verify_duplicate(entry, prior)
            continue
        if prior.latest_revision is None:
            revision = 1
        else:
            revision = int(prior.latest_revision) + 1
            if (
                entry.supersedes_payload_hash != prior.latest_hash
                or row.available_at <= prior.latest_available_at
            ):
                raise MarketIngestError("Correction does not advance its known revision lineage")
        if revision != row.revision:
            raise MarketIngestError("Observation revision is not the next canonical revision")
        pending.append(
            {
                "id": uuid4(),
                "source": batch.source_id,
                "asset": row.asset.value,
                "run": run_id,
                "key": row.event_key,
                "revision": revision,
                "event_at": row.event_at,
                "available_at": row.available_at,
                "ingested_at": row.ingested_at,
                "basis": row.basis.value,
                "raw_value": row.raw_value,
                "raw_unit": row.raw_unit.value,
                "price": row.price,
                "price_unit": canonical_unit(row.asset).value,
                "kind": row.kind.value,
                "payload_hash": row.payload_hash,
                "quality": row.quality.value,
            }
        )
    return pending


_INSERT = text("""
    INSERT INTO public.market_observations
      (observation_id,source_id,asset_id,run_id,event_key,revision,event_at,available_at,
       ingested_at,availability_basis,raw_value,raw_unit,price,price_unit,kind,payload_hash,quality)
    VALUES (:id,:source,:asset,:run,:key,:revision,:event_at,:available_at,:ingested_at,
       :basis,:raw_value,:raw_unit,:price,:price_unit,:kind,:payload_hash,:quality)
""")


def ingest_market_batch(engine: Engine, batch: MarketBatch) -> MarketIngestResult:
    """Persist one already admitted page after network work ends.

    Source-scoped transaction lock keeps revision allocation consistent even
    across different streams. Submit a page only once per cursor transition;
    overlapping pages deduplicate content without losing cursor progress.
    """
    manifest_hash = _validate(batch)
    run_id = _run_id(batch, manifest_hash)
    with engine.connect().execution_options(isolation_level="READ COMMITTED") as conn, conn.begin():
        _authorize_observed_worker(conn)
        conn.execute(
            text("SELECT pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(:key,0))"),
            {"key": f"deepnull:market-write:{batch.source_id}"},
        )
        if not _admitted(conn, batch.source_id, batch.source_config_version):
            raise MarketIngestError("Source is not approved for this configuration")

        start: datetime = conn.execute(text("SELECT clock_timestamp()")).scalar_one()
        checkpoint = _checkpoint(conn, batch.source_id, batch.stream_key)
        replay = conn.execute(
            text("SELECT counts FROM public.ingest_runs WHERE run_id=:run AND source_id=:source"),
            {"run": run_id, "source": batch.source_id},
        ).scalar_one_or_none()
        if replay is not None:
            return MarketIngestResult(run_id, 0, len(batch.rows), checkpoint, True)
        if checkpoint.cursor != batch.cursor_before:
            raise CheckpointMismatch("Checkpoint changed; reload before resuming")
        # Cursor tokens are opaque, but a committed stream may never go back to
        # one of its earlier targets. Terminal pages should stop fetching.
        if conn.execute(
            text("""
            SELECT EXISTS (SELECT FROM public.ingest_runs
              WHERE source_id=:source AND status='SUCCESS' AND cursor_after=:after
                AND counts->>'stream_key'=:stream)
        """),
            {"source": batch.source_id, "stream": batch.stream_key, "after": batch.cursor_after},
        ).scalar_one():
            raise CheckpointMismatch("Historical cursor was already consumed")

        pending = _insert_params(conn, batch, run_id, start)
        duplicates = len(batch.rows) - len(pending)
        counts = {
            "inserted": len(pending),
            "duplicates": duplicates,
            "stream_key": batch.stream_key,
            "parser_version": batch.parser_version,
            "source_config_version": batch.source_config_version,
            "row_manifest_sha256": manifest_hash,
        }
        params = {
            "run": run_id,
            "source": batch.source_id,
            "stream": batch.stream_key,
            "before": batch.cursor_before,
            "after": batch.cursor_after,
            "start": start,
            "sha": batch.payload_sha256,
            "counts": json.dumps(counts),
        }
        conn.execute(
            text("""
            INSERT INTO public.ingest_runs
              (run_id,source_id,started_at,finished_at,cursor_before,cursor_after,status,raw_sha256,counts)
            VALUES (:run,:source,:start,clock_timestamp(),:before,:after,'SUCCESS',:sha,CAST(:counts AS jsonb))
        """),
            params,
        )
        if pending:
            conn.execute(_INSERT, pending)
        # Recheck config/rights before writing the last part of the batch.
        if not _admitted(conn, batch.source_id, batch.source_config_version):
            raise MarketIngestError("Source admission changed before commit")
        newest = max((entry.observation.event_at for entry in batch.rows), default=None)
        updated = conn.execute(
            text("""
            INSERT INTO public.source_watermarks AS w
              (source_id,stream_key,cursor,last_event_at,last_success_at,state)
            VALUES (:source,:stream,:after,:newest,clock_timestamp(),'COMPLETE')
            ON CONFLICT (source_id,stream_key) DO UPDATE SET cursor=EXCLUDED.cursor,
              last_event_at=greatest(w.last_event_at,EXCLUDED.last_event_at),
              last_success_at=EXCLUDED.last_success_at, failure_count=0, state=EXCLUDED.state,
              updated_at=clock_timestamp()
            WHERE w.cursor IS NOT DISTINCT FROM :before
            RETURNING cursor,last_event_at,last_success_at
        """),
            {
                "source": batch.source_id,
                "stream": batch.stream_key,
                "after": batch.cursor_after,
                "before": batch.cursor_before,
                "newest": newest,
            },
        ).one_or_none()
        if updated is None:
            raise CheckpointMismatch("Checkpoint changed before commit")
        return MarketIngestResult(
            run_id,
            len(pending),
            duplicates,
            MarketCheckpoint(updated.cursor, updated.last_event_at, updated.last_success_at),
            False,
        )
