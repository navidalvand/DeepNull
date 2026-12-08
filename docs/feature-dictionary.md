# Feature dictionary

This documents implemented fields, not every feature proposed by V3. [Data card](data-card.md) describes the QA dataset and why authentic operation remains blocked. [Market builder](../src/deepnull/features/builder.py), [label resolver](../src/deepnull/features/labels.py), and [artifact schema](../src/deepnull/storage/parquet.py) are the implementation references.

## Market snapshot `market-v1`

`t` means the timezone-aware UTC forecast cutoff. The builder emits the following families for each explicitly requested asset. Order is lexicographic by canonical asset ID, then price, age, and ascending return windows. The four common fields follow. The persisted 30-minute fixture requests gold, free-market USD and XAU (25 feature columns in total). It does not request USDT. Supported grid arguments do not certify an authentic source's cadence.

| Feature names | Unit | Exact meaning and null behavior |
|---|---|---|
| `gold_price`, `usd_price`, `xau_price`, `usdt_price` | Respectively `IRR_PER_GRAM`, `IRR_PER_USD`, `USD_PER_TROY_OZ`, `IRR_PER_USDT` | Latest eligible canonical observation for the selected asset, exact source and cohort, subject to that source's session and freshness. Null if unavailable or invalid; unrequested assets emit no family. |
| `{gold,usd,xau,usdt}_age_seconds` | `SECONDS` | `t − event_at` of the selected observation, in elapsed seconds. Null if the corresponding price is missing; a real zero is possible. |
| `{gold,usd,xau,usdt}_return_{15,30,60,120,240}m` | `LOG_RETURN` (dimensionless) | `ln(price_asof(t) / price_asof(t−window))`. Each endpoint uses information available at its own cutoff and must belong to the same eligible source session. Null if either endpoint is missing, conflicted, stale, or cannot be matched within the session; no interpolation. |
| `economic_reference_18k` | `IRR_PER_GRAM` | `xau_price × usd_price × 0.75 ÷ 31.1034768`, computed from exact input amounts before projection to Float64. Null without both auxiliary inputs. A theory/reference feature, never a quote, label or target substitute. |
| `premium_log` | `LOG_RETURN` (dimensionless) | `ln(gold_price / economic_reference_18k)`. Null without both observed gold and the derived reference. |
| `session_elapsed_seconds`, `session_remaining_seconds` | `SECONDS` | Seconds since opening and until closing in the chosen gold session known at `t`. Both null if no known open gold session. These describe the declared calendar, not a claim that data arrived throughout the session. |

**Causal boundary.** For a point `s`, choose the latest revision per event key that was available by `s`, before checking corrected event time, quality and age. Require `event_at ≤ available_at ≤ s`, an exact source/cohort match, eligible source-specific session and sufficient freshness. An invalidating revision cannot resurrect the older revision of the same key; inconsistent eligible prices cause the affected lookup to fail closed. Strict market features use only eligible `LIVE_OBSERVED` or `PROVIDER_RELEASE` evidence. `UNKNOWN` archives and conservative timing estimates do not enter this builder. Observed mode requires versioned calendars; it never falls back to fixture bounds or a different asset/source calendar. This is an input contract, not evidence that an operational data feed exists.

### Persisted feature metadata

`features.parquet` starts with `origin_utc` (`Datetime[μs, UTC]`), `snapshot_sha256` (`String`), and `source_ids` (`List[String]`, selected source IDs in sorted order). The ordered manifest features follow as finite `Float64`; null is allowed only for a nullable field. The checked-in fixture marks its features nullable. Exact prices are preserved as decimal strings in snapshot provenance before numeric model projection. In-memory provenance also records source, event key, revision, payload digest, event and availability timestamps, and calendar version; the snapshot digest binds this evidence, emitted values, settings and absence/conflict markers. Provenance fields are not model predictors. The feature artifact contains no raw quotes, label columns or forecast outcomes.

## Separate outcome file

Labels resolve only against the pinned domestic benchmark in one eligible session, separately from feature construction. Scheduled target = `origin_utc + 60` elapsed minutes. The resolver chooses the nearest valid target observation within the configured ±5-minute default window, preferring the earlier event on an equal-distance tie. Resolution waits until target plus tolerance plus configured lateness (one additional minute in the fixture). `log_return = ln(actual_target_price / base_price)`; `UP` if greater than `0.002`, `DOWN` if below `−0.002`, otherwise `FLAT`, including the threshold boundaries. No price or label is fabricated when a target is missing, out of session, or invalid. `NO_SIGNAL` is an issuance decision, not a fourth class or a synonym for `FLAT`.

| `labels.parquet` fields | Type and meaning |
|---|---|
| `origin_utc`, `target_at`, `actual_target_at`, `label_available_at` | `Datetime[μs, UTC]`: input origin, scheduled target, matched target event, and when this exact resolved revision became known. Availability is not the event timestamp. |
| `direction`, `log_return`, `horizon_error_us` | Class `String`, finite dimensionless `Float64`, signed `Int64` microseconds (`actual_target_at − target_at`). |
| `source_id`, `base_payload_sha256`, `target_payload_sha256` | Benchmark and exact supporting observation revision payload digests, as `String`. |

Only resolved rows are written to the outcome artifact. No row means no usable resolved label in that artifact; it does not turn a pending or unresolved outcome into `FLAT`. Labels are joined by `origin_utc` only in evaluation/training and are never feature columns. The benchmark uses chronological split, purge and embargo controls; see [fixture verification](verification-report.md) and [V3 §7](specifications/DeepNull_Master_Product_Engineering_Specification_v3.md#7-machine-learning--evaluation).

## Synthetic E03 news ablation only

The [matched rules benchmark](runbook.md#matched-synthetic-news-benchmark) adds a separate synthetic vector, not market Parquet columns. For each `w ∈ {15, 30, 60, 240}` minutes, in that window order, it emits `news_coverage_complete_{w}m`, `news_coverage_partial_{w}m`, `news_clusters_{w}m`, `news_groups_{w}m`, `news_fed_policy_{w}m`, `news_gold_market_{w}m`, and `news_sanctions_{w}m`. Flags are numeric `0`/`1`; a complete window reports counts, including genuine fixture zeroes. Partial or unavailable windows report null counts, with explicit flags; both flags zero means unavailable. Groups count distinct publisher groups after deduplication, not the number of headlines. Topic counts count clusters tagged with each topic, so counts across topics need not be disjoint.

The text-free window is `(t−w, t]`. It uses visible article/annotation/revision and cluster membership evidence, not future edits or memberships; when publish time is unavailable the aggregator can use first seen, not an invented publish time. The fixture templates are generated independently of prices and labels. It does not model news pressure, make sentiment-to-price conversions, or establish any signal or skill on real news. Real news remains unadmitted as documented in the [news catalog](news-source-catalog.md).
