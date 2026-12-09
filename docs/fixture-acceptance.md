# Owner fixture acceptance walkthrough

This verifies the private preview on a disposable synthetic namespace. It is not a release approval, model review, production smoke test, or evidence that a source is lawful or live. Do not copy fixture credentials or archived output to an authentic deployment.

## Start the isolated preview

From the private checkout with Docker, Compose, uv and Make available:

```sh
make bootstrap
make fixture-archive
make fixture-dashboard-up
```

Open the Persian dashboard on the same host at `http://127.0.0.1:18501`. Its read API is `http://127.0.0.1:18000`. Leave both on loopback. `make fixture-down` stops the fixture processes without deleting their volumes.

## What the preview should show

- The first view labels data as synthetic and shows exactly one primary gold price with its time, units and source; no forecast is active. Use the IRR/toman toggle and check that switching units changes the same gold quote by exactly a factor of ten.
- Navigate by keyboard at a narrow screen size. Check that the selected panel and fixture notice remain visible and the chart does not convert unavailable periods into observations.
- In forecast history, use the historical **UTC** range `2000-01-01T00:00:00Z` to `2000-01-01T06:00:00Z` (exclusive end). Three deliberately old examples distinguish `PENDING`, `UNRESOLVED` and `RESOLVED`. None has a trading direction. A latest-slot query must not display an old archive record as active.
- To test the owner-only CSV projection, follow [the protected export steps](runbook.md#operator-csv-in-the-isolated-fixture-preview). The fixture operator can see the exact bounded synthetic export; a fixture reader or anonymous request cannot. Never place either token in a URL, shell argument, screenshot, or chat.

## Check the offline synthetic dataset

After `make bootstrap`, the following does not require the database, running apps, network, or a token:

```sh
uv run --offline --no-sync deepnull data audit-fixture
```

Expect `data_mode=FIXTURE`, three eligible quotes at all 104 declared cutoffs, and 40 resolved labels in the nominal nonoverlapping subset. These counts validate the synthetic fixture recipe only; they do not establish independent samples or real-market coverage. The separate `deepnull data audit` checks the authentic source configuration.

## Minimal authenticated API example

Set `DEEPNULL_READ_TOKEN` privately for the **fixture reader**, not the operator or authentic deployment. The following prints only the three outcome-state strings; it does not display a URL with credentials, save a token, export data or issue a forecast.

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
