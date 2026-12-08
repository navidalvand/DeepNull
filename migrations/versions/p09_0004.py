"""Private, bounded PostgreSQL worker job leases and fencing (DN-030)."""

from alembic import op

revision = "p09_0004"
down_revision = "p03_0003"
branch_labels = None
depends_on = None

_API_SIGNATURES = (
    "enqueue_job(uuid,text,text,timestamptz,timestamptz,integer)",
    "claim_job(text,uuid,integer)",
    "settle_job(uuid,uuid,bigint,text,text,integer)",
    "reconcile_jobs(integer)",
)


def upgrade() -> None:
    for stmt in (
        """CREATE SCHEMA deepnull_job_api""",
        """REVOKE ALL ON SCHEMA deepnull_job_api FROM PUBLIC""",
        """CREATE TABLE deepnull_private.job_runs (
          job_id uuid PRIMARY KEY,
          job_key text NOT NULL UNIQUE,
          job_type text NOT NULL CHECK(job_type IN (
            'market_poll','news_poll','news_enrich','forecast_slot','resolve_outcomes',
            'source_health','evaluation_rollup','maintenance')),
          scope_key text NOT NULL CHECK(scope_key ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}$'),
          scheduled_at timestamptz NOT NULL,
          deadline_at timestamptz NOT NULL,
          state text NOT NULL CHECK(state IN ('QUEUED','RUNNING','RETRY','SUCCEEDED','FAILED','MISSED')),
          generation bigint NOT NULL DEFAULT 0 CHECK(generation>=0),
          attempt integer NOT NULL DEFAULT 0 CHECK(attempt>=0),
          max_attempts integer NOT NULL CHECK(max_attempts BETWEEN 1 AND 3),
          owner uuid,
          lease_until timestamptz,
          next_retry_at timestamptz,
          started_at timestamptz,
          finished_at timestamptz,
          error_code text CHECK(error_code IN (
            'TRANSIENT','TIMEOUT','INTERNAL','CANCELED','LEASE_EXPIRED','DEADLINE_EXCEEDED')),
          duration_ms bigint CHECK(duration_ms>=0),
          completion_fence_at timestamptz,
          created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
          CHECK(isfinite(scheduled_at) AND isfinite(deadline_at) AND deadline_at>scheduled_at
                AND deadline_at<=scheduled_at+interval '24 hours'),
          CHECK(job_type<>'forecast_slot' OR deadline_at<=scheduled_at+interval '60 seconds'),
          CHECK(attempt<=max_attempts AND generation=attempt),
          CHECK((state='RUNNING' AND owner IS NOT NULL AND lease_until IS NOT NULL
                  AND started_at IS NOT NULL AND finished_at IS NULL
                  AND lease_until>started_at AND lease_until<=deadline_at)
                OR (state<>'RUNNING' AND owner IS NULL AND lease_until IS NULL)),
          CHECK((state='RETRY' AND next_retry_at IS NOT NULL AND next_retry_at<deadline_at)
                OR (state<>'RETRY' AND next_retry_at IS NULL)),
          CHECK((state IN ('SUCCEEDED','FAILED','MISSED'))=(finished_at IS NOT NULL)),
          UNIQUE (job_type,scope_key,scheduled_at)
        )""",
        """CREATE UNIQUE INDEX ux_job_scope_running
          ON deepnull_private.job_runs(job_type,scope_key) WHERE state='RUNNING'""",
        """CREATE INDEX ix_jobs_active_schedule
          ON deepnull_private.job_runs(job_type,scheduled_at,job_id)
          WHERE state IN ('QUEUED','RETRY','RUNNING')""",
        """CREATE INDEX ix_jobs_active_deadline
          ON deepnull_private.job_runs(deadline_at,job_id)
          WHERE state IN ('QUEUED','RETRY','RUNNING')""",
        """CREATE TABLE deepnull_private.job_run_events (
          event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
          job_id uuid NOT NULL REFERENCES deepnull_private.job_runs(job_id),
          from_state text, to_state text NOT NULL,
          generation bigint NOT NULL, owner uuid, error_code text,
          occurred_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )""",
        """CREATE INDEX ix_job_events_job ON deepnull_private.job_run_events(job_id,event_id)""",
        """CREATE TRIGGER immutable_job_events BEFORE UPDATE OR DELETE OR TRUNCATE
          ON deepnull_private.job_run_events FOR EACH STATEMENT
          EXECUTE FUNCTION public.dn_immutable()""",
        """CREATE FUNCTION deepnull_private.audit_job_transition() RETURNS trigger
          LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $guard$
        BEGIN
          INSERT INTO deepnull_private.job_run_events(job_id,from_state,to_state,generation,owner,error_code)
          VALUES (NEW.job_id,CASE WHEN TG_OP='UPDATE' THEN OLD.state END,NEW.state,NEW.generation,
            coalesce(NEW.owner,CASE WHEN TG_OP='UPDATE' THEN OLD.owner END),NEW.error_code);
          RETURN NULL;
        END
        $guard$""",
        """CREATE TRIGGER audit_job_transition AFTER INSERT OR UPDATE ON deepnull_private.job_runs
          FOR EACH ROW EXECUTE FUNCTION deepnull_private.audit_job_transition()""",
        """CREATE FUNCTION deepnull_private.guard_job_commit() RETURNS trigger
          LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $guard$
        BEGIN
          IF clock_timestamp()>=NEW.completion_fence_at THEN
            RAISE EXCEPTION 'Job lease expired before commit' USING ERRCODE='P0002';
          END IF;
          RETURN NULL;
        END
        $guard$""",
        """CREATE CONSTRAINT TRIGGER enforce_job_commit_fence
          AFTER UPDATE ON deepnull_private.job_runs DEFERRABLE INITIALLY DEFERRED
          FOR EACH ROW WHEN(NEW.completion_fence_at IS NOT NULL)
          EXECUTE FUNCTION deepnull_private.guard_job_commit()""",
        """CREATE FUNCTION deepnull_private.assert_job_worker(require_scheduler boolean) RETURNS void
          LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $guard$
        BEGIN
          IF session_user<>'deepnull_worker' OR NOT EXISTS (
            SELECT FROM pg_catalog.pg_roles r WHERE r.rolname=session_user
              AND NOT (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls)
              AND NOT EXISTS (SELECT FROM pg_catalog.pg_auth_members m WHERE m.member=r.oid)
          ) THEN
            RAISE EXCEPTION 'Dedicated job worker authentication is required' USING ERRCODE='42501';
          END IF;
          IF require_scheduler AND NOT EXISTS (
            SELECT FROM pg_catalog.pg_locks WHERE locktype='advisory'
              AND pid=pg_backend_pid() AND database=(SELECT oid FROM pg_database WHERE datname=current_database())
              AND classid=72508831::oid AND objid=1::oid AND objsubid=2
              AND mode='ExclusiveLock' AND granted
          ) THEN
            RAISE EXCEPTION 'Job scheduling requires the active scheduler connection' USING ERRCODE='42501';
          END IF;
        END
        $guard$""",
        """CREATE FUNCTION deepnull_job_api.enqueue_job(
          p_id uuid,p_type text,p_scope text,p_scheduled timestamptz,p_deadline timestamptz,p_attempts integer)
          RETURNS deepnull_private.job_runs LANGUAGE plpgsql SECURITY DEFINER
          SET search_path = pg_catalog, pg_temp AS $job$
        DECLARE
          entry deepnull_private.job_runs%ROWTYPE;
          at_now timestamptz;
        BEGIN
          PERFORM deepnull_private.assert_job_worker(true);
          at_now := clock_timestamp();
          IF p_id IS NULL OR p_type IS NULL OR p_scope IS NULL OR p_attempts IS NULL
            OR p_scope !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}$'
            OR p_attempts NOT BETWEEN 1 AND 3
            OR p_scheduled IS NULL OR NOT isfinite(p_scheduled)
            OR p_deadline IS NULL OR NOT isfinite(p_deadline)
            OR p_scheduled>at_now+interval '24 hours' OR p_scheduled<at_now-interval '168 hours'
            OR p_deadline<=p_scheduled OR p_deadline>p_scheduled+interval '24 hours'
            OR (p_type='forecast_slot' AND p_deadline>p_scheduled+interval '60 seconds') THEN
            RAISE EXCEPTION 'Invalid job scheduling bounds' USING ERRCODE='22023';
          END IF;
          SELECT * INTO entry FROM deepnull_private.job_runs
            WHERE (job_type,scope_key,scheduled_at)=(p_type,p_scope,p_scheduled);
          IF FOUND THEN
            IF (entry.deadline_at,entry.max_attempts) IS DISTINCT FROM (p_deadline,p_attempts) THEN
              RAISE EXCEPTION 'Logical job request conflicts with frozen schedule' USING ERRCODE='23505';
            END IF;
            RETURN entry;
          END IF;
          IF p_deadline>at_now AND
            (SELECT count(*) FROM deepnull_private.job_runs WHERE state IN ('QUEUED','RETRY','RUNNING'))>=100 THEN
            RAISE EXCEPTION 'Bounded job queue is full' USING ERRCODE='54000';
          END IF;
          INSERT INTO deepnull_private.job_runs
            (job_id,job_key,job_type,scope_key,scheduled_at,deadline_at,max_attempts,state,finished_at,error_code)
          VALUES (p_id,p_type||':'||p_scope||':'||extract(epoch FROM p_scheduled)::text,
            p_type,p_scope,p_scheduled,p_deadline,p_attempts,
            CASE WHEN p_deadline<=at_now THEN 'MISSED' ELSE 'QUEUED' END,
            CASE WHEN p_deadline<=at_now THEN at_now END,
            CASE WHEN p_deadline<=at_now THEN 'DEADLINE_EXCEEDED' END)
          RETURNING * INTO entry;
          RETURN entry;
        END
        $job$""",
        """CREATE FUNCTION deepnull_job_api.claim_job(p_type text,p_owner uuid,p_lease_seconds integer)
          RETURNS SETOF deepnull_private.job_runs LANGUAGE plpgsql SECURITY DEFINER
          SET search_path = pg_catalog, pg_temp AS $job$
        DECLARE
          entry deepnull_private.job_runs%ROWTYPE;
          at_now timestamptz;
        BEGIN
          PERFORM deepnull_private.assert_job_worker(false);
          IF p_type IS NULL OR p_owner IS NULL OR p_lease_seconds IS NULL
            OR p_owner='00000000-0000-0000-0000-000000000000'
            OR p_lease_seconds NOT BETWEEN 1 AND 300 THEN
            RAISE EXCEPTION 'Invalid job lease bounds' USING ERRCODE='22023';
          END IF;
          at_now := clock_timestamp();
          FOR entry IN
            SELECT j.* FROM deepnull_private.job_runs j
            WHERE j.job_type=p_type AND j.scheduled_at<=at_now AND j.deadline_at>at_now
              AND j.attempt<j.max_attempts
              AND (j.state='QUEUED' OR (j.state='RETRY' AND j.next_retry_at<=at_now)
                OR (j.state='RUNNING' AND j.lease_until<=at_now))
              AND NOT EXISTS (SELECT FROM deepnull_private.job_runs r WHERE r.state='RUNNING'
                AND (r.job_type,r.scope_key)=(j.job_type,j.scope_key) AND r.job_id<>j.job_id)
            ORDER BY j.scheduled_at,j.job_id LIMIT 8 FOR UPDATE OF j SKIP LOCKED
          LOOP
            IF NOT pg_try_advisory_xact_lock(72508832,hashtext(entry.job_type||':'||entry.scope_key)) THEN
              CONTINUE;
            END IF;
            IF EXISTS (SELECT FROM deepnull_private.job_runs r WHERE r.state='RUNNING'
              AND (r.job_type,r.scope_key)=(entry.job_type,entry.scope_key) AND r.job_id<>entry.job_id) THEN
              CONTINUE;
            END IF;
            at_now := clock_timestamp();
            IF entry.deadline_at<=at_now THEN CONTINUE; END IF;
            UPDATE deepnull_private.job_runs SET
              state='RUNNING',owner=p_owner,generation=generation+1,attempt=attempt+1,
              started_at=at_now,lease_until=least(deadline_at,at_now+make_interval(secs=>p_lease_seconds)),
              next_retry_at=NULL,finished_at=NULL,error_code=NULL,duration_ms=NULL,completion_fence_at=NULL
            WHERE job_id=entry.job_id RETURNING * INTO entry;
            RETURN NEXT entry;
            RETURN;
          END LOOP;
        END
        $job$""",
        """CREATE FUNCTION deepnull_job_api.settle_job(
          p_id uuid,p_owner uuid,p_generation bigint,p_result text,p_error text,p_retry_seconds integer)
          RETURNS text LANGUAGE plpgsql SECURITY DEFINER
          SET search_path = pg_catalog, pg_temp AS $job$
        DECLARE
          entry deepnull_private.job_runs%ROWTYPE;
          at_now timestamptz;
          retry_at timestamptz;
          new_state text;
        BEGIN
          PERFORM deepnull_private.assert_job_worker(false);
          IF p_result IS NULL OR p_result NOT IN ('SUCCEEDED','FAILED')
            OR p_retry_seconds IS NULL OR p_retry_seconds NOT BETWEEN 0 AND 300
            OR (p_result='SUCCEEDED' AND (p_error IS NOT NULL OR p_retry_seconds<>0))
            OR (p_result='FAILED' AND (p_error IS NULL OR p_error NOT IN
              ('TRANSIENT','TIMEOUT','INTERNAL','CANCELED')))
            OR (p_retry_seconds>0 AND p_error NOT IN ('TRANSIENT','TIMEOUT')) THEN
            RAISE EXCEPTION 'Invalid job settlement request' USING ERRCODE='22023';
          END IF;
          SELECT * INTO entry FROM deepnull_private.job_runs WHERE job_id=p_id FOR UPDATE;
          at_now := clock_timestamp();
          IF NOT FOUND OR entry.state<>'RUNNING' OR entry.owner IS DISTINCT FROM p_owner
            OR entry.generation IS DISTINCT FROM p_generation OR entry.lease_until<=at_now
            OR entry.deadline_at<=at_now THEN
            RAISE EXCEPTION 'Job lease no longer owns this attempt' USING ERRCODE='P0002';
          END IF;
          new_state := p_result;
          IF p_result='FAILED' AND p_retry_seconds>0 AND entry.attempt<entry.max_attempts THEN
            retry_at := at_now+make_interval(secs=>p_retry_seconds);
            IF retry_at<entry.deadline_at THEN
              new_state := 'RETRY';
            ELSE
              retry_at := NULL;
            END IF;
          END IF;
          UPDATE deepnull_private.job_runs SET
            state=new_state,owner=NULL,lease_until=NULL,error_code=p_error,next_retry_at=retry_at,
            finished_at=CASE WHEN new_state<>'RETRY' THEN at_now END,
            duration_ms=greatest(0,floor(extract(epoch FROM at_now-entry.started_at)*1000)::bigint),
            completion_fence_at=least(entry.deadline_at,entry.lease_until)
          WHERE job_id=entry.job_id;
          RETURN new_state;
        END
        $job$""",
        """CREATE FUNCTION deepnull_job_api.reconcile_jobs(p_limit integer)
          RETURNS SETOF deepnull_private.job_runs LANGUAGE plpgsql SECURITY DEFINER
          SET search_path = pg_catalog, pg_temp AS $job$
        DECLARE
          entry deepnull_private.job_runs%ROWTYPE;
          at_now timestamptz;
          next_state text;
        BEGIN
          PERFORM deepnull_private.assert_job_worker(true);
          IF p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 100 THEN
            RAISE EXCEPTION 'Invalid job reconciliation count' USING ERRCODE='22023';
          END IF;
          at_now := clock_timestamp();
          FOR entry IN
            SELECT * FROM deepnull_private.job_runs j WHERE j.state IN ('QUEUED','RETRY','RUNNING')
              AND (j.deadline_at<=at_now OR (j.state='RUNNING'
                AND j.lease_until<=at_now AND j.attempt>=j.max_attempts))
            ORDER BY j.deadline_at,j.job_id LIMIT p_limit FOR UPDATE OF j SKIP LOCKED
          LOOP
            at_now := clock_timestamp();
            next_state := CASE WHEN entry.deadline_at<=at_now THEN 'MISSED' ELSE 'FAILED' END;
            UPDATE deepnull_private.job_runs SET
              state=next_state,owner=NULL,lease_until=NULL,next_retry_at=NULL,finished_at=at_now,
              duration_ms=CASE WHEN entry.started_at IS NOT NULL
                THEN greatest(0,floor(extract(epoch FROM at_now-entry.started_at)*1000)::bigint) END,
              error_code=CASE WHEN next_state='MISSED' THEN 'DEADLINE_EXCEEDED' ELSE 'LEASE_EXPIRED' END,
              completion_fence_at=NULL
            WHERE job_id=entry.job_id RETURNING * INTO entry;
            RETURN NEXT entry;
          END LOOP;
        END
        $job$""",
        """REVOKE ALL ON ALL FUNCTIONS IN SCHEMA deepnull_job_api FROM PUBLIC""",
        """REVOKE ALL ON deepnull_private.job_runs,deepnull_private.job_run_events FROM PUBLIC""",
        """REVOKE ALL ON FUNCTION deepnull_private.audit_job_transition(),
          deepnull_private.guard_job_commit(),deepnull_private.assert_job_worker(boolean) FROM PUBLIC""",
    ):
        op.execute(stmt)
    op.execute("""DO $$ DECLARE
      role_name text;
    BEGIN
      FOREACH role_name IN ARRAY ARRAY['deepnull_worker','deepnull_api'] LOOP
        IF EXISTS(SELECT FROM pg_catalog.pg_roles WHERE rolname=role_name) THEN
          EXECUTE format('REVOKE ALL ON SCHEMA deepnull_job_api FROM %I',role_name);
          EXECUTE format('REVOKE ALL ON deepnull_private.job_runs,
            deepnull_private.job_run_events FROM %I',role_name);
          EXECUTE format('REVOKE ALL ON SEQUENCE deepnull_private.job_run_events_event_id_seq FROM %I',role_name);
          EXECUTE format('REVOKE ALL ON ALL FUNCTIONS IN SCHEMA deepnull_job_api FROM %I',role_name);
        END IF;
      END LOOP;
      IF EXISTS(SELECT FROM pg_catalog.pg_roles WHERE rolname='deepnull_worker') THEN
        GRANT USAGE ON SCHEMA deepnull_job_api TO deepnull_worker;
      END IF;
    END $$""")
    for signature in _API_SIGNATURES:
        op.execute(f"""DO $$ BEGIN
          IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname='deepnull_worker') THEN
            GRANT EXECUTE ON FUNCTION deepnull_job_api.{signature} TO deepnull_worker;
          END IF;
        END $$""")


def downgrade() -> None:
    op.execute("""DO $$ BEGIN IF NOT public.dn_fixture_db() THEN
        RAISE EXCEPTION 'Downgrade restricted to disposable fixture/test databases';
        END IF; END $$""")
    for signature in reversed(_API_SIGNATURES):
        op.execute(f"DROP FUNCTION deepnull_job_api.{signature}")
    op.execute("DROP SCHEMA deepnull_job_api")
    op.execute("DROP TABLE deepnull_private.job_run_events")
    op.execute("DROP TABLE deepnull_private.job_runs")
    op.execute("DROP FUNCTION deepnull_private.assert_job_worker(boolean)")
    op.execute("DROP FUNCTION deepnull_private.guard_job_commit()")
    op.execute("DROP FUNCTION deepnull_private.audit_job_transition()")
