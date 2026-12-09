"""Private atomic poll receipt on disposable PostgreSQL; synthetic evidence only."""

import json
from uuid import UUID, uuid4

import pytest
from sqlalchemy import Connection, text
from sqlalchemy.exc import DBAPIError
from test_live_receipt_boundary_postgres import _STREAM, Roles, _epoch, _evidence, _source
from test_live_receipt_boundary_postgres import roles as roles
from test_market_poll_scope_lease_postgres import _job, _scope

pytestmark = pytest.mark.integration
_TABLE = "deepnull_private.market_live_receipts"
_RUN = "deepnull_private.commit_admitted_market_poll_receipt"
_JOBS = "deepnull_private.job_runs"
_COLUMNS = dict(
    zip(
        [
            "request_id",
            "source_id",
            "stream_key",
            "admission_generation",
            "asset_id",
            "price_unit",
            "raw_unit",
            "event_key",
            "payload_sha256",
            "payload_bytes",
            "parser_version",
            "raw_value",
            "price",
            "event_at",
            "request_started_at",
            "received_at",
            "parsed_at",
            "recorded_at",
        ],
        [
            "id",
            "source",
            "stream",
            "generation",
            "asset",
            "price_unit",
            "raw_unit",
            "event_key",
            "payload",
            "bytes",
            "parser",
            "raw",
            "price",
            "event_at",
            "request_at",
            "received_at",
            "parsed_at",
            "recorded_at",
        ],
        strict=True,
    )
)


def _fact(conn: Connection, source: str) -> dict[str, object]:
    values = _evidence(conn, source)
    return {col: values[key] for col, key in _COLUMNS.items()}


def _claim(conn: Connection, job: UUID, source: str, *, seconds: int = 30) -> UUID:
    owner = uuid4()
    assert (
        conn.execute(
            text("""
              SELECT job_id FROM deepnull_private.claim_admitted_market_poll(
                :job,:source,:stream,1,:owner,:seconds)
            """),
            {"job": job, "source": source, "stream": _STREAM, "owner": owner, "seconds": seconds},
        ).scalar_one()
        == job
    )
    return owner


def _finish(
    conn: Connection, job: UUID, owner: UUID, fact: dict[str, object], *, attempt: int = 1
) -> object:
    return conn.execute(
        text(
            f"SELECT {_RUN}(:job,:owner,:generation,jsonb_populate_record(NULL::{_TABLE},cast(:fact as jsonb)))"
        ),
        {"job": job, "owner": owner, "generation": attempt, "fact": json.dumps(fact, default=str)},
    ).scalar_one()


def _state(conn: Connection, job: UUID) -> tuple[str, int, int]:
    row = conn.execute(
        text(f"""
          SELECT state,generation,(SELECT count(*) FROM {_TABLE} WHERE poll_job_id=:id)
          FROM {_JOBS} WHERE job_id=:id
        """),
        {"id": job},
    ).one()
    return row[0], row[1], row[2]


def _setup(conn: Connection, *, seconds: int = 30) -> tuple[str, UUID, UUID, UUID]:
    source, mapping = _source(conn)
    _epoch(conn, source, mapping)
    job = _job(conn, _scope(source))
    return source, mapping, job, _claim(conn, job, source, seconds=seconds)


def test_atomic_success_ordinary_rollback_and_request_id_replay(roles: Roles) -> None:
    if roles.fixture_mode:
        with roles.admin.connect() as conn, pytest.raises(DBAPIError) as err:
            _finish(conn, uuid4(), uuid4(), {})
        assert err.value.orig.sqlstate == "42501"
        return
    with roles.admin.begin() as conn:
        source, _, job, owner = _setup(conn)
    with roles.admin.connect() as tx, roles.admin.connect() as observe:
        fact = _fact(tx, source)
        assert _finish(tx, job, owner, fact) is not None
        assert _state(tx, job) == ("SUCCEEDED", 1, 1)
        assert _state(observe, job) == ("RUNNING", 1, 0)
        tx.rollback()
        assert _state(observe, job) == ("RUNNING", 1, 0)
        assert _finish(tx, job, owner, fact) is not None
        tx.commit()
        assert _state(observe, job) == ("SUCCEEDED", 1, 1)
        with pytest.raises(DBAPIError) as ended:
            _finish(tx, job, owner, fact)
        assert ended.value.orig.sqlstate == "P0002"
    with roles.admin.begin() as conn:
        another = _job(conn, _scope(source))
        owner2 = _claim(conn, another, source)
        repeat = {**_fact(conn, source), "request_id": fact["request_id"]}
        with pytest.raises(DBAPIError) as duplicate, conn.begin_nested():
            _finish(conn, another, owner2, repeat)
        assert duplicate.value.orig.sqlstate == "23505"
        assert _state(conn, another) == ("RUNNING", 1, 0)


def test_role_generic_success_cancel_wrong_request_and_revocation(roles: Roles) -> None:
    for engine in (roles.worker, roles.api):
        with engine.connect() as conn, pytest.raises(DBAPIError) as blocked:
            _finish(conn, uuid4(), uuid4(), {})
        assert blocked.value.orig.sqlstate == "42501"
    if roles.fixture_mode:
        return
    with roles.admin.begin() as conn:
        source, mapping, job, owner = _setup(conn)
    settle = text("SELECT deepnull_job_api.settle_job(:job,:owner,1,:state,:error,0)")
    with roles.worker.begin() as conn:
        values = {"job": job, "owner": owner, "state": "SUCCEEDED", "error": None}
        with pytest.raises(DBAPIError) as unsourced, conn.begin_nested():
            conn.execute(settle, values)
        assert unsourced.value.orig.sqlstate == "23514"
        assert (
            conn.execute(settle, {**values, "state": "FAILED", "error": "CANCELED"}).scalar_one()
            == "FAILED"
        )
    with roles.admin.begin() as conn:
        with pytest.raises(DBAPIError) as canceled, conn.begin_nested():
            _finish(conn, job, owner, _fact(conn, source))
        assert canceled.value.orig.sqlstate == "P0002"
        assert _state(conn, job) == ("FAILED", 1, 0)
        second = _job(conn, _scope(source))
        owner2 = _claim(conn, second, source)
        for claim, attempt in ((uuid4(), 1), (owner2, 2)):
            with pytest.raises(DBAPIError) as wrong, conn.begin_nested():
                _finish(conn, second, claim, _fact(conn, source), attempt=attempt)
            assert wrong.value.orig.sqlstate == "P0002"
        for payload, state in (
            ({"raw_unit": "IRR_PER_GRAM"}, "42501"),
            ({"request_started_at": "2000-01-01T00:00:00+00:00"}, "P0002"),
            ({"recorded_at": "2000-01-01T00:00:00+00:00"}, "22023"),
            ({"price": "101"}, "23514"),
        ):
            with pytest.raises(DBAPIError) as refused, conn.begin_nested():
                _finish(conn, second, owner2, {**_fact(conn, source), **payload})
            assert refused.value.orig.sqlstate == state
    for revoked in (False, True):
        with roles.admin.begin() as revoker, roles.admin.begin() as writer:
            if not revoked:
                _epoch(revoker, source, mapping, generation=2, state="REVOKED")
            with pytest.raises(DBAPIError) as blocked, writer.begin_nested():
                _finish(writer, second, owner2, _fact(writer, source))
            assert blocked.value.orig.sqlstate == "42501"
            assert _state(writer, second) == ("RUNNING", 1, 0)


def test_expired_deferred_commit_reverts_receipt_success_and_audit(roles: Roles) -> None:
    if roles.fixture_mode:
        return
    with roles.admin.begin() as conn:
        source, _, job, owner = _setup(conn, seconds=2)
    with roles.admin.connect() as conn:
        assert _finish(conn, job, owner, _fact(conn, source)) is not None
        conn.exec_driver_sql("SELECT pg_sleep(2.05)")
        with pytest.raises(DBAPIError) as err:
            conn.commit()
        assert err.value.orig.sqlstate == "P0002"
    with roles.admin.begin() as conn:
        assert _state(conn, job) == ("RUNNING", 1, 0)
        assert (
            conn.execute(
                text("SELECT count(*) FROM deepnull_private.job_run_events WHERE job_id=:job"),
                {"job": job},
            ).scalar_one()
            == 2
        )
        owner2 = _claim(conn, job, source)
        with pytest.raises(DBAPIError) as stale, conn.begin_nested():
            _finish(conn, job, owner, _fact(conn, source))
        assert stale.value.orig.sqlstate == "P0002"
        assert _finish(conn, job, owner2, _fact(conn, source), attempt=2) is not None
        assert _state(conn, job) == ("SUCCEEDED", 2, 1)


def test_no_standalone_linked_receipt_and_source_lock_precedes_settlement(roles: Roles) -> None:
    if roles.fixture_mode:
        return
    with roles.admin.begin() as conn:
        source, mapping, job, owner = _setup(conn)
    with roles.admin.connect() as tx, roles.admin.connect() as revoke:
        fact = {**_fact(tx, source), "poll_job_id": job, "poll_job_generation": 1}
        # Only the disposable migrator may force a direct insert (service roles
        # have no ACL). A linked receipt must still not survive on its own.
        columns = ", ".join((*_COLUMNS, "poll_job_id", "poll_job_generation"))
        tx.execute(
            text(f"""
              INSERT INTO {_TABLE} ({columns})
              SELECT {columns} FROM jsonb_populate_record(NULL::{_TABLE},cast(:fact as jsonb))
            """),
            {"fact": json.dumps(fact, default=str)},
        )
        with pytest.raises(DBAPIError) as standalone:
            tx.commit()
        assert standalone.value.orig.sqlstate == "23514"
        tx.rollback()
        assert _state(revoke, job) == ("RUNNING", 1, 0)
        revoke.rollback()
        assert _finish(tx, job, owner, _fact(tx, source)) is not None
        revoke.exec_driver_sql("SET LOCAL lock_timeout='50ms'")
        with pytest.raises(DBAPIError) as locked:
            _epoch(revoke, source, mapping, generation=2, state="REVOKED")
        assert locked.value.orig.sqlstate == "55P03"
        revoke.rollback()
        tx.commit()
        _epoch(revoke, source, mapping, generation=2, state="REVOKED")
        assert _state(revoke, job) == ("SUCCEEDED", 1, 1)
        revoke.commit()
