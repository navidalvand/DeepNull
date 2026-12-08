"""Offline-only, operator-authorized pause of one private registry pointer."""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Literal

from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from deepnull.clock import as_utc
from deepnull.models.registry_policy import (
    Actor,
    Command,
    RegistryRefused,
    Role,
    Scope,
    pause_pointer,
)
from deepnull.storage.postgres import SCHEMA_REVISION
from deepnull.storage.registry import persist_pointer, read_pointer

_MIGRATOR: Final = "deepnull_migrate"
_MAX_GENERATION: Final = 2**63 - 1
_SHA256 = re.compile(r"[a-f0-9]{64}")


class RegistryPauseError(ValueError):
    """The operation was refused or its success could not be verified."""


class PauseGenerationMismatch(RegistryPauseError):
    """No new action is authorized by the stale gate; re-read state before retrying."""


@dataclass(frozen=True, slots=True, kw_only=True)
class PauseResult:
    status: Literal["PAUSED", "ALREADY_PAUSED", "EMPTY_POINTER", "NO_SCOPE"]
    scope: Scope
    actor: str
    generation: int | None
    event_sha256: str | None = None

    @property
    def changed(self) -> bool:
        return self.status == "PAUSED"


_ATTEST = text("""
  SELECT roles.rolname::text
  FROM pg_catalog.pg_roles roles
  JOIN pg_catalog.pg_stat_activity physical
    ON physical.pid=pg_catalog.pg_backend_pid() AND physical.usesysid=roles.oid
  JOIN pg_catalog.pg_database db ON db.oid=physical.datid
  JOIN pg_catalog.pg_namespace private ON private.nspname='deepnull_private'
  JOIN pg_catalog.pg_class ledger
    ON ledger.relnamespace=private.oid AND ledger.relname='model_pointer_events'
  JOIN pg_catalog.pg_class pointer
    ON pointer.relnamespace=private.oid AND pointer.relname='active_bundles'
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
    AND ledger.relowner=roles.oid AND ledger.relkind='r' AND pointer.relowner=roles.oid AND pointer.relkind='v'
    AND NOT public.dn_fixture_db()
    AND pg_catalog.current_setting('transaction_isolation')='read committed'
    AND pg_catalog.current_setting('transaction_read_only')='off'
    AND (SELECT pg_catalog.array_agg(version_num::text) FROM public.alembic_version)
        = ARRAY[CAST(:revision AS text)]
""")


def _require_migrator(conn: Connection) -> Actor:
    role = conn.execute(
        _ATTEST,
        {"role": _MIGRATOR, "database": conn.engine.url.database, "revision": SCHEMA_REVISION},
    ).scalar_one_or_none()
    if role != _MIGRATOR:
        raise RegistryPauseError("Registry pause requires the dedicated authentic migrator login")
    # This is the verified database principal, not a purported human or owner.
    return Actor(subject=f"postgres:{role}", role=Role.OPERATOR)


def pause_registry_pointer(
    engine: Engine,
    *,
    scope: Scope,
    expected_generation: int,
    reason_sha256: str,
) -> PauseResult:
    """Pause only the exact existing generation, with no implicit retry or scope creation.

    An offline host ACL/confirmation must be enforced by the caller before invoking
    this privileged adapter. The database login owns registry objects but this command
    only appends a guarded PAUSE event; it never activates another bundle or changes a
    global mode. Use a short-lived dedicated engine and dispose it after the command.
    """
    if (
        not isinstance(scope, Scope)
        or type(expected_generation) is not int
        or not 0 <= expected_generation <= _MAX_GENERATION
        or not isinstance(reason_sha256, str)
        or _SHA256.fullmatch(reason_sha256) is None
    ):
        raise RegistryPauseError("An exact scope, generation and SHA-256 reason are required")
    if (
        engine.url.drivername != "postgresql+psycopg"
        or engine.url.username != _MIGRATOR
        or not engine.url.database
    ):
        raise RegistryPauseError("Registry pause requires the dedicated authentic migrator login")

    try:
        with (
            engine.connect().execution_options(isolation_level="READ COMMITTED") as conn,
            conn.begin(),
        ):
            conn.exec_driver_sql("SET LOCAL statement_timeout = '5000ms'")
            conn.exec_driver_sql("SET LOCAL lock_timeout = '3000ms'")
            actor = _require_migrator(conn)
            existing = read_pointer(conn, scope)
            if existing is None:
                return PauseResult(
                    status="NO_SCOPE", scope=scope, actor=actor.subject, generation=None
                )
            if existing.generation != expected_generation:
                raise PauseGenerationMismatch(
                    "Registry generation changed; re-read before retrying"
                )
            if existing.active_sha256 is None:
                return PauseResult(
                    status="EMPTY_POINTER",
                    scope=scope,
                    actor=actor.subject,
                    generation=existing.generation,
                )
            if existing.paused:
                return PauseResult(
                    status="ALREADY_PAUSED",
                    scope=scope,
                    actor=actor.subject,
                    generation=existing.generation,
                )
            at: datetime = conn.execute(text("SELECT pg_catalog.clock_timestamp()")).scalar_one()
            change = pause_pointer(
                existing,
                Command(
                    actor=actor,
                    expected_generation=expected_generation,
                    reason_sha256=reason_sha256,
                    at=as_utc(at),
                ),
            )
            persist_pointer(conn, change)
            result = PauseResult(
                status="PAUSED",
                scope=scope,
                actor=actor.subject,
                generation=change.state.generation,
                event_sha256=change.event.sha256,
            )
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) == "40001":
            raise PauseGenerationMismatch(
                "Registry generation changed; re-read before retrying"
            ) from None
        raise RegistryPauseError(
            "Registry pause could not be verified; inspect current state before retrying"
        ) from None
    except (SQLAlchemyError, RegistryRefused):
        raise RegistryPauseError(
            "Registry pause could not be verified; inspect current state before retrying"
        ) from None
    return result
