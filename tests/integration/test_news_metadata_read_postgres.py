"""Owner-only recorded-time fixture news reads; real disposable PostgreSQL."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, Engine, event, make_url, text

from deepnull.storage.news_metadata import (
    FixtureNewsMetadata,
    NewsMetadataReadError,
    read_fixture_news_metadata,
)
from deepnull.storage.postgres import SCHEMA_REVISION, make_engine

pytestmark = pytest.mark.integration
_ROOT = Path(__file__).resolve().parents[2]
_DAY = timedelta(days=1)
_OLD = datetime(2000, 1, 1, tzinfo=UTC)
_A = "a" * 64
_B = "b" * 64
_C1 = "c" * 64
_C2 = "d" * 64
_URL = "e" * 64


@dataclass(frozen=True)
class Readers:
    admin: Engine
    worker: Engine
    api: Engine
    authentic_shaped: Engine


@pytest.fixture(scope="module")
def readers() -> Iterator[Readers]:
    keys = (
        "DEEPNULL_TEST_DATABASE_URL",
        "DEEPNULL_TEST_WORKER_DATABASE_URL",
        "DEEPNULL_TEST_API_DATABASE_URL",
        "DEEPNULL_TEST_AUTH_MIGRATE_DATABASE_URL",
    )
    configured = [os.getenv(key) for key in keys]
    if not all(configured):
        pytest.skip("Set all dedicated disposable fixture/collectcheck database URLs")
    urls = [make_url(url) for url in configured if url is not None]
    if (
        not re.fullmatch(r"deepnull_test(?:_[a-z0-9_]+)?", urls[0].database or "")
        or not re.fullmatch(r"deepnull_collectcheck_[a-z0-9_]+", urls[3].database or "")
        or any(url.database != urls[0].database for url in urls[:3])
        or any(url.host not in ("db", "127.0.0.1", "::1", "localhost") for url in urls)
        or tuple(url.username for url in urls)
        != ("deepnull_migrate", "deepnull_worker", "deepnull_api", "deepnull_migrate")
    ):
        pytest.fail("Use only disposable database names with dedicated role logins")
    admin, worker, api, authentic = (make_engine(url) for url in urls)
    try:
        for engine, fixture in ((admin, True), (authentic, False)):
            with engine.begin() as conn:
                assert conn.execute(
                    text("""
                      SELECT current_database()=:db AND session_user='deepnull_migrate'
                        AND current_user=session_user AND pg_get_userbyid(datdba)=session_user
                      FROM pg_catalog.pg_database WHERE datname=current_database()
                    """),
                    {"db": engine.url.database},
                ).scalar_one()
                # A blank, independently selected disposable database exposes
                # no fixture helper until the first migration creates it.
                helper_exists = conn.execute(
                    text("SELECT to_regprocedure('public.dn_fixture_db()') IS NOT NULL")
                ).scalar_one()
                if helper_exists:
                    assert (
                        conn.execute(text("SELECT public.dn_fixture_db()")).scalar_one() is fixture
                    )
                config = Config(str(_ROOT / "alembic.ini"))
                config.attributes["connection"] = conn
                command.upgrade(config, "head")
                assert conn.execute(text("SELECT public.dn_fixture_db()")).scalar_one() is fixture
        yield Readers(admin, worker, api, authentic)
    finally:
        for engine in (admin, worker, api, authentic):
            engine.dispose()


@pytest.fixture
def source(readers: Readers) -> Iterator[str]:
    value = f"fixture:qa-news-read-{uuid4().hex[:12]}"
    args = {"source": value, "manifest": "f" * 64}
    with readers.admin.begin() as conn:
        conn.execute(
            text("""
              INSERT INTO public.source_groups(group_id,name,lineage_notes)
              VALUES (:source,'QA synthetic news metadata','inventory only, no publisher')
            """),
            args,
        )
        conn.execute(
            text("""
              INSERT INTO public.sources(source_id,group_id,name,config_version,enabled,rights_status,origin_kind)
              VALUES (:source,:source,'synthetic QA','news-read-qa-v1',true,'FIXTURE','FIXTURE')
            """),
            args,
        )
        conn.execute(
            text("""
              INSERT INTO deepnull_private.news_fixture_sources
                (source_id,publisher_group,config_version,fixture_manifest_sha256)
              VALUES (:source,:source,'news-read-qa-v1',:manifest)
            """),
            args,
        )
    try:
        yield value
    finally:
        with readers.admin.begin() as conn:
            conn.execute(
                text("UPDATE public.sources SET enabled=false WHERE source_id=:source"), args
            )


def _article(
    conn: Connection,
    source: str,
    *,
    key: str = _A,
    revision: int = 1,
    content: str = _C1,
    state: str = "AVAILABLE",
) -> datetime:
    return conn.execute(
        text("""
          INSERT INTO deepnull_private.news_articles
              (source_id,article_key_sha256,revision,origin_kind,publisher_group,rights_scope,
                content_sha256,canonical_url_sha256,language,state,published_at)
          VALUES (:source,:key,:revision,'FIXTURE',:source,'FIXTURE_METADATA_ONLY',
                :content,:url,'en',:state,:published)
          RETURNING available_at
        """),
        {
            "source": source,
            "key": key,
            "revision": revision,
            "content": content,
            "url": _URL,
            "state": state,
            "published": _OLD,
        },
    ).scalar_one()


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


def _assign(
    conn: Connection,
    source: str,
    cluster: UUID | None,
    *,
    key: str = _A,
    article_revision: int = 1,
    revision: int = 1,
) -> datetime:
    return conn.execute(
        text("""
          INSERT INTO deepnull_private.news_cluster_memberships
            (source_id,article_key_sha256,article_revision,revision,origin_kind,cluster_id)
          VALUES (:source,:key,:article_revision,:revision,'FIXTURE',:cluster)
          RETURNING available_at
        """),
        {
            "source": source,
            "key": key,
            "article_revision": article_revision,
            "revision": revision,
            "cluster": cluster,
        },
    ).scalar_one()


def _read(
    readers: Readers, source: str, as_of: datetime, *, limit: int = 200
) -> FixtureNewsMetadata:
    return read_fixture_news_metadata(
        readers.admin, source_id=source, from_at=as_of - _DAY, as_of=as_of, limit=limit
    )


def test_known_exact_membership_and_withdrawals_never_resurrect_old_article(
    readers: Readers, source: str
) -> None:
    with readers.admin.begin() as conn:
        article_at = _article(conn, source)
        other_at = _article(conn, source, key=_B)
        cluster = _cluster(conn)
        assigned_at = _assign(conn, source, cluster)
        detached_at = _assign(conn, source, None, revision=2)
        corrected_at = _article(conn, source, revision=2, content=_C2)
        revised_assigned_at = _assign(conn, source, cluster, article_revision=2)
        withdrawn_at = _article(conn, source, revision=3, content=_C2, state="WITHDRAWN")
    early = _read(readers, source, article_at)
    assert early.origin == "FIXTURE" and early.commit_visibility == "READ_SNAPSHOT_ONLY"
    assert early.recorded_as_of == article_at <= early.snapshot_checked_at
    assert len(early.items) == 1
    assert early.items[0].membership is None
    assert early.items[0].first_seen_at == article_at
    assert early.items[0].content_sha256 == _C1
    assert early.items[0].published_at == _OLD
    assert (
        asdict(early.items[0]).keys().isdisjoint({"url", "title", "body", "canonical_url_sha256"})
    )

    # Both articles intentionally share a publisher timestamp; they are not duplicates.
    same_provider_time = _read(readers, source, other_at).items
    assert [row.article_key_sha256 for row in same_provider_time] == [_B, _A]
    assert all(row.published_at == _OLD for row in same_provider_time)
    assigned = next(
        row for row in _read(readers, source, assigned_at).items if row.article_key_sha256 == _A
    )
    assert assigned.membership is not None
    assert assigned.membership.revision == 1
    assert assigned.membership.available_at == assigned_at
    assert assigned.membership.cluster_id == cluster
    assert assigned.membership.cluster_first_seen_at is not None
    assert assigned.membership.cluster_first_seen_at <= assigned_at
    assert assigned.membership.dedup_version == "qa-cluster:v1"

    detached = next(
        row for row in _read(readers, source, detached_at).items if row.article_key_sha256 == _A
    )
    assert detached.membership is not None and detached.membership.revision == 2
    assert (
        detached.membership.cluster_id is None and detached.membership.available_at == detached_at
    )
    corrected = next(
        row for row in _read(readers, source, corrected_at).items if row.article_key_sha256 == _A
    )
    assert corrected.revision == 2 and corrected.content_sha256 == _C2
    assert corrected.first_seen_at == article_at and corrected.membership is None
    revised = next(
        row
        for row in _read(readers, source, revised_assigned_at).items
        if row.article_key_sha256 == _A
    )
    assert revised.membership is not None and revised.membership.cluster_id == cluster
    assert [row.article_key_sha256 for row in _read(readers, source, withdrawn_at).items] == [_B]
    assert _read(readers, source, article_at).items == early.items


def test_one_snapshot_ignores_mid_read_commit_and_never_claims_historical_visibility(
    readers: Readers, source: str
) -> None:
    with readers.admin.connect() as writer:
        tx = writer.begin()
        try:
            stamped = _article(writer, source)
            # Separate physical database connection while the writer owns its transaction.
            before_commit = _read(readers, source, stamped)
            assert before_commit.items == ()
            committed_between_queries = False

            def commit_after_attestation(
                _conn: Connection, _cursor: Any, statement: str, *args: Any
            ) -> None:
                nonlocal committed_between_queries
                if "AS attested, statement_timestamp()" in statement:
                    # The reader's first SELECT fixed its MVCC snapshot. Commit
                    # the separate writer before the reader selects article rows.
                    tx.commit()
                    committed_between_queries = True

            event.listen(readers.admin, "after_cursor_execute", commit_after_attestation)
            try:
                during_commit = _read(readers, source, stamped)
            finally:
                event.remove(readers.admin, "after_cursor_execute", commit_after_attestation)

            assert committed_between_queries
            assert during_commit.items == ()
        finally:
            if tx.is_active:
                tx.rollback()
    after_commit = _read(readers, source, stamped)
    assert len(after_commit.items) == 1
    assert after_commit.items[0].available_at == stamped
    assert after_commit.recorded_as_of == before_commit.recorded_as_of
    assert after_commit.commit_visibility == before_commit.commit_visibility == "READ_SNAPSHOT_ONLY"
    assert before_commit.snapshot_checked_at <= after_commit.snapshot_checked_at


def test_window_errors_and_lookahead_fail_closed(readers: Readers, source: str) -> None:
    with readers.admin.begin() as conn:
        first_at = _article(conn, source)
        second_at = _article(conn, source, key=_B)
    with pytest.raises(NewsMetadataReadError, match="result exceeded"):
        _read(readers, source, second_at, limit=1)
    assert len(_read(readers, source, second_at, limit=2).items) == 2
    with readers.admin.connect() as conn:
        db_now: datetime = conn.execute(text("SELECT clock_timestamp()")).scalar_one()
    inclusive = read_fixture_news_metadata(
        readers.admin,
        source_id=source,
        from_at=second_at,
        as_of=db_now.astimezone(timezone(timedelta(hours=3, minutes=30))),
        limit=1,
    )
    assert inclusive.recorded_as_of == db_now
    assert [row.article_key_sha256 for row in inclusive.items] == [_B]
    assert first_at < second_at
    with pytest.raises(NewsMetadataReadError, match="ahead of the database"):
        _read(readers, source, db_now + _DAY)
    for start, cutoff in (
        (db_now, db_now),
        (db_now, db_now - _DAY),
        (db_now - 8 * _DAY, db_now),
    ):
        with pytest.raises(NewsMetadataReadError, match="window must be positive"):
            read_fixture_news_metadata(readers.admin, source_id=source, from_at=start, as_of=cutoff)
    with pytest.raises(NewsMetadataReadError, match="timezone-aware"):
        _read(readers, source, db_now.replace(tzinfo=None))
    for bad_limit in (0, 201, True):
        with pytest.raises(
            NewsMetadataReadError, match="Invalid fixture news source or result bound"
        ):
            _read(readers, source, db_now, limit=bad_limit)
    with pytest.raises(NewsMetadataReadError, match="Invalid fixture news source"):
        _read(readers, "authentic-qa", db_now)


def test_wrong_login_database_or_exact_schema_fails_closed(readers: Readers, source: str) -> None:
    with readers.admin.connect() as conn:
        until: datetime = conn.execute(text("SELECT clock_timestamp()")).scalar_one()
    for engine in (readers.api, readers.worker, readers.authentic_shaped):
        with pytest.raises(NewsMetadataReadError, match="dedicated fixture migrator"):
            read_fixture_news_metadata(engine, source_id=source, from_at=until - _DAY, as_of=until)
    with readers.admin.begin() as conn:
        conn.execute(text("UPDATE public.alembic_version SET version_num='p02_0010'"))
    try:
        with pytest.raises(NewsMetadataReadError, match="dedicated fixture migrator and schema"):
            _read(readers, source, until)
    finally:
        with readers.admin.begin() as conn:
            conn.execute(
                text("UPDATE public.alembic_version SET version_num=:revision"),
                {"revision": SCHEMA_REVISION},
            )
    assert _read(readers, source, until).items == ()
