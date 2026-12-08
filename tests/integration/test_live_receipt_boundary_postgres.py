"""Private live-receipt boundary on real disposable PostgreSQL; synthetic facts only."""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from queue import Queue
from time import monotonic, sleep
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, Engine, make_url, text
from sqlalchemy.exc import DBAPIError

from deepnull.storage.postgres import make_engine

pytestmark = pytest.mark.integration
_ROOT = Path(__file__).resolve().parents[2]
_ADMISSIONS = "deepnull_private.market_live_admission_epochs"
_RECEIPTS = "deepnull_private.market_live_receipts"
_STREAM = "quote:synthetic-v1"
_CONFIG = "a" * 64
_RIGHTS = "b" * 64
_PAYLOAD = "c" * 64
_GOLD = "GOLD_18K_IRR_PER_GRAM"


@dataclass(frozen=True)
class Roles:
    admin: Engine
    worker: Engine
    api: Engine
    fixture_mode: bool


def _config(conn: Connection) -> Config:
    config = Config(str(_ROOT / "alembic.ini"))
    config.attributes["connection"] = conn
    return config


@pytest.fixture(scope="module", params=[False, True], ids=["auth-shaped", "fixture"])
def roles(request: pytest.FixtureRequest) -> Iterator[Roles]:
    fixture_mode: bool = request.param
    prefix = "DEEPNULL_TEST" if fixture_mode else "DEEPNULL_TEST_AUTH"
    admin = "DEEPNULL_TEST_DATABASE_URL" if fixture_mode else f"{prefix}_MIGRATE_DATABASE_URL"
    conf = [
        os.getenv(key)
        for key in (admin, f"{prefix}_WORKER_DATABASE_URL", f"{prefix}_API_DATABASE_URL")
    ]
    if not all(conf):
        pytest.skip("Set all three disposable database URLs for this cohort")
    urls = [make_url(url) for url in conf if url is not None]
    pattern = (
        r"deepnull_test(?:_[a-z0-9_]+)?" if fixture_mode else r"deepnull_collectcheck_[a-z0-9_]+"
    )
    if (
        not re.fullmatch(pattern, urls[0].database or "")
        or any(
            url.database != urls[0].database
            or url.host not in ("db", "127.0.0.1", "::1", "localhost")
            for url in urls
        )
        or [u.username for u in urls] != ["deepnull_migrate", "deepnull_worker", "deepnull_api"]
    ):
        pytest.fail("Use only a disposable database with dedicated role logins")
    migrate, worker, api = (make_engine(url) for url in urls)
    try:
        with migrate.begin() as conn:
            assert conn.execute(
                text("SELECT current_database()=:db AND session_user='deepnull_migrate'"),
                {"db": urls[0].database},
            ).scalar_one()
            command.upgrade(_config(conn), "head")
            assert conn.execute(text("SELECT public.dn_fixture_db()")).scalar_one() is fixture_mode
        yield Roles(migrate, worker, api, fixture_mode)
    finally:
        for engine in (migrate, worker, api):
            engine.dispose()


def _source(
    conn: Connection,
    *,
    unit: str = "TMN_PER_GRAM",
    terms: str | None = "https://example.invalid/synthetic-tests-not-provider-terms",
) -> tuple[str, UUID]:
    source = f"qa-live-{uuid4().hex[:16]}"
    mapping = uuid4()
    conn.execute(
        text("""
          INSERT INTO public.source_groups(group_id,name,lineage_notes)
          VALUES (:source,'ephemeral signed PostgreSQL QA','synthetic; not a provider')
        """),
        {"source": source},
    )
    conn.execute(
        text("""
          INSERT INTO public.sources(source_id,group_id,name,config_version,enabled,rights_status,terms_url,origin_kind)
          VALUES (:source,:source,'synthetic QA',:version,true,'APPROVED',:terms,'AUTHENTIC')
        """),
        {"source": source, "version": _CONFIG, "terms": terms},
    )
    conn.execute(
        text("""
          INSERT INTO public.source_symbols
            (id,source_id,asset_id,provider_symbol,provider_unit,valid_from,mapping_version)
          VALUES (:mapping,:source,'GOLD_18K_IRR_PER_GRAM','synthetic-gold',:unit,
              clock_timestamp()-interval '10 minutes','qa-v1')
        """),
        {"mapping": mapping, "source": source, "unit": unit},
    )
    return source, mapping


def _epoch(
    conn: Connection,
    source: str,
    mapping: UUID,
    *,
    generation: int = 1,
    state: str = "APPROVED",
    config: str = _CONFIG,
    forged_time: bool = False,
) -> datetime:
    return conn.execute(
        text(f"""
          INSERT INTO {_ADMISSIONS}
            (source_id,stream_key,generation,state,source_config_sha256,rights_evidence_sha256,
             mapping_id,max_event_age_seconds,recorded_at)
          VALUES (:source,:stream,:generation,:state,:config,:rights,:mapping,45,
            CASE WHEN :forged THEN TIMESTAMPTZ '1900-01-01T00:00:00Z' END)
          RETURNING recorded_at
        """),
        {
            "source": source,
            "stream": _STREAM,
            "generation": generation,
            "state": state,
            "config": config,
            "rights": _RIGHTS,
            "mapping": mapping,
            "forged": forged_time,
        },
    ).scalar_one()


def _evidence(
    conn: Connection, source: str, generation: int = 1, **overrides: object
) -> dict[str, object]:
    now: datetime = conn.execute(text("SELECT clock_timestamp()")).scalar_one()
    return {
        "id": uuid4(),
        "source": source,
        "stream": _STREAM,
        "generation": generation,
        "asset": _GOLD,
        "price_unit": "IRR_PER_GRAM",
        "raw_unit": "TMN_PER_GRAM",
        "event_key": "test-provider-quote-id",
        "payload": _PAYLOAD,
        "bytes": 128,
        "parser": "qa-v1",
        "raw": "10000.0000000001",
        "price": "100000.0000000010",
        "event_at": now - timedelta(seconds=1),
        "request_at": now,
        "received_at": now,
        "parsed_at": now,
        "recorded_at": None,
        **overrides,
    }


def _receipt(conn: Connection, values: dict[str, object]) -> datetime:
    return conn.execute(
        text(f"""
          INSERT INTO {_RECEIPTS}
            (request_id,source_id,stream_key,admission_generation,asset_id,price_unit,raw_unit,event_key,
             payload_sha256,payload_bytes,parser_version,raw_value,price,event_at,request_started_at,
             received_at,parsed_at,recorded_at)
          VALUES(:id,:source,:stream,:generation,:asset,:price_unit,:raw_unit,:event_key,:payload,
            :bytes,:parser,:raw,:price,:event_at,:request_at,:received_at,:parsed_at,:recorded_at)
          RETURNING recorded_at
        """),
        values,
    ).scalar_one()


def _refused(
    conn: Connection, state: str, stmt: str, values: dict[str, object] | None = None
) -> None:
    with pytest.raises(DBAPIError) as err, conn.begin_nested():
        conn.execute(text(stmt), values or {})
    assert getattr(err.value.orig, "sqlstate", None) == state


def test_private_acl_and_fixture_segregation(roles: Roles) -> None:
    for principal, engine in (("deepnull_worker", roles.worker), ("deepnull_api", roles.api)):
        with engine.connect() as conn:
            # Exercise table ACLs themselves, even where the API's
            # read-only transaction default would reject earlier. This
            # affects only this disposable test transaction, not its login.
            conn.exec_driver_sql("SET TRANSACTION READ WRITE")
            assert conn.exec_driver_sql("SELECT session_user").scalar_one() == principal
            assert conn.exec_driver_sql("SHOW transaction_read_only").scalar_one() == "off"
            for table in (_ADMISSIONS, _RECEIPTS):
                _refused(conn, "42501", f"SELECT * FROM {table}")
                _refused(conn, "42501", f"INSERT INTO {table} DEFAULT VALUES")
                _refused(conn, "42501", f"TRUNCATE {table}")
    with roles.admin.connect() as conn:
        assert (
            conn.execute(
                text("""
              SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
              CROSS JOIN LATERAL aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
              WHERE n.nspname='deepnull_private' AND p.proname IN (
                'guard_live_admission_epoch','guard_live_quote_receipt',
                'guard_pinned_live_mapping','revoke_live_admissions_on_source_change')
                AND (a.grantee<>p.proowner OR NOT p.proconfig=ARRAY['search_path=pg_catalog, pg_temp']::text[])
            """)
            ).scalar_one()
            == 0
        )
        if roles.fixture_mode:
            with (
                pytest.raises(DBAPIError, match="non-fixture database") as denied,
                conn.begin_nested(),
            ):
                _epoch(conn, "fixture:p01", uuid4())
            assert getattr(denied.value.orig, "sqlstate", None) == "42501"
            with pytest.raises(DBAPIError, match="non-fixture database"), conn.begin_nested():
                _receipt(conn, _evidence(conn, "fixture:p01"))


@pytest.mark.parametrize("roles", [False], indirect=True, ids=["auth-shaped"])
def test_admission_material_and_db_owned_timestamps(roles: Roles) -> None:
    with roles.admin.connect() as conn:
        source, mapping = _source(conn)
        other, wrong_mapping = _source(conn, unit="USD_PER_TROY_OZ")
        unsigned, unsigned_mapping = _source(conn, terms=None)
        for offered, pin, version, generation in (
            (source, mapping, "d" * 64, 1),
            (source, mapping, _CONFIG, 2),
            (source, wrong_mapping, _CONFIG, 1),
            (other, wrong_mapping, _CONFIG, 1),
            (unsigned, unsigned_mapping, _CONFIG, 1),
        ):
            with pytest.raises(DBAPIError), conn.begin_nested():
                _epoch(conn, offered, pin, config=version, generation=generation)
        epoch_at = _epoch(conn, source, mapping, forged_time=True)
        proof = _evidence(conn, source, recorded_at=epoch_at - timedelta(days=500))
        at = _receipt(conn, proof)
        assert epoch_at.year != 1900
        assert at >= proof["parsed_at"]  # type: ignore[operator]
        assert (
            conn.execute(
                text(f"SELECT price,raw_value FROM {_RECEIPTS} WHERE request_id=:id"), proof
            )
            .one()
            .price.as_tuple()
            .exponent
            == -10
        )
        with pytest.raises(DBAPIError, match="advance exactly once"), conn.begin_nested():
            _epoch(conn, source, mapping, generation=1)
        with pytest.raises(DBAPIError, match="authenticated source rights"), conn.begin_nested():
            _epoch(conn, source, mapping, generation=2)
        with pytest.raises(DBAPIError) as duplicate, conn.begin_nested():
            _receipt(conn, proof)
        assert getattr(duplicate.value.orig, "sqlstate", None) == "23505"


@pytest.mark.parametrize("roles", [False], indirect=True, ids=["auth-shaped"])
def test_receipt_rejects_stale_future_wrong_scope_or_repriced_money(roles: Roles) -> None:
    with roles.admin.connect() as conn:
        source, mapping = _source(conn)
        epoch_at = _epoch(conn, source, mapping)
        bad = (
            {"request_at": epoch_at - timedelta(microseconds=1)},
            {"event_at": epoch_at - timedelta(seconds=46)},
            {"received_at": epoch_at + timedelta(days=1)},
            {"parsed_at": epoch_at + timedelta(days=1)},
            {"event_at": epoch_at + timedelta(days=1)},
            {"raw": "101.00000000001", "price": "1010.0000000001"},
            {"raw": "NaN", "price": "NaN"},
            {"raw": "Infinity", "price": "Infinity"},
            {"raw": "10000000000000000000", "price": "100000000000000000000"},
            {"price": "200000.0000000000"},
            {"raw_unit": "IRR_PER_GRAM"},
            {"asset": "USD_IRR_FREE", "price_unit": "IRR_PER_USD", "raw_unit": "TMN_PER_USD"},
            {"payload": "sha in old archive metadata"},
            {"bytes": 1048577},
            {"generation": 2},
            {"stream": "quote:another-scope"},
        )
        for params in bad:
            with pytest.raises(DBAPIError), conn.begin_nested():
                _receipt(conn, _evidence(conn, source, **params))
        assert not conn.execute(
            text(f"SELECT EXISTS(SELECT FROM {_RECEIPTS} WHERE source_id=:id)"), {"id": source}
        ).scalar_one()


@pytest.mark.parametrize("roles", [False], indirect=True, ids=["auth-shaped"])
def test_revocation_is_append_only_and_reenable_cannot_reuse_old_epoch(roles: Roles) -> None:
    with roles.admin.connect() as conn:
        source, mapping = _source(conn)
        _epoch(conn, source, mapping)
        old_response = _evidence(conn, source)
        _receipt(conn, old_response)
        _refused(
            conn,
            "55000",
            f"UPDATE {_RECEIPTS} SET price=100 WHERE source_id=:source",
            {"source": source},
        )
        _refused(
            conn, "55000", f"DELETE FROM {_RECEIPTS} WHERE source_id=:source", {"source": source}
        )
        _refused(conn, "55000", f"TRUNCATE {_RECEIPTS}")
        _refused(conn, "55000", f"TRUNCATE {_ADMISSIONS} CASCADE")
        _refused(
            conn,
            "55000",
            "UPDATE public.source_symbols SET provider_unit='IRR_PER_GRAM' WHERE id=:id",
            {"id": mapping},
        )
        conn.execute(
            text("UPDATE public.sources SET enabled=false WHERE source_id=:source"),
            {"source": source},
        )
        conn.execute(
            text("UPDATE public.sources SET enabled=true WHERE source_id=:source"),
            {"source": source},
        )
        rows = conn.execute(
            text(
                f"SELECT generation,state FROM {_ADMISSIONS} WHERE source_id=:source ORDER BY generation"
            ),
            {"source": source},
        ).all()
        assert rows == [(1, "APPROVED"), (2, "REVOKED")]
        with pytest.raises(DBAPIError, match="current approved epoch"), conn.begin_nested():
            _receipt(conn, _evidence(conn, source))
        _epoch(conn, source, mapping, generation=3)
        with pytest.raises(DBAPIError, match="predates the admission"), conn.begin_nested():
            _receipt(conn, {**old_response, "id": uuid4(), "generation": 3})
        _receipt(conn, _evidence(conn, source, generation=3))
        conn.execute(
            text("UPDATE public.sources SET config_version=:sha WHERE source_id=:source"),
            {"source": source, "sha": "d" * 64},
        )
        assert (
            conn.execute(
                text(f"SELECT state FROM {_ADMISSIONS} WHERE source_id=:source AND generation=4"),
                {"source": source},
            ).scalar_one()
            == "REVOKED"
        )
        _refused(
            conn, "55000", f"DELETE FROM {_ADMISSIONS} WHERE source_id=:source", {"source": source}
        )


@pytest.mark.parametrize("roles", [False], indirect=True, ids=["auth-shaped"])
def test_original_observation_trigger_still_disallows_live_writes(roles: Roles) -> None:
    with roles.admin.connect() as conn:
        source, mapping = _source(conn)
        _epoch(conn, source, mapping)
        proof = _evidence(conn, source)
        _receipt(conn, proof)
        run_id = uuid4()
        conn.execute(
            text("""
              INSERT INTO public.ingest_runs(run_id,source_id,started_at,finished_at,status,counts)
              VALUES (:run,:source,:at,:at,'SUCCESS',jsonb_build_object('source_config_version',CAST(:cfg AS text)))
            """),
            {"run": run_id, "source": source, "at": proof["event_at"], "cfg": _CONFIG},
        )
        _refused(
            conn,
            "23514",
            """
              INSERT INTO public.market_observations
                (observation_id,source_id,asset_id,run_id,event_key,revision,event_at,available_at,ingested_at,
                 availability_basis,raw_value,raw_unit,price,price_unit,kind,payload_hash,quality)
              VALUES (:id,:source,'GOLD_18K_IRR_PER_GRAM',:run,'qa-event',1,:at,:at,:at,'LIVE_OBSERVED',
                      100,'TMN_PER_GRAM',1000,'IRR_PER_GRAM','QUOTE',:sha,'VALID')
            """,
            {
                "id": uuid4(),
                "run": run_id,
                "source": source,
                "at": proof["event_at"],
                "sha": _PAYLOAD,
            },
        )


def _await_db_lock(engine: Engine, waiter: int, blocker: int) -> None:
    until = monotonic() + 3
    with engine.connect() as observer:
        while monotonic() < until:
            if observer.execute(
                text("SELECT CAST(:blocker AS integer)=ANY(pg_blocking_pids(:waiter))"),
                {"blocker": blocker, "waiter": waiter},
            ).scalar_one():
                return
            sleep(0.01)
    pytest.fail("The expected source-row lock wait was not observed")


@pytest.mark.parametrize("roles", [False], indirect=True, ids=["auth-shaped"])
@pytest.mark.parametrize("action", ["epoch", "receipt"])
def test_mapping_expiry_during_lock_wait_cannot_create_a_late_fact(
    roles: Roles, action: str
) -> None:
    with roles.admin.begin() as seed:
        source, mapping = _source(seed)
        expires: datetime = seed.execute(
            text("""
              UPDATE public.source_symbols SET valid_until=clock_timestamp()+interval '4 seconds'
              WHERE id=:id RETURNING valid_until
            """),
            {"id": mapping},
        ).scalar_one()
        if action == "receipt":
            assert _epoch(seed, source, mapping) < expires

    waiters: Queue[int] = Queue()

    def delayed_write() -> None:
        with (
            pytest.raises(
                DBAPIError, match=f"Live {action} mapping was not valid at DB record time"
            ) as denied,
            roles.admin.begin() as writer,
        ):
            waiters.put(writer.execute(text("SELECT pg_backend_pid()")).scalar_one())
            if action == "receipt":
                _receipt(writer, _evidence(writer, source))
            else:
                _epoch(writer, source, mapping)
        assert getattr(denied.value.orig, "sqlstate", None) == "23514"

    args = {"source": source, "id": mapping}
    try:
        with ThreadPoolExecutor(max_workers=1) as work:
            with roles.admin.begin() as blocker:
                blocker.execute(
                    text("SELECT id FROM public.source_symbols WHERE id=:id FOR UPDATE"), args
                )
                pid = blocker.execute(text("SELECT pg_backend_pid()")).scalar_one()
                delayed = work.submit(delayed_write)
                _await_db_lock(roles.admin, waiters.get(timeout=5), pid)
                compare = text("SELECT clock_timestamp()>=CAST(:deadline AS timestamptz)")
                clock = {"deadline": expires}
                # Observe the actual lock before expiry and the database clock
                # reaching the deadline before releasing it. No guessed sleep.
                assert not blocker.execute(compare, clock).scalar_one()
                stop_waiting = monotonic() + 6
                while not blocker.execute(compare, clock).scalar_one():
                    if monotonic() >= stop_waiting:
                        pytest.fail("Database clock did not reach the mapping deadline")
                    sleep(0.01)
                assert not delayed.done()
            delayed.result(timeout=5)
        with roles.admin.connect() as verify:
            receipts = verify.execute(
                text(f"SELECT count(*) FROM {_RECEIPTS} WHERE source_id=:source"), args
            ).scalar_one()
            epochs = verify.execute(
                text(f"SELECT count(*) FROM {_ADMISSIONS} WHERE source_id=:source"), args
            ).scalar_one()
            assert receipts == 0
            assert epochs == int(action == "receipt")
    finally:
        with roles.admin.begin() as cleanup:
            cleanup.execute(
                text("UPDATE public.sources SET enabled=false WHERE source_id=:source"), args
            )


@pytest.mark.parametrize("roles", [False], indirect=True, ids=["auth-shaped"])
def test_stale_authoritative_transactions_cannot_miss_a_new_mapping_pin(roles: Roles) -> None:
    with roles.admin.begin() as seed:
        source, mapping = _source(seed)
    scope = {"source": source, "id": mapping}
    change_map = "UPDATE public.source_symbols SET provider_symbol='changed-symbol' WHERE id=:id"
    change_rights = "UPDATE public.sources SET enabled=false WHERE source_id=:source"
    epochs = text(f"SELECT count(*) FROM {_ADMISSIONS} WHERE source_id=:source")
    waiters: Queue[int] = Queue()

    def update_mapping() -> None:
        with (
            pytest.raises(
                DBAPIError, match="pinned live source mapping cannot be rewritten"
            ) as denied,
            roles.admin.begin() as conn,
        ):
            waiters.put(conn.execute(text("SELECT pg_backend_pid()")).scalar_one())
            conn.execute(text(change_map), scope)
        assert getattr(denied.value.orig, "sqlstate", None) == "55000"

    try:
        with roles.admin.connect().execution_options(isolation_level="REPEATABLE READ") as stale:
            assert stale.execute(epochs, scope).scalar_one() == 0
            with (
                pytest.raises(DBAPIError, match="Live epoch requires READ COMMITTED") as denied,
                stale.begin_nested(),
            ):
                _epoch(stale, source, mapping)
            assert getattr(denied.value.orig, "sqlstate", None) == "25000"

            with ThreadPoolExecutor(max_workers=1) as work:
                with roles.admin.begin() as pin:
                    _epoch(pin, source, mapping)
                    waiting = work.submit(update_mapping)
                    blocker = pin.execute(text("SELECT pg_backend_pid()")).scalar_one()
                    _await_db_lock(roles.admin, waiters.get(timeout=5), blocker)
                waiting.result(timeout=5)

            # This snapshot genuinely cannot see the pin already committed above.
            assert stale.execute(epochs, scope).scalar_one() == 0
            with roles.admin.connect() as current:
                assert current.execute(epochs, scope).scalar_one() == 1
            _refused(stale, "25000", change_map, scope)
            _refused(stale, "25000", change_rights, scope)
            with (
                pytest.raises(DBAPIError, match="Live receipt requires READ COMMITTED") as denied,
                stale.begin_nested(),
            ):
                _receipt(stale, _evidence(stale, source))
            assert getattr(denied.value.orig, "sqlstate", None) == "25000"
            # Writing an identical mapping value is not a live-relevant mutation.
            stale.execute(
                text(
                    "UPDATE public.source_symbols SET provider_symbol=provider_symbol WHERE id=:id"
                ),
                scope,
            )

        with roles.admin.begin() as current:
            _receipt(current, _evidence(current, source))
            assert (
                current.execute(
                    text("SELECT provider_symbol FROM public.source_symbols WHERE id=:id"), scope
                ).scalar_one()
                == "synthetic-gold"
            )
    finally:
        with roles.admin.begin() as cleanup:
            cleanup.execute(text(change_rights), scope)


@pytest.mark.parametrize("roles", [False], indirect=True, ids=["auth-shaped"])
def test_source_and_receipt_writes_serialize_across_revocation(roles: Roles) -> None:
    # Committed QA-only test identity in an explicitly disposable DB; the final source
    # state is disabled. Neither this admission nor the receipt has external meaning.
    revoke = text("UPDATE public.sources SET enabled=false WHERE source_id=:source")
    with roles.admin.begin() as seed:
        source, mapping = _source(seed)
        _epoch(seed, source, mapping)
    params = {"source": source}
    starting: Queue[int] = Queue()
    try:

        def revoker() -> None:
            with roles.admin.begin() as conn:
                starting.put(conn.execute(text("SELECT pg_backend_pid()")).scalar_one())
                conn.execute(revoke, params)

        with ThreadPoolExecutor(max_workers=1) as work:
            with roles.admin.begin() as writer:
                _receipt(writer, _evidence(writer, source))
                future = work.submit(revoker)
                blocker = writer.execute(text("SELECT pg_backend_pid()")).scalar_one()
                _await_db_lock(roles.admin, starting.get(timeout=5), blocker)
                assert not future.done()
            future.result(timeout=5)

            with roles.admin.begin() as reenable:
                reenable.execute(
                    text("UPDATE public.sources SET enabled=true WHERE source_id=:source"), params
                )
                _epoch(reenable, source, mapping, generation=3)

            def stale_write() -> None:
                with (
                    pytest.raises(DBAPIError, match="current approved epoch"),
                    roles.admin.begin() as conn,
                ):
                    proof = _evidence(conn, source, generation=3)
                    starting.put(conn.execute(text("SELECT pg_backend_pid()")).scalar_one())
                    _receipt(conn, proof)

            with roles.admin.begin() as first_revoker:
                _epoch(first_revoker, source, mapping, generation=4, state="REVOKED")
                stale = work.submit(stale_write)
                blocker = first_revoker.execute(text("SELECT pg_backend_pid()")).scalar_one()
                _await_db_lock(roles.admin, starting.get(timeout=5), blocker)
                assert not stale.done()
            stale.result(timeout=5)
        with roles.admin.connect() as conn:
            assert (
                conn.execute(
                    text(f"SELECT count(*) FROM {_RECEIPTS} WHERE source_id=:source"), params
                ).scalar_one()
                == 1
            )
            assert (
                conn.execute(
                    text(f"SELECT max(generation) FROM {_ADMISSIONS} WHERE source_id=:source"),
                    params,
                ).scalar_one()
                == 4
            )
    finally:
        with roles.admin.begin() as conn:
            conn.execute(revoke, params)


def test_downgrade_removes_only_empty_fixture_boundary(roles: Roles) -> None:
    with roles.admin.connect() as conn:
        tx = conn.begin()
        try:
            if roles.fixture_mode:
                command.downgrade(_config(conn), "p09_0009")
                assert not conn.execute(
                    text(f"SELECT to_regclass('{_RECEIPTS}') IS NOT NULL")
                ).scalar_one()
                command.upgrade(_config(conn), "p02_0010")
                assert conn.execute(
                    text(f"SELECT to_regclass('{_RECEIPTS}') IS NOT NULL")
                ).scalar_one()
            else:
                with pytest.raises(DBAPIError, match="Downgrade restricted to disposable"):
                    command.downgrade(_config(conn), "p09_0009")
        finally:
            tx.rollback()
