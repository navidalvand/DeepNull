"""Bounded private PostgreSQL source admission, not inferred operational health."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final, Literal

from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError

from deepnull.domain.assets import Asset
from deepnull.storage.postgres import _is_api_connection_ready

_MAX_SOURCES: Final = 60
_FIXTURES: Final = frozenset(("fixture:p01", "fixture:archive-demo:v1"))
_SLUG = re.compile(r"[a-z][a-z0-9-]{0,47}", re.ASCII)


class SourceHealthError(ValueError):
    """The database, access or bounded source admission read is invalid."""


@dataclass(frozen=True, slots=True)
class SourceAdmission:
    """Sanitized admission facts. No dated health, lag, quota, error or provider fields."""

    source_id: str
    assets: tuple[Asset, ...]
    admission: Literal["ADMITTED", "FIXTURE_ONLY"]
    rights: Literal["APPROVED_INTERNAL", "FIXTURE"]


_READ = text("""
  SELECT source_id,asset_ids,admission,rights FROM public.api_source_admissions
  ORDER BY source_id COLLATE "C" LIMIT :bound
""")

_VIEW_TRUST = text("""
  SELECT c.relkind='v' AND r.rolname='deepnull_migrate'
    AND coalesce(c.reloptions @> ARRAY['security_barrier=true']::text[],false)
    AND NOT EXISTS (
      SELECT FROM pg_catalog.aclexplode(c.relacl) AS acl
      LEFT JOIN pg_catalog.pg_roles AS roles ON roles.oid=acl.grantee
      WHERE acl.grantee<>c.relowner AND (roles.rolname='deepnull_api'
        AND acl.privilege_type='SELECT' AND NOT acl.is_grantable) IS NOT TRUE
    )
    AND NOT EXISTS (
      SELECT FROM pg_catalog.pg_attribute AS attr
      WHERE attr.attrelid=c.oid AND attr.attacl IS NOT NULL
    )
  FROM pg_catalog.pg_class AS c JOIN pg_catalog.pg_roles AS r ON r.oid=c.relowner
  WHERE c.oid=to_regclass('public.api_source_admissions')
""")


def read_source_health(engine: Engine, *, fixture_mode: bool) -> tuple[SourceAdmission, ...]:
    """Attest the authenticated physical cohort and project admission only.

    An authentic entry means an enabled, approved source with a current canonical
    mapping. It says nothing about reachability or live freshness. A historical
    import, its successful receipt, or a backfill cursor is not live telemetry.
    Missing operational evidence must stay UNKNOWN at the API boundary.
    """
    if type(fixture_mode) is not bool:
        raise SourceHealthError("Invalid source-health cohort")
    try:
        with engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
            conn.exec_driver_sql("SET TRANSACTION READ ONLY")
            if (
                not _is_api_connection_ready(conn, fixture_mode=fixture_mode)
                or conn.execute(_VIEW_TRUST).scalar_one_or_none() is not True
            ):
                raise SourceHealthError("Source health requires the dedicated cohort reader")
            rows = conn.execute(_READ, {"bound": _MAX_SOURCES + 1}).all()
    except SQLAlchemyError:
        raise SourceHealthError("Source admission read unavailable") from None
    if len(rows) > _MAX_SOURCES:
        raise SourceHealthError("Source admission read exceeded its bound")

    result: list[SourceAdmission] = []
    seen: set[str] = set()
    for source_id, asset_ids, admission, rights in rows:
        if not isinstance(asset_ids, list):
            raise SourceHealthError("Invalid source admission assets")
        try:
            assets = tuple(Asset(asset_id) for asset_id in asset_ids)
        except (TypeError, ValueError):
            raise SourceHealthError("Invalid source admission assets") from None
        if (
            not isinstance(source_id, str)
            or not assets
            or len(assets) != len(set(assets))
            or source_id in seen
        ):
            raise SourceHealthError("Invalid source admission record")
        seen.add(source_id)
        if fixture_mode:
            if source_id not in _FIXTURES or (admission, rights) != ("FIXTURE_ONLY", "FIXTURE"):
                raise SourceHealthError("Invalid fixture source admission record")
            result.append(SourceAdmission(source_id, assets, "FIXTURE_ONLY", "FIXTURE"))
        else:
            if not _SLUG.fullmatch(source_id) or (admission, rights) != (
                "ADMITTED",
                "APPROVED_INTERNAL",
            ):
                raise SourceHealthError("Invalid authentic source admission record")
            result.append(SourceAdmission(source_id, assets, "ADMITTED", "APPROVED_INTERNAL"))
    return tuple(result)
