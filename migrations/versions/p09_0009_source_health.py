"""Private source admission projection; backfill watermarks are not live telemetry."""

from alembic import op

revision = "p09_0009"
down_revision = "p09_0008"
branch_labels = None
depends_on = None

_VIEW = "public.api_source_admissions"


def upgrade() -> None:
    op.execute(f"""
      CREATE VIEW {_VIEW} WITH (security_barrier=true) AS
      WITH canonical(asset_id,unit,receipt_units) AS (VALUES
        ('GOLD_18K_IRR_PER_GRAM','IRR_PER_GRAM',ARRAY['IRR_PER_GRAM','TMN_PER_GRAM']),
        ('USD_IRR_FREE','IRR_PER_USD',ARRAY['IRR_PER_USD','TMN_PER_USD']),
        ('XAUUSD_USD_PER_TROY_OZ','USD_PER_TROY_OZ',ARRAY['USD_PER_TROY_OZ']),
        ('USDT_IRR','IRR_PER_USDT',ARRAY['IRR_PER_USDT','TMN_PER_USDT'])
      ), fixture_scope(source_id,asset_id) AS (VALUES
        ('fixture:p01','GOLD_18K_IRR_PER_GRAM'),
        ('fixture:p01','USD_IRR_FREE'),
        ('fixture:p01','XAUUSD_USD_PER_TROY_OZ'),
        ('fixture:archive-demo:v1','GOLD_18K_IRR_PER_GRAM')
      ), admitted AS (
        SELECT s.source_id,a.asset_id,'ADMITTED'::text AS admission,'APPROVED_INTERNAL'::text AS rights
        FROM public.sources AS s JOIN public.source_symbols AS m ON m.source_id=s.source_id
        JOIN public.assets AS a ON a.asset_id=m.asset_id AND a.active
        JOIN canonical AS c ON c.asset_id=a.asset_id AND c.unit=a.unit
          AND m.provider_unit=ANY(c.receipt_units)
        WHERE NOT public.dn_fixture_db() AND s.enabled AND s.origin_kind='AUTHENTIC'
          AND s.rights_status='APPROVED' AND s.source_id COLLATE "C" ~ '^[a-z][a-z0-9-]{{0,47}}$'
          AND coalesce(s.terms_url ~ '^https://[^/?#[:space:]]+',false)
          AND m.valid_from<=statement_timestamp()
          AND (m.valid_until IS NULL OR statement_timestamp()<m.valid_until)
        UNION ALL
        SELECT s.source_id,a.asset_id,'FIXTURE_ONLY'::text,'FIXTURE'::text
        FROM public.sources AS s JOIN fixture_scope AS f ON f.source_id=s.source_id
        JOIN public.assets AS a ON a.asset_id=f.asset_id AND a.active
        JOIN canonical AS c ON c.asset_id=a.asset_id AND c.unit=a.unit
        WHERE public.dn_fixture_db() AND s.enabled AND s.origin_kind='FIXTURE'
          AND s.rights_status='FIXTURE'
      )
      SELECT source_id,array_agg(DISTINCT asset_id ORDER BY asset_id) AS asset_ids,admission,rights
      FROM admitted GROUP BY source_id,admission,rights
    """)
    op.execute(f"REVOKE ALL ON {_VIEW} FROM PUBLIC")
    op.execute(f"""DO $$ BEGIN
      IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname='deepnull_worker') THEN
        REVOKE ALL ON {_VIEW} FROM deepnull_worker;
      END IF;
      IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname='deepnull_api') THEN
        REVOKE ALL ON {_VIEW} FROM deepnull_api;
        GRANT SELECT ON {_VIEW} TO deepnull_api;
      END IF;
    END $$""")


def downgrade() -> None:
    # Production rollback is restore/redeploy; never remove a live read contract in place.
    op.execute("""DO $$ BEGIN IF NOT public.dn_fixture_db() THEN
        RAISE EXCEPTION 'Downgrade restricted to disposable fixture/test databases';
        END IF; END $$""")
    op.execute(f"DROP VIEW {_VIEW}")
