"""Private fixture forecast slots, fenced abstentions and immutable outcomes."""

from alembic import op

revision = "p09_0006"
down_revision = "p08_0005"
branch_labels = None
depends_on = None

_TABLES = ("forecast_slots", "forecasts", "outcomes")
_FUNCTIONS = (
    "validate_fixture_slot()",
    "validate_fixture_forecast()",
    "require_final_fixture_commit()",
    "validate_fixture_outcome()",
    "fixture_quote_at(text,timestamptz,timestamptz,timestamptz,timestamptz,timestamptz,timestamptz)",
    "fixture_calendar_at(timestamptz)",
)
_VIEW = "api_fixture_forecast_ledger"


def upgrade() -> None:
    for stmt in (
        """CREATE TABLE deepnull_private.forecast_slots (
          slot_id uuid PRIMARY KEY,
          asset_id text NOT NULL REFERENCES public.assets(asset_id)
            CHECK(asset_id='GOLD_18K_IRR_PER_GRAM'),
          as_of timestamptz NOT NULL, target_at timestamptz NOT NULL,
          grid_minutes smallint NOT NULL CHECK(grid_minutes IN (5,10,15,30,60)),
          state text NOT NULL CHECK(state IN ('SCHEDULED','RUNNING','FINAL','MISSED','CLOSED')),
          generation bigint NOT NULL DEFAULT 0 CHECK(generation BETWEEN 0 AND 3),
          owner uuid, lease_until timestamptz,
          created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
          CHECK(public.dn_fixture_db()),
          CHECK(isfinite(as_of) AND isfinite(target_at) AND target_at=as_of+interval '60 minutes'),
          CHECK(mod(extract(epoch FROM as_of),60)=0),
          CHECK ((state='RUNNING' AND owner IS NOT NULL AND lease_until IS NOT NULL AND isfinite(lease_until))
            OR (state<>'RUNNING' AND owner IS NULL AND lease_until IS NULL)),
          UNIQUE(asset_id,grid_minutes,as_of),
          UNIQUE(slot_id,asset_id,as_of,target_at,grid_minutes)
        )""",
        """CREATE TABLE deepnull_private.forecasts (
          forecast_id uuid PRIMARY KEY,
          slot_id uuid NOT NULL UNIQUE,
          asset_id text NOT NULL, as_of timestamptz NOT NULL, target_at timestamptz NOT NULL,
          grid_minutes smallint NOT NULL,
          generation bigint NOT NULL CHECK(generation BETWEEN 1 AND 3),
          lease_owner uuid NOT NULL, completion_fence_at timestamptz NOT NULL,
          issuance_kind text NOT NULL DEFAULT 'FIXTURE' CHECK(issuance_kind='FIXTURE'),
          status text NOT NULL DEFAULT 'NO_SIGNAL' CHECK(status='NO_SIGNAL'),
          issued_at timestamptz NOT NULL DEFAULT clock_timestamp(),
          reference_quote_id uuid REFERENCES public.market_observations(observation_id),
          session_id uuid REFERENCES deepnull_private.market_sessions(session_id),
          reasons text[] NOT NULL,
          CHECK(public.dn_fixture_db()),
          CHECK(isfinite(issued_at) AND issued_at>=as_of),
          CHECK((reference_quote_id IS NULL)=(session_id IS NULL)),
          CHECK(cardinality(reasons)=1 AND reasons IS NOT DISTINCT FROM ARRAY['NO_APPROVED_MODEL']::text[]),
          FOREIGN KEY(slot_id,asset_id,as_of,target_at,grid_minutes)
            REFERENCES deepnull_private.forecast_slots(slot_id,asset_id,as_of,target_at,grid_minutes)
        )""",
        """CREATE TABLE deepnull_private.outcomes (
          outcome_id uuid PRIMARY KEY,
          forecast_id uuid NOT NULL REFERENCES deepnull_private.forecasts(forecast_id),
          resolver_version text NOT NULL DEFAULT 'fixture-v1' CHECK(resolver_version='fixture-v1'),
          revision integer NOT NULL CHECK(revision>=1),
          status text NOT NULL CHECK(status IN ('RESOLVED','UNRESOLVED')),
          resolved_at timestamptz NOT NULL,
          evidence_cutoff timestamptz NOT NULL,
          base_quote_id uuid REFERENCES public.market_observations(observation_id),
          target_quote_id uuid REFERENCES public.market_observations(observation_id),
          actual_return double precision,
          label text CHECK(label IN ('UP','FLAT','DOWN')),
          horizon_error_us bigint,
          reason text CHECK(reason IN ('BASE_UNAVAILABLE','TARGET_UNAVAILABLE','SESSION_UNKNOWN',
            'MARKET_CLOSED','SOURCE_CONFLICT')),
          CHECK(public.dn_fixture_db()),
          CHECK(isfinite(resolved_at) AND isfinite(evidence_cutoff) AND evidence_cutoff<=resolved_at),
          CHECK((status='RESOLVED' AND base_quote_id IS NOT NULL AND target_quote_id IS NOT NULL
              AND actual_return>'-Infinity'::double precision AND actual_return<'Infinity'::double precision
              AND actual_return IS NOT NULL AND label IS NOT NULL AND horizon_error_us IS NOT NULL
              AND horizon_error_us BETWEEN -300000000 AND 300000000 AND reason IS NULL)
            OR (status='UNRESOLVED' AND target_quote_id IS NULL AND actual_return IS NULL
              AND label IS NULL AND horizon_error_us IS NULL AND reason IS NOT NULL)),
          UNIQUE(forecast_id,resolver_version,revision)
        )""",
        """CREATE INDEX ix_fixture_outcomes_history
          ON deepnull_private.outcomes(forecast_id,revision DESC)""",
        """CREATE FUNCTION deepnull_private.fixture_calendar_at(cutoff timestamptz) RETURNS text
          LANGUAGE sql STABLE SET search_path=pg_catalog,pg_temp AS $guard$
            SELECT v.calendar_version FROM deepnull_private.market_calendar_versions v
            WHERE v.origin_kind='FIXTURE' AND v.sealed_at IS NOT NULL AND v.known_at<=cutoff
            ORDER BY v.known_at DESC LIMIT 1
        $guard$""",
        """CREATE FUNCTION deepnull_private.fixture_quote_at(
          scoped_source text, availability_cutoff timestamptz, preferred timestamptz,
          first_at timestamptz, last_at timestamptz, session_start timestamptz, session_end timestamptz)
          RETURNS uuid LANGUAGE sql STABLE SET search_path=pg_catalog,pg_temp AS $guard$
          WITH visible AS (
            SELECT DISTINCT ON (o.event_key) o.* FROM public.market_observations o JOIN public.sources s
              ON s.source_id=o.source_id AND s.origin_kind='FIXTURE' AND s.enabled
            WHERE o.asset_id='GOLD_18K_IRR_PER_GRAM' AND o.source_id=scoped_source
              AND (CASE WHEN o.availability_basis='UNKNOWN' THEN greatest(o.ingested_at,o.available_at)
                        ELSE o.available_at END)<=availability_cutoff
            ORDER BY o.event_key,o.revision DESC,o.available_at DESC
          ), matching AS (
            SELECT * FROM visible WHERE event_at BETWEEN first_at AND last_at
              AND event_at>=session_start AND event_at<session_end
          ), usable AS (
            SELECT * FROM matching WHERE kind='QUOTE' AND quality='VALID'
              AND availability_basis IN ('LIVE_OBSERVED','PROVIDER_RELEASE')
              AND event_at<=available_at
          )
          SELECT observation_id FROM usable
          WHERE NOT EXISTS (SELECT FROM matching WHERE quality='CONFLICT')
            AND NOT EXISTS (SELECT FROM usable GROUP BY event_at HAVING min(price)<>max(price))
          ORDER BY abs(extract(epoch FROM event_at-preferred)),event_at,event_key COLLATE "C" LIMIT 1
        $guard$""",
        """CREATE FUNCTION deepnull_private.validate_fixture_slot() RETURNS trigger
          LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $guard$
        DECLARE
          at_now timestamptz := clock_timestamp();
        BEGIN
          IF NOT public.dn_fixture_db() THEN
            RAISE EXCEPTION 'Authentic forecast slots are not admitted' USING ERRCODE='42501';
          END IF;
          IF TG_OP='INSERT' THEN
            IF NEW.state<>'SCHEDULED' OR NEW.generation<>0 OR NEW.as_of>at_now THEN
              RAISE EXCEPTION 'Fixture slots must start scheduled at a historical cutoff' USING ERRCODE='23514';
            END IF;
            NEW.created_at := at_now;
            RETURN NEW;
          END IF;
          IF (NEW.slot_id,NEW.asset_id,NEW.as_of,NEW.target_at,NEW.grid_minutes,NEW.created_at)
              IS DISTINCT FROM
             (OLD.slot_id,OLD.asset_id,OLD.as_of,OLD.target_at,OLD.grid_minutes,OLD.created_at) THEN
            RAISE EXCEPTION 'Forecast slot identity is immutable' USING ERRCODE='55000';
          END IF;
          IF NEW.state='RUNNING' AND NEW.generation=OLD.generation+1
             AND NEW.lease_until>at_now AND NEW.lease_until<=at_now+interval '300 seconds'
             AND NEW.owner<>'00000000-0000-0000-0000-000000000000'
             AND (OLD.state='SCHEDULED' OR (OLD.state='RUNNING' AND OLD.lease_until<=at_now)) THEN
            RETURN NEW;
          END IF;
          IF NEW.state='FINAL' AND OLD.state='RUNNING' AND NEW.generation=OLD.generation
             AND OLD.lease_until>at_now AND EXISTS (
               SELECT FROM deepnull_private.forecasts f WHERE f.slot_id=OLD.slot_id
                 AND f.generation=OLD.generation AND f.lease_owner=OLD.owner
             ) THEN
            RETURN NEW;
          END IF;
          IF NEW.state IN ('MISSED','CLOSED') AND NEW.generation=OLD.generation
             AND (OLD.state='SCHEDULED' OR (OLD.state='RUNNING' AND OLD.lease_until<=at_now)) THEN
            RETURN NEW;
          END IF;
          RAISE EXCEPTION 'Invalid or fenced forecast slot transition' USING ERRCODE='P0002';
        END
        $guard$""",
        """CREATE FUNCTION deepnull_private.validate_fixture_forecast() RETURNS trigger
          LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $guard$
        DECLARE
          slot deepnull_private.forecast_slots%ROWTYPE;
          span deepnull_private.market_sessions%ROWTYPE;
          at_now timestamptz;
        BEGIN
          IF NOT public.dn_fixture_db() THEN
            RAISE EXCEPTION 'Authentic forecasts are not admitted' USING ERRCODE='42501';
          END IF;
          SELECT * INTO slot FROM deepnull_private.forecast_slots WHERE slot_id=NEW.slot_id FOR UPDATE;
          at_now := clock_timestamp();
          IF NOT FOUND OR slot.state<>'RUNNING' OR slot.generation<>NEW.generation
             OR slot.owner IS DISTINCT FROM NEW.lease_owner OR slot.lease_until<=at_now THEN
            RAISE EXCEPTION 'Fixture forecast lease is stale' USING ERRCODE='P0002';
          END IF;
          IF NEW.reference_quote_id IS NOT NULL THEN
            SELECT * INTO span FROM deepnull_private.market_sessions s WHERE s.session_id=NEW.session_id
              AND s.asset_id=slot.asset_id AND s.source_id IS NOT NULL AND s.state='OPEN'
              AND s.starts_at<=slot.as_of AND slot.target_at<s.ends_at
              AND mod(extract(epoch FROM slot.as_of-s.starts_at),slot.grid_minutes*60)=0
              AND s.calendar_version=deepnull_private.fixture_calendar_at(slot.as_of);
            IF NOT FOUND OR NEW.reference_quote_id IS DISTINCT FROM deepnull_private.fixture_quote_at(
              span.source_id,slot.as_of,slot.as_of,slot.as_of-interval '5 minutes',slot.as_of,
              span.starts_at,span.ends_at) THEN
              RAISE EXCEPTION 'Fixture forecast reference is not usable at the cutoff' USING ERRCODE='23514';
            END IF;
          END IF;
          NEW.issued_at := at_now;
          NEW.completion_fence_at := slot.lease_until;
          RETURN NEW;
        END
        $guard$""",
        """CREATE FUNCTION deepnull_private.require_final_fixture_commit() RETURNS trigger
          LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $guard$
        BEGIN
          IF clock_timestamp()>=NEW.completion_fence_at OR NOT EXISTS (
            SELECT FROM deepnull_private.forecast_slots s WHERE s.slot_id=NEW.slot_id
              AND s.state='FINAL' AND s.generation=NEW.generation
          ) THEN
            RAISE EXCEPTION 'Fixture forecast must finalize within the same valid lease transaction'
              USING ERRCODE='P0002';
          END IF;
          RETURN NULL;
        END
        $guard$""",
        """CREATE FUNCTION deepnull_private.validate_fixture_outcome() RETURNS trigger
          LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $guard$
        DECLARE
          f deepnull_private.forecasts%ROWTYPE;
          previous deepnull_private.outcomes%ROWTYPE;
          original deepnull_private.market_sessions%ROWTYPE;
          latest deepnull_private.market_sessions%ROWTYPE;
          base public.market_observations%ROWTYPE;
          observed public.market_observations%ROWTYPE;
          matured timestamptz;
          at_now timestamptz;
          result numeric;
        BEGIN
          IF NOT public.dn_fixture_db() THEN
            RAISE EXCEPTION 'Authentic forecast outcomes are not admitted' USING ERRCODE='42501';
          END IF;
          SELECT * INTO f FROM deepnull_private.forecasts WHERE forecast_id=NEW.forecast_id FOR UPDATE;
          IF NOT FOUND OR NOT EXISTS (
            SELECT FROM deepnull_private.forecast_slots s WHERE s.slot_id=f.slot_id AND s.state='FINAL'
          ) THEN
            RAISE EXCEPTION 'Outcomes require a finalized fixture forecast' USING ERRCODE='23503';
          END IF;
          SELECT * INTO previous FROM deepnull_private.outcomes o WHERE o.forecast_id=f.forecast_id
            ORDER BY o.revision DESC LIMIT 1;
          at_now := clock_timestamp();
          matured := f.target_at+interval '5 minutes';
          IF at_now<matured OR NEW.revision IS DISTINCT FROM coalesce(previous.revision,0)+1
             OR (previous.resolved_at IS NOT NULL AND at_now<=previous.resolved_at)
             OR NEW.base_quote_id IS DISTINCT FROM f.reference_quote_id THEN
            RAISE EXCEPTION 'Fixture outcome is immature, out of order or uses a different reference'
              USING ERRCODE='23514';
          END IF;
          IF NEW.actual_return IS NOT NULL OR NEW.label IS NOT NULL OR NEW.horizon_error_us IS NOT NULL THEN
            RAISE EXCEPTION 'Fixture outcome values must be derived from its quote IDs' USING ERRCODE='23514';
          END IF;
          NEW.resolved_at := at_now;
          NEW.evidence_cutoff := CASE WHEN NEW.revision=1 THEN matured ELSE at_now END;
          IF NEW.status='RESOLVED' THEN
            SELECT * INTO original FROM deepnull_private.market_sessions WHERE session_id=f.session_id;
            SELECT * INTO base FROM public.market_observations WHERE observation_id=f.reference_quote_id;
            SELECT * INTO latest FROM deepnull_private.market_sessions s WHERE s.asset_id=f.asset_id
              AND s.source_id=base.source_id AND s.state='OPEN'
              AND s.starts_at<=base.event_at AND f.target_at<s.ends_at
              AND s.calendar_version=deepnull_private.fixture_calendar_at(NEW.evidence_cutoff);
            IF NOT FOUND OR NEW.target_quote_id IS NULL
               OR NEW.target_quote_id IS DISTINCT FROM deepnull_private.fixture_quote_at(
                 base.source_id,NEW.evidence_cutoff,f.target_at,
                 greatest(base.event_at,f.target_at-interval '5 minutes'),f.target_at+interval '5 minutes',
                 greatest(original.starts_at,latest.starts_at),least(original.ends_at,latest.ends_at)
               ) THEN
              RAISE EXCEPTION 'Fixture target is not the eligible benchmark in the frozen window'
                USING ERRCODE='23514';
            END IF;
            SELECT * INTO observed FROM public.market_observations WHERE observation_id=NEW.target_quote_id;
            -- NUMERIC division uses input scale when choosing output precision.
            -- Keep the class decision exact around delta before converting to
            -- Float64 for the read model; adjacent valid ticks can differ by 1e-30.
            result := ln(observed.price::numeric(100,70)/base.price::numeric(100,70));
            NEW.actual_return := result::double precision;
            NEW.label := CASE WHEN result>0.002 THEN 'UP' WHEN result< -0.002 THEN 'DOWN' ELSE 'FLAT' END;
            NEW.horizon_error_us := (extract(epoch FROM observed.event_at-f.target_at)*1000000)::bigint;
          END IF;
          IF previous.revision IS NOT NULL AND (NEW.status,NEW.target_quote_id,NEW.reason)
            IS NOT DISTINCT FROM (previous.status,previous.target_quote_id,previous.reason) THEN
            RAISE EXCEPTION 'Fixture outcome revision must record changed evidence' USING ERRCODE='23514';
          END IF;
          RETURN NEW;
        END
        $guard$""",
        """CREATE TRIGGER fixture_slot_transition BEFORE INSERT OR UPDATE ON deepnull_private.forecast_slots
          FOR EACH ROW EXECUTE FUNCTION deepnull_private.validate_fixture_slot()""",
        """CREATE TRIGGER immutable_slot_identity BEFORE DELETE OR TRUNCATE ON deepnull_private.forecast_slots
          FOR EACH STATEMENT EXECUTE FUNCTION public.dn_immutable()""",
        """CREATE TRIGGER fixture_forecast_guard BEFORE INSERT ON deepnull_private.forecasts
          FOR EACH ROW EXECUTE FUNCTION deepnull_private.validate_fixture_forecast()""",
        """CREATE CONSTRAINT TRIGGER fixture_forecast_fenced_commit AFTER INSERT ON deepnull_private.forecasts
          DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
          EXECUTE FUNCTION deepnull_private.require_final_fixture_commit()""",
        """CREATE TRIGGER fixture_outcome_guard BEFORE INSERT ON deepnull_private.outcomes
          FOR EACH ROW EXECUTE FUNCTION deepnull_private.validate_fixture_outcome()""",
        """CREATE VIEW public.api_fixture_forecast_ledger WITH (security_barrier=true) AS
          SELECT s.slot_id,s.asset_id,s.as_of,s.target_at,s.grid_minutes,s.state AS slot_state,
            f.forecast_id,f.issued_at,f.status AS forecast_status,f.reasons,
            CASE WHEN f.forecast_id IS NOT NULL THEN coalesce(o.status,'PENDING') END AS outcome_status,
            o.revision AS outcome_revision,o.resolved_at,o.actual_return,o.label,o.horizon_error_us,
            o.reason AS outcome_reason,
            b.price AS reference_price_irr,b.event_at AS reference_quote_at,
            CASE WHEN o.status='RESOLVED' THEN b.price END AS actual_base_price_irr,
            CASE WHEN o.status='RESOLVED' THEN b.event_at END AS actual_base_quote_at,
            q.price AS actual_target_price_irr,q.event_at AS actual_target_quote_at,
            'FIXTURE'::text AS data_mode
          FROM deepnull_private.forecast_slots s
          LEFT JOIN deepnull_private.forecasts f ON f.slot_id=s.slot_id AND s.state='FINAL'
          LEFT JOIN public.market_observations b ON b.observation_id=f.reference_quote_id
          LEFT JOIN LATERAL (
            SELECT revision,status,resolved_at,actual_return,label,horizon_error_us,reason,target_quote_id
            FROM deepnull_private.outcomes WHERE forecast_id=f.forecast_id ORDER BY revision DESC LIMIT 1
          ) o ON true
          LEFT JOIN public.market_observations q ON o.status='RESOLVED' AND q.observation_id=o.target_quote_id
          WHERE public.dn_fixture_db()""",
    ):
        op.execute(stmt)
    for table in ("forecasts", "outcomes"):
        op.execute(
            f"CREATE TRIGGER immutable_fixture_forecast_ledger BEFORE UPDATE OR DELETE OR TRUNCATE "
            f"ON deepnull_private.{table} FOR EACH STATEMENT EXECUTE FUNCTION public.dn_immutable()"
        )
    for table in _TABLES:
        op.execute(f"REVOKE ALL ON deepnull_private.{table} FROM PUBLIC")
    for function in _FUNCTIONS:
        op.execute(f"REVOKE ALL ON FUNCTION deepnull_private.{function} FROM PUBLIC")
    op.execute(f"REVOKE ALL ON public.{_VIEW} FROM PUBLIC")
    op.execute(f"""DO $$ DECLARE
      role_name text;
    BEGIN
      FOREACH role_name IN ARRAY ARRAY['deepnull_worker','deepnull_api'] LOOP
        IF EXISTS(SELECT FROM pg_catalog.pg_roles WHERE rolname=role_name) THEN
          EXECUTE format('REVOKE ALL ON deepnull_private.forecast_slots,deepnull_private.forecasts,
            deepnull_private.outcomes,public.{_VIEW} FROM %I',role_name);
        END IF;
      END LOOP;
      IF EXISTS(SELECT FROM pg_catalog.pg_roles WHERE rolname='deepnull_api') THEN
        GRANT SELECT ON public.{_VIEW} TO deepnull_api;
      END IF;
    END $$""")


def downgrade() -> None:
    op.execute("""DO $$ BEGIN IF NOT public.dn_fixture_db() THEN
        RAISE EXCEPTION 'Downgrade restricted to disposable fixture/test databases';
        END IF; END $$""")
    op.execute(f"DROP VIEW public.{_VIEW}")
    for table in reversed(_TABLES):
        op.execute(f"DROP TABLE deepnull_private.{table}")
    for function in _FUNCTIONS:
        op.execute(f"DROP FUNCTION deepnull_private.{function}")
