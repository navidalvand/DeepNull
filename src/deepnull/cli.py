"""Command-line entry point; operators mutate only through explicit commands."""

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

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


def _benchmark(opts: argparse.Namespace) -> int:
    unavailable = None
    if opts.split == "holdout":
        unavailable = "HOLDOUT_LOCKED"
    elif opts.suite == "news":
        unavailable = "NEWS_SUITE_NOT_VERIFIED"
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
    from deepnull.training.benchmark_fixture import run_fixture_benchmark

    try:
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
    parser = argparse.ArgumentParser(
        prog="deepnull", description="DeepNull private research runtime"
    )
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
    pause = ops.add_subparsers(dest="ops_command", required=True).add_parser(
        "pause", help="latch a scoped registry pointer with an exact generation and audit reason"
    )
    pause.add_argument("--reason", required=True, help="incident ID, not private notes")
    pause.add_argument("--grid", type=int, choices=[5, 10, 15, 30, 60], default=30)
    pause.add_argument("--track", choices=["MARKET_ONLY", "AUGMENTED"], default="MARKET_ONLY")
    pause.add_argument("--expect-generation", required=True, type=int)
    pause.add_argument("--confirm", action="store_true", help="explicit operator confirmation")
    registry = commands.add_parser("registry", help="private offline registry operations")
    preview = registry.add_subparsers(dest="registry_command", required=True).add_parser(
        "rollback-preflight", help="read one exact locked predecessor; never changes the registry"
    )
    preview.add_argument("--bundle", required=True, help="exact previous bundle SHA-256")
    preview.add_argument("--grid", type=int, choices=[5, 10, 15, 30, 60], default=30)
    preview.add_argument("--track", choices=["MARKET_ONLY", "AUGMENTED"], default="MARKET_ONLY")
    preview.add_argument("--expect-generation", required=True, type=int)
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
    opts = parser.parse_args(args)
    try:
        if opts.command == "benchmark" and opts.benchmark_command == "run":
            return _benchmark(opts)
        if opts.command == "calibrate":
            return _calibrate(opts)
        if opts.command == "ops" and opts.ops_command == "pause":
            return _pause_registry(opts)
        if opts.command == "registry" and opts.registry_command == "rollback-preflight":
            return _rollback_preflight(opts)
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
