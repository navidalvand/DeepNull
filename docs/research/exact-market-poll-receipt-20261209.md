# DN-030 atomic market-poll receipt and settlement

**Scope:** private, ungranted, exact application database boundary. The owner-only routine is not a service credential. No collection, provider access, canonical observation write, feature availability, model or forecast changes.

A current authenticated source/stream/admission, pinned symbol mapping, exact scoped lease, owner, job generation and deadlines must all be rechecked in a short ordinary read-committed transaction. The canonical lock order is source → mapping/asset → job. The existing receipt validation stamps the database record and continues to enforce finite ordered clocks, pinned units and freshness. A unique receipt link and reciprocal job/receipt guards require the linked receipt and successful attempt to commit together. The original request identity remains globally unique. A failed, revoked or expired attempt leaves neither half. The ordinary worker cannot mark an authentic market poll successful without a linked receipt, and retains scoped failure/cancellation behavior. An old unlinked private receipt is preserved but cannot stand in for successful poll evidence.

No new permission was granted. Prior to live use, a separate role and controlled transaction protocol must keep the deadline constraints deferred, prove that the private data points become durably visible before any point-in-time use, and independently test canonical observation and watermark writes, epoch-aware reconciliation and verified provider transport. No response bytes or live observations were ingested. Source rights and the 24-hour soak remain separate gates. Fixture schema checks follow the new migration; authentic downgrade remains refused.

## Verified boundaries

- Exact independently reviewed patch SHA-256 `a2f4350462dbe855e31178b0d828c5ddf36a3d15c32d77bc926b2ca248710f44`, stacked on hosted-green `f99d5b27015de5c6765c28f6469a39f0595ecdee`.
- PostgreSQL 17.12 with three disjoint disposable databases and separate SCRAM logins: all three migrated to head; the fixture queue downgraded to `p09_0015` and re-upgraded successfully. Pytest ran the exact receipt settlement, market claim, live receipt, job execution, job leases and fixture lease modules: **77 passed, 0 skipped, exit 0** (84.92 s). This includes both relevant revocation lock orderings, ownership/fence refusal, invalid fact/time rejection, and transactional rollback/race coverage. Ruff format/lint and strict mypy passed.
- Migration SHA-256 `c3d96f5eae1c0da81cc23a50dc87fb49cec21f2ef15a0ede83054f6e06a61c29`; focused integration tests SHA-256 `bc06f983114f50462bf19d2c4a44b6f066d31f6e237afd7b253fd1eaf0282521`.
- Separate read-only reviewer found no blocking issue for the private seam; no safe live privileges or runtime approval were inferred from these tests. The full combined tree has its own verification.

The combined application tree at `p09_0016` independently passed the same six-module PostgreSQL 17.12 run: **77 passed, zero skipped, exit 0** (62.25 s). This is separate from the full 2,956-test native `p09_0015` integration run. Full hosted verification for the exact `p09_0016` combination is tracked separately.
