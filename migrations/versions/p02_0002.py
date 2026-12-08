"""Enforce market write admission and receipt-only provenance in PostgreSQL."""

from alembic import op

revision = "p02_0002"
down_revision = "p01_0001"
branch_labels = None
depends_on = None

_TABLES = ("ingest_runs", "market_observations", "source_watermarks")


def upgrade() -> None:
    op.execute("""
      DO $$ BEGIN
        IF NOT public.dn_fixture_db() AND EXISTS (
          SELECT FROM public.market_observations
          WHERE availability_basis <> 'UNKNOWN' OR available_at <> ingested_at
            OR event_at > ingested_at OR ingested_at > clock_timestamp()
        ) THEN
          RAISE EXCEPTION 'Existing authentic provenance requires operator review before migration';
        END IF;
      END $$
    """)
    op.execute("CREATE SCHEMA deepnull_private")
    op.execute("REVOKE ALL ON SCHEMA deepnull_private FROM PUBLIC")
    op.execute("""
      CREATE FUNCTION deepnull_private.require_admitted_market_source()
      RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
      SET search_path = pg_catalog, pg_temp
      AS $guard$
      DECLARE
        registered_origin text;
        registered_rights text;
        registered_terms text;
        registered_version text;
        registered_enabled boolean;
      BEGIN
        IF TG_OP='UPDATE' THEN
          IF OLD.source_id IS DISTINCT FROM NEW.source_id OR
             OLD.stream_key IS DISTINCT FROM NEW.stream_key THEN
            RAISE EXCEPTION 'Cannot change a market watermark identity' USING ERRCODE='23514';
          END IF;
        END IF;

        -- The owner can lock the source row without granting UPDATE to the worker.
        -- FOR SHARE conflicts with enabled/rights UPDATE and remains held to commit.
        SELECT s.origin_kind,s.rights_status,s.terms_url,s.config_version,s.enabled
          INTO registered_origin,registered_rights,registered_terms,registered_version,registered_enabled
          FROM public.sources AS s WHERE s.source_id=NEW.source_id FOR SHARE;
        IF NOT FOUND OR registered_enabled IS DISTINCT FROM true THEN
          RAISE EXCEPTION 'Market write requires an admitted source' USING ERRCODE='42501';
        END IF;

        IF public.dn_fixture_db() THEN
          IF registered_origin <> 'FIXTURE' OR registered_rights <> 'FIXTURE'
             OR left(NEW.source_id,8) <> 'fixture:' THEN
            RAISE EXCEPTION 'Market write requires a fixture source' USING ERRCODE='42501';
          END IF;
        ELSE
          IF registered_origin <> 'AUTHENTIC' OR registered_rights <> 'APPROVED'
             OR left(NEW.source_id,8) = 'fixture:'
             OR NOT coalesce(registered_terms ~ '^https://[^/?#[:space:]]+',false) THEN
            RAISE EXCEPTION 'Market write requires authentic source rights' USING ERRCODE='42501';
          END IF;
          IF TG_TABLE_NAME='ingest_runs' THEN
            IF (NEW.counts->>'source_config_version') IS DISTINCT FROM registered_version THEN
              RAISE EXCEPTION 'Market write requires the locked source configuration'
                USING ERRCODE='42501';
            END IF;
          ELSIF TG_TABLE_NAME='market_observations' THEN
            IF NEW.availability_basis IS DISTINCT FROM 'UNKNOWN'
               OR NEW.available_at IS DISTINCT FROM NEW.ingested_at
               OR NEW.event_at > NEW.ingested_at OR NEW.ingested_at > clock_timestamp() THEN
              RAISE EXCEPTION 'Authentic historical writes require receipt-only provenance'
                USING ERRCODE='23514';
            END IF;
          END IF;
        END IF;
        RETURN NEW;
      END
      $guard$
    """)
    op.execute(
        "REVOKE ALL ON FUNCTION deepnull_private.require_admitted_market_source() FROM PUBLIC"
    )
    for table in _TABLES:
        events = "INSERT OR UPDATE" if table == "source_watermarks" else "INSERT"
        op.execute(
            f"CREATE TRIGGER market_write_requires_admission BEFORE {events} ON public.{table} "
            "FOR EACH ROW EXECUTE FUNCTION deepnull_private.require_admitted_market_source()"
        )


def downgrade() -> None:
    # Never remove admission controls from an authentic service database.
    op.execute("""DO $$ BEGIN IF NOT public.dn_fixture_db() THEN
        RAISE EXCEPTION 'Downgrade restricted to disposable fixture/test databases';
        END IF; END $$""")
    for table in reversed(_TABLES):
        op.execute(f"DROP TRIGGER market_write_requires_admission ON public.{table}")
    op.execute("DROP FUNCTION deepnull_private.require_admitted_market_source()")
    op.execute("DROP SCHEMA deepnull_private")
