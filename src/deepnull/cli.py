"""Command-line entry point; operators mutate only through explicit commands."""

import argparse
import hashlib
import json
import os
import re
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Final, Never, cast
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from sqlalchemy.exc import SQLAlchemyError

from deepnull.collectors.archive import ArchiveError
from deepnull.collectors.backfill import preview_backfill
from deepnull.collectors.backfill_apply import apply_backfill
from deepnull.collectors.probe import public_probe
from deepnull.collectors.registry import (
    RegistryError,
    load_catalog,
    readiness_report,
    source_report,
)
from deepnull.config import ConfigError, load_config, load_deployment

if TYPE_CHECKING:
    from deepnull.operations.registry_audit import RegistryAuditInputs

_REGISTRY_AUDIT_CARRIER: Final = Path("/etc/deepnull/registry-audit")
_REGISTRY_AUDIT_ADMIN_UID: Final = 0
_AUDIT_CARRIER_MAX: Final = 4096
_AUDIT_MAX_INT: Final = (1 << 63) - 1
_AUDIT_CARRIER_SCHEMA: Final = "deepnull.registry-audit-carrier.v1"
_SOURCE_OPS_ACTOR: Final = "deepnull_migrate"
_SOURCE_OPS_DB_ENV: Final = "DEEPNULL_SOURCE_OPS_DATABASE_URL"
_SOURCE_OPS_ID = re.compile(r"[a-z0-9][a-z0-9_.:-]{0,127}")
_SOURCE_OPS_RESERVED = re.compile(r"(?:fixture|synthetic|test|mock)(?:[_.:-]|$)")
_SOURCE_OPS_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_SOURCE_OPS_INCIDENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}")
_SOURCE_OPS_REFUSED: Final = (
    "source disable not verified; check private audit state before retrying"
)
_FIXTURE_INVALIDATION_REASONS: Final = (
    "SOURCE_CONFLICT",
    "DATA_STALE",
    "MODE_CHANGED",
    "MODEL_REVOKED",
)
_FIXTURE_INVALIDATION_DB = re.compile(r"deepnull_(?:fixture|test(?:_[a-z0-9_]+)?)")
_FIXTURE_INVALIDATION_CONFIG: Final = (
    "fixture invalidation requires explicit fixture mode and a local dedicated migrator URL"
)
_FIXTURE_INVALIDATION_REFUSED: Final = (
    "fixture invalidation not verified; check fixture history before retrying"
)


class _SourceDisableArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        # argparse embeds raw values in errors including remainders and
        # unexpected values on boolean flags. Never echo this command's argv.
        self.exit(
            2,
            "deepnull: invalid source disable arguments; see 'deepnull ops disable-source --help'\n",
        )


class _FixtureInvalidateArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        self.exit(
            2,
            "deepnull: invalid fixture invalidate arguments; see 'deepnull fixtures invalidate --help'\n",
        )


class _FixtureProspectiveArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        self.exit(
            2,
            "deepnull: invalid fixture audit arguments; see 'deepnull fixtures audit-prospective --help'\n",
        )


def _audit_fixture_prospective(opts: argparse.Namespace) -> int:
    from deepnull.evaluation.fixture_prospective import (
        MAX_FIXTURE_AUDIT_BYTES,
        audit_fixture_prospective,
    )

    try:
        digests = opts.expected_sha256
        if len(digests) != 1 or not re.fullmatch(r"[0-9a-f]{64}", digests[0]):
            raise ValueError
        if sys.stdin.isatty():
            raise ValueError
        raw = sys.stdin.buffer.read(MAX_FIXTURE_AUDIT_BYTES + 1)
        report = audit_fixture_prospective(raw, expected_sha256=digests[0])
        print(json.dumps(report, sort_keys=True, allow_nan=False))
    except (AttributeError, OSError, ValueError):
        raise ConfigError(
            "fixture prospective audit refused; provide bounded fixture JSON on stdin"
        ) from None
    return 0


def _serve_check(url: str) -> int:
    try:
        parsed = urlsplit(url)
        port = parsed.port
        if (
            parsed.scheme not in {"http", "https"}
            or parsed.hostname not in {"localhost", "127.0.0.1", "::1", "api"}
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
            or port == 0
            or any(c.isspace() for c in url)
        ):
            raise ValueError
        httpx.URL(url)
    except (ValueError, httpx.InvalidURL):
        raise ConfigError("use a local root API URL") from None
    states: dict[str, int | str] = {}
    with httpx.Client(base_url=url, timeout=3.0, trust_env=False, follow_redirects=False) as client:
        for name in ("live", "ready"):
            try:
                states[name] = client.get(f"/health/{name}").status_code
            except httpx.HTTPError:
                states[name] = "connection_error"
    print(json.dumps({"checks": states}, sort_keys=True))
    return 0 if all(value == 200 for value in states.values()) else 1


def _fixture_ingest() -> int:
    from deepnull.storage import load_fixture, make_engine

    deployment = load_deployment(os.environ)
    if not deployment.fixture_mode or deployment.database_url is None:
        raise ConfigError("fixture ingest requires an explicit fixture profile and database URL")
    engine = make_engine(deployment.database_url.get_secret_value())
    try:
        print(json.dumps(load_fixture(engine), sort_keys=True))
    finally:
        engine.dispose()
    return 0


def _disk_budget(artifact_root: Path) -> int:
    from deepnull.operations.disk_budget import DiskPressure, probe_artifact_volume

    result = probe_artifact_volume(artifact_root)
    print(json.dumps({"scope": "LOCAL_ARTIFACT_VOLUME_ONLY", **asdict(result)}, sort_keys=True))
    if result.pressure is DiskPressure.UNKNOWN:
        return 2
    return 0 if result.pressure is DiskPressure.NORMAL else 1


def _fixture_archive_demo() -> int:
    from deepnull.storage import make_engine
    from deepnull.storage.fixture_archive import seed_fixture_archive
    from deepnull.storage.forecast_ledger import FixtureLedgerError

    deployment = load_deployment(os.environ)
    if not deployment.fixture_mode or deployment.database_url is None:
        raise ConfigError("archive demo requires an explicit fixture profile and migrator URL")
    engine = make_engine(deployment.database_url.get_secret_value())
    try:
        print(json.dumps(seed_fixture_archive(engine), sort_keys=True))
    except FixtureLedgerError:
        raise ConfigError("archive demo requires the migrated synthetic fixture database") from None
    finally:
        engine.dispose()
    return 0


def _fixture_invalidate(opts: argparse.Namespace) -> int:
    invalid = (
        "fixture invalidation requires one canonical forecast UUID, a reason code and --confirm"
    )
    if opts.confirm != 1 or len(opts.forecast) != 1 or len(opts.reason) != 1:
        raise ConfigError(invalid)
    raw_id = opts.forecast[0]
    if len(raw_id) != 36:
        raise ConfigError(invalid)
    try:
        forecast_id = UUID(raw_id)
    except ValueError:
        raise ConfigError(invalid) from None
    if forecast_id.int == 0 or str(forecast_id) != raw_id:
        raise ConfigError(invalid)

    deployment = load_deployment(os.environ)
    if not deployment.fixture_mode or deployment.database_url is None:
        raise ConfigError(_FIXTURE_INVALIDATION_CONFIG)
    dsn = deployment.database_url.get_secret_value()
    # libpq can otherwise take a host address or service from the ambient env
    # even when the URL presents an explicitly local hostname.
    if (
        not 1 <= len(dsn) <= 4096
        or any(c.isspace() or not c.isprintable() for c in dsn)
        or any(name in os.environ for name in ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE"))
    ):
        raise ConfigError(_FIXTURE_INVALIDATION_CONFIG)

    from sqlalchemy import make_url

    from deepnull.clock import utc_iso
    from deepnull.storage import make_engine
    from deepnull.storage.forecast_ledger import FixtureLedgerError

    try:
        url = make_url(dsn)
    except (SQLAlchemyError, ValueError):
        raise ConfigError(_FIXTURE_INVALIDATION_CONFIG) from None
    database = url.database or ""
    # This QA writer must not resolve even a Compose-looking alias via DNS.
    if (
        url.drivername not in {"postgresql", "postgresql+psycopg"}
        or url.host not in {"localhost", "127.0.0.1", "::1"}
        or url.username != "deepnull_migrate"
        or url.query
        or (url.port is not None and not 1 <= url.port <= 65535)
        or len(database) > 63
        or _FIXTURE_INVALIDATION_DB.fullmatch(database) is None
    ):
        raise ConfigError(_FIXTURE_INVALIDATION_CONFIG)
    url = url.set(host="127.0.0.1" if url.host == "localhost" else url.host, port=url.port or 5432)

    try:
        from deepnull.storage.forecast_invalidations import (
            FixtureInvalidationReason,
            FixtureInvalidationRow,
            FixtureInvalidationWrite,
            append_fixture_forecast_invalidation,
        )
    except ImportError:
        raise ConfigError("fixture invalidation is unavailable in this build") from None

    try:
        reason = FixtureInvalidationReason(opts.reason[0])
        engine = make_engine(url, dedicated=True)
        try:
            result = append_fixture_forecast_invalidation(
                engine, forecast_id=forecast_id, reason=reason
            )
        finally:
            engine.dispose()
        if (
            not isinstance(result, FixtureInvalidationWrite)
            or result.forecast_id != forecast_id
            or not isinstance(result.invalidation, FixtureInvalidationRow)
            or result.invalidation.reason is not reason
            or result.status not in {"APPENDED", "ALREADY_PRESENT"}
        ):
            raise FixtureLedgerError(_FIXTURE_INVALIDATION_REFUSED)
        recorded_at = utc_iso(result.invalidation.invalidated_at)
    except (FixtureLedgerError, SQLAlchemyError, ValueError):
        raise ConfigError(_FIXTURE_INVALIDATION_REFUSED) from None
    print(
        json.dumps(
            {
                "status": result.status,
                "forecast_id": str(forecast_id),
                "reason": reason.value,
                "recorded_at": recorded_at,
            },
            sort_keys=True,
        )
    )
    return 0


def _benchmark(opts: argparse.Namespace) -> int:
    unavailable = None
    if opts.split == "holdout":
        unavailable = "HOLDOUT_LOCKED"
    elif opts.suite == "foundation":
        unavailable = "FOUNDATION_SUITE_NOT_VERIFIED"
    elif not opts.fixture:
        unavailable = "AUTHENTIC_DATA_NOT_ADMITTED"
    if unavailable is not None:
        print(
            json.dumps(
                {
                    "status": "BLOCKED",
                    "suite": opts.suite,
                    "split": opts.split,
                    "reason": unavailable,
                    "data_mode": "FIXTURE" if opts.fixture else "AUTHENTIC",
                    "publication_mode": "COLLECT_ONLY",
                    "holdout_scored": False,
                },
                sort_keys=True,
            )
        )
        return 2
    if any(v is None for v in (opts.artifact_root, opts.dataset_id, opts.code_commit)):
        raise RegistryError(
            "fixture benchmark requires --artifact-root, --dataset-id and --code-commit"
        )
    try:
        if opts.suite == "news":
            from deepnull.training.benchmark_news_fixture import run_news_fixture_benchmark

            report = run_news_fixture_benchmark(
                opts.artifact_root, opts.dataset_id, code_commit=opts.code_commit
            )
        else:
            from deepnull.training.benchmark_fixture import run_fixture_benchmark

            report = run_fixture_benchmark(
                opts.artifact_root, opts.dataset_id, code_commit=opts.code_commit
            )
        print(json.dumps(report, allow_nan=False, sort_keys=True, separators=(",", ":")))
    except (ValueError, OSError):
        raise RegistryError(
            "benchmark refused: check fixture artifact and locked ml extra"
        ) from None
    return 0


def _calibrate(opts: argparse.Namespace) -> int:
    if not opts.fixture:
        print(json.dumps({"status": "BLOCKED", "reason": "AUTHENTIC_DATA_NOT_ADMITTED"}))
        return 2
    if any(v is None for v in (opts.report, opts.artifact_root, opts.dataset_id, opts.code_commit)):
        raise ConfigError(
            "fixture calibration requires --report, --artifact-root, --dataset-id and --code-commit"
        )
    from deepnull.models import CatBoostVariant
    from deepnull.storage.local_evidence import read_pinned_report
    from deepnull.training.calibrate_fixture import calibrate_fixture

    try:
        expected = read_pinned_report(opts.report, opts.run_id)
        report = calibrate_fixture(
            opts.artifact_root,
            opts.dataset_id,
            benchmark_report=expected,
            benchmark_sha256=opts.run_id,
            experiment=CatBoostVariant(opts.experiment),
            code_commit=opts.code_commit,
        )
    except ValueError:
        raise ConfigError(
            "fixture calibration refused: verify the pinned benchmark and dataset"
        ) from None
    sys.stdout.write(report.report_bytes.decode("utf-8"))
    return 0


def _pause_registry(opts: argparse.Namespace) -> int:
    if not opts.confirm or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}", opts.reason):
        raise ConfigError("scoped registry pause requires --confirm and a valid incident ID")
    deployment = load_deployment(os.environ)
    if deployment.fixture_mode or deployment.database_url is None:
        raise ConfigError(
            "scoped registry pause requires an explicitly configured private migrator"
        )

    from deepnull.models.registry_policy import Scope, Track
    from deepnull.operations.registry_ops import RegistryPauseError, pause_registry_pointer
    from deepnull.storage import make_engine

    engine = make_engine(deployment.database_url.get_secret_value(), dedicated=True)
    try:
        result = pause_registry_pointer(
            engine,
            scope=Scope(grid_minutes=opts.grid, track=Track(opts.track)),
            expected_generation=opts.expect_generation,
            reason_sha256=hashlib.sha256(
                b"deepnull.ops.pause\0" + opts.reason.encode()
            ).hexdigest(),
        )
    except RegistryPauseError as exc:
        raise ConfigError(str(exc)) from None
    finally:
        engine.dispose()
    print(
        json.dumps(
            {
                "status": result.status,
                "scope": "REGISTRY_POINTER_ONLY",
                "grid_minutes": result.scope.grid_minutes,
                "track": result.scope.track.value,
                "generation": result.generation,
                "event_sha256": result.event_sha256,
                "publication_mode_changed": False,
                "actor": result.actor,
            },
            sort_keys=True,
        )
    )
    return 0


def _disable_source(opts: argparse.Namespace) -> int:
    if (
        opts.confirm != 1
        or len(opts.reason) != 1
        or _SOURCE_OPS_INCIDENT.fullmatch(opts.reason[0]) is None
    ):
        raise ConfigError("source disable requires --confirm and a valid incident ID")
    if (
        len(opts.source) != 1
        or _SOURCE_OPS_ID.fullmatch(opts.source[0]) is None
        or _SOURCE_OPS_RESERVED.match(opts.source[0])
    ):
        raise ConfigError("source disable requires one canonical non-fixture source ID")
    if (
        len(opts.expect_config_version) != 1
        or _SOURCE_OPS_VERSION.fullmatch(opts.expect_config_version[0]) is None
    ):
        raise ConfigError("source disable requires the exact source configuration version")
    source_id, expected_version, incident = (
        opts.source[0],
        opts.expect_config_version[0],
        opts.reason[0],
    )

    dsn = os.environ.get(_SOURCE_OPS_DB_ENV, "")
    if (
        load_deployment(os.environ).fixture_mode
        or not 1 <= len(dsn) <= 4096
        or any(c.isspace() or not c.isprintable() for c in dsn)
    ):
        raise ConfigError("source disable requires an explicitly configured private migrator")

    from sqlalchemy import make_url

    from deepnull.clock import utc_iso
    from deepnull.storage import make_engine

    try:
        url = make_url(dsn)
    except (SQLAlchemyError, ValueError):
        raise ConfigError(
            "source disable requires an explicitly configured private migrator"
        ) from None
    database = url.database or ""
    if (
        url.drivername not in {"postgresql", "postgresql+psycopg"}
        or url.username != _SOURCE_OPS_ACTOR
        or re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", database) is None
        or database in {"postgres", "template0", "template1"}
        or database.startswith(("deepnull_fixture", "deepnull_test"))
    ):
        raise ConfigError("source disable requires an explicitly configured private migrator")

    try:
        from deepnull.operations.source_ops import (
            SourceDisableError,
            SourceVersionMismatch,
            disable_market_source,
        )
    except ImportError:
        raise ConfigError("source disable is unavailable in this build") from None

    # No provider access, admission or registry changes. Storage must still
    # attest the physical database and actor, then atomically record the disable.
    try:
        engine = make_engine(url, dedicated=True)
        try:
            result = disable_market_source(
                engine,
                source_id=source_id,
                expected_config_version=expected_version,
                reason_sha256=hashlib.sha256(
                    b"deepnull.ops.disable-source\0" + incident.encode("ascii")
                ).hexdigest(),
                confirm=True,
            )
        finally:
            engine.dispose()
        disabled = (
            result.status == "DISABLED"
            and result.changed is True
            and result.event_sha256 is not None
            and re.fullmatch(r"[a-f0-9]{64}", result.event_sha256) is not None
            and result.recorded_at is not None
        )
        already_disabled = (
            result.status == "ALREADY_DISABLED"
            and result.changed is False
            and result.event_sha256 is None
            and result.recorded_at is None
        )
        if (
            result.source_id != source_id
            or result.config_version != expected_version
            or result.actor != f"postgres:{_SOURCE_OPS_ACTOR}"
            or not (disabled or already_disabled)
        ):
            raise ConfigError(_SOURCE_OPS_REFUSED)
        recorded_at = utc_iso(result.recorded_at) if result.recorded_at is not None else None
    except SourceVersionMismatch:
        raise ConfigError(
            "source configuration version changed; verify it before retrying"
        ) from None
    except (SourceDisableError, SQLAlchemyError, ValueError):
        raise ConfigError(_SOURCE_OPS_REFUSED) from None

    print(
        json.dumps(
            {
                "status": result.status,
                "scope": "PRIVATE_SOURCE_DISABLE_ONLY",
                "source_id": result.source_id,
                "config_version": result.config_version,
                "event_sha256": result.event_sha256,
                "recorded_at": recorded_at,
                "actor": result.actor,
                "changed": result.changed,
                "publication_mode_changed": False,
            },
            sort_keys=True,
        )
    )
    return 0


def _rollback_preflight(opts: argparse.Namespace) -> int:
    if not re.fullmatch(r"[a-f0-9]{64}", opts.bundle):
        raise ConfigError("provide the exact previous bundle SHA-256")
    deployment = load_deployment(os.environ)
    if deployment.fixture_mode or deployment.database_url is None:
        raise ConfigError("rollback preflight requires an explicitly configured private migrator")

    from deepnull.clock import utc_iso
    from deepnull.models.registry_policy import Scope, Track
    from deepnull.operations.rollback_preflight import (
        RollbackPreflightError,
        inspect_registry_rollback,
    )
    from deepnull.storage import make_engine

    engine = make_engine(deployment.database_url.get_secret_value(), dedicated=True)
    try:
        result = inspect_registry_rollback(
            engine,
            scope=Scope(grid_minutes=opts.grid, track=Track(opts.track)),
            expected_generation=opts.expect_generation,
            previous_bundle_sha256=opts.bundle,
        )
    except RollbackPreflightError as exc:
        raise ConfigError(str(exc)) from None
    finally:
        engine.dispose()

    print(
        json.dumps(
            {
                "status": result.status,
                "mode": "READ_ONLY_PREFLIGHT",
                "grid_minutes": result.scope.grid_minutes,
                "track": result.scope.track.value,
                "actor": result.actor,
                "observed_at": utc_iso(result.observed_at),
                "generation": result.generation,
                "requested_bundle_sha256": result.requested_bundle_sha256,
                "previous_bundle_sha256": result.previous_bundle_sha256,
                "pointer_sha256": result.pointer_sha256,
                "approved_head_sha256": result.approved_head_sha256,
                "approved_at": utc_iso(result.approved_at) if result.approved_at else None,
                "blockers": result.blockers,
                "changed": result.changed,
                "publication_mode_changed": False,
            },
            sort_keys=True,
        )
    )
    # None of the observed states authorizes an actual rollback.
    return 2


@contextmanager
def _audit_carrier_dir() -> Iterator[int]:
    """Fixed current host-owned carrier; neither flags nor env can select it."""
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_RDONLY
    fd = os.open("/", flags)
    try:
        for path in _REGISTRY_AUDIT_CARRIER.parts[1:]:
            info = os.fstat(fd)
            if info.st_uid != _REGISTRY_AUDIT_ADMIN_UID or info.st_mode & 0o022:
                raise ConfigError("registry audit requires a protected administrator carrier")
            child = os.open(path, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        leaf = os.fstat(fd)
        if leaf.st_uid != _REGISTRY_AUDIT_ADMIN_UID or stat.S_IMODE(leaf.st_mode) not in (
            0o550,
            0o750,
        ):
            raise ConfigError("registry audit requires a private administrator carrier directory")
        yield fd
    finally:
        os.close(fd)


def _audit_carrier_identity(info: os.stat_result, cap: int) -> tuple[int, ...]:
    if (
        info.st_uid != _REGISTRY_AUDIT_ADMIN_UID
        or not stat.S_ISREG(info.st_mode)
        or stat.S_IMODE(info.st_mode) not in (0o400, 0o440)
        or info.st_nlink != 1
        or not 1 <= info.st_size <= cap
    ):
        raise ConfigError(
            "registry audit carrier members must be bounded private administrator files"
        )
    return (
        info.st_dev,
        info.st_ino,
        info.st_uid,
        info.st_gid,
        info.st_mode,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _audit_carrier_read(fd: int, name: str, cap: int) -> bytes:
    old = os.stat(name, dir_fd=fd, follow_symlinks=False)
    identity = _audit_carrier_identity(old, cap)
    flags = os.O_NOFOLLOW | os.O_CLOEXEC | os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY
    member = os.open(name, flags, dir_fd=fd)
    try:
        if _audit_carrier_identity(os.fstat(member), cap) != identity:
            raise ConfigError("registry audit carrier changed during verified read")
        # Read the already-open inode, never reopen a verified path. A single
        # extra byte detects growth beyond the measured bounded size.
        with os.fdopen(member, "rb", buffering=0, closefd=False) as stream:
            raw = stream.read(old.st_size + 1)
        if (
            len(raw) != old.st_size
            or _audit_carrier_identity(os.fstat(member), cap) != identity
            or _audit_carrier_identity(os.stat(name, dir_fd=fd, follow_symlinks=False), cap)
            != identity
        ):
            raise ConfigError("registry audit carrier changed during verified read")
        return raw
    finally:
        os.close(member)


def _audit_dir_identity(fd: int) -> tuple[int, ...]:
    info = os.fstat(fd)
    return (
        info.st_dev,
        info.st_ino,
        info.st_uid,
        info.st_gid,
        info.st_mode,
        info.st_ctime_ns,
        info.st_mtime_ns,
    )


def _load_registry_audit_inputs() -> tuple["RegistryAuditInputs", tuple[int, ...]]:
    from deepnull.operations.registry_audit import RegistryAuditInputs
    from deepnull.operations.registry_rehydrate import ProspectiveContent
    from deepnull.operations.registry_trust_config import _MAX_CONFIG_BYTES, _limit_depth
    from deepnull.operations.signed_receipts import _instant, _read
    from deepnull.training.frozen_split_commitment import _MAX_BYTES as split_cap

    try:
        with _audit_carrier_dir() as fd:
            identity = _audit_dir_identity(fd)
            raw = _audit_carrier_read(fd, "carrier.json", _AUDIT_CARRIER_MAX)
            _limit_depth(raw)
            plan = _read(raw)
            if (
                plan.keys()
                != {"schema", "evidence_root", "preregistration_receipt_sha256", "prospective"}
                or plan["schema"] != _AUDIT_CARRIER_SCHEMA
            ):
                raise ConfigError("registry audit carrier schema or fields are invalid")
            root = plan["evidence_root"]
            prereg = plan["preregistration_receipt_sha256"]
            evidence = plan["prospective"]
            if (
                not isinstance(root, str)
                or not root.isprintable()
                or not isinstance(prereg, str)
                or re.fullmatch(r"[a-f0-9]{64}", prereg) is None
                or not isinstance(evidence, dict)
                or evidence.keys()
                != {
                    "shadow_ledger_sha256",
                    "first_origin",
                    "last_matured_origin",
                    "eligible_sessions",
                    "eligible_origins",
                    "matured",
                    "nonoverlapping_matured",
                }
            ):
                raise ConfigError(
                    "registry audit carrier must bind an absolute root and exact evidence references"
                )
            root_path = Path(root)
            shadow = evidence["shadow_ledger_sha256"]
            if (
                root_path.anchor != "/"
                or root_path == Path("/")
                or str(root_path) != root
                or ".." in root_path.parts
                or not isinstance(shadow, str)
                or re.fullmatch(r"[a-f0-9]{64}", shadow) is None
                or any(
                    type(evidence[name]) is not int or not 1 <= evidence[name] <= _AUDIT_MAX_INT
                    for name in (
                        "eligible_sessions",
                        "eligible_origins",
                        "matured",
                        "nonoverlapping_matured",
                    )
                )
            ):
                raise ConfigError(
                    "registry audit carrier geometry or prospective counts are invalid"
                )
            prospective = ProspectiveContent(
                shadow_ledger_sha256=shadow,
                first_origin=_instant(evidence["first_origin"]),
                last_matured_origin=_instant(evidence["last_matured_origin"]),
                eligible_sessions=cast(int, evidence["eligible_sessions"]),
                eligible_origins=cast(int, evidence["eligible_origins"]),
                matured=cast(int, evidence["matured"]),
                nonoverlapping_matured=cast(int, evidence["nonoverlapping_matured"]),
            )
            pin = _audit_carrier_read(fd, "current-trust.sha256", 65)
            if re.fullmatch(rb"[a-f0-9]{64}\n", pin) is None:
                raise ConfigError("registry audit requires an independent current trust pin")
            public_trust = _audit_carrier_read(fd, "public-trust.json", _MAX_CONFIG_BYTES)
            frozen_split = _audit_carrier_read(fd, "frozen-split.json", split_cap)
            return RegistryAuditInputs(
                evidence_root=root_path,
                public_trust_bytes=public_trust,
                expected_trust_sha256=pin[:-1].decode("ascii"),
                frozen_split_bytes=frozen_split,
                preregistration_receipt_sha256=prereg,
                prospective=prospective,
            ), identity
    except ConfigError:
        raise
    except (OSError, ValueError, TypeError, OverflowError):
        raise ConfigError("protected registry audit carrier is unavailable or invalid") from None


def _recheck_registry_audit_carrier(identity: tuple[int, ...], trusted_sha256: str) -> None:
    # The administrator may rotate the directory or the trust pin. Reopen the
    # active name instead of accepting a still-readable retired descriptor.
    try:
        with _audit_carrier_dir() as fd:
            if (
                _audit_dir_identity(fd) != identity
                or _audit_carrier_read(fd, "current-trust.sha256", 65)
                != f"{trusted_sha256}\n".encode("ascii")
                or _audit_dir_identity(fd) != identity
            ):
                raise ConfigError(
                    "current registry audit carrier or trust pin changed; retry the read-only audit"
                )
    except OSError:
        raise ConfigError(
            "current registry audit carrier is unavailable; retry the read-only audit"
        ) from None


def _registry_audit_sidecars(opts: argparse.Namespace) -> int:
    if (
        not re.fullmatch(r"[a-f0-9]{64}", opts.bundle)
        or not 0 <= opts.expect_generation <= _AUDIT_MAX_INT
    ):
        raise ConfigError("registry audit requires an exact previous bundle and pointer generation")
    if sys.platform != "linux":
        raise ConfigError("registry audit requires a protected Linux operator host")
    deployment = load_deployment(os.environ)
    if deployment.fixture_mode or deployment.database_url is None:
        raise ConfigError("registry audit requires the explicitly configured authentic migrator")

    from deepnull.clock import utc_iso
    from deepnull.models.registry_policy import Scope, Track
    from deepnull.operations.registry_audit import (
        RegistryAuditRefused,
        RegistryAuditResult,
        audit_registry_rollback,
    )
    from deepnull.operations.rollback_preflight import (
        RollbackPreflightError,
        inspect_registry_rollback,
    )
    from deepnull.storage import make_engine

    scope = Scope(grid_minutes=opts.grid, track=Track(opts.track))
    engine = make_engine(deployment.database_url.get_secret_value(), dedicated=True)
    try:
        preview = inspect_registry_rollback(
            engine,
            scope=scope,
            previous_bundle_sha256=opts.bundle,
            expected_generation=opts.expect_generation,
        )
        if preview.status != "BLOCKED_EVIDENCE":
            result = RegistryAuditResult(
                scope=scope,
                status="PREFLIGHT_BLOCKED",
                preflight_status=preview.status,
                observed_at=preview.observed_at,
                requested_bundle_sha256=opts.bundle,
                pointer_generation=preview.generation,
                pointer_sha256=preview.pointer_sha256,
                blockers=preview.blockers,
            )
        else:
            inputs, identity = _load_registry_audit_inputs()
            result = audit_registry_rollback(
                engine,
                scope=scope,
                previous_bundle_sha256=opts.bundle,
                expected_generation=opts.expect_generation,
                inputs=inputs,
            )
            if result.status == "REPLAY_VERIFIED_OFFLINE":
                if (
                    result.replayed_head_sha256 != preview.approved_head_sha256
                    or result.pointer_sha256 != preview.pointer_sha256
                ):
                    raise ConfigError(
                        "registry pointer or approval changed; retry the read-only audit"
                    )
                _recheck_registry_audit_carrier(identity, inputs.expected_trust_sha256)
    except (RollbackPreflightError, RegistryAuditRefused) as exc:
        raise ConfigError(str(exc)) from None
    finally:
        engine.dispose()
    print(
        json.dumps(
            {
                "mode": "READ_ONLY_OFFLINE_AUDIT",
                "status": result.status,
                "preflight_status": result.preflight_status,
                "grid_minutes": result.scope.grid_minutes,
                "track": result.scope.track.value,
                "observed_at": utc_iso(result.observed_at),
                "requested_bundle_sha256": result.requested_bundle_sha256,
                "pointer_generation": result.pointer_generation,
                "pointer_sha256": result.pointer_sha256,
                "replayed_head_sha256": result.replayed_head_sha256,
                "frozen_split_sha256": result.frozen_split_sha256,
                "blockers": result.blockers,
                "changed": False,
                "rollback_authorized": False,
                "publication_mode_changed": False,
            },
            sort_keys=True,
        )
    )
    return 0 if result.status == "REPLAY_VERIFIED_OFFLINE" else 2


def _replay_fixture_cli(opts: argparse.Namespace) -> int:
    if not opts.fixture:
        print(json.dumps({"status": "BLOCKED", "reason": "NO_APPROVED_REPLAY_BUNDLE"}))
        return 2
    if any(
        v is None
        for v in (
            opts.report,
            opts.run_id,
            opts.artifact_root,
            opts.dataset_id,
            opts.code_commit,
            opts.synthetic_start,
        )
    ):
        raise ConfigError(
            "fixture replay requires pinned report/dataset inputs and --synthetic-start"
        )
    from deepnull.clock import utc_iso
    from deepnull.models import CatBoostVariant
    from deepnull.storage.local_evidence import read_pinned_report
    from deepnull.training.replay_fixture import (
        prepare_fixture_replay_bundle,
        replay_fixture,
        resolve_fixture_replay,
        synthetic_replay_cohort,
    )

    try:
        if not re.fullmatch(r"[a-f0-9]{64}", opts.bundle):
            raise ValueError
        start = datetime.fromisoformat(opts.synthetic_start)
        cohort = synthetic_replay_cohort(start)
        bundle = prepare_fixture_replay_bundle(
            opts.artifact_root,
            opts.dataset_id,
            benchmark_report=read_pinned_report(opts.report, opts.run_id),
            benchmark_sha256=opts.run_id,
            experiment=CatBoostVariant(opts.experiment),
            code_commit=opts.code_commit,
        )
        semantic_bundle = json.loads(bundle.calibration_report_bytes)["reproducibility_sha256"]
        if semantic_bundle != opts.bundle:
            raise ValueError
        forecast = replay_fixture(
            bundle, cohort, as_of=start + timedelta(hours=2), code_commit=opts.code_commit
        )
        result = resolve_fixture_replay(forecast, cohort, checked_at=forecast.origin.matures_at)
    except (ValueError, KeyError, OverflowError):
        raise ConfigError(
            "fixture replay refused: verify the semantic bundle, report and separate date"
        ) from None
    print(
        json.dumps(
            {
                "status": "FIXTURE_REPLAY_ONLY",
                "publication_mode": "COLLECT_ONLY",
                "semantic_fixture_bundle_sha256": opts.bundle,
                "frozen_forecast_receipt_sha256": forecast.sha256,
                "forecast": json.loads(forecast.report_bytes),
                "outcome": {
                    "checked_at": utc_iso(result.checked_at),
                    "status": result.status.value,
                    "actual_direction": result.direction.value if result.direction else None,
                    "actual_log_return": str(result.log_return)
                    if result.log_return is not None
                    else None,
                    "reason": result.reason.value if result.reason else None,
                },
            },
            allow_nan=False,
            sort_keys=True,
        )
    )
    return 0


def main(args: list[str] | None = None) -> int:
    argv = sys.argv[1:] if args is None else args
    parser_type: type[argparse.ArgumentParser] = argparse.ArgumentParser
    if argv[:2] == ["ops", "disable-source"]:
        parser_type = _SourceDisableArgumentParser
    elif argv[:2] == ["fixtures", "invalidate"]:
        parser_type = _FixtureInvalidateArgumentParser
    elif argv[:2] == ["fixtures", "audit-prospective"]:
        parser_type = _FixtureProspectiveArgumentParser
    # parse_args() reports unknown leftovers on the root parser even when
    # their subcommand was recognized, so redact there and in its subparsers.
    parser = parser_type(prog="deepnull", description="DeepNull private research runtime")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve-check", help="check the local read API health")
    serve.add_argument("--url", default="http://127.0.0.1:8000")
    cfg = commands.add_parser(
        "config-check", help="validate configuration without printing secrets"
    )
    cfg.add_argument("--config", type=Path)
    fixture = commands.add_parser("fixtures", help="isolated fixture tools, never live market data")
    fixture_commands = fixture.add_subparsers(dest="fixture_command", required=True)
    fixture_commands.add_parser("ingest")
    fixture_commands.add_parser("archive-demo", help="seed three expressly synthetic past outcomes")
    prospective = fixture_commands.add_parser(
        "audit-prospective",
        help="check a bounded synthetic schedule and outcomes offline from stdin",
        allow_abbrev=False,
    )
    prospective.add_argument(
        "--expected-sha256",
        action="append",
        required=True,
        help="exact SHA-256 of the fixture input bytes",
    )
    invalidate = fixture_commands.add_parser(
        "invalidate", help="append one reason to a historical fixture forecast", allow_abbrev=False
    )
    invalidate.add_argument("--forecast", required=True, action="append", help="exact fixture UUID")
    invalidate.add_argument(
        "--reason", required=True, action="append", choices=_FIXTURE_INVALIDATION_REASONS
    )
    invalidate.add_argument("--confirm", action="count", help="explicit operator confirmation")
    sources = commands.add_parser("sources", help="inspect market-source admission")
    probe = sources.add_subparsers(dest="source_command", required=True).add_parser(
        "probe", help="report bounded, pinned source-validation evidence without network access"
    )
    probe.add_argument("--source")
    probe.add_argument(
        "--live", action="store_true", help="opt in to one allowlisted anonymous GET"
    )
    probe.add_argument("--config", type=Path)
    probe.add_argument("--registry", type=Path, default=Path("configs/sources.yaml"))
    data = commands.add_parser("data", help="inspect data-readiness gates")
    data_commands = data.add_subparsers(dest="data_command", required=True)
    audit = data_commands.add_parser("audit")
    audit.add_argument("--registry", type=Path, default=Path("configs/sources.yaml"))
    data_commands.add_parser(
        "audit-fixture", help="audit the built-in synthetic coverage ledger offline without writes"
    )
    navasan = data_commands.add_parser(
        "audit-navasan", help="inspect hash-pinned local Navasan day pairs without ingestion"
    )
    navasan.add_argument("--directory", type=Path, required=True, help="private input directory")
    navasan.add_argument("--manifest-sha256", required=True, help="exact local manifest digest")
    backfill = data_commands.add_parser("backfill", help="validate a local archive without writes")
    backfill.add_argument("--registry", type=Path, default=Path("configs/sources.yaml"))
    backfill.add_argument("--source", required=True)
    backfill.add_argument("--input", type=Path, required=True, help="local permitted JSON archive")
    backfill.add_argument("--symbol")
    backfill.add_argument("--from", dest="inclusive_start")
    backfill.add_argument("--to", dest="exclusive_end")
    backfill.add_argument("--expected-sha256")
    backfill.add_argument(
        "--apply", action="store_true", help="explicitly write an already admitted archive"
    )
    features = commands.add_parser("features", help="build or gate causal feature datasets")
    build = features.add_subparsers(dest="feature_command", required=True).add_parser("build")
    build.add_argument("--grid", choices=["verified", "30"], required=True)
    build.add_argument("--registry", type=Path, default=Path("configs/sources.yaml"))
    build.add_argument("--fixture", action="store_true", help="explicit synthetic QA dataset")
    build.add_argument("--artifact-root", type=Path)
    build.add_argument("--code-commit")
    benchmark = commands.add_parser("benchmark", help="run or gate offline experiments")
    bench_run = benchmark.add_subparsers(dest="benchmark_command", required=True).add_parser("run")
    bench_run.add_argument("--suite", choices=["core", "news", "foundation"], required=True)
    bench_run.add_argument("--split", choices=["dev", "holdout"], required=True)
    bench_run.add_argument("--fixture", action="store_true", help="explicit synthetic QA benchmark")
    bench_run.add_argument("--artifact-root", type=Path)
    bench_run.add_argument("--dataset-id")
    bench_run.add_argument("--code-commit")
    cal = commands.add_parser("calibrate", help="fit temperature scaling on an isolated fixture")
    cal.add_argument(
        "--run-id", required=True, help="exact SHA-256 of the fixture benchmark report"
    )
    cal.add_argument("--fixture", action="store_true", help="explicit synthetic software check")
    cal.add_argument("--report", type=Path)
    cal.add_argument("--artifact-root", type=Path)
    cal.add_argument("--dataset-id")
    cal.add_argument("--code-commit")
    cal.add_argument("--experiment", choices=["E01", "E02"], default="E01")
    ops = commands.add_parser("ops", help="private operator controls, never public writes")
    ops_commands = ops.add_subparsers(dest="ops_command", required=True)
    pause = ops_commands.add_parser(
        "pause", help="latch a scoped registry pointer with an exact generation and audit reason"
    )
    pause.add_argument("--reason", required=True, help="incident ID, not private notes")
    pause.add_argument("--grid", type=int, choices=[5, 10, 15, 30, 60], default=30)
    pause.add_argument("--track", choices=["MARKET_ONLY", "AUGMENTED"], default="MARKET_ONLY")
    pause.add_argument("--expect-generation", required=True, type=int)
    pause.add_argument("--confirm", action="store_true", help="explicit operator confirmation")
    disable_source = ops_commands.add_parser(
        "disable-source",
        help="disable one private market source with an exact configuration version and audit reason",
        allow_abbrev=False,
    )
    disable_source.add_argument(
        "--source", action="append", required=True, help="canonical source identifier"
    )
    disable_source.add_argument(
        "--expect-config-version", action="append", required=True, help="exact current version"
    )
    disable_source.add_argument(
        "--reason", action="append", required=True, help="short incident ID, not private notes"
    )
    disable_source.add_argument("--confirm", action="count", help="explicit operator confirmation")
    disk = ops_commands.add_parser(
        "disk-budget", help="read capacity of one approved local artifact volume only"
    )
    disk.add_argument(
        "--artifact-root", type=Path, required=True, help="existing absolute non-linked directory"
    )
    registry = commands.add_parser("registry", help="private offline registry operations")
    registry_commands = registry.add_subparsers(dest="registry_command", required=True)
    preview = registry_commands.add_parser(
        "rollback-preflight", help="read one exact locked predecessor; never changes the registry"
    )
    preview.add_argument("--bundle", required=True, help="exact previous bundle SHA-256")
    preview.add_argument("--grid", type=int, choices=[5, 10, 15, 30, 60], default=30)
    preview.add_argument("--track", choices=["MARKET_ONLY", "AUGMENTED"], default="MARKET_ONLY")
    preview.add_argument("--expect-generation", required=True, type=int)
    audit_sidecars = registry_commands.add_parser(
        "audit-sidecars",
        help="verify the exact paused prior offline; never authorize rollback",
        description="Read-only offline diagnostic using the fixed administrator carrier at "
        "/etc/deepnull/registry-audit. Does not authorize rollback or change publication mode.",
    )
    audit_sidecars.add_argument("--bundle", required=True, help="exact previous bundle SHA-256")
    audit_sidecars.add_argument("--grid", type=int, choices=[5, 10, 15, 30, 60], default=30)
    audit_sidecars.add_argument(
        "--track", choices=["MARKET_ONLY", "AUGMENTED"], default="MARKET_ONLY"
    )
    audit_sidecars.add_argument("--expect-generation", required=True, type=int)
    replay = commands.add_parser("replay", help="reproduce a separate dated synthetic replay")
    replay.add_argument(
        "--bundle", required=True, help="fixture calibration reproducibility SHA-256"
    )
    replay.add_argument("--fixture", action="store_true", help="explicit synthetic software check")
    replay.add_argument(
        "--synthetic-start", help="explicit UTC start strictly after sealed holdout"
    )
    replay.add_argument("--run-id", help="exact SHA-256 of the fixture benchmark report")
    replay.add_argument("--report", type=Path)
    replay.add_argument("--artifact-root", type=Path)
    replay.add_argument("--dataset-id")
    replay.add_argument("--code-commit")
    replay.add_argument("--experiment", choices=["E01", "E02"], default="E01")
    opts = parser.parse_args(argv)
    try:
        if opts.command == "benchmark" and opts.benchmark_command == "run":
            return _benchmark(opts)
        if opts.command == "calibrate":
            return _calibrate(opts)
        if opts.command == "ops" and opts.ops_command == "pause":
            return _pause_registry(opts)
        if opts.command == "ops" and opts.ops_command == "disable-source":
            return _disable_source(opts)
        if opts.command == "ops" and opts.ops_command == "disk-budget":
            return _disk_budget(opts.artifact_root)
        if opts.command == "registry" and opts.registry_command == "rollback-preflight":
            return _rollback_preflight(opts)
        if opts.command == "registry" and opts.registry_command == "audit-sidecars":
            return _registry_audit_sidecars(opts)
        if opts.command == "replay":
            return _replay_fixture_cli(opts)
        if opts.command == "serve-check":
            return _serve_check(opts.url)
        if opts.command == "config-check":
            config = load_config(opts.config)
            deployment = load_deployment(os.environ)
            print(json.dumps({"mode": config.publication_mode, "fixture": deployment.fixture_mode}))
            return 0
        if opts.command == "fixtures" and opts.fixture_command == "ingest":
            return _fixture_ingest()
        if opts.command == "fixtures" and opts.fixture_command == "archive-demo":
            return _fixture_archive_demo()
        if opts.command == "fixtures" and opts.fixture_command == "audit-prospective":
            return _audit_fixture_prospective(opts)
        if opts.command == "fixtures" and opts.fixture_command == "invalidate":
            return _fixture_invalidate(opts)
        if opts.command == "sources" and opts.source_command == "probe":
            load_config(opts.config)
            catalog = load_catalog(opts.registry)
            report = (
                public_probe(catalog, opts.source, opts.registry)
                if opts.live
                else source_report(catalog, opts.source)
            )
            print(json.dumps(report, sort_keys=True))
            return 0
        if opts.command == "data" and opts.data_command == "audit":
            print(json.dumps(readiness_report(load_catalog(opts.registry)), sort_keys=True))
            return 0
        if opts.command == "data" and opts.data_command == "audit-navasan":
            from deepnull.collectors.navasan_audit import NavasanAuditError, audit_navasan_days

            try:
                report = audit_navasan_days(
                    opts.directory,
                    manifest_sha256=opts.manifest_sha256,
                    checked_at=datetime.now(UTC),
                )
            except NavasanAuditError as error:
                raise RegistryError(str(error)) from None
            print(json.dumps(report, sort_keys=True, allow_nan=False))
            return 0
        if opts.command == "data" and opts.data_command == "audit-fixture":
            from deepnull.features.fixture_dataset import audit_fixture_dataset

            try:
                report = audit_fixture_dataset()
            except ValueError:
                raise RegistryError("synthetic fixture coverage audit refused") from None
            print(json.dumps(report, sort_keys=True, allow_nan=False))
            return 0
        if opts.command == "data" and opts.data_command == "backfill":
            catalog = load_catalog(opts.registry)
            if opts.apply:
                result = apply_backfill(
                    catalog,
                    opts.source,
                    opts.input,
                    load_deployment(os.environ),
                    symbol=opts.symbol,
                    expected_sha256=opts.expected_sha256,
                    inclusive_start=opts.inclusive_start,
                    exclusive_end=opts.exclusive_end,
                )
            else:
                result = preview_backfill(
                    catalog,
                    opts.source,
                    opts.input,
                    symbol=opts.symbol,
                    expected_sha256=opts.expected_sha256,
                    inclusive_start=opts.inclusive_start,
                    exclusive_end=opts.exclusive_end,
                )
            print(json.dumps(result, sort_keys=True))
            return 0
        if opts.command == "features" and opts.feature_command == "build":
            if not opts.fixture:
                print(json.dumps(readiness_report(load_catalog(opts.registry)), sort_keys=True))
                return 2
            if opts.artifact_root is None or opts.code_commit is None:
                raise RegistryError(
                    "fixture build requires an existing --artifact-root and --code-commit"
                )
            from deepnull.features.fixture_dataset import write_fixture_dataset
            from deepnull.storage.manifests import ArtifactError

            try:
                artifact = write_fixture_dataset(opts.artifact_root, opts.code_commit)
            except (ArtifactError, ValueError):
                raise RegistryError("synthetic fixture dataset build refused") from None
            print(
                json.dumps(
                    {
                        "status": "FIXTURE_DATASET_WRITTEN",
                        "data_mode": "FIXTURE",
                        "grid_minutes": 30,
                        "publication_mode": "COLLECT_ONLY",
                        "dataset_id": artifact.dataset_id,
                        "relative_directory": str(artifact.relative_directory),
                    },
                    sort_keys=True,
                )
            )
            return 0
    except (ConfigError, RegistryError, ArchiveError) as exc:
        print(f"deepnull: {exc}", file=sys.stderr)
        return 2
    except (SQLAlchemyError, ValueError):
        print("deepnull: database operation refused or failed", file=sys.stderr)
        return 1
    parser.error("unsupported command")


if __name__ == "__main__":
    raise SystemExit(main())
