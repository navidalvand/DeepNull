"""Private post-commit witness tested with real, independent PostgreSQL backends."""

from uuid import uuid4

import pytest
from sqlalchemy import Connection, event, text
from test_live_receipt_boundary_postgres import Roles, _epoch, _source
from test_live_receipt_boundary_postgres import roles as roles
from test_market_poll_receipt_settlement_postgres import _fact, _finish, _setup

from deepnull.storage import live_receipt_witness as witness

pytestmark = pytest.mark.integration


def test_separate_read_only_primary_sees_committed_not_own_writes(
    roles: Roles, monkeypatch: pytest.MonkeyPatch
) -> None:
    if roles.fixture_mode:
        with pytest.raises(witness.LiveReceiptWitnessError, match="backend not eligible"):
            witness.observe_live_receipt_witness(
                roles.admin.url, request_id=uuid4(), job_id=uuid4(), attempt=1
            )
        return
    with roles.admin.begin() as writer:
        writer.exec_driver_sql("SET LOCAL synchronous_commit='local'")
        assert writer.exec_driver_sql("SHOW synchronous_commit").scalar_one() == "local"
        source, mapping, job, owner = _setup(writer)
        receipt_id = uuid4()
        fact = {**_fact(writer, source), "request_id": receipt_id}
        recorded_at = _finish(writer, job, owner, fact)
        assert (
            writer.execute(
                text(
                    "SELECT count(*) FROM deepnull_private.market_live_receipts WHERE request_id=:id"
                ),
                {"id": receipt_id},
            ).scalar_one()
            == 1
        )
        ids = {"request_id": receipt_id, "job_id": job, "attempt": 1}
        assert witness.observe_live_receipt_witness(roles.admin.url, **ids) is None
    original = witness.make_engine
    flush_fence_reached = False

    def engine_with_flush_fence(*args, **kwargs):
        engine = original(*args, **kwargs)

        @event.listens_for(engine, "before_cursor_execute")
        def flush_sampled_watermark(
            conn: Connection, _cursor: object, statement: str, *_args: object
        ) -> None:
            if "pg_current_wal_flush_lsn()" not in statement:
                return
            nonlocal flush_fence_reached
            assert not flush_fence_reached
            # The receipt's commit doesn't flush WAL generated afterward. The
            # positive case must fence the actual later insertion watermark,
            # without changing the read-only witness or relying on the writer's
            # background flush schedule. Commit an unrelated synthetic source
            # on a separate backend after the witness has taken its watermark.
            backend = conn.exec_driver_sql("SELECT pg_backend_pid()").scalar_one()
            with roles.admin.begin() as writer:
                assert writer.exec_driver_sql("SELECT pg_backend_pid()").scalar_one() != backend
                writer.exec_driver_sql("SET LOCAL synchronous_commit='local'")
                _source(writer)
            flush_fence_reached = True

        return engine

    with monkeypatch.context() as positive:
        positive.setattr(witness, "make_engine", engine_with_flush_fence)
        observed = witness.observe_live_receipt_witness(roles.admin.url, **ids)
    assert flush_fence_reached
    assert observed is not None
    assert (observed.source_id, observed.mapping_id, observed.payload_sha256) == (
        source,
        mapping,
        fact["payload_sha256"],
    )
    assert observed.job_id == job and observed.request_id == receipt_id and observed.attempt == 1
    assert recorded_at is not None and observed.check_started_at < observed.check_observed_at
    with roles.admin.connect() as control:
        assert (
            control.execute(
                text("SELECT cast(:later AS pg_lsn)>=cast(:earlier AS pg_lsn)"),
                {"later": observed.wal_flushed_through, "earlier": observed.wal_insert_watermark},
            ).scalar_one()
            is True
        )
    assert witness.observe_live_receipt_witness(roles.admin.url, **{**ids, "attempt": 2}) is None
    assert (
        witness.observe_live_receipt_witness(roles.admin.url, **{**ids, "job_id": uuid4()}) is None
    )
    for engine in (roles.worker, roles.api):
        with pytest.raises(witness.LiveReceiptWitnessError):
            witness.observe_live_receipt_witness(engine.url, **ids)


def test_revocation_between_read_and_watermark_refuses_genuine_pair(
    roles: Roles,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if roles.fixture_mode:
        return
    with roles.admin.begin() as writer:
        writer.exec_driver_sql("SET LOCAL synchronous_commit='local'")
        source, mapping, job, owner = _setup(writer)
        receipt_id = uuid4()
        _finish(writer, job, owner, {**_fact(writer, source), "request_id": receipt_id})
    backend_seen: list[int] = []
    revoked = False
    original = witness.make_engine

    def observed_engine(*args, **kwargs):
        engine = original(*args, **kwargs)

        @event.listens_for(engine, "before_cursor_execute")
        def revoke_between_statements(conn, _cursor, statement, _params, _context, _many):
            nonlocal revoked
            if "pg_current_wal_insert_lsn()" not in statement:
                return
            assert not revoked
            revoked = True
            context = conn.exec_driver_sql("""
              SELECT pg_backend_pid(), current_setting('transaction_isolation'),
                current_setting('transaction_read_only'), pg_is_in_recovery(),
                current_setting('search_path')
            """).one()
            with roles.admin.begin() as revoker:
                revoker.exec_driver_sql("SET LOCAL synchronous_commit='local'")
                assert revoker.exec_driver_sql("SELECT pg_backend_pid()").scalar_one() != context[0]
                assert context[1:] == ("read committed", "on", False, "pg_catalog, pg_temp")
                backend_seen.append(context[0])
                _epoch(revoker, source, mapping, generation=2, state="REVOKED")

        return engine

    monkeypatch.setattr(witness, "make_engine", observed_engine)
    assert (
        witness.observe_live_receipt_witness(
            roles.admin.url, request_id=receipt_id, job_id=job, attempt=1
        )
        is None
    )
    assert revoked and len(backend_seen) == 1
    assert (
        witness.observe_live_receipt_witness(
            roles.admin.url, request_id=receipt_id, job_id=job, attempt=1
        )
        is None
    )


def test_primary_refuses_unflushed_bound_and_backward_clock(
    roles: Roles,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if roles.fixture_mode:
        return
    with roles.admin.begin() as writer:
        # The writer's sync setting is not the witness. The same primary must
        # report a sufficient flush even if receipt commits occur asynchronously.
        writer.exec_driver_sql("SET LOCAL synchronous_commit='off'")
        assert writer.exec_driver_sql("SHOW synchronous_commit").scalar_one() == "off"
        source, _, job, owner = _setup(writer)
        receipt_id = uuid4()
        _finish(writer, job, owner, {**_fact(writer, source), "request_id": receipt_id})
    # Explicit fixture fault: supply a well-formed unreachable LSN to the
    # actual PostgreSQL predicate, without altering server flushing behavior.
    with monkeypatch.context() as faults:
        faults.setattr(
            witness,
            "_INSERT_WATERMARK",
            text("""
          SELECT clock_timestamp() AS checked_at, 'FFFFFFFF/FFFFFFFF'::pg_lsn::text AS lsn
        """),
        )
        assert (
            witness.observe_live_receipt_witness(
                roles.admin.url, request_id=receipt_id, job_id=job, attempt=1
            )
            is None
        )
    # Fence the asynchronous commit and any preceding WAL with a real local
    # synchronous write; then inject an ambiguous observation sampling clock.
    with roles.admin.begin() as writer:
        writer.exec_driver_sql("SET LOCAL synchronous_commit='local'")
        _setup(writer)
    monkeypatch.setattr(
        witness,
        "_INSERT_WATERMARK",
        text("""
      SELECT clock_timestamp()-interval '1 hour' AS checked_at,
        pg_current_wal_flush_lsn()::text AS lsn
    """),
    )
    with pytest.raises(witness.LiveReceiptWitnessError, match="clocks disagree"):
        witness.observe_live_receipt_witness(
            roles.admin.url, request_id=receipt_id, job_id=job, attempt=1
        )
