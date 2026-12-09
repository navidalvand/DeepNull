"""Offline-only market source kill switch; never configures or enables a source."""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Literal

from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from deepnull.clock import as_utc
from deepnull.storage.postgres import SCHEMA_REVISION

_MIGRATOR: Final = "deepnull_migrate"
_SOURCE_ID = re.compile(r"[a-z0-9][a-z0-9_.:-]{0,127}")
_RESERVED_SOURCE = re.compile(r"(?:fixture|synthetic|test|mock)(?:[_.:-]|$)")
_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_SHA256 = re.compile(r"[a-f0-9]{64}")


class SourceDisableError(ValueError):
    """The operation was refused or its success could not be verified."""


class SourceVersionMismatch(SourceDisableError):
    """Re-read the source configuration instead of implicitly retrying."""


@dataclass(frozen=True, slots=True, kw_only=True)
class SourceDisableResult:
    status: Literal["DISABLED", "ALREADY_DISABLED"]
    source_id: str
    config_version: str
    actor: str
    event_sha256: str | None = None
    recorded_at: datetime | None = None

    @property
    def changed(self) -> bool:
        return self.status == "DISABLED"


_ATTEST = text("""
  SELECT SESSION_USER='deepnull_migrate' AND CURRENT_USER=SESSION_USER
    AND pg_catalog.current_database()=:database AND NOT public.dn_fixture_db()
    AND (SELECT pg_catalog.array_agg(version_num::text) FROM public.alembic_version)
        = ARRAY[CAST(:revision AS text)]
""")
_DISABLE = text("""
  SELECT result_status,audit_event_sha256,audit_recorded_at
  FROM deepnull_private.disable_market_source(:source_id,:expected_version,:reason)
""")


def disable_market_source(
    engine: Engine,
    *,
    source_id: str,
    expected_config_version: str,
    reason_sha256: str,
    confirm: bool,
) -> SourceDisableResult:
    """Disable only the exact existing configuration and return committed evidence.

    The caller must enforce offline host ACLs and explicit human confirmation
    first; use a dedicated short-lived engine. The SQL port verifies the
    authenticated relation-owner principal, denies a fixture database, and
    serializes the flag and audit transaction with the ingest admission lock.
    This is not a new unprivileged PostgreSQL credential or a forecast pause.
    """
    if (
        confirm is not True
        or not isinstance(source_id, str)
        or _SOURCE_ID.fullmatch(source_id) is None
        or _RESERVED_SOURCE.match(source_id) is not None
        or not isinstance(expected_config_version, str)
        or _VERSION.fullmatch(expected_config_version) is None
        or not isinstance(reason_sha256, str)
        or _SHA256.fullmatch(reason_sha256) is None
    ):
        raise SourceDisableError("Confirm the exact market source, configuration and reason digest")
    if (
        engine.url.drivername != "postgresql+psycopg"
        or engine.url.username != _MIGRATOR
        or not engine.url.database
    ):
        raise SourceDisableError("Source control requires the dedicated authentic migrator")

    try:
        with (
            engine.connect().execution_options(isolation_level="READ COMMITTED") as conn,
            conn.begin(),
        ):
            conn.exec_driver_sql("SET LOCAL statement_timeout = '5000ms'")
            conn.exec_driver_sql("SET LOCAL lock_timeout = '3000ms'")
            conn.exec_driver_sql("SET LOCAL idle_in_transaction_session_timeout = '7500ms'")
            conn.exec_driver_sql("SET LOCAL TIME ZONE 'UTC'")
            if (
                conn.execute(
                    _ATTEST, {"database": engine.url.database, "revision": SCHEMA_REVISION}
                ).scalar_one()
                is not True
            ):
                raise SourceDisableError(
                    "Source control requires the dedicated authentic migrator and exact schema"
                )
            row = conn.execute(
                _DISABLE,
                {
                    "source_id": source_id,
                    "expected_version": expected_config_version,
                    "reason": reason_sha256,
                },
            ).one()
            status, sha, stamped_at = row
            if status == "DISABLED" and (
                isinstance(sha, str)
                and _SHA256.fullmatch(sha) is not None
                and isinstance(stamped_at, datetime)
            ):
                result = SourceDisableResult(
                    status="DISABLED",
                    source_id=source_id,
                    config_version=expected_config_version,
                    actor=f"postgres:{_MIGRATOR}",
                    event_sha256=sha,
                    recorded_at=as_utc(stamped_at),
                )
            elif status == "ALREADY_DISABLED" and sha is None and stamped_at is None:
                result = SourceDisableResult(
                    status="ALREADY_DISABLED",
                    source_id=source_id,
                    config_version=expected_config_version,
                    actor=f"postgres:{_MIGRATOR}",
                )
            else:
                raise SourceDisableError(
                    "Unverifiable source control response; no change committed"
                )
    except DBAPIError as exc:
        state = getattr(exc.orig, "sqlstate", None)
        if state == "40001":
            raise SourceVersionMismatch(
                "Source configuration changed; re-read before retrying"
            ) from None
        if state == "P0002":
            raise SourceDisableError("Exact source scope was not found") from None
        raise SourceDisableError(
            "Source disable could not be verified; inspect current state before retrying"
        ) from None
    except SQLAlchemyError:
        raise SourceDisableError(
            "Source disable could not be verified; inspect current state before retrying"
        ) from None
    return result
