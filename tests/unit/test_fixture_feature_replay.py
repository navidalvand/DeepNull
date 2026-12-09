"""Focused no-network checks of the bounded fixture replay reader."""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import Engine, create_engine, make_url
from sqlalchemy.exc import SQLAlchemyError

from deepnull.domain.assets import Asset
from deepnull.domain.observations import AvailabilityBasis, DataOrigin, Quality, QuoteKind
from deepnull.storage import fixture_feature_replay as replay
from deepnull.storage.jobs import JobStoreError

_GOLD = Asset.GOLD_18K_IRR_PER_GRAM
_USD = Asset.USD_IRR_FREE
_SOURCE = "fixture:replay-qa"
_SCOPES = ((_GOLD, _SOURCE),)
_CUTOFF = datetime(2025, 1, 1, tzinfo=UTC)
_BEFORE = _CUTOFF - timedelta(minutes=30)


def _record(**changes: object) -> dict[str, object]:
    return {
        "asset_id": _GOLD.value,
        "source_id": _SOURCE,
        "event_key": "base",
        "revision": 1,
        "event_at": _BEFORE,
        "ingested_at": _BEFORE,
        "available_at": _BEFORE,
        "availability_basis": "LIVE_OBSERVED",
        "raw_value": Decimal("10000.1234567891"),
        "raw_unit": "TMN_PER_GRAM",
        "price": Decimal("100001.2345678910"),
        "price_unit": "IRR_PER_GRAM",
        "payload_hash": "a" * 64,
        "quality": "VALID",
        "kind": "QUOTE",
        **changes,
    }


class _Rows:
    def __init__(self, contents: list[object]) -> None:
        self.contents = contents

    def scalars(self) -> "_Rows":
        return self

    def mappings(self) -> "_Rows":
        return self

    def all(self) -> list[object]:
        return self.contents


class _Database:
    def __init__(
        self,
        sources: list[str] | None = None,
        rows: list[dict[str, object]] | None = None,
        fail_sql: bool = False,
    ) -> None:
        self.sources = [_SOURCE] if sources is None else sources
        self.rows = [_record()] if rows is None else rows
        self.log: list[tuple[str, object]] = []
        self.fail_sql = fail_sql

    def connect(self) -> "_Database":
        self.log.append(("open", None))
        return self

    def __enter__(self) -> "_Database":
        return self

    def __exit__(self, *details: object) -> None:
        self.log.append(("close", None))

    def execution_options(self, *, isolation_level: str) -> "_Database":
        self.log.append(("isolation", isolation_level))
        return self

    @contextmanager
    def begin(self):
        self.log.append(("begin", None))
        try:
            yield None
        finally:
            self.log.append(("end", None))

    def exec_driver_sql(self, statement: str) -> None:
        self.log.append(("control", statement))

    def execute(self, statement, parameters) -> _Rows:
        self.log.append((str(statement), parameters))
        if self.fail_sql:
            raise SQLAlchemyError("Untrusted database error detail")
        if statement is replay._ADMITTED_SOURCES:
            return _Rows(self.sources)
        assert statement is replay._OBSERVATIONS
        return _Rows(self.rows)

    def dispose(self) -> None:
        self.log.append(("dispose", None))


@pytest.fixture
def worker():
    engine = create_engine("postgresql+psycopg://deepnull_worker@127.0.0.1/deepnull_fixture")
    try:
        yield engine
    finally:
        engine.dispose()


def _attach(
    monkeypatch: pytest.MonkeyPatch,
    database: _Database,
    *,
    at: datetime = _CUTOFF,
    attestation_error: bool = False,
) -> None:
    def make(url, *, dedicated: bool) -> _Database:
        assert dedicated is True and url.port == 5432 and url.database == "deepnull_fixture"
        return database

    def attest(conn: _Database) -> datetime:
        assert conn is database
        assert ("control", "SET TRANSACTION READ ONLY") in database.log
        database.log.append(("attest", None))
        if attestation_error:
            raise JobStoreError("Untrusted backend identity detail")
        return at

    monkeypatch.setattr(replay, "make_engine", make)
    monkeypatch.setattr(replay, "_fixture_scheduler_clock", attest)


def test_one_typed_read_retains_predecessor_moved_event_and_quality(
    worker: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PGPORT", "6543")
    database = _Database(
        rows=[
            _record(),
            _record(
                revision=2,
                event_at=_CUTOFF + timedelta(minutes=1),
                available_at=_CUTOFF,
                ingested_at=_CUTOFF,
                availability_basis="UNKNOWN",
                quality="QUARANTINED",
                kind="TRADE",
                payload_hash="b" * 64,
            ),
            _record(
                asset_id=_USD.value,
                event_key="fx",
                raw_value=Decimal("2.75"),
                raw_unit="IRR_PER_USD",
                price=Decimal("2.750"),
                price_unit="IRR_PER_USD",
                quality="CONFLICT",
            ),
        ]
    )
    _attach(monkeypatch, database)
    got = replay.read_fixture_feature_observations(
        worker, scopes=(*_SCOPES, (_USD, _SOURCE)), cutoff=_CUTOFF
    )
    assert [row.revision for row in got] == [1, 2, 1]
    first, moved, fx = got
    assert first.price == Decimal("100001.2345678910")
    assert moved.event_at > _CUTOFF and moved.available_at == _CUTOFF
    assert (moved.quality, moved.kind, moved.basis) == (
        Quality.QUARANTINED,
        QuoteKind.TRADE,
        AvailabilityBasis.UNKNOWN,
    )
    assert fx.quality is Quality.CONFLICT and all(row.origin is DataOrigin.FIXTURE for row in got)
    assert all(row.available_at.tzinfo is UTC for row in got)
    assert database.log[:4] == [
        ("open", None),
        ("isolation", "REPEATABLE READ"),
        ("begin", None),
        ("control", "SET TRANSACTION READ ONLY"),
    ]
    assert database.log[-3:] == [("end", None), ("close", None), ("dispose", None)]
    assert database.log.count(("attest", None)) == 1
    assert (str(replay._ADMITTED_SOURCES), {"source_ids": [_SOURCE]}) in database.log
    assert (
        str(replay._OBSERVATIONS),
        {
            "assets": [_GOLD.value, _USD.value],
            "sources": [_SOURCE, _SOURCE],
            "cutoff": _CUTOFF,
        },
    ) in database.log
    sql = " ".join(str(replay._OBSERVATIONS).split())
    predicate = sql.split(" WHERE ")[1].split(" ) AS bounded")[0]
    assert predicate == "o.available_at<=CAST(:cutoff AS timestamptz)"
    assert 'bounded.event_key COLLATE "C",bounded.revision LIMIT 50001' in sql
    assert "CASE WHEN pg_catalog.octet_length(o.event_key)<=512 THEN o.event_key END" in sql
    for unit_column in ("raw_unit", "price_unit"):
        assert (
            f"CASE WHEN pg_catalog.octet_length(o.{unit_column})<=32 THEN o.{unit_column} END"
            in sql
        )
    for marker in ("s.origin_kind='FIXTURE'", "s.rights_status='FIXTURE'", "s.enabled"):
        assert marker in str(replay._ADMITTED_SOURCES)


@pytest.mark.parametrize(
    ("scopes", "cutoff"),
    [
        ((), _CUTOFF),
        (_SCOPES * 5, _CUTOFF),
        ((*_SCOPES, (_GOLD, "fixture:other")), _CUTOFF),
        (((_GOLD, "Fixture:something"),), _CUTOFF),
        (((_GOLD.value, _SOURCE),), _CUTOFF),
        (((_GOLD, "licensed-market"),), _CUTOFF),
        (_SCOPES, _CUTOFF.replace(tzinfo=None)),
        (_SCOPES, _CUTOFF.astimezone(timezone(timedelta(hours=3, minutes=30)))),
    ],
)
def test_invalid_scope_and_non_utc_cutoff_are_rejected_without_io(
    worker: Engine, monkeypatch: pytest.MonkeyPatch, scopes, cutoff
) -> None:
    monkeypatch.setattr(replay, "make_engine", lambda *a, **k: pytest.fail("engine constructed"))
    with pytest.raises(replay.FixtureFeatureReplayError):
        replay.read_fixture_feature_observations(worker, scopes=scopes, cutoff=cutoff)


@pytest.mark.parametrize(
    ("dsn", "ambient"),
    [
        ("postgresql+psycopg://deepnull_worker@127.0.0.1/deepnull", None),
        ("postgresql+psycopg://deepnull_migrate@127.0.0.1/deepnull_fixture", None),
        ("postgresql+psycopg://deepnull_worker@localhost/deepnull_fixture", None),
        ("postgresql+psycopg://deepnull_worker@127.0.0.1/deepnull_fixture?sslmode=require", None),
        ("postgresql+psycopg://deepnull_worker@127.0.0.1/deepnull_fixture", "PGHOSTADDR"),
        ("postgresql+psycopg://deepnull_worker@127.0.0.1/deepnull_fixture", "PGSERVICE"),
        ("postgresql+psycopg://deepnull_worker@127.0.0.1/deepnull_fixture", "PGSERVICEFILE"),
    ],
)
def test_guarded_local_fixture_transport_is_required_before_connect(
    monkeypatch: pytest.MonkeyPatch, dsn: str, ambient: str | None
) -> None:
    if ambient is not None:
        monkeypatch.setenv(ambient, "")
    monkeypatch.setattr(replay, "make_engine", lambda *a, **k: pytest.fail("engine constructed"))
    with pytest.raises(replay.FixtureFeatureReplayError, match="dedicated local fixture worker"):
        replay.read_fixture_feature_observations(
            SimpleNamespace(url=make_url(dsn)), scopes=_SCOPES, cutoff=_CUTOFF
        )


@pytest.mark.parametrize(
    ("sources", "now", "attest_error", "sql_error", "message"),
    [
        ([], _CUTOFF, False, False, "enabled and have fixture rights"),
        ([_SOURCE], _BEFORE, False, False, "cannot be in the future"),
        ([_SOURCE], _CUTOFF, True, False, "could not be verified"),
        ([_SOURCE], _CUTOFF, False, True, "could not be verified"),
    ],
)
def test_fails_closed_before_observation_read_and_disposes(
    worker: Engine,
    monkeypatch: pytest.MonkeyPatch,
    sources: list[str],
    now: datetime,
    attest_error: bool,
    sql_error: bool,
    message: str,
) -> None:
    database = _Database(sources, fail_sql=sql_error)
    _attach(monkeypatch, database, at=now, attestation_error=attest_error)
    with pytest.raises(replay.FixtureFeatureReplayError, match=message) as err:
        replay.read_fixture_feature_observations(worker, scopes=_SCOPES, cutoff=_CUTOFF)
    assert err.value.__suppress_context__ is (attest_error or sql_error)
    assert not any(statement == str(replay._OBSERVATIONS) for statement, _ in database.log)
    assert database.log[-1] == ("dispose", None)


@pytest.mark.parametrize(
    "malformed",
    [
        {"source_id": "fixture:neighbor"},
        {"revision": True},
        {"available_at": _CUTOFF + timedelta(seconds=1)},
        {"availability_basis": "GUESS"},
        {"event_at": "2025-01-01T00:00:00Z"},
        {"event_key": 1},
        {"event_key": None},  # DB projection of an oversized key, not an omitted revision
        {"event_key": "é" * 257},
        {"raw_unit": None},  # DB projection of an oversized unit
        {"raw_value": "10000.1234567891"},
        {"price_unit": "TMN_PER_GRAM"},
        {"price": Decimal("100001.2345678911")},
        {"price": Decimal("NaN")},
    ],
)
def test_invalid_persisted_row_is_a_fixed_refusal_not_partial_data(
    worker: Engine, monkeypatch: pytest.MonkeyPatch, malformed: dict[str, object]
) -> None:
    database = _Database(rows=[_record(), _record(**malformed)])
    _attach(monkeypatch, database)
    with pytest.raises(replay.FixtureFeatureReplayError, match="could not be verified"):
        replay.read_fixture_feature_observations(worker, scopes=_SCOPES, cutoff=_CUTOFF)
    assert database.log[-1] == ("dispose", None)


def test_empty_permitted_scope_and_hard_row_lookahead(
    worker: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _attach(monkeypatch, _Database(rows=[]))
    assert replay.read_fixture_feature_observations(worker, scopes=_SCOPES, cutoff=_CUTOFF) == ()
    bulk = _Database(rows=[_record()] * 50_001)
    _attach(monkeypatch, bulk)
    monkeypatch.setattr(replay, "_to_observation", lambda *a, **k: pytest.fail("lookahead read"))
    with pytest.raises(replay.FixtureFeatureReplayError, match="exceeded the row bound"):
        replay.read_fixture_feature_observations(worker, scopes=_SCOPES, cutoff=_CUTOFF)
    assert bulk.log[-1] == ("dispose", None)
