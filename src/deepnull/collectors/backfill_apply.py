"""Explicit admitted operator path from a pinned file to transactional checkpoints."""

import json
from hashlib import sha256
from pathlib import Path

from deepnull.collectors.backfill import parse_local_archive
from deepnull.collectors.registry import LoadedCatalog, RegistryError
from deepnull.config import Deployment
from deepnull.domain.observations import AvailabilityBasis, DataOrigin, Observation, Quality
from deepnull.storage import make_engine
from deepnull.storage.market_ingest import (
    MAX_BATCH_ROWS,
    MarketBatch,
    MarketRow,
    ingest_market_batch,
    read_market_checkpoint,
)


def apply_backfill(
    catalog: LoadedCatalog,
    source_id: str,
    input_path: Path,
    deployment: Deployment,
    *,
    symbol: str | None,
    expected_sha256: str | None,
    inclusive_start: str | None,
    exclusive_end: str | None,
) -> dict[str, object]:
    admission = next((s for s in catalog.content.sources if s.source_id == source_id), None)
    if admission is None or not admission.enabled or admission.rights != "APPROVED_INTERNAL":
        raise RegistryError("source is not admitted for historical storage")
    if deployment.fixture_mode or deployment.database_url is None:
        raise RegistryError("an explicit authentic worker database is required")
    if expected_sha256 is None or not any(
        item.status == "HTTP_200" and item.payload_sha256 == expected_sha256
        for item in admission.evidence
    ):
        raise RegistryError("archive SHA-256 must match admitted provider evidence")

    record, batch = parse_local_archive(
        catalog,
        source_id,
        input_path,
        symbol=symbol,
        expected_sha256=expected_sha256,
        inclusive_start=inclusive_start,
        exclusive_end=exclusive_end,
    )
    if batch.conflict_rows or not batch.quotes:
        raise RegistryError("source archive contains conflicting events or no usable rows")
    product_by_symbol = {p.symbol: p for p in record.products}
    quotes = sorted(batch.quotes, key=lambda q: (q.event_at, q.asset.value, q.event_key))
    for q in quotes:
        p = product_by_symbol.get(q.provider_symbol)
        if p is None or p.asset is not q.asset or p.unit is not q.unit:
            raise RegistryError("archive quote does not match the admitted symbol mapping")
    identity = sha256(
        json.dumps(
            [
                catalog.sha256,
                batch.payload_sha256,
                batch.schema_version,
                [q.event_key for q in quotes],
            ],
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode()
    ).hexdigest()
    stream = f"archive-v1:{identity}"
    engine = make_engine(deployment.database_url.get_secret_value())
    try:
        checkpoint = read_market_checkpoint(
            engine, source_id=source_id, stream_key=stream, source_config_version=catalog.sha256
        )
        cursor = checkpoint.cursor
        if cursor is None:
            start = 0
        else:
            marker, _sep, digits = cursor.partition(":")
            if marker != "v1" or not digits.isascii() or not digits.isdecimal() or len(digits) > 6:
                raise RegistryError("stored archive checkpoint is invalid")
            start = int(digits)
            if not (0 < start <= len(quotes)) or (start != len(quotes) and start % MAX_BATCH_ROWS):
                raise RegistryError("stored archive checkpoint does not match the selected rows")
        inserted = duplicates = pages = 0
        for offset in range(start, len(quotes), MAX_BATCH_ROWS):
            span = quotes[offset : offset + MAX_BATCH_ROWS]
            rows = tuple(
                MarketRow(
                    observation=Observation(
                        asset=q.asset,
                        source_id=source_id,
                        event_key=q.event_key,
                        revision=1,
                        event_at=q.event_at,
                        ingested_at=batch.received_at,
                        available_at=batch.received_at,
                        basis=AvailabilityBasis.UNKNOWN,
                        raw_value=q.value,
                        raw_unit=q.unit,
                        payload_hash=q.payload_hash,
                        quality=Quality.VALID,
                        kind=q.kind,
                        origin=DataOrigin.OBSERVED,
                    ),
                    provider_symbol=q.provider_symbol,
                    mapping_version=product_by_symbol[q.provider_symbol].mapping_version,
                )
                for q in span
            )
            after = f"v1:{offset + len(span)}"
            result = ingest_market_batch(
                engine,
                MarketBatch(
                    source_id=source_id,
                    stream_key=stream,
                    cursor_before=cursor,
                    cursor_after=after,
                    source_config_version=catalog.sha256,
                    parser_version=batch.schema_version,
                    payload_sha256=batch.payload_sha256,
                    rows=rows,
                ),
            )
            inserted += result.inserted
            duplicates += result.duplicates
            pages += 1
            cursor = result.checkpoint.cursor
        return {
            "schema_version": 1,
            "status": "STORED_HISTORICAL_ONLY",
            "source": source_id,
            "archive_sha256": batch.payload_sha256,
            "resumed_at_row": start,
            "inserted": inserted,
            "duplicates": duplicates,
            "pages": pages,
            "checkpoint": cursor,
            "publication_mode": "COLLECT_ONLY",
            "forecast_eligible": False,
            "availability_basis": "UNKNOWN",
        }
    finally:
        engine.dispose()
