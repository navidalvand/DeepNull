# DN-005 / DN-008 — additional archive research, 2026-12-09

Scope: independent non-authorizing data discovery; G2 remains blocked, COLLECT_ONLY unchanged. No source configuration, ingestion, labels, model registry or runtime is changed. See the adjacent JSON evidence and existing data catalog.

## Sepaul Research

[Publisher documentation](https://github.com/sepaulresearch/market-datasets/tree/8a133f5bf704babc4633ed76afb4e9a85aa184ae) declares CC BY 4.0 for the dataset, an anonymized OTC CFD feed and UTC bar-open timestamps. Tick volume counts quote updates; real volume is zero. This is not a domestic gold observation, and equivalence to the canonical XAU benchmark is not yet established. Historical first availability, broker permissions, final-bar completeness and session calendar remain unknown.

One full H1 CSV was retrieved through GitHub and inspected in memory; no raw data retained or committed. Actual SHA-256 matches the published manifest. All 33,991 rows were inspected for monotonic unique hourly timestamps, positive ordered OHLC, nonnegative integer count columns and calendar gaps. There were no invalid rows or duplicates. Calendar gaps are not necessarily outages. Additional M1/M5/M10/M15/M30 counts are publisher-reported only. See JSON for actual counts, date bounds, source pin, digest and blockers.

To reproduce locally after confirming permitted use, obtain the exact pinned H1 CSV from https://raw.githubusercontent.com/sepaulresearch/market-datasets/8a133f5bf704babc4633ed76afb4e9a85aa184ae/data/xauusd/xauusd_raw_spread_h1.csv into a private directory. Run:

    python tools/audit_xau_cfd_archive.py /private/path/xauusd_raw_spread_h1.csv

The tool is offline, bounded and metadata-only; it never grants admission or derives labels. The actual archive inspection used a separate in-memory JavaScript audit, not this Python CLI. Focused Python regression command: python -m pytest -q tests/unit/test_audit_xau_cfd_archive.py (Python 3.13.5, 10 passed, exit 0). Locked Python 3.12, Ruff, full CI and Docker verification remain pending for this contribution.

## Nabz / AlanChand

[Source pin](https://github.com/itsyebekhe/nabz/tree/2ec0cf3a51482c9b55afdb1b21867daacce6ce42). Fully inspected the three archive JSON arrays, each with exactly one record per reported local date. Gold 1,229; USD 1,236; XAU 1,229. A recurring snapshot update is not an hourly archive. The [collector](https://github.com/itsyebekhe/nabz/blob/2ec0cf3a51482c9b55afdb1b21867daacce6ce42/fetch_rates.py#L595-L632) computes USD through AED cross rates and substitutes a default rate in missing history. Reject that series as the observed free-market USD input. No raw retained, no source admission. Upstream rights and earliest availability remain unknown.

## Additional candidates

- EZRate documents H1 and daily OHLC for domestic assets, with plan-dependent history and a key: https://ezrate.me/news/historical-dollar-gold-data/fa . Verify free-tier depth, original observed benchmark, bar-close availability and storage/ML rights before any signup or ingestion.
- XAUS documents a free intraday global gold API: https://xaus.com/api/ . Verify retention, lineage, terms and historical window before any polling; not an admitted provider.
- The daily TGJU mirrors, price-derived substitutes and synthetic fixtures do not establish eligible hourly target labels.

## Remaining action

Confirm source-specific rights, instrument/calendar/availability evidence; then compare aligned domestic gold and independently observed free USD against valid bar-close XAU context. Do not treat any retrospective inspected period as untouched holdout. Continue independent runtime work in a separate branch. No gate changed. No claim of independent reviewer signoff or production readiness.

## Independent exact-archive and image-input follow-up

The published H1 bytes were obtained through the GitHub connector after two bounded HTTPS requests timed out. The exact branch Python audit successfully processed 2,205,968 bytes at 06:12:51Z under locked CPython 3.12.16: 33,991 unique H1 rows, 2021-01-03T23:00:00Z to 2026-10-01T14:00:00Z, publisher SHA-256 `50e80d0cc3639cfb2e7170d887d8529d39bfadb15f0c86b7c03441748a29ac1c`. It found 1,484 gaps over one hour and 16,329 intervening absent calendar hours (not a trading-session outage count). The file has 29,987 zero-spread rows; no spread-based liquidity inference. No raw file retained; zero eligible training rows and unknown historical availability.

[Initial hosted check](https://github.com/navidalvand/DeepNull/actions/runs/48240091382/job/148084755206) stopped before tests: the checks-only image copied the tests but omitted their audit module. The follow-up copies that exact module only into the checks stage, leaving the deployed images and explicit allowlist intact. Reproduced the checks-stage layout locally and ran all 10 targeted tests on the locked interpreter; the hosted full Docker rerun is a separate check.
