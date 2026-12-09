"""Append-only invalidation evidence for the physical NO_SIGNAL fixture archive."""

from alembic import op

revision = "p09_0013"
down_revision = "p09_0012"
branch_labels = None
depends_on = None

_TABLE = "deepnull_private.forecast_events"
_GUARD = "deepnull_private.guard_fixture_forecast_invalidation()"
_VIEW = "public.api_fixture_forecast_invalidations"


def upgrade() -> None:
    for stmt in (
        """CREATE TABLE deepnull_private.forecast_events (
          event_id uuid PRIMARY KEY CHECK(event_id<>'00000000-0000-0000-0000-000000000000'),
          forecast_id uuid NOT NULL REFERENCES deepnull_private.forecasts(forecast_id),
          event_type text NOT NULL DEFAULT 'INVALIDATED' CHECK(event_type='INVALIDATED'),
          reason text NOT NULL CHECK(reason IN ('SOURCE_CONFLICT','DATA_STALE','MODE_CHANGED','MODEL_REVOKED')),
          recorded_at timestamptz NOT NULL CHECK(isfinite(recorded_at)),
          actor_db_role text NOT NULL CHECK(actor_db_role='deepnull_migrate'),
          CHECK(public.dn_fixture_db()),
          UNIQUE(forecast_id,reason)
        )""",
        """CREATE FUNCTION deepnull_private.guard_fixture_forecast_invalidation()
          RETURNS trigger LANGUAGE plpgsql SECURITY INVOKER
          SET search_path=pg_catalog,pg_temp AS $guard$
        DECLARE
          issued timestamptz;
          stamp timestamptz;
        BEGIN
          IF NOT public.dn_fixture_db()
             OR SESSION_USER<>'deepnull_migrate' OR CURRENT_USER<>SESSION_USER
             OR pg_catalog.current_setting('transaction_isolation')<>'read committed'
             OR pg_catalog.current_setting('transaction_read_only')<>'off'
             OR pg_catalog.current_setting('session_replication_role')<>'origin'
             OR NOT EXISTS (
               SELECT
               FROM pg_catalog.pg_roles r
               JOIN pg_catalog.pg_stat_activity physical ON physical.usesysid=r.oid
               JOIN pg_catalog.pg_database db ON db.oid=physical.datid
               JOIN pg_catalog.pg_namespace private ON private.nspname='deepnull_private'
               JOIN pg_catalog.pg_class ledger
                 ON ledger.relnamespace=private.oid AND ledger.relname='forecast_events'
               WHERE physical.pid=pg_catalog.pg_backend_pid() AND r.rolname=SESSION_USER
                 AND db.datdba=r.oid AND db.datname=pg_catalog.current_database()
                 AND private.nspowner=r.oid AND ledger.relowner=r.oid AND ledger.relkind='r'
                 AND r.rolcanlogin AND NOT (r.rolinherit OR r.rolsuper OR r.rolcreatedb
                   OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls)
                 AND NOT EXISTS (SELECT FROM pg_catalog.pg_auth_members membership
                                 WHERE r.oid IN (membership.roleid,membership.member))
             ) THEN
            RAISE EXCEPTION 'Invalidation requires the dedicated fixture migrator'
              USING ERRCODE='42501';
          END IF;

          IF NEW.recorded_at IS NOT NULL OR NEW.actor_db_role IS NOT NULL THEN
            RAISE EXCEPTION 'Invalidation actor and time are database-recorded only'
              USING ERRCODE='23514';
          END IF;

          SELECT f.issued_at INTO issued FROM deepnull_private.forecasts f
          JOIN deepnull_private.forecast_slots s ON s.slot_id=f.slot_id
          WHERE f.forecast_id=NEW.forecast_id AND f.issuance_kind='FIXTURE'
            AND f.status='NO_SIGNAL' AND s.state='FINAL' AND s.generation=f.generation
          FOR KEY SHARE OF f,s;
          IF NOT FOUND THEN
            RAISE EXCEPTION 'Invalidation needs an exact finalized fixture abstention'
              USING ERRCODE='23514';
          END IF;

          stamp := pg_catalog.clock_timestamp();
          IF stamp<=issued THEN
            RAISE EXCEPTION 'Invalidation must be recorded after fixture issuance'
              USING ERRCODE='23514';
          END IF;
          NEW.recorded_at := stamp;
          NEW.actor_db_role := SESSION_USER::text;
          RETURN NEW;
        END
        $guard$""",
        """CREATE TRIGGER validate_fixture_forecast_event BEFORE INSERT
          ON deepnull_private.forecast_events FOR EACH ROW
          EXECUTE FUNCTION deepnull_private.guard_fixture_forecast_invalidation()""",
        """CREATE TRIGGER immutable_fixture_forecast_event BEFORE UPDATE OR DELETE OR TRUNCATE
          ON deepnull_private.forecast_events FOR EACH STATEMENT
          EXECUTE FUNCTION public.dn_immutable()""",
        """CREATE VIEW public.api_fixture_forecast_invalidations WITH (security_barrier=true) AS
          SELECT e.forecast_id,e.recorded_at AS invalidated_at,e.reason
          FROM deepnull_private.forecast_events e
          JOIN deepnull_private.forecasts f ON f.forecast_id=e.forecast_id
          JOIN deepnull_private.forecast_slots s ON s.slot_id=f.slot_id
          WHERE public.dn_fixture_db() AND e.event_type='INVALIDATED' AND e.recorded_at>f.issued_at
            AND f.issuance_kind='FIXTURE' AND f.status='NO_SIGNAL'
            AND s.state='FINAL' AND s.generation=f.generation""",
    ):
        op.execute(stmt)
    for obj in (f"TABLE {_TABLE}", f"FUNCTION {_GUARD}", f"TABLE {_VIEW}"):
        op.execute(f"REVOKE ALL ON {obj} FROM PUBLIC")
        op.execute(f"""DO $$ BEGIN
          IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname='deepnull_worker') THEN
            REVOKE ALL ON {obj} FROM deepnull_worker;
          END IF;
          IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname='deepnull_api') THEN
            REVOKE ALL ON {obj} FROM deepnull_api;
          END IF;
        END $$""")
    op.execute(f"""DO $$ BEGIN
      IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname='deepnull_api') THEN
        GRANT SELECT ON {_VIEW} TO deepnull_api;
      END IF;
    END $$""")


def downgrade() -> None:
    op.execute("""DO $$ BEGIN IF NOT public.dn_fixture_db() THEN
        RAISE EXCEPTION 'Downgrade restricted to disposable fixture/test databases';
        END IF; END $$""")
    op.execute(f"DROP VIEW {_VIEW}")
    op.execute(f"DROP TABLE {_TABLE}")
    op.execute(f"DROP FUNCTION {_GUARD}")
