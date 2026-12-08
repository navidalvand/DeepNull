"""Authenticated PostgreSQL tests with synthetic QA data in disposable local DBs."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, event, make_url, text

from deepnull.domain.assets import Asset, Unit
from deepnull.domain.observations import (
    AvailabilityBasis,
    DataOrigin,
    Observation,
    Quality,
    QuoteKind,
)
from deepnull.storage import make_engine
from deepnull.storage.market_ingest import (
    MAX_BATCH_ROWS,
    CheckpointMismatch,
    MarketBatch,
    MarketCheckpoint,
    MarketIngestError,
    MarketIngestResult,
    MarketRow,
    ingest_market_batch,
    read_market_checkpoint,
)

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[2]
_T = datetime(2000, 1, 1, tzinfo=UTC)
_RELEASE = _T + timedelta(minutes=5)


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


@pytest.fixture(scope="module")
def auth_test_dbs() -> Iterator[tuple[Engine, Engine]]:
    migrate = os.getenv("DEEPNULL_TEST_AUTH_MIGRATE_DATABASE_URL")
    worker = os.getenv("DEEPNULL_TEST_AUTH_WORKER_DATABASE_URL")
    if not migrate or not worker:
        pytest.skip("Set dedicated DEEPNULL_TEST_AUTH_{MIGRATE,WORKER}_DATABASE_URL")
    owner_url, worker_url = make_url(migrate), make_url(worker)
    if (
        owner_url.database != worker_url.database
        or not re.fullmatch(r"deepnull_collectcheck_[a-z0-9_]+", owner_url.database or "")
        or owner_url.username != "deepnull_migrate"
        or worker_url.username != "deepnull_worker"
        or owner_url.host != worker_url.host
        or owner_url.host not in ("127.0.0.1", "::1", "localhost")
        or owner_url.port != worker_url.port
        or not owner_url.password
        or not worker_url.password
        or owner_url.password == worker_url.password
    ):
        pytest.fail("Use only a dedicated local disposable authentic-shaped DB with distinct roles")
    admin, runtime = make_engine(migrate), make_engine(worker)
    try:
        config = Config(str(ROOT / "alembic.ini"))
        with admin.begin() as conn:
            config.attributes["connection"] = conn
            command.upgrade(config, "head")
        yield admin, runtime
    finally:
        admin.dispose()
        runtime.dispose()


@dataclass(frozen=True)
class Case:
    admin: Engine
    worker: Engine
    source: str

    def row(self, event_key: str = "qa-event", **changes: object) -> MarketRow:
        observation = Observation(
            asset=Asset.GOLD_18K_IRR_PER_GRAM,
            source_id=self.source,
            event_key=event_key,
            revision=1,
            event_at=_T,
            ingested_at=_RELEASE + timedelta(minutes=10),
            available_at=_RELEASE,
            basis=AvailabilityBasis.PROVIDER_RELEASE,
            raw_value=Decimal("101.0100000001"),
            raw_unit=Unit.IRR_PER_GRAM,
            payload_hash=_sha("payload:initial:" + event_key),
            quality=Quality.VALID,
            kind=QuoteKind.QUOTE,
            origin=DataOrigin.OBSERVED,
        )
        return MarketRow(
            observation=replace(observation, **changes),
            provider_symbol="QA_NOT_REAL_GOLD",
            mapping_version="qa-map-v1",
        )

    def batch(
        self,
        *rows: MarketRow,
        before: str | None = None,
        after: str = "page:1",
        stream: str = "history:qa",
        body: str = "bytes:qa:page-1",
    ) -> MarketBatch:
        return MarketBatch(
            source_id=self.source,
            stream_key=stream,
            cursor_before=before,
            cursor_after=after,
            source_config_version="qa-admission-v1",
            parser_version="qa-parser-v1",
            payload_sha256=_sha(body),
            rows=rows,
        )

    def checkpoint(self, stream: str = "history:qa") -> MarketCheckpoint:
        return read_market_checkpoint(
            self.worker,
            source_id=self.source,
            stream_key=stream,
            source_config_version="qa-admission-v1",
        )

    def counts(self) -> tuple[int, int, int]:
        with self.admin.connect() as conn:
            metrics = conn.execute(
                text("""
              SELECT (SELECT count(*) FROM ingest_runs WHERE source_id=:id) AS runs,
                     (SELECT count(*) FROM market_observations WHERE source_id=:id) AS rows,
                     (SELECT count(*) FROM source_watermarks WHERE source_id=:id) AS marks
            """),
                {"id": self.source},
            ).one()
            return (metrics.runs, metrics.rows, metrics.marks)


@pytest.fixture
def case(auth_test_dbs: tuple[Engine, Engine]) -> Case:
    admin, worker = auth_test_dbs
    source = "qa:not-a-provider:" + uuid4().hex
    with admin.begin() as conn:
        assert conn.execute(
            text("SELECT current_database()=:name AND NOT dn_fixture_db()"),
            {"name": admin.url.database},
        ).scalar_one()
        conn.execute(
            text("""
          INSERT INTO source_groups VALUES (:id,'SYNTHETIC QA ONLY','Disposable test records; not market data')
        """),
            {"id": source},
        )
        conn.execute(
            text("""
          INSERT INTO sources
            (source_id,group_id,name,config_version,enabled,rights_status,terms_url,origin_kind)
          VALUES (:id,:id,'SYNTHETIC QA ONLY','qa-admission-v1',true,'APPROVED',
                  'https://qa.invalid/no-real-provider','AUTHENTIC')
        """),
            {"id": source},
        )
        conn.execute(
            text("""
          INSERT INTO source_symbols
            (id,source_id,asset_id,provider_symbol,provider_unit,valid_from,mapping_version)
          VALUES (:uuid,:id,'GOLD_18K_IRR_PER_GRAM','QA_NOT_REAL_GOLD',
                  'IRR_PER_GRAM',:at,'qa-map-v1')
        """),
            {"uuid": uuid4(), "id": source, "at": _T - timedelta(days=1)},
        )
    return Case(admin, worker, source)


def test_atomic_checkpoint_and_exact_roundtrip(case: Case) -> None:
    assert case.checkpoint() == MarketCheckpoint(None, None, None)
    a = case.row()
    first = case.batch(a)
    out = ingest_market_batch(case.worker, first)
    assert (out.inserted, out.duplicates, out.replayed) == (1, 0, False)
    assert case.checkpoint() == out.checkpoint
    assert out.checkpoint.cursor == "page:1"
    assert out.checkpoint.last_event_at == _T
    with case.admin.connect() as conn:
        r = conn.execute(
            text("""
          SELECT o.raw_value,o.price,o.event_at,o.available_at,o.ingested_at,
                 i.raw_sha256,i.counts,i.cursor_before,i.cursor_after
          FROM market_observations o JOIN ingest_runs i USING(run_id) WHERE i.run_id=:run
        """),
            {"run": out.run_id},
        ).one()
        assert r.raw_value == r.price == a.observation.raw_value
        assert r.event_at == _T and r.available_at == _RELEASE
        assert r.ingested_at == a.observation.ingested_at
        assert r.raw_sha256 == first.payload_sha256
        assert r.counts["parser_version"] == "qa-parser-v1"
        assert r.counts["source_config_version"] == "qa-admission-v1"
        assert re.fullmatch(r"[a-f0-9]{64}", r.counts["row_manifest_sha256"])
        assert r.cursor_before is None and r.cursor_after == "page:1"


def test_repeated_page_with_receipt_shift_and_older_quotes(case: Case) -> None:
    row = case.row()
    original = case.batch(row)
    first = ingest_market_batch(case.worker, original)
    later_receipt = replace(
        row,
        observation=replace(
            row.observation,
            ingested_at=row.observation.ingested_at + timedelta(minutes=1),
        ),
    )
    replay = ingest_market_batch(case.worker, replace(original, rows=(later_receipt,)))
    assert replay.replayed and replay.run_id == first.run_id
    old = case.row("older", event_at=_T - timedelta(hours=1))
    overlapping = case.batch(later_receipt, old, before="page:1", after="page:2", body="page-2")
    out = ingest_market_batch(case.worker, overlapping)
    assert (out.inserted, out.duplicates, out.replayed) == (1, 1, False)
    assert out.checkpoint.last_event_at == _T
    assert ingest_market_batch(case.worker, original).checkpoint == out.checkpoint
    assert case.counts() == (2, 2, 1)
    with pytest.raises(CheckpointMismatch, match="already consumed"):
        ingest_market_batch(case.worker, case.batch(before="page:2", after="page:1"))
    with pytest.raises(CheckpointMismatch, match="changed"):
        ingest_market_batch(
            case.worker, replace(overlapping, payload_sha256=_sha("different bytes"))
        )
    assert case.checkpoint() == out.checkpoint


def test_disjoint_concurrent_imports_lock_across_streams(case: Case) -> None:
    row = case.row()
    batches = [case.batch(row, stream=f"history:shard-{i}") for i in range(6)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda bd: ingest_market_batch(case.worker, bd), batches))
    assert sum(x.inserted for x in results) == 1
    assert sum(x.duplicates for x in results) == 5
    assert case.counts() == (6, 1, 6)


def test_same_checkpoint_race_loser_does_not_commit(case: Case) -> None:
    def go(batch: MarketBatch) -> MarketIngestResult | None:
        try:
            return ingest_market_batch(case.worker, batch)
        except CheckpointMismatch:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        result = list(pool.map(go, (case.batch(case.row("a")), case.batch(case.row("b")))))
    assert sum(x is not None for x in result) == 1
    assert case.counts() == (1, 1, 1)


def test_append_only_explicit_correction_and_old_payload(case: Case) -> None:
    base = case.row()
    second = replace(
        base,
        supersedes_payload_hash=base.observation.payload_hash,
        observation=replace(
            base.observation,
            revision=2,
            payload_hash=_sha("correction"),
            available_at=_RELEASE + timedelta(minutes=1),
            raw_value=Decimal("102.42"),
            quality=Quality.QUARANTINED,
        ),
    )
    with pytest.raises(MarketIngestError, match="next canonical revision"):
        ingest_market_batch(case.worker, case.batch(second))
    ingest_market_batch(case.worker, case.batch(base))
    for bad in (
        replace(second, supersedes_payload_hash=_sha("not predecessor")),
        replace(second, observation=replace(second.observation, available_at=_RELEASE)),
        replace(second, observation=replace(second.observation, revision=3)),
    ):
        with pytest.raises(MarketIngestError):
            ingest_market_batch(case.worker, case.batch(bad, before="page:1", after="page:2"))
    ingest_market_batch(case.worker, case.batch(second, before="page:1", after="page:2"))
    older = ingest_market_batch(case.worker, case.batch(base, before="page:2", after="page:3"))
    assert (older.inserted, older.duplicates) == (0, 1)
    duplicate_with_changed_lineage = replace(second, supersedes_payload_hash=_sha("other"))
    with pytest.raises(MarketIngestError, match="Repeated payload conflicts"):
        ingest_market_batch(
            case.worker, case.batch(duplicate_with_changed_lineage, before="page:3", after="page:4")
        )
    assert case.counts() == (3, 2, 1)


def test_failed_final_write_rolls_back_whole_batch(case: Case) -> None:
    def fail_before_commit(*args: object) -> None:
        raise RuntimeError("qa injected abnormal commit")

    event.listen(case.worker, "commit", fail_before_commit)
    try:
        with pytest.raises(RuntimeError, match="abnormal commit"):
            ingest_market_batch(case.worker, case.batch(case.row(), case.row("second")))
    finally:
        event.remove(case.worker, "commit", fail_before_commit)
    assert case.counts() == (0, 0, 0)
    assert case.checkpoint().cursor is None
    assert (
        ingest_market_batch(case.worker, case.batch(case.row(), case.row("second"))).inserted == 2
    )


def test_only_admitted_sources_and_worker_role(case: Case) -> None:
    page = case.batch(case.row())
    with pytest.raises(MarketIngestError, match="dedicated worker"):
        ingest_market_batch(case.admin, page)
    with pytest.raises(MarketIngestError, match="not approved"):
        ingest_market_batch(case.worker, replace(page, source_config_version="mismatch"))
    with pytest.raises(MarketIngestError, match="not approved"):
        read_market_checkpoint(
            case.worker,
            source_id="qa:missing-source",
            stream_key="history",
            source_config_version="qa-admission-v1",
        )
    with case.admin.begin() as conn:
        conn.execute(
            text("UPDATE sources SET enabled=false WHERE source_id=:id"), {"id": case.source}
        )
    with pytest.raises(MarketIngestError, match="not approved"):
        ingest_market_batch(case.worker, page)
    assert case.counts() == (0, 0, 0)


def test_rejects_wrong_profile_and_bad_page_metadata(case: Case) -> None:
    fixture_url = os.getenv("DEEPNULL_TEST_WORKER_DATABASE_URL")
    if fixture_url:
        fixture_engine = make_engine(fixture_url)
        try:
            with pytest.raises(MarketIngestError, match="authentic database"):
                ingest_market_batch(fixture_engine, case.batch(case.row()))
        finally:
            fixture_engine.dispose()
    row = case.row()
    page = case.batch(row)
    for bad in (
        replace(page, source_id="fixture:p01"),
        replace(
            page,
            rows=(replace(row, observation=replace(row.observation, origin=DataOrigin.FIXTURE)),),
        ),
        replace(page, cursor_after="a" * 513),
        replace(page, cursor_after="é" * 257),
        replace(page, cursor_after="\x00"),
        replace(page, cursor_before=page.cursor_after),
        replace(page, payload_sha256="not-a-hash"),
        replace(page, rows=(row,) * (MAX_BATCH_ROWS + 1)),
        replace(page, rows=(row, row)),
    ):
        with pytest.raises(MarketIngestError):
            ingest_market_batch(case.worker, bad)
    assert case.counts() == (0, 0, 0)


def test_requires_mapping_and_fail_closed_when_availability_not_proven(case: Case) -> None:
    received_at = _RELEASE + timedelta(days=365)
    unknown = case.row(
        basis=AvailabilityBasis.UNKNOWN,
        available_at=received_at,
        ingested_at=received_at,
    )
    with pytest.raises(MarketIngestError, match="availability"):
        ingest_market_batch(
            case.worker,
            case.batch(replace(unknown, observation=replace(unknown.observation, available_at=_T))),
        )
    for bad in (
        replace(unknown, provider_symbol="wrong"),
        replace(unknown, mapping_version="wrong"),
        replace(unknown, observation=replace(unknown.observation, event_at=_T - timedelta(days=2))),
        replace(
            unknown,
            observation=replace(
                unknown.observation,
                event_at=datetime(2099, 1, 1, tzinfo=UTC),
                available_at=datetime(2099, 1, 1, tzinfo=UTC),
                ingested_at=datetime(2099, 1, 1, tzinfo=UTC),
            ),
        ),
    ):
        with pytest.raises(
            MarketIngestError, match="no effective mapping or is dated in the future"
        ):
            ingest_market_batch(case.worker, case.batch(bad))
    assert case.counts() == (0, 0, 0)
    ingest_market_batch(case.worker, case.batch(unknown))
    with case.admin.connect() as conn:
        r = conn.execute(
            text(
                "SELECT availability_basis,available_at,ingested_at FROM market_observations WHERE source_id=:id"
            ),
            {"id": case.source},
        ).one()
        assert r.availability_basis == "UNKNOWN"
        assert r.available_at == r.ingested_at == received_at
    empty = ingest_market_batch(case.worker, case.batch(before="page:1", after="page:2"))
    assert empty.checkpoint.last_event_at == _T


def test_admission_change_aborts_pending_writes(case: Case) -> None:
    def switch_source(*args: object) -> None:
        statement = args[2]
        if isinstance(statement, str) and "INSERT INTO public.market_observations" in statement:
            with case.admin.begin() as conn:
                conn.execute(
                    text("UPDATE sources SET enabled=false WHERE source_id=:id"),
                    {"id": case.source},
                )

    event.listen(case.worker, "after_cursor_execute", switch_source)
    try:
        with pytest.raises(MarketIngestError, match="admission changed"):
            ingest_market_batch(case.worker, case.batch(case.row()))
    finally:
        event.remove(case.worker, "after_cursor_execute", switch_source)
    assert case.counts() == (0, 0, 0)


def test_maximum_bounded_page_uses_one_checkpoint(case: Case) -> None:
    page = case.batch(*(case.row(f"key-{i}") for i in range(MAX_BATCH_ROWS)))
    first = ingest_market_batch(case.worker, page)
    assert first.inserted == MAX_BATCH_ROWS and first.checkpoint.cursor == "page:1"
    assert ingest_market_batch(case.worker, page).replayed
    assert case.counts() == (1, MAX_BATCH_ROWS, 1)
