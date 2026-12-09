# DeepNull data card

**Current scope: `COLLECT_ONLY`.** The isolated `FIXTURE` profile is usable for software acceptance. No authentic point-in-time dataset, provider, market calendar, forecast model, or signal is admitted. Missing authentic prices are shown as missing, not filled with fixtures. The [market catalog](data-catalog.md), [news catalog](news-source-catalog.md), and [blockers](blockers.md) distinguish observed evidence from unresolved access and rights.

## Target and inputs

| Asset | Canonical unit | Role |
|---|---|---|
| `GOLD_18K_IRR_PER_GRAM` | `IRR_PER_GRAM` | Only admissible forecast target: an observed domestic 18K benchmark. |
| `USD_IRR_FREE` | `IRR_PER_USD` | Free-market USD, not an official rate or a USDT quote. |
| `XAUUSD_USD_PER_TROY_OZ` | `USD_PER_TROY_OZ` | Global XAU/USD auxiliary; an indicative quote is not an executed trade. |
| `USDT_IRR` | `IRR_PER_USDT` | Exchange-specific optional auxiliary. Not a substitute for free-market USD. |

Money starts as exact `Decimal`; valid canonical quotes fit `NUMERIC(30,10)`. Convert only an explicitly declared compatible toman price: **1 toman = 10 Iranian rials**. The theoretical `XAUUSD × USDIRR_FREE × 0.75 ÷ 31.1034768` is a derived 18K reference, never a domestic market observation or fill for a missing label. UTC is used for storage and evaluation; Persian displays use `Asia/Tehran`.

## What is actually available

- **Offline fixture dataset.** The deterministic generator creates eight synthetic UTC sessions, January 2–9, 2025, using `fixture:gold`, `fixture:usd` and `fixture:xau`. It writes **104 feature origins and 104 resolved fixture labels** on a 30-minute grid, from January 2 at 08:30 UTC through January 9 at 14:30 UTC. This is a fixed QA scenario, not historical coverage. It does not contain USDT, paid/vendor data or authentic training evidence. Early lookback values can be null even when their labels resolve.
- **Isolated application fixture.** The current-quote demo and the optional January 1, 2000 archive are separate from the 2025 offline fixture dataset. The archive demonstrates pending, unresolved and resolved synthetic outcomes on `NO_SIGNAL` records, not historical trading signals. The [fixture runbook](runbook.md#operator-csv-in-the-isolated-fixture-preview) documents the separately authorized fixture operator CSV; this is not raw market data export.
- **Authentic candidate sources.** PriceDB, Hesabdari and direct TGJU research share TGJU lineage; they are not independent corroboration. Archive event time or Git commit time is not evidence that a quote was available at an old cutoff. Daily archives and carried-forward prices cannot validate an hourly domestic target; derived gold and USDT cannot replace it. XAU and news candidates have separate permitted-use checks. Use the catalogs for actual probe details and limitations; no sample implies permission to store, train, export or continuously collect.

## Reproduce and inspect the fixture

Use the [offline fixture workflow](../README.md#offline-fixture-benchmark) from a locked, private checkout. The `features build --grid verified --fixture` command writes one local immutable dataset; the `verified` option does not admit real data. `deepnull data audit` is an offline inventory of the [checked-in source policy](../configs/sources.yaml). Its current result is `BLOCKED_FOR_1H_VALIDATION`: `REQUIRED_SOURCES_NOT_ADMITTED` and `ALIGNED_POINT_IN_TIME_DATASET_NOT_VERIFIED`. It does not access providers or test reachability.

The dataset lives under `<artifact-root>/features/fixture/dataset=<dataset_id>/`. Its `manifest.json` pins the code revision, fixture mode, calendar/feature/label/cutoff policy versions and hashes, availability policy, tolerance, source group and rights identifiers, stable feature order, row and timestamp bounds, and file hashes and sizes. It can carry named frozen split metadata; the fixture benchmark separately freezes development, calibration and sealed holdout boundaries. `dataset_id` hashes the canonical manifest bytes. `features.parquet` and optional `labels.parquet` are Zstd-compressed, read-only artifacts with independently validated schemas and content hashes. Never rename a fixture directory or edit its manifest to use it as authentic input. The [feature dictionary](feature-dictionary.md) describes the exact columns.

## Rights and promotion boundaries

Fixture source records use `FIXTURE_ONLY`. An authentic dataset contract requires separately documented `PRIVATE_RESEARCH` rights, exact asset/source mapping, observed canonical benchmark, timestamp/cadence and eligible-calendar evidence, and proof that source/revision was available at each cutoff. The dataset manifest sets `export_permitted=false`; possession of an artifact or URL does not authorize redistribution. A later source or policy change needs new, versioned evidence. Retain private hashes and records according to permitted scope; do not commit raw provider data, private artifacts, credentials, or restricted news text.

Before claiming market performance, require admitted authentic inputs and a new time-ordered evaluation with distinct development, calibration and untouched holdout data. No inspected archive becomes an untouched holdout. Prospective validation must separately establish coverage, actual resolved labels and statistical evidence; its 30-session/200-non-overlapping-matured-forecast minimum is not approval. See [verification](verification-report.md) for what has actually been exercised and [V3 §7](specifications/DeepNull_Master_Product_Engineering_Specification_v3.md#7-machine-learning--evaluation) for the full acceptance rules.

The [2026-12-09 source evidence](research/source-admission-20261209.md) is not a dataset. It preserves hashes and aggregate coverage evidence, not restricted quotes or news text. This checkpoint admits zero new market observations; no statistical sample floor, class support, calendar, or genuine causal holdout was reached.
