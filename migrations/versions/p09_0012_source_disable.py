"""Private, disable-only market source control with immutable audit (F13/DN-034)."""

from alembic import op

revision = "p09_0012"
down_revision = "p05_0011"
branch_labels = None
depends_on = None

_LEDGER = "deepnull_private.market_source_disable_events"
_FUNCTION = "deepnull_private.disable_market_source(text,text,text)"


def upgrade() -> None:
    for stmt in (
        """CREATE TABLE deepnull_private.market_source_disable_events (
          event_id uuid PRIMARY KEY,
          source_id text NOT NULL REFERENCES public.sources(source_id),
          source_config_version text NOT NULL CHECK(
            source_config_version COLLATE "C" ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$'),
          enabled_before boolean NOT NULL CHECK(enabled_before),
          enabled_after boolean NOT NULL CHECK(NOT enabled_after),
          actor_db_role text NOT NULL CHECK(actor_db_role='deepnull_migrate'),
          reason_sha256 text NOT NULL CHECK(reason_sha256 COLLATE "C" ~ '^[0-9a-f]{64}$'),
          event_sha256 text NOT NULL UNIQUE CHECK(event_sha256 COLLATE "C" ~ '^[0-9a-f]{64}$'),
          recorded_at timestamptz NOT NULL CHECK(isfinite(recorded_at)),
          CHECK(NOT public.dn_fixture_db()),
          CHECK(source_id COLLATE "C" ~ '^[a-z0-9][a-z0-9_.:-]{0,127}$'
                AND source_id COLLATE "C" !~ '^(fixture|synthetic|test|mock)([_.:-]|$)')
        )""",
        """CREATE TRIGGER market_source_disable_immutable BEFORE UPDATE OR DELETE OR TRUNCATE
          ON deepnull_private.market_source_disable_events FOR EACH STATEMENT
          EXECUTE FUNCTION public.dn_immutable()""",
        """CREATE FUNCTION deepnull_private.disable_market_source(
          requested_source_id text, expected_version text, reason_digest text
        ) RETURNS TABLE(result_status text,audit_event_sha256 text,audit_recorded_at timestamptz)
          LANGUAGE plpgsql SECURITY INVOKER
          SET search_path = pg_catalog, pg_temp
          SET timezone = 'UTC' AS $disable$
        DECLARE
          current_version text;
          source_enabled boolean;
          source_origin text;
          principal text := SESSION_USER::text;
          audit_id uuid;
          audit_sha text;
          stamped_at timestamptz;
        BEGIN
          IF principal <> 'deepnull_migrate' OR CURRENT_USER <> SESSION_USER
             OR public.dn_fixture_db()
             OR current_setting('transaction_isolation') <> 'read committed'
             OR current_setting('transaction_read_only') <> 'off'
             OR current_setting('session_replication_role') <> 'origin'
             OR NOT EXISTS (
               SELECT
               FROM pg_catalog.pg_roles r
               JOIN pg_catalog.pg_stat_activity physical ON physical.usesysid=r.oid
               JOIN pg_catalog.pg_database db ON db.oid=physical.datid
               JOIN pg_catalog.pg_namespace private ON private.nspname='deepnull_private'
               JOIN pg_catalog.pg_class ledger
                 ON ledger.relnamespace=private.oid AND ledger.relname='market_source_disable_events'
               JOIN pg_catalog.pg_class registry ON registry.oid='public.sources'::regclass
               WHERE r.rolname=principal AND physical.pid=pg_catalog.pg_backend_pid()
                 AND db.datname=pg_catalog.current_database() AND db.datdba=r.oid
                 AND r.rolcanlogin AND NOT (r.rolinherit OR r.rolsuper OR r.rolcreatedb
                   OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls)
                 AND private.nspowner=r.oid AND ledger.relowner=r.oid AND registry.relowner=r.oid
                 AND ledger.relkind='r' AND registry.relkind='r'
                 AND NOT EXISTS (SELECT FROM pg_catalog.pg_auth_members membership
                                 WHERE r.oid IN (membership.roleid,membership.member))
             ) THEN
            RAISE EXCEPTION 'Source control requires the dedicated authentic migrator'
              USING ERRCODE='42501';
          END IF;

          IF requested_source_id IS NULL OR expected_version IS NULL OR reason_digest IS NULL
             OR requested_source_id COLLATE "C" !~ '^[a-z0-9][a-z0-9_.:-]{0,127}$'
             OR requested_source_id COLLATE "C" ~ '^(fixture|synthetic|test|mock)([_.:-]|$)'
             OR expected_version COLLATE "C" !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$'
             OR reason_digest COLLATE "C" !~ '^[0-9a-f]{64}$' THEN
            RAISE EXCEPTION 'Source control requires an exact source, configuration and reason digest'
              USING ERRCODE='22023';
          END IF;

          -- Exclusive against the p02_0002 ingestion admission FOR SHARE and p02_0010
          -- receipt/epoch admission. The lock lasts through both update and event commit.
          SELECT s.config_version,s.enabled,s.origin_kind
            INTO current_version,source_enabled,source_origin
            FROM public.sources AS s
            WHERE s.source_id=requested_source_id AND s.source_id COLLATE "C"=requested_source_id
            FOR UPDATE;
          IF NOT FOUND OR source_origin IS DISTINCT FROM 'AUTHENTIC' THEN
            RAISE EXCEPTION 'Exact source scope was not found' USING ERRCODE='P0002';
          END IF;
          IF current_version COLLATE "C" IS DISTINCT FROM expected_version THEN
            RAISE EXCEPTION 'Source configuration changed; re-read before retrying'
              USING ERRCODE='40001';
          END IF;
          IF NOT source_enabled THEN
            RETURN QUERY SELECT 'ALREADY_DISABLED'::text,NULL::text,NULL::timestamptz;
            RETURN;
          END IF;

          UPDATE public.sources AS s SET enabled=false
          WHERE s.source_id=requested_source_id AND s.source_id COLLATE "C"=requested_source_id
            AND s.enabled;  -- Existing trigger revokes current live admission epochs.
          IF NOT FOUND THEN
            RAISE EXCEPTION 'Source control could not establish the exact disabled state'
              USING ERRCODE='55000';
          END IF;

          audit_id := pg_catalog.gen_random_uuid();
          stamped_at := pg_catalog.clock_timestamp();
          -- Canonical v1 byte payload: JSON array of bounded ASCII fields and
          -- exact integer UTC microseconds. Recorded time is not commit visibility.
          audit_sha := pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
            pg_catalog.jsonb_build_array(
              'deepnull.market-source-disable.v1',audit_id::text,requested_source_id,
              current_version,true,false,principal,reason_digest,
              (extract(epoch FROM stamped_at)*1000000)::bigint
            )::text,'UTF8'
          )),'hex');
          INSERT INTO deepnull_private.market_source_disable_events
            (event_id,source_id,source_config_version,enabled_before,enabled_after,
             actor_db_role,reason_sha256,event_sha256,recorded_at)
          VALUES (audit_id,requested_source_id,current_version,true,false,
                  principal,reason_digest,audit_sha,stamped_at);
          RETURN QUERY SELECT 'DISABLED'::text,audit_sha,stamped_at;
        END
        $disable$""",
    ):
        op.execute(stmt)
    for obj in (f"TABLE {_LEDGER}", f"FUNCTION {_FUNCTION}"):
        op.execute(f"REVOKE ALL ON {obj} FROM PUBLIC")
        op.execute(f"""DO $$ BEGIN
          IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname='deepnull_worker') THEN
            REVOKE ALL ON {obj} FROM deepnull_worker;
          END IF;
          IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname='deepnull_api') THEN
            REVOKE ALL ON {obj} FROM deepnull_api;
          END IF;
        END $$""")


def downgrade() -> None:
    op.execute("""DO $$ BEGIN IF NOT public.dn_fixture_db() THEN
        RAISE EXCEPTION 'Downgrade restricted to disposable fixture/test databases';
        END IF; END $$""")
    op.execute(f"DROP FUNCTION {_FUNCTION}")
    op.execute(f"DROP TABLE {_LEDGER}")
