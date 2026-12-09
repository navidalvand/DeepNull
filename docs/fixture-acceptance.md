# Owner fixture acceptance walkthrough

This verifies the private preview on a disposable synthetic namespace. It is not a release approval, model review, production smoke test, or evidence that a source is lawful or live. Do not copy fixture credentials or archived output to an authentic deployment.

## Start the isolated preview

From the private checkout with Docker, Compose, uv and Make available, select a trusted local Unix Docker context with the default builder. Keep that context active for setup and teardown. Unset `DOCKER_HOST`, `DOCKER_CONTEXT`, and Buildx/Bake overrides. Run only one DeepNull fixture preview per engine: checkouts share its fixed Compose project name and ports.

```sh
make fixture-check-local-docker && uv sync --locked --all-extras --group dev && \
  make fixture-archive && make fixture-dashboard-up
```

The fixture setup generates a private `.env` if needed. Open the Persian dashboard at `http://127.0.0.1:18501`. Its read API is `http://127.0.0.1:18000`. Leave both on loopback. `make fixture-down` stops the fixture processes without deleting their volumes. Fixture launch and teardown pin the inspected Unix socket on each call. A Unix socket can still forward elsewhere: use an engine and Docker CLI configuration you control on this host.

## What the preview should show

- The first view labels data as synthetic and shows exactly one primary gold price with its time, units and source; no forecast is active. Use the IRR/toman toggle and check that switching units changes the same gold quote by exactly a factor of ten.
- Navigate by keyboard at a narrow screen size. In forecast history, Tab to the forecast picker, use Down to open it and highlight a record, and press Enter to select it. Opening the picker alone must not load a forecast detail. Check that the fixture notice stays visible and the chart does not convert unavailable periods into observations.
- In forecast history, use the historical **UTC** range `2000-01-01T00:00:00Z` to `2000-01-01T06:00:00Z` (exclusive end). Three deliberately old examples distinguish `PENDING`, `UNRESOLVED` and `RESOLVED`. None has a trading direction. A latest-slot query must not display an old archive record as active.
- In forecast history, change **وضعیت نتیجه** from **همه** to **در انتظار** (pending), **بدون نتیجه** (unresolved), or **نتیجه‌دار** (resolved). In the old fixture window each option should leave exactly one expected record and clear an earlier detail selection. Choose the record explicitly to open its details. The status classifies recorded outcomes, not the system's forecast direction.
- In **فیلترهای پیشرفتهٔ تاریخچه**, date inputs are Gregorian and use Tehran time. For the old synthetic records you can enter `2000-01-01` as both dates, choose «خودداری از صدور سیگنال» as the forecast status, and apply. The end date is inclusive in the form; the API uses the following local midnight as an exclusive UTC boundary. Custom dates replace the old-sample toggle. Try an unmatched exact model ID to see a valid empty result, then clear the advanced filters.
- The regular three-row sample fits one page, so **صفحهٔ قبل** and **صفحهٔ بعد** stay disabled. For a History result with another page, moving between pages keeps the original filters and clears record details until you explicitly select a row again. If similar records share a displayed time and outcome, their grid and exact IDs distinguish the choices.
- The History summary is a read-only table for the current page. It shows Tehran cutoff, forecast and outcome states, grid, and elapsed time from cutoff to the archived record. That historical time is not model confidence or a live speed measurement. Select a record explicitly to open its details.
- The sample archive starts without invalidations. If a separate local fixture review has recorded an invalidation, the selected record shows **دلایل بی‌اعتبارسازی**, with the reason and Tehran time. That audit note does not change the original `NO_SIGNAL` decision, evidence, or recorded outcome. No invalidation command or extra database access is required for this walkthrough.
- In **اخبار**, turn on **نمایش خبرهای قدیمی آزمایشی** to see three dated, labeled synthetic news cards from January 2–3, 2025. The ordinary recent fixture view remains empty. No publisher link, real news feed or forecast is implied.
- To test the owner-only CSV projection, follow [the protected export steps](runbook.md#operator-csv-in-the-isolated-fixture-preview). The fixture operator can see the exact bounded synthetic export; a fixture reader or anonymous request cannot. Never place either token in a URL, shell argument, screenshot, or chat.

## Check the offline synthetic dataset

After the locked `uv sync`, the following does not require the database, running apps, network, or a token:

```sh
uv run --offline --no-sync deepnull data audit-fixture
```

Expect `data_mode=FIXTURE`, three eligible quotes at all 104 declared cutoffs, and 40 resolved labels in the nominal nonoverlapping subset. These counts validate the synthetic fixture recipe only; they do not establish independent samples or real-market coverage. The separate `deepnull data audit` checks the authentic source configuration.

## Opt in to the measured fixture evaluation dashboard

Use the same private local Linux checkout, locked ML dependencies and fixture `.env` from the setup above. If you have not started the preview, `make initialize-secrets` prepares the `.env` without calling Docker. The default fixture dashboard does not load a report. This opt-in uses the same isolated fixture project, database and loopback ports; it never enables a model or other data mode. It uses the same trusted local Docker CLI and inspected Unix socket.

Generate a real benchmark report from the built-in synthetic dataset and record its actual completion time. Run this from the checkout root in one shell:

```sh
set -eu
umask 077
work=$(mktemp -d)
revision=$(git rev-parse --verify HEAD)
uv run --offline --no-sync deepnull features build --grid verified --fixture \
  --artifact-root "$work" --code-commit "$revision" > "$work/dataset.json"
dataset=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["dataset_id"])' "$work/dataset.json")
uv run --offline --no-sync deepnull benchmark run --suite core --split dev --fixture \
  --artifact-root "$work" --dataset-id "$dataset" --code-commit "$revision" > "$work/benchmark.json"
finished=$(date -u '+%Y-%m-%dT%H:%M:%SZ')
digest=$(sha256sum "$work/benchmark.json" | cut -d ' ' -f1)

# Install that file only, with no symlink traversal or replacement of an existing report.
python3 - "$work/benchmark.json" <<'PY'
import os, stat, sys
from contextlib import ExitStack
from pathlib import Path

data = Path(sys.argv[1]).read_bytes()
with ExitStack() as stack:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(".", flags)
    stack.callback(os.close, parent)
    for name in ("artifacts", "fixture-evaluation"):
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
        parent = os.open(name, flags, dir_fd=parent)
        stack.callback(os.close, parent)
        entry = os.fstat(parent)
        if entry.st_uid != os.geteuid() or stat.S_IMODE(entry.st_mode) != 0o700:
            raise SystemExit("Use owner-owned mode-0700 artifact directories.")
    fd = os.open("report.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400, dir_fd=parent)
    with os.fdopen(fd, "wb") as out:
        out.write(data)
        out.flush()
        os.fchmod(out.fileno(), 0o444)
        os.fsync(out.fileno())
PY

DEEPNULL_FIXTURE_EVALUATION_SHA256="$digest" \
DEEPNULL_FIXTURE_EVALUATION_COMPLETED_AT="$finished" \
  make fixture-evaluation-dashboard-up
```

The checkout's ancestors must not be writable by other users. Keep the two artifact directories private (`0700`) and the report read-only (`0444`, so the non-root API can read the single file mounted inside its container). Do not apply the Compose override directly, set these values in a shared `.env`, or change the report while the preview is running. For a restart, keep the same SHA-256 and actual completion time rather than substituting file timestamps. Stop with `make fixture-down` before replacing a report; the example refuses to overwrite an existing one.

Open `http://127.0.0.1:18501`, go to **ارزیابی**, then turn on **نمایش ارزیابی قدیمی آزمایشی**. The report uses the fixed January 2025 fixture window, not the current market view. Expect six explicitly synthetic benchmark reports showing measured precision and the confusion matrix, with actual classes on rows and predicted classes on columns. Tied top probabilities are excluded from the matrix denominator. None of these scores represents authentic market accuracy, production validation, or a signal to publish.

## Minimal authenticated API example

Set `DEEPNULL_READ_TOKEN` privately for the **fixture reader**, not the operator or authentic deployment. Run this with `uv run --offline --no-sync python` so it uses the locked `httpx` installed during setup. The example prints only the three outcome-state strings; it does not display a URL with credentials, save a token, export data or issue a forecast.

```python
import os
import httpx

from_at, to_at = "2000-01-01T00:00:00Z", "2000-01-01T06:00:00Z"
headers = {"Authorization": f"Bearer {os.environ['DEEPNULL_READ_TOKEN']}"}
with httpx.Client(base_url="http://127.0.0.1:18000", timeout=3.0, trust_env=False) as api:
    assert api.get("/health/ready").json() == {"status": "ready"}
    assert api.get("/v1/status").status_code == 401
    status = api.get("/v1/status", headers=headers).raise_for_status().json()
    assert status["data_mode"] == "FIXTURE" and status["mode"] == "COLLECT_ONLY"
    latest = api.get("/v1/forecast/latest", headers=headers).raise_for_status().json()
    assert latest["forecast"] is None
    page = (
        api.get("/v1/forecasts", params={"from": from_at, "to": to_at}, headers=headers)
        .raise_for_status()
        .json()
    )
    states = sorted(item["outcome_state"] for item in page["items"])
    assert states == ["PENDING", "RESOLVED", "UNRESOLVED"]
    print(*states)
```

An authentic collect-only run with no admitted inputs can be healthy and show missing prices; do not treat empty authentic market data as a problem with the fixture. Record any mismatch with the exact repository revision and profile, without sharing secrets or raw data. See [verified evidence](verification-report.md) for what has actually run and [unresolved release blockers](blockers.md) for what has not.
