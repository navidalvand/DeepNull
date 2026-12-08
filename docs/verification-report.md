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

## Integrated P01 · 54164fb (Linux x86_64, CPython 3.12.16, signed Debian PostgreSQL 17.12)

- `ruff format --check src tests migrations`, `ruff check src tests migrations`, and `uv run --locked --no-sync mypy`: exit 0.
- Started a private-loopback disposable PostgreSQL cluster; distinct generated migrator, worker and reader credentials; created separate disposable fixture and authentic databases. With those environment URLs set, `.venv/bin/pytest -q --cov=deepnull --cov-branch --cov-report=term-missing:skip-covered` returned exit 0: **108 passed, zero skipped**. One upstream Starlette/httpx TestClient deprecation warning remains. Coverage: 806/887 statements (**90.9% line**), 166/200 branches (**83% branch**), **89% combined**. Clock, observations and forecast domain modules had all measured lines and branches covered. Dashboard was exercised via AppTest but its dynamically executed script was not credited by aggregate coverage.
- Real fixture CLI retry inserted no duplicates; rollback fault injection, point-in-time revision precedence, decimal round trips, unauthorized role refusal and reverse fixture-mode refusal passed. Separate authentic database over an actual Uvicorn local TCP process: health live/ready 200, anonymous market access 401, authenticated authentic profile showed no prices from unadmitted sources and no forecast.
- Adjacent integrated test stdout SHA-256: `306e277fb26be27bf83f32a5035ea3fd09bf563e560cae353d0c198ae8e49f86`. Lockfile SHA-256: `cc2d7e8614dc66a04f482ea84d6a30f70b962bcb25df0f7bc0a90577ab137b0a`. Source specs are pinned by their Git blobs, V3 SHA-256 `e5a47f97a1ffe26cf4dea2806c4ab65055a896949338ca84276ca86918c12d19`, V2 SHA-256 `0aeebeafdb9931205c2796eb144a52b36fa36f011187103e6a27e6bcf032448a`.
- This verification is Compose-independent. PostgreSQL 16 target-image deployment and GitHub Actions must still be verified before closing G1.

## Clean remote checkout · d223704

- Fresh authenticated clone of `dev`, `uv sync --offline --locked --all-extras --group dev`, and `make check` with a disposable local PostgreSQL 17 cluster: exit 0. 108 passed, 89.42% combined coverage; critical line gates passed. Actual local TCP authentic API smoke passed. No uncommitted changes remained in the checkout.
- DevOps parallel verification: PostgreSQL 16.16 from the pinned upstream image, native ephemeral process with separate role credentials, `make check-local-db`: exit 0, 108 passed, all covered boundaries. Bootstrapping twice, least privilege and unauthorized role reuse protections passed. This was not a Docker engine launch.
- `make audit` on locked dependencies: exit 0, no known vulnerabilities reported. Official Gitleaks redacted all-history scan: exit 0, no leaks reported before the added release commits. Read-only Compose v2.39.4 config parse, loopback-only exposure assertions and actionlint passed. The [first CI run](https://github.com/navidalvand/DeepNull/actions/runs/48165509228) passed checkout and secret scan; later steps must be verified for the final candidate commit.

## Hosted Docker integration · f36266b

[GitHub Actions 48165779302](https://github.com/navidalvand/DeepNull/actions/runs/48165779302) passed the secret-history scan, fresh locked bootstrap, lint/type checks, PostgreSQL 16 tests and coverage, authentic and separate fixture Docker deployment, and locked dependency audit. The final image scanner failed before scanning: the capability-dropped scanner could not read the runner-owned 0600 archive. Remediated by keeping the archive private and running Trivy under the archive owner's non-root UID with a read-only mount and isolated temporary cache. Scanner severity and exit gate unchanged. Re-run required before G1 closes.

## Image remediation and independent source tooling

[GitHub Actions 48166740326](https://github.com/navidalvand/DeepNull/actions/runs/48166740326) successfully scanned the private image archive; it rejected the Bookworm base image on inherited HIGH/CRITICAL OS findings. No exclusion, allowlist, or exit-gate relaxation was added. Separate checks against stock Trixie and Alpine found no critical but 54 and 23 high findings respectively before OS updates; Alpine also conflicts with required glibc wheels. The chosen candidate is a minimal, digest-pinned Ubuntu Noble base with signed security-pocket Python 3.12 and runtime packages. Independent local Trivy 0.77 (advisory DB 2026-12-08 19:09 UTC) reported 0 high/critical over the verified installed closure (105 OS / 26 Python packages, exit 0), and actual Noble core/ML/dashboard import smokes ran as non-root. Reverify the built image and Docker behavior in hosted CI; G1 remains blocked until that passes.

DN-005 independent source-policy CLI: `ruff check`, strict `mypy`, and `pytest -q tests/unit/test_source_registry.py tests/unit/test_cli.py`: exit 0, 18 passed at 013e988. `deepnull sources probe --source pricedb --config configs/defaults.yaml` and `deepnull data audit` emitted schema-versioned evidence/rights with zero network traffic. Neither approves a provider. Authentic 1-hour data readiness remains blocked.

## P02 independently verified checkpoint · ecc1185

- `make check` exit 0 on CPython 3.12.16 and signed Debian PostgreSQL 17.12. **191 passed, zero skipped; 88.76% combined coverage; all critical 90% line gates passed.** Independent authentic Uvicorn local TCP smoke passed; 401 anonymous, empty authentic prices, and no active forecast. Test stdout SHA-256 `93a496121dcd2435e6e22ae165d06c9b4a1d8e7da5762893f15ded4a677090ad`.
- Archive parsers had 41 tests and 100% measured parser coverage in isolation. Metadata-only local backfill preflight validates a supplied file and exact digest without DB or provider calls, and leaves historical availability UNKNOWN. Scoped SQL triggers serialize rights revocation with in-flight writes, reject direct unentitled worker writes, and reject claimed known availability; fixture mode remains separate. These checks do not certify a usable market dataset.
- Explicit direct-network public CLI probe returned exit 2 with no receipt in this cloud environment. A separate bounded, permitted Standard Bullion GET succeeded during research and is documented in [data catalog](data-catalog.md). Do not report the failed CLI network path as passed or use it to start unattended capture.
- Multiple verified local scan methods cover all four candidate runtime images: Noble core and dashboard (zero HIGH/CRITICAL), Alpine PG16 derivative (real removal of unused gosu privilege helper, zero HIGH/CRITICAL), and the pinned relay (zero HIGH/CRITICAL). The new PostgreSQL image uses a separate volume; older volumes were not deleted or reused. This is separate from the [hosted image/build gate](https://github.com/navidalvand/DeepNull/actions/runs/48168085403), which must pass on its exact commit before promotion. Old Bookworm findings were not suppressed.

Read-only parser proof on authentic data: one bounded, private-research PriceDB 18K JSON retrieval matched the previously recorded SHA-256. `deepnull data backfill --source pricedb --input <temporary-source-file> --expected-sha256 <pinned-sha> --from 2023-08-15` returned exit 0: 7,415 input, 721 calendar-marker exclusions, 6,694 retained, zero duplicates/conflicts; 2023-12-11T16:29:50Z through 2026-12-08T16:29:55Z. This is a dry run with UNKNOWN availability, no forecast eligibility, no database writes, and no archived or published raw records.

[G1 hosted CI](https://github.com/navidalvand/DeepNull/actions/runs/48168085403) completed successfully on `3ec87ec`. The real PostgreSQL 16 quality/coverage gate, separate authentic/fixture Docker smoke, locked dependency audit, and HIGH/CRITICAL scans of all four deployed images passed. The hardened checkpoint is now moving through its own dev CI; do not promote the earlier commit that predates the probe privacy and admission fixes.

P02 apply checkpoint `e892133`: `make check` exit 0, 193 tests passed, zero skipped, 88.78% combined coverage. The exact CLI resumed at row 500 after an intentional synthetic interruption, stored the one outstanding record under separate admitted worker credentials, then replayed idempotently without writing a third page. Rows are UNKNOWN-availability and remain ineligible for training. Unapproved sources were refused before opening the input archive.

P03 feature builder `6667bd6`: strict mypy/Ruff and five focused tests passed, including Hypothesis future mutation, wrong-origin/UNKNOWN exclusion, explicit gaps, same-session returns and a separately computed economic reference. No feature or accuracy claim from real market data. A full P03 release check still needs the calendar, label and artifact integration.
