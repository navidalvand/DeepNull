"""Synthetic holdout identity/evidence tests with real disposable PostgreSQL only."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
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

from deepnull.storage import make_engine
from deepnull.storage.postgres import SCHEMA_REVISION

pytestmark = pytest.mark.integration
_ROOT = Path(__file__).resolve().parents[2]
_DAY = timedelta(days=1)
_T = datetime(2000, 1, 1, tzinfo=UTC)
_ACCESS = text("""
    INSERT INTO deepnull_private.holdout_accesses (
      access_id,asset_id,grid_minutes,origin_kind,first_origin,last_origin,origin_count,
      origins_sha256,dataset_sha256,split_sha256,preregistration_sha256,comparison_sha256,
      authorization_sha256,preregistered_at,actor,reserved_at,reserved_by_db_role,reservation_xact
    ) VALUES (:id,:asset,:grid,:cohort,:first,:last,:count,:origins,:data,:split,:prereg,:comparison,
      :authorization,:frozen,:actor,:override_clock,'attempted-db-user','0'::xid8)
    RETURNING access_id,reserved_at,reserved_by_db_role,reservation_xact::text
""")
_RESULT = text("""
    INSERT INTO deepnull_private.holdout_results (
      access_id,status,report_sha256,review_sha256,actor,recorded_at,recorded_by_db_role
    ) VALUES (:id,:status,:report,:review,:actor,:override_clock,'attempted-db-user')
    RETURNING recorded_at,recorded_by_db_role,status
""")


def _engine(env: str, pattern: str):
    url = getenv(env)
    if not url:
        pytest.skip(f"Set {env} for disposable PostgreSQL protection checks")
    db = make_url(url).database or ""
    if not fullmatch(pattern, db):
        pytest.fail("Use only dedicated disposable holdout-test databases")
    engine = make_engine(url)
    try:
        with engine.begin() as conn:
            assert conn.execute(text("SELECT current_database()")).scalar_one() == db
            config = Config(str(_ROOT / "alembic.ini"))
            config.attributes["connection"] = conn
            command.upgrade(config, "head")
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


@contextmanager
def _isolated(engine):
    with engine.connect() as conn, conn.begin() as txn:
        try:
            yield conn
        finally:
            txn.rollback()


def _hash(s: str) -> str:
    return sha256(s.encode()).hexdigest()


def _access(**kwargs):
    identity = uuid4()
    return {
        "id": identity,
        "asset": "GOLD_18K_IRR_PER_GRAM",
        "grid": 30,
        "cohort": "AUTHENTIC",
        "first": _T,
        "last": _T + 5 * _DAY,
        "count": 25,
        "frozen": _T + 6 * _DAY,
        "actor": "qa-reviewed-owner",
        "override_clock": _T,
        **{
            key: _hash(f"synthetic-{identity}-{key}")
            for key in ("origins", "data", "split", "prereg", "comparison", "authorization")
        },
    } | kwargs


def _result(access, status="PASS", **kwargs):
    identity = uuid4()
    return {
        "id": access["id"],
        "status": status,
        "report": _hash(f"synthetic-{identity}-report"),
        "review": None if status == "ABORTED" else _hash(f"synthetic-{identity}-review"),
        "actor": "qa-independent-reviewer",
        "override_clock": _T,
    } | kwargs


def _exec_error(conn, stmt, params=None, *, codes):
    with pytest.raises(DBAPIError) as caught, conn.begin_nested():
        conn.execute(stmt, params or {})
    assert caught.value.orig.sqlstate in codes


def _distant_window():
    # Committed tests consume one tiny randomly spaced period in the synthetic companion
    # DB. Do not delete the ledger between runs; a fixture cleanup is not a reset token.
    return datetime(1700, 1, 1, tzinfo=UTC) + SystemRandom().randrange(0, 100_000) * _DAY


def test_remanifest_subset_and_closed_boundary_overlaps_are_rejected(auth_db):
    with _isolated(auth_db) as conn:
        a = _access()
        persisted = conn.execute(_ACCESS, a).one()
        assert persisted.reserved_at > _T and persisted.reservation_xact != "0"
        assert (
            persisted.reserved_by_db_role == conn.execute(text("SELECT session_user")).scalar_one()
        )
        conflicting = (
            _access(),  # all different cryptographic identities, same cohort range
            _access(first=a["first"] + _DAY, last=a["last"] - _DAY),  # subset
            _access(first=a["last"], last=a["last"] + 3 * _DAY),  # shared last/first origin
            _access(first=a["first"] - 3 * _DAY, last=a["last"] + 3 * _DAY),  # superset
        )
        for b in conflicting:
            _exec_error(conn, _ACCESS, b, codes={"23P01"})
        conn.execute(
            _ACCESS, _access(first=a["last"] + timedelta(microseconds=1), last=a["last"] + 3 * _DAY)
        )
        conn.execute(_ACCESS, _access(grid=60))  # exact scope is asset+verified grid


@pytest.mark.parametrize("field", ["origins", "split", "authorization"])
def test_cryptographic_identity_cannot_be_reused_even_with_changed_range(auth_db, field):
    with _isolated(auth_db) as conn:
        a = _access()
        conn.execute(_ACCESS, a)
        fresh = _access(first=_T + 30 * _DAY, last=_T + 35 * _DAY, **{field: a[field]})
        _exec_error(conn, _ACCESS, fresh, codes={"23505"})


@pytest.mark.parametrize(
    "changed",
    [
        dict(first="infinity"),
        dict(first=_T + 20 * _DAY),
        dict(count=1),
        dict(count=0),
        dict(cohort="FIXTURE"),
        dict(grid=17),
        dict(asset="USD_IRR_FREE"),
        dict(origins="short"),
        dict(actor="\tforged"),
        dict(last=datetime(2999, 1, 1, tzinfo=UTC)),
        dict(frozen=datetime(2999, 1, 1, tzinfo=UTC)),
    ],
)
def test_invalid_or_unmatured_cohort_refused(auth_db, changed):
    with _isolated(auth_db) as conn:
        _exec_error(conn, _ACCESS, _access(**changed), codes={"23514", "22000"})


def test_disposable_fixture_database_cannot_reserve_or_forge_authentic_scope(fixture_db):
    with _isolated(fixture_db) as conn:
        for cohort in ("AUTHENTIC", "FIXTURE"):
            _exec_error(conn, _ACCESS, _access(cohort=cohort), codes={"23514"})


def test_same_transaction_result_never_possible_even_under_explicit_savepoint(auth_db):
    with _isolated(auth_db) as conn:
        a = _access()
        conn.execute(_ACCESS, a)
        _exec_error(conn, _RESULT, _result(a), codes={"23514"})
        _exec_error(conn, _RESULT, _result(_access()), codes={"23503"})
        assert (
            conn.execute(
                text("SELECT count(*) FROM deepnull_private.holdout_results WHERE access_id=:id"), a
            ).scalar_one()
            == 0
        )


@pytest.mark.parametrize("status", ["PASS", "FAIL", "ABORTED"])
def test_reservation_survives_failure_and_reports_are_write_once_in_later_commit(auth_db, status):
    date = _distant_window()
    a = _access(first=date, last=date + _DAY)
    with auth_db.begin() as conn:
        reserved = conn.execute(_ACCESS, a).one()
    with _isolated(auth_db) as conn:
        # Attempt failed before final commit; that never permits a new first access.
        _exec_error(conn, _ACCESS, _access(first=date, last=date + _DAY), codes={"23P01"})
        _exec_error(
            conn,
            _RESULT,
            _result(a, status, review=_hash("wrong") if status == "ABORTED" else None),
            codes={"23514"},
        )
    record = _result(a, status)
    with auth_db.begin() as conn:
        out = conn.execute(_RESULT, record).one()
        assert (
            out.recorded_at >= reserved.reserved_at
            and out.recorded_at > _T
            and out.status == status
        )
        assert out.recorded_by_db_role == conn.execute(text("SELECT session_user")).scalar_one()
    with _isolated(auth_db) as conn:
        _exec_error(conn, _RESULT, _result(a, "ABORTED"), codes={"23505"})
        sibling = _access(first=date + 2 * _DAY, last=date + 3 * _DAY)
        _exec_error(conn, _ACCESS, _access(first=date, last=date + _DAY), codes={"23P01"})
        for table in ("holdout_accesses", "holdout_results"):
            for sql in (
                f"UPDATE deepnull_private.{table} SET actor=actor WHERE false",
                f"DELETE FROM deepnull_private.{table} WHERE false",
                f"TRUNCATE deepnull_private.{table} CASCADE",
            ):
                _exec_error(conn, text(sql), codes={"55000"})
        conn.execute(_ACCESS, sibling)  # unrelated scope remains usable


def test_concurrent_same_range_reservation_allows_only_one_committed_access(auth_db):
    t = _distant_window()
    second_pid = Queue(maxsize=1)
    first = _access(first=t, last=t + _DAY)
    second = _access(first=t + timedelta(minutes=30), last=t + 2 * _DAY)

    def other_reservation():
        try:
            with auth_db.begin() as conn:
                conn.execute(text("SET LOCAL statement_timeout = '8s'"))
                second_pid.put(conn.execute(text("SELECT pg_backend_pid()")).scalar_one())
                conn.execute(_ACCESS, second)
        except DBAPIError as exc:
            return exc.orig.sqlstate
        return None

    with ThreadPoolExecutor(max_workers=1) as pool:
        with auth_db.begin() as conn:
            conn.execute(_ACCESS, first)
            loser = pool.submit(other_reservation)
            pid = second_pid.get(timeout=5)
            deadline = monotonic() + 4
            while True:
                waiting = conn.execute(
                    text("SELECT EXISTS(SELECT FROM pg_locks WHERE pid=:pid AND NOT granted)"),
                    {"pid": pid},
                ).scalar_one()
                if waiting:
                    break
                assert monotonic() < deadline, (
                    "overlapping INSERT did not block on its uncommitted rival"
                )
                sleep(0.01)
        assert loser.result(timeout=12) == "23P01"
    with auth_db.begin() as conn:
        assert (
            conn.execute(
                text("SELECT count(*) FROM deepnull_private.holdout_accesses WHERE access_id=:id"),
                first,
            ).scalar_one()
            == 1
        )
        conn.execute(_RESULT, _result(first, "ABORTED"))


def test_private_tables_and_triggers_have_no_runtime_or_public_grants(auth_db):
    with auth_db.connect() as conn:
        for table in ("holdout_accesses", "holdout_results"):
            fq = f"deepnull_private.{table}"
            public = conn.execute(
                text("""SELECT count(*) FROM pg_class c, LATERAL aclexplode(
                coalesce(c.relacl,acldefault('r',c.relowner))) a
                WHERE c.oid=to_regclass(:fq) AND a.grantee=0"""),
                {"fq": fq},
            ).scalar_one()
            assert public == 0
            assert not conn.execute(
                text("""SELECT EXISTS(
                SELECT FROM pg_roles WHERE rolname IN ('deepnull_api','deepnull_worker')
                  AND has_table_privilege(oid,:fq,'SELECT,INSERT,UPDATE,DELETE,TRUNCATE'))"""),
                {"fq": fq},
            ).scalar_one()
        for name in ("stamp_holdout_access", "stamp_holdout_result"):
            fq = f"deepnull_private.{name}()"
            assert not conn.execute(
                text("""SELECT EXISTS(
                SELECT FROM pg_roles WHERE rolname IN ('deepnull_api','deepnull_worker')
                  AND has_function_privilege(oid,:fq,'EXECUTE'))"""),
                {"fq": fq},
            ).scalar_one()
            assert not conn.execute(
                text("""SELECT EXISTS(SELECT FROM pg_proc f,
                 LATERAL aclexplode(coalesce(f.proacl,acldefault('f',f.proowner))) a
                 WHERE f.oid=to_regprocedure(:fq) AND a.grantee=0)"""),
                {"fq": fq},
            ).scalar_one()


def test_production_shape_downgrade_refuses_to_delete_consumption_evidence(auth_db):
    with _isolated(auth_db) as conn:
        cfg = Config(str(_ROOT / "alembic.ini"))
        cfg.attributes["connection"] = conn
        with (
            pytest.raises(
                DBAPIError, match="Downgrade restricted to disposable fixture/test databases"
            ),
            conn.begin_nested(),
        ):
            command.downgrade(cfg, "p09_0004")
        assert (
            conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            == SCHEMA_REVISION
        )


def test_upgrade_from_p09_rebuilds_empty_fixture_ledger(fixture_db):
    for revision in "p09_0004", "head":
        with fixture_db.begin() as conn:
            config = Config(str(_ROOT / "alembic.ini"))
            config.attributes["connection"] = conn
            if revision != "head":
                command.downgrade(config, revision)
                assert (
                    conn.execute(
                        text("SELECT to_regclass('deepnull_private.holdout_accesses')")
                    ).scalar_one()
                    is None
                )
            else:
                command.upgrade(config, revision)
                assert (
                    conn.execute(
                        text("SELECT count(*) FROM deepnull_private.holdout_accesses")
                    ).scalar_one()
                    == 0
                )
