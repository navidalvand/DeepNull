# DeepNull

CPU-first probabilistic intelligence and forecasting platform for the Iranian gold market, combining causal market data, machine learning, news intelligence, calibrated predictions, and auditable evaluation.

**Engineering preview, not a financial signal.** The default deployment runs in `COLLECT_ONLY` mode. No provider, trained model, or signal is approved. The offline fixture profile is explicitly synthetic and isolated; authentic mode does not silently substitute fixture quotes.

The [V3 specification](docs/specifications/DeepNull_Master_Product_Engineering_Specification_v3.md) is authoritative; the [V2 roadmap](docs/specifications/DeepNull_Final_Engineering_Roadmap_v2.md) supplements it. See [task ledger](docs/task-ledger.md), [verification](docs/verification-report.md) and [blockers](docs/blockers.md). The [data card](docs/data-card.md), [feature dictionary](docs/feature-dictionary.md) and [model card](docs/model-card.md) distinguish verified fixture behavior from blocked authentic use.

The public source repository also includes [verified public macro data samples](docs/public-data/README.md). They are auxiliary only and not loaded by the application. Neither upstream vendor snapshots nor private testing artifacts are published.

## Local/private development

Requirements: Python 3.12, uv, Docker Engine 28+ with Compose v2, and Make. Never expose the local API or dashboard directly to the internet.

```sh
make bootstrap       # generates local secrets; installs locked packages and test image
make check           # offline static checks, coverage and disposable real PostgreSQL tests
make up              # authentic collect-only; no live source is currently admitted
uv run --locked deepnull serve-check
make dashboard-up    # optional, at http://127.0.0.1:8501
make down            # retains volumes
```

Read service: `http://127.0.0.1:8000`. Health checks need no token; versioned read routes require the locally generated read token. Never expose the operator token to dashboard clients or log either token. OpenAPI is available at the authenticated API's `/openapi.json`.

```sh
make fixture-up      # separate Compose project and database, at http://127.0.0.1:18000
uv run --locked deepnull serve-check --url http://127.0.0.1:18000
make fixture-dashboard-up  # separate Persian dashboard at http://127.0.0.1:18501
make fixture-archive       # optional fixed-date synthetic archive; idempotent
make fixture-down
```

Use the [fixture acceptance walkthrough](docs/fixture-acceptance.md) to check the UI, API and archived outcomes. See `uv run --locked deepnull --help` for available engineering tools. This is not an approved release; additional CLI/API contracts are tracked in the ledger.

The optional fixture archive is intentionally from January 1, 2000, not recent history. Use the UTC range `2000-01-01T00:00:00Z` through `2000-01-01T06:00:00Z` (exclusive) when retrieving it. Its three records deliberately distinguish pending, unresolved and resolved synthetic outcomes; none is a signal. New `.env` files include a dedicated cursor key. Existing installations can leave it unset or configure a separate 32-byte random key as 64 hex digits to enable continued pages. Never reuse read or operator tokens.

## Archive preflight (research development)

```sh
uv run --locked deepnull sources probe --config configs/defaults.yaml
uv run --locked deepnull data audit
uv run --locked deepnull data backfill --source pricedb --input ./permitted-history.json --from 2023-08-15
```

These workflows report rights, provenance, coverage and input checks without writing market observations or starting background collection. The archive validator reads a user-supplied local file, reports metadata only, and does not establish historical first availability. The optional `sources probe --source standard-bullion --live` performs one bounded public check; it is not ingestion or source admission. It may fail closed when a deployment network does not allow access.

## Offline fixture benchmark

This verifies the software on a synthetic fixture only. It never writes a serving model or scores the locked holdout. Use a clean checkout and keep both output files private.

```sh
WORK_DIR=$(mktemp -d)
REVISION=$(git rev-parse HEAD)
uv run --locked --extra ml deepnull features build --grid verified --fixture \
  --artifact-root "$WORK_DIR" --code-commit "$REVISION" > "$WORK_DIR/dataset.json"
DATASET_ID=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["dataset_id"])' "$WORK_DIR/dataset.json")
uv run --locked --extra ml deepnull benchmark run --suite core --split dev --fixture \
  --artifact-root "$WORK_DIR" --dataset-id "$DATASET_ID" --code-commit "$REVISION" \
  > "$WORK_DIR/benchmark.json"
```

To verify calibration and issue a distinctly dated synthetic replay, keep using that same fixture directory and code revision:

```sh
RUN_ID=$(python3 -c 'from hashlib import sha256; import pathlib,sys; print(sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest())' "$WORK_DIR/benchmark.json")
uv run --locked --extra ml deepnull calibrate --fixture --run-id "$RUN_ID" \
  --report "$WORK_DIR/benchmark.json" --artifact-root "$WORK_DIR" \
  --dataset-id "$DATASET_ID" --code-commit "$REVISION" > "$WORK_DIR/calibration.json"
BUNDLE_ID=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["reproducibility_sha256"])' "$WORK_DIR/calibration.json")
uv run --locked --extra ml deepnull replay --fixture --bundle "$BUNDLE_ID" \
  --synthetic-start 2025-01-15T08:00:00Z --run-id "$RUN_ID" \
  --report "$WORK_DIR/benchmark.json" --artifact-root "$WORK_DIR" \
  --dataset-id "$DATASET_ID" --code-commit "$REVISION" > "$WORK_DIR/replay.json"
```

The replay uses a later, separate synthetic cohort and records the matured synthetic outcome. It does not read holdout outcomes, install a serving bundle, change publication mode or measure market performance.

To compare market-only and synthetic rule-based news on the same development folds, run the [fixture news benchmark](docs/runbook.md#matched-synthetic-news-benchmark) against the same pinned fixture dataset. Neither benchmark can score authentic data before admission. Foundation model commands report their verification gates; they do not return simulated results. See [optional experiments](docs/optional-experiments.md).
