# Direct dependencies, P01

Python 3.12.16 installed and imported the locked set. `uv.lock` pins the transitive graph. Runtime images omit development tools and load ML and dashboard packages only when needed. The license names below are from installed distribution metadata, not a complete redistribution clearance or SBOM.

| Component | Why present | Reported license |
|---|---|---|
| FastAPI / Pydantic / Uvicorn | private, typed HTTP service and ASGI runner | MIT / MIT / BSD-3-Clause |
| SQLAlchemy / psycopg / Alembic | bound PostgreSQL queries, native driver and migration authority | MIT / LGPL-3.0-only / MIT |
| HTTPX | bounded HTTP client for CLI/dashboard and future approved adapters | BSD-3-Clause |
| PyYAML / jdatetime | validated config syntax and tested Persian calendar conversion | MIT / PSF-2.0 |
| Streamlit (optional dashboard) | private Persian UI without direct database access | Apache-2.0 |
| Polars / CatBoost / scikit-learn (offline `ml` extra) | immutable data transforms, CPU candidate, transparent controls | MIT / Apache-2.0 / BSD-3-Clause |

Ruff, mypy, pytest, Hypothesis, pytest-cov and pip-audit are separate development tools. Review the transitive image and bundled binary licenses (including psycopg binary components), upstream data licenses and model checkpoints before packaging an externally distributed release. No market data/model licensing is inferred from this dependency inventory.
