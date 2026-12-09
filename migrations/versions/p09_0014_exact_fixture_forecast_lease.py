"""Exact job lease for the dedicated disposable fixture queue (DN-030)."""

from alembic import op

revision = "p09_0014"
down_revision = "p09_0013"
branch_labels = None
depends_on = None

_NAME = "deepnull_job_api.claim_fixture_forecast_slot"
_SIGNATURE = f"{_NAME}(uuid,text,timestamptz,timestamptz,uuid,integer)"
_DISPOSABLE_QUEUE = "^deepnull_test_queue_[a-z0-9][a-z0-9_]*$"


def upgrade() -> None:
    op.execute(f"""
      CREATE FUNCTION {_NAME}(
        p_job uuid,p_scope text,p_cutoff timestamptz,p_deadline timestamptz,
        p_owner uuid,p_lease_seconds integer
      ) RETURNS SETOF deepnull_private.job_runs
      LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog, pg_temp AS $claim$
      DECLARE
        task deepnull_private.job_runs%ROWTYPE;
        at_now timestamptz;
        lease_end timestamptz;
      BEGIN
        IF NOT public.dn_fixture_db()
           OR pg_catalog.current_database()::text COLLATE "C" !~ '{_DISPOSABLE_QUEUE}'
           OR SESSION_USER<>'deepnull_worker' OR CURRENT_USER<>'deepnull_migrate'
           OR pg_catalog.current_setting('transaction_isolation')<>'read committed'
           OR pg_catalog.current_setting('transaction_read_only')<>'off'
           OR pg_catalog.current_setting('session_replication_role')<>'origin'
           OR NOT EXISTS (
             SELECT
             FROM pg_catalog.pg_stat_activity backend
             JOIN pg_catalog.pg_roles worker ON worker.oid=backend.usesysid
             JOIN pg_catalog.pg_database db ON db.oid=backend.datid
             JOIN pg_catalog.pg_roles migrator ON migrator.oid=db.datdba
             JOIN pg_catalog.pg_namespace queue_api ON queue_api.nspname='deepnull_job_api'
             JOIN pg_catalog.pg_namespace private ON private.nspname='deepnull_private'
             JOIN pg_catalog.pg_class ledger
               ON ledger.relnamespace=private.oid AND ledger.relname='job_runs'
             WHERE backend.pid=pg_catalog.pg_backend_pid()
               AND db.datname=pg_catalog.current_database()
               AND worker.rolname=SESSION_USER AND migrator.rolname=CURRENT_USER
               AND ledger.relowner=migrator.oid AND ledger.relkind='r'
               AND queue_api.nspowner=migrator.oid AND private.nspowner=migrator.oid
               AND worker.rolcanlogin AND NOT (worker.rolinherit OR worker.rolsuper
                 OR worker.rolcreatedb OR worker.rolcreaterole OR worker.rolreplication OR worker.rolbypassrls)
               AND NOT EXISTS (SELECT FROM pg_catalog.pg_auth_members m
                               WHERE worker.oid IN (m.member,m.roleid))
           )
           OR (SELECT pg_catalog.array_agg(version_num::text) FROM public.alembic_version)
              IS DISTINCT FROM ARRAY['{revision}'::text] THEN
          RAISE EXCEPTION 'Exact fixture lease requires an authenticated disposable queue worker and schema'
            USING ERRCODE='42501';
        END IF;

        IF p_job IS NULL OR p_job='00000000-0000-0000-0000-000000000000'
           OR p_owner IS NULL OR p_owner='00000000-0000-0000-0000-000000000000'
           OR p_scope IS NULL
           OR p_scope COLLATE "C" !~ '^fixture:forecast:GOLD_18K_IRR_PER_GRAM:g(5|10|15|30|60)$'
           OR p_cutoff IS NULL OR NOT pg_catalog.isfinite(p_cutoff)
           OR p_deadline IS NULL OR NOT pg_catalog.isfinite(p_deadline)
           OR p_lease_seconds IS NULL OR p_lease_seconds NOT BETWEEN 1 AND 300 THEN
          RETURN;
        END IF;
        IF pg_catalog.mod(extract(epoch FROM p_cutoff),60)<>0
           OR p_deadline<=p_cutoff OR p_deadline-p_cutoff>interval '60 seconds' THEN
          RETURN;
        END IF;

        at_now := pg_catalog.clock_timestamp();
        IF p_cutoff>at_now OR p_deadline<=at_now THEN RETURN; END IF;

        -- The supplied UUID and frozen fixture tuple are predicates, never a
        -- post-claim interpretation of a type-wide queue selection.
        SELECT j.* INTO task FROM deepnull_private.job_runs j
        WHERE j.job_id=p_job AND j.job_type='forecast_slot'
          AND j.scope_key COLLATE "C"=p_scope AND j.scheduled_at=p_cutoff AND j.deadline_at=p_deadline
          AND j.job_key COLLATE "C"=('forecast_slot:'||p_scope||':'||extract(epoch FROM p_cutoff)::text)
          AND j.state='QUEUED' AND j.generation=0 AND j.attempt=0 AND j.max_attempts=1
        FOR UPDATE OF j SKIP LOCKED;
        IF NOT FOUND THEN RETURN; END IF;

        -- Match the lock namespace and exclusive running scope of the
        -- existing worker primitive. This acquisition is also nonblocking.
        IF NOT pg_catalog.pg_try_advisory_xact_lock(72508832,
          pg_catalog.hashtext(task.job_type||':'||task.scope_key)) THEN RETURN; END IF;
        IF EXISTS (SELECT FROM deepnull_private.job_runs r WHERE r.state='RUNNING'
          AND (r.job_type,r.scope_key)=(task.job_type,task.scope_key) AND r.job_id<>p_job)
        THEN RETURN; END IF;

        at_now := pg_catalog.clock_timestamp();
        IF task.scheduled_at>at_now OR task.deadline_at<=at_now THEN RETURN; END IF;
        lease_end := least(task.deadline_at,at_now+pg_catalog.make_interval(secs=>p_lease_seconds));

        -- This fixture claim also participates in the existing deferred
        -- transaction fence: a lease expired before COMMIT is not issued.
        UPDATE deepnull_private.job_runs j SET
          state='RUNNING',owner=p_owner,generation=j.generation+1,attempt=j.attempt+1,
          started_at=at_now,lease_until=lease_end,next_retry_at=NULL,finished_at=NULL,
          error_code=NULL,duration_ms=NULL,completion_fence_at=lease_end
        WHERE j.job_id=p_job AND j.state='QUEUED' AND j.attempt=0 AND j.max_attempts=1
          AND (SELECT pg_catalog.array_agg(version_num::text) FROM public.alembic_version)
              = ARRAY['{revision}'::text]
        RETURNING j.* INTO task;
        IF FOUND THEN RETURN NEXT task; END IF;
      END
      $claim$
    """)
    op.execute(f"REVOKE ALL ON FUNCTION {_SIGNATURE} FROM PUBLIC")
    op.execute(f"""
      DO $$ BEGIN
        IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname='deepnull_worker') THEN
          REVOKE ALL ON FUNCTION {_SIGNATURE} FROM deepnull_worker;
        END IF;
        IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname='deepnull_api') THEN
          REVOKE ALL ON FUNCTION {_SIGNATURE} FROM deepnull_api;
        END IF;
        IF EXISTS (
          SELECT FROM pg_catalog.pg_proc p
          CROSS JOIN LATERAL pg_catalog.aclexplode(coalesce(p.proacl,
            pg_catalog.acldefault('f',p.proowner))) a
          WHERE p.oid='{_SIGNATURE}'::pg_catalog.regprocedure AND a.grantee<>p.proowner
        ) THEN
          RAISE EXCEPTION 'Unexpected default privilege on the private fixture lease routine';
        END IF;
        IF public.dn_fixture_db()
           AND pg_catalog.current_database()::text COLLATE "C" ~ '{_DISPOSABLE_QUEUE}'
           AND EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname='deepnull_worker') THEN
          GRANT EXECUTE ON FUNCTION {_SIGNATURE} TO deepnull_worker;
        END IF;
      END $$
    """)


def downgrade() -> None:
    op.execute("""DO $$ BEGIN IF NOT public.dn_fixture_db() THEN
        RAISE EXCEPTION 'Downgrade restricted to disposable fixture/test databases';
        END IF; END $$""")
    op.execute(f"DROP FUNCTION {_SIGNATURE}")
