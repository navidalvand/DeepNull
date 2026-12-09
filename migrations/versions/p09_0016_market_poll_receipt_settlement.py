"""Atomically bind a private live quote receipt to one successful exact poll lease.

No collection, scheduling, canonical observation, service credential or grant.
"""

from alembic import op

revision = "p09_0016"
down_revision = "p09_0015"
branch_labels = None
depends_on = None

_RECEIPTS = "deepnull_private.market_live_receipts"
_JOBS = "deepnull_private.job_runs"
_NAME = "deepnull_private.commit_admitted_market_poll_receipt"
_WRITE = f"{_NAME}(uuid,uuid,bigint,{_RECEIPTS})"
_JOB_GUARD = "deepnull_private.guard_market_poll_success()"
_RECEIPT_GUARD = "deepnull_private.guard_market_poll_receipt_pair()"


def _fixture_head(old: str, new: str) -> None:
    # Preserve the frozen fixture-only function, including its owner, ACL,
    # physical DB, login and scope checks. Refuse an unexpected predecessor.
    op.execute(f"""
        DO $migrate$ DECLARE def text; needle text := quote_literal('{old}') || '::text';
        BEGIN
          SELECT pg_get_functiondef(
            'deepnull_job_api.claim_fixture_forecast_slot(uuid,text,timestamptz,timestamptz,uuid,integer)'
            ::regprocedure) INTO STRICT def;
          IF cardinality(string_to_array(def,needle))<>3 THEN
            RAISE EXCEPTION 'Unexpected predecessor fixture schema fences';
          END IF;
          EXECUTE replace(def,needle,quote_literal('{new}') || '::text');
        END $migrate$
    """)


def upgrade() -> None:
    for stmt in (
        f"""ALTER TABLE {_RECEIPTS}
          ADD COLUMN poll_job_id uuid UNIQUE REFERENCES {_JOBS}(job_id),
          ADD COLUMN poll_job_generation bigint,
          ADD CHECK ((poll_job_id IS NULL AND poll_job_generation IS NULL)
            OR (poll_job_id IS NOT NULL AND poll_job_generation IS NOT NULL AND poll_job_generation>0))""",
        f"""CREATE FUNCTION {_JOB_GUARD} RETURNS trigger LANGUAGE plpgsql
          SET search_path=pg_catalog,pg_temp AS $guard$
        BEGIN
          IF NOT public.dn_fixture_db() AND NEW.job_type='market_poll' AND NEW.state='SUCCEEDED'
            AND NOT EXISTS (SELECT FROM {_RECEIPTS}
              WHERE poll_job_id=NEW.job_id AND poll_job_generation=NEW.generation) THEN
            RAISE EXCEPTION 'Authentic market poll success requires a paired private receipt'
              USING ERRCODE='23514';
          END IF;
          RETURN NEW;
        END $guard$""",
        f"""CREATE TRIGGER require_market_poll_receipt
          BEFORE INSERT OR UPDATE OF state ON {_JOBS}
          FOR EACH ROW EXECUTE FUNCTION {_JOB_GUARD}""",
        f"""CREATE FUNCTION {_RECEIPT_GUARD} RETURNS trigger LANGUAGE plpgsql
          SET search_path=pg_catalog,pg_temp AS $guard$
        BEGIN
          IF NOT EXISTS (SELECT FROM {_JOBS} j WHERE j.job_id=NEW.poll_job_id
            AND j.job_type='market_poll' AND j.generation=NEW.poll_job_generation AND j.state='SUCCEEDED'
            AND NEW.request_started_at>=j.started_at
            AND j.scope_key COLLATE "C"=('live:'||encode(sha256(
              convert_to(NEW.source_id||'/'||NEW.stream_key,'UTF8')),'hex')||'.g'||NEW.admission_generation::text))
            THEN
            RAISE EXCEPTION 'Linked private receipt requires the same successful job attempt'
              USING ERRCODE='23514';
          END IF;
          RETURN NULL;
        END $guard$""",
        f"""CREATE CONSTRAINT TRIGGER require_market_poll_success
          AFTER INSERT ON {_RECEIPTS} DEFERRABLE INITIALLY DEFERRED
          FOR EACH ROW WHEN(NEW.poll_job_id IS NOT NULL) EXECUTE FUNCTION {_RECEIPT_GUARD}""",
        f"""CREATE FUNCTION {_NAME}(p_job uuid,p_owner uuid,p_generation bigint,p_fact {_RECEIPTS})
          RETURNS timestamptz LANGUAGE plpgsql SECURITY INVOKER
          SET search_path=pg_catalog,pg_temp AS $commit$
        DECLARE
          db_source public.sources%ROWTYPE;
          epoch deepnull_private.market_live_admission_epochs%ROWTYPE;
          mapping public.source_symbols%ROWTYPE;
          job {_JOBS}%ROWTYPE;
          lease_check timestamptz;
          stamp timestamptz;
          scope text;
        BEGIN
          IF public.dn_fixture_db() OR current_setting('transaction_isolation')<>'read committed'
            OR current_setting('transaction_read_only')<>'off'
            OR current_setting('session_replication_role')<>'origin' THEN
            RAISE EXCEPTION 'Authentic poll settlement requires ordinary read-committed execution'
              USING ERRCODE='42501';
          END IF;
          IF p_fact.recorded_at IS NOT NULL OR p_fact.poll_job_id IS NOT NULL
            OR p_fact.poll_job_generation IS NOT NULL OR p_fact.request_started_at IS NULL
            OR NOT isfinite(p_fact.request_started_at) THEN
            RAISE EXCEPTION 'Receipt cannot preset database evidence or omit request start'
              USING ERRCODE='22023';
          END IF;
          -- Exactly the same ordering as admission changes/validation, then the job
          -- row. Never start or wait on provider I/O in this database transaction.
          SELECT * INTO db_source FROM public.sources WHERE source_id=p_fact.source_id FOR SHARE SKIP LOCKED;
          IF NOT FOUND OR db_source.origin_kind<>'AUTHENTIC' OR NOT db_source.enabled
            OR db_source.rights_status<>'APPROVED'
            OR NOT coalesce(db_source.terms_url ~ '^https://[^/?#[:space:]]+',false) THEN
            RAISE EXCEPTION 'Authentic poll settlement requires an approved source' USING ERRCODE='42501';
          END IF;
          SELECT * INTO epoch FROM deepnull_private.market_live_admission_epochs
            WHERE (source_id,stream_key)=(p_fact.source_id,p_fact.stream_key) ORDER BY generation DESC LIMIT 1;
          IF NOT FOUND OR epoch.state<>'APPROVED'
            OR epoch.generation IS DISTINCT FROM p_fact.admission_generation
            OR db_source.config_version IS DISTINCT FROM epoch.source_config_sha256 THEN
            RAISE EXCEPTION 'Authentic poll settlement requires the current approved epoch' USING ERRCODE='42501';
          END IF;
          SELECT m.* INTO mapping FROM public.source_symbols m
            JOIN public.assets a ON a.asset_id=m.asset_id AND a.active
            WHERE m.id=epoch.mapping_id AND m.source_id=p_fact.source_id AND m.asset_id=p_fact.asset_id
              AND m.provider_unit=p_fact.raw_unit AND a.unit=p_fact.price_unit
            FOR SHARE OF m,a SKIP LOCKED;
          IF NOT FOUND THEN
            RAISE EXCEPTION 'Authentic poll settlement requires the pinned active mapping' USING ERRCODE='42501';
          END IF;
          scope := 'live:'||encode(sha256(convert_to(p_fact.source_id||'/'||p_fact.stream_key,'UTF8')),'hex')
                   ||'.g'||epoch.generation::text;
          SELECT j.* INTO job FROM {_JOBS} j WHERE j.job_id=p_job AND j.job_type='market_poll'
            AND j.scope_key COLLATE "C"=scope AND j.scheduled_at>=epoch.recorded_at AND j.created_at>=epoch.recorded_at
            AND j.job_key=(j.job_type||':'||j.scope_key||':'||extract(epoch FROM j.scheduled_at)::text)
            FOR UPDATE OF j SKIP LOCKED;
          lease_check := clock_timestamp();
          IF NOT FOUND OR p_owner IS NULL OR p_generation IS NULL OR job.state<>'RUNNING'
            OR job.owner IS DISTINCT FROM p_owner OR job.generation IS DISTINCT FROM p_generation
            OR least(job.lease_until,job.deadline_at)<=lease_check
            OR job.completion_fence_at IS DISTINCT FROM job.lease_until
            OR p_fact.request_started_at<job.started_at THEN
            RAISE EXCEPTION 'Exact market poll lease no longer owns this request' USING ERRCODE='P0002';
          END IF;
          -- Its existing BEFORE trigger and constraints, not this adapter, decide
          -- whether evidence is authentic-shaped, fresh, normalized and finite.
          INSERT INTO {_RECEIPTS}
            (request_id,source_id,stream_key,admission_generation,asset_id,price_unit,raw_unit,event_key,
             payload_sha256,payload_bytes,parser_version,raw_value,price,event_at,request_started_at,
             received_at,parsed_at,poll_job_id,poll_job_generation)
          VALUES (p_fact.request_id,p_fact.source_id,p_fact.stream_key,p_fact.admission_generation,
            p_fact.asset_id,p_fact.price_unit,p_fact.raw_unit,p_fact.event_key,p_fact.payload_sha256,
            p_fact.payload_bytes,p_fact.parser_version,p_fact.raw_value,p_fact.price,p_fact.event_at,
            p_fact.request_started_at,p_fact.received_at,p_fact.parsed_at,job.job_id,job.generation)
          RETURNING recorded_at INTO stamp;
          lease_check := clock_timestamp();
          IF lease_check>=job.lease_until THEN
            RAISE EXCEPTION 'Exact market poll lease expired during receipt insertion' USING ERRCODE='P0002';
          END IF;
          UPDATE {_JOBS} SET state='SUCCEEDED',owner=NULL,lease_until=NULL,error_code=NULL,
            next_retry_at=NULL,finished_at=lease_check,
            duration_ms=greatest(0,floor(extract(epoch FROM lease_check-job.started_at)*1000)::bigint),
            completion_fence_at=least(job.deadline_at,job.lease_until,mapping.valid_until)
            WHERE job_id=job.job_id;
          RETURN stamp;
        END $commit$""",
    ):
        op.execute(stmt)
    for signature in (_WRITE, _JOB_GUARD, _RECEIPT_GUARD):
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
        op.execute(f"""DO $$ BEGIN
          IF EXISTS (SELECT FROM pg_proc p CROSS JOIN LATERAL
            aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
            WHERE p.oid='{signature}'::regprocedure AND a.grantee<>p.proowner) THEN
            RAISE EXCEPTION 'Unexpected private market poll settlement privileges';
          END IF;
        END $$""")
    _fixture_head(down_revision, revision)


def downgrade() -> None:
    op.execute("""DO $$ BEGIN IF NOT public.dn_fixture_db() THEN
      RAISE EXCEPTION 'Downgrade restricted to disposable fixture/test databases';
      END IF; END $$""")
    _fixture_head(revision, down_revision)
    op.execute(f"DROP TRIGGER require_market_poll_success ON {_RECEIPTS}")
    op.execute(f"DROP TRIGGER require_market_poll_receipt ON {_JOBS}")
    op.execute(f"DROP FUNCTION {_WRITE}, {_RECEIPT_GUARD}, {_JOB_GUARD}")
    op.execute(f"ALTER TABLE {_RECEIPTS} DROP COLUMN poll_job_id, DROP COLUMN poll_job_generation")
