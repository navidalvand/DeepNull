"""Owner-only, text-free recorded-time diagnostics for fixture news.

Rows must be visible in the current read-only PostgreSQL snapshot and have DB
recorded availability no later than the requested cutoff. This schema does not
record commit times: the diagnostic cannot establish that a fact was visible
to a different transaction at the historical cutoff. It is not a forecast feed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, Literal
from uuid import UUID

from sqlalchemy import Engine, RowMapping, text
from sqlalchemy.exc import SQLAlchemyError

from deepnull.clock import as_utc
from deepnull.storage.postgres import SCHEMA_REVISION

_FIXTURE_DATABASE = re.compile(r"deepnull_(?:fixture|test(?:_[a-z0-9_]+)?)", re.ASCII)
_FIXTURE_ID = re.compile(r"fixture:[A-Za-z0-9][A-Za-z0-9_.:-]{0,119}", re.ASCII)
_DEDUP_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", re.ASCII)
_SHA256 = re.compile(r"[a-f0-9]{64}", re.ASCII)
_MAX_WINDOW: Final = timedelta(days=7)
_MAX_ROWS: Final = 200
type Language = Literal["fa", "en", "unknown"]


class NewsMetadataReadError(ValueError):
    """Fixed diagnostic only; it does not disclose database, keys or source content."""


@dataclass(frozen=True, slots=True)
class FixtureNewsMembership:
    revision: int
    available_at: datetime
    # None is an explicit detachment only if the enclosing revision is present.
    cluster_id: UUID | None
    cluster_first_seen_at: datetime | None
    dedup_version: str | None


@dataclass(frozen=True, slots=True)
class FixtureNewsArticle:
    source_id: str
    publisher_group: str
    article_key_sha256: str
    content_sha256: str
    revision: int
    state: Literal["AVAILABLE"]
    language: Language
    published_at: datetime | None
    first_seen_at: datetime
    available_at: datetime
    membership: FixtureNewsMembership | None


@dataclass(frozen=True, slots=True)
class FixtureNewsMetadata:
    source_id: str
    from_at: datetime
    recorded_as_of: datetime
    snapshot_checked_at: datetime
    items: tuple[FixtureNewsArticle, ...]
    origin: Literal["FIXTURE"] = "FIXTURE"
    commit_visibility: Literal["READ_SNAPSHOT_ONLY"] = "READ_SNAPSHOT_ONLY"


_ATTEST = text("""
  SELECT (
    session_user='deepnull_migrate' AND current_user=session_user
    AND d.datname=:database AND public.dn_fixture_db()
    AND NOT (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls)
    AND NOT EXISTS (SELECT FROM pg_catalog.pg_auth_members WHERE member=r.oid OR roleid=r.oid)
    AND EXISTS (SELECT FROM pg_catalog.pg_namespace n
                WHERE n.nspname='deepnull_private' AND n.nspowner=r.oid)
    AND current_setting('transaction_read_only')='on'
    AND current_setting('transaction_isolation')='repeatable read'
    AND (SELECT array_agg(v.version_num::text) FROM public.api_schema_status AS v)
      = ARRAY[CAST(:revision AS text)]
  ) AS attested, statement_timestamp() AS checked_at
  FROM pg_catalog.pg_roles r JOIN pg_catalog.pg_database d ON d.datdba=r.oid
  WHERE r.rolname=session_user AND d.datname=current_database()
""")

_READ = text("""
  WITH visible AS (
    -- Revision stamps increase strictly per article. Earlier revisions below
    -- the lower bound cannot shadow or resurrect any row within the window.
    SELECT DISTINCT ON (a.article_key_sha256)
      a.source_id,a.publisher_group,a.article_key_sha256,a.content_sha256,
      a.revision,a.language,a.state,a.published_at,a.first_seen_at,a.available_at
    FROM deepnull_private.news_articles AS a
    WHERE a.origin_kind='FIXTURE' AND a.rights_scope='FIXTURE_METADATA_ONLY'
      AND a.source_id=:source AND a.available_at>=:start AND a.available_at<=:cutoff
    ORDER BY a.article_key_sha256,a.revision DESC
  ), bounded AS (
    SELECT * FROM visible WHERE state='AVAILABLE'
    ORDER BY available_at DESC,article_key_sha256 COLLATE "C" LIMIT :bound
  )
  SELECT a.*,m.revision AS membership_revision,m.available_at AS membership_at,m.cluster_id,
    c.first_seen_at AS cluster_first_seen_at,c.dedup_version
  FROM bounded AS a LEFT JOIN LATERAL (
    SELECT x.revision,x.available_at,x.cluster_id FROM deepnull_private.news_cluster_memberships AS x
    WHERE x.origin_kind='FIXTURE'
      AND (x.source_id,x.article_key_sha256,x.article_revision)=(a.source_id,a.article_key_sha256,a.revision)
      AND x.available_at<=:cutoff
    ORDER BY x.revision DESC LIMIT 1
  ) AS m ON true
  LEFT JOIN deepnull_private.news_clusters AS c ON c.cluster_id=m.cluster_id AND c.origin_kind='FIXTURE'
  ORDER BY a.available_at DESC,a.article_key_sha256 COLLATE "C"
""")


def _utc(value: datetime) -> datetime:
    try:
        return as_utc(value)
    except (ValueError, OverflowError):
        raise NewsMetadataReadError(
            "News metadata requires finite timezone-aware timestamps"
        ) from None


def _membership(
    row: RowMapping, *, article_at: datetime, as_of: datetime
) -> FixtureNewsMembership | None:
    revision, member_at, cluster, first_seen, version = (
        row.membership_revision,
        row.membership_at,
        row.cluster_id,
        row.cluster_first_seen_at,
        row.dedup_version,
    )
    if revision is None:
        if any(value is not None for value in (member_at, cluster, first_seen, version)):
            raise NewsMetadataReadError("Invalid fixture news membership metadata")
        return None
    if type(revision) is not int or revision < 1:
        raise NewsMetadataReadError("Invalid fixture news membership revision")
    available = _utc(member_at)
    if not article_at <= available <= as_of:
        raise NewsMetadataReadError("Invalid fixture news membership chronology")
    if cluster is None:
        if revision < 2 or first_seen is not None or version is not None:
            raise NewsMetadataReadError("Invalid fixture news detachment metadata")
        return FixtureNewsMembership(revision, available, None, None, None)
    if (
        not isinstance(cluster, UUID)
        or cluster.int == 0
        or not isinstance(version, str)
        or not _DEDUP_VERSION.fullmatch(version)
    ):
        raise NewsMetadataReadError("Invalid fixture news cluster metadata")
    cluster_seen = _utc(first_seen)
    if cluster_seen > available:
        raise NewsMetadataReadError("Invalid fixture news cluster chronology")
    return FixtureNewsMembership(revision, available, cluster, cluster_seen, version)


def _article(
    row: RowMapping, *, source: str, start: datetime, as_of: datetime
) -> FixtureNewsArticle:
    if (
        row.source_id != source
        or not isinstance(row.publisher_group, str)
        or not _FIXTURE_ID.fullmatch(row.publisher_group)
        or row.state != "AVAILABLE"
        or row.language not in ("fa", "en", "unknown")
        or type(row.revision) is not int
        or row.revision < 1
        or not all(
            isinstance(value, str) and _SHA256.fullmatch(value)
            for value in (row.article_key_sha256, row.content_sha256)
        )
    ):
        raise NewsMetadataReadError("Invalid fixture news article metadata")
    available, first_seen = _utc(row.available_at), _utc(row.first_seen_at)
    published = _utc(row.published_at) if row.published_at is not None else None
    if (
        not start <= available <= as_of
        or first_seen > available
        or (published is not None and published > available)
    ):
        raise NewsMetadataReadError("Invalid fixture news article chronology")
    return FixtureNewsArticle(
        source,
        row.publisher_group,
        row.article_key_sha256,
        row.content_sha256,
        row.revision,
        "AVAILABLE",
        row.language,
        published,
        first_seen,
        available,
        _membership(row, article_at=available, as_of=as_of),
    )


def read_fixture_news_metadata(
    engine: Engine,
    *,
    source_id: str,
    from_at: datetime,
    as_of: datetime,
    limit: int = _MAX_ROWS,
) -> FixtureNewsMetadata:
    """Read one bounded, inclusive DB-recorded window; never return a partial prefix.

    This port requires an authenticated fixture database owner with the exact
    migrated schema, and uses one repeatable, read-only snapshot. An article
    withdrawal is evaluated after selecting the latest visible revision.
    """
    if (
        not isinstance(source_id, str)
        or not _FIXTURE_ID.fullmatch(source_id)
        or type(limit) is not int
        or not 1 <= limit <= _MAX_ROWS
    ):
        raise NewsMetadataReadError("Invalid fixture news source or result bound")
    start, cutoff = _utc(from_at), _utc(as_of)
    if not timedelta() < cutoff - start <= _MAX_WINDOW:
        raise NewsMetadataReadError("Fixture news window must be positive and at most seven days")
    database = engine.url.database
    if not database or not _FIXTURE_DATABASE.fullmatch(database):
        raise NewsMetadataReadError("News metadata requires the dedicated fixture migrator")
    try:
        with engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
            conn.exec_driver_sql("SET TRANSACTION READ ONLY")
            checked = conn.execute(
                _ATTEST, {"database": database, "revision": SCHEMA_REVISION}
            ).one_or_none()
            if checked is None or checked.attested is not True:
                raise NewsMetadataReadError(
                    "News metadata requires the dedicated fixture migrator and schema"
                )
            snapshot_at = _utc(checked.checked_at)
            if cutoff > snapshot_at:
                raise NewsMetadataReadError(
                    "News metadata cutoff is ahead of the database snapshot clock"
                )
            rows = (
                conn.execute(
                    _READ,
                    {"source": source_id, "start": start, "cutoff": cutoff, "bound": limit + 1},
                )
                .mappings()
                .all()
            )
    except SQLAlchemyError:
        raise NewsMetadataReadError("Fixture news metadata unavailable") from None
    if len(rows) > limit:
        raise NewsMetadataReadError("Fixture news result exceeded its bound")
    return FixtureNewsMetadata(
        source_id,
        start,
        cutoff,
        snapshot_at,
        tuple(_article(row, source=source_id, start=start, as_of=cutoff) for row in rows),
    )
