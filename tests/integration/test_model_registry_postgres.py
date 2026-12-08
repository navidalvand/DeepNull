"""Disposable PostgreSQL registry fences, with synthetic and never-authorizing attestations."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from os import getenv
from pathlib import Path
from queue import Queue
from random import SystemRandom
from re import fullmatch
from time import monotonic, sleep
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import make_url, text
from sqlalchemy.exc import DBAPIError

from deepnull.domain.observations import DataOrigin
from deepnull.models.registry_policy import (
    Action,
    Actor,
    BundleHealth,
    BundleManifest,
    Change,
    Command,
    Preregistration,
    RegistryEvent,
    RegistryRefused,
    Review,
    ReviewKind,
    Role,
    Scope,
    Stage,
    Track,
    admit_shadow,
    register_candidate,
    validate_candidate,
)
from deepnull.storage import make_engine
from deepnull.storage.postgres import SCHEMA_REVISION
from deepnull.storage.registry import (
    persist_candidate,
    persist_pointer,
    read_pointer,
)
from deepnull.training.splits import freeze_splits

pytestmark = pytest.mark.integration
_ROOT = Path(__file__).resolve().parents[2]
_UTC2000 = datetime(2000, 1, 1, tzinfo=UTC)
_ASSET = "GOLD_18K_IRR_PER_GRAM"
_DAY = timedelta(days=1)
_OWNER = Actor(subject="synthetic-owner", role=Role.OWNER)
_OPERATOR = Actor(subject="synthetic-operator", role=Role.OPERATOR)
_REVIEWER = Actor(subject="synthetic-reviewer", role=Role.REVIEWER)
_ENGINEER = Actor(subject="synthetic-engineer", role=Role.ENGINEER)


def _engine(env, pattern):
    url = getenv(env)
    if not url:
        pytest.skip(f"Set {env} for disposable PostgreSQL registry verification")
    db = make_url(url).database or ""
    if not fullmatch(pattern, db):
        pytest.fail("Registry integration must use a dedicated disposable database")
    engine = make_engine(url)
    try:
        with engine.begin() as conn:
            assert conn.execute(text("SELECT current_database()")).scalar_one() == db
            cfg = Config(str(_ROOT / "alembic.ini"))
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "head")
        yield engine
    finally:
        engine.dispose()


@pytest.fixture(scope="module")
def auth_db():
    yield from _engine(
        "DEEPNULL_TEST_AUTH_MIGRATE_DATABASE_URL", r"deepnull_collectcheck_[a-z0-9_]+"
    )


@pytest.fixture(scope="module")
def fixture_db():
    yield from _engine("DEEPNULL_TEST_DATABASE_URL", r"deepnull_test(?:_[a-z0-9_]+)?")


def _h(label):
    return sha256(label.encode()).hexdigest()


def _now(conn):
    return conn.execute(text("SELECT clock_timestamp()")).scalar_one()


def _command(conn, actor, gen):
    return Command(
        actor=actor, expected_generation=gen, reason_sha256=_h("synthetic reason"), at=_now(conn)
    )


def _refused(conn, callback, *, code="23514", pattern=None):
    with pytest.raises(DBAPIError, match=pattern) as error, conn.begin_nested():
        callback()
    assert error.value.orig.sqlstate == code


def _reg(conn, scope, *, origin=DataOrigin.OBSERVED, research=False):
    seed = uuid4().hex
    data_sha = _h(seed + "dataset")
    start = (
        datetime(1700, 1, 1, microsecond=123456, tzinfo=UTC)
        + SystemRandom().randrange(0, 100_000) * _DAY
    )
    origins = tuple(start + timedelta(hours=i) for i in range(90))
    frozen = freeze_splits(
        origins,
        dataset_sha256=data_sha,
        data_mode="FIXTURE" if origin is DataOrigin.FIXTURE else "AUTHENTIC",
        label_available_at={origin: origin + timedelta(minutes=70) for origin in origins[:72]},
    )
    prereg = Preregistration(
        frozen_at=_UTC2000,
        owner=_OWNER,
        owner_receipt_sha256=_h(seed + "policy consent"),
        acceptance_sha256=_h(seed + "criteria"),
        split_sha256=frozen.sha256,
    )
    m = BundleManifest(
        scope=scope,
        origin=origin,
        research_only=research,
        model_sha256=_h(seed + "native"),
        feature_sha256=_h(seed + "columns"),
        calibration_sha256=_h(seed + "calibration"),
        policy_sha256=_h(seed + "gate"),
        data_sha256=data_sha,
        preregistration_sha256=prereg.sha256,
        build_sha256=_h(seed + "build"),
    )
    change = register_candidate(m, prereg, _command(conn, _ENGINEER, 0))
    persist_candidate(conn, change)
    return change.state, frozen


def _holdout(auth_db, candidate, frozen, status="PASS", *, result_actor=_REVIEWER.subject, **bound):
    """Store synthetic receipt hashes with actual DB timestamps and two real commits."""
    access = uuid4()
    key = access.hex
    seal = frozen.holdout
    with auth_db.begin() as conn:
        conn.execute(
            text("""INSERT INTO deepnull_private.holdout_accesses (
            access_id,asset_id,grid_minutes,origin_kind,first_origin,last_origin,origin_count,origins_sha256,
            dataset_sha256,split_sha256,preregistration_sha256,comparison_sha256,authorization_sha256,preregistered_at,actor)
            VALUES (:access,:asset,:grid,'AUTHENTIC',:first,:last,:count,:origins,:data,:split,:prereg,:bundle,:auth,:frozen,'synthetic-owner')
        """),
            {
                "access": access,
                "asset": _ASSET,
                "grid": candidate.manifest.scope.grid_minutes,
                "first": seal.first,
                "last": seal.last,
                "count": seal.count,
                "origins": seal.origins_sha256,
                "data": candidate.manifest.data_sha256,
                "split": candidate.preregistration.split_sha256,
                "prereg": candidate.preregistration.sha256,
                "bundle": candidate.manifest.sha256,
                "auth": _h(key + "holdout consent"),
                "frozen": candidate.preregistration.frozen_at,
            }
            | bound,
        )
    report, attestation = _h(key + "report"), _h(key + "review")
    with auth_db.begin() as conn:
        recorded = conn.execute(
            text("""INSERT INTO deepnull_private.holdout_results(
            access_id,status,report_sha256,review_sha256,actor)
            VALUES (:access,:status,:report,:review,:actor) RETURNING recorded_at
        """),
            {
                "access": access,
                "status": status,
                "report": report,
                "review": attestation,
                "actor": result_actor,
            },
        ).scalar_one()
    review = Review(
        reviewer=_REVIEWER,
        kind=ReviewKind.HOLDOUT,
        bundle_sha256=candidate.manifest.sha256,
        input_sha256=candidate.manifest.holdout_input_sha256,
        report_sha256=report,
        attestation_sha256=attestation,
        created_at=recorded,
        reviewed_at=recorded,
        passed=status == "PASS",
    )
    return access, review


def _qualified(auth_db, scope):
    """A fixture shape for PostgreSQL, not a pure-policy approval or elapsed shadow evidence."""
    with auth_db.begin() as conn:
        reg, frozen = _reg(conn, scope)
    access, review = _holdout(auth_db, reg, frozen)
    with auth_db.begin() as conn:
        validated = validate_candidate(reg, review, _command(conn, _REVIEWER, 1))
        persist_candidate(conn, validated, holdout_access_id=access, frozen_split=frozen)
        shadow = admit_shadow(validated.state, _command(conn, _OPERATOR, 2))
        persist_candidate(conn, shadow)
        # Exercises the storage contract for already-authenticated projection only. The
        # pure module independently verifies statistical/time gates; no real records exist.
        sha = _h(reg.manifest.sha256 + "SQL-approved-state")
        values = {
            "event": _h(sha + "event"),
            "bundle": reg.manifest.sha256,
            "prev": shadow.state.sha256,
            "state": sha,
            "reason": _h("synthetic phase"),
            "evidence": _h(sha + "approval"),
            "prospective": _h(sha + "projection"),
            "review": _h(sha + "prospective review"),
            "ledger": _h(sha + "shadow projection"),
            "receipt": _h(sha + "new owner consent"),
            "at": _now(conn),
        }
        stmt = text("""INSERT INTO deepnull_private.model_lifecycle_events (
            event_sha,bundle_sha,generation,previous_sha,state_sha,action,stage,actor,actor_role,
            reason_sha,evidence_sha,prospective_sha,prospective_review_sha,shadow_ledger_sha,owner_receipt_sha,
            eligible_sessions,nonoverlap_matured,action_at)
            VALUES (:event,:bundle,4,:prev,:state,'APPROVE','APPROVED','synthetic-owner','OWNER',:reason,
              :evidence,:prospective,:review,:ledger,:receipt,:sessions,200,:at)
        """)
        _refused(conn, lambda: conn.execute(stmt, values | {"sessions": 29}))
        conn.execute(stmt, values | {"sessions": 30})
    return reg.manifest.sha256, sha


def _intent(conn, old, target, action, actor):
    active, guard = target
    new = type(old)(
        scope=old.scope,
        updated_at=_now(conn),
        generation=old.generation + 1,
        active_sha256=active,
        previous_approved_sha256=old.active_sha256
        if action is Action.SELECT
        else (None if action is Action.ROLLBACK else old.previous_approved_sha256),
        paused=action is not Action.RESUME,
    )
    health = (
        None
        if action is Action.PAUSE
        else BundleHealth(
            bundle_sha256=active,
            report_sha256=_h("synthetic health"),
            checked_at=new.updated_at,
            healthy=True,
        )
    )
    event = RegistryEvent(
        action=action,
        command=Command(
            actor=actor,
            expected_generation=old.generation,
            reason_sha256=_h("synthetic pointer"),
            at=new.updated_at,
        ),
        before_sha256=old.sha256,
        after_sha256=new.sha256,
        evidence_sha256=health.sha256 if health else None,
        candidate_guard_sha256=guard if health else None,
    )
    return Change(new, event), health


def test_exact_holdout_linkage_and_stale_lifecycle_edits(auth_db):
    scope = Scope(grid_minutes=10, track=Track.MARKET_ONLY)
    with auth_db.begin() as conn:
        c, frozen = _reg(conn, scope)
        assert read_pointer(conn, scope).paused
    access, review = _holdout(auth_db, c, frozen)
    wrong_id, wrong_review = _holdout(
        auth_db,
        c,
        frozen,
        split=_h("other split"),
        origins=_h("different eligible set for other split"),
        first=frozen.holdout.first - 20 * _DAY,
        last=frozen.holdout.last - 20 * _DAY,
    )
    with auth_db.begin() as conn:
        wrong_version = validate_candidate(c, wrong_review, _command(conn, _REVIEWER, 1))
        _refused(
            conn,
            lambda: persist_candidate(
                conn, wrong_version, holdout_access_id=wrong_id, frozen_split=frozen
            ),
            pattern="not bound",
        )  # matching receipt and report do not fix a mismatched split
        v = validate_candidate(c, review, _command(conn, _REVIEWER, 1))
        persist_candidate(conn, v, holdout_access_id=access, frozen_split=frozen)
        _refused(
            conn,
            lambda: persist_candidate(conn, v, holdout_access_id=access, frozen_split=frozen),
            code="40001",
        )
        read = conn.execute(
            text("""SELECT holdout_access_id,holdout_report_sha,holdout_cohort_sha,recorded_by_db_role
            FROM deepnull_private.model_lifecycle_events WHERE bundle_sha=:b AND stage='VALIDATED'"""),
            {"b": c.manifest.sha256},
        ).one()
        assert read.holdout_access_id == access and read.holdout_report_sha == review.report_sha256
        assert fullmatch(r"[0-9a-f]{64}", read.holdout_cohort_sha)
        assert read.recorded_by_db_role == conn.execute(text("SELECT session_user")).scalar_one()


def test_signed_failed_holdout_is_terminal_and_keeps_durable_link(auth_db):
    scope = Scope(grid_minutes=15, track=Track.AUGMENTED)
    with auth_db.begin() as conn:
        c, frozen = _reg(conn, scope)
    access, review = _holdout(auth_db, c, frozen, "FAIL")
    with auth_db.begin() as conn:
        fail = validate_candidate(c, review, _command(conn, _REVIEWER, 1))
        assert fail.state.stage is Stage.REJECTED
        persist_candidate(conn, fail, holdout_access_id=access, frozen_split=frozen)
        _refused(
            conn,
            lambda: persist_candidate(conn, fail, holdout_access_id=access, frozen_split=frozen),
            code="40001",
        )


def test_whole_pointer_pause_resume_stale_and_exact_prior_rollback(auth_db):
    scope = Scope(grid_minutes=30, track=Track.AUGMENTED)
    a, b, never = (_qualified(auth_db, scope) for _ in range(3))
    with auth_db.connect() as conn, conn.begin() as t:
        old = read_pointer(conn, scope)
        one, h1 = _intent(conn, old, a, Action.SELECT, _OWNER)
        persist_pointer(conn, one, health=h1)
        assert read_pointer(conn, scope) == one.state and one.state.paused
        _refused(conn, lambda: persist_pointer(conn, one, health=h1), code="40001")
        resumed, hr = _intent(conn, one.state, a, Action.RESUME, _OWNER)
        persist_pointer(conn, resumed, health=hr)
        paused, hp = _intent(conn, resumed.state, a, Action.PAUSE, _OPERATOR)
        persist_pointer(conn, paused, health=hp)
        two, h2 = _intent(conn, paused.state, b, Action.SELECT, _OWNER)
        persist_pointer(conn, two, health=h2)
        assert two.state.previous_approved_sha256 == a[0]
        wrong, hw = _intent(conn, two.state, never, Action.ROLLBACK, _OPERATOR)
        _refused(
            conn, lambda: persist_pointer(conn, wrong, health=hw), pattern="whole-bundle pointer"
        )
        stale, hs = _intent(
            conn, two.state, (a[0], _h("stale candidate digest")), Action.ROLLBACK, _OPERATOR
        )
        _refused(
            conn, lambda: persist_pointer(conn, stale, health=hs), pattern="exact current approved"
        )
        rollback, hb = _intent(conn, two.state, a, Action.ROLLBACK, _OPERATOR)
        persist_pointer(conn, rollback, health=hb)
        assert read_pointer(conn, scope) == rollback.state
        assert rollback.state.paused and rollback.state.active_sha256 == a[0]
        assert rollback.state.previous_approved_sha256 is None
        t.rollback()
    assert read_pointer_later(auth_db, scope) == old


def read_pointer_later(engine, scope):
    with engine.connect() as conn:
        return read_pointer(conn, scope)


def _retire(conn, target, pointer):
    bundle, guard = target
    conn.execute(
        text("""INSERT INTO deepnull_private.model_lifecycle_events (
          event_sha,bundle_sha,generation,previous_sha,state_sha,action,stage,actor,actor_role,reason_sha,
          pointer_guard_sha,action_at)
        VALUES (:event,:bundle,5,:prev,:state,'RETIRE','RETIRED','synthetic-operator','OPERATOR',:reason,:guard,:at)
    """),
        {
            "event": _h(guard + "retire"),
            "bundle": bundle,
            "prev": guard,
            "state": _h(guard + "retired state"),
            "reason": _h("synthetic retire reason"),
            "guard": pointer.sha256,
            "at": _now(conn),
        },
    )


@pytest.mark.parametrize("first_action", ["SELECT", "RETIRE"])
def test_concurrent_selection_and_retirement_cannot_both_commit(auth_db, first_action):
    scope = Scope(grid_minutes=5 if first_action == "SELECT" else 60, track=Track.AUGMENTED)
    target = _qualified(auth_db, scope)
    second_pid = Queue(maxsize=1)

    def other(stale_pointer):
        try:
            with auth_db.begin() as conn:
                conn.execute(text("SET LOCAL statement_timeout = '8s'"))
                second_pid.put(conn.execute(text("SELECT pg_backend_pid()")).scalar_one())
                if first_action == "SELECT":
                    _retire(conn, target, stale_pointer)
                else:
                    intent, proof = _intent(conn, stale_pointer, target, Action.SELECT, _OWNER)
                    persist_pointer(conn, intent, health=proof)
        except DBAPIError as e:
            return e.orig.sqlstate
        return None

    with ThreadPoolExecutor(max_workers=1) as pool:
        with auth_db.begin() as conn:
            pointer = read_pointer(conn, scope)
            if first_action == "SELECT":
                intent, proof = _intent(conn, pointer, target, Action.SELECT, _OWNER)
                persist_pointer(conn, intent, health=proof)
            else:
                _retire(conn, target, pointer)
            future = pool.submit(other, pointer)
            pid = second_pid.get(timeout=5)
            deadline = monotonic() + 4
            while not conn.execute(
                text("SELECT EXISTS(SELECT FROM pg_locks WHERE pid=:pid AND NOT granted)"),
                {"pid": pid},
            ).scalar_one():
                assert monotonic() < deadline, "cross-scope guard did not serialize writers"
                sleep(0.01)
        assert future.result(timeout=12) == "23514"
    final = read_pointer_later(auth_db, scope)
    assert (final.active_sha256 == target[0]) == (first_action == "SELECT")


def test_higher_isolation_rejected_and_registry_metadata_immutable(auth_db):
    scope = Scope(grid_minutes=60, track=Track.MARKET_ONLY)
    with (
        auth_db.connect().execution_options(isolation_level="REPEATABLE READ") as conn,
        conn.begin(),
    ):
        _refused(conn, lambda: _reg(conn, scope), code="0A000")
    with auth_db.begin() as conn:
        for table in (
            "registry_scopes",
            "model_bundles",
            "model_lifecycle_events",
            "model_pointer_events",
        ):
            _refused(
                conn,
                lambda table=table: conn.execute(
                    text(f"DELETE FROM deepnull_private.{table} WHERE false")
                ),
                code="55000",
            )
        c, _ = _reg(conn, scope)
        # Deferred trigger must prevent unaudited bundle rows at transaction commit.
        _refused(
            conn, lambda: _provoke_missing_registration(conn, c), pattern="registration audit event"
        )


def _provoke_missing_registration(conn, c):
    conn.execute(
        text("""INSERT INTO deepnull_private.model_bundles
        SELECT :new,asset_id,grid_minutes,track,origin_kind,research_only,model_sha,feature_sha,
               calibration_sha,policy_sha,dataset_sha,split_sha,preregistration_sha,build_sha,
               submitting_actor,preregistered_owner,preregistered_at,min_sessions,min_nonoverlap
        FROM deepnull_private.model_bundles WHERE bundle_sha=:old"""),
        {"old": c.manifest.sha256, "new": _h(c.manifest.sha256 + "unregistered")},
    )
    conn.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))


def test_fixture_can_register_research_but_never_promote_nominally(fixture_db):
    scope = Scope(grid_minutes=30, track=Track.MARKET_ONLY)
    with fixture_db.begin() as conn:
        c, _ = _reg(conn, scope, origin=DataOrigin.FIXTURE, research=True)
        p = read_pointer(conn, scope)
        assert p.generation == 0 and p.paused and p.active_sha256 is None
        _refused(conn, lambda: _reg(conn, scope), code="23514")
        bad, proof = _intent(conn, p, (c.manifest.sha256, c.sha256), Action.SELECT, _OWNER)
        _refused(conn, lambda: persist_pointer(conn, bad, health=proof), code="23514")


def test_no_new_runtime_grants_and_no_authentic_downgrade(auth_db):
    with auth_db.begin() as conn:
        for table in (
            "registry_scopes",
            "model_bundles",
            "model_lifecycle_events",
            "model_pointer_events",
            "active_bundles",
        ):
            assert not conn.execute(
                text("""SELECT EXISTS(SELECT FROM pg_roles WHERE rolname IN
              ('deepnull_api','deepnull_worker','deepnull_job_api') AND
              has_table_privilege(oid,:fq,'SELECT,INSERT,UPDATE,DELETE,TRUNCATE'))"""),
                {"fq": f"deepnull_private.{table}"},
            ).scalar_one()
        cfg = Config(str(_ROOT / "alembic.ini"))
        cfg.attributes["connection"] = conn
        _refused(
            conn,
            lambda: command.downgrade(cfg, "p09_0006"),
            code="P0001",
            pattern="Downgrade restricted to disposable fixture/test databases",
        )
        assert (
            conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            == SCHEMA_REVISION
        )


@pytest.mark.parametrize("mutated", ["actor", "origins", "first", "last", "count"])
def test_registry_rejects_mismatched_review_principal_or_frozen_cohort(auth_db, mutated):
    scope = Scope(grid_minutes=10, track=Track.AUGMENTED)
    with auth_db.begin() as conn:
        candidate, frozen = _reg(conn, scope)
    seal = frozen.holdout
    violations = {
        "actor": dict(result_actor="another-reviewer"),
        "origins": dict(origins=_h("different eligible set")),
        "first": dict(first=seal.first + timedelta(microseconds=1)),
        "last": dict(last=seal.last - timedelta(microseconds=1)),
        "count": dict(count=seal.count + 1),
    }
    access, review = _holdout(auth_db, candidate, frozen, **violations[mutated])
    with auth_db.begin() as conn:
        valid = validate_candidate(candidate, review, _command(conn, _REVIEWER, 1))
        _refused(
            conn,
            lambda: persist_candidate(conn, valid, holdout_access_id=access, frozen_split=frozen),
            pattern="not bound",
        )
        assert (
            conn.execute(
                text(
                    "SELECT count(*) FROM deepnull_private.model_lifecycle_events WHERE bundle_sha=:b"
                ),
                {"b": candidate.manifest.sha256},
            ).scalar_one()
            == 1
        )
        with pytest.raises(RegistryRefused, match="original frozen split"):
            persist_candidate(conn, valid, holdout_access_id=access)
        changed = replace(
            frozen, holdout=replace(seal, origins_sha256=_h("tampered immutable split"))
        )
        with pytest.raises(RegistryRefused, match="authenticated preregistered dataset"):
            persist_candidate(conn, valid, holdout_access_id=access, frozen_split=changed)
