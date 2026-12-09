#!/usr/bin/env python3
"""Record fixture-launcher calls in a synthetic trace; never invoke Docker."""

import json
import os
import sys

_KEYS = (
    "DEEPNULL_DB_NAME",
    "DEEPNULL_PROFILE",
    "DEEPNULL_FIXTURE_MODE",
    "DEEPNULL_API_PORT",
    "DEEPNULL_DASHBOARD_PORT",
    "COMPOSE_PROFILES",
    "DOCKER_BUILDKIT",
    "BUILDX_BUILDER",
    "COMPOSE_BAKE",
    "DEEPNULL_READ_TOKEN",
    "POSTGRES_PASSWORD",
)


def main(args: list[str]) -> int:
    with open(os.environ["FAKE_TRACE"], "a", encoding="utf-8") as stream:
        stream.write(json.dumps({"args": args, "env": [os.getenv(key) for key in _KEYS]}) + "\n")
    match args:
        case ["context", "show"]:
            print(os.environ["FAKE_CONTEXT"])
            return int(os.environ.get("FAKE_SHOW_EXIT", "0"))
        case ["context", "inspect", "--format", _, _]:
            print(os.environ["FAKE_ENDPOINT"])
            return int(os.environ.get("FAKE_INSPECT_EXIT", "0"))
        case ["--host", _, "compose", *_]:
            return 23 if os.environ.get("FAKE_FAIL_VERB", "") in args else 0
        case _:
            return 49


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
