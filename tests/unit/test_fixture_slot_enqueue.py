"""Fixture queue handoff policy without a runtime or caller-controlled clock."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import URL, Engine, create_engine

from deepnull.domain.assets import Asset
from deepnull.domain.observations import DataOrigin
from deepnull.features.calendar import CalendarVersion, MarketCalendar, MarketSession, SessionState
from deepnull.operations import fixture_slot_enqueue as app
from deepnull.operations.slot_plan import PlanState
from deepnull.policy.quality import VerifiedCadence
from deepnull.storage import jobs
from deepnull.storage.jobs import JobErrorCode, JobRun, JobState, JobStoreError, JobType
from deepnull.storage.postgres import make_engine

_GOLD = Asset.GOLD_18K_IRR_PER_GRAM
_SOURCE = "fixture:slot-enqueue-qa"
_CUTOFF = datetime(2025, 1, 1, 6, tzinfo=UTC)
_SCOPE = f"fixture:forecast:{_GOLD.value}:g30"
_CADENCE = VerifiedCadence(grid_minutes=30, anchor=_CUTOFF, approval_sha256="a" * 64)


def _calendar(state: SessionState = SessionState.OPEN) -> MarketCalendar:
    return MarketCalendar(
        (
            CalendarVersion(
                version="fixture-slot-enqueue-qa",
                known_at=_CUTOFF - timedelta(days=1),
                origin=DataOrigin.FIXTURE,
                sessions=(
                    MarketSession(
                        asset=_GOLD,
                        source_id=_SOURCE,
                        starts_at=_CUTOFF - timedelta(hours=1),
                        ends_at=_CUTOFF + timedelta(hours=2),
                        state=state,
                    ),
                ),
            ),
        )
    )


class _Scheduler:
    def __init__(self, offset: timedelta, job_state: JobState = JobState.QUEUED) -> None:
        self.offset = offset
        self.job_state = job_state
        self.calls: list[tuple[JobType, str, datetime, datetime, int]] = []

    def fixture_database_now(self) -> datetime:
        return _CUTOFF + self.offset

    def enqueue(
        self, kind: JobType, scope: str, instant: datetime, deadline: datetime, *, max_attempts: int
    ) -> JobRun:
        self.calls.append((kind, scope, instant, deadline, max_attempts))
        expired = self.job_state is JobState.MISSED
        return JobRun(
            job_id=uuid4(),
            job_key="fixture-queue-result",
            job_type=kind,
            scope_key=scope,
            scheduled_at=instant,
            deadline_at=deadline,
            state=self.job_state,
            generation=0,
            attempt=0,
            max_attempts=max_attempts,
            owner=None,
            lease_until=None,
            next_retry_at=None,
            error_code=JobErrorCode.DEADLINE_EXCEEDED if expired else None,
            finished_at=deadline if expired else None,
            duration_ms=None,
        )


def _use_scheduler(patch: pytest.MonkeyPatch, scheduler: _Scheduler | None) -> None:
    @contextmanager
    def locked(engine: Engine, *, fixture_only: bool) -> Iterator[_Scheduler | None]:
        assert engine.url.database == "deepnull_fixture" and fixture_only is True
        yield scheduler

    patch.setattr(app, "scheduler_connection", locked)


@pytest.fixture
def worker() -> Iterator[Engine]:
    engine = make_engine("postgresql+psycopg://deepnull_worker@127.0.0.1/deepnull_fixture")
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.mark.parametrize("db_state", [JobState.QUEUED, JobState.MISSED])
def test_one_exact_handoff_keeps_observed_store_status(
    worker: Engine, monkeypatch: pytest.MonkeyPatch, db_state: JobState
) -> None:
    scheduler = _Scheduler(timedelta(seconds=3), db_state)
    _use_scheduler(monkeypatch, scheduler)
    result = app.enqueue_fixture_forecast_at(
        worker,
        cutoff=_CUTOFF,
        cadence=_CADENCE,
        fixture_calendar=_calendar(),
        fixture_source_id=_SOURCE,
    )
    assert result.status == "RECORDED"
    assert result.job is not None and result.job.state is db_state
    assert result.plan is not None and result.plan.state is PlanState.PENDING
    assert result.plan.target_at == _CUTOFF + timedelta(hours=1)
    assert scheduler.calls == [
        (
            JobType.FORECAST_SLOT,
            _SCOPE,
            _CUTOFF,
            _CUTOFF + timedelta(seconds=30),
            1,
        )
    ]


@pytest.mark.parametrize(
    ("offset", "state", "expected"),
    [
        (timedelta(microseconds=-1), SessionState.OPEN, PlanState.UPCOMING),
        (timedelta(seconds=30), SessionState.OPEN, PlanState.MISSED),
        (timedelta(days=5), SessionState.OPEN, PlanState.MISSED),
        (timedelta(seconds=3), SessionState.CLOSED, PlanState.MARKET_CLOSED),
        (timedelta(seconds=3), SessionState.UNKNOWN, PlanState.SESSION_UNKNOWN),
    ],
)
def test_never_enqueues_a_nonpending_plan(
    worker: Engine,
    monkeypatch: pytest.MonkeyPatch,
    offset: timedelta,
    state: SessionState,
    expected: PlanState,
) -> None:
    scheduler = _Scheduler(offset)
    _use_scheduler(monkeypatch, scheduler)
    result = app.enqueue_fixture_forecast_at(
        worker,
        cutoff=_CUTOFF,
        cadence=_CADENCE,
        fixture_calendar=_calendar(state),
        fixture_source_id=_SOURCE,
    )
    assert result.status == "NOT_PENDING"
    assert result.plan is not None and result.plan.state is expected and result.job is None
    assert scheduler.calls == []


def test_busy_scheduler_reports_no_plan_or_claim(
    worker: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_scheduler(monkeypatch, None)
    assert app.enqueue_fixture_forecast_at(
        worker,
        cutoff=_CUTOFF,
        cadence=_CADENCE,
        fixture_calendar=_calendar(),
        fixture_source_id=_SOURCE,
    ) == app.FixtureSlotEnqueueResult("SCHEDULER_BUSY")


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+psycopg://deepnull_worker@127.0.0.1/deepnull",
        "postgresql+psycopg://deepnull_worker@127.0.0.1/deepnull_collectcheck_qa",
        "postgresql+psycopg://deepnull_api@127.0.0.1/deepnull_fixture",
        "postgresql+psycopg://deepnull_migrate@127.0.0.1/deepnull_fixture",
        "postgresql+psycopg://deepnull_worker@example.invalid/deepnull_fixture",
        "postgresql+psycopg://deepnull_worker@localhost/deepnull_fixture",
    ],
)
def test_rejects_unauthorized_urls_without_opening_a_session(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.setattr(app, "scheduler_connection", lambda *a, **kw: pytest.fail("I/O occurred"))
    engine = make_engine(url)
    try:
        with pytest.raises(app.FixtureSlotEnqueueError, match="dedicated local fixture worker"):
            app.enqueue_fixture_forecast_at(
                engine,
                cutoff=_CUTOFF,
                cadence=_CADENCE,
                fixture_calendar=_calendar(),
                fixture_source_id=_SOURCE,
            )
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("cutoff", "source", "delay"),
    [
        (_CUTOFF + timedelta(seconds=1), _SOURCE, timedelta(seconds=30)),
        (_CUTOFF + timedelta(minutes=1), _SOURCE, timedelta(seconds=30)),
        (_CUTOFF.replace(tzinfo=None), _SOURCE, timedelta(seconds=30)),
        (_CUTOFF, "Fixture:case-not-canonical", timedelta(seconds=30)),
        (_CUTOFF, "provider", timedelta(seconds=30)),
        (_CUTOFF, _SOURCE, timedelta()),
        (_CUTOFF, _SOURCE, timedelta(seconds=61)),
    ],
)
def test_rejects_noncanonical_cutoff_phase_source_or_delay_before_io(
    worker: Engine, monkeypatch: pytest.MonkeyPatch, cutoff: datetime, source: str, delay: timedelta
) -> None:
    monkeypatch.setattr(app, "scheduler_connection", lambda *a, **kw: pytest.fail("I/O occurred"))
    with pytest.raises(app.FixtureSlotEnqueueError):
        app.enqueue_fixture_forecast_at(
            worker,
            cutoff=cutoff,
            cadence=_CADENCE,
            fixture_calendar=_calendar(),
            fixture_source_id=source,
            max_issue_delay=delay,
        )


@pytest.mark.parametrize(
    ("query", "port", "database", "ambient"),
    [
        ({"sslmode": "require"}, 5432, "deepnull_fixture", None),
        ({"hostaddr": "127.0.0.1"}, 5432, "deepnull_fixture", None),
        ({}, 0, "deepnull_fixture", None),
        ({}, 65536, "deepnull_fixture", None),
        ({}, 5432, "deepnull_test_" + "x" * 50, None),  # exactly 64 UTF-8 bytes
        ({}, 5432, "deepnull_fixture", "PGHOSTADDR"),
        ({}, 5432, "deepnull_fixture", "PGSERVICE"),
        ({}, 5432, "deepnull_fixture", "PGSERVICEFILE"),
    ],
)
def test_perimeter_refuses_before_engine_construction_or_connect(
    monkeypatch: pytest.MonkeyPatch,
    query: dict[str, str],
    port: int,
    database: str,
    ambient: str | None,
) -> None:
    if ambient is not None:
        monkeypatch.setenv(ambient, "")  # presence alone is refused
    url = URL.create(
        "postgresql+psycopg",
        username="deepnull_worker",
        host="127.0.0.1",
        port=port,
        database=database,
        query=query,
    )
    engine = create_engine(url, creator=lambda: pytest.fail("socket opened"))
    monkeypatch.setattr(jobs, "make_engine", lambda *a, **kw: pytest.fail("engine constructed"))
    try:
        with (
            pytest.raises(
                JobStoreError, match=r"^A dedicated local fixture worker database is required$"
            ),
            jobs.scheduler_connection(engine, fixture_only=True),
        ):
            pytest.fail("scheduler session entered")
        with pytest.raises(
            app.FixtureSlotEnqueueError,
            match=r"^A dedicated local fixture worker database is required$",
        ):
            app.enqueue_fixture_forecast_at(
                engine,
                cutoff=_CUTOFF,
                cadence=_CADENCE,
                fixture_calendar=_calendar(),
                fixture_source_id=_SOURCE,
            )
    finally:
        engine.dispose()


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "db"])
def test_literal_fixture_endpoint_pins_libpq_default_port(
    worker: Engine, monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    # Scripted transport boundary; no connection and no daemon are established.
    target = create_engine(worker.url.set(host=host))

    class _Observed(Exception):
        pass

    def before_connect(url: URL, *, dedicated: bool) -> None:
        assert dedicated and url.host == host and url.port == 5432
        raise _Observed

    monkeypatch.setenv("PGPORT", "6543")
    monkeypatch.setattr(jobs, "make_engine", before_connect)
    try:
        with pytest.raises(_Observed), jobs.scheduler_connection(target, fixture_only=True):
            pytest.fail("opened a socket")
    finally:
        target.dispose()


def test_ordinary_scheduler_transport_remains_separate(
    worker: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Observed(Exception):
        pass

    def before_connect(url: URL, *, dedicated: bool) -> None:
        assert dedicated is True and url == worker.url and url.port is None
        raise _Observed

    monkeypatch.setenv("PGHOSTADDR", "")
    monkeypatch.setattr(jobs, "make_engine", before_connect)
    with pytest.raises(_Observed), jobs.scheduler_connection(worker):
        pytest.fail("opened a socket")
