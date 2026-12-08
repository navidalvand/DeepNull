# Progress

## Stable P01 passed

The private GitHub repository is `navidalvand/DeepNull`. The current stable `main` is [111a556](https://github.com/navidalvand/DeepNull/commit/111a5561585f6d30ce3ada338e7d1106a5fac9d6), promoted by fast-forward after [exact hosted CI](https://github.com/navidalvand/DeepNull/actions/runs/48174664388) passed real PostgreSQL 16, Docker, dependency advisories, secret history and the four-image scan. New commits are attributed by GitHub to the owner.

## P02 source safety and P03/P04 fixture work

- P02: source policies, bounded anonymous probe, three parsers, archive preflight and admitted transactional import/resume are implemented. Authentic provider rights and aligned intraday coverage remain blocked; no continuous market collection is enabled.
- P03: causal feature snapshots, scoped calendar, frozen exact-hour labels and immutable, checked v2 Parquet are in engineering review. Independent regression checks verified quote timing, conflict, cohort and per-source calendar fixes. A private bar/calendar migration has been integrated; authenticated replay and production inputs remain unverified.
- P04: four simple controls and two CPU CatBoost estimators run on the same fixtures through five development folds, with disjoint label prior-availability cutoffs and no holdout scoring. No model was admitted, calibrated, or published.
- Recent exact local verification: 1,198 tests passed, zero skips, 90.94% combined coverage with disposable PostgreSQL 17. This newer dev candidate includes physically fenced job recovery and immutable holdout access reservations; it still needs its own hosted PostgreSQL 16 and Docker verification.
- P05 bounded offline parsing, bilingual rules and causal aggregation are integrated. P06 Jev validation is offline, disabled and zero-spend. P08 raw-logit/calibration and independently reviewed abstention foundations remain separate from any registry activation; P09 cursors are groundwork, not a finished API. Next: verify current integrated migrations in hosted CI, complete the registry/worker issuance transactions, remaining read APIs and dashboard, and keep authentic evaluation and publication blocked.

Astra 6.2 Ultra was requested and used for isolated engineering and review agents. See the [verification report](verification-report.md) for what actually ran and the [ledger](task-ledger.md) for open requirements.

The open fixture history can now be seeded explicitly, and authentic history remains empty. A 10-minute local test passed the three latest-read routes at 5 requests/s after setting the isolated test quota to 360/min; detail latency and production deployment gates remain unverified.
