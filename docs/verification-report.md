# Verification report

Evidence below is scoped to the listed checks, not a release claim. Date: December 8, 2026 UTC.

| Evidence | Actual command / environment | Exit | Result |
|---|---|---:|---|
| Locked dependency selection | `uv lock --python 3.12`; `uv sync --locked --extra dashboard --extra ml`; CPython 3.12.16 | 0 | 103 lock entries, 102 installs including project; core/Streamlit/CPU ML module import smoke passed |
| Core checks through Dashboard regression fix | `uv run --locked --no-sync ruff format`; `ruff check src/deepnull tests`; `pytest -q tests/unit tests/property` on 609b033 | 0 | 30 passed; production fixture refusal, money/time, provenance and URL failures covered |
| Domain branch only | `ruff format --check src tests`; `ruff check src tests`; strict mypy; coverage with branch data | 0 | 11 tests passed, including Hypothesis; 100% within the owned domain files, not project-wide |
| Initial API branch only | `pytest -q --cov=deepnull.api --cov-branch tests/contract` on fc0e7a7; local TCP uvicorn smoke | 0 | 44 tests, 98% API scope; live, unready, anonymous rejection, and authorized OpenAPI |
| Local dependency audit | `pip-audit --local --format json --output ...` using advisory service | 0 | 102 dependencies checked; 0 reported vulnerabilities at execution time |
| Early remote | `git ls-remote --heads origin`; GitHub repository metadata | 0 | Private, default branch main, dev verified. CI not yet verified. |

No claims about full-project test coverage, Docker smoke, security audit sign-off, deployment latency, predictive performance or release gates until integrated evidence is attached.
