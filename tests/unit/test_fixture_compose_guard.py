import json
import os
import shutil
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_FAKE_DOCKER = """#!/usr/bin/env python3
import json, os, sys

keys = ('DEEPNULL_DB_NAME', 'DEEPNULL_PROFILE', 'DEEPNULL_FIXTURE_MODE',
        'DEEPNULL_API_PORT', 'DEEPNULL_DASHBOARD_PORT', 'COMPOSE_PROFILES',
        'DOCKER_BUILDKIT', 'BUILDX_BUILDER', 'COMPOSE_BAKE', 'DEEPNULL_READ_TOKEN',
        'POSTGRES_PASSWORD')
with open(os.environ['FAKE_TRACE'], 'a', encoding='utf-8') as stream:
    stream.write(json.dumps({'args': sys.argv[1:], 'env': [os.getenv(key) for key in keys]}) + '\\n')
match sys.argv[1:]:
    case ['context', 'show']:
        print(os.environ['FAKE_CONTEXT'])
        sys.exit(int(os.environ.get('FAKE_SHOW_EXIT', '0')))
    case ['context', 'inspect', '--format', _, _]:
        print(os.environ['FAKE_ENDPOINT'])
        sys.exit(int(os.environ.get('FAKE_INSPECT_EXIT', '0')))
    case ['--host', _, 'compose', *_]:
        if os.environ.get('FAKE_FAIL_VERB', '') in sys.argv[1:]:
            sys.exit(23)
    case _:
        sys.exit(49)
"""


@dataclass
class Harness:
    root: Path
    trace: Path
    env: dict[str, str]

    def run(self, *args: str, make: bool = False) -> subprocess.CompletedProcess[str]:
        cmd = ["make", *args] if make else ["/bin/sh", "tools/fixture_local_compose.sh", *args]
        return subprocess.run(
            cmd,
            cwd=self.root,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    def calls(self) -> list[dict[str, list[str | None]]]:
        if not self.trace.exists():
            return []
        return [json.loads(line) for line in self.trace.read_text().splitlines()]


@pytest.fixture
def harness(tmp_path: Path) -> Harness:
    # A Linux socket inode verifies the shell predicate without opening or
    # listening on a real socket. The fake CLI never connects to it.
    endpoint = tmp_path / "d.sock"
    os.mknod(endpoint, stat.S_IFSOCK | 0o600)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    docker = fake_bin / "docker"
    docker.write_text(_FAKE_DOCKER)
    docker.chmod(0o700)
    (tmp_path / "tools").mkdir()
    shutil.copyfile(
        _ROOT / "tools/fixture_local_compose.sh", tmp_path / "tools/fixture_local_compose.sh"
    )
    shutil.copyfile(_ROOT / "Makefile", tmp_path / "Makefile")
    (tmp_path / ".env.example").touch(mode=0o600)
    (tmp_path / ".env").touch(mode=0o600)
    trace = tmp_path / "trace.jsonl"
    env = {
        "PATH": str(fake_bin) + os.pathsep + os.environ["PATH"],
        "FAKE_TRACE": str(trace),
        "FAKE_CONTEXT": "local-test.1",
        "FAKE_ENDPOINT": f"unix://{endpoint}",
        "COMPOSE_FILE": "ambient.override.yaml",
        "COMPOSE_PROFILES": "ambient",
        "COMPOSE_PROJECT_NAME": "authentic-not-this-project",
        "DEEPNULL_DB_NAME": "authentic-not-this-database",
        "DEEPNULL_PROFILE": "production",
        "DEEPNULL_FIXTURE_MODE": "false",
        "DEEPNULL_API_PORT": "10080",
        "DEEPNULL_DASHBOARD_PORT": "10081",
        "DEEPNULL_READ_TOKEN": "ambient-authentic-test-only",
        "POSTGRES_PASSWORD": "ambient-password-test-only",
    }
    return Harness(tmp_path, trace, env)


_UP = ["up", "--build", "--detach", "--wait", "--wait-timeout", "150", "api-ingress"]
_QUOTES = [
    "run",
    "--rm",
    "--no-deps",
    "-e",
    "DEEPNULL_FIXTURE_MODE=true",
    "worker",
    "deepnull",
    "fixtures",
    "ingest",
]
_ARCHIVE = [*_QUOTES[:-4], "migrate", "deepnull", "fixtures", "archive-demo"]
_DASHBOARD = [*_UP[:-1], "dashboard-ingress"]
_PROFILE = ["--profile", "dashboard"]


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("fixture-check-local-docker", []),
        ("fixture-up", [_UP, _QUOTES]),
        ("fixture-archive", [_UP, _QUOTES, _ARCHIVE]),
        ("fixture-dashboard-up", [_UP, _QUOTES, [*_PROFILE, *_DASHBOARD]]),
        ("fixture-down", [[*_PROFILE, "down", "--remove-orphans"]]),
    ],
)
def test_make_pins_context_and_exact_fixture_project(
    harness: Harness, target: str, expected: list[list[str]]
) -> None:
    result = harness.run(
        target,
        "COMPOSE=$(shell touch unexpected)",
        "FIXTURE=wrong",
        "UV=$(shell touch unexpected)",
        "RUN=$(shell touch unexpected)",
        make=True,
    )
    assert result.returncode == 0, result.stderr
    assert not (harness.root / "unexpected").exists()
    calls = harness.calls()
    assert len(calls) == 2 + len(expected)
    assert calls[0]["args"] == ["context", "show"]
    assert calls[1]["args"] == [
        "context",
        "inspect",
        "--format",
        "{{.Endpoints.docker.Host}}",
        "local-test.1",
    ]
    repo = str(harness.root.resolve())
    for call, tail in zip(calls[2:], expected, strict=True):
        assert call["args"] == [
            "--host",
            harness.env["FAKE_ENDPOINT"],
            "compose",
            "-p",
            "deepnull-fixture",
            "--project-directory",
            repo,
            "--env-file",
            f"{repo}/.env",
            "-f",
            f"{repo}/compose.yaml",
            *tail,
        ]
        assert call["env"] == [
            "deepnull_fixture",
            "test",
            "true",
            "18000",
            "18501",
            "",
            "1",
            "default",
            "false",
            None,
            None,
        ]


def test_evaluation_applies_only_the_explicit_override(harness: Harness) -> None:
    result = harness.run("fixture-evaluation-dashboard-up")
    assert result.returncode == 0, result.stderr
    pinned = ["-f", f"{harness.root.resolve()}/compose.fixture-evaluation.yaml", *_PROFILE]
    assert [call["args"][11:] for call in harness.calls()[2:]] == [
        [*pinned, "config", "--quiet"],
        [*pinned, *_UP],
        [*pinned, *_QUOTES],
        [*pinned, *_DASHBOARD],
    ]


@pytest.mark.parametrize(
    "var",
    [
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        "BUILDX_BUILDER",
        "BUILDX_CONFIG",
        "BUILDKIT_HOST",
        "COMPOSE_BAKE",
        "DOCKER_BUILDKIT",
        "COMPOSE_DOCKER_CLI_BUILD",
    ],
)
def test_ambient_docker_override_fails_before_invoking_cli(harness: Harness, var: str) -> None:
    harness.env[var] = ""
    result = harness.run("fixture-down")
    assert result.returncode == 2
    assert "local Unix Docker context" in result.stderr
    assert not harness.calls()


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("FAKE_ENDPOINT", "tcp://remote.example:2376"),
        ("FAKE_ENDPOINT", "ssh://remote.example"),
        ("FAKE_ENDPOINT", "unix://relative.sock"),
        ("FAKE_ENDPOINT", "unix:///definitely-missing.sock"),
        ("FAKE_ENDPOINT", "unix:///token-like path"),
        ("FAKE_CONTEXT", "--dummy"),
        ("FAKE_CONTEXT", "x" * 65),
        ("FAKE_SHOW_EXIT", "27"),
        ("FAKE_INSPECT_EXIT", "29"),
    ],
)
def test_untrusted_or_unavailable_context_fails_closed(
    harness: Harness, setting: str, value: str
) -> None:
    harness.env[setting] = value
    result = harness.run("fixture-archive")
    assert result.returncode == 2
    assert value not in result.stderr
    assert all(call["args"][0] == "context" for call in harness.calls())


def test_symlink_env_is_never_passed_to_compose(harness: Harness) -> None:
    (harness.root / ".env").unlink()
    (harness.root / ".env").symlink_to(harness.root / ".env.example")
    result = harness.run("fixture-dashboard-up")
    assert result.returncode == 2
    assert all(call["args"][0] == "context" for call in harness.calls())


def test_existing_dotenv_must_not_be_group_readable(harness: Harness) -> None:
    (harness.root / ".env").chmod(0o640)
    result = harness.run("fixture-dashboard-up")
    assert result.returncode == 2
    assert "owner-only private .env" in result.stderr
    assert all(call["args"][0] == "context" for call in harness.calls())


def test_existing_dotenv_must_not_be_hard_linked(harness: Harness) -> None:
    (harness.root / "other.env").hardlink_to(harness.root / ".env")
    result = harness.run("fixture-down")
    assert result.returncode == 2
    assert all(call["args"][0] == "context" for call in harness.calls())


def test_seeding_stops_after_failed_start(harness: Harness) -> None:
    harness.env["FAKE_FAIL_VERB"] = "up"
    result = harness.run("fixture-archive")
    assert result.returncode == 23
    assert [call["args"][11:] for call in harness.calls()[2:]] == [_UP]


def test_unknown_operation_rejected_before_docker(harness: Harness) -> None:
    result = harness.run("fixture-down", "--volumes")
    assert result.returncode == 2
    assert not harness.calls()
