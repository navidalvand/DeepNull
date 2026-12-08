"""Collect-only scheduler recovery. No provider or issuance handler is admitted."""

import json
import os
import signal
import sys
from threading import Event

from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from deepnull.config import ConfigError, load_deployment
from deepnull.storage import make_engine
from deepnull.storage.jobs import JobStoreError, scheduler_connection


def _report(state: str, reason: str, **counts: int) -> None:
    print(
        json.dumps(
            {
                "component": "worker",
                "mode": "COLLECT_ONLY",
                "state": state,
                "reason": reason,
                **counts,
            }
        ),
        flush=True,
    )


def supervise_scheduler(engine: Engine, stop: Event) -> None:
    """Only reconcile expired/exhausted jobs; never queue or execute unadmitted work."""
    previous: str | None = None

    def transition(state: str, reason: str) -> None:
        nonlocal previous
        if state != previous:
            _report(state, reason)
            previous = state

    while not stop.is_set():
        try:
            with scheduler_connection(engine) as scheduler:
                if scheduler is None:
                    transition("STANDBY", "SCHEDULER_LOCK_HELD")
                else:
                    transition("RECOVERY_ONLY", "SCHEDULER_LOCK_ACQUIRED")
                    while not stop.is_set():
                        jobs = scheduler.reconcile(max_jobs=100)
                        if jobs:
                            _report("RECOVERY_ONLY", "STALE_JOBS_RECONCILED", jobs=len(jobs))
                        stop.wait(15)
        except (SQLAlchemyError, JobStoreError):
            # Do not log DSNs, parameters, provider payload or raw DB exceptions.
            transition("DEGRADED", "SCHEDULER_DB_UNAVAILABLE")
        # A stale session has already been physically closed by the context
        # manager. Reacquire on a new session only after a bounded quiet wait.
        stop.wait(15)


def main() -> int:
    try:
        deployment = load_deployment(os.environ)
        if deployment.fixture_mode:
            raise ConfigError("the worker does not ingest fixtures; use the explicit fixture CLI")
        if deployment.database_url is None:
            raise ConfigError("DEEPNULL_DATABASE_URL is required")
    except ConfigError as error:
        print(f"deepnull worker: {error}", file=sys.stderr)
        return 2
    stop = Event()

    def shutdown(_signum: int, _frame: object) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    _report("IDLE", "NO_ADMITTED_PROVIDER")
    if stop.is_set():
        return 0
    try:
        engine = make_engine(deployment.database_url.get_secret_value())
    except ValueError:
        print("deepnull worker: invalid PostgreSQL configuration", file=sys.stderr)
        return 2
    try:
        supervise_scheduler(engine, stop)
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
