# Progress

## Stable P01 passed

The private GitHub repository is `navidalvand/DeepNull`. The current stable `main` is [d148339](https://github.com/navidalvand/DeepNull/commit/d1483391c8ce1cd7893c6fa6624f2d86769cca48), promoted by fast-forward after [exact hosted CI](https://github.com/navidalvand/DeepNull/actions/runs/48169007491) passed real PostgreSQL 16, Docker, dependency advisories, secret history and the four-image scan. New commits are attributed by GitHub to the owner.

## P02 source safety and P03/P04 fixture work

- P02: source policies, bounded anonymous probe, three parsers, archive preflight and admitted transactional import/resume are implemented. Authentic provider rights and aligned intraday coverage remain blocked; no continuous market collection is enabled.
- P03: causal feature snapshots, scoped calendar, frozen exact-hour labels and immutable, checked v2 Parquet are in engineering review. Independent review caught additional quote availability/conflict/calendar issues; fixes must be verified before an authentic cohort can be trusted.
- P04: four simple controls and two CPU CatBoost estimators run on the same fixtures through five development folds, with disjoint label prior-availability cutoffs and no holdout scoring. No model was admitted, calibrated, or published.
- Recent [integration checkpoint](https://github.com/navidalvand/DeepNull/commit/381f653da10ffde896216c8b971b2531e96ee1cd): 343 tests passed, zero skips, 92.18% combined coverage against disposable PostgreSQL 17; prior stable hosted CI passed PostgreSQL 16. The integration checkpoint is not on `main`.
- Next: fix the independent P03 findings, finish exact CLI regression/CI, integrate independently verified P05 offline news and P08 policy/calibration components, then continue remaining tickets. Authentic evaluation and publication are explicitly blocked.

Astra 6.2 Ultra was requested and used for isolated engineering and review agents. See the [verification report](verification-report.md) for what actually ran and the [ledger](task-ledger.md) for open requirements.
