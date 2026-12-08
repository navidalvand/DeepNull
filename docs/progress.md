# Progress

## Stable P01 passed

The private GitHub repository is `navidalvand/DeepNull`. The current stable `main` is [64fce1b](https://github.com/navidalvand/DeepNull/commit/64fce1b0a2e944663c816c189916f71e2bbe08e1), promoted by fast-forward after [exact hosted CI](https://github.com/navidalvand/DeepNull/actions/runs/48181479119) passed real PostgreSQL 16, Docker, dependency advisories, secret history and the four-image scan. New commits are attributed by GitHub to the owner.

## P02 source safety and P03/P04 fixture work

- P02: source policies, bounded anonymous probe, three parsers, archive preflight and admitted transactional import/resume are implemented. Authentic provider rights and aligned intraday coverage remain blocked; no continuous market collection is enabled.
- P03: causal feature snapshots, scoped calendar, frozen exact-hour labels and immutable, checked v2 Parquet are in engineering review. Independent regression checks verified quote timing, conflict, cohort and per-source calendar fixes. A private bar/calendar migration has been integrated; authenticated replay and production inputs remain unverified.
- P04: four simple controls and two CPU CatBoost estimators run on the same fixtures through five development folds, with disjoint label prior-availability cutoffs and no holdout scoring. A separate native fixture-only calibration and a later synthetic replay were verified; no model was admitted or published.
- Recent exact local verification at `3ef5be5`: 1,715 tests passed, zero skips, 91.25% combined coverage with disposable PostgreSQL 17 and empty authentic Uvicorn smoke; the follow-up ACL test-only correction was verified against a real read-only reader default. This includes shared migrations for fixture charts and audited scoped pause. Exact hosted CI for this newer code is pending; [the earlier e5c3481 run](https://github.com/navidalvand/DeepNull/actions/runs/48177717295) passed.
- P05 bounded offline parsing, bilingual rules and causal aggregation are integrated. P06 Jev validation is offline, disabled and zero-spend. P08 raw-logit/calibration, abstention and the private audited registry pause remain separate from any registry activation. P09 reads real PostgreSQL fixture history and chart points, but authentic forecasts, source rights and operational integration remain open. Next: verify current integrated migrations in hosted CI, complete the registry/worker issuance transactions, remaining read APIs and dashboard, and keep authentic evaluation and publication blocked.

Astra 6.2 Ultra was requested and used for isolated engineering and review agents. See the [verification report](verification-report.md) for what actually ran and the [ledger](task-ledger.md) for open requirements.

The open fixture history can now be seeded explicitly, and authentic history remains empty. Two 10-minute local fixture tests included actual durable forecast detail. The later p09_0009 test handled 3,000/3,000 requests at 5/s, overall p95 34.16 ms and detail p95 39.30 ms at the isolated 360/min quota. These are not production claims.

The native fixture-only replay uses pinned inputs and a distinct later synthetic cohort. It did not open holdout outcomes or create an active bundle. The local integration and newest hosted stages are recorded separately in the [verification report](verification-report.md).

The stable snapshot includes bounded source admission, an optional offline receipt verifier and the above-fold gold quote fix. The [previous hosted check](https://github.com/navidalvand/DeepNull/actions/runs/48183174686) exposed a test-harness mismatch: the actual reader-only default rejected earlier than the separately expected ACL denial. The corrective [dev revision 3b9f635](https://github.com/navidalvand/DeepNull/commit/3b9f635ae57896e2da061babec8ff326094e4952) explicitly tests the underlying ACL without changing production privileges. Its [new exact hosted run](https://github.com/navidalvand/DeepNull/actions/runs/48184639538) is in progress.
