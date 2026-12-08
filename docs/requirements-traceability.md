# Requirements traceability

Every row points to normative acceptance, execution ticket(s), and the verification contract. Partial implementation and scope limits are listed below. A passing fixture is not authentic release evidence.

| ID | Priority | Capability | Acceptance (V3) | Tickets | Tests | Implementation/evidence |
|---|---|---|---|---|---|---|
| F01 | P0 | Current gold benchmark, FX, XAU, optional USDT | display source, exact unit, quote timestamp, age and missing state; switch IRR/TMN without changing raw data | 030,031,032 | T32–T36/T41–T44 | Pending |
| F02 | P0 | 60m probability forecast | UP/FLAT/DOWN calibrated probabilities, sum=1, origin, issue, target, status, model; stale or invalid cannot appear as active | 014,026,027,030,031,032 | T20–T28/T41–T44 | Fixture core/quantitative contracts in DN-014/026/027; no authenticated forecast worker or approved model |
| F03 | P0 | Abstention and quality | machine reason codes + Persian text; FLAT distinct; invalid probabilities null; no fake fallback | 027,030,031,032 | T24–T28 | Pure T24–T28 quality policy and adversarial regression tests; runtime transaction, Persian mapping and UI pending |
| F04 | P0 | Market chart | actual points/valid candles, gaps and closures visible, optional validated interval distinct from observed; no fake OHLC | 010,031,032 | T05–T09/T41–T44 | DN-010 private calendar/bar constraints and DN-011 causal points; observed-series API, chart and authentic evidence pending |
| F05 | P0 | News feed | original links, title, source, publish/first-seen times, language, cluster and relevance; missing feed shown explicitly | 017–019,031,032 | T37–T44 | DN-017/018 bounded offline feed parser, no admitted polling, persistence or dashboard |
| F06 | P0 | Evidence/context | show relevant market changes, premium, news and feature attribution if computed; distinguish association from causal claim | 011,019,032 | T05–T09/T41–T44 | DN-011 causal market snapshots and DN-019 time-aware news features; displayed evidence pending |
| F07 | P0 | Historical forecasts and results | immutable forecast, target quote, resolution state and actual direction; filter by date/status and model; pending not treated as failure/success | 030,031,033 | T29–T36 | Pending |
| F08 | P0 | Model evaluation dashboard | counts, benchmark, log loss/Brier, class recall, reliability, coverage, periods, method; report only actual completed experiments | 015,026,028,031,032 | T20–T23/T54 | DN-015 synthetic-only metrics and E00–E02 cohort; no serving reports or authentic benchmark |
| F09 | P0 | Source health | last success, observed timestamp, lag, quota status, error category and degradation; no raw credential/error secrets | 005,008,030,031 | T10–T13/T45–T49 | DN-005 read-only source audit and documented restrictions; trusted runtime telemetry missing |
| F10 | P0 | Historical import + live collection | CLI backfill/resume, manifest/hash and audit; idempotent restart; real provider rights verified | 005–012 | T10–T19/T53 | DN-005–012 source preflight, rights, resumable import, causal fixture, real PostgreSQL; authentic capture blocked |
| F11 | P0 | Offline training/benchmark/replay | reproduce by dataset/split/code/config hashes; no training on HTTP request or future data | 012–016,028 | T05–T09/T20–T23/T54 | DN-012–016 fixture-verified Parquet/core CLI and sealed holdout boundaries; authentic/replay blocked |
| F12 | P0 | Model registry/activation | immutable bundle, independent review, atomic pointer, documented rollback; shadow before publishing | 016,029 | T14–T19/T24–T28 | DN-014 native CatBoost bytes and DN-027 fence logic; whole-bundle atomic registry not ready |
| F13 | P0 | Admin/operator controls | authenticated health/read-only view, separate CLI for controlled pause/rollback/source flags; audit all mutations | 029,030,034 | T32–T36/T45–T49 | Pending |
| F14 | P0 | Security and privacy | read API private by default, TLS remote, protected secrets, quotas, safe crawler, no unrestricted URL fetch | 001,003,018,034,035 | T32–T40/T45–T52 | P01 private roles/localhost, hardened CI, bounded parsers and signed cursor helper; full security review open |
| F15 | P0 | Localized UI | Persian RTL, mobile usable, readable LTR identifiers, UTC storage/Tehran display, keyboard access and contrast | 032 | T41–T44 | Pending |
| F16 | P0 | Export evidence | bounded CSV/JSON forecast+outcome report only where data rights permit; includes status/time/unit/version; no unrestricted raw feed export | 033,034 | T32–T36 | Pending |
| F17 | P0 | Jev optional news experiment | adapter behind disabled flag; schema validation, caching, budget, no blocking on remote; compare rules vs Jev | 020–022 | T37–T40 | DN-020–021 vendor read-only research and offline schema/zero cap; transport/E04 not active |
| F18 | P0 | Optional foundation-model experiment | Chronos-2 first, Kronos if valid input; adapter only activated after admission, no mandatory dependency | 023–025 | T20–T23/T50–T52 | DN-023–024 publisher pointer/license evidence; no locally verified checkpoints, active dependency or benchmark |
| F19 | P1 | Opt-in notifications | user-defined eligible accepted-signal change or source degradation; dedup, cooldown, timestamp/expiry, mute/unsubscribe; no order instructions | out of P0 scope | not scheduled | Pending |
| F20 | P1 | Accounts/preferences | limited necessary data, session lifecycle, unit/time preference, deletion/retention policy; identity provider decision ADR | out of P0 scope | not scheduled | Pending |
| F21 | P1 | Advanced Next.js client | only if Streamlit fails measurable UX requirements; API unchanged, typed client, same P0 tests | out of P0 scope | not scheduled | Pending |
| F22 | P2 | Commercial API/plan | legal data rights, API keys, quota, metering, billing and support contract; approval needed | out of P0 scope | not scheduled | Pending |
| F23 | P2 | Other horizons/assets, research scenarios | new target/cadence dataset, independent validation and approval, never mix metrics | out of P0 scope | not scheduled | Pending |
| NFR01 | P0 | issuance | p95 <30s from eligible cutoff; hard cutoff deadline configured; separately report missed slots and input lag | See ledger | replay + prospective worker timing, no excluding failed jobs silently | Pending |
| NFR02 | P0 | API latency | p95 <250ms read latest/detail under 10 concurrent clients, 5 req/s aggregate for 10 min, warmed data, same host/network noted; history/export measured separately | See ledger | repeatable load script, error <1% excluding intentional 4xx | Pending |
| NFR03 | P0 | memory | whole service peak <6.5GB on 8GB host during normal collection/read/forecast; training separate and bounded | See ledger | 24h soak RSS/cgroup metrics, no OOM | Pending |
| NFR04 | P0 | availability | ≥99% eligible-session read-service availability initial internal target; market data quality separate | See ledger | synthetic checks over actual sessions, downtime denominator | Pending |
| NFR05 | P0 | freshness | core source within validated configured age; ≥95% eligible slots fresh goal | See ledger | source audit and prospective report | Pending |
| NFR06 | P0 | storage | alert at 70%, critical at 85%; stop optional backfill before disk exhaustion, preserve ledger | See ledger | capacity simulation and retention/restore | Pending |
| NFR07 | P0 | recovery | RPO ≤24h, RTO ≤2h initial target; owner decides stricter needs | See ledger | timed backup restore and replay reconciliation | Pending |
| NFR08 | P0 | data integrity | 0 known leakage, unit ambiguity, duplicate published slots or synthetic target in real dataset | See ledger | critical property/integration tests | Temporal and fixture split regression tests pass, actual admission/online replay still blocked |
| NFR09 | P0 | cost | $0 mandatory paid external API; explicit monthly cap for optional model/search | See ledger | configuration/budget tests and actual cost ledger | Current required runtime has no paid API; Jev disabled/zero cap, separate evidence needed before any paid experiment |
| NFR10 | P0 | UI | responsive at 360/768/1280px, primary information accessible; first view target <2s on local warm deployment | See ledger | browser test with measured network/CPU, keyboard/contrast | Pending |

## Cross-cutting normative sections

- V3 §§3,5–7: canonical money/time, causal data, relational constraints and evaluation → DN-002, DN-005–016, DN-026–029; T01–T31, T53–T55.
- V3 §§8–12: untrusted news, API/UX and security → DN-017–022, DN-030–035; T24–T49.
- V3 §§13–17: release budgets, ops and evidence → DN-001, DN-035–038; T45–T55.
- V3 §§1–2: publication gates, research mode, business and pilot acceptance → DN-028–038; no owner approval or pilot evidence yet.


## Gate evidence matrix

A slice can demonstrate an invariant without closing an entire verification contract. P01 does not certify training, production forecasts, provider responses, or operational SLAs.

| Verification contracts | P01 evidence location | Remaining verification |
|---|---|---|
| T01–T04 | `tests/unit/test_domain_contracts.py`, `tests/property/test_domain_invariants.py` | Re-check integrated release artifacts after future schema changes |
| T05–T09 | `tests/property/test_domain_invariants.py` proves future observation mutation/revision behavior in the foundation | Causal feature/news joins, target windows, offline/online parity and split tests P03–P05 |
| T10–T13 | None yet (external providers disabled) | Source contract/security, bounded transport and adapter failures |
| T14–T19 | `tests/integration/test_storage_postgres.py` and `tests/e2e/test_fixture_vertical.py` verify real PG migration, immutable observation ledger, idempotency, rollback, access and profile segregation | Verify scheduler fencing, full slot/registry CAS and later migrations |
| T20–T31 | Probability/threshold boundary only in `tests/unit/test_domain_contracts.py` | ML, calibration, evaluation, abstention, resolver, and replay tests |
| T32–T36 | `tests/contract/test_api_*`, real fixture end-to-end | Extended filters and signed pagination, exports, shadow/replay access |
| T37–T40 | No authenticated or paid news providers active | Safe fetch, provenance, Jev schema/caps/circuit break, and temporal news parity |
| T41–T44 | `tests/unit/test_dashboard.py` verifies fixture labeling on partial API failure | Full UX view matrix, accessibility, responsive browser evidence |
| T45–T49 | `tests/e2e/test_fixture_vertical.py` tests fixture CLI → real PG → read API; repeat ingest and wrong role/profile fail | Real provider/forecast/outcome path, restart/outage/rollback and backup restore |
| T50–T52 | Not measured | Load, soak, worker resource and SLO evidence |
| T53–T55 | [Source catalog](data-catalog.md) contains genuine bounded research; not a data-readiness pass | Source admission and reproducible aligned labels, locked holdout and prospective evidence |
