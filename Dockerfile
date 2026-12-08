# Named production stages never contain test fixtures, development tools or Git history.
# Manifest-list digests verified against Docker Hub / GHCR. Refresh only after CI.
FROM ghcr.io/astral-sh/uv:0.13.9@sha256:d3b601f0c7b118bc1753febf7c41cc80981df678445e0254284eecf84db79a7d AS uv
FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS python-base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH="/opt/venv/bin:${PATH}" \
    PYTHONPATH=/app/src HOME=/tmp LANG=C.UTF-8 TZ=UTC
WORKDIR /app

FROM python-base AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy UV_NO_CACHE=1
COPY pyproject.toml uv.lock ./
# Only locked third-party wheels: no network-dependent project build backend.
RUN uv sync --locked --no-dev --no-install-project --no-build

RUN sha256sum uv.lock > /opt/checks-lock.sha256

FROM build AS dashboard-build
RUN uv sync --locked --no-dev --extra dashboard --no-install-project --no-build

FROM build AS check-build
RUN uv sync --locked --all-extras --group dev --no-install-project --no-build

FROM python-base AS app
RUN groupadd -g 10001 deepnull && useradd --no-log-init -u 10001 -g deepnull -M deepnull \
 && install -d -m 0750 -o 10001 -g 10001 /var/lib/deepnull/data /var/lib/deepnull/artifacts \
 && printf '%s\n' '#!/bin/sh' 'exec python -m deepnull.cli "$@"' > /usr/local/bin/deepnull \
 && chmod 0755 /usr/local/bin/deepnull
COPY configs/defaults.yaml /app/configs/defaults.yaml
COPY src/ /app/src/
USER 10001:10001

FROM app AS core
COPY --from=build /opt/venv /opt/venv
COPY alembic.ini /app/alembic.ini
COPY migrations/ /app/migrations/
CMD ["uvicorn", "--factory", "deepnull.api.main:app_from_env", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]

FROM app AS dashboard
COPY --from=dashboard-build /opt/venv /opt/venv
CMD ["streamlit", "run", "src/deepnull/dashboard/main.py", "--server.address=0.0.0.0", "--server.port=8501", "--server.headless=true", "--browser.gatherUsageStats=false"]

FROM core AS checks
COPY --from=check-build /opt/venv /opt/venv
COPY --from=build /opt/checks-lock.sha256 /opt/checks-lock.sha256
COPY tests/ /app/tests/
COPY pyproject.toml /app/pyproject.toml
COPY Makefile /app/Makefile
ENV COVERAGE_FILE=/tmp/.coverage HYPOTHESIS_STORAGE_DIRECTORY=/tmp/hypothesis
# Use identical pytest and critical-coverage commands to the host without installing make in prod.
# `checks` is never started by make up; DB schema is disposable.
CMD ["python", "-m", "pytest", "-o", "cache_dir=/tmp/pytest-cache", "--cov=deepnull", "--cov-branch", "--cov-report=term-missing:skip-covered", "--cov-fail-under=80"]

# Unqualified docker build produces the core image, not the test image.
FROM core AS runtime
