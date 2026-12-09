"""Guarded native owner-testing proof of one fixture job, never a forecast."""

import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import sleep

import pytest
from sqlalchemy import Engine, event, make_url, text
from sqlalchemy.exc import SQLAlchemyError

from deepnull.domain.assets import Asset
from deepnull.domain.observations import DataOrigin
from deepnull.features.calendar import CalendarVersion, MarketCalendar, MarketSession, SessionState
from deepnull.operations.fixture_slot_enqueue import (
    FixtureSlotEnqueueError,
    FixtureSlotEnqueueResult,
    enqueue_fixture_forecast_at,
)
from deepnull.operations.slot_plan import PlanState
from deepnull.policy.quality import VerifiedCadence, calendar_revision_sha256
from deepnull.storage.jobs import (
    JobState,
    JobStoreError,
    JobType,
    fixture_worker_transport_allowed,
    scheduler_connection,
)
from deepnull.storage.postgres import SCHEMA_REVISION, make_engine

pytestmark = pytest.mark.integration
_GOLD = Asset.GOLD_18K_IRR_PER_GRAM
_SOURCE = "fixture:enqueue-native-test"
_SCOPE = f"fixture:forecast:{_GOLD.value}:g30"


@dataclass(frozen=True)
class _Cohorts:
    fixture_owner: Engine
    fixture_worker: Engine
    authentic_owner: Engine
    authentic_worker: Engine


@pytest.fixture(scope="module")
def cohorts() -> Iterator[_Cohorts]:
    # A due forecast_slot is intentionally left queued. Generic job tests
    # claim by type rather than scope and must never share this database.
    fixture = (
        "DEEPNULL_TEST_QUEUE_MIGRATE_DATABASE_URL",
        "DEEPNULL_TEST_QUEUE_WORKER_DATABASE_URL",
    )
    ordinary = ("DEEPNULL_TEST_DATABASE_URL", "DEEPNULL_TEST_WORKER_DATABASE_URL")
    authentic = (
        "DEEPNULL_TEST_AUTH_MIGRATE_DATABASE_URL",
        "DEEPNULL_TEST_AUTH_WORKER_DATABASE_URL",
    )
    settings = [os.getenv(key) for key in fixture + authentic]
    if all(value is None for value in settings):
        pytest.skip("Configure dedicated queue-fixture and authentic-shaped migration/worker URLs")
    if not all(settings) or os.getenv("DEEPNULL_PROFILE") != "test":
        pytest.fail(
            "Use the test profile and all four dedicated queue-fixture/authentic-shaped URLs"
        )
    try:
        urls = [make_url(dsn) for dsn in settings if dsn is not None]
        ordinary_names = {make_url(dsn).database for key in ordinary if (dsn := os.getenv(key))}
    except (SQLAlchemyError, ValueError):
        pytest.fail("Disposable database URLs must be valid PostgreSQL URLs", pytrace=False)
    ma, mw, aa, aw = urls
    if (
        re.fullmatch(r"deepnull_test_queue_[a-z0-9][a-z0-9_]*", ma.database or "") is None
        or ma.database in ordinary_names
    ):
        pytest.fail(
            "Use a dedicated deepnull_test_queue_* database, not the ordinary test database"
        )
    if (
        not fixture_worker_transport_allowed(mw)
        or re.fullmatch(r"deepnull_collectcheck_[a-z0-9_]+", aa.database or "") is None
        or ma.database != mw.database
        or aa.database != aw.database
        or any(
            url.drivername != "postgresql+psycopg"
            or url.host not in ("db", "127.0.0.1", "::1")
            or url.query
            or not 1 <= len(url.database or "") <= 63
            or (url.port is not None and not 1 <= url.port <= 65535)
            or (url.host, url.port or 5432) != (ma.host, ma.port or 5432)
            for url in urls
        )
        or [url.username for url in urls] != ["deepnull_migrate", "deepnull_worker"] * 2
    ):
        pytest.fail("Use disjoint named disposable databases on one local test cluster")
    engines = [make_engine(url.set(port=url.port or 5432), dedicated=True) for url in urls]
    try:
        physical = []
        for engine, fixture_mode in zip(engines, (True, True, False, False), strict=True):
            with engine.connect() as conn:
                schema_view = "public.api_schema_status"
                scope = conn.execute(
                    text(f"""
                  SELECT db.oid,pg_catalog.pg_postmaster_start_time(),pg_catalog.inet_server_port()
                  FROM pg_catalog.pg_database db
                  JOIN pg_catalog.pg_roles r ON r.rolname=SESSION_USER
                  WHERE db.datname=pg_catalog.current_database() AND db.datname=:database
                    AND pg_catalog.pg_get_userbyid(db.datdba)='deepnull_migrate'
                    AND SESSION_USER=:role AND CURRENT_USER=SESSION_USER
                    AND r.rolcanlogin AND NOT (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb
                        OR r.rolreplication OR r.rolbypassrls OR r.rolinherit)
                    AND public.dn_fixture_db()=:fixture
                    AND (SELECT pg_catalog.array_agg(version_num::text) FROM {schema_view})
                       = ARRAY[CAST(:schema AS text)]
                """),
                    {
                        "database": engine.url.database,
                        "role": engine.url.username,
                        "fixture": fixture_mode,
                        "schema": SCHEMA_REVISION,
                    },
                ).one()
                physical.append(tuple(scope))
        assert physical[0] == physical[1] and physical[2] == physical[3]
        assert physical[0][0] != physical[2][0] and physical[0][1:] == physical[2][1:]
        yield _Cohorts(*engines)
    finally:
        for engine in engines:
            engine.dispose()


def _clock(owner: Engine) -> datetime:
    with owner.connect() as conn:
        return conn.execute(text("SELECT clock_timestamp()")).scalar_one()


def _whole_due_minute(owner: Engine) -> datetime:
    now = _clock(owner)
    cut = now.replace(second=0, microsecond=0)
    left = (cut + timedelta(minutes=1) - now).total_seconds()
    if left < 5:
        # Native DB time, not a patched clock. At most a few seconds to avoid
        # ordinary minute rollover during connection/scheduler startup.
        sleep(left + 0.05)
        now = _clock(owner)
        cut = now.replace(second=0, microsecond=0)
    return cut


def _inputs(cut: datetime) -> tuple[VerifiedCadence, MarketCalendar]:
    revision = CalendarVersion(
        version="native-fixture-one-slot-enqueue-qa",
        known_at=cut - timedelta(hours=1),
        origin=DataOrigin.FIXTURE,
        sessions=(
            MarketSession(
                asset=_GOLD,
                source_id=_SOURCE,
                starts_at=cut - timedelta(hours=1),
                ends_at=cut + timedelta(hours=2),
                state=SessionState.OPEN,
            ),
        ),
    )
    return VerifiedCadence(
        grid_minutes=30, anchor=cut, approval_sha256=calendar_revision_sha256(revision)
    ), MarketCalendar((revision,))


def _forecast_counts(owner: Engine) -> tuple[int, int, int]:
    with owner.connect() as conn:
        return tuple(
            conn.execute(
                text("""
            SELECT (SELECT count(*) FROM deepnull_private.forecast_slots),
                   (SELECT count(*) FROM deepnull_private.forecasts),
                   (SELECT count(*) FROM deepnull_private.outcomes)
        """)
            ).one()
        )


def _schedule(
    engine: Engine, cutoff: datetime, *, delay: timedelta = timedelta(seconds=60)
) -> FixtureSlotEnqueueResult:
    phase, calendar = _inputs(cutoff)
    return enqueue_fixture_forecast_at(
        engine,
        cutoff=cutoff,
        cadence=phase,
        fixture_calendar=calendar,
        fixture_source_id=_SOURCE,
        max_issue_delay=delay,
    )


def test_repeat_handoff_persists_one_exact_worker_job_only(cohorts: _Cohorts) -> None:
    cutoff = _whole_due_minute(cohorts.fixture_owner)
    counts = _forecast_counts(cohorts.fixture_owner)
    with scheduler_connection(cohorts.fixture_worker, fixture_only=True) as held:
        assert held is not None
        assert _schedule(cohorts.fixture_worker, cutoff).status == "SCHEDULER_BUSY"
    first = _schedule(cohorts.fixture_worker, cutoff)
    retry = _schedule(cohorts.fixture_worker, cutoff)
    assert first.status == retry.status == "RECORDED"
    assert first.plan is not None and first.plan.state is PlanState.PENDING
    assert first.plan.target_at == cutoff + timedelta(minutes=60)
    assert first.job is not None and first.job == retry.job
    assert (first.job.state, first.job.job_type, first.job.scope_key) == (
        JobState.QUEUED,
        JobType.FORECAST_SLOT,
        _SCOPE,
    )
    assert first.job.max_attempts == 1 and first.job.attempt == 0
    assert first.job.scheduled_at == cutoff and first.job.deadline_at == cutoff + timedelta(
        seconds=60
    )
    with pytest.raises(FixtureSlotEnqueueError):
        _schedule(cohorts.fixture_worker, cutoff, delay=timedelta(seconds=59))
    assert _forecast_counts(cohorts.fixture_owner) == counts
    with cohorts.fixture_owner.connect() as conn:
        actual = conn.execute(
            text("""
          SELECT job_id,attempt,state,deadline_at FROM deepnull_private.job_runs
          WHERE job_type='forecast_slot' AND scope_key=:scope AND scheduled_at=:cut
        """),
            {"scope": _SCOPE, "cut": cutoff},
        ).one()
        assert tuple(actual) == (first.job.job_id, 0, "QUEUED", first.job.deadline_at)


def test_no_catchup_or_future_job_is_created(cohorts: _Cohorts) -> None:
    base = _whole_due_minute(cohorts.fixture_owner)
    earlier, later = base - timedelta(minutes=2), base + timedelta(minutes=2)
    find = text("""
        SELECT job_id,state,generation FROM deepnull_private.job_runs WHERE job_type='forecast_slot'
        AND scope_key=:scope AND scheduled_at=:at
    """)
    for origin, state in ((earlier, PlanState.MISSED), (later, PlanState.UPCOMING)):
        params = {"scope": _SCOPE, "at": origin}
        with cohorts.fixture_owner.connect() as conn:
            before = conn.execute(find, params).one_or_none()
        result = _schedule(cohorts.fixture_worker, origin)
        assert result.status == "NOT_PENDING" and result.job is None
        assert result.plan is not None and result.plan.state is state
        with cohorts.fixture_owner.connect() as conn:
            assert conn.execute(find, params).one_or_none() == before


def test_authentic_worker_and_schema_mismatch_do_not_reach_scheduler_lock(
    cohorts: _Cohorts, monkeypatch: pytest.MonkeyPatch
) -> None:
    cutoff = _whole_due_minute(cohorts.fixture_owner)
    prior = _forecast_counts(cohorts.authentic_owner)
    statements: list[str] = []

    def observed(*args: object) -> None:
        statements.append(str(args[2]))

    event.listen(Engine, "before_cursor_execute", observed)
    try:
        with pytest.raises(FixtureSlotEnqueueError, match="local fixture worker"):
            _schedule(cohorts.authentic_worker, cutoff)
        assert statements == []  # The authentic role was never connected by this port.
        with (
            pytest.raises(JobStoreError, match="local fixture worker"),
            scheduler_connection(cohorts.authentic_worker, fixture_only=True),
        ):
            pytest.fail("A nonfixture DB acquired an advisory lock")
        assert statements == []
        with monkeypatch.context() as patch:
            patch.setenv("PGHOSTADDR", "127.0.0.1")
            with pytest.raises(FixtureSlotEnqueueError, match="local fixture worker"):
                _schedule(cohorts.fixture_worker, cutoff)
            with (
                pytest.raises(JobStoreError, match="local fixture worker"),
                scheduler_connection(cohorts.fixture_worker, fixture_only=True),
            ):
                pytest.fail("Fixture transport honored a libpq override")
        assert statements == []
        monkeypatch.setattr("deepnull.storage.jobs.SCHEMA_REVISION", "p09_0012")
        with pytest.raises(FixtureSlotEnqueueError, match="refused or not verified"):
            _schedule(cohorts.fixture_worker, cutoff)
        assert not any("pg_try_advisory_lock" in statement for statement in statements)
    finally:
        event.remove(Engine, "before_cursor_execute", observed)
    assert _forecast_counts(cohorts.authentic_owner) == prior
    with cohorts.authentic_owner.connect() as conn:
        assert (
            conn.execute(
                text("""
          SELECT count(*) FROM deepnull_private.job_runs WHERE scope_key=:scope
        """),
                {"scope": _SCOPE},
            ).scalar_one()
            == 0
        )


def test_enqueue_reattests_after_planning_before_it_can_write(
    cohorts: _Cohorts, monkeypatch: pytest.MonkeyPatch
) -> None:
    cutoff = _whole_due_minute(cohorts.fixture_owner)
    # A separate fixture test key; the normal test job is never touched.
    scope = f"fixture:forecast:{_GOLD.value}:g15"
    count = text("""
      SELECT count(*) FROM deepnull_private.job_runs
      WHERE job_type='forecast_slot' AND scope_key=:scope AND scheduled_at=:cutoff
    """)
    params = {"scope": scope, "cutoff": cutoff}
    with cohorts.fixture_owner.connect() as conn:
        prior = conn.execute(count, params).scalar_one()

    statements: list[str] = []

    def observed(*args: object) -> None:
        statements.append(str(args[2]))

    with scheduler_connection(cohorts.fixture_worker, fixture_only=True) as scheduler:
        assert scheduler is not None
        planned = scheduler.fixture_database_now()
        assert cutoff <= planned < cutoff + timedelta(seconds=60)
        # Simulate different binary readiness expectations after planning, not
        # a write to the shared test DB's real Alembic version.
        monkeypatch.setattr("deepnull.storage.jobs.SCHEMA_REVISION", "p09_0012")
        event.listen(Engine, "before_cursor_execute", observed)
        try:
            with pytest.raises(JobStoreError, match="authenticated worker and exact schema"):
                scheduler.enqueue(
                    JobType.FORECAST_SLOT,
                    scope,
                    cutoff,
                    cutoff + timedelta(seconds=60),
                    max_attempts=1,
                )
        finally:
            event.remove(Engine, "before_cursor_execute", observed)
    assert any("public.api_schema_status" in statement for statement in statements)
    assert not any("deepnull_job_api.enqueue_job" in statement for statement in statements)
    with cohorts.fixture_owner.connect() as conn:
        assert conn.execute(count, params).scalar_one() == prior
