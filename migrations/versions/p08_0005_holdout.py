"""Private first-access reservation and write-once holdout evidence (DN-028).

No artifact loader or evaluator is installed. A future offline operator must verify the
original signed cohort/preregistration, commit a reservation in a dedicated transaction
before reading any holdout outcomes, and never retry a consumed reservation. Restore a
verified ledger along with artifact state; an older backup cannot make a cohort unused.
"""

from alembic import op

revision = "p08_0005"
down_revision = "p09_0004"
branch_labels = None
depends_on = None

_TABLES = ("holdout_accesses", "holdout_results")
_FUNCTIONS = ("stamp_holdout_access", "stamp_holdout_result")


def upgrade() -> None:
    for stmt in (
        """CREATE TABLE deepnull_private.holdout_accesses (
          access_id uuid PRIMARY KEY CHECK(access_id <> '00000000-0000-0000-0000-000000000000'),
          asset_id text NOT NULL REFERENCES public.assets(asset_id)
            CHECK(asset_id='GOLD_18K_IRR_PER_GRAM'),
          grid_minutes smallint NOT NULL CHECK(grid_minutes IN (5,10,15,30,60)),
          origin_kind text NOT NULL CHECK(origin_kind='AUTHENTIC' AND NOT public.dn_fixture_db()),
          first_origin timestamptz NOT NULL,
          last_origin timestamptz NOT NULL,
          origin_count bigint NOT NULL CHECK(origin_count>0),
          origins_sha256 text NOT NULL CHECK(origins_sha256 ~ '^[0-9a-f]{64}$'),
          dataset_sha256 text NOT NULL CHECK(dataset_sha256 ~ '^[0-9a-f]{64}$'),
          split_sha256 text NOT NULL CHECK(split_sha256 ~ '^[0-9a-f]{64}$'),
          preregistration_sha256 text NOT NULL CHECK(preregistration_sha256 ~ '^[0-9a-f]{64}$'),
          comparison_sha256 text NOT NULL CHECK(comparison_sha256 ~ '^[0-9a-f]{64}$'),
          authorization_sha256 text NOT NULL UNIQUE CHECK(authorization_sha256 ~ '^[0-9a-f]{64}$'),
          preregistered_at timestamptz NOT NULL,
          actor text NOT NULL CHECK(actor ~ '^[a-z0-9][a-z0-9_.:@-]{0,95}$'),
          reserved_at timestamptz NOT NULL,
          reserved_by_db_role name NOT NULL,
          reservation_xact xid8 NOT NULL,
          CHECK(isfinite(first_origin) AND isfinite(last_origin) AND first_origin<=last_origin),
          CHECK((first_origin=last_origin)=(origin_count=1)),
          CHECK(isfinite(preregistered_at) AND preregistered_at<reserved_at
            AND last_origin+interval '60 minutes'<=reserved_at),
          UNIQUE(asset_id,grid_minutes,origins_sha256),
          UNIQUE(asset_id,grid_minutes,split_sha256),
          CONSTRAINT holdout_access_no_reuse EXCLUDE USING gist (
            asset_id WITH =,grid_minutes WITH =,tstzrange(first_origin,last_origin,'[]') WITH &&
          )
        )""",
        """CREATE TABLE deepnull_private.holdout_results (
          access_id uuid PRIMARY KEY REFERENCES deepnull_private.holdout_accesses(access_id),
          status text NOT NULL CHECK(status IN ('PASS','FAIL','ABORTED')),
          report_sha256 text NOT NULL UNIQUE CHECK(report_sha256 ~ '^[0-9a-f]{64}$'),
          review_sha256 text UNIQUE CHECK(review_sha256 ~ '^[0-9a-f]{64}$'),
          actor text NOT NULL CHECK(actor ~ '^[a-z0-9][a-z0-9_.:@-]{0,95}$'),
          recorded_at timestamptz NOT NULL,
          recorded_by_db_role name NOT NULL,
          CHECK((status='ABORTED')=(review_sha256 IS NULL))
        )""",
        """CREATE FUNCTION deepnull_private.stamp_holdout_access() RETURNS trigger
          LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $guard$
        BEGIN
          NEW.reserved_at := clock_timestamp();
          NEW.reserved_by_db_role := SESSION_USER;
          NEW.reservation_xact := pg_current_xact_id();
          RETURN NEW;
        END
        $guard$""",
        """CREATE FUNCTION deepnull_private.stamp_holdout_result() RETURNS trigger
          LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $guard$
        DECLARE
          reserved_xact xid8;
          reserved_time timestamptz;
        BEGIN
          SELECT r.reservation_xact,r.reserved_at INTO reserved_xact,reserved_time
            FROM deepnull_private.holdout_accesses r WHERE r.access_id=NEW.access_id;
          IF NOT FOUND THEN
            RAISE EXCEPTION 'No committed holdout reservation' USING ERRCODE='23503';
          END IF;
          IF reserved_xact=pg_current_xact_id() THEN
            RAISE EXCEPTION 'Holdout result requires an earlier reservation transaction'
              USING ERRCODE='23514';
          END IF;
          NEW.recorded_at := clock_timestamp();
          IF NEW.recorded_at<reserved_time THEN
            RAISE EXCEPTION 'Holdout result clock regressed before reservation' USING ERRCODE='23514';
          END IF;
          NEW.recorded_by_db_role := SESSION_USER;
          RETURN NEW;
        END
        $guard$""",
        """CREATE TRIGGER stamp_holdout_access BEFORE INSERT ON deepnull_private.holdout_accesses
          FOR EACH ROW EXECUTE FUNCTION deepnull_private.stamp_holdout_access()""",
        """CREATE TRIGGER stamp_holdout_result BEFORE INSERT ON deepnull_private.holdout_results
          FOR EACH ROW EXECUTE FUNCTION deepnull_private.stamp_holdout_result()""",
    ):
        op.execute(stmt)
    for table in _TABLES:
        op.execute(f"REVOKE ALL ON deepnull_private.{table} FROM PUBLIC")
        op.execute(
            f"CREATE TRIGGER immutable_holdout_ledger BEFORE UPDATE OR DELETE OR TRUNCATE "
            f"ON deepnull_private.{table} FOR EACH STATEMENT EXECUTE FUNCTION public.dn_immutable()"
        )
    for function in _FUNCTIONS:
        op.execute(f"REVOKE ALL ON FUNCTION deepnull_private.{function}() FROM PUBLIC")
    op.execute("""DO $$ DECLARE
      role_name text;
    BEGIN
      FOREACH role_name IN ARRAY ARRAY['deepnull_worker','deepnull_api'] LOOP
        IF EXISTS(SELECT FROM pg_roles WHERE rolname=role_name) THEN
          EXECUTE format('REVOKE ALL ON deepnull_private.holdout_accesses,
            deepnull_private.holdout_results FROM %I',role_name);
          EXECUTE format('REVOKE ALL ON FUNCTION deepnull_private.stamp_holdout_access(),
            deepnull_private.stamp_holdout_result() FROM %I',role_name);
        END IF;
      END LOOP;
    END $$""")


def downgrade() -> None:
    op.execute("""DO $$ BEGIN IF NOT public.dn_fixture_db() THEN
        RAISE EXCEPTION 'Downgrade restricted to disposable fixture/test databases (holdout ledger)';
        END IF; END $$""")
    for table in reversed(_TABLES):
        op.execute(f"DROP TABLE deepnull_private.{table}")
    for function in reversed(_FUNCTIONS):
        op.execute(f"DROP FUNCTION deepnull_private.{function}()")
