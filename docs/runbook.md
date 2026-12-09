# Private engineering runbook

## Startup and checks

Run `make check-static` on the exact candidate before pushing, including documentation-only changes: Ruff checks Python fenced examples in Markdown. Record a hosted preflight failure separately from the tests that did not run.

Use a private working checkout. Follow [README](../README.md) to create a generated local `.env` and start the collect-only or dedicated fixture Compose project. Keep the fixture port, volumes and DB separate. Never run the test harness against an actual deployment database. The health endpoint verifies process availability and reader role/schema attestation; it does not certify fresh or lawful market data.

- API returns **503** when role, schema, mode or connectivity is unqualified. Check migration status, intended database, read credentials and exact profile without printing DSNs or exposing ports.
- API returns **401** for missing/invalid credentials; check configured read/operator role and avoid putting tokens in URLs or screenshots.
- Authentic mode with no admitted source shows missing prices and no forecast by design. Do not copy fixture rows to “fix” it.
- Authenticated `/v1/sources` distinguishes missing monitoring from measured health. The attested database projects only its bounded internal admission facts, with `UNKNOWN/NOT_MONITORED` until genuine live monitoring evidence exists; an old backfill cannot establish freshness. A trusted `DEEPNULL_SOURCE_REGISTRY` deployment file is optionally loaded once at startup for redacted catalog metadata; it never enables a source. Deployment bootstrap does not set it or expose source URLs.
- Fixture mode is for explicit synthetic data only. It remains in COLLECT_ONLY and must never issue a live direction.
- Use `make down` to stop without dropping volumes. Do not run `down --volumes` on a deployment. Controlled fixture-only migration rollback is tested separately; use compatible app rollback or verified backup restore for real deployments.
- `make check` provisions a disjoint `deepnull_test_queue_ci` when it boots disposable PostgreSQL with Compose. For operator-provided loopback test databases, supply both `DEEPNULL_TEST_QUEUE_MIGRATE_DATABASE_URL` and `DEEPNULL_TEST_QUEUE_WORKER_DATABASE_URL` on a separate, current-schema `deepnull_test_queue_*` database. Do not share it with the ordinary lease-test queue; the fixture scheduling test deliberately leaves a due job unclaimed.

## Migration compatibility and recovery

The API read role must attest the exact runtime schema revision. For the `p09_0012` to `p09_0013` upgrade, the new API is not ready against the old schema and the old API is not ready after the new migration. Plan a maintenance window: rehearse the upgrade with a copy, verify a compatible backup, drain readers, run forward migration with the dedicated migrator, then start the matching application and verify readiness, mode, permissions, and unchanged archived outcomes before reopening traffic. Do not hide a 503 by weakening readiness or keeping mixed-version replicas in service.

The populated synthetic rehearsal preserved three old forecasts, two outcomes, and the original archived projection. A new audit note appeared only after the explicit fixture command. Reverting just that migration on a disposable fixture removes its new event table, so it is not a way to preserve newly recorded notes. The authentic-shaped database explicitly refused that downgrade; any actual deployment recovery requires an independently verified compatible backup and recovery plan. See [the recorded rehearsal](verification-report.md) for what was and was not tested.

## Backup verification

Start with a disposable fixture environment, not a deployment database. Use the same PostgreSQL major version for both servers and the dump tools. Verify `public.dn_fixture_db()` in both databases. Preserve object ownership and role grants in the dry run; a successful restore using only an administrator does not prove that the private reader works.

1. Migrate the fixture source from empty, ingest synthetic fixture rows, and record a canonical read result with the API role.
2. With the fixture migrator, use `pg_dump --format=custom` into a local file opened mode 0600. Note the digest, size, database revision and separate tool transit time. Do not log DSNs or dump file contents. A production backup would need encryption, access controls and source retention rights beyond this fixture test.
3. Check `pg_restore --list` before attempting a restore. Use an operator-created, empty, disjoint fixture target, owned by the same migrator, with `PUBLIC` connection rights revoked. Restore with `pg_restore --exit-on-error --single-transaction`. This drill never overwrites or drops a deployment database.
4. Attest reader and migrated schema again on the restored target. Compare exact canonical quote rows, mode and negative privilege checks. A correct digest alone cannot verify the restored views, grants or data provenance.

An additional isolated fixture drill safely stopped and restarted its own disposable PostgreSQL cluster while Uvicorn stayed up. Verify that liveness stays 200, readiness and restricted fixture forecast detail return 503 while the database is stopped, and both restore the exact historical forecast/outcome after the same database is restarted. Never run this drill against anything serving real users.

A second database-only rehearsal tied `pg_dump --snapshot` and the read projection to the same exported repeatable-read snapshot, then checked the attested target database scope, exact declared manifest/dump pins, reader projection and denied privileges after the disposable restore. The offline comparator validates declared evidence only; it does not invoke tools, authenticate physical database identity, or replace a separate role and profile check. See [verification evidence](verification-report.md) for the actual rehearsal. Production artifact pairing, encryption, key recovery, point-in-time recovery, alert ownership and full RPO/RTO validation are not certified by that drill. No continuous data capture or performance SLO is certified by this runbook.

## Offline fixture soak evidence check

Audit only a private fixture runner JSONL with a SHA-256 captured from the exact
witness on a trusted host. Do not use a checksum from an unverified copy; a
checksum does not prove who ran the test or that the recorded observations are
true. Run this from the repo root, using an existing Python 3.12 interpreter:

```sh
python -m tools.audit_fixture_soak --expected-sha256 "$TRUSTED_WITNESS_SHA256" < "$WITNESS_JSONL"
```

The checker makes no network or service calls and does not restart, resume, or
stitch evidence from separate runs. It checks fixture scope, sequential
timestamps and ticks, route, memory and count consistency, and the footer
against the actual rows. Exit 0 is internally consistent fixture smoke or
fixture elapsed evidence only; exit 1 is a non-passing or unsealed witness;
exit 2 is a malformed or mismatched input. An unfinished file with successful
samples remains `INCOMPLETE_NO_END`. Keep the original log private; the
summary has no internal IDs or PIDs. No result certifies NFR03/NFR04, actual
elapsed time externally, or any production or financial gate.

## Local measured read workload

The normal reader quota stays 60 requests per minute per authorized principal. For a deliberate localhost-only fixture measurement at 5 aggregate requests/sec you may set `DEEPNULL_API_REQUESTS_PER_MINUTE=360` on that disposable deployment; do not make a public deployment or lift authenticated bounds. The measured workload at 60/min was intentionally throttled by the configured policy, not hidden. Use `uv run --locked python tools/load_read_api.py --base-url http://127.0.0.1:18000 --data-mode FIXTURE` with the reader token in its environment, never a command-line URL. The original run covered latest status/market/forecast; the separate, later run added an explicit durable fixture ID via `--fixture-detail-id` and passed the latest/detail pattern. It does not measure history, export or the whole deployment.

## Pinned fixture evaluation and calibration

The repository's offline fixture benchmark writes real QA report bytes to stdout. Use their exact SHA-256 as `calibrate --run-id`, pass the original bytes with `--report`, and the same verified `--artifact-root`, `--dataset-id` and code revision. Add `--fixture --experiment E01` or `E02`. This evaluates only the disjoint fixture calibration block; it does not deploy the native model or score held-out labels.

To display a completed synthetic benchmark, configure **only an explicitly isolated and migrated fixture API** with `DEEPNULL_FIXTURE_EVALUATION_REPORT` pointing to an operator-provided read-only local file, plus its exact `DEEPNULL_FIXTURE_EVALUATION_SHA256` and trusted UTC `DEEPNULL_FIXTURE_EVALUATION_COMPLETED_AT` captured at benchmark completion. In a container use a deliberate read-only mount of the one file. The default does not mount evidence. Use the dashboard's explicit old fixture-evaluation range (Jan 1–8, 2025). Authentic mode ignores fixture evaluation inputs. Native CatBoost container bytes include run metadata, so differing binary checksums across repetitions are not silently treated as identical; compare the separate semantic reproducibility digest.

## Offline prospective fixture audit

Run this against the tracked [synthetic example](examples/fixture-prospective.json) from the repository root. It needs no database, credentials, model service, or network after the locked dependencies are installed.

```sh
sample=docs/examples/fixture-prospective.json
digest=$(sha256sum "$sample" | cut -d' ' -f1)
uv run --offline --no-sync deepnull fixtures audit-prospective \
  --expected-sha256 "$digest" < "$sample"
```

Expect `FIXTURE_QA` and `admission_granted: false`: two scheduled origins, one abstention, one missed issuance and zero issued forecasts. The input freezes a synthetic schedule and describes one result per reached cutoff. The reader checks bounded JSON from stdin, exact bytes, schedule membership, issue deadlines and outcome maturity. For a different file delivered by someone else, obtain its expected checksum through a trusted channel instead of computing and accepting it from an untrusted copy. A checksum does not authenticate market facts. This audit does not open a holdout, start shadow validation, or change publication mode; it refuses authentic input.

## Read-only incident rollback preflight

On a trusted offline operator host, protected by host access controls, configure the dedicated authentic migrator connection without printing its DSN. Use the actual paused generation (do not guess) and exact previous bundle digest:

```sh
uv run --locked deepnull registry rollback-preflight --bundle PREVIOUS_SHA256 \
  --grid 30 --track MARKET_ONLY --expect-generation PAUSED_GENERATION
```

This command uses a bounded repeatable-read read-only transaction and never changes the registry or publication mode. Exit 2 and `READ_ONLY_PREFLIGHT` are intentional. Even matching historical approval metadata leads to `BLOCKED_EVIDENCE`: actual rollback would have to re-verify the original signed approval receipts, immutable whole-bundle artifacts and fresh trusted health, and repeat scope/generation checks in the mutation transaction. Displayed time is an observation within the transaction, not a guarantee of current state after it returns.

## Bounded 24-hour fixture soak

Run only on an isolated local fixture API with fixture-only bearer credentials and an ordinary seeded synthetic history record. Export `DEEPNULL_SOAK_FIXTURE_TOKEN` from the exact dedicated fixture reader deployment, **never** your authentic or ops token. Keep the fixture detail ID and new JSONL output private. A one-cycle smoke omits `--duration`; a real soak needs a Linux runtime that will remain awake for 24 hours:

```sh
uv run --locked python tools/soak_fixture.py --url http://127.0.0.1:18000 \
  --fixture-id FIXTURE_FORECAST_UUID --pid LOCAL_API_PID --pid LOCAL_DB_PID \
  --duration 24h --sample-interval 60 --evidence NEW_PRIVATE_EVIDENCE_FILE
```

Select process roots visible in the sampling namespace; do not infer host visibility from container PID values. Read the final `END` and elapsed time. Missing final evidence, a stopped machine, partial process visibility or a gate failure is not a pass. The utility checks fixed fixture routes and samples visible process-tree RSS, not its inter-sample peak, whole-deployment memory, actual eligible market uptime, latency under load, or financial readiness.

## Operator CSV in the isolated fixture preview

After `make fixture-archive`, the physically separate fixture API can return the synthetic history summary at `GET /v1/exports/forecasts.csv?from=2000-01-01T00:00:00Z&to=2000-01-01T06:00:00Z`. The client must use **its fixture operator token** as an Authorization bearer header. The ordinary reader token is denied; never put the operator token in a URL, screenshot, command history or browser dashboard configuration. The default authentic API has no export reader and refuses export even when the caller can authenticate as an operator.

The selected fixture window is bounded and returns all matching records or no CSV, with a maximum of 200 rows. The CSV's first columns explicitly identify synthetic mode/cohort. It includes immutable forecast/outcome state and revision only, not raw provider data or a market claim. Use UTC bounds and narrower windows if refused.

Use the same path with `.json` instead of `.csv` for the versioned JSON attachment. It enforces the same operator scope, exact permissions, and bounded window. Money is a decimal string and unavailable outcome values remain null; an unfinished forecast has a null outcome. The default authentic API refuses both formats.


## Protected offline signed-evidence audit

This optional Linux operator command uses a physically authenticated authentic migrator connection, just like rollback preflight. It never writes registry state or authorizes rollback.

```sh
uv run --locked deepnull registry audit-sidecars --bundle PREVIOUS_SHA256 \
  --grid 30 --track MARKET_ONLY --expect-generation PAUSED_GENERATION
```

Legitimate deployment would require a separately authorized host administrator to provision the fixed carrier `/etc/deepnull/registry-audit` (root-owned private directory, no user-controlled ancestry or links). Required files are `carrier.json` (canonical `deepnull.registry-audit-carrier.v1` with private evidence root, preregistration digest and prospective projection), the independently pinned `current-trust.sha256`, public-only `public-trust.json`, and the exact original `frozen-split.json`. All files must meet the protected owner/mode and size rules. Keep the two current trust files controlled by the independently trusted administrator, not the bundle publisher. There is deliberately no command-line or env override for the carrier or trust pin, and no installer provisions keys or this directory.

When no exact paused previous scope exists, exit 2 with `PREFLIGHT_BLOCKED` is expected and the carrier is not read. A verified audit return identifies an offline replay of this exact audited snapshot only; it cannot re-authorize the holdout unlock, validate whole model/artifact compatibility, prove fresh health, activate a bundle or roll back. Never paste actual keys or evidence into logs or chat.

## Local artifact disk pressure

On the trusted Linux host, select one existing, approved local artifact directory. Pass its absolute, non-linked path:

```sh
uv run --locked deepnull ops disk-budget --artifact-root /absolute/local/artifact-directory
```

The command returns fixed JSON fields and no path. `NORMAL` exits 0, `WARNING` (at least 70%) or `CRITICAL` (at least 85%) exits 1, and `UNKNOWN` exits 2. Percentages use space unavailable to ordinary service writes, including reserved blocks; actual occupied bytes are separate. Treat **critical or unknown** as a reason to suspend optional imports/backfill manually, investigate, and preserve the immutable ledger. Warning calls for deferring new optional work and examining retention. A successful sample does not attest reserved quotas, inode exhaustion, topology, or startup readiness.

This explicit local probe does not inspect a separate PostgreSQL volume or container mount and does not send an alert, start/stop jobs, remove files or decide source rights. Observe the actual database storage separately before any optional import; do not assume the repository or artifact path is that volume.

## Matched synthetic news benchmark

Use the locked ML dependencies and an existing private local artifact directory. Build the synthetic dataset for the current code, record its `dataset_id`, then run on development folds only:

```sh
COMMIT="$(git rev-parse HEAD)"
uv run --locked --extra ml deepnull features build --grid verified --fixture \
  --artifact-root /absolute/private/artifacts --code-commit "$COMMIT"
uv run --locked --extra ml deepnull benchmark run --suite news --split dev --fixture \
  --artifact-root /absolute/private/artifacts --dataset-id FIXTURE_DATASET_ID --code-commit "$COMMIT"
```

This runs E02 (market-only) and E03 (same market features plus deterministic synthetic rule features) on exactly matched development cohorts. The verifier validates the full synthetic input file including synthetic tail rows; neither tail nor authentic holdout data are used by the fitting, news or scoring steps. Output is `FIXTURE`, `RESEARCH_ONLY` and `COLLECT_ONLY`, not evidence of improvement on real news. Deliberate partial and unavailable windows are encoded separately from observed zero counts. E03 cannot be calibrated/replayed through the market-only commands or activated. An authentic news benchmark still requires admitted, timely, lawfully retained inputs.

## Separate fixture history and CSV load

Do not run this against the authentic profile or a mounted deployment port. Start a physically disjoint localhost fixture stack and seed the exact archive demo (`make fixture-archive`). Use the `FIXTURE` forecast ID from the seed output. Put the **distinct fixture-only** read and operator tokens in `DEEPNULL_FIXTURE_LOAD_READ_TOKEN` and `DEEPNULL_FIXTURE_LOAD_OPS_TOKEN` respectively; never put tokens in URLs or arguments. Allow the explicit test-only 360/min quota on that disposable fixture API for the full run, not on production.

```sh
uv run --locked python tools/load_fixture_history_export.py \
  --base-url http://127.0.0.1:18000 --fixture-id FIXTURE_FORECAST_UUID \
  --duration-seconds 600 --rps 5 --workers 10 --warmup-seconds 10
```

The protected preflight checks fixture profile, known scope, anonymous/reader CSV denial and exact operator response. This separate workload alternates bounded archive and export requests; malformed responses or provenance mismatch stop the run and must not pass even in the final slot. A smoke, halted/short run or unmeasured timeout is not a full pass. A pass here claims only this history/export fixture subset, not authentic API/forecast latency or a deployment SLO.

## Disable one existing source (private operator only)

On a protected operator host with the current schema, set the dedicated migrator connection in `DEEPNULL_SOURCE_OPS_DATABASE_URL` using the host's approved secret configuration. There is no fallback to another service's connection. Never place credentials in the command, logs or chat. Confirm the exact source ID and current configuration version before disabling that source. Use a short incident identifier, not private notes.

```sh
uv run --offline --no-sync deepnull ops disable-source --source source-id \
  --expect-config-version EXACT_CURRENT_VERSION --reason INCIDENT_ID --confirm
```

`DISABLED` records a private audit-event hash and revokes that source's live admission epoch in the same transaction. An exact repeated request returns `ALREADY_DISABLED` without recording a second change. If the configuration version changed or the outcome is uncertain, verify current state and the audit before retrying. The command cannot admit or re-enable a source, start collection, change a model, or publish forecasts. The existing migrator still owns its schema; this is a scoped command, not a new restricted SQL role. Verified only on disposable databases.

## Navasan private historical day-pair diagnostic

Only use privately held responses the data owner permits you to retain and inspect. Keep them outside Git. The tool has no credential, fetch, storage, market entry, or forecasting capability. Do not send a key in chat, in a shell argument, or over the provider's documented HTTP examples. Verify provider-approved TLS and permissions separately.

Input is a private directory with a small `manifest.json` array of one to sixty entries. Every entry has only `date` (Jalali YYYY-MM-DD), `gold_sha256` and `usd_sha256` (lowercase hexadecimal hashes of the exact authorized bytes). Use filenames `DATE.18ayar.json` and `DATE.usd_sell.json` for the two pinned list responses. The published wire example is schematic and was not authenticated; real schema discrepancies fail closed and need review before changing the parser.

```sh
umask 077
MANIFEST_SHA=$(sha256sum -- "$PRIVATE_DAY_DIR/manifest.json" | cut -d' ' -f1)
uv run --offline --locked --no-sync deepnull data audit-navasan \
  --directory "$PRIVATE_DAY_DIR" --manifest-sha256 "$MANIFEST_SHA"
```

The report exposes lengths/clock bounds, spacing, conflicts, and same-Tehran-day tentative hour pairs at provider update time, not prices, model classes, actual market events, legal approval or historical availability. The balance of duplicate/conflict counts is not additive; duplicate rows at conflicting timestamps are also included in the conflict row count. The matching test uses the nearest gold update within five minutes of +60m (earlier on ties), with a prior or same-second FX update within 15m. These are exploratory support counts, not V3 labels or a protected temporal dataset. It never writes to the database.
