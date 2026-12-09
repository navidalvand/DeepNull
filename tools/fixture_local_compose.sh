#!/bin/sh
# One trusted, pinned Unix Docker endpoint per owner fixture operation.
set -eu
export LC_ALL=C

case "${1-}:$#" in
    fixture-up:1|fixture-dashboard-up:1|fixture-archive:1|fixture-down:1|\
    fixture-evaluation-dashboard-up:1|fixture-check-local-docker:1) operation=$1 ;;
    *) printf '%s\n' 'Unknown fixture operation.' >&2; exit 2 ;;
esac

local_only() {
    printf '%s\n' 'Fixture preview requires a local Unix Docker context without Docker or builder overrides.' >&2
    exit 2
}

[ -z "${DOCKER_HOST+x}" ] && [ -z "${DOCKER_CONTEXT+x}" ] || local_only
[ -z "${BUILDX_BUILDER+x}" ] && [ -z "${BUILDX_CONFIG+x}" ] && \
  [ -z "${BUILDKIT_HOST+x}" ] && [ -z "${COMPOSE_BAKE+x}" ] && \
  [ -z "${DOCKER_BUILDKIT+x}" ] && [ -z "${COMPOSE_DOCKER_CLI_BUILD+x}" ] || local_only
context=$(docker context show 2>/dev/null) || local_only
case "$context" in ''|[!a-zA-Z0-9]*|*[!a-zA-Z0-9_.-]*) local_only ;; esac
[ "${#context}" -le 64 ] || local_only
endpoint=$(docker context inspect --format '{{.Endpoints.docker.Host}}' "$context" 2>/dev/null) || local_only
case "$endpoint" in unix:///*) socket=${endpoint#unix://} ;; *) local_only ;; esac
case "$socket" in *[!a-zA-Z0-9_./-]*) local_only ;; esac
[ "${#socket}" -le 255 ] && [ -S "$socket" ] || local_only
[ "$operation" != fixture-check-local-docker ] || exit 0

env_required() {
    printf '%s\n' 'Fixture preview requires an owner-only private .env. Run make initialize-secrets to create it.' >&2
    exit 2
}
repo=$(pwd -P)
[ -f "$repo/.env" ] && [ ! -L "$repo/.env" ] || env_required
uid=$(id -u)
meta=$(stat -c '%u:%a:%h' -- "$repo/.env" 2>/dev/null) || env_required
case "$meta" in "$uid:600:1"|"$uid:400:1") ;; *) env_required ;; esac

# Use fixture credentials from the checked file, not unrelated shell credentials.
unset POSTGRES_PASSWORD DEEPNULL_MIGRATE_PASSWORD DEEPNULL_WORKER_PASSWORD DEEPNULL_API_PASSWORD \
  DEEPNULL_READ_TOKEN DEEPNULL_OPS_TOKEN DEEPNULL_CURSOR_KEY
fixture_compose() {
    PWD="$repo" DEEPNULL_DB_NAME=deepnull_fixture DEEPNULL_PROFILE=test DEEPNULL_FIXTURE_MODE=true \
      DEEPNULL_API_PORT=18000 DEEPNULL_DASHBOARD_PORT=18501 \
      DOCKER_BUILDKIT=1 BUILDX_BUILDER=default COMPOSE_BAKE=false COMPOSE_PROFILES= \
      docker --host "$endpoint" compose -p deepnull-fixture --project-directory "$repo" \
        --env-file "$repo/.env" -f "$repo/compose.yaml" "$@"
}

seed_quotes() {
    fixture_compose "$@" up --build --detach --wait --wait-timeout 150 api-ingress
    fixture_compose "$@" run --rm --no-deps -e DEEPNULL_FIXTURE_MODE=true worker deepnull fixtures ingest
}

case "$operation" in
    fixture-up) seed_quotes ;;
    fixture-archive)
        seed_quotes
        fixture_compose run --rm --no-deps -e DEEPNULL_FIXTURE_MODE=true migrate deepnull fixtures archive-demo
        ;;
    fixture-dashboard-up)
        seed_quotes
        fixture_compose --profile dashboard up --build --detach --wait --wait-timeout 150 dashboard-ingress
        ;;
    fixture-down)
        fixture_compose --profile dashboard down --remove-orphans
        ;;
    fixture-evaluation-dashboard-up)
        # Internal dispatch only. The Make target owns the report/path preflight.
        set -- -f "$repo/compose.fixture-evaluation.yaml" --profile dashboard
        fixture_compose "$@" config --quiet
        seed_quotes "$@"
        fixture_compose "$@" up --build --detach --wait --wait-timeout 150 dashboard-ingress
        ;;
esac
