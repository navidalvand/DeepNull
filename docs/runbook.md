# P01 local runbook

## Startup and checks

Use a private working checkout. Follow [README](../README.md) to create a generated local `.env` and start the collect-only or dedicated fixture Compose project. Keep the fixture port, volumes and DB separate. Never run the test harness against an actual deployment database. The health endpoint verifies process availability and reader role/schema attestation; it does not certify fresh or lawful market data.

- API returns **503** when role, schema, mode or connectivity is unqualified. Check migration status, intended database, read credentials and exact profile without printing DSNs or exposing ports.
- API returns **401** for missing/invalid credentials; check configured read/operator role and avoid putting tokens in URLs or screenshots.
- Authentic mode with no admitted source shows missing prices and no forecast by design. Do not copy fixture rows to “fix” it.
- Fixture mode is for explicit synthetic data only. It remains in COLLECT_ONLY and must never issue a live direction.
- Use `make down` to stop without dropping volumes. Do not run `down --volumes` on a deployment. Controlled fixture-only migration rollback is tested separately; use compatible app rollback or verified backup restore for real deployments.

No production backup, distribution, continuous data capture or performance SLO is certified by this local runbook. Add incident drills, encrypted backup/restore measurements, alerting ownership and a remote-use procedure before owner-testing release review.
