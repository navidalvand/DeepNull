"""Private fixture-only point-in-time market series projections."""

from alembic import op

revision = "p09_0008"
down_revision = "p08_0007"
branch_labels = None
depends_on = None

_VIEWS = ("api_fixture_series_sources", "api_fixture_series_points", "api_fixture_series_bars")


def upgrade() -> None:
    for stmt in (
        """CREATE VIEW public.api_fixture_series_sources WITH (security_barrier=true) AS
          SELECT s.source_id FROM public.sources AS s WHERE public.dn_fixture_db()
            AND s.source_id IN ('fixture:p01','fixture:archive-demo:v1')
            AND s.origin_kind='FIXTURE' AND s.rights_status='FIXTURE' AND s.enabled""",
        """CREATE VIEW public.api_fixture_series_points WITH (security_barrier=true) AS
          WITH normalized AS (
            SELECT o.asset_id,o.source_id,o.event_key,o.revision,o.event_at,o.available_at,
              o.ingested_at,o.availability_basis,o.quality,o.kind,o.price,o.price_unit AS unit,
              -- Non-authoritative or impossible timestamps never establish
              -- knowledge of a correction before its recorded receipt.
              CASE WHEN o.availability_basis NOT IN ('LIVE_OBSERVED','PROVIDER_RELEASE')
                     OR o.event_at>o.available_at THEN greatest(o.available_at,o.ingested_at)
                   ELSE o.available_at END AS known_at
            FROM public.market_observations o JOIN public.api_fixture_series_sources s USING(source_id)
            JOIN public.assets a ON a.asset_id=o.asset_id AND a.active
          ), moments AS (
            SELECT n.*, max(n.revision) OVER (
              PARTITION BY n.asset_id,n.source_id,n.event_key ORDER BY n.known_at,n.revision
              ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
            ) AS latest_revision
            FROM normalized n WHERE n.known_at<=statement_timestamp()
          ), validity AS (
            SELECT m.*, lead(m.known_at) OVER (
              PARTITION BY m.asset_id,m.source_id,m.event_key ORDER BY m.known_at,m.revision
            ) AS superseded_at
            FROM moments m WHERE m.revision=m.latest_revision
          )
          SELECT asset_id,source_id,kind,event_at,available_at,price,unit,
            known_at AS valid_from,superseded_at AS valid_until
          FROM validity WHERE quality='VALID' AND kind IN ('QUOTE','TRADE')
            AND availability_basis IN ('LIVE_OBSERVED','PROVIDER_RELEASE')
            AND event_at<=available_at
            AND (superseded_at IS NULL OR known_at<superseded_at)""",
        """CREATE VIEW public.api_fixture_series_bars WITH (security_barrier=true) AS
          WITH moments AS (
            SELECT b.asset_id,b.source_id,b.grid_minutes,b.starts_at,b.ends_at,b.available_at,
              b.revision,b.price_unit AS unit,b.open_price,b.high_price,b.low_price,b.close_price,
              b.volume,b.volume_unit,b.kind,b.completeness,
              max(b.revision) OVER (
                PARTITION BY b.asset_id,b.source_id,b.grid_minutes,b.starts_at ORDER BY b.available_at,b.revision
                ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
              ) AS latest_revision
            FROM deepnull_private.market_bars b JOIN public.api_fixture_series_sources s USING(source_id)
            JOIN public.assets a ON a.asset_id=b.asset_id AND a.active
            WHERE b.available_at<=statement_timestamp() AND b.grid_minutes IN (5,10,15,30,60)
          ), validity AS (
            SELECT m.*, lead(m.available_at) OVER (
              PARTITION BY m.asset_id,m.source_id,m.grid_minutes,m.starts_at ORDER BY m.available_at,m.revision
            ) AS superseded_at
            FROM moments m WHERE m.revision=m.latest_revision
          )
          SELECT asset_id,source_id,grid_minutes,starts_at,ends_at,available_at,unit,
            open_price,high_price,low_price,close_price,volume,volume_unit,
            available_at AS valid_from,superseded_at AS valid_until
          FROM validity WHERE kind='PROVIDER_BAR' AND completeness='COMPLETE'
            AND (superseded_at IS NULL OR available_at<superseded_at)""",
    ):
        op.execute(stmt)
    for view in _VIEWS:
        op.execute(f"REVOKE ALL ON public.{view} FROM PUBLIC")
        op.execute(f"""DO $$ BEGIN
          IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname='deepnull_worker') THEN
            REVOKE ALL ON public.{view} FROM deepnull_worker;
          END IF;
          IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname='deepnull_api') THEN
            REVOKE ALL ON public.{view} FROM deepnull_api;
            GRANT SELECT ON public.{view} TO deepnull_api;
          END IF;
        END $$""")


def downgrade() -> None:
    op.execute("""DO $$ BEGIN IF NOT public.dn_fixture_db() THEN
        RAISE EXCEPTION 'Downgrade restricted to disposable fixture/test databases';
        END IF; END $$""")
    for view in reversed(_VIEWS):
        op.execute(f"DROP VIEW public.{view}")
