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
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, event, make_url, text
from sqlalchemy.exc import DBAPIError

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
_RECEIPT = _T + timedelta(minutes=15)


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
        or owner_url.host not in ("127.0.0.1", "::1", "localhost", "db")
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
            ingested_at=_RECEIPT,
            available_at=_RECEIPT,
            basis=AvailabilityBasis.UNKNOWN,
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
        assert r.event_at == _T and r.available_at == _RECEIPT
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
            available_at=row.observation.available_at + timedelta(minutes=1),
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
            available_at=_RECEIPT + timedelta(minutes=1),
            ingested_at=_RECEIPT + timedelta(minutes=1),
            raw_value=Decimal("102.42"),
            quality=Quality.QUARANTINED,
        ),
    )
    with pytest.raises(MarketIngestError, match="next canonical revision"):
        ingest_market_batch(case.worker, case.batch(second))
    ingest_market_batch(case.worker, case.batch(base))
    for bad in (
        replace(second, supersedes_payload_hash=_sha("not predecessor")),
        replace(
            second,
            observation=replace(second.observation, available_at=_RECEIPT, ingested_at=_RECEIPT),
        ),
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
    received_at = _RECEIPT + timedelta(days=365)
    unknown = case.row(
        basis=AvailabilityBasis.UNKNOWN,
        available_at=received_at,
        ingested_at=received_at,
    )
    # The domain constructor now independently rejects this malformed
    # placeholder before it can reach the ingest port or a transaction.
    with pytest.raises(ValueError, match=r"availability.*receipt"):
        replace(unknown.observation, available_at=_T)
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


def test_maximum_bounded_page_uses_one_checkpoint(case: Case) -> None:
    page = case.batch(*(case.row(f"key-{i}") for i in range(MAX_BATCH_ROWS)))
    first = ingest_market_batch(case.worker, page)
    assert first.inserted == MAX_BATCH_ROWS and first.checkpoint.cursor == "page:1"
    assert ingest_market_batch(case.worker, page).replayed
    assert case.counts() == (1, MAX_BATCH_ROWS, 1)


_DIRECT_RUN = text("""
  INSERT INTO ingest_runs (run_id,source_id,started_at,finished_at,status,counts)
  VALUES (:run,:source,:at,:at,'SUCCESS',jsonb_build_object('source_config_version',CAST(:version AS text)))
""")
_DIRECT_QUOTE = text("""
  INSERT INTO market_observations
    (observation_id,source_id,asset_id,run_id,event_key,revision,event_at,available_at,
     ingested_at,availability_basis,raw_value,raw_unit,price,price_unit,kind,payload_hash,quality)
  VALUES (:id,:source,'GOLD_18K_IRR_PER_GRAM',:run,:key,1,:event_at,:available_at,:received_at,
    :basis,1,'IRR_PER_GRAM',1,'IRR_PER_GRAM','QUOTE',:sha,'VALID')
""")
_DIRECT_WATERMARK = text("""
  INSERT INTO source_watermarks (source_id,stream_key,cursor,state)
  VALUES (:source,'direct-worker-check','qa:before','COMPLETE')
""")


def _assert_sqlstate(error: pytest.ExceptionInfo[DBAPIError], state: str) -> None:
    assert getattr(error.value.orig, "sqlstate", None) == state


def test_direct_worker_cannot_write_after_revocation(case: Case) -> None:
    first = ingest_market_batch(case.worker, case.batch(case.row()))
    with case.admin.begin() as conn:
        conn.execute(
            text("UPDATE sources SET enabled=false,rights_status='DENIED' WHERE source_id=:id"),
            {"id": case.source},
        )
    for statement, params in (
        (
            _DIRECT_RUN,
            {"run": uuid4(), "source": case.source, "at": _RECEIPT, "version": "qa-admission-v1"},
        ),
        (
            _DIRECT_QUOTE,
            {
                "id": uuid4(),
                "source": case.source,
                "run": first.run_id,
                "key": "direct-old-run",
                "event_at": _T,
                "available_at": _RECEIPT,
                "received_at": _RECEIPT,
                "basis": "UNKNOWN",
                "sha": _sha("qa-direct-disabled"),
            },
        ),
        (_DIRECT_WATERMARK, {"source": case.source}),
        (
            text("UPDATE source_watermarks SET cursor='moved' WHERE source_id=:source"),
            {"source": case.source},
        ),
        (
            _DIRECT_RUN,
            {"run": uuid4(), "source": "fixture:p01", "at": _RECEIPT, "version": "p01-v1"},
        ),
    ):
        with (
            pytest.raises(DBAPIError, match="admitted source") as error,
            case.worker.begin() as conn,
        ):
            conn.execute(statement, params)
        _assert_sqlstate(error, "42501")
    assert case.counts() == (1, 1, 1)


@pytest.mark.parametrize(
    "basis,availability,offset",
    [
        ("LIVE_OBSERVED", _RECEIPT, timedelta(0)),
        ("PROVIDER_RELEASE", _T, timedelta(0)),
        ("CONSERVATIVE_ESTIMATE", _T, timedelta(0)),
        ("UNKNOWN", _T, timedelta(0)),
        ("UNKNOWN", _RECEIPT + timedelta(days=365 * 200), timedelta(days=365 * 200)),
    ],
)
def test_direct_worker_cannot_claim_historical_availability(
    case: Case, basis: str, availability: datetime, offset: timedelta
) -> None:
    first = ingest_market_batch(case.worker, case.batch(case.row()))
    with (
        pytest.raises(DBAPIError, match="receipt-only provenance") as error,
        case.worker.begin() as conn,
    ):
        conn.execute(
            _DIRECT_QUOTE,
            {
                "id": uuid4(),
                "source": case.source,
                "run": first.run_id,
                "key": "wrong-basis",
                "event_at": _T,
                "available_at": availability,
                "received_at": _RECEIPT + offset,
                "basis": basis,
                "sha": _sha("wrong-basis"),
            },
        )
    _assert_sqlstate(error, "23514")
    assert case.counts() == (1, 1, 1)


@pytest.mark.parametrize(
    "basis",
    [
        AvailabilityBasis.LIVE_OBSERVED,
        AvailabilityBasis.PROVIDER_RELEASE,
        AvailabilityBasis.CONSERVATIVE_ESTIMATE,
    ],
)
def test_historical_api_rejects_claimed_availability(case: Case, basis: AvailabilityBasis) -> None:
    with pytest.raises(MarketIngestError, match="availability"):
        ingest_market_batch(case.worker, case.batch(case.row(basis=basis)))
    assert case.counts() == (0, 0, 0)


def test_locked_version_and_watermark_scope_cannot_be_changed(case: Case) -> None:
    ingest_market_batch(case.worker, case.batch(case.row()))
    with case.admin.begin() as conn:
        conn.execute(
            text("UPDATE sources SET config_version='new-version' WHERE source_id=:id"),
            {"id": case.source},
        )
    with (
        pytest.raises(DBAPIError, match="locked source configuration") as error,
        case.worker.begin() as conn,
    ):
        conn.execute(
            _DIRECT_RUN,
            {"run": uuid4(), "source": case.source, "at": _RECEIPT, "version": "qa-admission-v1"},
        )
    _assert_sqlstate(error, "42501")
    with (
        pytest.raises(DBAPIError, match="watermark identity") as error,
        case.worker.begin() as conn,
    ):
        conn.execute(
            text("UPDATE source_watermarks SET stream_key='moved' WHERE source_id=:source"),
            {"source": case.source},
        )
    _assert_sqlstate(error, "23514")
    assert case.counts() == (1, 1, 1)


def test_revocation_serializes_with_independent_worker_transaction(case: Case) -> None:
    # Observe the actual lock dependency from a third connection rather than
    # assuming time spent waiting is proof. The worker's transaction started first.
    revoker_started = Event()

    def revoke() -> None:
        with case.admin.begin() as conn:
            conn.execute(text("SET LOCAL application_name='deepnull-qa-revoker'"))
            revoker_started.set()
            conn.execute(
                text(
                    "UPDATE sources SET enabled=false,rights_status='DENIED' WHERE source_id=:source"
                ),
                {"source": case.source},
            )

    with ThreadPoolExecutor(max_workers=1) as pool:
        with case.worker.begin() as writer:
            writer.execute(
                _DIRECT_RUN,
                {
                    "run": uuid4(),
                    "source": case.source,
                    "at": _RECEIPT,
                    "version": "qa-admission-v1",
                },
            )
            writer_pid = writer.execute(text("SELECT pg_backend_pid()")).scalar_one()
            revoker = pool.submit(revoke)
            assert revoker_started.wait(timeout=2)
            deadline = monotonic() + 3
            blocked = False
            with case.admin.connect() as observer:
                while monotonic() < deadline and not blocked:
                    observer.execute(text("SELECT pg_stat_clear_snapshot()"))
                    blocked = observer.execute(
                        text("""
                      SELECT EXISTS (SELECT FROM pg_stat_activity
                        WHERE application_name='deepnull-qa-revoker'
                          AND datname=current_database() AND :writer=ANY(pg_blocking_pids(pid)))
                    """),
                        {"writer": writer_pid},
                    ).scalar_one()
                    if not blocked:
                        sleep(0.01)
            assert blocked, "revocation did not wait for the worker commit"
            writer.execute(_DIRECT_WATERMARK, {"source": case.source})
        revoker.result(timeout=3)
    assert case.counts() == (1, 0, 1)
    with pytest.raises(DBAPIError, match="admitted source") as error, case.worker.begin() as conn:
        conn.execute(
            _DIRECT_RUN,
            {"run": uuid4(), "source": case.source, "at": _RECEIPT, "version": "qa-admission-v1"},
        )
    _assert_sqlstate(error, "42501")
    assert case.counts() == (1, 0, 1)


def test_definer_is_private_and_downgrade_refuses_authentic_db(case: Case) -> None:
    with case.worker.connect() as conn:
        access = conn.execute(
            text("""
          SELECT has_schema_privilege('deepnull_private','USAGE') AS schema_access,
            has_function_privilege(p.oid,'EXECUTE') AS callable
          FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
          WHERE n.nspname='deepnull_private' AND p.proname='require_admitted_market_source'
            AND p.prosecdef
        """)
        ).one()
        assert access.schema_access is False and access.callable is False
    config = Config(str(ROOT / "alembic.ini"))
    with pytest.raises(DBAPIError, match="Downgrade restricted"), case.admin.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "p01_0001")


def test_admitted_cli_resumes_after_partial_archive_import(
    auth_test_dbs: tuple[Engine, Engine],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    from deepnull.cli import main
    from deepnull.collectors import backfill_apply
    from deepnull.collectors.registry import load_catalog

    # Synthetic protocol test only; auth_test_dbs restricts this to an isolated database.
    archive = tmp_path / "synthetic-qa-archive.json"
    n = MAX_BATCH_ROWS + 1
    base = datetime(2024, 6, 1, 10)
    payload = json.dumps(
        [{"ts": (base + timedelta(minutes=i)).isoformat(" "), "p": "100"} for i in range(n)]
    ).encode()
    archive.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    original = load_catalog(ROOT / "configs/sources.yaml")
    pricedb = next(s for s in original.content.sources if s.source_id == "pricedb").model_dump(
        mode="json"
    )
    pricedb.update(
        rights="APPROVED_INTERNAL",
        enabled=True,
        expected_poll_seconds=1800,
        availability="LIVE_OBSERVED",
        approval_ref="qa-disposable-approval",
        terms="https://qa.invalid/synthetic-tests-only",
        evidence=[
            {
                "observed_on": "2024-06-01",
                "status": "HTTP_200",
                "payload_sha256": digest,
                "rows": n,
                "detail": "Synthetic QA envelope, not a provider evidence claim.",
            }
        ],
    )
    config_path = tmp_path / "synthetic-admission.yaml"
    config_path.write_text(json.dumps({"version": 1, "sources": [pricedb]}))
    catalog = load_catalog(config_path)
    admin, worker = auth_test_dbs
    with admin.begin() as conn:
        conn.execute(text("INSERT INTO source_groups VALUES ('tgju', 'SYNTHETIC QA ONLY', 'test')"))
        conn.execute(
            text("""
            INSERT INTO sources
            (source_id,group_id,name,config_version,enabled,rights_status,terms_url,origin_kind)
            VALUES ('pricedb','tgju','SYNTHETIC QA ONLY',:rev,true,'APPROVED',
                    'https://qa.invalid/synthetic-tests-only','AUTHENTIC')
            """),
            {"rev": catalog.sha256},
        )
        conn.execute(
            text("""
            INSERT INTO source_symbols
            (id,source_id,asset_id,provider_symbol,provider_unit,valid_from,mapping_version)
            VALUES (:id,'pricedb','GOLD_18K_IRR_PER_GRAM','geram18','IRR_PER_GRAM',:at,'v1')
            """),
            {"id": uuid4(), "at": _T},
        )
    monkeypatch.setenv("DEEPNULL_PROFILE", "test")
    monkeypatch.setenv("DEEPNULL_FIXTURE_MODE", "false")
    monkeypatch.setenv("DEEPNULL_DATABASE_URL", worker.url.render_as_string(hide_password=False))
    args = [
        "data",
        "backfill",
        "--source",
        "pricedb",
        "--input",
        str(archive),
        "--registry",
        str(config_path),
        "--expected-sha256",
        digest,
        "--apply",
    ]
    writes = 0

    def stop_after_page_one(engine: Engine, batch: MarketBatch) -> MarketIngestResult:
        nonlocal writes
        writes += 1
        if writes == 2:
            raise MarketIngestError("synthetic QA interruption after first accepted page")
        return ingest_market_batch(engine, batch)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(backfill_apply, "ingest_market_batch", stop_after_page_one)
        assert main(args) == 1
    capsys.readouterr()
    assert main(args) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["resumed_at_row"] == MAX_BATCH_ROWS
    assert receipt["inserted"] == 1 and receipt["checkpoint"] == f"v1:{n}"
    assert receipt["availability_basis"] == "UNKNOWN" and not receipt["forecast_eligible"]
    assert main(args) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["resumed_at_row"] == n and receipt["inserted"] == receipt["pages"] == 0
