# DeepNull — Final Engineering Roadmap v2.0

**Date:** 2026-12-09 | **Status:** proposed implementation specification; no implementation, backtest, or live validation performed.

**Mission:** maximize robust out-of-sample predictive skill for Iranian 18K gold at +60 elapsed minutes, under minimal engineering, compute and operating cost. CPU-first, local inference by default, research-only, no brokerage execution.

This specification supersedes the architectural and model-selection decisions of `DEEPNULL_ENGINEERING_MASTER_ROADMAP.md` (A, 2026-12-08) and `DeepNull_Engineering_Master_Roadmap (1).md` (B, 2026-12-09). Their data-integrity, source-rights, security and reproducibility requirements remain applicable unless explicitly simplified here. JEPA is removed from scope, not a dormant future task. Jev means TypeSafe's System One model, not JEPA.

## 1. Architecture decisions

| Area | Final choice | Rationale |
|---|---|---|
| Runtime | Python modular monolith; API + one worker + PostgreSQL | Minimal deployment and operational overhead |
| Data | PostgreSQL hot state, immutable Parquet snapshots, Polars | Auditable point-in-time reconstruction |
| ML | CatBoost multiclass first; logistic/prior/persistence controls | Local, low complexity, nonlinear tabular interactions |
| Foundation models | Frozen Chronos-2 first; Kronos-mini conditional on valid OHLC(V) | Optional challenger features, never compulsory |
| News | RSS/GDELT/approved search and social; deterministic encoder; Jev optional | External model never on critical forecast path |
| UI | Minimal Streamlit dashboard, optional separate Compose profile | Next.js deferred until product needs warrant it |
| Scheduling | Single worker; DB advisory lock, job deadlines, idempotent writes | No Redis, Celery, Kafka, RabbitMQ or distributed queue |
| Registry | JSON manifest + immutable model files + DB active pointer | No MLflow service in MVP |
| Ops | Docker Compose, structured logs, metrics endpoint, backups | No Kubernetes, mandatory GPU, Grafana stack or multi-agent runtime |
| Decisions | Deterministic quality/abstention rules | No RL, JEPA, free-text decision agent, RAG, vector database or automatic execution |

Use a supported Python version (start with 3.11 or 3.12 after dependency smoke tests), uv lockfile, Ruff, mypy, pytest, FastAPI/Pydantic, HTTPX, SQLAlchemy/psycopg/Alembic, scikit-learn and CatBoost. Torch/model SDKs are optional isolated extras. Avoid abstracting modules until multiple implementations justify it. Developer agents may work independently but are not part of the production runtime.

```mermaid
flowchart TD
  A[Market feeds] --> B[Normalize and store]
  C[News RSS and search] --> D[Dedup and structured event encoder]
  D --> B
  B --> E[Point-in-time feature builder]
  E --> F[Optional frozen TSFM features]
  E --> G[CatBoost champion candidate]
  F --> G
  G --> H[Held-out calibration]
  H --> I[Deterministic quality gate]
  I --> J[Immutable forecast ledger]
  J --> K[FastAPI and dashboard]
  J --> L[Outcome resolver and offline evaluation]
```

## 2. Target, data and output contracts

- Canonical asset: `GOLD_18K_IRR_PER_GRAM`, observed domestic benchmark quote (not dealer execution, coin, theoretical price). Use integer or Decimal on money boundaries; IRR = 10 × toman. Store UTC, display Asia/Tehran.
- Forecast origin `t`: scheduled eligible cutoff. Use only quote observations with `event_at <= t` and `available_at <= t`. For live data, availability includes actual receipt/parsing readiness. Record `issued_at` separately.
- Target exactly `t + 60 minutes` of elapsed time. Match a genuine target quote via frozen nearest eligible quote rule and tolerance (initially 5 minutes, if feasible); store actual quote timestamps and horizon error. Base quote must have been available at t. Unresolved target is not FLAT. No cross-session closures. Use exact 60m matches for sensitivity analysis.
- Resolve differing return definitions in A and B: use log return `r = log(P_target / P_base)` throughout. Initial symmetric threshold δ=0.002 log-return, a research hypothesis, not a trade threshold. UP if r > δ; DOWN if r < -δ; FLAT otherwise. `NO_SIGNAL` is policy abstention, never a fourth label.
- Research grid = verified native 30m or 60m (or finer only if authentic coverage supports it). Desired live refresh 5m only after real 5m-quality quotes/features and prospective evaluation. Do not copy coarse labels onto finer grid. Maintain separate cadence-specific bundles.
- Output contract: forecast_id, asset_id, currency, as_of, issued_at, target_at, horizon_minutes, grid_minutes, reference_price_irr, status (`RESEARCH_ONLY`, `SIGNAL`, `NO_SIGNAL`), direction (nullable), `probabilities:{up,flat,down}` (nullable), confidence (max of valid calibrated probabilities), optional return quantiles/median, quality flags, mode, evidence links, snapshot/model/calibration/policy versions, reason codes. Confidence is not certainty. Never output synthetic probabilities as live results.
- Scope only 60m in v2; defer other horizons, paths, trading decisions, portfolio simulator unless required for distinct paper research. No actual order execution.

### Economic feature hypothesis

`reference = XAUUSD * USDIRR_FREE * 0.75 / 31.1034768`

`premium = log(observed_gold / reference)`

`log_gold_return = log_XAU_return + log_USDIRR_return + Δpremium` (identity for synchronized observations with premium defined above, not a predictive or causal guarantee).

Test direct domestic return and a decomposed reference model on same origins. Keep USDT/TMN as separately identified proxy, not identical to free-market USD. Add age/spread/disagreement; no false OHLC/volume. Feature groups: causal returns, volatility, EMA gap, price/premium deviations, lagged cross-market changes, session/time to close, quality masks; RSI/ATR only where supported by actual cadence and data. Start with ~20–40 feature hypotheses, prune on development folds.

## 3. Jev design — optional structured news encoder

TypeSafe's `jev-1.14.0` (released 2026-10-14 per official docs) is hosted and not customer-fine-tunable. It answers typed Choice, Score and Noul questions; the same request may include several. It is not a numeric forecasting model. Official list price $0.042 per million input tokens; output unmetered. Launch latency claims 70–500 ms are not our regional SLA. Confirm API/account availability, payment, rights, privacy and allowed use from intended deployment region before enabling; no bypass of restrictions. No paid dependency without approval.

Pipeline: approved discovery -> fetch -> normalize Persian and English -> keyword relevance filter -> deterministic URL/hash/near-duplicate clustering -> optional Jev enrichment -> store immutable event -> aggregate as-of features. Keep full text only if authorized. Cache by normalized content hash + encoder version + question schema hash; never reuse an annotation before its actual availability timestamp in live replay. Dedup syndicated news across source groups.

Use short, atomic questions about the article content; send publication metadata plus permissible text only. Questions are not asking for exact price, confidence of final forecast, arithmetic, timestamps comparisons, factual verification without evidence, or BUY/SELL.

| Field | Type | Semantics |
|---|---|---|
| relevant_ir_gold | Noul | Whether article concerns a plausible driver of Iranian gold |
| event_type | Choice | FX policy / sanctions / diplomacy / escalation / deescalation / US macro / central bank / gold market / other / unknown |
| usd_pressure | Choice | Reported or implied USDIRR pressure: up/down/neutral/unclear |
| xau_pressure | Choice | Reported or implied XAU pressure: up/down/neutral/unclear |
| event_materiality | Score | None, low, medium, high under explicit rubric |
| report_status | Choice | Confirmed as reported / allegation / opinion / forecast / unclear; not independent fact-check |
| novelty | Choice | New development / repeat / unclear, only with eligible cluster context |

Retain raw distributions and score/confidence metadata; never interpret a vendor score as P(gold UP). Actual corroboration uses independent source provenance, not Jev's opinion. Aggregate 15/30/60/240m windows when cadence supports them: event counts, decayed semantic pressure, materiality, independent source count, staleness and missingness. Decay and weights are tuned on development only. No fixed sentiment-to-price multiplier. Keep a local keyword/event encoder as the first free candidate; optional compact local multilingual classifier only if it beats rules and has approved weights. Don't require a generative LLM or embeddings database.

Network policy: asynchronous off critical path, bounded concurrency, request timeouts, retry cap, circuit breaker, daily spend cap, token caps, explicit `NEWS_UNAVAILABLE` and source lag. Do not invent neutral scores for failure. Serve separately trained/calibrated market-only bundle if available; otherwise abstain. News annotations of old events by a modern model may encode future knowledge; compare with rule-only and prospective evidence, freeze schema/version; historical gains alone insufficient.

Illustrative cost: 1,000 unique items/day × 1,500 billed input tokens × 30 days × $0.042/1,000,000 = $1.89/month. At 10,000/day, $18.90/month under same assumptions. Real bills depend on actual tokens, pricing and access; no web search charges, tax or hosting included. $0 default when disabled. Cache and bounded quotas before approval.

## 4. Ten-phase implementation roadmap

### P01 — Foundation and vertical slice
- Initialize src-layout repository, uv lock, typed contracts, validated config, task ledger and ADRs for target, availability, model admission, Jev and security.
- Build Compose (`db`, `worker`, `api`; dashboard optional), initial migrations, API health and CLI. CPU-only offline CI, lint/types/tests/security scan. Nonroot images, no public DB port, secret env/mounts.
- **Gate G1:** fresh checkout boots, migration/rollback tested, synthetic fixture roundtrip explicitly marked FIXTURE, actual CI/test evidence.

### P02 — Authentic market data feasibility and live capture
- Probe PriceDB and its historical files/API, Talasanj, TGJU history, Iran Market JSON, Dukascopy XAU; Wallex/Nobitex for USDT. Inspect cadence, symbol/unit mapping, missingness, duplicate lineage, permissions, authentication, deployment-network access, timestamps and archive overlap. Candidate sources are not verified integrations.
- Start lawful continuous local gold/USD/XAU collection immediately. Persist raw hashes, provider timestamps and receipt times, request IDs, revisions and cursor checkpoints. Retry only transient failures; source-based rate limits.
- Deliver data catalog and audit (coverage by trading session, cadence histogram, gaps, stale rate, cross-source disagreement and label counts). Do not use daily-to-intraday interpolation.
- **G2:** verified observed domestic gold and USD/FX with timestamp and unit semantics; valid hourly labels. Proposed research floor: 3,000 eligible windows, ≥200 per class; aim ≥1,000 non-overlapping hourly outcomes and ≥200 final-test non-overlapping origins, ideally 6–12+ months. These are engineering targets, not statistical guarantees. If infeasible, collect-only or labeled research; no approved signal.

### P03 — Causal storage, features and labels
- Append-only observation/revision model; source provenance, event/availability/ingest timestamps, raw schema versions; atomic Parquet partition manifests. Tables: market_observations, news_events, ingestion_runs, forecasts, outcomes, model_registry; add bars only where genuine.
- Build as-of join with latest eligible revision, explicit source/session freshness; normalize Jalali dates and Persian digits, unit conversion and real market calendars. Never backfill future values. Separate labels and input features. Store feature schema/hash and origin IDs.
- Test perturbations to future observations/news, stale data, timezones, closures, 10× unit error, conflicting quotes and exact horizon.
- **G3:** reproducible dataset, same feature code offline and live, zero critical leakage/integrity failures, documented availability assumptions. Unknown historical availability excluded from headline test or reported separately.

### P04 — Baselines and direct local model
- Establish prior, persistence/last-price, regularized logistic and economic reference controls. CatBoost multiclass CPU candidate with bounded depth/iterations search, early stop, deterministic seeds. LightGBM only if comparison justified; no parallel stack by default.
- Chronological walk-forward development folds; purge labels crossing boundaries, embargo ≥60m + matching tolerance when needed; separate inner validation, calibration, final untouched chronological test. Freeze class order and test manifest. Fit transforms only within train folds.
- Evaluate on all common eligible origins and on non-overlapping subset. Use block bootstrap by day/session. Store per-origin predictions before resolving outcomes.
- **G4:** reproducible candidate comparison, no leakage, no invented performance. If no improvement, stay research-only and continue collection.

### P05 — News collection and free baseline
- RSS, official releases, GDELT, permitted web search and optional approved X/social connectors. Filter keywords for FX, gold, sanctions, nuclear diplomacy, geopolitics and US monetary/macro releases. No full-internet coverage claim.
- Harden fetcher against SSRF, unsafe redirects, malicious content and oversized responses; restrict egress, quotas, rights and retention. Normalize Persian/English, deduplicate clusters, timestamp first-seen. Build local keyword classifier and aggregate causal features.
- **G5:** independently tested provenance/availability and fallback, meaningful labeled bilingual audit, market-only vs rules-news ablation. If no historical news with defensible timestamps, collect prospectively.

### P06 — Jev controlled experiment
- Define `EventEncoder` protocol with local rules default and optional Jev adapter; pin model/question schema, validate response, log usage/status, maintain cache and spend limits. Keep API key outside Git; integration tests fixture-only in CI. No sensitive/proprietary or unlicensed text sent.
- Build small stratified human-labeled Persian/English set (initial target 300–500 distinct articles with double-review subset; expand if rare classes). Compare rules, Jev and any justified local model for relevance precision/recall, event macro-F1, probability reliability and impact label agreement. Test unknowns, paraphrases, reversed options, stale/duplicated news, adversarial content and outages.
- Downstream ablation on identical forecast origins: market-only vs rules-news vs Jev-news. Question engineering only on dev; use prospective shadow evidence to guard against temporal contamination. Log p95, token spend, coverage and missed material events.
- **G6:** Jev remains off unless lawful/reachable, measurable incremental skill and budget achieved. If unavailable, skip without blocking product. No live forecast depends on API call completion.

### P07 — Optional foundation-model benchmark
- Start frozen Chronos-2 (120M) using true regular time grid, related series and only known-future covariates (calendar). Use median/quantile/interval-width outputs as features; do not infer exact class probabilities from sparse quantiles.
- Test Kronos-mini (~4.1M) only where actual compatible candle/volume inputs exist; otherwise use genuine XAU candles as auxiliary inputs or skip. Kronos-small (~24.7M) only if mini evidence warrants. Pin model/tokenizer/checkpoint and verify license and compatibility. Check pretraining/eval overlap risk; prospective testing mandatory for external models.
- Use frozen model features in temporal OOF pipelines; tune only dev; cache per origin/model/input hash. Fine-tune only if clear incremental benefit and adequate data. No mandatory larger-model integrations.
- **G7:** report paired improvement, p95, peak RSS, startup time, reliability. If inconclusive, keep CatBoost alone. No model is assumed superior by name.

### P08 — Calibration, selective forecasting and champion admission
- Calibrate candidate logits using separate chronological block (temperature scaling first). Fit any stacker on strict OOF outputs only; no manual ensemble weights. Prefer one CatBoost model with approved features. Separate market-only and news-augmented bundles only when separately validated.
- Primary metric multiclass log loss; secondary Brier, macro-F1, balanced accuracy, per-class precision/recall, ECE with bin counts, selective risk/coverage and performance by volatility/session/regime. Optional quantile pinball/coverage if separate valid distribution model exists. Median is not mean; no fabricated expected return or interval.
- Suggested preregistration: candidate ≥2% relative log-loss gain vs incumbent on development folds, positive paired holdout improvement with block-bootstrap uncertainty, no unacceptable class/coverage deterioration; prefer simpler when uncertain. Initial ECE ≤0.08 and accepted coverage ≥20% are hypotheses to approve before test, not achievements. Report at fixed comparable coverage and on all valid forecasts.
- Initial abstention thresholds max calibrated p≥0.65 and top-two margin≥0.10; optimize dev/calibration only, report risk-coverage curve. Hard checks: known eligible session through horizon, fresh target/core FX, valid feature schema, approved model and calibrated finite probabilities, no severe drift/units/source conflict. Missing optional feed → validated fallback or NO_SIGNAL. FLAT is not abstention.
- Freeze candidate, calibration, feature spec and policy prior to final test. One-time final test; if used to redesign, retire it. Save native model serialization, checksums, dataset/split/code/config hashes, evaluation report and atomic active pointer. Never load untrusted pickle.
- **G8:** independent review of data/model evidence; approved for shadow only if gates pass. Otherwise maintain research-only.

### P09 — Serving and minimal UI
- Worker schedules market collection and forecast, isolates slow network work, uses bounded concurrency, deadline and DB advisory lock/idempotent unique origin/bundle key. Precompute and persist output; FastAPI never retrains, scrapes or performs remote inference in request path.
- Endpoints: `/health/live`, `/health/ready`, `/v1/forecast/latest`, `/v1/forecasts`, `/v1/market/latest`, `/v1/news`, `/v1/evaluation`, `/v1/sources`. Bound queries and authorize admin endpoints. Add outcome resolver and immutable corrections/lineage.
- Streamlit dashboard: observed price, UP/FLAT/DOWN probabilities, as-of/target timestamps, source health, optional price interval, news evidence, model comparison and calibration/coverage. Clearly separate observed and predicted values; display toman optionally; no fake examples in production.
- **G9:** complete poll → feature → forecast → persist → API → resolve pipeline with tests for duplicate job, restart, stale input, API timeout, unavailable news and invalid artifact. Collect-only mode remains usable.

### P10 — Production readiness and prospective validation
- Proposed initial deployment: 4 vCPU, 8GB RAM, 50GB SSD; measure before adding models. Target p95 end-to-end <30s after valid cutoff, read API <250ms under defined load, no mandatory GPU. Local-only models should be measured separately from remote source/network lag. Resource targets are not measured.
- Test 24h soak, bounded queues, dependency security/SSRF, secrets, TLS, backup/restore, rollback, migration compatibility, source outage, corrupt model and provider restrictions. Keep structured logs and metrics; alert on stale core sources, missed cycles, disk and degradation. Core test coverage target ≥80%, critical label/availability/policy ≥90% plus property/integration tests.
- Shadow prospective evaluation: at least 30 eligible sessions and 200 non-overlapping matured forecasts (extend for inadequate classes/statistical power). Compare frozen champion vs best baseline, report calibration/coverage/uncertainty. No trade claims from indicative quotes. If data or metrics fail, stay research/collect-only. Recalibrate/retrain offline on new versioned data; rerun gates; never auto-promote.
- **G10:** reproducible release, tests and actual evidence, documented approvals, successful restore and rollback, prospective validation or explicit blocked state. RPO 24h/RTO 2h initial targets subject to drills.

## 5. Evaluation experiment matrix (no invented metrics)

| ID | Features/model | Purpose |
|---|---|---|
| E00 | Prior/persistence/logistic/economic reference | Strong controls |
| E01 | CatBoost, observed gold only | Baseline learned model |
| E02 | E01 + observed FX/XAU/USDT/premium | Cross-market incremental skill |
| E03 | E02 + rule-based news | Free news value |
| E04 | E02 + Jev news | Semantic model value vs E02/E03 |
| E05 | Best dev candidate + Chronos-2 | Foundation-model contribution |
| E06 | Best dev candidate + Kronos-mini | Only if valid inputs |
| E07 | Small fusion of successful modules | Only if incremental evidence; no mandatory ensemble |

Compare same timestamps, horizon, splits, class boundaries and coverage. Evaluate missing-source modes separately. Model selection on dev only; final test once for selected bundle and prespecified controls. Include preprocessing costs, dependency footprint, peak memory and latency. Reject models without clear Pareto benefit. A lower log loss does not guarantee economic profitability.

## 6. Repository and execution contract

```text
deepnull/
  pyproject.toml  uv.lock  Makefile  compose.yaml  Dockerfile
  README.md  AGENTS.md  .env.example
  configs/{defaults,sources,keywords,experiments}.yaml
  src/deepnull/
    domain.py  config.py  cli.py  worker.py
    collectors/  storage/  features/  news/  models/
    evaluation/  training/  engine/  api/
  migrations/  dashboard/  tests/{unit,integration,contract,leakage}/
  docs/{adr,data-catalog.md,model-card.md,task-ledger.md,runbook.md}
  artifacts/  data/  # ignored, immutable manifests
```

Progressive CLI contracts (not existing commands):

```bash
make check
make up
uv run deepnull sources probe
uv run deepnull data backfill --from 2023-08-15
uv run deepnull data audit
uv run deepnull features build --grid verified
uv run deepnull benchmark run --suite core --split dev
uv run deepnull benchmark run --suite news --split dev
uv run deepnull benchmark run --suite foundation --split dev
uv run deepnull calibrate --run-id RUN_ID
uv run deepnull benchmark confirm --bundle BUNDLE_ID
uv run deepnull replay --bundle BUNDLE_ID
uv run deepnull serve-check
```

Every phase records task ID, dependencies, owner, acceptance criteria, commit SHA, actual commands/exit codes, artifact paths/digests, PASS/FAIL/BLOCKED/RESEARCH_ONLY and next action. Parallelize only independent work; separate worktrees if using agents. Never fabricate data access, benchmarks, tests or a gate pass. No secrets, restricted text or large weights in Git. Do not enable paid APIs or external writes without approval. Use fixture mode for independent work when actual data unavailable; do not pass real validation on fixtures.

## 7. Source traceability and open blockers

- A: `DEEPNULL_ENGINEERING_MASTER_ROADMAP.md`, lines 14–38, 116–164, 244–331, 381–471, 477–613. Retain lean deployment, source registry, causality and log-loss-first selection; replace mandatory JEPA research.
- B: `DeepNull_Engineering_Master_Roadmap (1).md`, lines 17–69, 101–117, 211–332, 334–517, 597–751. Retain economic decomposition, non-overlap evaluation, richer quality and operational gates; remove mandatory multiple models, Redis, MLflow, multi-horizon distribution and advanced UI from MVP.
- TypeSafe official: https://typesafe.ai/blog/introducing-system-one-models-and-jev ; https://docs.typesafe.ai/models ; https://docs.typesafe.ai/model-jaggedness ; https://docs.typesafe.ai/cookbooks/autoresearch_feature_discovery ; https://docs.typesafe.ai/legal . The cookbook demonstrates semantic features for CatBoost in a non-financial task; no inference of gold accuracy.
- Model references: https://huggingface.co/amazon/chronos-2 ; https://huggingface.co/NeoQuasar/Kronos-mini ; https://huggingface.co/NeoQuasar/Kronos-small .
- Candidate sources: https://github.com/margani/pricedb ; https://github.com/h-sadegh/rial-rates ; https://github.com/iran-market/iran-market.github.io ; https://github.com/montajebii/tgju-asset-history ; https://www.dukascopy-node.app/instrument/xauusd ; https://www.gdeltproject.org/data.html . Source permissions, cadence and actual coverage still need execution-level verification.
- Primary unresolved blocker: authentic domestic intraday history, synchronized USD/FX and defensible data availability. API access from deployment network, Persian Jev accuracy, model licenses/compute and prospective skill are not verified. No ROI, accuracy or SLA is established.
- Decisions made for simplification: log-return convention, single horizon, CatBoost first, Streamlit instead of Next.js, no default paid API, no mandatory neural models. Review threshold/sample/resource targets before final test.

**Start here:** implement P01 and the P02 data probe/live collector first. Do not spend engineering budget on neural adaptation or semantic encoders until actual labels and baseline evaluation are feasible. This file is the single source of truth for v2; when an experiment fails, remove its dependency rather than adding complexity to justify it.
