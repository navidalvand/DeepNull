# Private engineering runbook

## Startup and checks

Use a private working checkout. Follow [README](../README.md) to create a generated local `.env` and start the collect-only or dedicated fixture Compose project. Keep the fixture port, volumes and DB separate. Never run the test harness against an actual deployment database. The health endpoint verifies process availability and reader role/schema attestation; it does not certify fresh or lawful market data.

- API returns **503** when role, schema, mode or connectivity is unqualified. Check migration status, intended database, read credentials and exact profile without printing DSNs or exposing ports.
- API returns **401** for missing/invalid credentials; check configured read/operator role and avoid putting tokens in URLs or screenshots.
- Authentic mode with no admitted source shows missing prices and no forecast by design. Do not copy fixture rows to “fix” it.
- Authenticated `/v1/sources` distinguishes missing monitoring from measured health. A trusted `DEEPNULL_SOURCE_REGISTRY` deployment file is optionally loaded once at startup for redacted catalog metadata; it never enables a source. Deployment bootstrap does not set it or expose source URLs.
- Fixture mode is for explicit synthetic data only. It remains in COLLECT_ONLY and must never issue a live direction.
- Use `make down` to stop without dropping volumes. Do not run `down --volumes` on a deployment. Controlled fixture-only migration rollback is tested separately; use compatible app rollback or verified backup restore for real deployments.

## Backup verification

Start with a disposable fixture environment, not a deployment database. Use the same PostgreSQL major version for both servers and the dump tools. Verify `public.dn_fixture_db()` in both databases. Preserve object ownership and role grants in the dry run; a successful restore using only an administrator does not prove that the private reader works.

1. Migrate the fixture source from empty, ingest synthetic fixture rows, and record a canonical read result with the API role.
2. With the fixture migrator, use `pg_dump --format=custom` into a local file opened mode 0600. Note the digest, size, database revision and separate tool transit time. Do not log DSNs or dump file contents. A production backup would need encryption, access controls and source retention rights beyond this fixture test.
3. Check `pg_restore --list` before attempting a restore. Use an operator-created, empty, disjoint fixture target, owned by the same migrator, with `PUBLIC` connection rights revoked. Restore with `pg_restore --exit-on-error --single-transaction`. This drill never overwrites or drops a deployment database.
4. Attest reader and migrated schema again on the restored target. Compare exact canonical quote rows, mode and negative privilege checks. A correct digest alone cannot verify the restored views, grants or data provenance.

See [verification evidence](verification-report.md) for the executed database-only drill. Production artifact pairing, encryption, key recovery, point-in-time recovery, alert ownership and full RPO/RTO validation are not certified by that drill. No continuous data capture or performance SLO is certified by this runbook.
