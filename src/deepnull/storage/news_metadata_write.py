"""One owner-controlled synthetic news revision and its optional cluster membership.

The protected PostgreSQL source lock and append-only guards decide rights and
versions. A committed result reports DB record stamps, not historical commit
visibility. This port cannot create permissions, sources, clusters or live news.
It declines to advance a currently withdrawn article; that is a rule of this
port, not a claim that the ledger bars an explicit privileged revision.

Connection setup is the caller's responsibility. The transaction sets a 2s
statement cap, 750ms lock cap, and 3s idle-in-transaction cap even when the
caller's engine has different defaults.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Literal
from uuid import UUID

from sqlalchemy import Connection, Engine, RowMapping, text
from sqlalchemy.exc import SQLAlchemyError

from deepnull.clock import as_utc
from deepnull.storage.postgres import SCHEMA_REVISION

_FIXTURE_DATABASE = re.compile(r"deepnull_(?:fixture|test(?:_[a-z0-9_]+)?)", re.ASCII)
_FIXTURE_ID = re.compile(r"fixture:[A-Za-z0-9][A-Za-z0-9_.:-]{0,119}", re.ASCII)
_SHA256 = re.compile(r"[a-f0-9]{64}", re.ASCII)
_MAX_REVISION: Final = (1 << 31) - 1
type ArticleState = Literal["AVAILABLE", "WITHDRAWN"]
type WriteStatus = Literal["INSERTED", "ALREADY_PRESENT"]


class FixtureNewsWriteError(ValueError):
    """Fixed diagnostic only; never expose protected metadata or SQL parameters."""


class FixtureNewsWriteConflict(FixtureNewsWriteError):
    """An old, conflicting or incomplete revision cannot be changed by this writer."""


@dataclass(frozen=True, slots=True, kw_only=True)
class FixtureNewsRevisionWrite:
    source_id: str
    article_key_sha256: str
    revision: int
    content_sha256: str
    canonical_url_sha256: str
    language: Literal["fa", "en", "unknown"]
    state: ArticleState = "AVAILABLE"
    published_at: datetime | None = None
    cluster_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class FixtureNewsWriteResult:
    status: WriteStatus
    source_id: str
    article_key_sha256: str
    revision: int
    state: ArticleState
    first_seen_at: datetime
    available_at: datetime
    cluster_id: UUID | None
    membership_available_at: datetime | None
    origin: Literal["FIXTURE"] = "FIXTURE"
    commit_visibility: Literal["HISTORICAL_NOT_RECONSTRUCTED"] = "HISTORICAL_NOT_RECONSTRUCTED"


_TIMEOUTS = text("""
  SELECT pg_catalog.set_config('statement_timeout','2000ms',true),
    pg_catalog.set_config('lock_timeout','750ms',true),
    pg_catalog.set_config('idle_in_transaction_session_timeout','3000ms',true)
""")
_ATTEST = text("""
  SELECT (
    session_user='deepnull_migrate' AND current_user=session_user
    AND d.datname=:database AND public.dn_fixture_db()
    AND NOT (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls)
    AND NOT EXISTS (SELECT FROM pg_catalog.pg_auth_members WHERE member=r.oid OR roleid=r.oid)
    AND EXISTS (SELECT FROM pg_catalog.pg_namespace n
                WHERE n.nspname='deepnull_private' AND n.nspowner=r.oid)
    AND current_setting('transaction_read_only')='off'
    AND current_setting('transaction_isolation')='read committed'
    AND (SELECT array_agg(v.version_num::text) FROM public.api_schema_status AS v)
      = ARRAY[CAST(:revision AS text)]
  ) AS attested
  FROM pg_catalog.pg_roles r JOIN pg_catalog.pg_database d ON d.datdba=r.oid
  WHERE r.rolname=session_user AND d.datname=current_database()
""")
_LOCK_SOURCE = text("""
  SELECT approved_group FROM deepnull_private.lock_fixture_news_source(:source)
""")
_LATEST = text("""
  WITH latest AS (
    SELECT a.revision,a.publisher_group,a.content_sha256,a.canonical_url_sha256,a.language,
      a.state,a.published_at,a.first_seen_at,a.available_at
    FROM deepnull_private.news_articles AS a
    WHERE a.source_id=:source AND a.article_key_sha256=:article_key
      AND a.origin_kind='FIXTURE' AND a.rights_scope='FIXTURE_METADATA_ONLY'
    ORDER BY a.revision DESC LIMIT 1
  )
  SELECT a.*,m.revision AS membership_revision,m.cluster_id,m.available_at AS membership_at
  FROM latest AS a LEFT JOIN LATERAL (
    SELECT n.revision,n.cluster_id,n.available_at
    FROM deepnull_private.news_cluster_memberships AS n
    WHERE (n.source_id,n.article_key_sha256,n.article_revision)=(:source,:article_key,a.revision)
      AND n.origin_kind='FIXTURE'
    ORDER BY n.revision DESC LIMIT 1
  ) AS m ON true
""")
_INSERT_ARTICLE = text("""
  INSERT INTO deepnull_private.news_articles
    (source_id,article_key_sha256,revision,origin_kind,publisher_group,rights_scope,
      content_sha256,canonical_url_sha256,language,state,published_at)
  VALUES (:source,:article_key,:revision,'FIXTURE',:group,'FIXTURE_METADATA_ONLY',
    :content,:url_digest,:language,:state,:published)
  RETURNING first_seen_at,available_at
""")
_INSERT_MEMBERSHIP = text("""
  INSERT INTO deepnull_private.news_cluster_memberships
    (source_id,article_key_sha256,article_revision,revision,origin_kind,cluster_id)
  VALUES (:source,:article_key,:revision,1,'FIXTURE',:cluster)
  RETURNING available_at
""")


def _utc(value: datetime) -> datetime:
    try:
        return as_utc(value)
    except (ValueError, OverflowError):
        raise FixtureNewsWriteError(
            "Fixture news timestamps must be finite and timezone-aware"
        ) from None


def _validate(request: FixtureNewsRevisionWrite) -> datetime | None:
    if (
        not isinstance(request, FixtureNewsRevisionWrite)
        or not isinstance(request.source_id, str)
        or not _FIXTURE_ID.fullmatch(request.source_id)
        or not all(
            isinstance(value, str) and _SHA256.fullmatch(value)
            for value in (
                request.article_key_sha256,
                request.content_sha256,
                request.canonical_url_sha256,
            )
        )
        or type(request.revision) is not int
        or not 1 <= request.revision <= _MAX_REVISION
        or request.language not in ("fa", "en", "unknown")
        or request.state not in ("AVAILABLE", "WITHDRAWN")
        or (
            request.cluster_id is not None
            and (not isinstance(request.cluster_id, UUID) or request.cluster_id.int == 0)
        )
    ):
        raise FixtureNewsWriteError("Invalid fixture news revision metadata")
    if request.state == "WITHDRAWN" and request.cluster_id is not None:
        raise FixtureNewsWriteConflict(
            "A withdrawn fixture article cannot have a cluster assignment"
        )
    return _utc(request.published_at) if request.published_at is not None else None


def _result(
    request: FixtureNewsRevisionWrite,
    status: WriteStatus,
    article: RowMapping,
    membership_at: datetime | None,
) -> FixtureNewsWriteResult:
    first_seen, available = _utc(article.first_seen_at), _utc(article.available_at)
    membership = _utc(membership_at) if membership_at is not None else None
    if (
        first_seen > available
        or (membership is not None and membership < available)
        or ((membership is None) != (request.cluster_id is None))
    ):
        raise FixtureNewsWriteError("Invalid fixture news write chronology")
    return FixtureNewsWriteResult(
        status,
        request.source_id,
        request.article_key_sha256,
        request.revision,
        request.state,
        first_seen,
        available,
        request.cluster_id,
        membership,
    )


def _compose(
    conn: Connection, request: FixtureNewsRevisionWrite, published: datetime | None
) -> FixtureNewsWriteResult:
    group: object = conn.execute(_LOCK_SOURCE, {"source": request.source_id}).scalar_one()
    if not isinstance(group, str) or not _FIXTURE_ID.fullmatch(group):
        raise FixtureNewsWriteError("Invalid protected fixture publisher group")
    params = {
        "source": request.source_id,
        "article_key": request.article_key_sha256,
        "revision": request.revision,
        "group": group,
        "content": request.content_sha256,
        "url_digest": request.canonical_url_sha256,
        "language": request.language,
        "state": request.state,
        "published": published,
        "cluster": request.cluster_id,
    }
    previous = conn.execute(_LATEST, params).mappings().one_or_none()
    if previous is not None and request.revision == previous.revision:
        if (
            (
                previous.publisher_group,
                previous.content_sha256,
                previous.canonical_url_sha256,
                previous.language,
                previous.state,
                previous.published_at,
            )
            != (
                group,
                request.content_sha256,
                request.canonical_url_sha256,
                request.language,
                request.state,
                published,
            )
            or previous.cluster_id != request.cluster_id
            or previous.membership_revision != (1 if request.cluster_id is not None else None)
        ):
            raise FixtureNewsWriteConflict(
                "Existing fixture news revision does not match the request"
            )
        return _result(request, "ALREADY_PRESENT", previous, previous.membership_at)

    expected = 1 if previous is None else previous.revision + 1
    if request.revision != expected:
        raise FixtureNewsWriteConflict("Fixture news revision is not the next current revision")
    if previous is not None and previous.state != "AVAILABLE":
        raise FixtureNewsWriteConflict("This writer cannot advance a withdrawn fixture article")
    if request.state == "WITHDRAWN" and (
        previous is None
        or (
            previous.publisher_group,
            previous.content_sha256,
            previous.canonical_url_sha256,
            previous.language,
            previous.published_at,
        )
        != (
            group,
            request.content_sha256,
            request.canonical_url_sha256,
            request.language,
            published,
        )
    ):
        raise FixtureNewsWriteConflict(
            "Withdrawal must match the current available fixture revision"
        )

    article = conn.execute(_INSERT_ARTICLE, params).mappings().one()
    membership_at = (
        conn.execute(_INSERT_MEMBERSHIP, params).scalar_one()
        if request.cluster_id is not None
        else None
    )
    return _result(request, "INSERTED", article, membership_at)


def write_fixture_news_revision(
    engine: Engine, request: FixtureNewsRevisionWrite
) -> FixtureNewsWriteResult:
    """Commit one already-permitted fixture revision and optional exact initial membership.

    An exact current match acknowledges presence; it does not assert how the
    earlier state was written. No stale/partial work is repaired or advanced.
    """
    published = _validate(request)
    database = engine.url.database
    if not database or not _FIXTURE_DATABASE.fullmatch(database):
        raise FixtureNewsWriteError("Fixture news write requires the dedicated fixture migrator")
    try:
        with (
            engine.connect().execution_options(isolation_level="READ COMMITTED") as conn,
            conn.begin(),
        ):
            conn.exec_driver_sql("SET TRANSACTION READ WRITE")
            conn.execute(_TIMEOUTS).close()
            if (
                conn.execute(
                    _ATTEST, {"database": database, "revision": SCHEMA_REVISION}
                ).scalar_one_or_none()
                is not True
            ):
                raise FixtureNewsWriteError(
                    "Fixture news write requires the dedicated fixture migrator and schema"
                )
            result = _compose(conn, request, published)
    except SQLAlchemyError:
        raise FixtureNewsWriteError("Fixture news write was refused") from None
    return result
