"""Private point-in-time calendars and immutable native bar metadata (DN-010)."""

from alembic import op

revision = "p03_0003"
down_revision = "p02_0002"
branch_labels = None
depends_on = None

_TABLES = ("market_calendar_versions", "market_sessions", "market_bars")
_FUNCTIONS = ("guard_calendar_version", "guard_calendar_session", "guard_unadmitted_bar")


def upgrade() -> None:
    for stmt in (
        """CREATE TABLE deepnull_private.market_calendar_versions (
          calendar_version text PRIMARY KEY CHECK(calendar_version ~ '^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$'),
          origin_kind text NOT NULL CHECK(origin_kind IN ('FIXTURE','AUTHENTIC')),
          known_at timestamptz NOT NULL CHECK(isfinite(known_at)),
          calendar_sha256 text NOT NULL CHECK(calendar_sha256 ~ '^[0-9a-f]{64}$'),
          created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
          sealed_at timestamptz,
          CHECK ((origin_kind='FIXTURE') = public.dn_fixture_db()),
          CHECK (isfinite(created_at) AND known_at<=created_at),
          CHECK (sealed_at IS NULL OR (isfinite(sealed_at) AND sealed_at>=created_at)),
          UNIQUE (origin_kind,known_at)
        )""",
        """CREATE INDEX ix_calendars_asof
          ON deepnull_private.market_calendar_versions(origin_kind,known_at DESC)
          WHERE sealed_at IS NOT NULL""",
        """CREATE TABLE deepnull_private.market_sessions (
          session_id uuid PRIMARY KEY,
          asset_id text NOT NULL REFERENCES public.assets(asset_id),
          source_id text REFERENCES public.sources(source_id),
          scope_source_key text GENERATED ALWAYS AS (coalesce(source_id,'')) STORED,
          starts_at timestamptz NOT NULL, ends_at timestamptz NOT NULL,
          calendar_version text NOT NULL REFERENCES deepnull_private.market_calendar_versions(calendar_version),
          state text NOT NULL CHECK(state IN ('OPEN','CLOSED','UNKNOWN')),
          created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
          CHECK (source_id IS NULL OR source_id <> ''),
          CHECK (isfinite(starts_at) AND isfinite(ends_at) AND ends_at > starts_at),
          CONSTRAINT market_sessions_no_overlap EXCLUDE USING gist(
            calendar_version WITH =, asset_id WITH =, scope_source_key WITH =,
            tstzrange(starts_at,ends_at,'[)') WITH &&
          )
        )""",
        """CREATE TABLE deepnull_private.market_bars (
          bar_id uuid PRIMARY KEY,
          source_id text NOT NULL REFERENCES public.sources(source_id),
          asset_id text NOT NULL, price_unit text NOT NULL,
          run_id uuid NOT NULL,
          provider_symbol text NOT NULL, mapping_version text NOT NULL,
          grid_minutes smallint NOT NULL CHECK(grid_minutes BETWEEN 1 AND 1440),
          starts_at timestamptz NOT NULL, ends_at timestamptz NOT NULL,
          ingested_at timestamptz NOT NULL, available_at timestamptz NOT NULL,
          revision integer NOT NULL CHECK(revision>=1),
          open_price numeric(30,10) NOT NULL, high_price numeric(30,10) NOT NULL,
          low_price numeric(30,10) NOT NULL, close_price numeric(30,10) NOT NULL,
          volume numeric(30,10), volume_unit text, volume_basis text,
          observation_count integer CHECK(observation_count>0),
          kind text NOT NULL CHECK(kind='PROVIDER_BAR'),
          completeness text NOT NULL CHECK(completeness IN ('COMPLETE','PARTIAL','UNKNOWN')),
          coverage_starts_at timestamptz, coverage_ends_at timestamptz,
          payload_hash text NOT NULL CHECK(payload_hash ~ '^[0-9a-f]{64}$'),
          created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
          FOREIGN KEY(asset_id,price_unit) REFERENCES public.assets(asset_id,unit),
          FOREIGN KEY(run_id,source_id) REFERENCES public.ingest_runs(run_id,source_id),
          FOREIGN KEY(source_id,provider_symbol,mapping_version)
            REFERENCES public.source_symbols(source_id,provider_symbol,mapping_version),
          CHECK (isfinite(starts_at) AND isfinite(ends_at)
            AND isfinite(ingested_at) AND isfinite(available_at)
            AND ends_at=starts_at+grid_minutes*interval '1 minute'
            AND ends_at<=ingested_at AND ingested_at<=available_at),
          CHECK (low_price>0 AND high_price<'Infinity'::numeric
            AND open_price BETWEEN low_price AND high_price
            AND close_price BETWEEN low_price AND high_price),
          CHECK (
            (volume IS NULL AND volume_unit IS NULL AND volume_basis IS NULL) OR
            (volume IS NOT NULL AND volume>=0 AND volume<'Infinity'::numeric
              AND volume_unit IS NOT NULL AND volume_unit ~ '^[A-Za-z0-9][A-Za-z0-9_./-]{0,63}$'
              AND volume_basis IS NOT DISTINCT FROM 'PROVIDER_REPORTED')
          ),
          CHECK (
            (completeness='UNKNOWN' AND coverage_starts_at IS NULL AND coverage_ends_at IS NULL) OR
            (completeness='COMPLETE' AND coverage_starts_at IS NOT NULL AND coverage_ends_at IS NOT NULL
              AND coverage_starts_at=starts_at AND coverage_ends_at=ends_at) OR
            (completeness='PARTIAL' AND coverage_starts_at IS NOT NULL AND coverage_ends_at IS NOT NULL
              AND starts_at<=coverage_starts_at AND coverage_starts_at<coverage_ends_at
              AND coverage_ends_at<=ends_at AND (coverage_starts_at<>starts_at OR coverage_ends_at<>ends_at))
          ),
          UNIQUE(source_id,asset_id,grid_minutes,starts_at,revision),
          UNIQUE(source_id,asset_id,grid_minutes,starts_at,payload_hash)
        )""",
        """CREATE INDEX ix_market_bars_asof ON deepnull_private.market_bars
          (asset_id,source_id,grid_minutes,starts_at DESC,available_at DESC,revision DESC)""",
        """CREATE FUNCTION deepnull_private.guard_calendar_version() RETURNS trigger
          LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $guard$
        BEGIN
          IF TG_OP='INSERT' THEN
            IF NEW.sealed_at IS NOT NULL THEN
              RAISE EXCEPTION 'Calendar must be created unsealed' USING ERRCODE='23514';
            END IF;
            NEW.created_at := clock_timestamp();
          ELSIF TG_OP='UPDATE' THEN
            IF OLD.sealed_at IS NOT NULL OR NEW.sealed_at IS NULL OR
               (NEW.calendar_version,NEW.origin_kind,NEW.known_at,NEW.calendar_sha256,NEW.created_at)
               IS DISTINCT FROM
               (OLD.calendar_version,OLD.origin_kind,OLD.known_at,OLD.calendar_sha256,OLD.created_at) THEN
              RAISE EXCEPTION 'Calendar version is immutable except for first seal' USING ERRCODE='55000';
            END IF;
            NEW.sealed_at := clock_timestamp();
          END IF;
          RETURN NEW;
        END
        $guard$""",
        """CREATE FUNCTION deepnull_private.guard_calendar_session() RETURNS trigger
          LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $guard$
        DECLARE
          sealed timestamptz;
        BEGIN
          -- A concurrent seal cannot race a late insert. Session readers must
          -- select only sealed versions available by their chosen cutoff.
          SELECT c.sealed_at INTO sealed FROM deepnull_private.market_calendar_versions c
            WHERE c.calendar_version=NEW.calendar_version FOR SHARE;
          IF FOUND AND sealed IS NOT NULL THEN
            RAISE EXCEPTION 'Cannot append sessions to a sealed calendar' USING ERRCODE='55000';
          END IF;
          RETURN NEW;
        END
        $guard$""",
        """CREATE FUNCTION deepnull_private.guard_unadmitted_bar() RETURNS trigger
          LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $guard$
        DECLARE
          prior_revision integer;
          prior_availability timestamptz;
                BEGIN
          -- Authentic provider bars have not passed rights/native-cadence review.
          -- A future migration must add that contract before enabling any writes.
          IF NOT public.dn_fixture_db() THEN
            RAISE EXCEPTION 'Authentic market bars are not admitted' USING ERRCODE='42501';
          END IF;
          PERFORM FROM public.sources WHERE source_id=NEW.source_id AND enabled
            AND origin_kind='FIXTURE' AND rights_status='FIXTURE' FOR SHARE;
          IF NOT FOUND THEN
            RAISE EXCEPTION 'Bar requires an admitted fixture source' USING ERRCODE='42501';
          END IF;
          IF NEW.available_at > clock_timestamp() OR NOT EXISTS (
            SELECT FROM public.source_symbols AS m JOIN public.assets AS a USING(asset_id)
            WHERE m.source_id=NEW.source_id AND m.provider_symbol=NEW.provider_symbol
              AND m.mapping_version=NEW.mapping_version AND m.asset_id=NEW.asset_id AND a.active
              AND m.valid_from<=NEW.starts_at AND (m.valid_until IS NULL OR NEW.ends_at<=m.valid_until)
          ) THEN
            RAISE EXCEPTION 'Bar is future-dated or outside its effective asset mapping' USING ERRCODE='23514';
          END IF;
          -- Serialize revisions for exactly one bar; epoch binds the lock
          -- identically even if writers use different session time zones.
          PERFORM pg_advisory_xact_lock(hashtextextended('deepnull:native-bar:' ||
            jsonb_build_array(NEW.source_id,NEW.asset_id,NEW.grid_minutes,
              extract(epoch FROM NEW.starts_at))::text,0));
          SELECT b.revision,b.available_at INTO prior_revision,prior_availability
            FROM deepnull_private.market_bars b
            WHERE (b.source_id,b.asset_id,b.grid_minutes,b.starts_at)=
              (NEW.source_id,NEW.asset_id,NEW.grid_minutes,NEW.starts_at)
            ORDER BY b.revision DESC LIMIT 1;
          IF NEW.revision IS DISTINCT FROM coalesce(prior_revision,0)+1 OR
             NEW.available_at<=prior_availability THEN
            RAISE EXCEPTION 'Bar revision or availability did not advance' USING ERRCODE='23514';
          END IF;
          RETURN NEW;
        END
        $guard$""",
        """CREATE TRIGGER market_calendar_version_write
          BEFORE INSERT OR UPDATE ON deepnull_private.market_calendar_versions FOR EACH ROW
          EXECUTE FUNCTION deepnull_private.guard_calendar_version()""",
        """CREATE TRIGGER market_calendar_version_no_delete
          BEFORE DELETE OR TRUNCATE ON deepnull_private.market_calendar_versions FOR EACH STATEMENT
          EXECUTE FUNCTION public.dn_immutable()""",
        """CREATE TRIGGER market_session_draft_only
          BEFORE INSERT ON deepnull_private.market_sessions FOR EACH ROW
          EXECUTE FUNCTION deepnull_private.guard_calendar_session()""",
        """CREATE TRIGGER market_bar_fixture_only
          BEFORE INSERT ON deepnull_private.market_bars FOR EACH ROW
          EXECUTE FUNCTION deepnull_private.guard_unadmitted_bar()""",
    ):
        op.execute(stmt)
    for table in _TABLES:
        op.execute(f"REVOKE ALL ON deepnull_private.{table} FROM PUBLIC")
    for table in ("market_sessions", "market_bars"):
        op.execute(
            f"CREATE TRIGGER immutable_market_ledger BEFORE UPDATE OR DELETE OR TRUNCATE "
            f"ON deepnull_private.{table} FOR EACH STATEMENT EXECUTE FUNCTION public.dn_immutable()"
        )
    for function in _FUNCTIONS:
        op.execute(f"REVOKE ALL ON FUNCTION deepnull_private.{function}() FROM PUBLIC")
    op.execute("""DO $$ DECLARE
      role_name text;
    BEGIN
      FOREACH role_name IN ARRAY ARRAY['deepnull_worker','deepnull_api'] LOOP
        IF EXISTS(SELECT FROM pg_roles WHERE rolname=role_name) THEN
          EXECUTE format('REVOKE ALL ON SCHEMA deepnull_private FROM %I',role_name);
          EXECUTE format('REVOKE ALL ON deepnull_private.market_calendar_versions,
            deepnull_private.market_sessions,deepnull_private.market_bars FROM %I',role_name);
          EXECUTE format('REVOKE ALL ON FUNCTION deepnull_private.guard_calendar_version(),
            deepnull_private.guard_calendar_session(),deepnull_private.guard_unadmitted_bar() FROM %I',role_name);
        END IF;
      END LOOP;
    END $$""")


def downgrade() -> None:
    # Never remove an authentic calendar ledger automatically. Use a reviewed
    # compatible application rollback or verified database restore instead.
    op.execute("""DO $$ BEGIN IF NOT public.dn_fixture_db() THEN
        RAISE EXCEPTION 'Downgrade restricted to disposable fixture/test databases';
        END IF; END $$""")
    for table in reversed(_TABLES):
        op.execute(f"DROP TABLE deepnull_private.{table}")
    for function in reversed(_FUNCTIONS):
        op.execute(f"DROP FUNCTION deepnull_private.{function}()")
