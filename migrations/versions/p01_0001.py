"""Admission, append-only observation ledger and safe read views (DN-003/004)."""

from alembic import op

revision = "p01_0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Each call is a single statement, including when generating an offline SQL script.
    for stmt in (
        "REVOKE CREATE ON SCHEMA public FROM PUBLIC",
        """CREATE FUNCTION dn_fixture_db() RETURNS boolean LANGUAGE sql STABLE
        SET search_path = pg_catalog AS $$
          SELECT current_database() IN ('deepnull_fixture','deepnull_test')
                 OR current_database() ~ '^deepnull_test_[a-z0-9_]+$'
        $$""",
        """CREATE TABLE assets (
          asset_id text PRIMARY KEY, unit text NOT NULL, kind text NOT NULL,
          calendar_id text NOT NULL, active boolean NOT NULL DEFAULT true,
          UNIQUE(asset_id,unit)
        )""",
        """CREATE TABLE source_groups (
          group_id text PRIMARY KEY, name text NOT NULL, lineage_notes text NOT NULL
        )""",
        """CREATE TABLE sources (
          source_id text PRIMARY KEY, group_id text NOT NULL REFERENCES source_groups,
          name text NOT NULL, config_version text NOT NULL, enabled boolean NOT NULL DEFAULT false,
          rights_status text NOT NULL CHECK (rights_status IN ('UNKNOWN','APPROVED','DENIED','FIXTURE')),
          terms_url text, origin_kind text NOT NULL CHECK (origin_kind IN ('AUTHENTIC','FIXTURE')),
          CHECK (NOT enabled OR rights_status IN ('APPROVED','FIXTURE')),
          CHECK ((origin_kind = 'FIXTURE') = (rights_status = 'FIXTURE')),
          CHECK ((origin_kind = 'FIXTURE') = (left(source_id,8) = 'fixture:')),
          CHECK ((origin_kind = 'FIXTURE') = dn_fixture_db())
        )""",
        """CREATE TABLE source_symbols (
          id uuid PRIMARY KEY, source_id text NOT NULL REFERENCES sources,
          asset_id text NOT NULL REFERENCES assets, provider_symbol text NOT NULL,
          provider_unit text NOT NULL, valid_from timestamptz NOT NULL,
          valid_until timestamptz, mapping_version text NOT NULL,
          CHECK (isfinite(valid_from) AND (valid_until IS NULL OR
            (isfinite(valid_until) AND valid_until > valid_from))),
          UNIQUE (source_id,provider_symbol,mapping_version)
        )""",
        # Exclusion also serializes concurrent inserts without hand-rolled locking.
        "CREATE EXTENSION IF NOT EXISTS btree_gist",
        """ALTER TABLE source_symbols ADD CONSTRAINT source_symbol_no_overlap
          EXCLUDE USING gist(source_id WITH =, provider_symbol WITH =,
            tstzrange(valid_from,valid_until,'[)') WITH &&)""",
        """CREATE TABLE ingest_runs (
          run_id uuid PRIMARY KEY, source_id text NOT NULL REFERENCES sources, started_at timestamptz NOT NULL,
          finished_at timestamptz NOT NULL, cursor_before text, cursor_after text,
          status text NOT NULL CHECK (status IN ('SUCCESS','FAILED','PARTIAL')),
          raw_sha256 text CHECK (raw_sha256 ~ '^[0-9a-f]{64}$'), raw_uri text,
          counts jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(counts)='object'), error_code text,
          CHECK(isfinite(started_at) AND isfinite(finished_at) AND finished_at>=started_at),
          UNIQUE(run_id,source_id)
        )""",
        """CREATE TABLE market_observations (
          observation_id uuid PRIMARY KEY, source_id text NOT NULL REFERENCES sources,
          asset_id text NOT NULL, run_id uuid NOT NULL, event_key text NOT NULL CHECK (event_key <> ''),
          revision integer NOT NULL CHECK (revision >= 1), event_at timestamptz NOT NULL,
          available_at timestamptz NOT NULL, ingested_at timestamptz NOT NULL,
          availability_basis text NOT NULL CHECK (availability_basis IN
            ('LIVE_OBSERVED','PROVIDER_RELEASE','CONSERVATIVE_ESTIMATE','UNKNOWN')),
          raw_value numeric(30,10) NOT NULL CHECK(raw_value > 0 AND raw_value < 'Infinity'::numeric),
          raw_unit text NOT NULL CHECK (raw_unit <> ''),
          price numeric(30,10) NOT NULL CHECK (price > 0 AND price < 'Infinity'::numeric),
          price_unit text NOT NULL, kind text NOT NULL CHECK (kind IN ('QUOTE','TRADE')),
          payload_hash text NOT NULL CHECK (payload_hash ~ '^[0-9a-f]{64}$'),
          quality text NOT NULL CHECK (quality IN ('VALID','QUARANTINED','CONFLICT')),
          flags jsonb NOT NULL DEFAULT '[]' CHECK(jsonb_typeof(flags)='array'),
          CHECK (isfinite(event_at) AND isfinite(available_at) AND isfinite(ingested_at)),
          CHECK (availability_basis <> 'LIVE_OBSERVED' OR available_at >= ingested_at),
          UNIQUE(source_id,asset_id,event_key,revision), UNIQUE(source_id,asset_id,event_key,payload_hash),
          FOREIGN KEY(asset_id,price_unit) REFERENCES assets(asset_id,unit),
          FOREIGN KEY(run_id,source_id) REFERENCES ingest_runs(run_id,source_id)
        )""",
        """CREATE INDEX ix_obs_asof ON market_observations
          (asset_id,source_id,event_at DESC,available_at DESC,revision DESC)""",
        """CREATE INDEX ix_obs_revision ON market_observations
          (source_id,asset_id,event_key,available_at DESC,revision DESC)""",
        """CREATE TABLE source_watermarks (
          source_id text NOT NULL REFERENCES sources, stream_key text NOT NULL, cursor text,
          last_event_at timestamptz, last_success_at timestamptz, failure_count integer NOT NULL
            DEFAULT 0 CHECK(failure_count>=0), state text NOT NULL, updated_at timestamptz NOT NULL
            DEFAULT clock_timestamp(), PRIMARY KEY(source_id,stream_key)
        )""",
        """CREATE TABLE data_quality_issues (
          issue_id uuid PRIMARY KEY, source_id text REFERENCES sources, asset_id text REFERENCES assets,
          run_id uuid REFERENCES ingest_runs, rule_code text NOT NULL, severity text NOT NULL,
          observed_at timestamptz NOT NULL, evidence jsonb NOT NULL DEFAULT '{}', resolved_at timestamptz,
          CHECK(jsonb_typeof(evidence)='object'), CHECK(resolved_at IS NULL OR resolved_at >= observed_at)
        )""",
        """CREATE FUNCTION dn_immutable() RETURNS trigger LANGUAGE plpgsql
          SET search_path = pg_catalog AS $$ BEGIN
          RAISE EXCEPTION 'immutable ledger: %',TG_TABLE_NAME USING ERRCODE='55000'; END $$""",
        "CREATE TRIGGER immutable_raw BEFORE UPDATE OR DELETE OR TRUNCATE ON market_observations "
        "FOR EACH STATEMENT EXECUTE FUNCTION dn_immutable()",
        "CREATE TRIGGER immutable_run BEFORE UPDATE OR DELETE OR TRUNCATE ON ingest_runs "
        "FOR EACH STATEMENT EXECUTE FUNCTION dn_immutable()",
        """INSERT INTO assets(asset_id,unit,kind,calendar_id) VALUES
          ('GOLD_18K_IRR_PER_GRAM','IRR_PER_GRAM','DOMESTIC_GOLD','IR_GOLD'),
          ('USD_IRR_FREE','IRR_PER_USD','FREE_MARKET_FX','IR_FX'),
          ('XAUUSD_USD_PER_TROY_OZ','USD_PER_TROY_OZ','GLOBAL_GOLD','XAU'),
          ('USDT_IRR','IRR_PER_USDT','CRYPTO_PROXY','CRYPTO')""",
        """INSERT INTO source_groups SELECT 'fixture:p01','Offline QA fixture','Synthetic verification only'
          WHERE dn_fixture_db()""",
        """INSERT INTO sources SELECT 'fixture:p01','fixture:p01','Offline QA fixture','p01-v1',true,
          'FIXTURE',NULL,'FIXTURE' WHERE dn_fixture_db()""",
        """CREATE VIEW api_fixture_latest WITH (security_barrier=true) AS
          WITH eligible AS (
            SELECT DISTINCT ON (o.source_id,o.asset_id,o.event_key)
              o.observation_id,o.asset_id,o.source_id,o.price_unit AS unit,o.price,o.event_at,
              o.available_at,o.quality,o.revision,o.availability_basis,s.origin_kind
            FROM market_observations o JOIN sources s USING(source_id)
            WHERE dn_fixture_db() AND s.origin_kind='FIXTURE' AND s.enabled
              AND o.available_at<=statement_timestamp()
            ORDER BY o.source_id,o.asset_id,o.event_key,o.revision DESC,o.available_at DESC)
          SELECT DISTINCT ON (asset_id) asset_id,source_id,unit,price,event_at,available_at,origin_kind
          FROM eligible WHERE quality='VALID' AND availability_basis<>'UNKNOWN'
          AND event_at<=statement_timestamp()
          ORDER BY asset_id,event_at DESC,revision DESC,observation_id DESC""",
        "CREATE VIEW api_schema_status AS SELECT version_num FROM alembic_version",
        """DO $$ BEGIN
          IF EXISTS (SELECT FROM pg_roles WHERE rolname='deepnull_worker') THEN
            GRANT USAGE ON SCHEMA public TO deepnull_worker;
            GRANT SELECT ON assets,sources,source_groups,source_symbols,market_observations,
              ingest_runs,source_watermarks,data_quality_issues,api_fixture_latest,api_schema_status
              TO deepnull_worker;
            GRANT INSERT ON ingest_runs,market_observations,data_quality_issues TO deepnull_worker;
            GRANT INSERT,UPDATE ON source_watermarks TO deepnull_worker;
          END IF;
          IF EXISTS (SELECT FROM pg_roles WHERE rolname='deepnull_api') THEN
            GRANT USAGE ON SCHEMA public TO deepnull_api;
            GRANT SELECT ON api_fixture_latest,api_schema_status TO deepnull_api;
          END IF;
        END $$""",
    ):
        op.execute(stmt)


def downgrade() -> None:
    # Never deploy a destructive production downgrade. Live rollback is restore/redeploy.
    op.execute("""DO $$ BEGIN IF NOT dn_fixture_db() THEN
        RAISE EXCEPTION 'Downgrade restricted to disposable fixture/test databases';
        END IF; END $$""")
    for name in ("api_fixture_latest", "api_schema_status"):
        op.execute(f"DROP VIEW {name}")
    for name in (
        "data_quality_issues",
        "source_watermarks",
        "market_observations",
        "ingest_runs",
        "source_symbols",
        "sources",
        "source_groups",
        "assets",
    ):
        op.execute(f"DROP TABLE {name}")
    op.execute("DROP FUNCTION dn_immutable()")
    op.execute("DROP FUNCTION dn_fixture_db()")
