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
from deepnull.domain.assets import Asset, Unit
from deepnull.domain.forecast import Direction
from deepnull.domain.observations import (
    AvailabilityBasis,
    DataOrigin,
    Observation,
    Quality,
    QuoteKind,
)
from deepnull.features.builder import QuoteRequirement, build_market_snapshot
from deepnull.features.calendar import CalendarVersion, MarketCalendar, MarketSession, SessionState
from deepnull.features.labels import LabelPolicy, OutcomeStatus, decide_label_origin, resolve_label
from deepnull.operations.slot_plan import PlanState, plan_slots
from deepnull.policy.quality import VerifiedCadence, calendar_revision_sha256
from deepnull.storage import make_engine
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
