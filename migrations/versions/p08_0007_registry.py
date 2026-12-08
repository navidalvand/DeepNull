"""Private whole-bundle model registry and audited atomic pointer intents (DN-029).

No runtime grants or publication-mode switch. Adapters authenticate policy evidence;
these fences enforce chronology, scope, current version, and exact evidence linkage.
"""

from alembic import op

revision = "p08_0007"
down_revision = "p09_0006"
branch_labels = None
depends_on = None

_TABLES = ("registry_scopes", "model_bundles", "model_lifecycle_events", "model_pointer_events")
_FUNCTIONS = ("check_model_lifecycle", "check_model_pointer", "require_model_registration")


def upgrade() -> None:
    for stmt in (
        """CREATE DOMAIN deepnull_private.registry_sha AS text
          CHECK(VALUE ~ '^[0-9a-f]{64}$')""",
        """CREATE TABLE deepnull_private.registry_scopes (
          asset_id text NOT NULL REFERENCES public.assets(asset_id)
            CHECK(asset_id='GOLD_18K_IRR_PER_GRAM'),
          grid_minutes smallint NOT NULL CHECK(grid_minutes IN (5,10,15,30,60)),
          track text NOT NULL CHECK(track IN ('MARKET_ONLY','AUGMENTED')),
          initial_at timestamptz NOT NULL CHECK(isfinite(initial_at) AND initial_at<=clock_timestamp()),
          initial_state_sha deepnull_private.registry_sha NOT NULL,
          PRIMARY KEY(asset_id,grid_minutes,track)
        )""",
        """CREATE TABLE deepnull_private.model_bundles (
          bundle_sha deepnull_private.registry_sha PRIMARY KEY,
          asset_id text NOT NULL, grid_minutes smallint NOT NULL, track text NOT NULL,
          origin_kind text NOT NULL CHECK(origin_kind IN ('FIXTURE','AUTHENTIC')),
          research_only boolean NOT NULL,
          model_sha deepnull_private.registry_sha NOT NULL,
          feature_sha deepnull_private.registry_sha NOT NULL,
          calibration_sha deepnull_private.registry_sha NOT NULL,
          policy_sha deepnull_private.registry_sha NOT NULL,
          dataset_sha deepnull_private.registry_sha NOT NULL,
          split_sha deepnull_private.registry_sha NOT NULL,
          preregistration_sha deepnull_private.registry_sha NOT NULL,
          build_sha deepnull_private.registry_sha NOT NULL,
          submitting_actor text NOT NULL CHECK(submitting_actor ~ '^[a-z0-9][a-z0-9_.:@-]{0,95}$'),
          preregistered_owner text NOT NULL CHECK(preregistered_owner ~ '^[a-z0-9][a-z0-9_.:@-]{0,95}$'),
          preregistered_at timestamptz NOT NULL CHECK(isfinite(preregistered_at)),
          min_sessions bigint NOT NULL CHECK(min_sessions>=30),
          min_nonoverlap bigint NOT NULL CHECK(min_nonoverlap>=200),
          FOREIGN KEY(asset_id,grid_minutes,track)
            REFERENCES deepnull_private.registry_scopes(asset_id,grid_minutes,track),
          CHECK((origin_kind='FIXTURE')=public.dn_fixture_db()),
          CHECK(origin_kind<>'FIXTURE' OR research_only)
        )""",
        """CREATE TABLE deepnull_private.model_lifecycle_events (
          event_sha deepnull_private.registry_sha PRIMARY KEY,
          bundle_sha deepnull_private.registry_sha NOT NULL
            REFERENCES deepnull_private.model_bundles(bundle_sha),
          generation bigint NOT NULL CHECK(generation>=1),
          previous_sha deepnull_private.registry_sha,
          state_sha deepnull_private.registry_sha NOT NULL CHECK(state_sha IS DISTINCT FROM previous_sha),
          action text NOT NULL CHECK(action IN ('REGISTER','VALIDATE','ADMIT_SHADOW','APPROVE','REJECT','RETIRE')),
          stage text NOT NULL CHECK(stage IN ('CANDIDATE','VALIDATED','SHADOW','APPROVED','REJECTED','RETIRED')),
          actor text NOT NULL CHECK(actor ~ '^[a-z0-9][a-z0-9_.:@-]{0,95}$'),
          actor_role text NOT NULL CHECK(actor_role IN ('ENGINEER','REVIEWER','OPERATOR','OWNER')),
          reason_sha deepnull_private.registry_sha NOT NULL,
          evidence_sha deepnull_private.registry_sha,
          pointer_guard_sha deepnull_private.registry_sha,
          holdout_access_id uuid REFERENCES deepnull_private.holdout_results(access_id),
          holdout_report_sha deepnull_private.registry_sha,
          holdout_review_sha deepnull_private.registry_sha,
          holdout_cohort_sha deepnull_private.registry_sha,
          prospective_sha deepnull_private.registry_sha,
          prospective_review_sha deepnull_private.registry_sha,
          shadow_ledger_sha deepnull_private.registry_sha,
          owner_receipt_sha deepnull_private.registry_sha,
          eligible_sessions bigint,
          nonoverlap_matured bigint,
          action_at timestamptz NOT NULL CHECK(isfinite(action_at)),
          recorded_at timestamptz NOT NULL,
          recorded_by_db_role name NOT NULL,
          UNIQUE(bundle_sha,generation),
          CHECK((holdout_access_id IS NULL AND holdout_report_sha IS NULL AND holdout_review_sha IS NULL
                AND holdout_cohort_sha IS NULL)
            OR (holdout_access_id IS NOT NULL AND holdout_report_sha IS NOT NULL
                AND holdout_review_sha IS NOT NULL AND holdout_cohort_sha IS NOT NULL
                AND action IN ('VALIDATE','REJECT'))),
          CHECK((action='APPROVE' AND prospective_sha IS NOT NULL AND prospective_review_sha IS NOT NULL
                 AND shadow_ledger_sha IS NOT NULL
                 AND owner_receipt_sha IS NOT NULL AND eligible_sessions>=30
                 AND eligible_sessions IS NOT NULL AND nonoverlap_matured>=200
                 AND nonoverlap_matured IS NOT NULL)
             OR (action<>'APPROVE' AND prospective_sha IS NULL AND prospective_review_sha IS NULL
                 AND shadow_ledger_sha IS NULL
                 AND owner_receipt_sha IS NULL AND eligible_sessions IS NULL AND nonoverlap_matured IS NULL)),
          CHECK((action='RETIRE')=(pointer_guard_sha IS NOT NULL))
        )""",
        """CREATE TABLE deepnull_private.model_pointer_events (
          event_sha deepnull_private.registry_sha PRIMARY KEY,
          asset_id text NOT NULL, grid_minutes smallint NOT NULL, track text NOT NULL,
          generation bigint NOT NULL CHECK(generation>=1),
          previous_state_sha deepnull_private.registry_sha NOT NULL,
          state_sha deepnull_private.registry_sha NOT NULL CHECK(state_sha<>previous_state_sha),
          action text NOT NULL CHECK(action IN ('SELECT','PAUSE','ROLLBACK','RESUME')),
          active_sha deepnull_private.registry_sha NOT NULL REFERENCES deepnull_private.model_bundles(bundle_sha),
          prior_approved_sha deepnull_private.registry_sha REFERENCES deepnull_private.model_bundles(bundle_sha),
          paused boolean NOT NULL,
          actor text NOT NULL CHECK(actor ~ '^[a-z0-9][a-z0-9_.:@-]{0,95}$'),
          actor_role text NOT NULL CHECK(actor_role IN ('OPERATOR','OWNER')),
          reason_sha deepnull_private.registry_sha NOT NULL,
          candidate_guard_sha deepnull_private.registry_sha,
          health_sha deepnull_private.registry_sha,
          health_at timestamptz,
          action_at timestamptz NOT NULL CHECK(isfinite(action_at)),
          recorded_at timestamptz NOT NULL,
          recorded_by_db_role name NOT NULL,
          FOREIGN KEY(asset_id,grid_minutes,track)
            REFERENCES deepnull_private.registry_scopes(asset_id,grid_minutes,track),
          UNIQUE(asset_id,grid_minutes,track,generation),
          CHECK(NOT public.dn_fixture_db()),
          CHECK(active_sha IS DISTINCT FROM prior_approved_sha),
          CHECK((action='PAUSE' AND candidate_guard_sha IS NULL AND health_sha IS NULL AND health_at IS NULL)
             OR (action<>'PAUSE' AND candidate_guard_sha IS NOT NULL AND health_sha IS NOT NULL
                 AND health_at IS NOT NULL AND isfinite(health_at)))
        )""",
        """CREATE VIEW deepnull_private.active_bundles AS
          SELECT s.asset_id,s.grid_minutes,s.track,coalesce(l.generation,0) AS generation,
                 coalesce(l.state_sha,s.initial_state_sha) AS state_sha,
                 coalesce(l.action_at,s.initial_at) AS updated_at,
                 l.active_sha,l.prior_approved_sha,coalesce(l.paused,true) AS paused
          FROM deepnull_private.registry_scopes s
          LEFT JOIN LATERAL (SELECT p.* FROM deepnull_private.model_pointer_events p
            WHERE (p.asset_id,p.grid_minutes,p.track)=(s.asset_id,s.grid_minutes,s.track)
            ORDER BY p.generation DESC LIMIT 1) l ON true""",
        """CREATE FUNCTION deepnull_private.check_model_lifecycle() RETURNS trigger
          LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $guard$
        DECLARE
          b deepnull_private.model_bundles%ROWTYPE;
          p deepnull_private.active_bundles%ROWTYPE;
          old_event deepnull_private.model_lifecycle_events%ROWTYPE;
          at_now timestamptz;
          matched_holdout boolean;
        BEGIN
          IF current_setting('transaction_isolation')<>'read committed' THEN
            RAISE EXCEPTION 'Registry writes require READ COMMITTED' USING ERRCODE='0A000';
          END IF;
          SELECT * INTO STRICT b FROM deepnull_private.model_bundles WHERE bundle_sha=NEW.bundle_sha;
          -- Every writer takes scope before exact candidate. Keep the order across mutations.
          PERFORM 1 FROM deepnull_private.registry_scopes s
            WHERE (s.asset_id,s.grid_minutes,s.track)=(b.asset_id,b.grid_minutes,b.track) FOR UPDATE;
          PERFORM 1 FROM deepnull_private.model_bundles WHERE bundle_sha=NEW.bundle_sha FOR UPDATE;
          at_now := clock_timestamp();
          SELECT * INTO p FROM deepnull_private.active_bundles s
            WHERE (s.asset_id,s.grid_minutes,s.track)=(b.asset_id,b.grid_minutes,b.track);
          SELECT * INTO old_event FROM deepnull_private.model_lifecycle_events
            WHERE bundle_sha=NEW.bundle_sha ORDER BY generation DESC LIMIT 1;
          IF NEW.generation-1<>coalesce(old_event.generation,0)
            OR NEW.previous_sha IS DISTINCT FROM old_event.state_sha
            OR NEW.action_at<coalesce(old_event.action_at,b.preregistered_at)
            OR NEW.action_at>at_now THEN
            RAISE EXCEPTION 'Stale or noncausal candidate change' USING ERRCODE='40001';
          END IF;
          IF NEW.holdout_access_id IS NOT NULL THEN
            SELECT EXISTS(
              SELECT 1 FROM deepnull_private.holdout_accesses h
              JOIN deepnull_private.holdout_results r USING(access_id)
              WHERE h.access_id=NEW.holdout_access_id AND h.asset_id=b.asset_id
                AND h.grid_minutes=b.grid_minutes AND h.dataset_sha256=b.dataset_sha
                AND h.split_sha256=b.split_sha AND h.preregistration_sha256=b.preregistration_sha
                AND h.comparison_sha256=b.bundle_sha AND h.preregistered_at=b.preregistered_at
                AND r.actor=NEW.actor
                AND r.report_sha256=NEW.holdout_report_sha AND r.review_sha256=NEW.holdout_review_sha
                AND NEW.holdout_cohort_sha=encode(sha256(convert_to(concat_ws('|',
                  'deepnull.holdout-cohort.v1',h.asset_id,h.grid_minutes,h.dataset_sha256,h.split_sha256,
                  h.preregistration_sha256,h.origins_sha256,h.origin_count,
                  (extract(epoch FROM h.first_origin)*1000000)::bigint,
                  (extract(epoch FROM h.last_origin)*1000000)::bigint), 'UTF8')), 'hex')
                AND (CASE NEW.action WHEN 'VALIDATE' THEN r.status='PASS' ELSE r.status='FAIL' END)
                AND r.recorded_at<=NEW.action_at
            ) INTO matched_holdout;
            IF NOT matched_holdout THEN
              RAISE EXCEPTION 'Holdout evidence is not bound to this exact mature bundle'
                USING ERRCODE='23514';
            END IF;
          END IF;
          IF (CASE NEW.action
            WHEN 'REGISTER' THEN old_event.generation IS NULL AND NEW.stage='CANDIDATE'
              AND NEW.actor=b.submitting_actor AND NEW.actor_role IN ('ENGINEER','OWNER')
              AND NEW.evidence_sha=b.preregistration_sha
            WHEN 'VALIDATE' THEN old_event.stage='CANDIDATE' AND NEW.stage='VALIDATED'
              AND b.origin_kind='AUTHENTIC' AND NOT b.research_only AND NEW.actor_role='REVIEWER'
              AND NEW.actor NOT IN (b.submitting_actor,b.preregistered_owner)
              AND NEW.holdout_access_id IS NOT NULL AND NEW.evidence_sha IS NOT NULL
            WHEN 'ADMIT_SHADOW' THEN old_event.stage='VALIDATED' AND NEW.stage='SHADOW'
              AND NEW.actor_role IN ('OPERATOR','OWNER') AND NEW.evidence_sha=old_event.evidence_sha
            WHEN 'APPROVE' THEN old_event.stage='SHADOW' AND NEW.stage='APPROVED'
              AND NEW.actor_role='OWNER' AND NEW.actor=b.preregistered_owner
              AND NEW.eligible_sessions>=b.min_sessions AND NEW.nonoverlap_matured>=b.min_nonoverlap
              AND NEW.evidence_sha IS NOT NULL
            WHEN 'REJECT' THEN old_event.stage IN ('CANDIDATE','VALIDATED','SHADOW')
              AND NEW.stage='REJECTED' AND ((NEW.actor_role IN ('OPERATOR','OWNER')
                  AND NEW.holdout_access_id IS NULL AND NEW.evidence_sha IS NULL)
                OR (NEW.actor_role='REVIEWER' AND old_event.stage='CANDIDATE'
                  AND NEW.actor NOT IN (b.submitting_actor,b.preregistered_owner)
                  AND NEW.holdout_access_id IS NOT NULL AND NEW.evidence_sha IS NOT NULL))
            WHEN 'RETIRE' THEN old_event.stage='APPROVED' AND NEW.stage='RETIRED'
              AND NEW.actor_role IN ('OPERATOR','OWNER') AND NEW.evidence_sha IS NULL
              AND NEW.pointer_guard_sha=p.state_sha AND p.active_sha IS DISTINCT FROM b.bundle_sha
            ELSE false END) IS NOT TRUE THEN
            RAISE EXCEPTION 'Invalid model lifecycle transition' USING ERRCODE='23514';
          END IF;
          IF NEW.stage NOT IN ('CANDIDATE','REJECTED') AND (public.dn_fixture_db() OR b.research_only) THEN
            RAISE EXCEPTION 'Fixture or research-only model cannot be promoted' USING ERRCODE='23514';
          END IF;
          NEW.recorded_at := clock_timestamp();
          NEW.recorded_by_db_role := SESSION_USER;
          RETURN NEW;
        END
        $guard$""",
        """CREATE FUNCTION deepnull_private.check_model_pointer() RETURNS trigger
          LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $guard$
        DECLARE
          b deepnull_private.model_bundles%ROWTYPE;
          p deepnull_private.active_bundles%ROWTYPE;
          c deepnull_private.model_lifecycle_events%ROWTYPE;
          at_now timestamptz;
        BEGIN
          IF current_setting('transaction_isolation')<>'read committed' THEN
            RAISE EXCEPTION 'Registry writes require READ COMMITTED' USING ERRCODE='0A000';
          END IF;
          PERFORM 1 FROM deepnull_private.registry_scopes s
            WHERE (s.asset_id,s.grid_minutes,s.track)=(NEW.asset_id,NEW.grid_minutes,NEW.track) FOR UPDATE;
          at_now := clock_timestamp();
          SELECT * INTO STRICT p FROM deepnull_private.active_bundles s
            WHERE (s.asset_id,s.grid_minutes,s.track)=(NEW.asset_id,NEW.grid_minutes,NEW.track);
          IF NEW.generation-1<>p.generation OR NEW.previous_state_sha IS DISTINCT FROM p.state_sha
            OR NEW.action_at<p.updated_at OR NEW.action_at>at_now THEN
            RAISE EXCEPTION 'Stale or noncausal pointer change' USING ERRCODE='40001';
          END IF;
          IF NEW.action<>'PAUSE' THEN
            SELECT * INTO STRICT b FROM deepnull_private.model_bundles
              WHERE bundle_sha=NEW.active_sha FOR UPDATE;
            at_now := clock_timestamp();
            SELECT * INTO c FROM deepnull_private.model_lifecycle_events
              WHERE bundle_sha=NEW.active_sha ORDER BY generation DESC LIMIT 1;
            IF ((b.asset_id,b.grid_minutes,b.track)=(NEW.asset_id,NEW.grid_minutes,NEW.track)
              AND b.origin_kind='AUTHENTIC' AND NOT b.research_only AND c.stage='APPROVED'
              AND c.state_sha=NEW.candidate_guard_sha AND c.action_at<=NEW.action_at
              AND NEW.health_at<=NEW.action_at AND NEW.health_at>=at_now-interval '5 minutes') IS NOT TRUE THEN
              RAISE EXCEPTION 'Pointer needs an exact current approved and healthy whole bundle'
                USING ERRCODE='23514';
            END IF;
          END IF;
          IF (CASE NEW.action
            WHEN 'SELECT' THEN NEW.actor_role='OWNER' AND NEW.actor=b.preregistered_owner
              AND NEW.paused AND NEW.active_sha IS DISTINCT FROM p.active_sha
              AND NEW.prior_approved_sha IS NOT DISTINCT FROM p.active_sha
            WHEN 'PAUSE' THEN NOT p.paused AND NEW.paused
              AND NEW.active_sha=p.active_sha
              AND NEW.prior_approved_sha IS NOT DISTINCT FROM p.prior_approved_sha
            WHEN 'ROLLBACK' THEN p.paused AND NEW.paused AND NEW.active_sha=p.prior_approved_sha
              AND NEW.prior_approved_sha IS NULL
            WHEN 'RESUME' THEN p.paused AND NOT NEW.paused AND NEW.actor_role='OWNER'
              AND NEW.actor=b.preregistered_owner AND NEW.active_sha=p.active_sha
              AND NEW.prior_approved_sha IS NOT DISTINCT FROM p.prior_approved_sha
            ELSE false END) IS NOT TRUE THEN
            RAISE EXCEPTION 'Invalid whole-bundle pointer transition' USING ERRCODE='23514';
          END IF;
          NEW.recorded_at := clock_timestamp();
          NEW.recorded_by_db_role := SESSION_USER;
          RETURN NEW;
        END
        $guard$""",
        """CREATE FUNCTION deepnull_private.require_model_registration() RETURNS trigger
          LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $guard$
        BEGIN
          IF NOT EXISTS (SELECT 1 FROM deepnull_private.model_lifecycle_events
                         WHERE bundle_sha=NEW.bundle_sha AND generation=1 AND action='REGISTER') THEN
            RAISE EXCEPTION 'Model bundle must have a registration audit event in its transaction'
              USING ERRCODE='23514';
          END IF;
          RETURN NULL;
        END
        $guard$""",
        """CREATE CONSTRAINT TRIGGER require_registration AFTER INSERT ON deepnull_private.model_bundles
           DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
           EXECUTE FUNCTION deepnull_private.require_model_registration()""",
        """CREATE TRIGGER fence_lifecycle BEFORE INSERT ON deepnull_private.model_lifecycle_events
           FOR EACH ROW EXECUTE FUNCTION deepnull_private.check_model_lifecycle()""",
        """CREATE TRIGGER fence_pointer BEFORE INSERT ON deepnull_private.model_pointer_events
           FOR EACH ROW EXECUTE FUNCTION deepnull_private.check_model_pointer()""",
    ):
        op.execute(stmt)
    for table in _TABLES:
        op.execute(f"REVOKE ALL ON deepnull_private.{table} FROM PUBLIC")
        op.execute(
            f"CREATE TRIGGER immutable_model_registry BEFORE UPDATE OR DELETE OR TRUNCATE "
            f"ON deepnull_private.{table} FOR EACH STATEMENT EXECUTE FUNCTION public.dn_immutable()"
        )
    op.execute("REVOKE ALL ON deepnull_private.active_bundles FROM PUBLIC")
    for function in _FUNCTIONS:
        op.execute(f"REVOKE ALL ON FUNCTION deepnull_private.{function}() FROM PUBLIC")
    op.execute("""DO $$ DECLARE
      role_name text;
    BEGIN
      FOREACH role_name IN ARRAY ARRAY['deepnull_worker','deepnull_api','deepnull_job_api'] LOOP
        IF EXISTS(SELECT FROM pg_roles WHERE rolname=role_name) THEN
          EXECUTE format('REVOKE ALL ON deepnull_private.registry_scopes,deepnull_private.model_bundles,
            deepnull_private.model_lifecycle_events,deepnull_private.model_pointer_events,
            deepnull_private.active_bundles FROM %I',role_name);
          EXECUTE format('REVOKE ALL ON FUNCTION deepnull_private.check_model_lifecycle(),
            deepnull_private.check_model_pointer(),deepnull_private.require_model_registration() FROM %I',role_name);
        END IF;
      END LOOP;
    END $$""")


def downgrade() -> None:
    op.execute("""DO $$ BEGIN IF NOT public.dn_fixture_db() THEN
        RAISE EXCEPTION 'Downgrade restricted to disposable fixture/test databases (registry)';
        END IF; END $$""")
    op.execute("DROP VIEW deepnull_private.active_bundles")
    for table in reversed(_TABLES):
        op.execute(f"DROP TABLE deepnull_private.{table}")
    for function in reversed(_FUNCTIONS):
        op.execute(f"DROP FUNCTION deepnull_private.{function}()")
    op.execute("DROP DOMAIN deepnull_private.registry_sha")
