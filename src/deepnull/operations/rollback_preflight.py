"""Attested read-only preflight for an offline, whole-bundle registry rollback."""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Literal

from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import SQLAlchemyError

from deepnull.clock import as_utc
from deepnull.models.registry_policy import RegistryRefused, Scope
from deepnull.storage.postgres import SCHEMA_REVISION
from deepnull.storage.registry import read_pointer

_MIGRATOR: Final = "deepnull_migrate"
_MAX_GENERATION: Final = 2**63 - 1
_SHA = re.compile(r"[0-9a-f]{64}")
type PreflightStatus = Literal[
    "NO_SCOPE",
    "EMPTY_POINTER",
    "GENERATION_MISMATCH",
    "POINTER_NOT_PAUSED",
    "NO_PREVIOUS_BUNDLE",
    "PREVIOUS_BUNDLE_MISMATCH",
    "PRIOR_NOT_APPROVED",
    "BLOCKED_EVIDENCE",
]
type Blocker = Literal[
    "UNVERIFIED_WHOLE_BUNDLE_ARTIFACTS",
    "NO_AUTHENTICATED_APPROVAL_REHYDRATION",
    "NO_FRESH_VERIFIED_BUNDLE_HEALTH",
]
_BLOCKERS: Final[tuple[Blocker, ...]] = (
    "UNVERIFIED_WHOLE_BUNDLE_ARTIFACTS",
    "NO_AUTHENTICATED_APPROVAL_REHYDRATION",
    "NO_FRESH_VERIFIED_BUNDLE_HEALTH",
)


class RollbackPreflightError(ValueError):
    """Preflight was refused or could not verify the catalog."""


@dataclass(frozen=True, slots=True, kw_only=True)
class RollbackPreflight:
    status: PreflightStatus
    scope: Scope
    actor: str
    observed_at: datetime
    generation: int | None
    requested_bundle_sha256: str
    previous_bundle_sha256: str | None
    pointer_sha256: str | None
    approved_head_sha256: str | None = None
    approved_at: datetime | None = None
    blockers: tuple[Blocker, ...] = ()
    changed: Literal[False] = False


# The pause attestation deliberately requires read-write. This narrower command
# has its own check requiring a stable read-only snapshot and private read objects.
_ATTEST = text("""
  SELECT roles.rolname::text
  FROM pg_catalog.pg_roles roles
  JOIN pg_catalog.pg_stat_activity physical
    ON physical.pid=pg_catalog.pg_backend_pid() AND physical.usesysid=roles.oid
  JOIN pg_catalog.pg_database db ON db.oid=physical.datid
  JOIN pg_catalog.pg_namespace private ON private.nspname='deepnull_private'
  WHERE roles.rolname=:role AND SESSION_USER=roles.rolname AND CURRENT_USER=roles.rolname
    AND roles.rolcanlogin AND NOT (
      roles.rolsuper OR roles.rolcreatedb OR roles.rolcreaterole OR roles.rolreplication
      OR roles.rolbypassrls OR roles.rolinherit
    )
    AND NOT EXISTS (
      SELECT 1 FROM pg_catalog.pg_auth_members membership
      WHERE roles.oid IN (membership.roleid,membership.member)
    )
    AND pg_catalog.current_database()=:database AND db.datname=:database
    AND db.datdba=roles.oid AND private.nspowner=roles.oid
    AND 4=(
      SELECT count(*) FROM pg_catalog.pg_class objects
      WHERE objects.relnamespace=private.oid AND objects.relowner=roles.oid
        AND (
          (objects.relname='active_bundles' AND objects.relkind='v')
          OR (objects.relname IN ('model_bundles','model_lifecycle_events','model_pointer_events')
              AND objects.relkind='r')
        )
    )
    AND NOT public.dn_fixture_db()
    AND pg_catalog.current_setting('transaction_isolation')='repeatable read'
    AND pg_catalog.current_setting('transaction_read_only')='on'
    AND (SELECT pg_catalog.array_agg(version_num::text) FROM public.alembic_version)
        = ARRAY[CAST(:revision AS text)]
""")


_APPROVED_PRIOR = text("""
  SELECT head.state_sha::text AS state_sha, head.action_at
  FROM deepnull_private.model_bundles b
  CROSS JOIN LATERAL (
     SELECT stage,action,actor,actor_role,state_sha,action_at,prospective_sha,owner_receipt_sha
     FROM deepnull_private.model_lifecycle_events e
     WHERE e.bundle_sha=b.bundle_sha
     ORDER BY e.generation DESC LIMIT 1
  ) head
  WHERE b.bundle_sha=:bundle AND (b.asset_id,b.grid_minutes,b.track)=(:asset,:grid,:track)
    AND b.origin_kind='AUTHENTIC' AND NOT b.research_only
    AND head.stage='APPROVED' AND head.action='APPROVE'
    AND head.actor_role='OWNER' AND head.actor=b.preregistered_owner
    AND head.prospective_sha IS NOT NULL AND head.owner_receipt_sha IS NOT NULL
    AND head.action_at<=:at
    AND EXISTS (
      SELECT 1 FROM deepnull_private.model_pointer_events e
      WHERE (e.asset_id,e.grid_minutes,e.track)=(b.asset_id,b.grid_minutes,b.track)
        AND e.generation<:generation AND e.active_sha=b.bundle_sha
    )
""")


def _require_read_migrator(conn: Connection) -> str:
    role = conn.execute(
        _ATTEST,
        {"role": _MIGRATOR, "database": conn.engine.url.database, "revision": SCHEMA_REVISION},
    ).scalar_one_or_none()
    if role != _MIGRATOR:
        raise RollbackPreflightError(
            "Rollback preflight requires the dedicated authentic migrator and current registry"
        )
    return f"postgres:{role}"


def inspect_registry_rollback(
    engine: Engine,
    *,
    scope: Scope,
    previous_bundle_sha256: str,
    expected_generation: int,
) -> RollbackPreflight:
    """Inspect one exact historical predecessor; this API cannot authorize or write rollback."""
    if (
        not isinstance(scope, Scope)
        or type(expected_generation) is not int
        or not 0 <= expected_generation <= _MAX_GENERATION
        or not isinstance(previous_bundle_sha256, str)
        or _SHA.fullmatch(previous_bundle_sha256) is None
    ):
        raise RollbackPreflightError(
            "An exact scope, generation and previous bundle SHA-256 are required"
        )
    if (
        engine.url.drivername != "postgresql+psycopg"
        or engine.url.username != _MIGRATOR
        or not engine.url.database
    ):
        raise RollbackPreflightError("Rollback preflight requires the dedicated authentic migrator")
    try:
        with (
            engine.connect().execution_options(
                isolation_level="REPEATABLE READ", postgresql_readonly=True
            ) as conn,
            conn.begin(),
        ):
            conn.exec_driver_sql("SET LOCAL statement_timeout = '5000ms'")
            conn.exec_driver_sql("SET LOCAL lock_timeout = '3000ms'")
            actor = _require_read_migrator(conn)
            pointer = read_pointer(conn, scope)
            stamp: datetime = conn.execute(text("SELECT pg_catalog.clock_timestamp()")).scalar_one()
            at = as_utc(stamp)
            approved_sha = None
            approved_at = None
            blockers: tuple[Blocker, ...] = ()
            status: PreflightStatus
            if pointer is None:
                status = "NO_SCOPE"
            elif pointer.generation != expected_generation:
                status = "GENERATION_MISMATCH"
            elif pointer.active_sha256 is None:
                status = "EMPTY_POINTER"
            elif not pointer.paused:
                status = "POINTER_NOT_PAUSED"
            elif pointer.previous_approved_sha256 is None:
                status = "NO_PREVIOUS_BUNDLE"
            elif pointer.previous_approved_sha256 != previous_bundle_sha256:
                status = "PREVIOUS_BUNDLE_MISMATCH"
            else:
                asset, _, grid, track = scope.key
                head = conn.execute(
                    _APPROVED_PRIOR,
                    {
                        "asset": asset,
                        "grid": grid,
                        "track": track,
                        "bundle": previous_bundle_sha256,
                        "generation": pointer.generation,
                        "at": at,
                    },
                ).one_or_none()
                if head is None:
                    status = "PRIOR_NOT_APPROVED"
                else:
                    status = "BLOCKED_EVIDENCE"
                    approved_sha = head.state_sha
                    approved_at = as_utc(head.action_at)
                    blockers = _BLOCKERS
            return RollbackPreflight(
                status=status,
                scope=scope,
                actor=actor,
                observed_at=at,
                generation=pointer.generation if pointer is not None else None,
                requested_bundle_sha256=previous_bundle_sha256,
                previous_bundle_sha256=pointer.previous_approved_sha256
                if pointer is not None
                else None,
                pointer_sha256=pointer.sha256 if pointer is not None else None,
                approved_head_sha256=approved_sha,
                approved_at=approved_at,
                blockers=blockers,
            )
    except (SQLAlchemyError, RegistryRefused):
        raise RollbackPreflightError(
            "Rollback preflight could not verify private registry state"
        ) from None
