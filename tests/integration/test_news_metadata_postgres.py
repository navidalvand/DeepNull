"""Private causal news metadata on disposable signed PostgreSQL, synthetic only."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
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
_SOURCE = "deepnull_private.news_fixture_sources"
_CLUSTERS = "deepnull_private.news_clusters"
_ARTICLES = "deepnull_private.news_articles"
_MEMBERS = "deepnull_private.news_cluster_memberships"
_OLD = datetime(2000, 1, 1, tzinfo=UTC)
_PROOF = "a" * 64
_ARTICLE = "b" * 64
_CONTENT = "c" * 64
_URL = "d" * 64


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


def _create_source(conn: Connection, fixture_mode: bool = True) -> str:
    source = f"{'fixture:' if fixture_mode else ''}qa-news-{uuid4().hex[:12]}"
    args = {
        "source": source,
        "rights": "FIXTURE" if fixture_mode else "APPROVED",
        "kind": "FIXTURE" if fixture_mode else "AUTHENTIC",
        "terms": None if fixture_mode else "https://example.invalid/synthetic-metadata-test-only",
    }
    conn.execute(
        text("""
          INSERT INTO public.source_groups(group_id,name,lineage_notes)
          VALUES (:source,'QA synthetic news metadata','no publisher or vendor content')
        """),
        args,
    )
    conn.execute(
        text("""
          INSERT INTO public.sources(source_id,group_id,name,config_version,enabled,rights_status,terms_url,origin_kind)
          VALUES (:source,:source,'synthetic QA','news-qa-v1',true,:rights,:terms,:kind)
        """),
        args,
    )
    return source


def _permit(conn: Connection, source: str, *, config: str = "news-qa-v1") -> datetime:
    return conn.execute(
        text(f"""
          INSERT INTO {_SOURCE}(source_id,publisher_group,config_version,fixture_manifest_sha256,recorded_at)
          VALUES (:source,:source,:config,:proof,:stamp) RETURNING recorded_at
        """),
        {"source": source, "config": config, "proof": _PROOF, "stamp": _OLD},
    ).scalar_one()


def _article(
    conn: Connection,
    source: str,
    revision: int,
    *,
    content: str = _CONTENT,
    state: str = "AVAILABLE",
    publisher_group: str | None = None,
    published: datetime | None = _OLD,
    origin: str = "FIXTURE",
    rights: str = "FIXTURE_METADATA_ONLY",
) -> tuple[datetime, datetime]:
    row = conn.execute(
        text(f"""
          INSERT INTO {_ARTICLES}(source_id,article_key_sha256,revision,origin_kind,publisher_group,
              rights_scope,content_sha256,canonical_url_sha256,language,state,published_at,first_seen_at,available_at)
          VALUES (:source,:article,:rev,:origin,:publisher,:rights,:content,:url,'fa',:state,:published,:old,:old)
          RETURNING first_seen_at,available_at
        """),
        {
            "source": source,
            "article": _ARTICLE,
            "rev": revision,
            "origin": origin,
            "publisher": publisher_group if publisher_group is not None else source,
            "rights": rights,
            "content": content,
            "url": _URL,
            "state": state,
            "published": published,
            "old": _OLD,
        },
    ).one()
    return row.first_seen_at, row.available_at


def _cluster(conn: Connection, *, origin: str = "FIXTURE") -> tuple[UUID, datetime]:
    cluster = uuid4()
    at = conn.execute(
        text(f"""
          INSERT INTO {_CLUSTERS}(cluster_id,origin_kind,dedup_version,cluster_key_sha256,first_seen_at)
          VALUES (:id,:origin,'deterministic:v1',:key,:old) RETURNING first_seen_at
        """),
        {
            "id": cluster,
            "origin": origin,
            "key": hashlib.sha256(cluster.bytes).hexdigest(),
            "old": _OLD,
        },
    ).scalar_one()
    return cluster, at


def _assign(
    conn: Connection, source: str, article_rev: int, revision: int, cluster: UUID | None
) -> datetime:
    return conn.execute(
        text(f"""
          INSERT INTO {_MEMBERS}(source_id,article_key_sha256,article_revision,revision,origin_kind,cluster_id,available_at)
          VALUES (:source,:article,:article_rev,:rev,'FIXTURE',:cluster,:old)
          RETURNING available_at
        """),
        {
            "source": source,
            "article": _ARTICLE,
            "article_rev": article_rev,
            "rev": revision,
            "cluster": cluster,
            "old": _OLD,
        },
    ).scalar_one()


def _at(
    conn: Connection, source: str, cutoff: datetime
) -> tuple[int, str, int | None, UUID | None] | None:
    row = conn.execute(
        text(f"""
          WITH latest AS (
            SELECT * FROM {_ARTICLES}
            WHERE source_id=:source AND article_key_sha256=:article AND available_at<=:cutoff
            ORDER BY revision DESC LIMIT 1
          )
          SELECT a.revision,a.content_sha256,m.revision AS membership_rev,m.cluster_id
          FROM latest a LEFT JOIN LATERAL (
            SELECT revision,cluster_id FROM {_MEMBERS}
            WHERE (source_id,article_key_sha256,article_revision)=(a.source_id,a.article_key_sha256,a.revision)
              AND available_at<=:cutoff
            ORDER BY revision DESC LIMIT 1
          ) m ON true WHERE a.state='AVAILABLE'
        """),
        {"source": source, "article": _ARTICLE, "cutoff": cutoff},
    ).one_or_none()
    return tuple(row) if row is not None else None


def _reject(conn: Connection, state: str, sql: str, args: dict[str, object] | None = None) -> None:
    with pytest.raises(DBAPIError) as denied, conn.begin_nested():
        conn.execute(text(sql), args or {})
    assert getattr(denied.value.orig, "sqlstate", None) == state


def test_private_acl_on_both_physical_database_profiles(roles: Roles) -> None:
    for engine, expected in ((roles.worker, "deepnull_worker"), (roles.api, "deepnull_api")):
        with engine.connect() as conn:
            # Effectively exercise PostgreSQL ACLs even if the API role's
            # additional hosted default would reject mutations earlier as read-only.
            conn.exec_driver_sql("SET TRANSACTION READ WRITE")
            assert conn.execute(text("SELECT session_user")).scalar_one() == expected
            assert conn.exec_driver_sql("SHOW transaction_read_only").scalar_one() == "off"
            for table in (_SOURCE, _CLUSTERS, _ARTICLES, _MEMBERS):
                _reject(conn, "42501", f"SELECT * FROM {table}")
                _reject(conn, "42501", f"INSERT INTO {table} DEFAULT VALUES")
                _reject(conn, "42501", f"TRUNCATE {table}")
            _reject(conn, "42501", "SELECT deepnull_private.require_fixture_news()")
    with roles.admin.connect() as conn:
        assert (
            conn.execute(
                text("""
              SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
              CROSS JOIN LATERAL aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) acl
              WHERE n.nspname='deepnull_private' AND (p.proname LIKE 'guard_news_%'
                OR p.proname IN ('require_fixture_news','lock_fixture_news_source'))
               AND (acl.grantee<>p.proowner OR p.prosecdef OR
                 NOT p.proconfig=ARRAY['search_path=pg_catalog, pg_temp']::text[])
            """)
            ).scalar_one()
            == 0
        )
        assert (
            conn.execute(
                text("""
              SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
              CROSS JOIN LATERAL aclexplode(coalesce(c.relacl,acldefault('r',c.relowner))) acl
              WHERE n.nspname='deepnull_private' AND c.relname IN
                ('news_fixture_sources','news_clusters','news_articles','news_cluster_memberships')
                AND acl.grantee<>c.relowner
            """)
            ).scalar_one()
            == 0
        )


@pytest.mark.parametrize("roles", [False], indirect=True, ids=["auth-shaped"])
def test_market_approval_and_digest_cannot_grant_authentic_news_rights(roles: Roles) -> None:
    with roles.admin.connect() as conn:
        source = _create_source(conn, fixture_mode=False)
        with (
            pytest.raises(DBAPIError, match="verified signed source contract") as denied,
            conn.begin_nested(),
        ):
            _permit(conn, source)
        assert getattr(denied.value.orig, "sqlstate", None) == "42501"
        with (
            pytest.raises(DBAPIError, match="verified signed source contract"),
            conn.begin_nested(),
        ):
            _article(conn, source, 1, origin="AUTHENTIC", rights="SIGNED_METADATA_ONLY")
        with (
            pytest.raises(DBAPIError, match="verified signed source contract"),
            conn.begin_nested(),
        ):
            _cluster(conn, origin="AUTHENTIC")
        with (
            pytest.raises(DBAPIError, match="verified signed source contract"),
            conn.begin_nested(),
        ):
            _assign(conn, source, 1, 1, uuid4())


@pytest.mark.parametrize("roles", [True], indirect=True, ids=["fixture"])
def test_fixture_approval_is_purpose_bound_current_and_cohort_scoped(roles: Roles) -> None:
    with roles.admin.connect() as conn:
        source = _create_source(conn)
        other = _create_source(conn)
        with (
            pytest.raises(DBAPIError, match="Explicit fixture news metadata scope"),
            conn.begin_nested(),
        ):
            _article(conn, "fixture:p01", 1)
        with (
            pytest.raises(DBAPIError, match="protected source and configuration"),
            conn.begin_nested(),
        ):
            _permit(conn, source, config="unauthorized-v9")
        assert _permit(conn, source) > _OLD
        with pytest.raises(DBAPIError, match="Article publisher group"), conn.begin_nested():
            _article(conn, source, 1, publisher_group=other)
        with pytest.raises(DBAPIError) as cohort, conn.begin_nested():
            _article(conn, source, 1, origin="AUTHENTIC")
        assert getattr(cohort.value.orig, "sqlstate", None) == "23514"
        with pytest.raises(DBAPIError) as rights, conn.begin_nested():
            _article(conn, source, 1, rights="SIGNED_METADATA_ONLY")
        assert getattr(rights.value.orig, "sqlstate", None) == "23514"
        _article(conn, source, 1)
        conn.execute(
            text("UPDATE public.sources SET enabled=false WHERE source_id=:source"),
            {"source": source},
        )
        with pytest.raises(DBAPIError, match="enabled fixture news source"), conn.begin_nested():
            _article(conn, source, 2)
        with pytest.raises(DBAPIError, match="enabled fixture news source"), conn.begin_nested():
            _assign(conn, source, 1, 1, uuid4())
        conn.execute(
            text(
                "UPDATE public.sources SET enabled=true,config_version='news-qa-v2' WHERE source_id=:source"
            ),
            {"source": source},
        )
        with (
            pytest.raises(DBAPIError, match="Explicit fixture news metadata scope"),
            conn.begin_nested(),
        ):
            _article(conn, source, 2)


@pytest.mark.parametrize("roles", [True], indirect=True, ids=["fixture"])
def test_asof_memberships_bind_exact_revisions_and_never_look_ahead(roles: Roles) -> None:
    with roles.admin.connect() as conn:
        source = _create_source(conn)
        admitted = _permit(conn, source)
        first, article_at = _article(conn, source, 1)
        assert admitted <= first == article_at
        assert _at(conn, source, first - timedelta(microseconds=1)) is None
        with pytest.raises(DBAPIError, match="existing same-cohort cluster"), conn.begin_nested():
            _assign(conn, source, 1, 1, uuid4())
        cluster1, cluster1_at = _cluster(conn)
        assigned_at = _assign(conn, source, 1, 1, cluster1)
        cluster2, cluster2_at = _cluster(conn)
        moved_at = _assign(conn, source, 1, 2, cluster2)
        detached_at = _assign(conn, source, 1, 3, None)
        assert (
            _OLD < article_at <= cluster1_at <= assigned_at <= cluster2_at <= moved_at < detached_at
        )
        assert _at(conn, source, article_at) == (1, _CONTENT, None, None)
        assert _at(conn, source, assigned_at) == (1, _CONTENT, 1, cluster1)
        assert _at(conn, source, moved_at) == (1, _CONTENT, 2, cluster2)
        assert _at(conn, source, detached_at) == (1, _CONTENT, 3, None)
        revised_content = "e" * 64
        next_first_seen, corrected_at = _article(conn, source, 2, content=revised_content)
        assert first == next_first_seen < corrected_at
        assert _at(conn, source, corrected_at) == (2, revised_content, None, None)
        with (
            pytest.raises(DBAPIError, match="exact current available article revision"),
            conn.begin_nested(),
        ):
            _assign(conn, source, 1, 4, cluster2)
        reassigned_at = _assign(conn, source, 2, 1, cluster2)
        assert _at(conn, source, reassigned_at) == (2, revised_content, 1, cluster2)
        _, withdrawn_at = _article(conn, source, 3, content=revised_content, state="WITHDRAWN")
        assert _at(conn, source, withdrawn_at) is None
        assert _at(conn, source, assigned_at) == (1, _CONTENT, 1, cluster1)
        assert _at(conn, source, reassigned_at) == (2, revised_content, 1, cluster2)


@pytest.mark.parametrize("roles", [True], indirect=True, ids=["fixture"])
def test_metadata_rejects_bad_intervals_revisions_and_body_fields(roles: Roles) -> None:
    with roles.admin.connect() as conn:
        source = _create_source(conn)
        _permit(conn, source)
        with pytest.raises(DBAPIError, match="revisions must advance"), conn.begin_nested():
            _article(conn, source, 2)
        with pytest.raises(DBAPIError, match="Article withdrawal"), conn.begin_nested():
            _article(conn, source, 1, state="WITHDRAWN")
        with pytest.raises(DBAPIError) as future, conn.begin_nested():
            _article(conn, source, 1, published=datetime(2999, 1, 1, tzinfo=UTC))
        assert getattr(future.value.orig, "sqlstate", None) == "23514"
        _article(conn, source, 1, published=None)
        with pytest.raises(DBAPIError, match="Article withdrawal"), conn.begin_nested():
            _article(conn, source, 2, state="WITHDRAWN", content="f" * 64, published=None)
        cluster, _ = _cluster(conn)
        with (
            pytest.raises(DBAPIError, match="revisions must change in causal order"),
            conn.begin_nested(),
        ):
            _assign(conn, source, 1, 3, cluster)
        _assign(conn, source, 1, 1, cluster)
        with (
            pytest.raises(DBAPIError, match="revisions must change in causal order"),
            conn.begin_nested(),
        ):
            _assign(conn, source, 1, 2, cluster)
        for column in ("body", "title", "canonical_url", "content_ref", "raw_payload", "raw_uri"):
            _reject(conn, "42703", f"SELECT {column} FROM {_ARTICLES}")
        for table in (_MEMBERS, _ARTICLES, _CLUSTERS, _SOURCE):
            _reject(conn, "55000", f"DELETE FROM {table}")
            _reject(conn, "55000", f"TRUNCATE {table} CASCADE")
        _reject(conn, "55000", f"UPDATE {_ARTICLES} SET available_at=clock_timestamp()")
        _reject(conn, "55000", f"UPDATE {_CLUSTERS} SET first_seen_at=clock_timestamp()")
        _reject(conn, "55000", f"UPDATE {_MEMBERS} SET cluster_id=NULL")


def _wait_for_source_lock(engine: Engine, waiter: int, blocker: int) -> None:
    until = monotonic() + 3
    with engine.connect() as observer:
        while monotonic() < until:
            if observer.execute(
                text("SELECT CAST(:blocker AS integer)=ANY(pg_blocking_pids(:waiter))"),
                {"blocker": blocker, "waiter": waiter},
            ).scalar_one():
                return
            sleep(0.01)
    pytest.fail("The expected fixture source-row lock wait was not observed")


@pytest.mark.parametrize("roles", [True], indirect=True, ids=["fixture"])
def test_source_lock_serializes_revisions_and_rechecks_after_disable(roles: Roles) -> None:
    with roles.admin.begin() as seed:
        source = _create_source(seed)
        _permit(seed, source)
    waiters: Queue[int] = Queue()
    disable = text("UPDATE public.sources SET enabled=false WHERE source_id=:source")
    args = {"source": source}

    def write_later_revision() -> datetime:
        with roles.admin.begin() as writer:
            waiters.put(writer.execute(text("SELECT pg_backend_pid()")).scalar_one())
            return _article(writer, source, 2, content="e" * 64)[1]

    def attempt_after_revocation() -> None:
        with (
            pytest.raises(DBAPIError, match="enabled fixture news source") as denied,
            roles.admin.begin() as writer,
        ):
            waiters.put(writer.execute(text("SELECT pg_backend_pid()")).scalar_one())
            _article(writer, source, 3)
        assert getattr(denied.value.orig, "sqlstate", None) == "42501"

    try:
        with ThreadPoolExecutor(max_workers=1) as work:
            with roles.admin.begin() as first:
                _, first_at = _article(first, source, 1)
                blocker = first.execute(text("SELECT pg_backend_pid()")).scalar_one()
                later = work.submit(write_later_revision)
                _wait_for_source_lock(roles.admin, waiters.get(timeout=5), blocker)
            assert first_at < later.result(timeout=5)

            with roles.admin.begin() as revoker:
                revoker.execute(disable, args)
                blocker = revoker.execute(text("SELECT pg_backend_pid()")).scalar_one()
                refused = work.submit(attempt_after_revocation)
                _wait_for_source_lock(roles.admin, waiters.get(timeout=5), blocker)
            refused.result(timeout=5)
        with roles.admin.connect() as verify:
            assert (
                verify.execute(
                    text(f"SELECT max(revision) FROM {_ARTICLES} WHERE source_id=:source"), args
                ).scalar_one()
                == 2
            )
    finally:
        with roles.admin.begin() as cleanup:
            cleanup.execute(disable, args)


def test_downgrade_only_inside_disposable_fixture_database(roles: Roles) -> None:
    with roles.admin.connect() as conn:
        tx = conn.begin()
        try:
            if roles.fixture_mode:
                command.downgrade(_config(conn), "p02_0010")
                assert not conn.execute(
                    text(f"SELECT to_regclass('{_ARTICLES}') IS NOT NULL")
                ).scalar_one()
                command.upgrade(_config(conn), "p05_0011")
                assert conn.execute(
                    text(f"SELECT to_regclass('{_ARTICLES}') IS NOT NULL")
                ).scalar_one()
            else:
                with pytest.raises(DBAPIError, match="Downgrade restricted to disposable"):
                    command.downgrade(_config(conn), "p02_0010")
        finally:
            tx.rollback()
