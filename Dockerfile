# Named production stages never contain test fixtures, development tools or Git history.
# Manifest-list digests verified against Docker Hub / GHCR. Refresh only after CI.
FROM ghcr.io/astral-sh/uv:0.13.9@sha256:d3b601f0c7b118bc1753febf7c41cc80981df678445e0254284eecf84db79a7d AS uv
# The deploy path always starts as UID 70. Remove the unused root-to-user
# helper to eliminate its vulnerable Go dependencies, not suppress findings.
FROM postgres:16-alpine3.25@sha256:8b1bbf3ac5d470303d7527c747efb286ceda32b3eded14a0af0f5be860c1f8c6 AS database
USER 0:0
RUN test -x /usr/local/bin/gosu \
 && rm /usr/local/bin/gosu \
 && test "$(id -u postgres):$(id -g postgres)" = "70:70" \
 && test -r "$(pg_config --sharedir)/extension/btree_gist.control"
USER 70:70

FROM ubuntu:24.04@sha256:168a88cc61bdd95c8f871e3903d4e0a525e340c2b28a70dadd6d1503ecc7c391 AS python-base
# Noble's patched system CPython keeps wheel ABI compatibility with CPython 3.12.
# Pull current Ubuntu security fixes at build time; keep dpkg's full inventory for
# the unfiltered HIGH/CRITICAL scan. uv creates the venv without pip or ensurepip.
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get upgrade -y --no-install-recommends \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      ca-certificates libstdc++6 python3.12 tzdata \
 && ln -s /usr/bin/python3.12 /usr/local/bin/python \
 && python -c "import sqlite3, ssl, zlib, zoneinfo; zoneinfo.ZoneInfo('Asia/Tehran')" \
 && rm -rf /var/lib/apt/lists/*
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH="/opt/venv/bin:${PATH}" \
    PYTHONPATH=/app/src HOME=/tmp LANG=C.UTF-8 TZ=UTC
WORKDIR /app

FROM python-base AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy UV_NO_CACHE=1 UV_PYTHON=/usr/bin/python3.12
COPY pyproject.toml uv.lock ./
# Only locked third-party wheels: no network-dependent project build backend.
RUN uv sync --locked --no-dev --no-install-project --no-build

RUN sha256sum uv.lock > /opt/checks-lock.sha256

FROM build AS dashboard-build
RUN uv sync --locked --no-dev --extra dashboard --no-install-project --no-build
# Streamlit 1.68 has no document-language setting. Localize only its static HTML
# language tag for this Persian dashboard; fail closed if the pinned file drifts.
RUN python -c 'from hashlib import sha256; from pathlib import Path; import streamlit; p=Path(streamlit.__file__).parent / "static/index.html"; b=p.read_bytes(); a=b"<html lang=\"en\">"; assert sha256(b).hexdigest()=="a24c5ac3c92bb555ffaad7351918ad29a9553e10a6daa775534be98bb9b4345a" and b.count(a)==1; p.write_bytes(b.replace(a, b"<html lang=\"fa\">", 1))'

FROM build AS check-build
RUN uv sync --locked --all-extras --group dev --no-install-project --no-build

FROM python-base AS app
RUN groupadd -g 10001 deepnull && useradd --no-log-init -u 10001 -g deepnull -M deepnull \
 && install -d -m 0750 -o 10001 -g 10001 /var/lib/deepnull/data /var/lib/deepnull/artifacts \
 && printf '%s\n' '#!/bin/sh' 'exec python -m deepnull.cli "$@"' > /usr/local/bin/deepnull \
 && chmod 0755 /usr/local/bin/deepnull
COPY configs/ /app/configs/
COPY src/ /app/src/
USER 10001:10001

FROM app AS core
COPY --from=build /opt/venv /opt/venv
COPY alembic.ini /app/alembic.ini
COPY migrations/ /app/migrations/
RUN python -c "import fastapi, sqlalchemy; import psycopg.pq; assert psycopg.pq.__impl__ == 'binary'"
CMD ["uvicorn", "--factory", "deepnull.api.main:app_from_env", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]

FROM app AS dashboard
COPY --from=dashboard-build /opt/venv /opt/venv
RUN python -c "import pyarrow, streamlit"
CMD ["streamlit", "run", "src/deepnull/dashboard/main.py", "--server.address=0.0.0.0", "--server.port=8501", "--server.headless=true", "--browser.gatherUsageStats=false", "--client.toolbarMode=viewer", "--client.showErrorDetails=none", "--client.disableDataExport=true"]

FROM core AS checks
# Test offline receipt and source-package verification and fixture Makefile entry points.
# No OpenSSH client, server, make or Git is added to deployed profiles.
USER 0:0
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends openssh-client make git \
 && test -x /usr/bin/ssh-keygen && test -x /usr/bin/make && test -x /usr/bin/git \
 && rm -rf /var/lib/apt/lists/*
USER 10001:10001
COPY --from=check-build /opt/venv /opt/venv
COPY --from=build /opt/checks-lock.sha256 /opt/checks-lock.sha256
COPY tests/ /app/tests/
COPY tools/fixture_local_compose.sh /app/tools/fixture_local_compose.sh
COPY tools/load_read_api.py /app/tools/load_read_api.py
COPY tools/load_fixture_history_export.py /app/tools/load_fixture_history_export.py
COPY tools/release_source_manifest.py /app/tools/release_source_manifest.py
COPY tools/soak_fixture.py /app/tools/soak_fixture.py
COPY tools/audit_fixture_soak.py /app/tools/audit_fixture_soak.py
COPY tools/audit_xau_cfd_archive.py /app/tools/audit_xau_cfd_archive.py
COPY compose.yaml /app/compose.yaml
COPY pyproject.toml /app/pyproject.toml
COPY Makefile /app/Makefile
ENV COVERAGE_FILE=/tmp/.coverage HYPOTHESIS_STORAGE_DIRECTORY=/tmp/hypothesis
RUN python -c "from pathlib import Path; import catboost, polars, sklearn; import tools.audit_fixture_soak; assert Path('/app/compose.yaml').is_file()"
# Use identical pytest and critical-coverage commands to the host without installing make in prod.
# `checks` is never started by make up; DB schema is disposable.
CMD ["python", "-m", "pytest", "-o", "cache_dir=/tmp/pytest-cache", "--cov=src/deepnull", "--cov-branch", "--cov-report=term-missing:skip-covered", "--cov-fail-under=80"]

# Unqualified docker build produces the core image, not the test image.
FROM core AS runtime
