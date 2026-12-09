"""One queue transition shared by the generic worker and private admitted market polls.

No service receives the private primitive. A future narrow service credential and
atomic receipt/settlement writer require separate review; never deploy the owner
credential. No I/O, automatic scheduling, dataset or source approval is enabled.
"""

from alembic import op

revision = "p09_0015"
down_revision = "p09_0014"
branch_labels = None
depends_on = None

_GENERIC = "deepnull_job_api.claim_job"
_CORE = "deepnull_private.claim_queue_row"
_EXACT = "deepnull_private.claim_admitted_market_poll"
_ARGS = "p_type text,p_owner uuid,p_lease_seconds integer"
_CORE_ARGS = _ARGS + ",p_job uuid,p_scope text,p_since timestamptz,p_mapping_until timestamptz"
_CORE_SIG = _CORE + "(text,uuid,integer,uuid,text,timestamptz,timestamptz)"
_EXACT_SIG = _EXACT + "(uuid,text,text,bigint,uuid,integer)"


def _transition(*, original: bool) -> None:
    # Render the old generic implementation only on downgrade. At head ONLY
    # the private implementation owns ordinary queue candidate/claim semantics.
    name, args = (_GENERIC, _ARGS) if original else (_CORE, _CORE_ARGS)
    security = "SECURITY DEFINER" if original else "SECURITY INVOKER"
    guard = "PERFORM deepnull_private.assert_job_worker(false);" if original else ""
    affinity = (
        ""
        if original
        else (
            'AND (p_job IS NULL OR (j.job_id=p_job AND j.scope_key COLLATE "C"=p_scope '
            "AND j.scheduled_at>=p_since AND j.created_at>=p_since AND j.job_key="
            "(j.job_type||':'||j.scope_key||':'||extract(epoch FROM j.scheduled_at)::text)))"
        )
    )
    until = "" if original else ",p_mapping_until"
    expired_mapping = "" if original else "OR p_mapping_until<=at_now"
    fence = (
        "NULL"
        if original
        else (
            "CASE WHEN p_job IS NOT NULL THEN "
            "least(deadline_at,at_now+make_interval(secs=>p_lease_seconds),p_mapping_until) END"
        )
    )
    op.execute(f"""CREATE OR REPLACE FUNCTION {name}({args})
        RETURNS SETOF deepnull_private.job_runs LANGUAGE plpgsql {security}
        SET search_path=pg_catalog,pg_temp AS $job$
        DECLARE
          entry deepnull_private.job_runs%ROWTYPE;
          at_now timestamptz;
        BEGIN
          {guard}
          IF p_type IS NULL OR p_owner IS NULL OR p_lease_seconds IS NULL
            OR p_owner='00000000-0000-0000-0000-000000000000'
            OR p_lease_seconds NOT BETWEEN 1 AND 300 THEN
            RAISE EXCEPTION 'Invalid job lease bounds' USING ERRCODE='22023';
          END IF;
          at_now := clock_timestamp();
          FOR entry IN
            SELECT j.* FROM deepnull_private.job_runs j
            WHERE j.job_type=p_type {affinity} AND j.scheduled_at<=at_now AND j.deadline_at>at_now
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
            IF entry.deadline_at<=at_now {expired_mapping} THEN CONTINUE; END IF;
            UPDATE deepnull_private.job_runs SET
              state='RUNNING',owner=p_owner,generation=generation+1,attempt=attempt+1,
              started_at=at_now,lease_until=least(deadline_at,at_now+make_interval(secs=>p_lease_seconds){until}),
              next_retry_at=NULL,finished_at=NULL,error_code=NULL,duration_ms=NULL,completion_fence_at={fence}
            WHERE job_id=entry.job_id RETURNING * INTO entry;
            RETURN NEXT entry;
            RETURN;
          END LOOP;
        END
        $job$""")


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
    _transition(original=False)
    op.execute(f"""
      CREATE OR REPLACE FUNCTION {_GENERIC}({_ARGS})
      RETURNS SETOF deepnull_private.job_runs LANGUAGE plpgsql SECURITY DEFINER
      SET search_path=pg_catalog,pg_temp AS $job$
      BEGIN
        PERFORM deepnull_private.assert_job_worker(false);
        IF p_type='market_poll' AND NOT public.dn_fixture_db() THEN RETURN; END IF;
        RETURN QUERY SELECT * FROM {_CORE}(p_type,p_owner,p_lease_seconds,NULL,NULL,NULL,NULL);
      END $job$
    """)
    op.execute(f"""
      CREATE FUNCTION {_EXACT}(p_job uuid,p_source text,p_stream text,p_epoch bigint,
           p_owner uuid,p_lease_seconds integer) RETURNS SETOF deepnull_private.job_runs
      LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,pg_temp AS $poll$
      DECLARE
        source public.sources%ROWTYPE;
        admission deepnull_private.market_live_admission_epochs%ROWTYPE;
        mapping public.source_symbols%ROWTYPE;
        scope_prefix text;
        scope text;
      BEGIN
        IF public.dn_fixture_db() OR current_setting('transaction_isolation')<>'read committed'
          OR current_setting('session_replication_role')<>'origin' THEN
          RAISE EXCEPTION 'Authentic poll requires ordinary read-committed execution'
            USING ERRCODE='42501';
        END IF;
        IF p_job IS NULL OR p_job='00000000-0000-0000-0000-000000000000'
          OR p_source IS NULL OR p_stream IS NULL OR p_epoch IS NULL OR p_epoch<1 THEN RETURN; END IF;
        -- Source first, then latest epoch then its active mapping, like receipt ingestion.
        -- SKIP LOCKED is deliberately equivalent to no admission on contention.
        SELECT * INTO source FROM public.sources WHERE source_id=p_source FOR SHARE SKIP LOCKED;
        IF NOT FOUND OR source.origin_kind<>'AUTHENTIC' OR NOT source.enabled
          OR source.rights_status<>'APPROVED' OR NOT coalesce(source.terms_url ~ '^https://[^/?#[:space:]]+',false)
        THEN RETURN; END IF;
        SELECT * INTO admission FROM deepnull_private.market_live_admission_epochs
          WHERE source_id=p_source AND stream_key=p_stream ORDER BY generation DESC LIMIT 1;
        IF NOT FOUND OR admission.state<>'APPROVED' OR admission.generation<>p_epoch
          OR admission.source_config_sha256<>source.config_version THEN RETURN; END IF;
        SELECT m.* INTO mapping FROM public.source_symbols m
          JOIN public.assets a ON a.asset_id=m.asset_id AND a.active
          WHERE m.id=admission.mapping_id AND m.source_id=p_source
            AND (a.asset_id,a.unit,m.provider_unit) IN (
              ('GOLD_18K_IRR_PER_GRAM','IRR_PER_GRAM','IRR_PER_GRAM'),
              ('GOLD_18K_IRR_PER_GRAM','IRR_PER_GRAM','TMN_PER_GRAM'),
              ('USD_IRR_FREE','IRR_PER_USD','IRR_PER_USD'), ('USD_IRR_FREE','IRR_PER_USD','TMN_PER_USD'),
              ('XAUUSD_USD_PER_TROY_OZ','USD_PER_TROY_OZ','USD_PER_TROY_OZ'),
              ('USDT_IRR','IRR_PER_USDT','IRR_PER_USDT'), ('USDT_IRR','IRR_PER_USDT','TMN_PER_USDT'))
            AND m.valid_from<=clock_timestamp()
            AND (m.valid_until IS NULL OR m.valid_until>clock_timestamp()) FOR SHARE OF m,a SKIP LOCKED;
        IF NOT FOUND THEN RETURN; END IF;
        -- Epoch affinity is encoded in the frozen scope, not inferred from a
        -- wall clock alone. '/' is forbidden in validated source/stream IDs;
        -- 'live:' + 64 hex + '.g' + bigint fits the 96-character queue key.
        scope_prefix := 'live:'||encode(sha256(convert_to(p_source||'/'||p_stream,'UTF8')),'hex')||'.g';
        scope := scope_prefix||p_epoch::text;
        -- The source SHARE lock excludes generation transitions. A prior
        -- generation therefore cannot acquire a new claim behind this check;
        -- any surviving RUNNING one must still exclude the new generation.
        IF EXISTS (SELECT FROM deepnull_private.job_runs j WHERE j.state='RUNNING'
          AND j.job_type='market_poll' AND j.scope_key<>scope AND starts_with(j.scope_key,scope_prefix))
        THEN RETURN; END IF;
        RETURN QUERY SELECT * FROM {_CORE}('market_poll',p_owner,p_lease_seconds,p_job,scope,admission.recorded_at,mapping.valid_until);
      END $poll$
    """)
    for signature in (_CORE_SIG, _EXACT_SIG):
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
        op.execute(f"""
          DO $$ BEGIN
            IF EXISTS (
              SELECT FROM pg_proc p CROSS JOIN LATERAL
                aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
              WHERE p.oid='{signature}'::regprocedure AND a.grantee<>p.proowner
            ) THEN RAISE EXCEPTION 'Unexpected private queue function privilege'; END IF;
          END $$
        """)
    _fixture_head(down_revision, revision)


def downgrade() -> None:
    op.execute("""DO $$ BEGIN IF NOT public.dn_fixture_db() THEN
        RAISE EXCEPTION 'Downgrade restricted to disposable fixture/test databases';
        END IF; END $$""")
    _fixture_head(revision, down_revision)
    _transition(original=True)
    op.execute(f"DROP FUNCTION {_EXACT_SIG}, {_CORE_SIG}")
