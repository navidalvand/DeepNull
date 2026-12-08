"""P01 collect-only worker lifecycle. No provider is admitted in this build."""

import json
import os
import signal
import sys
from threading import Event

from deepnull.config import ConfigError, load_deployment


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
    print(
        json.dumps(
            {
                "component": "worker",
                "mode": "COLLECT_ONLY",
                "state": "IDLE",
                "reason": "NO_ADMITTED_PROVIDER",
            }
        ),
        flush=True,
    )
    stop.wait()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
