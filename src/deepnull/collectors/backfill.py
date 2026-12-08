"""A read-only archive preflight; ingestion remains a separate admitted operation."""

from datetime import UTC, datetime
from pathlib import Path

from deepnull.clock import utc_iso
from deepnull.collectors.archive import (
    MAX_PAYLOAD_BYTES,
    ArchiveBatch,
    parse_hesabdari_snapshot,
    parse_pricedb_history,
    parse_standard_bullion_history,
)
from deepnull.collectors.registry import LoadedCatalog, RegistryError, Source


def _instant(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None and len(value) != 10:
            raise ValueError
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed
    except ValueError:
        raise RegistryError("use an ISO date (UTC) or an offset-aware timestamp") from None


def parse_local_archive(
    catalog: LoadedCatalog,
    source_id: str,
    input_path: Path,
    *,
    symbol: str | None,
    expected_sha256: str | None,
    inclusive_start: str | None,
    exclusive_end: str | None,
) -> tuple[Source, ArchiveBatch]:
    record = next((s for s in catalog.content.sources if s.source_id == source_id), None)
    if record is None or source_id not in {"pricedb", "hesabdari", "standard-bullion"}:
        raise RegistryError("no offline parser is registered for this source")
    try:
        with input_path.open("rb") as stream:
            payload = stream.read(MAX_PAYLOAD_BYTES + 1)
    except OSError:
        raise RegistryError("unable to read the supplied archive file") from None
    if len(payload) > MAX_PAYLOAD_BYTES:
        raise RegistryError("archive exceeds the permitted payload limit")
    received_at = datetime.now(UTC)
    start, end = _instant(inclusive_start), _instant(exclusive_end)
    batch: ArchiveBatch
    # Keep provider symbol interpretation explicit; callers can't substitute proxies.
    if source_id == "pricedb":
        chosen = symbol or "geram18"
        if chosen not in {p.symbol for p in record.products}:
            raise RegistryError("source symbol is not in the catalog")
        batch = parse_pricedb_history(
            payload,
            symbol=chosen,
            received_at=received_at,
            expected_sha256=expected_sha256,
            start_at=start,
            end_at=end,
        )
    elif source_id == "hesabdari":
        if symbol is not None:
            raise RegistryError("Hesabdari snapshots are checked as a single input")
        batch = parse_hesabdari_snapshot(
            payload,
            received_at=received_at,
            expected_sha256=expected_sha256,
            start_at=start,
            end_at=end,
        )
    else:
        if symbol not in (None, "XAU"):
            raise RegistryError("the supported Standard Bullion response is XAU")
        batch = parse_standard_bullion_history(
            payload,
            received_at=received_at,
            expected_sha256=expected_sha256,
            start_at=start,
            end_at=end,
        )

    if record.group != batch.source_group or record.parser_version != batch.schema_version:
        raise RegistryError("catalog and parser contracts do not match")
    return record, batch


def preview_backfill(
    catalog: LoadedCatalog,
    source_id: str,
    input_path: Path,
    *,
    symbol: str | None,
    expected_sha256: str | None,
    inclusive_start: str | None,
    exclusive_end: str | None,
) -> dict[str, object]:
    record, batch = parse_local_archive(
        catalog,
        source_id,
        input_path,
        symbol=symbol,
        expected_sha256=expected_sha256,
        inclusive_start=inclusive_start,
        exclusive_end=exclusive_end,
    )
    events = [q.event_at for q in batch.quotes]
    return {
        "schema_version": 1,
        "status": "VALIDATED_DRY_RUN",
        "publication_mode": "COLLECT_ONLY",
        "network_attempted": False,
        "writes_to_database": False,
        "forecast_eligible": False,
        "source": batch.source_id,
        "source_group": batch.source_group,
        "parser_version": batch.schema_version,
        "rights": record.rights,
        "payload_sha256": batch.payload_sha256,
        "input_rows": batch.rows,
        "valid_rows": len(events),
        "excluded_calendar_rows": batch.marker_rows,
        "excluded_window_rows": batch.out_of_window_rows,
        "duplicate_rows": batch.duplicate_rows,
        "conflict_rows": batch.conflict_rows,
        "first_event_at": utc_iso(min(events)) if events else None,
        "last_event_at": utc_iso(max(events)) if events else None,
        "availability_basis": "UNKNOWN",
    }
