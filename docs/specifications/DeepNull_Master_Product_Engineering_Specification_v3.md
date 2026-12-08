# DeepNull — Master Product & Engineering Specification

**Version:** 3.0 • **Date:** 2026-12-09 • **Status:** normative implementation proposal; no code, data coverage, accuracy or SLA certified  
**Audience:** Product Owner, Lead Engineer, Data/ML Engineer, Frontend/Backend Engineer, QA, DevOps and autonomous coding agents  
**Primary product:** Iranian 18K gold probabilistic intelligence • **Horizon:** 60 elapsed minutes • **Execution:** research/paper only  
**Architecture:** CPU-first modular monolith, Python + PostgreSQL + Parquet, FastAPI + Streamlit, optional Jev and foundation models.

> این سند مرجع واحد توسعه DeepNull است؛ نیازمندی محصول (PRD)، طراحی فنی (TDD)، طراحی داده، قرارداد API، UX، استاندارد کیفیت و برنامه اجرایی را یکپارچه می‌کند. نسخه ۲ و دو رودمپ اولیه منابع تصمیمات هستند؛ در اختلاف‌ها این سند، پس از تأیید مالک محصول، اولویت دارد. حذف JEPA قطعی است. Jev محصول TypeSafe است و هیچ ارتباطی با JEPA ندارد. این سند به معنای تکمیل پیاده‌سازی یا اثبات قدرت پیش‌بینی نیست.

## فهرست

1. [Vision, business and scope](#1-product-vision--business)
2. [Requirements and user flows](#2-product-requirements)
3. [Forecast domain contract](#3-domain--forecast-contract)
4. [Architecture and repository](#4-system-architecture)
5. [Data acquisition and processing](#5-data-platform)
6. [Database and storage](#6-database--storage-design)
7. [ML and evaluation](#7-machine-learning--evaluation)
8. [News intelligence and Jev](#8-news-intelligence--jev)
9. [Worker and backend](#9-backend--orchestration)
10. [API contracts](#10-http-api-contract)
11. [Frontend and UX](#11-frontend--ux)
12. [Security and compliance](#12-security--privacy--compliance)
13. [NFR and performance](#13-performance--reliability)
14. [Engineering standards and tests](#14-engineering-rules--verification)
15. [Operations and deployment](#15-deployment--operations)
16. [Ten-phase development](#16-implementation-roadmap)
17. [Release, risks and handoff](#17-release--handoff)

## 1. Product vision & business

### 1.1 Problem and value proposition

کاربر ایرانی برای تحلیل طلای داخلی باید هم‌زمان دلار آزاد، اونس جهانی، تتر، اختلاف قیمت داخلی با قیمت مرجع، خبر سیاسی و سیاست پولی را بررسی کند. منابع پراکنده، واحدهای ناسازگار، تأخیر و سیگنال‌های غیرقابل‌سنجش اعتماد را کاهش می‌دهند. DeepNull این اطلاعات را با منشأ و زمان روشن به یک نمای قابل ممیزی تبدیل می‌کند و جهت احتمالی قیمت در ۶۰ دقیقه آینده را نشان می‌دهد. ارزش محصول: کاهش زمان تحلیل، شناخت عدم قطعیت، امکان مقایسه پیش‌بینی‌ها با نتایج واقعی و شفافیت در عدم صدور سیگنال. مزیت رقابتی فرضی است و باید با آزمون کاربری و شواهد مدل اثبات شود.

### 1.2 Personas and jobs-to-be-done

| Persona | Job | Success evidence | Scope |
|---|---|---|---|
| معامله‌گر خرد/تحلیلگر فعال | در چند ثانیه جهت احتمالی و عوامل مرتبط را ببیند | فهم درست احتمال، زمان اعتبار و ریسک | MVP |
| طلافروش/بنکدار | تغییرات دلار و طلا و اختلال داده را پایش کند | مشاهده قیمت واقعی، freshness و هشدار | MVP، هشدار P1 |
| تحلیلگر داده | کیفیت سیگنال را روی دوره گذشته بررسی کند | تاریخچه غیرقابل‌ویرایش، metrics و export | MVP |
| مالک محصول/اپراتور | سلامت داده، هزینه، مدل و وضعیت انتشار را مدیریت کند | تشخیص سریع خطا، rollback و audit | MVP |
| پلتفرم مالی | API معتبر، با قرارداد پایدار دریافت کند | پوشش، SLA و حقوق داده مشخص | P2 |

### 1.3 Business strategy (hypotheses, not validated)

- عرضه اولیه private research برای مالک و گروه کوچک آزمایشی؛ هدف اول اثبات ارزش و اعتماد، نه جذب انبوه یا درآمد.
- MVP بدون پرداخت و وابستگی اجباری پولی. بعد از تأیید کیفیت: Free (نمای پایه، تاریخچه محدود در صورت مجوز)، Pro (هشدار، تحلیل و export گسترده)، B2B/API (quota، قرارداد و پشتیبانی). قیمت، محدودیت پلن و امکان فروش در ایران تصمیم مالک بعد از بررسی حقوقی/بازار است؛ paywall در MVP ممنوع.
- آزمایش Product Discovery: مصاحبه با حداقل ۱۰ کاربر هدف پیشنهادی، مشاهده پنج جلسه کار با داشبورد و سنجش تمایز FLAT و NO_SIGNAL؛ ثبت نیازهای واقعی، عدم وعده سود. آستانه پیشنهادی: ≥80% کاربران آزمایشی بدون توضیح اضافی مفهوم احتمال/زمان پیش‌بینی/عدم سیگنال را درست بیان کنند. نمونه کوچک فقط جهت یادگیری است.
- Business unit economics: ماهانه هزینه compute+storage+network+data license+Jev+support، تعداد کاربران فعال، هزینه هر کاربر فعال، هزینه هر ۱۰۰۰ خبر و هر ۱۰۰۰ forecast؛ بعداً درآمد خالص، gross margin و churn. هزینه و نرخ ارز واقعی ثبت شود؛ هیچ پیش‌بینی درآمد ساختگی وارد dashboard نشود.

### 1.4 Product metrics and release success

| KPI | Definition / denominator | Initial target (proposal) |
|---|---|---|
| North-star | جلسات فعال کاربر که forecast معتبر یا توضیح صریح abstention و freshness را دیده‌اند / sessions فعال | instrument, baseline then set target |
| Forecast skill | 1 − logloss(champion)/logloss(best preregistered control) on common origins | >0 locked test; see ML gate |
| Signal coverage | eligible origins with accepted signal / all eligible scheduled origins | ≥20% provisional; show all-slot coverage too |
| Data coverage | slots with fresh real core inputs / expected eligible slots | ≥95% prospective operational goal, not known |
| Label resolution | valid resolved forecast outcomes / forecasts whose target matured and eligible | ≥95% goal; reasons published |
| Trust comprehension | correctly explained probability, FLAT vs abstain and expiry / test users | ≥80% proposed |
| Latency | p95 issuance minus cutoff; report source lag separately | <30s on supported grid |
| Activation | users viewing first forecast with context / invited users with access | baseline first |
| Retention | opted-in activated users returning in following eligible market week / activated cohort | baseline first |

Metrics events use random user ID or session ID only where necessary and permitted; no personal trading data. Log product events `dashboard_viewed`, `forecast_detail_viewed`, `history_filtered`, `methodology_opened`, `alert_created` (P1) with schema version and timestamp. Never confuse usage with profitable decisions.

### 1.5 Scope and explicit non-goals

P0 = required MVP/research release; P1 = next release after evidence/owner approval; P2 = future discovery only. Target only observed gram 18K IRR, 60m; no price forecast for coins, jewelry retail or cryptocurrency; other assets inputs only. No BUY/SELL automation, broker integration, custody, investment portfolio management, guaranteed returns or auto-trading. No JEPA, RL, RAG/vector DB, microservices, Kubernetes, Redis/Celery/Kafka/RabbitMQ, mandatory GPU or multi-agent runtime. No exhaustive internet/news guarantee. No full public authentication/billing SaaS until business gate. Data integrity, reproducibility, security and accessibility are P0, not optional polish.

## 2. Product requirements

All P0 features require unit/integration or UX evidence as appropriate. Feature IDs stable; map to tasks and tests. P1/P2 do not block P0. If critical data/model gate fails, release as explicit collect-only/research, not validated signal product.

| ID | Priority | Capability | Acceptance (observable) |
|---|---|---|---|
| F01 | P0 | Current gold benchmark, FX, XAU, optional USDT | display source, exact unit, quote timestamp, age and missing state; switch IRR/TMN without changing raw data |
| F02 | P0 | 60m probability forecast | UP/FLAT/DOWN calibrated probabilities, sum=1, origin, issue, target, status, model; stale or invalid cannot appear as active |
| F03 | P0 | Abstention and quality | machine reason codes + Persian text; FLAT distinct; invalid probabilities null; no fake fallback |
| F04 | P0 | Market chart | actual points/valid candles, gaps and closures visible, optional validated interval distinct from observed; no fake OHLC |
| F05 | P0 | News feed | original links, title, source, publish/first-seen times, language, cluster and relevance; missing feed shown explicitly |
| F06 | P0 | Evidence/context | show relevant market changes, premium, news and feature attribution if computed; distinguish association from causal claim |
| F07 | P0 | Historical forecasts and results | immutable forecast, target quote, resolution state and actual direction; filter by date/status and model; pending not treated as failure/success |
| F08 | P0 | Model evaluation dashboard | counts, benchmark, log loss/Brier, class recall, reliability, coverage, periods, method; report only actual completed experiments |
| F09 | P0 | Source health | last success, observed timestamp, lag, quota status, error category and degradation; no raw credential/error secrets |
| F10 | P0 | Historical import + live collection | CLI backfill/resume, manifest/hash and audit; idempotent restart; real provider rights verified |
| F11 | P0 | Offline training/benchmark/replay | reproduce by dataset/split/code/config hashes; no training on HTTP request or future data |
| F12 | P0 | Model registry/activation | immutable bundle, independent review, atomic pointer, documented rollback; shadow before publishing |
| F13 | P0 | Admin/operator controls | authenticated health/read-only view, separate CLI for controlled pause/rollback/source flags; audit all mutations |
| F14 | P0 | Security and privacy | read API private by default, TLS remote, protected secrets, quotas, safe crawler, no unrestricted URL fetch |
| F15 | P0 | Localized UI | Persian RTL, mobile usable, readable LTR identifiers, UTC storage/Tehran display, keyboard access and contrast |
| F16 | P0 | Export evidence | bounded CSV/JSON forecast+outcome report only where data rights permit; includes status/time/unit/version; no unrestricted raw feed export |
| F17 | P0 | Jev optional news experiment | adapter behind disabled flag; schema validation, caching, budget, no blocking on remote; compare rules vs Jev |
| F18 | P0 | Optional foundation-model experiment | Chronos-2 first, Kronos if valid input; adapter only activated after admission, no mandatory dependency |
| F19 | P1 | Opt-in notifications | user-defined eligible accepted-signal change or source degradation; dedup, cooldown, timestamp/expiry, mute/unsubscribe; no order instructions |
| F20 | P1 | Accounts/preferences | limited necessary data, session lifecycle, unit/time preference, deletion/retention policy; identity provider decision ADR |
| F21 | P1 | Advanced Next.js client | only if Streamlit fails measurable UX requirements; API unchanged, typed client, same P0 tests |
| F22 | P2 | Commercial API/plan | legal data rights, API keys, quota, metering, billing and support contract; approval needed |
| F23 | P2 | Other horizons/assets, research scenarios | new target/cadence dataset, independent validation and approval, never mix metrics |

### 2.1 Key journeys and state behavior

1. Open dashboard → fetch server time, market and latest scheduled record → show current or stale/collect-only/shadow/closed state → view evidence and method → history. No request waits on model inference or internet search.
2. View forecast detail → show origin, publication, target, latest status, approved model/version, probabilities or explicit no signal → after maturity show resolution with actual quote/time and class. Do not edit the previous probability when outcome appears.
3. Analyst selects a date range and model → show matched evaluation cohort, denominators, performance/coverage/reliability → bounded export. Empty range and unresolved-only range are distinct.
4. Operator observes feed outage → source status degraded, existing forecast remains archived but cannot become newly active, approved market-only fallback only if relevant, otherwise NO_SIGNAL → restore source and verify fresh input before resuming; log transitions.
5. Owner selects candidate model offline → evaluation evidence + approval → shadow → prospective report → approved publish pointer; rollback entire bundle if degradation.

### 2.2 Publication lifecycle

System modes `COLLECT_ONLY`, `RESEARCH`, `SHADOW`, `PUBLISHED`, `PAUSED`. Publication mode is not prediction direction. In SHADOW predictions are stored and evaluated but not exposed as validated signal to regular users; internal views gated and labeled. PUBLISHED can still abstain at any origin. PAUSED disables new accepted signals; collection may continue. Never turn on PUBLISHED merely because API/CI is green. Exposed forecast status `RESEARCH_ONLY`, `SIGNAL`, `NO_SIGNAL`; no active record if expired or missed latest eligible cycle; API reports separate current state. New signal has validity only until earlier of target, superseding scheduled forecast or hard invalidation (source/session/operational safety). Store event-time snapshots; later invalidation is append-only event, not alteration of forecast.

## 3. Domain & forecast contract

### 3.1 Canonical identifiers and units

`GOLD_18K_IRR_PER_GRAM` (observed domestic benchmark), `USD_IRR_FREE`, `XAUUSD_USD_PER_TROY_OZ`, `USDT_IRR` (exchange-specific source). `asset_id` canonical, source symbol mapping versioned. Raw quote monetary value Decimal/NUMERIC; JSON exact money strings; convert toman ×10 to IRR only using declared unit. XAU unit USD/troy ounce; troy ounce 31.1034768 grams; purity 0.75. USDT proxy is not USD free-market quote. Data kinds `QUOTE`, `TRADE`, `BAR`; quality statuses `VALID`, `QUARANTINED`, `STALE`, `MISSING`, `CONFLICT`; do not store fabricated volume or intrabar extrema. Calendar per asset/source, versioned holiday and irregular closing rules; UTC timezone-aware timestamps, Asia/Tehran UI only. Never assume 24/7 domestic trading.

### 3.2 Time, labels, probability and policy

`t` = scheduled cutoff aligned to verified cadence. `event_at` = provider observation time (or explicit receipt-based approximation), `ingested_at` = receipt recorded by us, `available_at` = earliest defensible parsed/usable time, `issued_at` = actual publication/record generation timestamp, `target_at = as_of + 60 elapsed minutes`. In live input `available_at >= ingested_at` and no event after cutoff. Historical imports use provider release times or conservative labeled estimates; strict headline excludes unknown timing. All feature and news joins enforce both event and availability cutoff. Query latest eligible revision first, then quality-filter; invalid latest revision does not silently resurrect revoked older data.

Base quote: latest valid canonical observed quote available at t within freshness bound. Target: nearest eligible real canonical benchmark quote within ±5m of t+60m (initial configurable hypothesis), tie prefer earlier; use frozen source policy; outcome resolver waits until tolerance + configured lateness window, versions late corrections. Target quote cannot be before base; record signed horizon error and actual timestamps. No label if session crossing closure, stale/outlier/quarantined source or target missing. Use exact-match sensitivity and separate source switch outcomes. Label from `r=ln(P_target/P_base)`, δ=0.002 initial research threshold; UP if r>δ, DOWN if r<−δ, else FLAT including boundaries. NO_SIGNAL never a fourth class. On `30m` archive predict 2 steps only when grid regular; do not make five-minute data out of coarse samples. Model bundle is bound to cadence and target; start at verified native 30/60m, enable 5m after authentic history and full revalidation.

Probability array order `UP, FLAT, DOWN`; values finite [0,1], absolute sum tolerance 1e-6 internally. Confidence = max calibrated p only when valid p exists. Direction = argmax with ties → abstain, unless status SIGNAL and deterministic gate passes. On RESEARCH_ONLY, optional candidate direction distinct from signal (we use `direction=null`, display candidate probability chart if valid). On NO_SIGNAL valid low-confidence probabilities may be returned with no direction; invalid inputs return null. Median return/quantiles optional independently validated, expected return only if true mean estimate; no inference of probability from a few quantiles. Forecast immutable and outcome separate.

Default policy hypotheses (approve/freeze before holdout): max p≥0.65, top-two margin≥0.10, live gold/FX age≤300s for 5m only, native-grid thresholds based on provider audit. Required sources fresh, open session through target, bundle and feature hashes match, calibration valid, no severe drift/units/source conflict, issue deadline≤30s (initial goal), approved active status; no unexpected missing features. Optional missing news/TSFM → distinct approved market-only bundle only, never silently zero fill or renormalize; if none, abstain. Market closure or feed failure not FLAT. Deterministic reason order stable: `PAUSED`, `MARKET_CLOSED`, `SESSION_UNKNOWN`, `NO_APPROVED_MODEL`, `STALE_GOLD`, `STALE_FX`, `SOURCE_CONFLICT`, `UNIT_MISMATCH`, `FEATURE_SCHEMA_MISMATCH`, `MODEL_INVALID`, `NEWS_UNAVAILABLE`, `LOW_CONFIDENCE`, `LOW_MARGIN`, `DRIFT`, `DEADLINE_EXCEEDED`, `MISSED_SLOT` (current-view reason). All applicable reasons retained. UI mapping versioned.

## 4. System architecture

### 4.1 ADR summary and boundaries

| ADR | Decision | Alternative / revisit trigger |
|---|---|---|
| 001 | modular monolith, one codebase | separate service only if measured isolation/scale bottleneck |
| 002 | PostgreSQL hot + Parquet research | partition/Timescale only after query/retention profiling |
| 003 | UTC, point-in-time event+availability | no exceptions; conservative assumptions explicit |
| 004 | CPU CatBoost baseline, optional neural | complexity admitted by evidence, not novelty |
| 005 | deterministic policy, research-only | no execution planned |
| 006 | one scheduler/worker, DB lease | distributed queue only if measured capacity failure |
| 007 | Jev optional off critical path | rule-only default, cost/rights gate |
| 008 | Streamlit frontend via typed HTTP | Next.js if documented UX/scale requirement |
| 009 | native model files + manifest registry | MLflow only if audit/scale cost justifies |
| 010 | local/private deployment | public SaaS needs independent threat model, rights and product approval |

```mermaid
flowchart TD
  M[Market feeds and archives] --> A[Market adapters]
  N[RSS / GDELT / approved search] --> B[News discovery + safe fetch]
  B --> C[Dedup + rules / optional Jev]
  A --> D[(PostgreSQL: immutable observations)]
  C --> D
  D --> E[Point-in-time snapshot + features]
  D --> L[(Versioned Parquet)]
  L --> T[Offline training / benchmark / calibration]
  T --> R[Immutable approved model bundles]
  R --> F[Local inference]
  E --> F
  E --> X[Optional cached TSFM features]
  X --> F
  F --> G[Deterministic quality policy]
  G --> H[(Forecast / outcome ledger)]
  D --> O[Outcome resolver]
  O --> H
  H --> I[FastAPI read service]
  D --> I
  I --> U[Streamlit UI]
  H --> T
```

Runtime processes: `db`, `worker`, `api`, `dashboard` (profile). Optional TLS proxy for remote deployment. One worker process schedules bounded async I/O and bounded CPU executor; offline CLI training is a separate invocation, never default service. API loads no weights and does no outbound provider calls. Dashboard uses API only, no direct database/model. Local immutable artifact directory mounted read-only to serving worker; training writes staging directory then verifies hash and renames atomically. Use single host initially. Architecture must remain functional with rules only, no internet model API and no GPU.

### 4.2 Repository structure

```text
DeepNull/
  README.md AGENTS.md pyproject.toml uv.lock Makefile .env.example
  compose.yaml Dockerfile alembic.ini
  configs/{defaults,sources,symbols,keywords,experiments,policy}.yaml
  src/deepnull/
    domain/{assets,observations,forecast,events,policy}.py
    config.py clock.py cli.py
    collectors/{contracts,market,news,http}.py
    storage/{db,repositories,parquet,manifests}.py
    features/{market,news,builder,labels,calendar}.py
    news/{normalize,dedup,rules,jev,aggregate}.py
    models/{contracts,baseline,catboost,chronos,kronos,bundles}.py
    training/{splits,fit,calibration,experiments}.py
    evaluation/{metrics,replay,resolve,drift}.py
    engine/{forecast,quality,scheduler}.py
    api/{main,schemas,dependencies,routes,errors}.py
    worker.py observability.py
  dashboard/{app,client,views,formatters,components}.py
  migrations/ tests/{unit,integration,contract,property,leakage,e2e,performance,fixtures}/
  docs/{adr,task-ledger.md,data-catalog.md,model-card.md,runbook.md,threat-model.md}
  artifacts/ data/ # ignored, never raw restricted data or checkpoints in Git
  .github/workflows/ci.yml
```

Dependency direction: domain pure → application uses domain → adapters implement ports → composition root wires. `domain` cannot import DB/HTTP/torch/UI; `features` shared online/offline; `api` read repositories/service layer only; dashboard client HTTP DTO only. Use protocols at external boundaries and Strategy for forecasters, Adapter for providers, explicit dependency injection and pure functions for calculations; no generic repository frameworks or abstract classes for single trivial use. SQL transaction boundaries in application service. Explicit typed return contracts, no global mutable config. Prefer supported Python 3.11/3.12 after dependency smoke test, uv lock, Ruff, mypy, pytest; optional extras `dev`, `dashboard`, `foundation`, `jev` only if dependency needed. Pin and hash weights and upstream code. Exact versions chosen/tested in P01, not assumed now.

## 5. Data platform

### 5.1 Source registry and admission

All are candidates; actual access, allowed use, coverage and unit must be tested. No unapproved paid dependency or data redistribution. Verify from deployment network; respect platform restrictions, no bypass.

| Priority | Candidate | Purpose and uncertainty |
|---|---|---|
| P0 | [PriceDB](https://github.com/margani/pricedb), [release CSV](https://github.com/margani/pricedb/releases/latest/download/prices-hourly.csv.gz) | archive; verify actual 18K symbol, time, cadence, source lineage; filename not proof of cadence |
| P0 | [Rial Rates](https://github.com/h-sadegh/rial-rates), [Hesabdari Rates](https://github.com/mmdgk123/hesabdari-rates) | Git historical snapshots, audit commit/record timestamp separately, dedup and source overlap |
| P0 | [Talasanj](https://talasanj.info/توسعه-دهندگان) | candidate current domestic gold/FX, key, quotas, allowed commercial use and SSE/polling must be verified |
| P0 | [Dukascopy](https://www.dukascopy-node.app/instrument/xauusd) | real XAU history; live source separately verify |
| P1 | [Wallex](https://api-docs.wallex.ir/), [Nobitex](https://apidocs.nobitex.ir/) | exchange-specific USDT/TMN candles/trades, normalize units, not free USD |
| P1 | [TGJU](https://www.tgju.org/profile/geram18/history), [TGJU Asset History](https://github.com/montajebii/tgju-asset-history), [Tabloo](https://github.com/hidevs/tabloo) | daily context and cross-check; mirrors not independent, no synthetic intraday |
| P1 | [GDELT](https://www.gdeltproject.org/data.html), approved RSS and official releases | news, batch availability and publication times, coverage limitations |
| P2 | FRED/ALFRED, authorized web/search/social, licensed feeds | event release/vintage, official X optional; verify terms and pricing |

`configs/sources.yaml`: id, source group, provider URLs, allowed hosts, symbols/units, timestamp semantics, quote type, cadence/freshness, auth ref, quota, timeout, license URL/status, allowed storage/export/retention, parser version, enabled. Default disabled until admission; provider probe uses bounded read-only samples and outputs exact evidence, hash and status. Never treat a free download as commercial license. Never send provider credentials to Jev.

### 5.2 Ingestion mechanics

1. Fetch bounded page/chunk, HTTP timeouts, max attempts=3 for transient errors, exponential jitter with Retry-After, no retry 401/403 or invalid schema; persist cursor/checkpoint only on successful committed batch. Retry deadline/quotas enforced per host. Use conditional GET where supported. SSE reconnect with bounded delay and documented cursor support; polling fallback only approved.
2. Capture immutable raw payload or lawful metadata/hash, source event/receipt times, parser version, request ID, SHA-256, retrieval status; cap decompressed size and row count. No unbounded archive unpack. Normalize Unicode/Persian digits and Jalali date with known timezone; reject unknown unit; store exact original and canonical values where rights permit.
3. Idempotency based on provider source record ID or stable event key and payload hash. Corrections append revision; duplicate payload no new revision. Allocate revision under transaction lock. No overwrite of observation. Quarantine invalid rows, extreme movement flagged/corroborated rather than arbitrary clipping; unknown timestamp quality explicit.
4. Build bars only from genuine observed points or provider bars; `[open, close)` intervals, availability after close/processing, versioned revisions; count and actual volume separate. Sparse snapshot sequence can be used as quotes, never presented as full OHLC. No forward interpolation or future backfill in causal features; limited carry only within session/age. Outages and closure separate.
5. Generate dataset manifest with source versions/hashes, calendar, code commit, feature spec, units, labels/splits, row counts, date range and coverage, availability assumptions and license. Use stable sort and atomic write; no dataset mixing fixture/proxy/observed as real target.

### 5.3 Data readiness gate

First probe PriceDB and Git history to confirm genuine 18K gram target, actual date range and units; audit aligned free-market FX and XAU. Start permitted continuous live capture immediately after source contract. Report per asset/source unique valid observations, cadence p50/p95/histogram, expected eligible windows, gaps, stale rate, duplicate/conflict/revision, source age, co-coverage, actual valid 60m labels, class counts, independent/non-overlap count, estimated storage, access/rights. Initial research floors from earlier docs: aim ≥6–12 months authentic overlap, ≥3,000 eligible labeled origins, ≥200 per class overall and ≥1,000 non-overlapping outcomes across splits, ≥200 final-test non-overlapping. These are engineering hypotheses, not statistical guarantees; verify feasibility and preregister any justified alternative before final holdout. If insufficient, `BLOCKED_FOR_1H_VALIDATION`, collect-only; no fabricated gold via XAU×FX as target. Daily history cannot validate hourly predictions. Offline fixture vertical slice is separate and clearly labeled.

## 6. Database & storage design

### 6.1 Logical ERD

```mermaid
erDiagram
    SOURCE_GROUP ||--o{ SOURCE : contains
    SOURCE ||--o{ SOURCE_SYMBOL : maps
    ASSET ||--o{ SOURCE_SYMBOL : identifies
    SOURCE ||--o{ INGEST_RUN : executes
    INGEST_RUN ||--o{ MARKET_OBSERVATION : produces
    ASSET ||--o{ MARKET_OBSERVATION : observed
    SOURCE ||--o{ NEWS_ARTICLE : publishes
    NEWS_ARTICLE ||--o{ NEWS_ANNOTATION : enriched
    NEWS_CLUSTER ||--o{ NEWS_ARTICLE : groups
    FEATURE_SNAPSHOT ||--o{ FORECAST : supports
    MODEL_BUNDLE ||--o{ FORECAST : produces
    FORECAST ||--o{ OUTCOME : resolved_by
    FORECAST ||--o{ FORECAST_EVENT : lifecycle
    DATASET_MANIFEST ||--o{ MODEL_BUNDLE : trains
    MODEL_BUNDLE ||--o{ ACTIVE_BUNDLE : selected
```

### 6.2 Relational data dictionary

All timestamps `TIMESTAMPTZ`; ids UUID generated in application or DB explicitly; price numeric, features Float64; `created_at` defaults database clock, not source time. Raw tables append-only; operational tables mutable with audit. Indexes based on actual query shape; no partitioning initially. SQLAlchemy + Alembic single migration authority; no `create_all()` in production.

| Table | Essential columns (PK first) | Constraints / access |
|---|---|---|
| `assets` | asset_id text, unit, kind, calendar_id, active | canonical ID and unit immutable after first use |
| `source_groups` | group_id text, name, lineage_notes | independent publisher grouping |
| `sources` | source_id text, group_id FK, name, config_version, enabled, rights_status, terms_url | no secret, rights checked before enabled |
| `source_symbols` | id uuid, source_id FK, asset_id FK, provider_symbol, provider_unit, valid_from, valid_until, mapping_version | unique(source, provider symbol, version), no overlapping active mapping |
| `market_sessions` | session_id uuid, asset_id FK, source_id nullable FK, starts_at, ends_at, calendar_version, state | valid interval, known/unknown; no overlapping open sessions per scope/version |
| `ingest_runs` | run_id uuid, source_id FK, start/end, cursor_before/after, status, raw_sha256, raw_uri, counts, error_code | append run history, retention/rights |
| `market_observations` | observation_id uuid, source_id/asset_id/run_id FK, event_key, revision, event_at, available_at, ingested_at, availability_basis, raw_value, raw_unit, price, price_unit, kind, payload_hash, flags, quality | unique logical event revision + payload; positive canonical price only |
| `market_bars` | bar_id uuid, source_id/asset_id FK, grid_minutes, start/end, available_at, revision, OHLC, volume nullable, count, kind, completeness | positive ordered OHLC, nonnegative volume, real observations only, unique source/asset/grid/start/revision |
| `source_watermarks` | source_id + stream_key PK, cursor, last_event_at, last_success_at, failure_count, state, updated_at | operational; update transactionally with batch |
| `data_quality_issues` | issue_id uuid, source/asset nullable FK, run_id, rule_code, severity, observed_at, evidence, resolved_at | invalid data goes to quarantine; lawful evidence only |
| `news_clusters` | cluster_id uuid, first_seen_at, dedup_version, key | canonical group, not proof of truth |
| `news_articles` | article_id uuid, source_id FK, cluster_id FK, canonical_url, title, language, published_at nullable, first_seen_at, available_at, content_hash, content_ref nullable, rights, revision | versioning; cluster assignments known at time t; no future dedup leakage |
| `news_annotations` | annotation_id uuid, article_id FK, encoder_id/version, schema_hash, context_hash, available_at, payload, status, billed_tokens nullable | append-only; cache key includes input/context and model revision; actual annotation time |
| `dataset_manifests` | dataset_id text, manifest_sha256, URI, feature_version, label_version, cutoff_policy, row_count, min/max origin, created_at | immutable, include split and source hashes |
| `feature_snapshots` | snapshot_id uuid, asset_id FK, as_of, grid_minutes, feature_version, snapshot_sha256, values_json, provenance_json, quality_flags | immutable, unique exact snapshot hash; numeric typed registry defines shape |
| `experiment_runs` | run_id uuid, dataset_id FK, split_sha256, config_sha256, git_sha, seed, status, metrics_uri, artifact_uri, started/finished_at | completed experiment artifacts immutable |
| `model_bundles` | bundle_id text, dataset_id FK, run_id FK, manifest_sha256, URI, feature_version, calibration_version, policy_version, cadence, target, created_at | files immutable; lifecycle via audit events, not overwriting artifact |
| `model_lifecycle_events` | event_id uuid, bundle_id FK, state, actor, evidence_ref, created_at | candidate/validated/shadow/approved/rejected/retired, append-only |
| `active_bundles` | asset_id + grid_minutes + mode PK, bundle_id FK, updated_at, generation, actor | pointer only; atomic transaction/CAS; mode includes market-only/news |
| `forecast_slots` | slot_id uuid, asset_id FK, as_of, grid_minutes, target_at, state, lease_until, attempt_count, generation | one per asset/as_of/grid; current-state slot ledger, includes missed/closed; one final publication per slot |
| `forecasts` | forecast_id uuid, slot_id FK, snapshot_id nullable FK, bundle_id nullable FK, issuance kind, as_of, issued_at, target_at, grid, reference_quote_id, status, direction, probabilities, confidence, reasons, context | append-only, unique slot + generation/model attempt; publication uniqueness below |
| `outcomes` | outcome_id uuid, forecast_id FK, resolver_version, revision, status, resolved_at, base/target quote IDs, actual_return, label, horizon_error_seconds, reasons | append-only outcome revisions; unresolved/pending separate |
| `forecast_events` | event_id uuid, forecast_id FK, event_type, event_at, reason, actor | invalidation/correction lineage without mutation |
| `job_runs` | job_id uuid, job_key, type, scheduled_at, state, lease_until, owner, attempt, next_retry_at, error_code, duration | bounded retry, unique logical schedule key, audited operational state |
| `audit_events` | event_id uuid, actor, action, entity_id, at, before_digest, after_digest, reason, correlation_id | append-only; no secrets/PII beyond necessary actor ID |
| `system_state` | key text, value, generation, updated_at, actor | pause/publication mode; optimistic concurrency |

P1 additions only after approved design: `users`, `sessions`, `preferences`, `alert_rules`, `notification_deliveries`; no storing payment details or personal positions. Public identifiers UUID; avoid leaking sequential internal IDs. Public API never reads raw ingest payloads.

### 6.3 Core SQL migration blueprint

Illustrative PostgreSQL migration fragment for the core invariants; implement complete migrations for the dictionary above. This DDL is design, not an executed migration. Use application-level validations plus database constraints, including cross-table invariants tested in integration. IDs generated by application. `asset_id`, source and ingest tables defined before this fragment.

```sql
CREATE TABLE market_observations (
  observation_id uuid PRIMARY KEY,
  source_id text NOT NULL REFERENCES sources(source_id),
  asset_id text NOT NULL REFERENCES assets(asset_id),
  run_id uuid NOT NULL REFERENCES ingest_runs(run_id),
  event_key text NOT NULL,
  revision integer NOT NULL CHECK (revision >= 1),
  event_at timestamptz NOT NULL,
  available_at timestamptz NOT NULL,
  ingested_at timestamptz NOT NULL,
  availability_basis text NOT NULL CHECK (availability_basis IN
    ('LIVE_OBSERVED','PROVIDER_RELEASE','CONSERVATIVE_ESTIMATE','UNKNOWN')),
  raw_value numeric(30,10) NOT NULL,
  raw_unit text NOT NULL,
  price numeric(30,10) NOT NULL CHECK (price > 0),
  price_unit text NOT NULL,
  kind text NOT NULL CHECK (kind IN ('QUOTE','TRADE')),
  payload_hash text NOT NULL CHECK (payload_hash ~ '^[0-9a-f]{64}$'),
  quality text NOT NULL CHECK (quality IN ('VALID','QUARANTINED','CONFLICT')),
  flags jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(flags)='array'),
  CHECK (availability_basis <> 'LIVE_OBSERVED' OR available_at >= ingested_at),
  UNIQUE (source_id, asset_id, event_key, revision),
  UNIQUE (source_id, asset_id, event_key, payload_hash)
);
CREATE INDEX ix_obs_asof ON market_observations
  (asset_id, source_id, event_at DESC, available_at DESC, revision DESC);
CREATE INDEX ix_obs_revision ON market_observations
  (source_id, asset_id, event_key, available_at DESC, revision DESC);

CREATE TABLE forecast_slots (
  slot_id uuid PRIMARY KEY,
  asset_id text NOT NULL REFERENCES assets(asset_id),
  as_of timestamptz NOT NULL,
  target_at timestamptz NOT NULL,
  grid_minutes smallint NOT NULL CHECK (grid_minutes IN (5,10,15,30,60)),
  state text NOT NULL CHECK (state IN ('SCHEDULED','RUNNING','FINAL','MISSED','CLOSED')),
  generation bigint NOT NULL DEFAULT 0 CHECK (generation >= 0),
  lease_until timestamptz,
  attempt_count integer NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
  CHECK (target_at = as_of + interval '60 minutes'),
  UNIQUE (asset_id, as_of, grid_minutes)
);
CREATE TABLE forecasts (
  forecast_id uuid PRIMARY KEY,
  slot_id uuid NOT NULL REFERENCES forecast_slots(slot_id),
  generation bigint NOT NULL CHECK (generation >= 0),
  asset_id text NOT NULL REFERENCES assets(asset_id),
  snapshot_id uuid REFERENCES feature_snapshots(snapshot_id),
  bundle_id text REFERENCES model_bundles(bundle_id),
  reference_quote_id uuid REFERENCES market_observations(observation_id),
  as_of timestamptz NOT NULL,
  issued_at timestamptz NOT NULL,
  target_at timestamptz NOT NULL,
  grid_minutes smallint NOT NULL CHECK (grid_minutes IN (5,10,15,30,60)),
  issuance_kind text NOT NULL CHECK (issuance_kind IN ('LIVE','SHADOW','REPLAY')),
  status text NOT NULL CHECK (status IN ('RESEARCH_ONLY','SIGNAL','NO_SIGNAL')),
  direction text CHECK (direction IN ('UP','FLAT','DOWN')),
  p_up double precision,
  p_flat double precision,
  p_down double precision,
  confidence double precision GENERATED ALWAYS AS
    (CASE WHEN p_up IS NULL THEN NULL ELSE greatest(p_up,p_flat,p_down) END) STORED,
  reasons jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(reasons)='array'),
  context jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(context)='object'),
  CHECK (target_at = as_of + interval '60 minutes'),
  CHECK (issued_at >= as_of),
  CHECK ((p_up IS NULL AND p_flat IS NULL AND p_down IS NULL) OR
    (p_up IS NOT NULL AND p_flat IS NOT NULL AND p_down IS NOT NULL
      AND p_up BETWEEN 0 AND 1 AND p_flat BETWEEN 0 AND 1 AND p_down BETWEEN 0 AND 1
      AND abs(p_up + p_flat + p_down - 1.0) <= 0.000001)),
  CHECK ((status = 'SIGNAL' AND direction IS NOT NULL AND p_up IS NOT NULL
      AND bundle_id IS NOT NULL AND snapshot_id IS NOT NULL
      AND reference_quote_id IS NOT NULL AND issuance_kind = 'LIVE'
      AND issued_at < target_at) OR (status <> 'SIGNAL' AND direction IS NULL)),
  CHECK (status <> 'NO_SIGNAL' OR jsonb_array_length(reasons) > 0),
  UNIQUE (slot_id, generation, issuance_kind)
);
CREATE UNIQUE INDEX ux_forecast_published_slot ON forecasts(slot_id)
  WHERE issuance_kind = 'LIVE';
CREATE INDEX ix_forecast_history ON forecasts (asset_id, as_of DESC, forecast_id DESC);
CREATE INDEX ix_forecast_target ON forecasts (target_at) WHERE issuance_kind <> 'REPLAY';

CREATE TABLE outcomes (
  outcome_id uuid PRIMARY KEY,
  forecast_id uuid NOT NULL REFERENCES forecasts(forecast_id),
  resolver_version text NOT NULL,
  revision integer NOT NULL CHECK (revision >= 1),
  status text NOT NULL CHECK (status IN ('RESOLVED','UNRESOLVED')),
  resolved_at timestamptz NOT NULL,
  base_quote_id uuid REFERENCES market_observations(observation_id),
  target_quote_id uuid REFERENCES market_observations(observation_id),
  actual_return double precision,
  label text CHECK (label IN ('UP','FLAT','DOWN')),
  horizon_error_seconds integer,
  reasons jsonb NOT NULL DEFAULT '[]'::jsonb,
  CHECK ((status='RESOLVED' AND actual_return IS NOT NULL AND label IS NOT NULL
      AND base_quote_id IS NOT NULL AND target_quote_id IS NOT NULL
      AND horizon_error_seconds IS NOT NULL)
    OR (status='UNRESOLVED' AND actual_return IS NULL AND label IS NULL)),
  UNIQUE(forecast_id, resolver_version, revision)
);
CREATE INDEX ix_outcomes_latest ON outcomes(forecast_id, resolved_at DESC, revision DESC);
```

Strict cross-table checks in transaction: slot/forecast asset and cutoff/grid identical; snapshot and bundle schema/asset/cadence agree; reference quote actually usable at cutoff; SIGNAL direction unique argmax and policy threshold; resolver base same reference and target genuine; `actual_return` finite; asset/source mapping unit validated. Pending outcomes are absence of resolution row. Replay records use separate experiment dataset/artifact or isolated replay slot namespace: do not insert replay rows into live slots (fragment supports issuance kind for audit but MVP replay persists separately). Cross-table constraints requiring row comparisons implemented via application transaction and integration tests, not unsafe SQL CHECK with subqueries. Concurrency: lock slot row, compare lease generation, insert final record and update slot FINAL atomically; expired worker cannot publish. Do not retry after final record; invalidate with append-only event, not UPDATE. Separate roles `deepnull_migrate`, `deepnull_worker`, `deepnull_api` (SELECT only on allowlisted read views), backup role. Revoke UPDATE/DELETE on immutable ledgers for runtime roles; retention and correction administered separately with policy and audit.

### 6.4 As-of query, transactions and migrations

```sql
-- Parameters :asset, :source, :cutoff, :earliest are validated bound parameters.
-- Correctness: select eligible revision before filtering quality; do not resurrect revoked quote.
WITH eligible AS (
  SELECT DISTINCT ON (event_key) *
  FROM market_observations
  WHERE asset_id=:asset AND source_id=:source
    AND available_at <= :cutoff
  ORDER BY event_key, revision DESC, available_at DESC
)
SELECT * FROM eligible
WHERE event_at BETWEEN :earliest AND :cutoff AND quality='VALID'
ORDER BY event_at DESC, revision DESC, observation_id DESC LIMIT 1;
```

Use stable event_key across corrections; ensure revisions follow provider ordering (late older revision not treated as latest). For large histories optimize using proven immutable event timestamps/window indexes only if equivalent; test `EXPLAIN ANALYZE` on realistic data, no N+1. Snapshot builder reads repeatable-read transaction for short coherent input selection, materializes IDs/hash, closes before inference. All bulk ingest batches transactionally commit rows+watermark, never hold DB transactions across external calls. Use keyset pagination `(as_of, forecast_id)` not large offsets. Migrations expand/backfill/contract for incompatible changes; migrations tested from previous version + blank DB, backup before destructive change and owner approval; rollback via compatible application release or restore verified backup, not blind downgrade. Time partitioning after measured need; when partitioning, preserve uniqueness/idempotency and archival query semantics. No destructive data deletion to pass tests.

### 6.5 Parquet and artifact contract

`data/raw/source=<id>/date=YYYY-MM-DD/`, `data/normalized/asset=<id>/month=YYYY-MM/`, `data/features/dataset=<hash>/`, `artifacts/models/<bundle_id>/`, `artifacts/reports/<run_id>/`. Parquet zstd, explicit Arrow schemas, batch writes not thousands of tiny files; manifest sha256, paths relative within trusted root, row counts, min/max timestamps, dtype/unit, schema/version and source hashes. Atomic write temp+fsync/rename on same filesystem; verify read before marking ready. Never trust arbitrary path/serialized weights; artifact checksum and approved code revision. Hot retention proposal 90 days for eligible operational raw copies, longer lawful compact archive for reproducibility; forecasts/outcomes and manifests retained while permitted. Source rights override retention and export; document when data cannot be archived and limit reproducibility claims. Backup includes database, artifact manifests/files, configs (secrets separately) and calendar. Forecast references cannot point to deleted data without approved retention/tombstone design. No storing full articles by default when rights unknown.

## 7. Machine learning & evaluation

### 7.1 Feature schema and economic model

`reference_18k_irr = XAUUSD × USDIRR_FREE × 0.75 / 31.1034768`; `premium_log = ln(observed_gold/reference_18k_irr)`; `log_return_gold = log_return_XAU + log_return_USD + Δpremium` for synchronized observations with same definition. This identity is not a causal model or guaranteed tradable price. Test domestic-only versus economic-feature model; optionally decomposed forecast versus direct classifier. Use time-aware alignment, source age, no future FX. USDT premium separate. Initial 20–40 feature hypotheses, causal windows and minimum observations. Registry: name, dtype, unit, source, lookback, min valid count, allowed missing, available rule, feature version, transform and source dependencies.

| Group | Candidate features | Guard |
|---|---|---|
| Gold | log returns 15/30/60/120/240m, EMA gap, realized volatility, z-score, drawdown | only supported actual windows, no invented returns |
| FX / XAU | return and volatility across same windows, cross-asset lag, relative momentum | as-of synchronized, stale masks |
| Economic | theoretical gold, log premium, residual change, USDT divergence | FX and XAU units correct; missing → null |
| Technical | RSI, MACD/ATR, candle body/wick only valid bars | no synthetic OHLCV |
| Session | local time/day, time to close, known event schedule | calendar known at origin only |
| Quality | quote age, gap count, source disagreement, missingness | capture uncertainty, not default zero |
| News | distinct cluster count, decayed semantic pressure, event category/materiality, freshness | annotations available at cutoff, dedup independent sources |

Polars lazy/offline batch, same shared pure feature functions online; feature schema order fixed. Window semantics duration-aware, no closures bridged as contiguous intraday movement. Offline fit scaler/imputer only on train; CatBoost native missing values where appropriate. No raw target/future columns in inference schema. Persist snapshot hash and source observation IDs; tests mutate future data and require identical prior features.

### 7.2 Model ladder and training protocol

| Experiment | Candidate | Decision |
|---|---|---|
| E00 | training prior, persistence, logistic, economic reference | mandatory controls |
| E01 | CatBoost multiclass gold only | baseline candidate |
| E02 | E01 + observed USD/XAU/USDT/premium | main candidate |
| E03 | E02 + rule-based news | test free news value |
| E04 | E02 + Jev structured features | test against E02 and E03 |
| E05 | best dev candidate + Chronos-2 | optional frozen multivariate forecast features |
| E06 | best dev candidate + Kronos-mini | optional, valid input OHLC(V) required |
| E07 | minimal fusion | only after independent gains, strict OOF |

CatBoost first: CPU, multiclass loss, fixed seeds, bounded development sweep e.g. depth 4/6/8, learning rate .03/.1, iterations cap 1000 with early stopping, regularization; starting hypotheses not optimal. Prefer smaller depth/tree count if statistically indistinguishable. Compare class-weighted model only as experiment, calibrate to natural distribution. No oversampling across time or randomized CV. Chronos-2 frozen first, real regular grid, only past covariates and genuinely known future calendar; optional model output quantiles as features not invented class probabilities. Kronos-mini on real valid bars and verified tokenizer/revision, no fabricated volume; skip if domestic snapshots unsuitable, auxiliary XAU experiment possible. Fine-tune only if clear dev evidence, sufficient history and legal license. No mandatory neural training, no LLM-based final confidence. Model protocol returns typed optional features, timestamp, status, model/version and runtime metadata; weights loaded once, deterministic seeds where supported, bounded samples/context, no `trust_remote_code=True` without reviewed pinned code. For fusion, strict temporal out-of-fold predictions for fitted models, simple logistic stacker or CatBoost; no in-sample stacker. Prefer single model with validated extra features, avoid arbitrary weights.

### 7.3 Benchmark protocol and metrics

- Freeze data snapshot and eligible origins first. Chronological outer holdout last ~20% if sufficient, reserve calibration block disjoint from training/validation, expanding walk-forward inside development (aim ≥5 folds); exact dates, counts and temporal gaps manifest. Purge training/calibration rows whose target/tolerance overlaps next segment, embargo ≥60m+tolerance where appropriate. Pretraining/adaptation must not use future test data; document vendor training-overlap uncertainty. No holdout-based tuning. Same labels/origins/coverage and frozen thresholds across candidates; compare missing-provider modes separately.
- Primary multiclass log loss `-mean(log(p_true))` with declared numerical epsilon for metric only; Brier `mean(sum_k(p_k−1[y=k])²)` (unscaled 3-class); report balanced accuracy, macro F1, per-class precision/recall, class counts, confusion matrix, ECE bins/counts, reliability, uncertainty. Skill relative to preregistered best control; no cherry-picked time segments. Report accepted-signal accuracy and selective risk/coverage with denominator, plus all valid predictions; closed/missing/unresolved counts separate. Non-overlapping origins report and paired bootstrap by session/day/time blocks for overlapping labels; sample sizes and CI. Regimes defined causally with train-only thresholds: volatility, trend, session, event severity. Test loss per regime, not just overall. Optional validated quantile output: pinball, coverage and width; no scenario paths from marginal quantiles.
- Temperature scaling on separate chronological calibration data, logits order fixed. Other calibrators only with sufficient data and dev evidence. Evaluate calibration population and fallback separately. Do not claim individual certainty from p=0.8. Proposed ECE≤0.08 and coverage≥20% with sufficient bins/class support, ≥2% relative dev log-loss improvement for adding complexity, paired positive locked-test evidence vs strongest simple control, no severe class/regime regression; if inconclusive prefer simpler or research-only. Owner freezes acceptance policy and uncertainty criterion before final test. If locked test fails, no tuning against it; new prospective holdout required. No fabricated 80% accuracy or ROI.
- Model artifact contains native CatBoost `.cbm` (or reviewed safe format), feature names/order/dtypes, target/cadence, config/split/data/code hash, dependency/model revisions, train/calibration cutoffs, calibrator, policy, reports, runtime measurements, license, checksum, approval. Candidate → validated → shadow → approved/rejected. Serving pointer atomic and entire bundle rolled back. No live self-training or auto-promotion. Drift monitoring on matured resolved labels; pause or fallback when sustained degradation, thresholds/sample size predeclared; retrain offline and rerun gates.

### 7.4 Prospective validation and cost realism

At least 30 eligible sessions and 200 non-overlapping matured forecasts (whichever later, extend for inadequate class counts/statistical power), from V2. Store forecasts before target and outcome; include all slots and timing failures. Report source/network conditions, actual coverage, comparison to frozen controls, uncertainty, calibration and freshness. If only indicative prices exist do not claim executable returns. Paper utility, if later requested, must model spread, slippage, fees, latency, market closure and position constraints; no live orders. Forecast direction and economic profit are distinct. Promote only after owner/independent reviewer signs evidence. No metric may be backfilled into live results or UI from synthetic fixtures.

## 8. News intelligence & Jev

RSS and official publications first; GDELT selected batches for historical/near-live; authorized web search/crawl and social APIs optional. Keyword config (FA/EN): دلار آزاد، بانک مرکزی، تحریم، مذاکرات، توافق، جنگ، آتش‌بس، اونس، طلا، تتر; Iran sanctions, nuclear talks, geopolitical risk, gold, XAUUSD, Fed/FOMC, CPI, PCE, yields, dollar index. Sources classified by publisher group, time, language, rights, access. Normalize Persian/Arabic characters and digits, canonicalize URLs without removing meaningful query IDs, content hash and causal near-duplicate clusters; do not use future cluster membership for past features. Distinguish report/rumor/opinion and actual independent corroboration. Fetch content only allowed, never circumvent CAPTCHA/paywalls. No need for crawling every page on internet. If search/API unavailable, RSS/GDELT-only with visible coverage limitation.

Jev (TypeSafe System One, not JEPA) is optional structured text encoder, not price predictor and not policy engine. Vendor reference in V2 lists `jev-1.14.0` and $0.042/million input tokens, verify current model, account, legal access, price and response schema at implementation. Default disabled and hard spend cap 0 until approved. Atomic questions using supported Choice/Score/Noul types after verifying exact API; normalized internal schema independent of vendor. For each permissible news item ask relevance, event type, qualitative USDIRR/XAU pressure (`UP/DOWN/NEUTRAL/UNCLEAR`), materiality (`NONE/LOW/MEDIUM/HIGH`), report status and novelty if context available. Store returned distributions/score metadata separately; they are semantic scores, not market probabilities. Do not ask for arithmetic, exact prices, trade calls or independent verification without evidence. Context hash includes eligible articles at decision time; version question schema/model. Example normalized DTO (not vendor wire format, fictitious):

```json
{"schema_version":1,"event_type":"SANCTIONS","relevance":0.87,
 "usd_pressure":{"up":0.7,"down":0.1,"neutral":0.1,"unclear":0.1},
 "xau_pressure":{"up":0.4,"down":0.2,"neutral":0.2,"unclear":0.2},
 "materiality":"HIGH","report_status":"ALLEGATION","novelty":"NEW",
 "encoder_version":"example-only","status":"OK"}
```

Validate enum, finite probabilities, sum and required fields; malformed → bounded retry once if transient then error/missing, never fabricate neutral. Cache by content+context+model+question hash, preserve actual annotation availability. Asynchronous worker, quota/token caps, bounded concurrency, deadline, circuit breaker, daily/monthly spend ledger; no call on request path. Price estimate formula `billed_input_tokens / 1e6 × verified unit price`, actual invoice reconcile; e.g. V2 tariff × 1,000 items/day ×1,500 tokens×30 = $1.89 excluding hosting/search/taxes, not guaranteed. Compare human-labeled Persian/English event samples, class accuracy/F1/unclear rate, inter-annotator disagreement, latency/cost and downstream E04 vs E03; modern-model historical annotations may encode future knowledge, prospective gate mandatory. Local rules default; compact multilingual classifier only if measured benefit. Aggregate eligible 15/30/60/240m windows counts, decayed pressure, materiality, independent source count and missingness; weights trained on dev. No fixed sentiment-to-price multiplier or external agent deciding signals.

## 9. Backend & orchestration

### 9.1 Application services and scheduler

Services: `IngestService`, `NewsService`, `FeatureService`, `ForecastService`, `OutcomeService`, `EvaluationService`, `RegistryService`, `QueryService`. Each service accepts explicit typed inputs and clock/config, returns typed result or categorized error; adapters isolate network/storage. Errors `InvalidInput`, `ProviderUnavailable`, `QuotaExceeded`, `DataQualityError`, `SchemaMismatch`, `ModelUnavailable`, `DeadlineExceeded`, `Conflict`, `Unauthorized`; map to HTTP only in API layer. No broad catch returning success. Structured log correlation ID across job→run→snapshot→forecast/outcome. Forecast job is compute and persist, not HTTP side effect. Domain functions deterministic given same snapshot, bundle and policy. Use service transaction for cross-table atomicity, never wrap network/model inference in DB lock.

| Job | Schedule (initial configurable) | Recovery / concurrency |
|---|---|---|
| `market_poll` | per provider contract, 30–120s when supported; SSE alternative | max 1 per source/stream, backoff, cursor, bounded async pool |
| `news_poll` | RSS 2–5m; approved search 15m; GDELT batch cadence | per-host caps, conditional GET, dedup; lower priority |
| `news_enrich` | bounded drain of pending unique events | optional; timeout, budget, no forecast wait |
| `forecast_slot` | native verified grid; later 5m | one logical origin, deadline, lease and fencing; no catch-up signal |
| `resolve_outcomes` | every 5–15m, only matured targets | bounded pages, append revision, idempotent resolver key |
| `source_health` | every minute or provider cadence | classify stale/closed/failed; avoid duplicate alerts |
| `evaluation_rollup` | after eligible session or daily | resolved-only cohorts with version/time and immutable evidence |
| `maintenance` | daily | compact partitions/check disk; backups scheduled separately |

Only one active scheduler via PostgreSQL session-level advisory lock on dedicated connection; if connection lost, stop scheduling and reacquire. Durable job row/lease with monotonic generation (fencing token), unique logical key. On startup reconcile pending/expired jobs; restart may backfill missing historical data, but cannot publish retrospective signal. Set `MISSED` slot and reason event when deadline passed. Enforce overall concurrency e.g. 4 I/O tasks + 1 inference executor initially, separate quotas/reserved capacity for core market polling and forecasts; avoid unbounded task creation, queue max depth, drop/defer optional jobs first. Use async HTTP client with per-host limits; sync CPU ML in bounded executor or isolated process if blocking measured; no event-loop blocking. Apply deadline and discard late result even if cancellation not possible; process hard kill only isolated subprocess. Graceful shutdown: stop scheduling, cancel/finish bounded work, release lease/locks, preserve cursors, no partial write. Protect CPU/BLAS threads with configured caps; benchmark before tuning.

### 9.2 Forecast sequence and consistency

```mermaid
sequenceDiagram
  participant S as Scheduler
  participant D as PostgreSQL
  participant E as FeatureService
  participant M as Local Model
  participant P as Policy
  participant A as API
  S->>D: Claim slot + generation, read active bundle pointer
  S->>E: Build snapshot at fixed cutoff t
  E->>D: Read eligible revisions (short consistent snapshot)
  E-->>S: snapshot hash, feature vector, source IDs, quality
  alt Core input valid and bundle approved/eligible for mode
    S->>M: Inference with bounded deadline
    M-->>S: Raw scores, optional forecast features
    S->>P: Calibrated p + quality + mode + deadline
    P-->>S: SIGNAL or RESEARCH_ONLY or NO_SIGNAL
  else Invalid or unavailable
    S->>P: Reason codes, no fabricated probabilities
  end
  S->>D: Recheck lease, pause flag, bundle generation and deadline; atomic final record
  A->>D: Read current slot, state and forecast
  D-->>A: Persisted record or explicit stale/missing state
```

The `as_of` is frozen even if worker starts late; inputs arriving after t are excluded. API reads the latest eligible scheduled slot (not just last successful signal); stale prior record is historical only. At commit compare current mode/pause generation and active bundle generation; if changed, discard result and record valid abstention where possible. If DB unavailable, do not claim new forecast; health/readiness error. Market-only fallback is same-cutoff inference with approved bundle; never reuse old forecast or recompute using later data. Source health independent from forecast health: `/health/ready` indicates read service/DB ability, not model skill or market availability. `collect-only` API should remain ready.

### 9.3 Configuration example

```yaml
# configs/defaults.yaml — initial hypotheses; validate against actual providers
asset: GOLD_18K_IRR_PER_GRAM
horizon_minutes: 60
research_grid_minutes: 30
live_grid_minutes: 5
publication_mode: COLLECT_ONLY
label:
  return_type: log
  flat_threshold: 0.002
  match_tolerance_minutes: 5
quality:
  min_probability: 0.65
  min_margin: 0.10
  max_issuance_delay_seconds: 30
  require_open_session_through_target: true
  allow_validated_market_only: true
  freshness_5m_seconds: {gold: 300, usd: 300}
models:
  champion_candidate: catboost
  enable_chronos: false
  enable_kronos: false
news:
  enable_jev: false
  approved_monthly_budget_usd: 0
  enable_external_search: false
runtime:
  io_concurrency: 4
  inference_concurrency: 1
  max_queue_depth: 100
  http_timeout_seconds: 15
  http_max_attempts: 3
  db_pool_size: 5
  max_page_size: 200
```

Config precedence defaults → environment profile → validated explicit override → secrets from mounted environment/file. Unknown keys fail; policy/model changes require version hash and review. Live 5m setting is desired, not activation until approved cadence; research grid also must match audit. Configuration never silently chooses synthetic feed. Model/feature/grid mismatch fails closed.

## 10. HTTP API contract

### 10.1 REST conventions

FastAPI, Pydantic response/input models and generated OpenAPI 3.x schema committed or CI diff checked; `/v1` major version, additive compatible fields, breaking change new version/ADR. JSON UTF-8 snake_case, timestamps ISO-8601 UTC with `Z`, precise money decimal strings, probabilities JSON numbers; no NaN/Inf. HTTP read endpoints pure, bounded, authenticated private by default. Cursor opaque base64url signed or server-validated, binds filter and stable sort, no unbounded queries. Default 50 max 200 rows; chart max 2000 genuine points/bars, request larger range with coarser genuine aggregation or explicit limit error (not fake resolution). Date ranges bounded e.g. max 90 days for list/export, separate offline CLI for larger. Request ID response header; CORS exact allowlist only if browser client added. `Cache-Control: no-store` for latest/current health, private short cache/ETag for immutable historical reports, authorization honored. Server clock and latest eligible state included; no client inference of market open from local clock. API does not expose raw stack trace, secrets, restricted text, model binaries or private source config.

| Method + path | Params / payload | Result / behavior |
|---|---|---|
| GET `/health/live` | none | 200 process alive; no provider call |
| GET `/health/ready` | none | 200 DB/schema/read path healthy; 503 if unavailable; publication independent |
| GET `/v1/status` | asset optional fixed target | server_time, mode, cadence, current session, expected slot, source degradation, last forecast |
| GET `/v1/market/latest` | assets enum list max 4 | canonical price, unit, source, times, age, status; missing null |
| GET `/v1/market/series` | asset, from/to, grid, limit | observations or genuine bar series with type, gaps, session/source metadata |
| GET `/v1/forecast/latest` | target asset fixed | latest eligible slot and current state, forecast nullable, last archived reference optional |
| GET `/v1/forecasts` | from/to, status, bundle, resolved_state, cursor/limit | chronological immutable record summary + outcome status, next_cursor |
| GET `/v1/forecasts/{forecast_id}` | UUID | forecast, outcome latest revision, evidence, optional invalidation events |
| GET `/v1/news` | from/to, category, language, cursor/limit | title, link, cluster, source/times, annotation status and allowed semantic fields |
| GET `/v1/sources` | asset optional | redacted source status, last success, lag, error category and rights visibility |
| GET `/v1/evaluation` | bundle_id, cohort, from/to (predefined report filters) | existing metrics report incl. methodology, denominator, sample, CI, report time; empty explicit |
| GET `/v1/models` | cursor/limit | approved/public safe model cards and versions; admin view separate |
| GET `/v1/exports/forecasts.csv` | bounded from/to, model/status | lawful forecast/outcome rows, CSV formula injection escaped, max rows 10k |
| GET `/internal/metrics` | private operator network | process/DB/job/source metrics, no user or URL labels |

No web endpoint for training, arbitrary URL fetching, shell/CLI, source activation, paid model spending or model promotion in P0. Administrative mutations use authenticated local CLI with confirmation, role authorization and audit; P1 UI mutation API requires separate CSRF/auth/RBAC design. Shadow outputs accessible only operator/admin scope; public forecast query excludes shadow/replay by default. Cross-cohort evaluation filters cannot mix research and prospective metrics without explicit separation. Export rights enforced server-side and no formula execution in CSV (prefix unsafe user/source text starting =,+,-,@ or control chars; numeric columns typed/escaped appropriately).

### 10.2 Example DTOs (synthetic examples, not real forecasts)

```json
{
  "schema_version": 1,
  "server_time": "2026-12-09T08:30:04Z",
  "mode": "PUBLISHED",
  "current_state": "ACTIVE",
  "expected_as_of": "2026-12-09T08:30:00Z",
  "valid_until": "2026-12-09T09:00:00Z",
  "forecast": {
    "forecast_id": "00000000-0000-4000-8000-000000000001",
    "asset_id": "GOLD_18K_IRR_PER_GRAM",
    "currency": "IRR", "unit": "IRR_PER_GRAM",
    "reference_price_irr": "100000000",
    "reference_quote_at": "2026-12-09T08:29:55Z",
    "as_of": "2026-12-09T08:30:00Z",
    "issued_at": "2026-12-09T08:30:03Z",
    "target_at": "2026-12-09T09:30:00Z",
    "horizon_minutes": 60, "grid_minutes": 30,
    "status": "SIGNAL", "direction": "UP",
    "probabilities": {"up": 0.72, "flat": 0.18, "down": 0.10},
    "confidence": 0.72, "flat_threshold_log_return": 0.002,
    "return_quantiles": null, "expected_return": null,
    "model_bundle": "example-bundle", "feature_version": "example-feature",
    "calibration_version": "example-calibration", "policy_version": "example-policy",
    "data_quality": {"mode": "MARKET_ONLY", "flags": [], "core_fresh": true},
    "drivers": [], "evidence": [], "reason_codes": [], "outcome_state": "PENDING"
  },
  "reason_codes": []
}
```

`current_state`: `ACTIVE`, `NO_SIGNAL`, `STALE`, `MISSED`, `MARKET_CLOSED`, `COLLECT_ONLY`, `RESEARCH`, `SHADOW`, `PAUSED`, `UNAVAILABLE`. HTTP 200 for domain-level absence or abstention, never fabricate default direction; 503 for backend unavailable. If no approved data: `forecast:null`, `current_state:COLLECT_ONLY`, `reason_codes:["NO_APPROVED_MODEL"]`. `valid_until` is min(target, next scheduled origin) for active records, may be null for inactive. If explicit invalidation before expiry, state stale/unavailable. Pending outcome remains pending until resolution window ends. Historical detail includes actual quote timestamps, label/return or unresolved reasons.

```json
{
  "error": {
    "code": "INVALID_RANGE", "message": "Requested range exceeds allowed maximum",
    "request_id": "example-request", "details": [{"field": "to", "rule": "max_range_days"}]
  }
}
```

Status codes 400 invalid cursor/range, 401 missing auth, 403 disallowed scope, 404 unknown/not-visible record, 409 conflict (future admin), 422 schema validation, 429 rate limited with Retry-After, 503 unavailable. Error contract normalized, no internal exception details. Pagination `{items:[], next_cursor:null, generated_at:..., filters:...}`; report cohort includes resolved/eligible/issued/accepted/unresolved denominators and artifact/version. Contract tests: JSON schema, probability null rules, timezones, money strings, access scope, cursor reuse with different filters, oversize requests, 429, empty/error states, malformed UTF-8 and replay/shadow visibility. OpenAPI diff reviewed before merge.

## 11. Frontend & UX

### 11.1 Design system and information architecture

MVP Streamlit with reusable Python UI components and HTTP client; no direct access to DB/weights. Persian RTL as default, optional English future; apply RTL only to prose/layout while financial tickers, ISO timestamps, numbers and code LTR. Use tested Persian font available/licensed locally with fallback system font; don't rely on remote font/CDN. Dark/light high contrast, compact professional analytical style, no decorative market noise. Consistent tokens: 4/8/12/16/24/32px spacing, 8–12px radius, typography hierarchy, semantic UP (green+↑+label), DOWN (red+↓+label), FLAT (neutral+label), abstention amber/neutral with reason; never color alone. Text contrast target WCAG 2.2 AA (4.5:1 normal text, 3:1 large); keyboard focus, readable tooltips and labels. Actual Streamlit limitations measured; choose accessible native controls first, no fragile CSS against internal class names. Mobile 360px+, desktop ~1280px; cards stack, chart horizontal interactions only when necessary, no entire-page overflow. Avoid false urgency, confetti or manipulative trading cues.

| View / nav | Content hierarchy | Empty/error and acceptance |
|---|---|---|
| Overview / نمای بازار | current observed gold + age, session/mode banner, main forecast probabilities & 60m target, gold chart, FX/XAU/USDT/premium, evidence, recent news | show explicit collect-only/no signal and missing cards; no fake chart or cached active signal |
| Forecast detail / پیش‌بینی | status, probabilities, origin/issue/target, threshold, model & data mode, evidence, outcome | pending/unresolved visible; explain probability vs guarantee |
| History / تاریخچه | date/model/status/outcome filters, chronological records, actual outcome, latency and source flags, export | paginate, persist filters in session, accessible table; empty not error |
| News / اخبار | newest eligible first, source and original link, source time vs first-seen, semantic type/materiality, duplicate cluster | unconfirmed claim marked, missing annotation not neutral; source outage banner |
| Performance / ارزیابی | report version, dates and cohort, benchmark comparison, log loss/Brier, confusion matrix, reliability, coverage-risk plot, sample counts, regime tables | no report → explicit pending validation; no dummy success metrics |
| Methodology / روش‌شناسی | target, units, log-return threshold, cadence, model card, source limitations, calibration and risks | publicly understandable, versioned |
| System / سلامت (operator) | source freshness, quota, worker lag, missing slots, model state and links to safe logs/runbook | redacted data, authenticated; no direct command execution |

### 11.2 Main screen wireframe (logical, not a finished visual asset)

```text
┌─────────────────────────────────────────────────────────────┐
│ DeepNull     [Market status] [Data updated] [IRR | Toman]    │
├───────────────────────────┬─────────────────────────────────┤
│ Observed 18K gold / gram  │ 60-minute forecast              │
│ Price · source · age      │ UP xx% · FLAT xx% · DOWN xx%     │
│                           │ origin · issue · target · mode  │
│                           │ validity or abstention reason    │
├───────────────────────────┴─────────────────────────────────┤
│ Historical price chart (actual only, gaps explicit)          │
│ Optional validated interval at forecast target              │
├───────────────────────────┬─────────────────────────────────┤
│ Cross-market context      │ Relevant events / news          │
│ USD · XAU · USDT · premium│ Source / time / report status   │
├───────────────────────────┴─────────────────────────────────┤
│ Latest resolved outcomes · evaluation · methodology         │
└─────────────────────────────────────────────────────────────┘
```

Price vs forecast: observed line/candles end at last actual time, no line drawn across closure; prediction marker/interval visually distinct and labeled. No interval if unsupported; never extend median as simulated path. Probabilities shown to one decimal or integer display with consistent rounding and raw exact API available; rounding display may not sum 100%, note or largest-remainder display method (no change to raw p). Forecast confidence label `بیشترین احتمال کالیبره‌شده` not `دقت قطعی`. Show threshold +/-0.2% approximately (exact log threshold in detail), session eligibility and expiry. `FLAT` = movement within threshold, `NO_SIGNAL` = not issuing forecast direction; `RESEARCH_ONLY` experimental. Source quotes indicative, not dealer bid/ask. Localized reason strings maintained dictionary, unknown code → generic message + safe code, not blank.

### 11.3 Client state and interactions

`idle/loading/success/empty/error/degraded/stale` per panel. Fetch `status` then independently load market/forecast/news; partial error not whole-page crash. Initial requests bounded timeout 3–5s, retry once transient read, backoff when offline. Refresh every 30–60s or native grid as appropriate, no full page reload on each source tick; use supported Streamlit fragment/cache primitives only after pinning version. Session state for units, filters, selected record; no secret persistence in client, cache keyed by auth scope/query, latest request not cached beyond freshness budget, error not cached as successful data. On reconnect verify current status and server clock; old card clearly stale. Cancel or ignore stale response when filters changed. Pagination and chart range selection bounded; export explicit action. Do not fetch on every keystroke. Avoid untrusted HTML, escape article titles/URLs, external links safe (http/https only); never display raw article markup. Use component formatter functions for Decimal unit conversion, Tehran datetime, status badges and null values, tested independently. UI displays exact time and relative age, not age alone. For P1 Next.js: TypeScript strict, generated OpenAPI types, server-only credentials, TanStack Query or simple fetch with request cancellation, native accessibility, no duplicated forecast business logic; preserve API contract and migrate only after owner approves measured UX need.

## 12. Security, privacy & compliance

Threat model mandatory: hostile provider/news content, SSRF, compromised dependency/model, leaked API token, unauthorized forecast/admin data, stale/replayed data, resource exhaustion, tampered bundle, invalid units and audit deletion. Follow secure-by-default, least privilege and OWASP ASVS/API Security principles as checklists, no certification claim. Source licensing and local financial publication/legal requirements to be reviewed by owner/counsel before commercial/public release; no assumption API free implies redistribution. Respect sanctions/provider access restrictions; no bypass. No customer money, credentials to broker, financial position or KYC in MVP. Explain forecasting limitations, research purpose, no guaranteed return, source attribution. Do not collect unnecessary PII; private access logs retention and deletion policy. Do not transfer private data to hosted Jev; only permitted article text/metadata and no secrets, validate external processor policy and location before approval.

| Control | Required design and verification |
|---|---|
| Authentication | MVP single-owner/private deployment bound localhost/VPN or TLS reverse proxy with approved identity/auth; authenticated gateway/service token checked at API, not merely UI. Operator role separate from read role; no default passwords. Service credentials only server-side. |
| Authorization | deny by default, scopes `read:market`, `read:forecast`, `read:evaluation`, `ops:read`, `ops:write`; no shadow exposure to regular role; admin CLI host ACL and explicit confirmation; test unauthorized access |
| Secret management | env/mounted secrets, .env ignored, redaction, rotate tokens, never log headers/query keys or place secrets in URLs, CI secrets scan |
| SSRF & crawling | allowlist hosts/schemes, DNS resolve/verify destination IP, block loopback/private/link-local/multicast/cloud metadata incl IPv6 and mapped IPv4, validate each redirect and actual connect target against DNS rebinding, egress firewall/proxy where feasible, no credentials forwarded across hosts; cap body/redirects/time/decompression; no file:// |
| Prompt injection | external content untrusted text; Jev fixed schema/questions, no tools/commands from article, output strictly validated; model never controls policy or system commands |
| Supply chain | uv lock, model hash/revision/license, reviewed remote code only, SBOM, dependency/image scan, native safe serialization; no untrusted pickle, no arbitrary checkpoint path |
| Runtime | nonroot containers, read-only filesystem where feasible, tmpfs for temp, drop capabilities, resource limits, no privileged/socket mount, private DB network, TLS on remote, controlled egress |
| DB | parameterized SQL, restricted roles, no publicly exposed port, backups encrypted/restricted, append-only ledgers, migrations separate; validate range/units at boundary |
| Abuse | per-IP/token bounded rates (initial 60 read/min per principal, tune by load), query caps, request body caps, timeout, 429, no arbitrary export/filter SQL |
| Audit | source config/approval, pause, model activation/rollback, quota change recorded actor, reason, time and digest; immutable event log, restricted access, redact PII |

Critical security defects block release. High-severity issues block unless independent review documents narrow mitigation, expiry and owner approval; never waive credential exposure, access-control or leakage issues. Verify crawler defenses with test server redirect/private IP/DNS tests, oversized archive, malicious HTML, malformed news JSON and secret scan. Review applicable licenses/attribution for models, data, chart/font/UI dependencies; legal terms are unresolved until verified.

## 13. Performance & reliability

Initial budget proposals for 4 vCPU, 8 GB RAM, 50 GB SSD; actual hardware/latency/coverage not measured. Optimize correctness before latency, then throughput. CPU-only core, optional foundation model off by default. Measure core-only and optional profiles separately; no performance claim without dataset/hardware/load parameters.

| NFR | SLO / budget (proposed) | Test |
|---|---|---|
| NFR01 issuance | p95 <30s from eligible cutoff; hard cutoff deadline configured; separately report missed slots and input lag | replay + prospective worker timing, no excluding failed jobs silently |
| NFR02 API latency | p95 <250ms read latest/detail under 10 concurrent clients, 5 req/s aggregate for 10 min, warmed data, same host/network noted; history/export measured separately | repeatable load script, error <1% excluding intentional 4xx |
| NFR03 memory | whole service peak <6.5GB on 8GB host during normal collection/read/forecast; training separate and bounded | 24h soak RSS/cgroup metrics, no OOM |
| NFR04 availability | ≥99% eligible-session read-service availability initial internal target; market data quality separate | synthetic checks over actual sessions, downtime denominator |
| NFR05 freshness | core source within validated configured age; ≥95% eligible slots fresh goal | source audit and prospective report |
| NFR06 storage | alert at 70%, critical at 85%; stop optional backfill before disk exhaustion, preserve ledger | capacity simulation and retention/restore |
| NFR07 recovery | RPO ≤24h, RTO ≤2h initial target; owner decides stricter needs | timed backup restore and replay reconciliation |
| NFR08 data integrity | 0 known leakage, unit ambiguity, duplicate published slots or synthetic target in real dataset | critical property/integration tests |
| NFR09 cost | $0 mandatory paid external API; explicit monthly cap for optional model/search | configuration/budget tests and actual cost ledger |
| NFR10 UI | responsive at 360/768/1280px, primary information accessible; first view target <2s on local warm deployment | browser test with measured network/CPU, keyboard/contrast |

Performance tactics: reuse HTTP sessions and DB pools, batch insert, covering indexes after EXPLAIN, keyset pagination, Polars vectorized/lazy operations, projection/predicate pushdown Parquet, avoid recomputing full history each cycle, incremental feature windows only if parity test, cache deterministic immutable snapshots by digest, precompute evaluation aggregates, keep latest read small. Load model once and warm; no per-request model execution, GPU/ONNX/quantization only with measured accuracy parity and benefit. Restrict threads and optional model footprint. Avoid premature distributed cache/queues. Track ingestion lag (available-event), parse lag, slot queue wait, feature/inference/calibration/DB commit duration, issue delay, API p50/p95/p99, row counts, peak RSS/disk/CPU and optional cost. Backpressure: stop optional crawls/enrichment/backfill first, cap pending tasks, retain core collection/forecast if safe, abstain on stale, no infinite retries. Degradation behavior and source outage must be explicit, not disguised as successful data.

## 14. Engineering rules & verification

### 14.1 Non-negotiable development policy (AGENTS.md contract)

1. Read this spec, repository, Git status, ADRs and ledger before modifying code. Do not assume empty repo unless confirmed. Each task has ID, dependency, owner, files, acceptance tests, evidence, commit SHA, status and blocker. No destructive git operations; no force push, secret exposure or overriding another agent's edits.
2. Implement smallest vertical slice; YAGNI, KISS, DRY only when real repetition, SOLID where meaningful; no general-purpose framework building. Domain pure, ports at external boundaries, type hints for public functions, explicit timezone/units, validated Pydantic boundary, no mutable global state. Avoid hidden I/O, broad exception swallowing, arbitrary sleeps and unbounded loops; use explicit timeout and cancellation.
3. No fake production data, placeholder success, hardcoded metrics/confidence, fixture mode disguised as live, synthetic targets, lookahead or invented provider capability. Mark blockers precisely and continue only independent work. No claiming gate/test passed without actual exit code/artifact. Never weaken a failed test/threshold to achieve a green check without legitimate reviewed change.
4. Unit/feature schema changes versioned; API schema reviewed; migration with rollback strategy, no destructive defaults; exact lockfile committed, dependency addition justified, licenses checked. Model or provider integration behind disabled flag until approved. Tests included in same PR; no TODO for P0 safety invariants. No committed raw restricted data, credentials, huge weights or private keys.
5. Every PR runs `ruff format --check`, `ruff check`, `mypy` (strict domain/application), pytest, coverage, dependency/secret scans, relevant DB and schema tests. CI CPU-only deterministic fixtures, no external data/key needed; actual provider smoke tests separated and permissioned. Pin CI actions to reviewed immutable revisions where feasible. Protect main; review and merge only after passing gates. Use small commits with task ID and clear intent.
6. Separate development, test and production settings/DB/artifacts; fixture source IDs and manifests marked; forbid production startup if fixture mode enabled. Never run tests or backfill destructively on prod. Do not auto-enable paid service, public exposure, model promotion or external writes. Use explicit owner approval, audit and dry-run where supported.
7. Code review by independent role for data leakage/ML, architecture, security and operations; no multi-agent runtime. Agents may parallelize independent tasks in isolated worktrees with file ownership, contracts frozen by lead; serial shared migrations. If no separate agents available, separate review pass and owner sign-off. Agent cannot independently certify financial predictive skill from fixtures.

### 14.2 Test matrix and acceptance evidence

| Test IDs | Coverage | Key assertions / failure cases |
|---|---|---|
| T01–T04 | unit/domain | IRR/TMN ×10, Decimal precision, XAU ounce/purity, UTC/Jalali parsing, class threshold boundary, probability simplex incl NaN/Inf/ties |
| T05–T09 | property/leakage | modify/add all future quotes/news, revisions, normalization, target windows; earlier features/hash unchanged; no train/test label overlap; offline/online parity |
| T10–T13 | provider contract | recorded lawful fixtures, missing field/schema change, 429 Retry-After, timeouts, SSE disconnect, duplicate payload, unit conflict, invalid ZIP/body |
| T14–T19 | DB integration (real ephemeral Postgres) | migrations blank+upgrade, constraints, duplicate ingest/watermark transaction, revision ordering and as-of query, two workers lease/fencing, atomic slot final and active pointer CAS |
| T20–T23 | ML | deterministic fixture training smoke only, correct class order/calibration, native serialization/checksum, fold manifest and metrics formula/denominator |
| T24–T28 | policy | stale/core missing, optional unavailable fallback separately approved, closed/unknown session, deadline, low confidence/margin, drift, pause mid-inference, corrupt bundle |
| T29–T31 | outcome/replay | exact horizon/tolerance, base no future, pending/unresolved not FLAT, late correction lineage, no replay→live contamination |
| T32–T36 | API contract/security | auth scopes, hidden shadow, valid schema/time/units, pagination/filter cap, errors, 429, export formula escaping, no outbound calls |
| T37–T40 | news security | SSRF/private redirects/rebinding, malicious article text, invalid Jev distribution, cache context/timestamp, cap and circuit break; no future cluster leakage |
| T41–T44 | UI | RTL/responsive/keyboard, stale/empty/error and collect-only states, visible units/time and explicit probability, pending history, no fake interval |
| T45–T49 | e2e/chaos | fixture poll→DB→features→forecast→API→outcome; restart duplicate, DB restart, missing source, disk pressure, graceful shutdown, rollback and backup restore |
| T50–T52 | performance | defined API load, 24h soak, worker deadline/queue and memory under optional failures |
| T53–T55 | research evidence | source audit real samples, locked holdout report and paired CI, prospective shadow report; independent review |

Line coverage ≥80% core, ≥90% critical availability/labels/quality policy, branch coverage of all abstention reasons and state transitions; numeric coverage is minimum, not proof. Fixtures tiny, deterministic, lawful, clearly named; use Hypothesis/property tests for boundary inputs and causality. DB integration uses actual Postgres, not SQLite substitute. E2E test offline, provider smoke separate with permissions. Frontend tests may use Streamlit AppTest and browser automation where supported by pinned stack; verify layout screenshots and keyboard manually/automated. Performance test scripts versioned with dataset size, hardware, software versions and pass/fail threshold. CI matrix core-only first, optional profile smoke separately. No mocking critical DB transactional correctness or leakage semantics.

### 14.3 Definition of Done

Feature is DONE only if requirement ID and acceptance criteria met, implementation readable/typed, unit+integration/contract tests pass, no new critical risk, migration/config/model manifest reviewed, docs updated, observability and failure handling verified, actual test commands and artifacts recorded, reviewer approval. `BLOCKED` records specific missing input and independent work allowed. Release gate status not same as code task status: `RESEARCH_ONLY` legitimate product outcome if validation fails. Record `git_sha`, dataset/config/model hashes, command, UTC time, exit code, report path and reviewer. Proposed gate format:

```yaml
phase: P03
requirements: [F10, F11]
status: BLOCKED # PASS | FAIL | BLOCKED | RESEARCH_ONLY
commit_sha: null
evidence: []
commands: []
blockers: ["real domestic intraday history not yet verified"]
reviewer: null
next_action: "run lawful source probe and audit"
```

## 15. Deployment & operations

### 15.1 Compose topology and environments

`db` Postgres supported pinned major (16+ candidate, test migrations); persistent encrypted/secured host volume, healthcheck, no public port. `worker` internal network + approved outbound, mounts data/artifacts, resource limits and restart policy, nonroot. `api` internal network, read-only DB role, readiness, no model packages, no provider egress required. `dashboard` optional profile, API-only internal HTTP, binds localhost or behind TLS proxy with approved auth. Optional reverse proxy terminates TLS and denies `/internal`; no mandatory Nginx if local. Build multi-stage minimal images, pin base image digest after compatibility check, separate core/inference/dashboard extras; `uv sync --locked` and image scans. Training `docker compose run --rm`/CLI separate profile not automatically started; avoid competing for live CPU/RAM. Config separation dev/test/staging/prod, production secrets mounted, staging collect-only. No `latest` tag deployments. Restart policies bounded with health alert; never restart endless failed model without pause.

Deploy sequence: verified backup + migration plan → pull/build signed/checksummed artifact/image → migrate with dedicated role → boot collect-only/readiness → smoke test source/units and query → load approved shadow bundle → run prospective gate → explicit publication approval. Single-host rolling restart or brief maintenance acceptable initially; no blue-green infra unless downtime requirement warrants. Rollback previous compatible image/config and entire approved model+calibrator+policy pointer; DB destructive rollback requires tested restore, never blindly reverse. API read service can remain available during model rollback with clear state. Store last compatible release manifest and runbook. No public SaaS before legal/data/license/security gate.

### 15.2 Observability and alerting

Structured JSON logs UTC, request/job/run/slot/forecast IDs, component, level, error code, duration, sanitized details. No article full text, tokens, private URLs/headers in logs. Metrics counters/gauges/histograms low-cardinality labels (asset/source/status/model family; avoid raw IDs, article URLs, dynamic user labels). `ingest_success_total`, `source_age_seconds`, `source_conflicts_total`, `scheduled_slots_total`, `missed_slots_total`, `forecast_status_total`, `issuance_latency_seconds`, `queue_depth`, `inference_seconds`, `outcome_resolution_total`, `model_drift`, `api_request_duration`, `db_pool_in_use`, `disk_used_ratio`, `jev_billed_tokens`, `jev_cost_estimate_usd`. No mandatory Grafana/Prometheus stack; expose endpoint + logs and lightweight alert runner or existing monitoring. Thresholds based on validated source cadence; critical stale core input, severe unit conflict, missing model, disk≥85%, DB unavailable, repeated missed slot, budget exceeded, sustained mature performance degradation. Alert dedup/cooldown and escalation to operator; alerts are not trade advice. Optional Telegram/notification channel after approval. Dashboard last known health explicitly timestamped.

### 15.3 Backup, recovery, maintenance and runbooks

Daily consistent DB backup (pg_dump or approved physical strategy), artifact/config/calendar manifests snapshot, encrypted off-host copy where lawful, hash and retention documented; secrets backed up separately securely. Verify restore to isolated environment monthly or before release, measure RPO/RTO, compare rows/manifest integrity and restore model pointer. Proposed 7 daily +4 weekly +3 monthly retention subject to rights/cost; no deletion of required reproducibility artifacts silently. Quarterly dependency/license review or on vulnerability notice. Drift review daily/weekly after enough matured labels, retrain offline when sustained degradation/new data; new dataset/holdout and shadow gate, no continuous retraining or auto-promotion.

| Incident | First response | Recovery condition |
|---|---|---|
| Primary gold feed stale | abstain, mark source degraded, keep collection/retry bounded | fresh valid canonical quotes + session confirmed |
| FX unit mismatch/conflict | quarantine and pause affected signals | verified unit mapping, source correction and quality review |
| Jev outage/budget | circuit open, validated market-only fallback or abstain | cost/access restored and adapter health; no old annotation backdating |
| DB unavailable | readiness 503, no new forecast, bounded restart | DB consistent, migrations correct, reconcile missed slots and leases |
| Corrupt bundle/drift | pause, rollback only compatible approved bundle | checksum/schema and model gate satisfied |
| Disk pressure | stop optional backfill/crawl, alert, safe retention | space below warning and integrity checks |
| Credential leak | revoke/rotate, restrict access, review logs/audit | verified new credentials and incident report |

## 16. Implementation roadmap

Sequential gates; parallel only independent tasks after shared contracts frozen. No arbitrary timeline estimates. Each task implementation and acceptance evidence linked to ledger. P06/P07 optional integration experiments may be marked rejected/blocked without blocking simpler product; P02/P03/P04/P08/P10 validation cannot be waived for validated signals.

| Phase | Deliverables and ordered tickets | Gate / evidence |
|---|---|---|
| P01 Foundation | DN-001 repo+lock+CI+AGENTS; DN-002 domain/time/config; DN-003 DB migration + Compose + API health; DN-004 fixture ingest/read slice | G1 fresh clone, lock install, lint/types/test, real DB migration/roundtrip, health; no real signal |
| P02 Data acquisition | DN-005 registry and read-only probe; DN-006 PriceDB/Git snapshot import; DN-007 domestic live collector and XAU/FX adapters; DN-008 source audit/co-coverage/start live | G2 real target/symbol/unit/rights/cadence verified, manifests and label feasibility; if insufficient collect-only |
| P03 Causal dataset | DN-009 append-only revisions/watermarks; DN-010 calendar/bar/quality; DN-011 as-of features/labels; DN-012 immutable Parquet and split manifest | G3 deterministic idempotent build, future mutation/units/session tests, real labels sufficient for research |
| P04 Core prediction | DN-013 controls; DN-014 CatBoost E01/E02; DN-015 walk-forward metrics/replay; DN-016 artifact and parity | G4 real comparative report, no leakage, reproducible run; no skill → research-only |
| P05 News intelligence | DN-017 RSS/GDELT/authorized search; DN-018 safe fetch+dedup+rules; DN-019 aggregate causal event features E03 | G5 security/availability/rights tests and comparative report or documented missing history |
| P06 Jev | DN-020 verify vendor access/license/schema/pricing; DN-021 optional adapter/cache/quota; DN-022 bilingual semantic benchmark + E04 | G6 cost/runtime and downstream evidence; disabled if no gain/access |
| P07 Foundation challengers | DN-023 frozen Chronos adapter; DN-024 Kronos conditional; DN-025 benchmark E05–E07 and resource profile | G7 model-specific data/license/parity + incremental gain; reject if inconclusive |
| P08 Calibration & selection | DN-026 temporal calibration; DN-027 deterministic policy and fallback; DN-028 final holdout and independent review; DN-029 registry/activation | G8 frozen report, uncertainty, calibration, policy tests, approve shadow only or research-only |
| P09 Product & serving | DN-030 scheduler/leases/ledger; DN-031 REST/OpenAPI; DN-032 frontend views and localization; DN-033 outcome/history/export; DN-034 auth/metrics/E2E | G9 fixture and actual provider evidence separate; UI/API acceptance, outage/restart/access tests |
| P10 Release | DN-035 staging, load/soak/security; DN-036 backup/restore/rollback; DN-037 prospective shadow; DN-038 owner release review and handoff | G10 published only if evidence and rights/security pass; else collect/research with clear status |

### 16.1 First executable sprint (highest priority)

- Inspect repo if any; create `AGENTS.md`, task ledger, ADR 001–010, lock compatible dependencies, minimal Compose/DB, health and tests. Do not download all model weights at this point.
- Probe PriceDB actual symbols and timestamps with lawful bounded sample; inspect Git history source records vs commit timestamps; probe current domestic gold/FX provider and Dukascopy separately. Document exact blocked endpoint/access/rights; no credential invention. Produce `artifacts/reports/source-audit.json` and data dictionary.
- Start verified continuous capture (if credentials available) independent of ML. Determine supported native grid and one-hour valid labels/non-overlap count. Stop neural integration until evidence justifies. Deliver working collect-only UI/API slice and a decision whether real training can start.

### 16.2 CLI and reproducibility contract

Commands below are implementation targets, not already executed commands. Implement help, explicit config, typed input, exit nonzero on failure, dry-run for risky operations, machine-readable evidence. No hidden network on `make check`.

```bash
make bootstrap
make check                 # format/lint/type/test/security
make up                    # core services, collect-only
make migrate
uv run deepnull --help
uv run deepnull sources probe --config configs/defaults.yaml
uv run deepnull data backfill --source pricedb --from 2023-08-15
uv run deepnull data audit
uv run deepnull features build --grid verified
uv run deepnull benchmark run --suite core --split dev
uv run deepnull benchmark run --suite news --split dev
uv run deepnull benchmark run --suite foundation --split dev
uv run deepnull calibrate --run-id RUN_ID
uv run deepnull benchmark confirm --bundle BUNDLE_ID
uv run deepnull replay --bundle BUNDLE_ID
uv run deepnull registry promote --bundle BUNDLE_ID --stage shadow --reason REVIEW_ID
uv run deepnull serve-check
uv run deepnull ops pause --reason INCIDENT_ID
uv run deepnull registry rollback --bundle PREVIOUS_ID --reason INCIDENT_ID
```

## 17. Release & handoff

### 17.1 Risk register / owner decisions

| Risk | Severity | Mitigation / release effect |
|---|---|---|
| Authentic intraday domestic gold history missing or inadequate | critical | source probe/live collect; cannot validate 60m on daily or theoretical data |
| FX and gold misalignment / ambiguous rial vs toman | critical | explicit units, as-of join, real samples, quarantine; block signals |
| Data leakage and model pretraining overlap | critical | causal availability, temporal splits, prospective shadow, independent review |
| Regime changes, low predictive skill | high | calibration/drift, abstention, simpler champion, no guarantee; research-only if failed |
| Jev unavailable from deployment region, terms or low Persian quality | high for optional feature | disabled by default; local rules; no bypass; measured ablation |
| News rumors/duplicate bias | high | actual corroboration provenance, causal clustering, uncertainty, no direct trade policy |
| Data redistribution or public financial publication restrictions | high | rights/legal review; private research default; commercial release blocked until approved |
| Limited CPU/RAM/storage | medium | core-only, bounded compute, profile and reject costly model |
| User misinterprets confidence as certainty | high | UX copy, reliability reports, usability test, no BUY/SELL labels |
| Scope creep | medium | P0/P1/P2 boundaries, ADR for new dependency, no speculative infrastructure |

Decisions requiring owner confirmation before relevant gate: private pilot vs wider access; precise source/provider choice and rights; native cadence and source freshness; frozen label threshold/tolerance and evaluation acceptance thresholds/sample sizes; deployment region/hardware; Jev budget and data processing; brand UI/colors and eventual pricing. Defaults above are proposed for developer kickoff, not market evidence or approvals. Changes tracked via ADR and versioned config; no changes to holdout criteria after inspecting it. Public/legal requirements depend on actual jurisdiction and business model; this specification is not a legal opinion.

### 17.2 Final release checklist

- [ ] P01–P10 task ledger and gate decisions with actual evidence; optional rejected components removed/disabled.
- [ ] Source catalog actual access, schema, timestamp/units, cadence, terms, provenance and coverage; verified data manifests.
- [ ] Reproducible clean install, lock, migrations, Compose, health, backup+restore and rollback runbook.
- [ ] All P0 feature acceptance, API OpenAPI schema and UI states, RTL/mobile and privacy verified.
- [ ] No leakage, no fake target/metrics, class/expiry/abstention semantics consistent across DB, API and UI.
- [ ] Independent chronological holdout and prospective evidence, benchmark/uncertainty/calibration/coverage, owner approval before PUBLISHED; otherwise explicit collect-only/research.
- [ ] Security/access/SSRF/secret/dependency scan and load/soak evidence, SLO actual results, unresolved issues documented.
- [ ] README quickstart, AGENTS.md rules, source and data card, feature dictionary, model card, API examples, threat model, ADRs, operations and incident runbooks, release notes.
- [ ] Product pilot instrumentation and comprehension tests; legal and rights review before monetization.

### 17.3 Traceability and reference inventory

Internal sources read for this revision:
- `DEEPNULL_ENGINEERING_MASTER_ROADMAP.md` (A, 633 rendered lines): lean architecture, data/causality, baseline, source audits, policy, operations and gates. Its JEPA stage is superseded and removed.
- `DeepNull_Engineering_Master_Roadmap (1).md` (B, 826 rendered lines): economic decomposition, data/schema and metrics, independent holdout, detailed operational requirements, UX. Mandatory Redis/Next.js/MLflow and JEPA stage are superseded.
- `DeepNull_Final_Engineering_Roadmap_v2.md` (V2): authoritative prior architecture and decisions; CatBoost-first, single horizon, log-return, optional Jev/Chronos/Kronos, Streamlit, 30-session shadow and low-cost operational policy. V3 extends with PRD, relational schema, detailed API/UX/security/testing and engineering acceptance; does not introduce mandatory model or infrastructure.
- Conversation decisions: user explicitly removed JEPA, requested maximum performance with minimum complexity, wanted 60m Iran gold, live news/web intelligence and a complete product/technical handoff. New feature IDs, business tiers, UX requirements, specific DDL/API/NFR targets and testing contracts are V3 design proposals, not prior measured facts.

Provider/model docs to verify during implementation (references, not access certification):
- TypeSafe: https://typesafe.ai/blog/introducing-system-one-models-and-jev ; https://docs.typesafe.ai/models ; https://docs.typesafe.ai/model-jaggedness ; https://docs.typesafe.ai/cookbooks/autoresearch_feature_discovery ; https://docs.typesafe.ai/legal
- Chronos: https://huggingface.co/amazon/chronos-2 ; Kronos: https://huggingface.co/NeoQuasar/Kronos-mini ; https://github.com/shiyu-coder/Kronos
- Candidate market and news sources: section 5.1. Exact data/API availability, licenses and account restrictions remain unverified in this specification.

**Final instruction to coding agent:** implement P01 and P02 first; record facts instead of assumptions. Do not expand infrastructure or activate optional Jev/TSFM until their value is proven on comparable causal evaluation. Keep deployment useful in collect-only mode. The definition of success is a reproducible, trustworthy, resource-efficient and evidence-backed probabilistic intelligence product, not a larger model or an impressive but unverified accuracy number.
