"""Atomic fixture article composition on signed, disposable PostgreSQL."""

from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from queue import Queue
from threading import Barrier
from time import monotonic, sleep
from uuid import UUID, uuid4

import pytest
from sqlalchemy import Connection, Engine, create_engine, event, text
from sqlalchemy.engine import ExceptionContext
from test_news_metadata_read_postgres import Readers
from test_news_metadata_read_postgres import readers as readers
from test_news_metadata_read_postgres import source as source

from deepnull.storage.news_metadata import read_fixture_news_metadata
from deepnull.storage.news_metadata_write import (
    FixtureNewsRevisionWrite,
    FixtureNewsWriteConflict,
    FixtureNewsWriteError,
    FixtureNewsWriteResult,
    write_fixture_news_revision,
)
from deepnull.storage.postgres import SCHEMA_REVISION

pytestmark = pytest.mark.integration
_ARTICLE = "a" * 64
_CONTENT = "b" * 64
_CORRECTED = "c" * 64
_URL_DIGEST = "d" * 64
_OLD = datetime(2000, 1, 1, tzinfo=UTC)
_DAY = timedelta(days=1)


def _request(source_id: str, *, cluster: UUID | None = None) -> FixtureNewsRevisionWrite:
    return FixtureNewsRevisionWrite(
        source_id=source_id,
        article_key_sha256=_ARTICLE,
        revision=1,
        content_sha256=_CONTENT,
        canonical_url_sha256=_URL_DIGEST,
        language="fa",
        published_at=_OLD,
        cluster_id=cluster,
    )


def _cluster(conn: Connection) -> UUID:
    cluster_id = uuid4()
    conn.execute(
        text("""
          INSERT INTO deepnull_private.news_clusters(cluster_id,origin_kind,dedup_version,cluster_key_sha256)
          VALUES (:id,'FIXTURE','qa-cluster:v1',:key)
        """),
        {"id": cluster_id, "key": hashlib.sha256(cluster_id.bytes).hexdigest()},
    )
    return cluster_id


def _counts(conn: Connection, scope: str) -> tuple[int, int]:
    row = conn.execute(
        text("""
          SELECT
            (SELECT count(*) FROM deepnull_private.news_articles WHERE source_id=:scope),
            (SELECT count(*) FROM deepnull_private.news_cluster_memberships WHERE source_id=:scope)
        """),
        {"scope": scope},
    ).one()
    return row[0], row[1]


def _diagnose(readers: Readers, source_id: str) -> tuple[int, UUID | None]:
    with readers.admin.connect() as conn:
        until: datetime = conn.execute(text("SELECT clock_timestamp()")).scalar_one()
    recorded = read_fixture_news_metadata(
        readers.admin, source_id=source_id, from_at=until - _DAY, as_of=until
    )
    assert recorded.commit_visibility == "READ_SNAPSHOT_ONLY"
    row = recorded.items[0]
    return row.revision, row.membership.cluster_id if row.membership is not None else None


def test_atomic_success_is_idempotent_including_exact_cluster_membership(
    readers: Readers, source: str
) -> None:
    with readers.admin.begin() as conn:
        cluster = _cluster(conn)
    requested = _request(source, cluster=cluster)
    inserted = write_fixture_news_revision(readers.admin, requested)
    assert inserted.status == "INSERTED" and inserted.origin == "FIXTURE"
    assert inserted.revision == 1 and inserted.state == "AVAILABLE"
    assert inserted.first_seen_at == inserted.available_at
    assert inserted.membership_available_at is not None
    assert inserted.membership_available_at >= inserted.available_at
    assert inserted.commit_visibility == "HISTORICAL_NOT_RECONSTRUCTED"
    assert _diagnose(readers, source) == (1, cluster)

    # Offset-normalized publication times retain precisely the same content.
    same_request = replace(
        requested, published_at=_OLD.astimezone(timezone(timedelta(hours=3, minutes=30)))
    )
    present = write_fixture_news_revision(readers.admin, same_request)
    assert present == replace(inserted, status="ALREADY_PRESENT")
    with readers.admin.connect() as conn:
        assert _counts(conn, source) == (1, 1)


def test_invalid_cluster_rolls_back_the_already_attempted_article(
    readers: Readers, source: str
) -> None:
    # Observe the article INSERT finish before PostgreSQL refuses the unknown cluster.
    requested = _request(source, cluster=uuid4())
    inserted_articles = 0

    def observe_insert(_conn: Connection, _cursor: object, statement: str, *args: object) -> None:
        nonlocal inserted_articles
        if "INSERT INTO deepnull_private.news_articles" in statement:
            inserted_articles += 1

    event.listen(readers.admin, "after_cursor_execute", observe_insert)
    try:
        with pytest.raises(FixtureNewsWriteError, match="write was refused"):
            write_fixture_news_revision(readers.admin, requested)
    finally:
        event.remove(readers.admin, "after_cursor_execute", observe_insert)
    assert inserted_articles == 1
    with readers.admin.connect() as conn:
        assert _counts(conn, source) == (0, 0)
    with readers.admin.begin() as conn:
        known = _cluster(conn)
    saved = write_fixture_news_revision(readers.admin, replace(requested, cluster_id=known))
    assert saved.status == "INSERTED" and saved.cluster_id == known
    assert _diagnose(readers, source) == (1, known)


def test_no_stale_retry_or_partial_membership_is_repaired(readers: Readers, source: str) -> None:
    with readers.admin.begin() as conn:
        first_cluster, moved_cluster = _cluster(conn), _cluster(conn)
    base = _request(source)
    early = write_fixture_news_revision(readers.admin, base)
    with pytest.raises(FixtureNewsWriteConflict, match="does not match"):
        write_fixture_news_revision(readers.admin, replace(base, cluster_id=first_cluster))
    with pytest.raises(FixtureNewsWriteConflict, match="does not match"):
        write_fixture_news_revision(readers.admin, replace(base, content_sha256=_CORRECTED))
    with pytest.raises(FixtureNewsWriteConflict, match="next current revision"):
        write_fixture_news_revision(readers.admin, replace(base, revision=3))

    current = replace(base, revision=2, content_sha256=_CORRECTED, cluster_id=first_cluster)
    corrected = write_fixture_news_revision(readers.admin, current)
    assert early.first_seen_at == corrected.first_seen_at < corrected.available_at
    assert _diagnose(readers, source) == (2, first_cluster)
    with pytest.raises(FixtureNewsWriteConflict, match="next current revision"):
        write_fixture_news_revision(readers.admin, base)
    with readers.admin.begin() as conn:
        conn.execute(
            text("""
              INSERT INTO deepnull_private.news_cluster_memberships(
                source_id,article_key_sha256,article_revision,revision,origin_kind,cluster_id)
              VALUES (:source,:article,2,2,'FIXTURE',:cluster)
            """),
            {"source": source, "article": _ARTICLE, "cluster": moved_cluster},
        )
    for assigned in (first_cluster, moved_cluster, None):
        with pytest.raises(FixtureNewsWriteConflict, match="does not match"):
            write_fixture_news_revision(readers.admin, replace(current, cluster_id=assigned))
    assert _diagnose(readers, source) == (2, moved_cluster)


def test_explicit_withdrawal_is_terminal_exact_and_never_assigns_a_cluster(
    readers: Readers, source: str
) -> None:
    base = _request(source)
    with pytest.raises(FixtureNewsWriteConflict, match="current available fixture revision"):
        write_fixture_news_revision(readers.admin, replace(base, state="WITHDRAWN"))
    with readers.admin.begin() as conn:
        cluster = _cluster(conn)
    original = write_fixture_news_revision(readers.admin, replace(base, cluster_id=cluster))
    withdrawal = replace(base, revision=2, state="WITHDRAWN")
    with pytest.raises(FixtureNewsWriteConflict, match="cannot have a cluster"):
        write_fixture_news_revision(readers.admin, replace(withdrawal, cluster_id=cluster))
    with pytest.raises(FixtureNewsWriteConflict, match="current available fixture revision"):
        write_fixture_news_revision(readers.admin, replace(withdrawal, content_sha256=_CORRECTED))
    removed = write_fixture_news_revision(readers.admin, withdrawal)
    assert removed.status == "INSERTED" and removed.state == "WITHDRAWN"
    assert removed.first_seen_at == original.first_seen_at < removed.available_at
    assert removed.cluster_id is None and removed.membership_available_at is None
    assert write_fixture_news_revision(readers.admin, withdrawal) == replace(
        removed, status="ALREADY_PRESENT"
    )
    with pytest.raises(
        FixtureNewsWriteConflict, match="writer cannot advance a withdrawn fixture article"
    ):
        write_fixture_news_revision(readers.admin, replace(base, revision=3))
    with readers.admin.connect() as conn:
        assert _counts(conn, source) == (2, 1)
        until: datetime = conn.execute(text("SELECT clock_timestamp()")).scalar_one()
    assert not read_fixture_news_metadata(
        readers.admin, source_id=source, from_at=until - _DAY, as_of=until
    ).items


def test_unauthorized_sessions_unapproved_source_schema_or_inputs_fail_closed(
    readers: Readers, source: str
) -> None:
    requested = _request(source)
    for engine in (readers.worker, readers.api, readers.authentic_shaped):
        with pytest.raises(FixtureNewsWriteError, match="dedicated fixture migrator"):
            write_fixture_news_revision(engine, requested)
    with pytest.raises(FixtureNewsWriteError, match="write was refused"):
        write_fixture_news_revision(readers.admin, _request("fixture:p01"))
    with readers.admin.begin() as conn:
        assert not conn.execute(
            text(
                "SELECT EXISTS(SELECT FROM deepnull_private.news_fixture_sources WHERE source_id='fixture:p01')"
            )
        ).scalar_one()
        conn.execute(text("UPDATE public.alembic_version SET version_num='p02_0010'"))
    try:
        with pytest.raises(FixtureNewsWriteError, match="dedicated fixture migrator and schema"):
            write_fixture_news_revision(readers.admin, requested)
    finally:
        with readers.admin.begin() as conn:
            conn.execute(
                text("UPDATE public.alembic_version SET version_num=:revision"),
                {"revision": SCHEMA_REVISION},
            )
    for invalid in (
        replace(requested, source_id="genuine-source"),
        replace(requested, canonical_url_sha256="https://example.invalid/synthetic-headline"),
        replace(requested, revision=0),
        replace(requested, revision=True),
        replace(requested, revision=2**31),
        replace(requested, cluster_id=UUID(int=0)),
    ):
        with pytest.raises(FixtureNewsWriteError, match="Invalid fixture news revision metadata"):
            write_fixture_news_revision(readers.admin, invalid)
    with pytest.raises(FixtureNewsWriteError, match="timezone-aware"):
        write_fixture_news_revision(
            readers.admin, replace(requested, published_at=_OLD.replace(tzinfo=None))
        )
    with pytest.raises(FixtureNewsWriteError, match="write was refused"):
        write_fixture_news_revision(
            readers.admin, replace(requested, published_at=datetime(2999, 1, 1, tzinfo=UTC))
        )
    with readers.admin.begin() as conn:
        assert _counts(conn, source) == (0, 0)
        conn.execute(
            text("UPDATE public.sources SET enabled=false WHERE source_id=:source"),
            {"source": source},
        )
    with pytest.raises(FixtureNewsWriteError, match="write was refused"):
        write_fixture_news_revision(readers.admin, requested)


def test_two_simultaneous_identical_requests_commit_only_one_article_and_assignment(
    readers: Readers, source: str
) -> None:
    with readers.admin.begin() as conn:
        cluster = _cluster(conn)
    requested = _request(source, cluster=cluster)
    start = Barrier(2, timeout=5)

    def invoke() -> FixtureNewsWriteResult:
        start.wait()
        return write_fixture_news_revision(readers.admin, requested)

    with ThreadPoolExecutor(max_workers=2) as workers:
        calls = (workers.submit(invoke), workers.submit(invoke))
        completed = [call.result(timeout=10) for call in calls]
    inserted, existing = sorted(completed, key=lambda saved: saved.status == "ALREADY_PRESENT")
    assert inserted.status == "INSERTED"
    assert existing == replace(inserted, status="ALREADY_PRESENT")
    with readers.admin.connect() as conn:
        assert _counts(conn, source) == (1, 1)


def _wait_for_lock(engine: Engine, waiter: int, blocker: int) -> None:
    until = monotonic() + 2
    with engine.connect() as observer:
        while monotonic() < until:
            if observer.execute(
                text("SELECT CAST(:blocker AS integer)=ANY(pg_blocking_pids(:waiter))"),
                {"blocker": blocker, "waiter": waiter},
            ).scalar_one():
                return
            sleep(0.005)
    pytest.fail("The expected source-row lock wait was not observed")


def test_local_timeouts_bound_an_alternate_engine_and_retry_after_lock_release(
    readers: Readers, source: str
) -> None:
    caps = text("""
      SELECT current_setting('statement_timeout'),current_setting('lock_timeout'),
        current_setting('idle_in_transaction_session_timeout')
    """)
    alternate = create_engine(
        readers.admin.url,
        connect_args={
            "options": "-c statement_timeout=0 -c lock_timeout=0 -c idle_in_transaction_session_timeout=0"
        },
        hide_parameters=True,
    )
    timed_connections: Queue[int] = Queue()
    sqlstates: list[str] = []

    def observe_timeouts(_conn: Connection, _cursor: object, statement: str, *args: object) -> None:
        if "AS attested" in statement:
            assert tuple(_conn.execute(caps).one()) == ("2s", "750ms", "3s")
            timed_connections.put(_conn.execute(text("SELECT pg_backend_pid()")).scalar_one())

    def observe_sqlstate(context: ExceptionContext) -> None:
        state = getattr(context.original_exception, "sqlstate", None)
        if isinstance(state, str):
            sqlstates.append(state)

    try:
        with alternate.connect() as conn:
            assert tuple(conn.execute(caps).one()) == ("0", "0", "0")
        event.listen(alternate, "after_cursor_execute", observe_timeouts)
        event.listen(alternate, "handle_error", observe_sqlstate)

        requested = _request(source)
        with ThreadPoolExecutor(max_workers=1) as work, readers.admin.begin() as blocker:
            blocker.execute(
                text("SELECT source_id FROM public.sources WHERE source_id=:source FOR UPDATE"),
                {"source": source},
            )
            pid = blocker.execute(text("SELECT pg_backend_pid()")).scalar_one()
            blocked = work.submit(write_fixture_news_revision, alternate, requested)
            _wait_for_lock(readers.admin, timed_connections.get(timeout=5), pid)
            with pytest.raises(
                FixtureNewsWriteError, match=r"^Fixture news write was refused$"
            ) as err:
                blocked.result(timeout=3)
            assert err.value.__cause__ is None
            assert sqlstates == ["55P03"]
            assert _counts(blocker, source) == (0, 0)
        with alternate.connect() as conn:
            assert tuple(conn.execute(caps).one()) == ("0", "0", "0")
        assert write_fixture_news_revision(alternate, requested).status == "INSERTED"
        with alternate.connect() as conn:
            assert tuple(conn.execute(caps).one()) == ("0", "0", "0")
            assert _counts(conn, source) == (1, 0)
    finally:
        alternate.dispose()
