"""Test the fixture claim boundary without opening a socket or real transaction."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import URL, Engine, create_engine
from sqlalchemy.exc import MultipleResultsFound, SQLAlchemyError
from sqlalchemy.sql.elements import TextClause

from deepnull.domain.assets import Asset
from deepnull.domain.observations import DataOrigin
from deepnull.operations import fixture_slot_lease as app
from deepnull.operations.fixture_slot_enqueue import FixtureSlotEnqueueResult
from deepnull.operations.slot_plan import PlannedSlot, PlanState
from deepnull.storage.jobs import JobRun, JobState, JobStoreError, JobType

_CUTOFF = datetime(2025, 1, 1, 6, tzinfo=UTC)
_DEADLINE = _CUTOFF + timedelta(seconds=30)
_CHECKED = _CUTOFF + timedelta(seconds=2)
_STARTED = _CUTOFF + timedelta(seconds=3)
_SCOPE = "fixture:forecast:GOLD_18K_IRR_PER_GRAM:g30"
_QUEUE = "deepnull_test_queue_qa"
_MARKER = "PRIVATE_CREDENTIAL_OR_BACKEND_DETAIL"


def _engine(**changes: Any) -> Engine:
    url = URL.create(
        "postgresql+psycopg", username="deepnull_worker", host="127.0.0.1", database=_QUEUE
    ).set(**changes)
    # Accept only the URL from this object, never custom connection behavior.
    return create_engine(url, creator=lambda: pytest.fail("original connection creator was used"))


def _queued() -> FixtureSlotEnqueueResult:
    return FixtureSlotEnqueueResult(
        "RECORDED",
        PlannedSlot(
            DataOrigin.FIXTURE,
            Asset.GOLD_18K_IRR_PER_GRAM,
            30,
            _CUTOFF,
            _CUTOFF + timedelta(hours=1),
            _DEADLINE,
            PlanState.PENDING,
            "a" * 64,
            "fixture-qa",
            "b" * 64,
            "b" * 64,
        ),
        JobRun(
            uuid4(),
            f"forecast_slot:{_SCOPE}:1735711200.000000",
            JobType.FORECAST_SLOT,
            _SCOPE,
            _CUTOFF,
            _DEADLINE,
            JobState.QUEUED,
            0,
            0,
            1,
            None,
            None,
            None,
            None,
            None,
            None,
        ),
    )


class _ClaimConnection:
    def __init__(self, candidate: JobRun) -> None:
        self.candidate = candidate
        self.overrides: dict[str, object] = {}
        self.refuse = False
        self.duplicate = False
        self.query_error: Exception | None = None
        self.calls: list[dict[str, Any]] = []
        self.clock_calls = 0
        self.active = False
        self.pinned: URL | None = None

    def execute(self, statement: TextClause, parameters: dict[str, Any]) -> "_Query":
        assert self.active and self.clock_calls == 1
        assert "deepnull_job_api.claim_fixture_forecast_slot(" in statement.text
        assert "deepnull_job_api.claim_job(" not in statement.text
        assert parameters == {
            "job_id": self.candidate.job_id,
            "scope": _SCOPE,
            "cutoff": _CUTOFF,
            "deadline": _DEADLINE,
            "owner": parameters["owner"],
            "seconds": parameters["seconds"],
        }
        assert isinstance(parameters["owner"], UUID) and parameters["owner"].int != 0
        self.calls.append(parameters)
        if self.query_error is not None:
            raise self.query_error
        expiry = min(_DEADLINE, _STARTED + timedelta(seconds=parameters["seconds"]))
        row: dict[str, object] = {
            "job_id": self.candidate.job_id,
            "job_key": self.candidate.job_key,
            "job_type": "forecast_slot",
            "scope_key": _SCOPE,
            "scheduled_at": _CUTOFF,
            "deadline_at": _DEADLINE,
            "state": "RUNNING",
            "generation": 1,
            "attempt": 1,
            "max_attempts": 1,
            "owner": parameters["owner"],
            "started_at": _STARTED,
            "lease_until": expiry,
            "next_retry_at": None,
            "error_code": None,
            "finished_at": None,
            "duration_ms": None,
            "completion_fence_at": expiry,
        }
        row.update(self.overrides)
        return _Query(row if not self.refuse else None, self.duplicate)


class _Query:
    def __init__(self, row: dict[str, object] | None, duplicate: bool) -> None:
        self.row = row
        self.duplicate = duplicate

    def mappings(self) -> "_Query":
        return self

    def one_or_none(self) -> dict[str, object] | None:
        if self.duplicate:
            raise MultipleResultsFound(_MARKER)
        return self.row


class _Dedicated:
    def __init__(self, candidate: JobRun) -> None:
        self.conn = _ClaimConnection(candidate)
        self.committed = False
        self.rolled_back = False
        self.disposed = False
        self.undef_commit: Exception | None = None
        self.auth_error: Exception | None = None

    def factory(self, url: URL, *, dedicated: bool) -> "_Dedicated":
        assert dedicated and self.conn.pinned is None
        assert url.host in ("127.0.0.1", "::1", "db")
        assert (
            url.database == _QUEUE and type(url.port) is int and url.username == "deepnull_worker"
        )
        self.conn.pinned = url
        return self

    def clock(self, conn: _ClaimConnection) -> datetime:
        assert conn is self.conn and conn.active and not conn.calls
        conn.clock_calls += 1
        if self.auth_error is not None:
            raise self.auth_error
        return _CHECKED

    @contextmanager
    def begin(self) -> Iterator[_ClaimConnection]:
        self.conn.active = True
        try:
            yield self.conn
        except BaseException:
            self.rolled_back = True
            raise
        else:
            if self.undef_commit is not None:
                raise self.undef_commit
            self.committed = True
        finally:
            self.conn.active = False

    def dispose(self) -> None:
        assert not self.conn.active
        self.disposed = True


def _wire(patch: pytest.MonkeyPatch, receipt: FixtureSlotEnqueueResult) -> _Dedicated:
    assert receipt.job is not None
    db = _Dedicated(receipt.job)
    patch.setattr(app, "make_engine", db.factory)
    patch.setattr(app, "_fixture_scheduler_clock", db.clock)
    return db


@pytest.fixture(autouse=True)
def _isolated_libpq(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize(
    ("host", "port", "lease_seconds", "expiry"),
    [
        ("127.0.0.1", None, 1, _STARTED + timedelta(seconds=1)),
        ("::1", 55432, 15, _STARTED + timedelta(seconds=15)),
        ("db", 5432, 300, _DEADLINE),
    ],
)
def test_returns_only_exact_committed_test_confirmation(
    monkeypatch: pytest.MonkeyPatch,
    host: str,
    port: int | None,
    lease_seconds: int,
    expiry: datetime,
) -> None:
    queued = _queued()
    db = _wire(monkeypatch, queued)
    result = app.claim_fixture_forecast_lease(
        _engine(host=host, port=port), queued, lease_seconds=lease_seconds
    )
    assert db.committed and db.disposed and not db.rolled_back
    assert db.conn.pinned is not None and db.conn.pinned.port == (port or 5432)
    assert len(db.conn.calls) == 1 and db.conn.calls[0]["seconds"] == lease_seconds
    assert queued.job is not None
    assert result == app.FixtureSlotLeaseReceipt(
        queued.job.job_id, _CUTOFF, _DEADLINE, _STARTED, expiry
    )
    assert not hasattr(result, "owner") and not hasattr(result, "fence")


@pytest.mark.parametrize(
    ("change", "ambient"),
    [
        ({"database": "deepnull_fixture"}, None),
        ({"database": "deepnull_test"}, None),
        ({"database": "deepnull_test_orphan"}, None),
        ({"database": "deepnull_test_queue_"}, None),
        ({"database": "deepnull_test_queue__qa"}, None),
        ({"database": "deepnull_collectcheck_qa"}, None),
        ({"database": "deepnull_test_queue_" + "x" * 45}, None),
        ({"username": "deepnull_migrate"}, None),
        ({"username": "deepnull_api"}, None),
        ({"host": "localhost"}, None),
        ({"host": "external.invalid"}, None),
        ({"port": 0}, None),
        ({"query": {"hostaddr": "192.0.2.0"}}, None),
        ({"query": {"sslmode": "require"}}, None),
        ({}, "PGSERVICE"),
        ({}, "PGSERVICEFILE"),
        ({}, "PGHOSTADDR"),
    ],
)
def test_transport_is_refused_without_factory(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, Any], ambient: str | None
) -> None:
    monkeypatch.setattr(app, "make_engine", lambda *_a, **_kw: pytest.fail("connected"))
    if ambient:
        monkeypatch.setenv(ambient, "")
    with pytest.raises(app.FixtureSlotLeaseError, match="local fixture test-queue"):
        app.claim_fixture_forecast_lease(_engine(**change), _queued())


@pytest.mark.parametrize(
    ("region", "field", "invalid"),
    [
        ("receipt", "status", "NOT_PENDING"),
        ("receipt", "status", "SCHEDULER_BUSY"),
        ("receipt", "job", None),
        ("receipt", "plan", None),
        ("plan", "origin", DataOrigin.OBSERVED),
        ("plan", "state", PlanState.MISSED),
        ("plan", "asset", Asset.USD_IRR_FREE),
        ("plan", "grid_minutes", 7),
        ("plan", "cutoff", _CUTOFF.replace(tzinfo=None)),
        ("plan", "cutoff", _CUTOFF.astimezone(timezone(timedelta(hours=1)))),
        ("plan", "cutoff", _CUTOFF + timedelta(microseconds=1)),
        ("plan", "target_at", _CUTOFF + timedelta(minutes=61)),
        ("plan", "deadline_at", _CUTOFF),
        ("plan", "deadline_at", _CUTOFF + timedelta(seconds=61)),
        ("job", "job_id", UUID(int=0)),
        ("job", "job_key", "x" * 161),
        ("job", "job_key", "fixture:bad\nvalue"),
        ("job", "job_type", JobType.MAINTENANCE),
        ("job", "scope_key", _SCOPE.replace("g30", "g15")),
        ("job", "scope_key", "fixture:forecast:GOLD_18K_IRR_PER_GRAM:g30:extra"),
        ("job", "scheduled_at", _CUTOFF + timedelta(minutes=1)),
        ("job", "deadline_at", _DEADLINE + timedelta(seconds=1)),
        ("job", "state", JobState.MISSED),
        ("job", "state", JobState.RUNNING),
        ("job", "state", JobState.RETRY),
        ("job", "generation", False),
        ("job", "generation", 1),
        ("job", "attempt", False),
        ("job", "attempt", 1),
        ("job", "max_attempts", True),
        ("job", "max_attempts", 2),
        ("job", "owner", uuid4()),
        ("job", "duration_ms", 0),
    ],
)
def test_malformed_or_non_initial_queue_receipt_never_opens_database(
    monkeypatch: pytest.MonkeyPatch, region: str, field: str, invalid: object
) -> None:
    queued = _queued()
    if region == "receipt":
        candidate = replace(queued, **{field: invalid})
    else:
        value = getattr(queued, region)
        candidate = replace(queued, **{region: replace(value, **{field: invalid})})
    monkeypatch.setattr(app, "make_engine", lambda *_a, **_kw: pytest.fail("connected"))
    with pytest.raises(app.FixtureSlotLeaseError):
        app.claim_fixture_forecast_lease(_engine(), candidate)


@pytest.mark.parametrize("seconds", [True, False, 0, 301, 1.0, "1"])
def test_strict_lease_duration_bound(monkeypatch: pytest.MonkeyPatch, seconds: Any) -> None:
    monkeypatch.setattr(app, "make_engine", lambda *_a, **_kw: pytest.fail("connected"))
    with pytest.raises(app.FixtureSlotLeaseError, match="one to 300"):
        app.claim_fixture_forecast_lease(_engine(), _queued(), lease_seconds=seconds)


@pytest.mark.parametrize(
    ("name", "bad"),
    [
        ("job_id", uuid4()),
        ("job_key", "forecast:other"),
        ("job_type", "maintenance"),
        ("scope_key", _SCOPE.replace("g30", "g15")),
        ("scheduled_at", _CUTOFF + timedelta(seconds=1)),
        ("deadline_at", _DEADLINE + timedelta(seconds=1)),
        ("state", "RETRY"),
        ("generation", True),
        ("generation", 2),
        ("attempt", 0),
        ("max_attempts", 2),
        ("owner", uuid4()),
        ("started_at", _CHECKED - timedelta(microseconds=1)),
        ("started_at", _DEADLINE),
        ("lease_until", _DEADLINE + timedelta(seconds=1)),
        ("lease_until", None),
        ("next_retry_at", _CHECKED),
        ("error_code", "TRANSIENT"),
        ("finished_at", _CHECKED),
        ("duration_ms", 0),
        ("completion_fence_at", None),
        ("completion_fence_at", _DEADLINE),
    ],
)
def test_invalid_response_rolls_back_before_receipt(
    monkeypatch: pytest.MonkeyPatch, name: str, bad: object
) -> None:
    queued = _queued()
    db = _wire(monkeypatch, queued)
    db.conn.overrides[name] = bad
    with pytest.raises(app.FixtureSlotLeaseError):
        app.claim_fixture_forecast_lease(_engine(), queued)
    assert db.rolled_back and db.disposed and not db.committed
    assert len(db.conn.calls) == 1


def test_no_exact_claim_returns_none_and_never_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    queued = _queued()
    db = _wire(monkeypatch, queued)
    db.conn.refuse = True
    assert app.claim_fixture_forecast_lease(_engine(), queued) is None
    assert len(db.conn.calls) == 1 and db.committed and db.disposed and not db.rolled_back


@pytest.mark.parametrize("where", ["attestation", "query", "row_count", "commit"])
def test_transport_ambiguity_never_retries_or_exposes_driver_data(
    monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    queued = _queued()
    db = _wire(monkeypatch, queued)
    if where == "attestation":
        db.auth_error = JobStoreError(_MARKER)
    elif where == "query":
        db.conn.query_error = SQLAlchemyError(_MARKER)
    elif where == "row_count":
        db.conn.duplicate = True
    else:
        db.undef_commit = SQLAlchemyError(_MARKER)
    with pytest.raises(app.FixtureSlotLeaseError, match="not verified; inspect") as refused:
        app.claim_fixture_forecast_lease(_engine(), queued)
    assert _MARKER not in str(refused.value) and refused.value.__suppress_context__
    assert len(db.conn.calls) == (0 if where == "attestation" else 1)
    assert db.disposed and not db.committed
