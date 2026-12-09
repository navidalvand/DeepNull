SHELL := /bin/sh
.DEFAULT_GOAL := help
COMPOSE ?= docker compose
UV ?= uv
# Evaluate user-selected runners only in the targets that actually use them.
RUN = $(UV) run --offline --no-sync
PG_IMAGE := deepnull-local-postgres:16-alpine3.25
FIXTURE = DEEPNULL_DB_NAME=deepnull_fixture DEEPNULL_PROFILE=test DEEPNULL_FIXTURE_MODE=true DEEPNULL_API_PORT=18000 DEEPNULL_DASHBOARD_PORT=18501 $(COMPOSE) -p deepnull-fixture
CRITICAL := deepnull/domain/observations.py deepnull/domain/forecast.py deepnull/clock.py deepnull/features/labels.py deepnull/policy/quality.py
PYTEST_FLAGS := -o cache_dir=/tmp/pytest-deepnull --cov=deepnull --cov-branch --cov-report=term-missing:skip-covered --cov-fail-under=80
# Enforce line coverage independently of pytest-cov's combined line/branch score.
COVERAGE_GATE := import json,sys; c=json.load(sys.stdin); s=c["totals"]; files=c["files"]; names=sys.argv[1:]; match=lambda n:[v["summary"] for k,v in files.items() if k.endswith(n)]; ok=lambda v,p:v["num_statements"]>0 and 100*v["covered_lines"]>=p*v["num_statements"]; bad=[n for n in names if len(match(n))!=1 or not ok(match(n)[0],90)]; print("Critical line coverage (90% each):", "FAIL "+", ".join(bad) if bad else "PASS"); sys.exit(bool(bad) or not ok(s,80))

.PHONY: help bootstrap bootstrap-db initialize-secrets check check-static check-tests check-local-db check-container-db secrets audit up migrate down fixture-up fixture-down dashboard-up fixture-dashboard-up fixture-evaluation-dashboard-up fixture-archive

help:
	@printf '%s\n' 'make bootstrap   Set up locked dependencies, local secrets and test image (requires uv, Python 3, Docker Engine 28+ with Compose v2).' \
	 'make check       Offline quality checks and real disposable PostgreSQL integration; no providers or model downloads.' \
	 'make audit       Online vulnerability advisory check of the lock, separate from offline make check.' \
	 'make up          Start localhost-only collect-only API and worker with migrations.' \
	 'make migrate     Apply forward migrations; never implicitly downgrade.' \
	 'make down        Stop services, preserving data volumes.' \
	 'make fixture-up  Start isolated test API at 127.0.0.1:18000 with labeled fixture rows.' \
	 'make fixture-dashboard-up  Add its isolated Persian dashboard at 127.0.0.1:18501.' \
	 'make fixture-evaluation-dashboard-up  Start the fixture dashboard with one verified, explicitly pinned synthetic report.' \
	 'make fixture-archive  Seed the optional, distinctly dated QA archive only in fixture mode.' \
	 'make dashboard-up  Add optional API-only dashboard at 127.0.0.1:8501.'

# Only generate credentials on first setup; do not overwrite or echo an existing .env.
initialize-secrets:
	@python3 -c 'import os,re,secrets,pathlib; p=pathlib.Path(".env"); t=pathlib.Path(".env.example").read_text(); t=re.sub(r"(?m)^(POSTGRES_PASSWORD|DEEPNULL_(?:MIGRATE_PASSWORD|WORKER_PASSWORD|API_PASSWORD|READ_TOKEN|OPS_TOKEN|CURSOR_KEY))=$$",lambda m:m[1]+"="+secrets.token_hex(32),t); f=None if p.exists() else os.fdopen(os.open(p,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),"w"); f and f.write(t); f and f.close()'

bootstrap: initialize-secrets
	$(UV) sync --locked --all-extras --group dev
	@if [ -z "$$DEEPNULL_TEST_DATABASE_URL" ]; then $(MAKE) bootstrap-db; fi

bootstrap-db: initialize-secrets
	$(COMPOSE) --profile checks config --quiet
	$(COMPOSE) --profile checks build db checks

secrets:
	@set -eu; found=$$(git ls-files -- '.env' '.env.*' '**/.env' '**/.env.*' '*.pem' '*.key' 'secrets/**' ':!.env.example' ':!**/.env.example'); \
	 test -z "$$found" || { echo 'Tracked sensitive file; inspect before proceeding.' >&2; exit 1; }; \
	 if git grep -IlE -e '-----BEGIN ([A-Z0-9 ]+ )?PRIVATE KEY-----|(AKIA|ASIA)[A-Z0-9]{16}|gh[pousr]_[A-Za-z0-9_]{36,}|github_pat_[A-Za-z0-9_]{60,}' -- .; then \
	   echo 'Potential credential; only filenames are displayed.' >&2; exit 1; else test $$? -eq 1; fi

check-static: secrets
	$(UV) lock --check --offline
	$(RUN) ruff format --check .
	$(RUN) ruff check .
	$(RUN) mypy

check: check-static check-tests

check-tests:
	@if [ -n "$$DEEPNULL_TEST_DATABASE_URL" ]; then $(MAKE) check-local-db; else $(MAKE) check-container-db; fi

# A disjoint, disposable DB is mandatory. The storage harness provides its own destructive-name guards.
check-local-db:
	@test -n "$$DEEPNULL_TEST_DATABASE_URL" || { echo 'Set DEEPNULL_TEST_DATABASE_URL to your disposable PostgreSQL 16 deepnull_test database.' >&2; exit 2; }
	$(RUN) python -m pytest $(PYTEST_FLAGS)
	@$(RUN) coverage json -q -o - | $(RUN) python -c '$(COVERAGE_GATE)' $(CRITICAL)

check-container-db:
	@set -eu; export COMPOSE_PROJECT_NAME=deepnull-ci-$$(python3 -c 'import secrets;print(secrets.token_hex(6))') DEEPNULL_DB_NAME=deepnull_test DEEPNULL_PROFILE=test; \
	 docker image inspect '$(PG_IMAGE)' deepnull-local-checks:0.1 >/dev/null || { echo 'Run make bootstrap-db first; offline checks never pull images.' >&2; exit 2; }; \
	 trap '$(COMPOSE) --profile checks down --volumes --remove-orphans >/dev/null' EXIT; \
	 $(COMPOSE) up --no-build --pull never --wait --wait-timeout 90 db; \
	 $(COMPOSE) run --rm --no-deps --pull never db-roles; \
	 $(COMPOSE) exec -T db createdb -U postgres -O deepnull_migrate deepnull_collectcheck_ci; \
	 $(COMPOSE) exec -T db psql -X -U postgres -d postgres -v ON_ERROR_STOP=1 -c "REVOKE ALL ON DATABASE deepnull_collectcheck_ci FROM PUBLIC" -c "GRANT CONNECT ON DATABASE deepnull_collectcheck_ci TO deepnull_worker, deepnull_api"; \
	 $(COMPOSE) --profile checks run --rm --no-deps --pull never checks sh -ec \
	   'cd /app; sha256sum --status -c /opt/checks-lock.sha256 || { echo "Lock changed; rebuild with make bootstrap-db" >&2; exit 2; }; python -m pytest $(PYTEST_FLAGS); coverage json -q -o /tmp/coverage.json; python -c "$$1" $(CRITICAL) < /tmp/coverage.json' sh '$(COVERAGE_GATE)'

# This target contacts advisory servers (never providers); no secrets or datasets are submitted.
audit:
	@set -eu; d=$$(mktemp -d); trap 'rm -rf "$$d"' EXIT; \
	 $(UV) export --offline --locked --all-extras --all-groups --no-emit-project -o "$$d/requirements.txt" >/dev/null; \
	 $(RUN) pip-audit --disable-pip --require-hashes --progress-spinner off -r "$$d/requirements.txt"

up: initialize-secrets
	DEEPNULL_FIXTURE_MODE=false $(COMPOSE) up --build --detach --wait --wait-timeout 150 db worker api-ingress

migrate: initialize-secrets
	$(COMPOSE) build db migrate
	$(COMPOSE) up --detach --wait --wait-timeout 90 db
	$(COMPOSE) run --rm --no-deps db-roles
	$(COMPOSE) run --rm --no-deps migrate

down:
	$(COMPOSE) --profile dashboard down --remove-orphans

fixture-up: initialize-secrets
	$(FIXTURE) up --build --detach --wait --wait-timeout 150 api-ingress
	$(FIXTURE) run --rm --no-deps -e DEEPNULL_FIXTURE_MODE=true worker deepnull fixtures ingest

fixture-down:
	$(FIXTURE) --profile dashboard down --remove-orphans

fixture-dashboard-up: fixture-up
	$(FIXTURE) --profile dashboard up --build --detach --wait --wait-timeout 150 dashboard-ingress

# Scope the inline preflight to this recipe only. No path, timestamp, or hash
# from the environment is interpolated into shell code or a bind source.
override define FIXTURE_EVAL_PREFLIGHT
import os
import re
import stat
from contextlib import ExitStack
from datetime import UTC, datetime

from deepnull.api.fixture_eval_port import fixture_evaluation_port

def identity(s):
    return (
        s.st_dev, s.st_ino, s.st_uid, s.st_mode, s.st_nlink,
        s.st_size, s.st_mtime_ns, s.st_ctime_ns,
    )

try:
    digest = os.environ.get("DEEPNULL_FIXTURE_EVALUATION_SHA256", "")
    finished = os.environ.get("DEEPNULL_FIXTURE_EVALUATION_COMPLETED_AT", "")
    clock = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z"
    if not re.fullmatch(r"[a-f0-9]{64}", digest) or not re.fullmatch(clock, finished):
        raise ValueError
    completed = datetime.fromisoformat(finished)
    if completed > datetime.now(UTC):
        raise ValueError
    uid = os.geteuid()
    directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    checkout = os.getcwd().split("/")[1:]
    if not 1 <= len(checkout) <= 64:
        raise ValueError
    with ExitStack() as stack:
        parent = os.open("/", directory)
        stack.callback(os.close, parent)
        for i, component in enumerate(checkout + ["artifacts", "fixture-evaluation"]):
            parent = os.open(component, directory, dir_fd=parent)
            stack.callback(os.close, parent)
            entry = os.fstat(parent)
            if entry.st_uid not in (0, uid) or entry.st_mode & 0o022:
                raise ValueError
            if i >= len(checkout) and (entry.st_uid != uid or stat.S_IMODE(entry.st_mode) != 0o700):
                raise ValueError
        leaf = "report.json"
        limit = 1_048_576
        file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(leaf, file_flags, dir_fd=parent), "rb") as report:
            before = os.fstat(report.fileno())
            if (
                not stat.S_ISREG(before.st_mode) or before.st_uid != uid or before.st_nlink != 1
                or stat.S_IMODE(before.st_mode) != 0o444 or not 1 <= before.st_size <= limit
            ):
                raise ValueError
            data = report.read(limit + 1)
            linked = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
            if (
                len(data) != before.st_size or identity(before) != identity(os.fstat(report.fileno()))
                or identity(before) != identity(linked)
            ):
                raise ValueError
    fixture_evaluation_port(data, expected_sha256=digest, completed_at=completed)
except (OSError, ValueError):
    raise SystemExit("Fixture evaluation refused: verify the locked QA report, private path, SHA-256 and UTC completion time.") from None
endef

# The protected target cannot use or expand caller-selected runner variables,
# even if Make would otherwise export them. Ordinary targets keep their overrides.
fixture-evaluation-dashboard-up: private override SHELL := /bin/sh
fixture-evaluation-dashboard-up: private override .SHELLFLAGS := -ec
fixture-evaluation-dashboard-up: private override COMPOSE :=
fixture-evaluation-dashboard-up: private override FIXTURE :=
fixture-evaluation-dashboard-up: private override FIXTURE_EVAL :=
fixture-evaluation-dashboard-up: private override UV :=
fixture-evaluation-dashboard-up: private override RUN :=
fixture-evaluation-dashboard-up: private override export _DEEPNULL_FIXTURE_EVAL_PREFLIGHT := $(FIXTURE_EVAL_PREFLIGHT)
fixture-evaluation-dashboard-up:
	@uv run --offline --no-sync python -I -c "$$_DEEPNULL_FIXTURE_EVAL_PREFLIGHT"
	@set -eu; export LC_ALL=C; \
	 local_only() { printf '%s\n' 'Fixture evaluation requires a local Unix Docker context with no DOCKER_HOST or DOCKER_CONTEXT override.' >&2; exit 2; }; \
	 [ -z "$${DOCKER_HOST+x}" ] && [ -z "$${DOCKER_CONTEXT+x}" ] || local_only; \
	 context=$$(docker context show 2>/dev/null) || local_only; \
	 case "$$context" in ''|[!a-zA-Z0-9]*|*[!a-zA-Z0-9_.-]*) local_only ;; esac; \
	 [ "$${#context}" -le 64 ] || local_only; \
	 endpoint=$$(docker context inspect --format '{{.Endpoints.docker.Host}}' "$$context" 2>/dev/null) || local_only; \
	 case "$$endpoint" in unix:///*) socket=$${endpoint#unix://} ;; *) local_only ;; esac; \
	 case "$$socket" in *[!a-zA-Z0-9_./-]*) local_only ;; esac; \
	 [ "$${#socket}" -le 255 ] && [ -S "$$socket" ] || local_only; \
	 repo=$$(pwd -P); \
	 [ -f "$$repo/.env" ] && [ ! -L "$$repo/.env" ] || { printf '%s\n' 'Run make bootstrap to create the private .env first.' >&2; exit 2; }; \
	 fixture_compose() { \
	   PWD="$$repo" DEEPNULL_DB_NAME=deepnull_fixture DEEPNULL_PROFILE=test DEEPNULL_FIXTURE_MODE=true \
	     DEEPNULL_API_PORT=18000 DEEPNULL_DASHBOARD_PORT=18501 \
	     docker --context "$$context" compose -p deepnull-fixture --project-directory "$$repo" \
	       --env-file "$$repo/.env" -f "$$repo/compose.yaml" -f "$$repo/compose.fixture-evaluation.yaml" \
	       --profile dashboard "$$@"; \
	 }; \
	 fixture_compose config --quiet; \
	 fixture_compose up --build --detach --wait --wait-timeout 150 api-ingress; \
	 fixture_compose run --rm --no-deps -e DEEPNULL_FIXTURE_MODE=true worker deepnull fixtures ingest; \
	 fixture_compose up --build --detach --wait --wait-timeout 150 dashboard-ingress

fixture-archive: fixture-up
	$(FIXTURE) run --rm --no-deps -e DEEPNULL_FIXTURE_MODE=true migrate deepnull fixtures archive-demo

dashboard-up: up
	DEEPNULL_FIXTURE_MODE=false $(COMPOSE) --profile dashboard up --build --detach --wait --wait-timeout 150 dashboard-ingress
