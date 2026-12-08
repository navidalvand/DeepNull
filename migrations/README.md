# PostgreSQL migrations

Run `uv run alembic upgrade head` using the migration role's DSN in
`DEEPNULL_MIGRATION_DATABASE_URL` (fallback: `DEEPNULL_DATABASE_URL`).
Use PostgreSQL 16+ with the trusted `btree_gist` extension available. The database
owner may install it; otherwise have the administrator preinstall it. This
extension enforces concurrent non-overlap of timestamp range symbol mappings.
No production tables are created by application startup.

Provision the database owned by `deepnull_migrate`, with separate non-superuser
`deepnull_worker` and `deepnull_api` roles, before applying migrations. Do not
grant runtime roles CREATE on the public schema, membership in the migration
role, table ownership or blanket grants. Migrations grant the API role only
allowlisted views; an absent role receives no permissions. Credentials stay
outside version control.

Use a separate physical database named `deepnull_fixture` (or `deepnull_test`,
`deepnull_test_<suffix>` for CI) for synthetic data. Genuine-provider source
records are prohibited there. Do not rename or copy a fixture database into
authentic service. Do not change data profile merely by toggling a flag.
Fixture origin is also checked in the source registry, API view and client.
The readiness view provides only the migration revision; no raw data access.

For incompatible changes use expand/backfill/contract, testing on a restored
copy. Live rollback means redeploy a schema-compatible image or restore a
verified backup of the database and associated artifacts. Never blindly
downgrade a live database. Reversing this foundation migration is destructive
and therefore restricted to disposable fixture/test databases; `btree_gist`
is preserved because it may also be used by other schema objects.

API readiness is stricter than migration/worker schema readiness: the real
authenticated/effective role must be exactly `deepnull_api`, with no role
memberships, elevated attributes, public-schema/database CREATE or privileges
on public base relations. Only enumerated API views may be read. Mode must
match the actual connected database, not just the configured URL. A future
migration adding a read view must update this explicit allowlist in lockstep.
