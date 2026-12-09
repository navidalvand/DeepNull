# DN-030 market-poll lease boundary evidence

**Scope:** private, ungranted SQL claim boundary only. No provider, transport, forecasting handler, scheduler dispatch, service credential, or publication change. See [ADR](../adr/019.md).

The new migration closes the generic worker's authentic market-poll claim and requires exact job identity plus source/stream/current admission generation. The generation is in the immutable scope, not inferred from a wall-clock timestamp. A still-running claim in a previous generation blocks a new competing poll. A current mapping deadline caps the lease; the existing deferred fence applies at commit in the ordinary transaction mode. Future transport and atomic receipt/settlement still need their own review, source rights and role enrollment.

## Verification and release limits

- Independent reproduction on PostgreSQL 17.12/CPython 3.12.16 used three fresh, disjoint QA databases and separate SCRAM logins. Migration to the new head exited 0 on all three.
- `python -m pytest -q tests/integration/test_market_poll_scope_lease_postgres.py tests/integration/test_exact_fixture_forecast_lease_postgres.py tests/integration/test_job_leases_postgres.py tests/integration/test_live_receipt_boundary_postgres.py tests/integration/test_job_execution_postgres.py`: **69 passed, 0 skipped, exit 0**. Fixture downgrade to `p09_0014` and upgrade to head exited 0. Ruff format/lint and strict mypy passed. These are native tests, not hosted CI or production evidence.
- Patch pin: `3cbaa4445bbaf1556a02048037f6de2c600751d6a20f52c8310ff517f33b1b68`. Migration SHA-256: `882289ef88bf1b257ffa6738039964e0650db460694aceeef849a73fa9ad1946`; focused integration tests SHA-256: `0edb23b2546e1ccf1a8be8e057d9d561d4e0ce7e42ac644160c0cd68d8db82e1`.
- Independent read-only review found no blocker for this owner-only/no-I/O scope. There is deliberately no runtime grant. Drain legacy non-prefixed market jobs before any deployment involving a pre-existing poller. Do not retain or use an old valid lease token across reapproval. Before release, cover bounded prior-generation reconciliation and atomic current-generation receipt/settlement under one reviewed lock order. Never use the schema-owner credential in a long-lived provider process.

This candidate does not satisfy live collection or the complete DN-030/F10 acceptance criteria. The private/published release gates stay unchanged. See [separate follow-up source checks](source-followup-20261209.md).
