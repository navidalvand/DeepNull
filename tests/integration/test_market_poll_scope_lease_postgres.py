"""Private queue seam only. All admissions/jobs below are disposable synthetic QA."""

from hashlib import sha256
from time import sleep
from uuid import UUID, uuid4

import pytest
from sqlalchemy import Connection, text
from sqlalchemy.exc import DBAPIError
from test_live_receipt_boundary_postgres import _STREAM, Roles, _epoch, _source
from test_live_receipt_boundary_postgres import roles as roles

pytestmark = pytest.mark.integration
_ROUTINE = "deepnull_private.claim_admitted_market_poll"


def _scope(source: str, generation: int = 1) -> str:
    return "live:" + sha256(f"{source}/{_STREAM}".encode("ascii")).hexdigest() + f".g{generation}"


def _job(conn: Connection, scope: str, *, age: str = "0 seconds") -> UUID:
    job = uuid4()
    conn.execute(
        text("""
          WITH stamp AS (SELECT clock_timestamp()-cast(:age as interval) AS due)
          INSERT INTO deepnull_private.job_runs
            (job_id,job_key,job_type,scope_key,scheduled_at,deadline_at,max_attempts,state)
          SELECT :job, 'market_poll:'||:scope||':'||extract(epoch FROM due)::text,
                 'market_poll', :scope, due, clock_timestamp()+interval '30 seconds',3,'QUEUED'
            FROM stamp
        """),
        {"job": job, "scope": scope, "age": age},
    )
    return job


def _claim(
    conn: Connection, job: UUID, source: str, epoch: int = 1, seconds: int = 10
) -> tuple[UUID, int] | None:
    result = conn.execute(
        text(f"SELECT job_id,generation FROM {_ROUTINE}(:id,:s,:k,:g,:owner,:seconds)"),
        {"id": job, "s": source, "k": _STREAM, "g": epoch, "owner": uuid4(), "seconds": seconds},
    ).one_or_none()
    return None if result is None else (result.job_id, result.generation)


def test_no_grants_and_no_generic_auth_market_claim(roles: Roles) -> None:
    for engine in (roles.worker, roles.api):
        with engine.connect() as conn, pytest.raises(DBAPIError) as err:
            _claim(conn, uuid4(), "unadmitted")
        assert err.value.orig.sqlstate == "42501"
    if roles.fixture_mode:
        with roles.admin.connect() as conn, pytest.raises(DBAPIError) as err:
            _claim(conn, uuid4(), "unadmitted")
        assert err.value.orig.sqlstate == "42501"
        return
    with roles.admin.begin() as conn:
        job = _job(conn, "not-admitted")
    with roles.worker.begin() as conn:
        assert not conn.execute(
            text("SELECT * FROM deepnull_job_api.claim_job('market_poll',:o,10)"), {"o": uuid4()}
        ).all()
    with roles.admin.connect() as conn:
        assert _claim(conn, job, "unadmitted") is None
        assert conn.execute(
            text("SELECT state,attempt FROM deepnull_private.job_runs WHERE job_id=:id"),
            {"id": job},
        ).one() == ("QUEUED", 0)


def test_exact_affinity_atomic_rollback_and_competing_lease(roles: Roles) -> None:
    if roles.fixture_mode:
        with roles.admin.connect() as conn, pytest.raises(DBAPIError) as err:
            _claim(conn, uuid4(), "synthetic-queue")
        assert err.value.orig.sqlstate == "42501"
        return
    with roles.admin.begin() as setup:
        source, mapping = _source(setup)
        _epoch(setup, source, mapping)
        wrong = _job(setup, "wrong-scope")
        before = _job(setup, _scope(source), age="2 seconds")
        target = _job(setup, _scope(source))
        peer = _job(setup, _scope(source))
    with roles.admin.connect() as a, roles.admin.connect() as b:
        assert _claim(a, wrong, source) is None
        assert _claim(a, before, source) is None
        assert _claim(a, target, source, epoch=2) is None
        assert _claim(a, target, source) == (target, 1)
        assert _claim(b, target, source) is None
        assert _claim(b, peer, source) is None
        b.rollback()
        a.rollback()
        assert (
            a.execute(
                text("SELECT count(*) FROM deepnull_private.job_run_events WHERE job_id=:id"),
                {"id": target},
            ).scalar_one()
            == 1
        )
        assert _claim(a, target, source, seconds=1) == (target, 1)
        a.commit()
        assert _claim(b, peer, source) is None
        sleep(1.05)
        assert _claim(b, target, source, seconds=1) == (target, 2)
        sleep(1.05)
        with pytest.raises(DBAPIError) as err:
            b.commit()
        assert err.value.orig.sqlstate == "P0002"
    with roles.admin.begin() as conn:
        assert _claim(conn, target, source) == (target, 2)
    with roles.admin.begin() as conn:
        _epoch(conn, source, mapping, generation=2, state="REVOKED")
        _epoch(conn, source, mapping, generation=3)
        assert _claim(conn, peer, source, epoch=1) is None
        assert _claim(conn, peer, source, epoch=3) is None
        fresh = _job(conn, _scope(source, 3))
        assert (
            _claim(conn, fresh, source, epoch=3) is None
        )  # Previous running generation excludes it.
        another, mapping2 = _source(conn)
        _epoch(conn, another, mapping2)
        old = _job(conn, _scope(another))
        _epoch(conn, another, mapping2, generation=2, state="REVOKED")
        _epoch(conn, another, mapping2, generation=3)
        assert _claim(conn, old, another, epoch=1) is None
        assert _claim(conn, old, another, epoch=3) is None
        new = _job(conn, _scope(another, 3))
        assert _claim(conn, new, another, epoch=3) == (new, 1)


def test_no_claim_during_revocation_or_after_revoked_commit(roles: Roles) -> None:
    if roles.fixture_mode:
        with roles.admin.connect() as conn:
            assert conn.exec_driver_sql("SELECT public.dn_fixture_db()").scalar_one()
        return
    with roles.admin.begin() as conn:
        source, mapping = _source(conn)
        _epoch(conn, source, mapping)
        job = _job(conn, _scope(source))
    with roles.admin.begin() as revoker, roles.admin.begin() as claimant:
        _epoch(revoker, source, mapping, generation=2, state="REVOKED")
        assert _claim(claimant, job, source) is None  # SKIP LOCKED, never sees stale approval.
    with roles.admin.connect() as conn:
        assert _claim(conn, job, source) is None
        assert conn.execute(
            text("SELECT state,attempt FROM deepnull_private.job_runs WHERE job_id=:id"),
            {"id": job},
        ).one() == ("QUEUED", 0)
