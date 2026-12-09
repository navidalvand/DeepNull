"""One synthetic schedule → causal evidence → durable abstention → later outcome."""

import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import Connection, Engine, make_url, text

from deepnull.api.main import app_from_env
from deepnull.clock import HORIZON, utc_iso
from deepnull.domain.assets import Asset, Unit, canonical_unit
from deepnull.domain.forecast import Direction, Reason, log_return
from deepnull.domain.observations import (
    AvailabilityBasis,
    DataOrigin,
    Observation,
    Quality,
    QuoteKind,
)
from deepnull.features.builder import FeatureSnapshot, QuoteRequirement, build_market_snapshot
from deepnull.features.calendar import CalendarVersion, MarketCalendar, MarketSession, SessionState
from deepnull.features.fixture_market_context import (
    FixtureMarketContext,
    FixtureObservationContext,
    QuoteUnavailable,
    project_fixture_market_context,
)
from deepnull.features.labels import LabelPolicy, OutcomeStatus, decide_label_origin, resolve_label
from deepnull.operations.slot_plan import PlanState, plan_slots
from deepnull.policy.quality import VerifiedCadence, calendar_revision_sha256
from deepnull.storage import make_engine
from deepnull.storage.fixture_feature_replay import (
    FixtureFeatureReplayError,
    read_fixture_feature_observations,
)
from deepnull.storage.forecast_ledger import (
    FixtureLedgerError,
    append_fixture_outcome,
    claim_fixture_slot,
    finalize_fixture_no_signal,
    schedule_fixture_slot,
)
from deepnull.storage.postgres import SCHEMA_REVISION, FixtureBoundaryError

pytestmark = pytest.mark.integration
_ROOT = Path(__file__).resolve().parents[2]
# One month-scale historical QA reservation space, disjoint from seeded archive dates.
_FIRST_QA_OPEN = datetime(1990, 2, 5, 8, tzinfo=UTC)
_QA_DAYS = 64
_US = timedelta(microseconds=1)
_ASSET = Asset.GOLD_18K_IRR_PER_GRAM
_UNIT = Unit.IRR_PER_GRAM
_BASE = Decimal("103.1250000001")
_ACTUAL = Decimal("104.2500000000")
_FIXTURE_TOKEN = "deepnull-disposable-fixture-slot-pipeline-reader"
_AUTH_TOKEN = "deepnull-disposable-auth-shaped-slot-pipeline-reader"
_HEADERS = {"Authorization": f"Bearer {_FIXTURE_TOKEN}"}
_AUTH_HEADERS = {"Authorization": f"Bearer {_AUTH_TOKEN}"}


# Match the repository's catalog-pristine lease harness. Ordinary user DDL
# gets object IDs at/above FirstNormalObjectId, including shared DB dependencies.
_BLANK_DB = text("""
  SELECT (SELECT array_agg(nspname::text ORDER BY nspname::text COLLATE "C")
          FROM pg_catalog.pg_namespace)
         = ARRAY['information_schema','pg_catalog','pg_toast','public']::text[]
    AND (SELECT array_agg(extname::text) FROM pg_catalog.pg_extension)=ARRAY['plpgsql']::text[]
    AND NOT EXISTS (SELECT FROM pg_catalog.pg_depend WHERE objid>=16384)
    AND NOT EXISTS (
      SELECT FROM pg_catalog.pg_shdepend obj JOIN pg_catalog.pg_database db ON db.oid=obj.dbid
      WHERE db.datname=pg_catalog.current_database() AND obj.objid>=16384
    )
    AND NOT EXISTS (
      SELECT FROM pg_catalog.pg_class WHERE oid>=16384
      UNION ALL SELECT FROM pg_catalog.pg_proc WHERE oid>=16384
      UNION ALL SELECT FROM pg_catalog.pg_type WHERE oid>=16384
      UNION ALL SELECT FROM pg_catalog.pg_cast WHERE oid>=16384
      UNION ALL SELECT FROM pg_catalog.pg_language WHERE oid>=16384
    )
""")
# Exact normalized p01 physical-profile function body, not a same-name lookalike.
_PROFILE_BODY = (
    "selectcurrent_database()in('deepnull_fixture','deepnull_test')"
    "orcurrent_database()~'^deepnull_test_[a-z0-9_]+$'"
)


def _attest_session(conn: Connection, role: str) -> tuple[int, str, int, datetime]:
    row = conn.execute(
        text("""
        SELECT db.oid, pg_catalog.host(pg_catalog.inet_server_addr()), pg_catalog.inet_server_port(),
               pg_catalog.pg_postmaster_start_time(),
               db.datname=:db AND session_user=:role AND current_user=session_user
                 AND pg_catalog.pg_get_userbyid(db.datdba)='deepnull_migrate' AND r.rolcanlogin
                 AND NOT (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication
                          OR r.rolbypassrls OR r.rolinherit)
                 AND NOT EXISTS (SELECT FROM pg_catalog.pg_auth_members m WHERE m.member=r.oid)
        FROM pg_catalog.pg_database db JOIN pg_catalog.pg_roles r ON r.rolname=session_user
        WHERE db.datname=pg_catalog.current_database()
    """),
        {"db": conn.engine.url.database, "role": role},
    ).one()
    db_oid, host, port, started, trusted = row
    if (
        trusted is not True
        or type(db_oid) is not int
        or not isinstance(host, str)
        or type(port) is not int
        or port != (conn.engine.url.port or 5432)
        or not isinstance(started, datetime)
    ):
        pytest.fail(
            "Slot pipeline requires the exact disposable DB owner, TCP server and dedicated role"
        )
    return db_oid, host, port, started


def _needs_upgrade(conn: Connection, fixture_mode: bool) -> bool:
    helper = conn.execute(
        text("""
        SELECT p.proowner=db.datdba AND l.lanname='sql' AND p.provolatile='s' AND NOT p.prosecdef
          AND p.prorettype='pg_catalog.bool'::pg_catalog.regtype
          AND p.proconfig=ARRAY['search_path=pg_catalog']::text[]
          AND pg_catalog.lower(pg_catalog.regexp_replace(p.prosrc, '[[:space:]]', '', 'g'))=:body
        FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_language l ON l.oid=p.prolang
        JOIN pg_catalog.pg_database db ON db.datname=pg_catalog.current_database()
        WHERE p.oid=pg_catalog.to_regprocedure('public.dn_fixture_db()')
    """),
        {"body": _PROFILE_BODY},
    ).one_or_none()
    if helper is None:
        if conn.execute(_BLANK_DB).scalar_one() is not True:
            pytest.fail("Slot pipeline refuses a nonblank unrecognized test database")
        return True
    if (
        helper[0] is not True
        or conn.execute(text("SELECT public.dn_fixture_db()")).scalar_one() is not fixture_mode
    ):
        pytest.fail("Slot pipeline requires the pinned database profile and owner")
    known_tables: int = conn.execute(
        text("""
        SELECT count(*) FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace s ON s.oid=c.relnamespace
        JOIN pg_catalog.pg_database db ON db.datname=pg_catalog.current_database()
        WHERE c.relowner=db.datdba AND c.relkind='r' AND
          (s.nspname,c.relname) IN (('public','alembic_version'), ('public','market_observations'),
            ('deepnull_private','forecast_slots'), ('deepnull_private','forecasts'), ('deepnull_private','outcomes'))
    """)
    ).scalar_one()
    if known_tables != 5 or conn.execute(
        text("SELECT version_num FROM public.alembic_version")
    ).scalars().all() != [SCHEMA_REVISION]:
        pytest.fail("Slot pipeline requires the exact recognized Alembic head and relation owners")
    return False


def _migrate_blank(conn: Connection, fixture_mode: bool) -> None:
    config = Config(str(_ROOT / "alembic.ini"))
    config.attributes["connection"] = conn
    command.upgrade(config, "head")
    assert _needs_upgrade(conn, fixture_mode) is False


@pytest.fixture(scope="module")
def databases() -> Iterator[tuple[Engine, Engine, Engine, Engine, Engine]]:
    keys = (
        "DEEPNULL_TEST_DATABASE_URL",
        "DEEPNULL_TEST_WORKER_DATABASE_URL",
        "DEEPNULL_TEST_API_DATABASE_URL",
        "DEEPNULL_TEST_AUTH_MIGRATE_DATABASE_URL",
        "DEEPNULL_TEST_AUTH_API_DATABASE_URL",
    )
    raw = [os.getenv(key) for key in keys]
    if not all(raw):
        pytest.skip("Set dedicated disposable fixture and authentic-shaped role URLs")
    urls = [make_url(dsn) for dsn in raw if dsn is not None]
    admin_url, worker_url, api_url, auth_admin_url, auth_api_url = urls
    if (
        os.getenv("DEEPNULL_PROFILE") != "test"
        or not re.fullmatch(r"deepnull_test(?:_[a-z0-9_]+)?", admin_url.database or "")
        or not re.fullmatch(r"deepnull_collectcheck_[a-z0-9_]+", auth_admin_url.database or "")
        or not admin_url.database == worker_url.database == api_url.database
        or auth_admin_url.database != auth_api_url.database
        or any(
            url.host not in ("db", "127.0.0.1", "::1", "localhost")
            or (url.host, url.port or 5432) != (admin_url.host, admin_url.port or 5432)
            for url in urls
        )
        or [url.username for url in urls]
        != [
            "deepnull_migrate",
            "deepnull_worker",
            "deepnull_api",
            "deepnull_migrate",
            "deepnull_api",
        ]
    ):
        pytest.fail(
            "Use DEEPNULL_PROFILE=test and both named disposable databases on one test cluster with dedicated logins"
        )
    admin, worker, api, auth_admin, auth_api = (make_engine(url) for url in urls)
    try:
        with admin.begin() as fixture_db, auth_admin.begin() as authentic_db:
            fixture_pin = _attest_session(fixture_db, "deepnull_migrate")
            authentic_pin = _attest_session(authentic_db, "deepnull_migrate")
            if fixture_pin[0] == authentic_pin[0] or fixture_pin[1:] != authentic_pin[1:]:
                pytest.fail("Slot pipeline requires disjoint DBs on one disposable TCP server")
            for engine, role, expected in (
                (worker, "deepnull_worker", fixture_pin),
                (api, "deepnull_api", fixture_pin),
                (auth_api, "deepnull_api", authentic_pin),
            ):
                with engine.connect() as conn:
                    if _attest_session(conn, role) != expected:
                        pytest.fail(
                            "Slot pipeline role connection does not match the pinned database"
                        )
            # Both exact physical candidates are checked before either can migrate.
            fixture_blank = _needs_upgrade(fixture_db, True)
            authentic_blank = _needs_upgrade(authentic_db, False)
            if fixture_blank:
                _migrate_blank(fixture_db, True)
            if authentic_blank:
                _migrate_blank(authentic_db, False)
        yield admin, worker, api, auth_admin, auth_api
    finally:
        for engine in (admin, worker, api, auth_admin, auth_api):
            engine.dispose()


def _vacant_fixture_session(conn: Connection) -> datetime:
    # Match the archive seed's lock order. Reserving the novel slot in the
    # same transaction prevents parallel runs from picking the same cutoff.
    conn.exec_driver_sql("LOCK TABLE deepnull_private.forecast_slots IN SHARE ROW EXCLUSIVE MODE")
    conn.exec_driver_sql(
        "LOCK TABLE deepnull_private.market_calendar_versions IN SHARE ROW EXCLUSIVE MODE"
    )
    stamp: datetime | None = conn.execute(
        text("""
        SELECT opens FROM pg_catalog.generate_series(
             CAST(:first AS timestamptz), CAST(:last AS timestamptz), interval '1 day') AS dates(opens)
        WHERE NOT EXISTS (
            SELECT FROM deepnull_private.forecast_slots f WHERE f.asset_id=:asset AND f.grid_minutes=30
              AND f.as_of=opens+interval '1 hour'
        ) AND NOT EXISTS (
            SELECT FROM deepnull_private.market_calendar_versions v WHERE v.origin_kind='FIXTURE'
              AND v.known_at BETWEEN opens-interval '1 hour' AND opens+interval '2 hours 5 minutes'
        ) ORDER BY opens LIMIT 1
    """),
        {
            "first": _FIRST_QA_OPEN,
            "last": _FIRST_QA_OPEN + timedelta(days=_QA_DAYS - 1),
            "asset": _ASSET.value,
        },
    ).scalar_one_or_none()
    if stamp is None:
        pytest.fail("No empty test-owned archival day in the bounded fixture reservation range")
    return stamp


def _seed_observations(conn: Connection, calendar: CalendarVersion, source: str) -> UUID:
    session = calendar.sessions[0]
    opened = session.starts_at
    cutoff = opened + HORIZON
    matched = cutoff + HORIZON - timedelta(seconds=12)
    run, session_id = uuid4(), uuid4()
    conn.execute(
        text(
            "INSERT INTO public.source_groups(group_id,name,lineage_notes) VALUES (:s,'Slot pipeline QA','SYNTHETIC ONLY')"
        ),
        {"s": source},
    )
    conn.execute(
        text("""
        INSERT INTO public.sources(source_id,group_id,name,config_version,enabled,rights_status,origin_kind)
        VALUES (:s,:s,'Slot pipeline QA','fixture-v1',true,'FIXTURE','FIXTURE')
    """),
        {"s": source},
    )
    conn.execute(
        text("""
        INSERT INTO public.ingest_runs(run_id,source_id,started_at,finished_at,status)
        VALUES (:run,:s,:start,:finished,'SUCCESS')
    """),
        {"run": run, "s": source, "start": opened, "finished": matched},
    )
    conn.execute(
        text("""
        INSERT INTO deepnull_private.market_calendar_versions(calendar_version,origin_kind,known_at,calendar_sha256)
        VALUES (:v,'FIXTURE',:known,:sha)
    """),
        {
            "v": calendar.version,
            "known": calendar.known_at,
            "sha": calendar_revision_sha256(calendar),
        },
    )
    conn.execute(
        text("""
        INSERT INTO deepnull_private.market_sessions(session_id,asset_id,source_id,starts_at,ends_at,calendar_version,state)
        VALUES (:id,:asset,:s,:opens,:closes,:v,'OPEN')
    """),
        {
            "id": session_id,
            "asset": _ASSET.value,
            "s": source,
            "opens": session.starts_at,
            "closes": session.ends_at,
            "v": calendar.version,
        },
    )
    conn.execute(
        text("""
        UPDATE deepnull_private.market_calendar_versions SET sealed_at=clock_timestamp() WHERE calendar_version=:v
    """),
        {"v": calendar.version},
    )
    for key, revision, event, available, price in (
        (
            "previous",
            1,
            opened + timedelta(minutes=30),
            opened + timedelta(minutes=30),
            Decimal("102.0000000000"),
        ),
        ("base", 1, cutoff, cutoff, _BASE),
        ("base", 2, cutoff, cutoff + timedelta(seconds=2), Decimal("101.0000000000")),
        ("target", 1, matched, matched, _ACTUAL),
    ):
        payload = f"{source}|{key}|{revision}|{utc_iso(event)}|{utc_iso(available)}|{price}".encode(
            "ascii"
        )
        conn.execute(
            text("""
            INSERT INTO public.market_observations
              (observation_id,source_id,asset_id,run_id,event_key,revision,event_at,available_at,ingested_at,
               availability_basis,raw_value,raw_unit,price,price_unit,kind,payload_hash,quality)
            VALUES (:id,:s,:asset,:run,:key,:revision,:event,:available,:available,
              'LIVE_OBSERVED',:price,'IRR_PER_GRAM',:price,'IRR_PER_GRAM','QUOTE',:sha,'VALID')
        """),
            {
                "id": uuid4(),
                "s": source,
                "asset": _ASSET.value,
                "run": run,
                "key": key,
                "revision": revision,
                "event": event,
                "available": available,
                "price": price,
                "sha": sha256(payload).hexdigest(),
            },
        )
    return session_id


def _actual_fixture_inputs(worker: Engine, source: str) -> dict[Observation, UUID]:
    with worker.connect() as conn:
        rows = (
            conn.execute(
                text("""
            SELECT o.*, s.origin_kind FROM public.market_observations o JOIN public.sources s USING(source_id)
            WHERE o.source_id=:s AND s.origin_kind='FIXTURE' AND s.rights_status='FIXTURE' AND s.enabled
        """),
                {"s": source},
            )
            .mappings()
            .all()
        )
    assert len(rows) == 4
    return {
        Observation(
            asset=Asset(row.asset_id),
            source_id=row.source_id,
            event_key=row.event_key,
            revision=row.revision,
            event_at=row.event_at,
            ingested_at=row.ingested_at,
            available_at=row.available_at,
            basis=AvailabilityBasis(row.availability_basis),
            raw_value=row.raw_value,
            raw_unit=Unit(row.raw_unit),
            payload_hash=row.payload_hash,
            quality=Quality(row.quality),
            kind=QuoteKind(row.kind),
            origin=DataOrigin(row.origin_kind),
        ): row.observation_id
        for row in rows
    }


@contextmanager
def _api_client(engine: Engine, mode: str, patch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    with patch.context() as m:
        m.setenv("DEEPNULL_PROFILE", "test")
        m.setenv("DEEPNULL_MODE", "COLLECT_ONLY")
        m.setenv("DEEPNULL_FIXTURE_MODE", mode)
        m.setenv("DEEPNULL_API_REQUESTS_PER_MINUTE", "60")
        m.setenv("DEEPNULL_DATABASE_URL", engine.url.render_as_string(hide_password=False))
        m.setenv("DEEPNULL_READ_TOKEN", _FIXTURE_TOKEN if mode == "true" else _AUTH_TOKEN)
        for name in (
            "DEEPNULL_OPS_TOKEN",
            "DEEPNULL_CURSOR_KEY",
            "DEEPNULL_SOURCE_REGISTRY",
            "DEEPNULL_FIXTURE_EVALUATION_REPORT",
            "DEEPNULL_FIXTURE_EVALUATION_SHA256",
            "DEEPNULL_FIXTURE_EVALUATION_COMPLETED_AT",
        ):
            m.delenv(name, raising=False)
        with TestClient(app_from_env()) as client:
            assert client.get("/health/ready").status_code == 200
            yield client


def test_fixture_planned_cutoff_to_persisted_abstention_and_later_outcome(
    databases: tuple[Engine, Engine, Engine, Engine, Engine],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin, worker, reader, auth_admin, auth_reader = databases
    tag = uuid4().hex
    source = f"fixture:slot-e2e:{tag}"
    with admin.begin() as conn:
        opened = _vacant_fixture_session(conn)
        cutoff = opened + HORIZON
        matched = cutoff + HORIZON - timedelta(seconds=12)
        version = CalendarVersion(
            version=f"slot-e2e-{tag}",
            known_at=opened - HORIZON,
            origin=DataOrigin.FIXTURE,
            sessions=(
                MarketSession(
                    asset=_ASSET,
                    source_id=source,
                    starts_at=opened,
                    ends_at=opened + 3 * HORIZON,
                    state=SessionState.OPEN,
                ),
            ),
        )
        observed_now: datetime = conn.execute(text("SELECT clock_timestamp()")).scalar_one()
        session_id = _seed_observations(conn, version, source)
        reserved_slot = schedule_fixture_slot(conn, cutoff, grid_minutes=30)
    calendar = MarketCalendar((version,))
    cadence = VerifiedCadence(
        grid_minutes=30, anchor=opened, approval_sha256=calendar_revision_sha256(version)
    )

    def plan(at: datetime) -> PlanState:
        (only,) = plan_slots(
            starts_at=cutoff,
            ends_at=cutoff + _US,
            report_at=at,
            cadence=cadence,
            calendar=calendar,
            origin=DataOrigin.FIXTURE,
            calendar_source_id=source,
        )
        assert only.cutoff == cutoff and only.target_at - only.cutoff == HORIZON
        assert only.calendar_sha256 == calendar_revision_sha256(version)
        return only.state

    # An explicitly simulated archival cutoff, not historical authorization or a live job claim.
    assert plan(cutoff - _US) is PlanState.UPCOMING
    assert plan(cutoff) is PlanState.PENDING
    assert plan(observed_now) is PlanState.MISSED
    records = _actual_fixture_inputs(worker, source)
    req = (QuoteRequirement(asset=_ASSET, source_id=source, max_age=timedelta(minutes=1)),)

    def features(rows: tuple[Observation, ...]) -> tuple[str, str]:
        snapshot = build_market_snapshot(
            rows,
            req,
            as_of=cutoff,
            calendar=calendar,
            grid_minutes=30,
            origin=DataOrigin.FIXTURE,
            windows=(30,),
        )
        assert snapshot.vector()["gold_price"] == float(_BASE)
        assert snapshot.vector()["gold_return_30m"] is not None
        (base,) = (p for p in snapshot.provenance if p.key == "gold")
        assert base.event_key == "base" and base.revision == 1 and base.available_at == cutoff
        return snapshot.snapshot_sha256, base.payload_sha256

    visible = tuple(row for row in records if row.event_at <= cutoff and row.available_at <= cutoff)
    assert len(visible) == 2
    causal_digest, base_sha = features(tuple(records))
    assert features(visible) == (causal_digest, base_sha)
    policy = LabelPolicy(
        source_id=source,
        calendar_source_id=source,
        origin=DataOrigin.FIXTURE,
        version="slot-e2e-fixture",
        base_max_age=timedelta(minutes=1),
        lateness=timedelta(),
    )
    label_origin = decide_label_origin(records, as_of=cutoff, calendar=calendar, policy=policy)
    assert label_origin.base is not None and label_origin.base.payload_hash == base_sha
    label = resolve_label(label_origin, records, now=label_origin.matures_at, calendar=calendar)
    assert (
        label.status is OutcomeStatus.RESOLVED
        and label.direction is Direction.UP
        and label.target is not None
    )
    assert label.target.event_at == matched and label.horizon_error == -timedelta(seconds=12)
    base_id, target_id = records[label_origin.base], records[label.target]

    # Existing fixture-only writer records a late QA abstention, never a caught-up signal.
    with admin.begin() as conn:
        slot = schedule_fixture_slot(conn, cutoff, grid_minutes=30)
        assert slot == reserved_slot
        fence = claim_fixture_slot(conn, slot, uuid4(), lease_seconds=30)
        assert fence is not None and fence.slot_id == slot
        forecast = finalize_fixture_no_signal(
            conn, fence, reference_quote_id=base_id, session_id=session_id
        )
    path = f"/v1/forecasts/{forecast}"
    with _api_client(reader, "true", monkeypatch) as fixture:
        assert fixture.get(path).status_code == 401
        pending_response = fixture.get(path, headers=_HEADERS)
        assert pending_response.status_code == 200
        pending = pending_response.json()
        original = pending["forecast"]
        assert pending["data_mode"] == "FIXTURE" and pending["mode"] == "COLLECT_ONLY"
        assert original["forecast_id"] == str(forecast) and original["as_of"] == utc_iso(cutoff)
        assert original["target_at"] == utc_iso(cutoff + HORIZON) and original["grid_minutes"] == 30
        assert (
            datetime.fromisoformat(original["issued_at"]) > cutoff + HORIZON
        )  # archival replay wall time
        assert original["reference_price_irr"] == format(_BASE, "f")
        assert original["reference_quote_at"] == utc_iso(cutoff)
        assert (
            original["status"] == "NO_SIGNAL"
            and original["direction"] is None
            and original["probabilities"] is None
        )
        assert original["outcome_state"] == "PENDING" and pending["outcome"] is None
        with pytest.raises(FixtureLedgerError, match="dedicated migrator"), reader.begin() as conn:
            schedule_fixture_slot(conn, cutoff, grid_minutes=30)

        # Observe pending first, then append the matured outcome in a distinct committed transaction.
        with admin.begin() as conn:
            assert schedule_fixture_slot(conn, cutoff, grid_minutes=30) == slot
            assert claim_fixture_slot(conn, slot, uuid4(), lease_seconds=30) is None
            outcome_id = append_fixture_outcome(
                conn, forecast, revision=1, target_quote_id=target_id
            )
        response = fixture.get(path, headers=_HEADERS)
        assert response.status_code == 200
        after = response.json()
        assert after["forecast"] == original | {"outcome_state": "RESOLVED"}
        evidence = after["outcome"]
        assert (
            evidence["revision"] == 1
            and evidence["state"] == "RESOLVED"
            and evidence["actual_direction"] == "UP"
        )
        assert evidence["actual_target_price_irr"] == format(_ACTUAL, "f")
        assert (
            evidence["actual_target_quote_at"] == utc_iso(matched)
            and evidence["horizon_error_seconds"] == -12
        )
        assert datetime.fromisoformat(evidence["resolved_at"]) >= datetime.fromisoformat(
            original["issued_at"]
        )
        latest_fixture = fixture.get("/v1/forecast/latest", headers=_HEADERS)
        assert latest_fixture.status_code == 200 and latest_fixture.json()["forecast"] is None
        assert latest_fixture.json()["current_state"] == "COLLECT_ONLY"

    with admin.connect() as conn:
        persisted = conn.execute(
            text("""
            SELECT f.slot_id,f.reference_quote_id,o.outcome_id,o.target_quote_id,o.revision
            FROM deepnull_private.forecasts f JOIN deepnull_private.outcomes o USING(forecast_id)
            WHERE f.forecast_id=:id
        """),
            {"id": forecast},
        ).one()
        assert tuple(persisted) == (slot, base_id, outcome_id, target_id, 1)
    with pytest.raises(FixtureBoundaryError), auth_admin.begin() as conn:
        schedule_fixture_slot(conn, cutoff, grid_minutes=30)
    with _api_client(auth_reader, "false", monkeypatch) as authentic:
        assert authentic.get(path, headers=_HEADERS).status_code == 401
        assert authentic.get(path, headers=_AUTH_HEADERS).status_code == 404
        latest_auth = authentic.get("/v1/forecast/latest", headers=_AUTH_HEADERS)
        assert latest_auth.status_code == 200 and latest_auth.json()["forecast"] is None
        assert (
            latest_auth.json()["data_mode"] == "AUTHENTIC"
            and latest_auth.json()["current_state"] == "COLLECT_ONLY"
        )


def _insert_fixture_replay_revisions(
    conn: Connection,
    rows: tuple[Observation, ...],
    *,
    add_sources: bool,
) -> None:
    for source in sorted({row.source_id for row in rows}):
        source_rows = tuple(row for row in rows if row.source_id == source)
        if add_sources:
            conn.execute(
                text("""
                INSERT INTO public.source_groups(group_id,name,lineage_notes)
                VALUES (:s,'Causal parity QA','SYNTHETIC ONLY')
                """),
                {"s": source},
            )
            conn.execute(
                text("""
                INSERT INTO public.sources(source_id,group_id,name,config_version,enabled,rights_status,origin_kind)
                VALUES (:s,:s,'Causal parity QA','fixture-v1',true,'FIXTURE','FIXTURE')
                """),
                {"s": source},
            )
        run = uuid4()
        conn.execute(
            text("""
            INSERT INTO public.ingest_runs(run_id,source_id,started_at,finished_at,status)
            VALUES (:id,:s,:start,:end,'SUCCESS')
            """),
            {
                "id": run,
                "s": source,
                "start": min(row.ingested_at for row in source_rows),
                "end": max(row.ingested_at for row in source_rows),
            },
        )
        conn.execute(
            text("""
            INSERT INTO public.market_observations
              (observation_id,source_id,asset_id,run_id,event_key,revision,event_at,available_at,
               ingested_at,availability_basis,raw_value,raw_unit,price,price_unit,kind,payload_hash,quality)
            VALUES (:id,:source,:asset,:run,:key,:revision,:event,:available,:ingested,
                    :basis,:raw,:raw_unit,:price,:unit,:kind,:sha,:quality)
            """),
            [
                {
                    "id": uuid4(),
                    "source": row.source_id,
                    "asset": row.asset.value,
                    "run": run,
                    "key": row.event_key,
                    "revision": row.revision,
                    "event": row.event_at,
                    "available": row.available_at,
                    "ingested": row.ingested_at,
                    "basis": row.basis.value,
                    "raw": row.raw_value,
                    "raw_unit": row.raw_unit.value,
                    "price": row.price,
                    "unit": canonical_unit(row.asset).value,
                    "kind": row.kind.value,
                    "sha": row.payload_hash,
                    "quality": row.quality.value,
                }
                for row in reversed(source_rows)
            ],
        )


def _persist_replay_calendar(conn: Connection, calendar: CalendarVersion) -> None:
    conn.execute(
        text("""
        INSERT INTO deepnull_private.market_calendar_versions
          (calendar_version,origin_kind,known_at,calendar_sha256)
        VALUES (:v,'FIXTURE',:known,:sha)
        """),
        {
            "v": calendar.version,
            "known": calendar.known_at,
            "sha": calendar_revision_sha256(calendar),
        },
    )
    conn.execute(
        text("""
        INSERT INTO deepnull_private.market_sessions
          (session_id,asset_id,source_id,starts_at,ends_at,calendar_version,state)
        VALUES (:id,:asset,:source,:opened,:closed,:v,:state)
        """),
        [
            {
                "id": uuid4(),
                "asset": row.asset.value,
                "source": row.source_id,
                "opened": row.starts_at,
                "closed": row.ends_at,
                "v": calendar.version,
                "state": row.state.value,
            }
            for row in calendar.sessions
        ],
    )
    conn.execute(
        text("""
        UPDATE deepnull_private.market_calendar_versions
        SET sealed_at=pg_catalog.clock_timestamp() WHERE calendar_version=:v
        """),
        {"v": calendar.version},
    )


def _fixture_calendar_as_of(
    admin: Engine,
    versions: tuple[CalendarVersion, ...],
    cutoff: datetime,
) -> MarketCalendar:
    # Dedicated QA migrator is already physically attested by the test setup.
    # No role receives a new calendar privilege or access to another cohort.
    with (
        admin.connect().execution_options(isolation_level="REPEATABLE READ") as conn,
        conn.begin(),
    ):
        conn.exec_driver_sql("SET TRANSACTION READ ONLY")
        rows = (
            conn.execute(
                text("""
            SELECT v.calendar_version,v.known_at,v.calendar_sha256,
                   s.asset_id,s.source_id,s.starts_at,s.ends_at,s.state
            FROM deepnull_private.market_calendar_versions v
            JOIN deepnull_private.market_sessions s USING(calendar_version)
            WHERE v.origin_kind='FIXTURE' AND v.sealed_at IS NOT NULL AND v.known_at<=:cutoff
              AND v.calendar_version=ANY(CAST(:versions AS text[]))
            ORDER BY v.known_at,v.calendar_version,s.asset_id,s.source_id,s.starts_at
            """),
                {"versions": [v.version for v in versions], "cutoff": cutoff},
            )
            .mappings()
            .all()
        )
    known = tuple(version for version in versions if version.known_at <= cutoff)
    assert {row["calendar_version"] for row in rows} == {v.version for v in known}
    loaded = []
    for expected in known:
        group = [row for row in rows if row["calendar_version"] == expected.version]
        restored = CalendarVersion(
            version=expected.version,
            known_at=group[0]["known_at"],
            origin=DataOrigin.FIXTURE,
            sessions=tuple(
                MarketSession(
                    asset=Asset(row["asset_id"]),
                    source_id=row["source_id"],
                    starts_at=row["starts_at"],
                    ends_at=row["ends_at"],
                    state=SessionState(row["state"]),
                )
                for row in group
            ),
        )
        assert restored == expected
        assert {row["calendar_sha256"] for row in group} == {calendar_revision_sha256(restored)}
        loaded.append(restored)
    return MarketCalendar(tuple(loaded))


def test_fixture_postgres_and_memory_replay_match_under_revisions(
    databases: tuple[Engine, Engine, Engine, Engine, Engine],
) -> None:
    admin, worker, _, auth_db, _ = databases
    tag = uuid4().hex
    gold, usd, xau = _ASSET, Asset.USD_IRR_FREE, Asset.XAUUSD_USD_PER_TROY_OZ
    instruments = (
        (gold, f"fixture:replay-gold:{tag}"),
        (usd, f"fixture:replay-usd:{tag}"),
        (xau, f"fixture:replay-xau:{tag}"),
    )
    sibling = f"fixture:replay-sibling:{tag}"
    source_by_asset = dict(instruments)
    open_at = datetime(1995, 6, 13, 8, tzinfo=UTC)

    def at(minute: int) -> datetime:
        return open_at + timedelta(minutes=minute)

    def quote(
        asset: Asset,
        event_key: str,
        revision: int,
        event: int,
        known: int,
        value: str,
        *,
        raw_unit: Unit | None = None,
        source: str | None = None,
    ) -> Observation:
        return Observation(
            asset=asset,
            source_id=source or source_by_asset[asset],
            event_key=event_key,
            revision=revision,
            event_at=at(event),
            ingested_at=at(known),
            available_at=at(known),
            basis=AvailabilityBasis.LIVE_OBSERVED,
            raw_value=Decimal(value).quantize(Decimal("0.0000000001")),
            raw_unit=raw_unit or canonical_unit(asset),
            payload_hash=sha256(
                f"{tag}:{asset}:{source}:{event_key}:{revision}:{event}:{known}:{value}".encode()
            ).hexdigest(),
            quality=Quality.VALID,
            kind=QuoteKind.QUOTE,
            origin=DataOrigin.FIXTURE,
        )

    baseline = (
        quote(gold, "fallback", 1, 55, 55, "900"),
        quote(gold, "corrected", 1, 60, 60, "1000.0012345678"),
        quote(usd, "fx", 1, 60, 60, "5010.5000000001", raw_unit=Unit.TMN_PER_USD),
        quote(xau, "global-reference", 1, 60, 60, "2020"),
        quote(gold, "not-authorized-sibling", 1, 60, 60, "3000000", source=sibling),
    )
    later = (
        quote(gold, "corrected", 2, 10, 90, "999"),
        quote(usd, "fx-new", 1, 85, 85, "50505"),
        quote(gold, "fresh", 1, 117, 117, "1031"),
        quote(xau, "same-time-older-key", 1, 120, 120, "2044"),
        quote(xau, "same-time-newer-key", 1, 120, 120, "2043"),
        quote(gold, "known-future-only", 1, 180, 180, "99999999"),
    )

    def session(asset: Asset, source: str, lo: int, hi: int, state: SessionState) -> MarketSession:
        return MarketSession(
            asset=asset,
            source_id=source,
            starts_at=at(lo),
            ends_at=at(hi),
            state=state,
        )

    first = CalendarVersion(
        version=f"replay-v1-{tag}",
        known_at=at(-30),
        origin=DataOrigin.FIXTURE,
        sessions=tuple(session(a, s, 0, 240, SessionState.OPEN) for a, s in instruments),
    )
    next_calendar = CalendarVersion(
        version=f"replay-v2-{tag}",
        known_at=at(105),
        origin=DataOrigin.FIXTURE,
        sessions=(
            *(session(a, s, 0, 240, SessionState.OPEN) for a, s in instruments if a is not usd),
            session(usd, source_by_asset[usd], 0, 105, SessionState.OPEN),
            session(usd, source_by_asset[usd], 105, 240, SessionState.CLOSED),
        ),
    )
    calendar = MarketCalendar((first, next_calendar))
    requirements = tuple(
        QuoteRequirement(asset=a, source_id=s, max_age=timedelta(minutes=40))
        for a, s in instruments
    )

    def context(snapshot: FeatureSnapshot, cutoff: datetime, pin: str) -> FixtureMarketContext:
        return project_fixture_market_context(
            snapshot,
            requirements=requirements,
            expected_snapshot_sha256=pin,
            expected_cutoff=cutoff,
        )

    with admin.begin() as conn:
        _insert_fixture_replay_revisions(conn, baseline, add_sources=True)
        _persist_replay_calendar(conn, first)
    first_rows = read_fixture_feature_observations(worker, scopes=instruments, cutoff=at(60))
    assert set(first_rows) == set(baseline[:-1])
    prior = build_market_snapshot(
        first_rows,
        requirements,
        as_of=at(60),
        grid_minutes=30,
        origin=DataOrigin.FIXTURE,
        calendar=_fixture_calendar_as_of(admin, (first, next_calendar), at(60)),
        windows=(30,),
    )
    prior_context = context(prior, at(60), prior.snapshot_sha256)

    with admin.begin() as conn:
        _insert_fixture_replay_revisions(conn, later, add_sources=False)
        _persist_replay_calendar(conn, next_calendar)

    results = {}
    contexts: dict[int, FixtureMarketContext] = {}
    for minute in (60, 90, 120):
        cutoff = at(minute)
        rows = read_fixture_feature_observations(worker, scopes=instruments, cutoff=cutoff)
        assert set(rows) == {
            row
            for row in baseline + later
            if row.source_id != sibling and row.available_at <= cutoff
        }
        # Intentionally do not prefilter or order this in-memory input; both the
        # reader's eligible set and the entire final bytes of causal QA must match.
        memory = build_market_snapshot(
            reversed(baseline + later),
            requirements,
            as_of=cutoff,
            grid_minutes=30,
            origin=DataOrigin.FIXTURE,
            calendar=calendar,
            windows=(30,),
        )
        persisted = build_market_snapshot(
            rows,
            requirements,
            as_of=cutoff,
            grid_minutes=30,
            origin=DataOrigin.FIXTURE,
            calendar=_fixture_calendar_as_of(admin, (first, next_calendar), cutoff),
            windows=(30,),
        )
        assert persisted == memory and persisted.snapshot_sha256 == memory.snapshot_sha256
        # The in-memory builder independently regenerates the test pin; lookup and
        # persisted calendar reconstruction have already run against PostgreSQL.
        pin = memory.snapshot_sha256
        contexts[minute] = context(persisted, cutoff, pin)
        assert contexts[minute] == context(memory, cutoff, pin)
        results[minute] = persisted
    assert results[60] == prior and results[60].calendar_version == first.version
    assert results[60].vector()["usd_price"] == float(Decimal("50105.0000000010"))
    corrected = results[90]
    assert corrected.vector()["gold_price"] == 900.0
    assert corrected.vector()["gold_return_30m"] == float(
        log_return(Decimal("1000.0012345678"), Decimal(900))
    )
    assert [
        (p.event_key, p.revision) for p in corrected.provenance if p.key == "gold_return_30m"
    ] == [("corrected", 1)]
    last = results[120]
    assert last.calendar_version == next_calendar.version and last.vector()["gold_price"] == 1031.0
    assert last.missing == ("usd", "xau")
    assert [(issue.key, issue.reason) for issue in last.issues] == [
        ("usd", Reason.MARKET_CLOSED),
        ("xau", Reason.SOURCE_CONFLICT),
    ]
    assert {row.price_decimal for row in last.issues[-1].conflicts} == {
        "2043.0000000000",
        "2044.0000000000",
    }
    assert last.vector()["economic_reference_18k"] is None

    def check_quote(actual: FixtureObservationContext | None, expected: Observation) -> None:
        assert actual is not None and actual.kind == "OBSERVED_SYNTHETIC_INPUT"
        assert (actual.asset, actual.unit, actual.source_id) == (
            expected.asset,
            canonical_unit(expected.asset),
            expected.source_id,
        )
        assert (actual.revision, actual.payload_sha256) == (
            expected.revision,
            expected.payload_hash,
        )
        assert (actual.event_at, actual.available_at) == (expected.event_at, expected.available_at)
        assert actual.price_decimal == format(expected.price, "f")

    early_context = contexts[60]
    assert early_context == prior_context and early_context.origin is DataOrigin.FIXTURE
    assert early_context.calendar_version == first.version and early_context.unavailable == ()
    check_quote(early_context.observed_gold, baseline[1])
    comparison = early_context.comparison
    assert comparison is not None and comparison.ground_truth is False
    assert (
        comparison.kind == "DERIVED_THEORETICAL_REFERENCE" and comparison.unit is Unit.IRR_PER_GRAM
    )
    check_quote(comparison.usd, baseline[2])
    check_quote(comparison.xau, baseline[3])
    # Exact toman-to-rial conversion shifts the decimal exponent by one.
    assert comparison.usd.price_decimal == "50105.000000001"
    # Golden results from 2020 * 50105.000000001 * 0.75 / 31.1034768
    # and ln(1000.0012345678 / reference), independently evaluated at precision 50.
    assert comparison.theoretical_18k_irr_per_gram_decimal == (
        "2440533.4325840227289317057956684765222131051278486"
    )
    assert comparison.premium_log_decimal == "-7.7999706797378438901926323655269520034987564004037"

    revised = contexts[90]
    assert revised.unavailable == () and revised.calendar_version == first.version
    # The late revision moves the original quote outside the freshness window;
    # only now does the newer FX become eligible and observed gold fall back.
    check_quote(revised.observed_gold, baseline[0])
    assert revised.comparison is not None
    check_quote(revised.comparison.usd, later[1])
    check_quote(revised.comparison.xau, baseline[3])
    assert revised.comparison.theoretical_18k_irr_per_gram_decimal == (
        "2460016.7850045625767470471339718523043057360069791"
    )

    refused_comparison = contexts[120]
    assert refused_comparison.calendar_version == next_calendar.version
    check_quote(refused_comparison.observed_gold, later[2])
    assert refused_comparison.comparison is None and refused_comparison.unavailable == (
        (usd, QuoteUnavailable.MARKET_CLOSED),
        (xau, QuoteUnavailable.SOURCE_CONFLICT),
    )

    # A later malformed but physically stored fixture row cannot taint the
    # earlier cutoff. Once known, it refuses the entire bounded read rather
    # than silently omitting unknown provenance or copying a long wire value.
    oversize = quote(gold, "q" * 513, 1, 121, 121, "1032")
    with admin.begin() as conn:
        _insert_fixture_replay_revisions(conn, (oversize,), add_sources=False)
    earlier = read_fixture_feature_observations(worker, scopes=instruments, cutoff=at(120))
    assert oversize not in earlier
    assert (
        build_market_snapshot(
            earlier,
            requirements,
            as_of=at(120),
            grid_minutes=30,
            origin=DataOrigin.FIXTURE,
            calendar=_fixture_calendar_as_of(admin, (first, next_calendar), at(120)),
            windows=(30,),
        )
        == last
    )
    with pytest.raises(FixtureFeatureReplayError, match="could not be verified"):
        read_fixture_feature_observations(worker, scopes=instruments, cutoff=at(150))
    with pytest.raises(FixtureFeatureReplayError, match="enabled and have fixture rights"):
        read_fixture_feature_observations(
            worker,
            scopes=((gold, f"fixture:replay-absent:{tag}"),),
            cutoff=at(60),
        )

    with pytest.raises(FixtureFeatureReplayError):
        read_fixture_feature_observations(auth_db, scopes=instruments, cutoff=at(60))
