"""Private live-quote evidence boundary. No live writer, scheduler or API grant."""

from alembic import op

revision = "p02_0010"
down_revision = "p09_0009"
branch_labels = None
depends_on = None

_TABLES = (
    "deepnull_private.market_live_admission_epochs",
    "deepnull_private.market_live_receipts",
)
_FUNCTIONS = (
    "deepnull_private.guard_live_admission_epoch()",
    "deepnull_private.revoke_live_admissions_on_source_change()",
    "deepnull_private.guard_pinned_live_mapping()",
    "deepnull_private.guard_live_quote_receipt()",
)


def upgrade() -> None:
    for statement in (
        """CREATE TABLE deepnull_private.market_live_admission_epochs (
          source_id text NOT NULL REFERENCES public.sources(source_id)
            CHECK(source_id COLLATE "C" ~ '^[a-z][a-z0-9-]{0,47}$'),
          stream_key text NOT NULL CHECK(stream_key COLLATE "C" ~ '^[a-z][a-z0-9:-]{0,63}$'),
          generation bigint NOT NULL CHECK(generation BETWEEN 1 AND 9223372036854775806),
          state text NOT NULL CHECK(state IN ('APPROVED','REVOKED')),
          source_config_sha256 text NOT NULL CHECK(source_config_sha256 ~ '^[0-9a-f]{64}$'),
          rights_evidence_sha256 text NOT NULL CHECK(rights_evidence_sha256 ~ '^[0-9a-f]{64}$'),
          mapping_id uuid NOT NULL REFERENCES public.source_symbols(id),
          max_event_age_seconds integer NOT NULL CHECK(max_event_age_seconds BETWEEN 1 AND 3600),
          recorded_at timestamptz NOT NULL CHECK(isfinite(recorded_at)),
          PRIMARY KEY(source_id,stream_key,generation),
          CHECK(NOT public.dn_fixture_db())
        )""",
        """CREATE INDEX ix_live_epochs_mapping
          ON deepnull_private.market_live_admission_epochs(mapping_id)""",
        """CREATE TABLE deepnull_private.market_live_receipts (
          request_id uuid PRIMARY KEY CHECK(request_id<>'00000000-0000-0000-0000-000000000000'),
          source_id text NOT NULL,
          stream_key text NOT NULL,
          admission_generation bigint NOT NULL,
          asset_id text NOT NULL,
          price_unit text NOT NULL,
          raw_unit text NOT NULL,
          event_key text NOT NULL CHECK(event_key<>'' AND octet_length(event_key)<=256),
          payload_sha256 text NOT NULL CHECK(payload_sha256 ~ '^[0-9a-f]{64}$'),
          payload_bytes integer NOT NULL CHECK(payload_bytes BETWEEN 1 AND 1048576),
          parser_version text NOT NULL CHECK(parser_version COLLATE "C" ~ '^[a-z][a-z0-9-]{0,47}$'),
          raw_value numeric NOT NULL CHECK(raw_value>0 AND raw_value<1e20 AND trunc(raw_value,10)=raw_value),
          price numeric NOT NULL CHECK(price>0 AND price<1e20 AND trunc(price,10)=price),
          event_at timestamptz NOT NULL CHECK(isfinite(event_at)),
          request_started_at timestamptz NOT NULL CHECK(isfinite(request_started_at)),
          received_at timestamptz NOT NULL CHECK(isfinite(received_at)),
          parsed_at timestamptz NOT NULL CHECK(isfinite(parsed_at)),
          recorded_at timestamptz NOT NULL CHECK(isfinite(recorded_at)),
          FOREIGN KEY(source_id,stream_key,admission_generation)
            REFERENCES deepnull_private.market_live_admission_epochs(source_id,stream_key,generation),
          FOREIGN KEY(asset_id,price_unit) REFERENCES public.assets(asset_id,unit),
          CHECK(NOT public.dn_fixture_db()),
          CHECK(event_at<=received_at AND request_started_at<=received_at
                AND received_at<=parsed_at AND parsed_at<=recorded_at
                AND recorded_at-request_started_at<=interval '300 seconds'),
          CHECK(
            (asset_id,price_unit) IN (
              ('GOLD_18K_IRR_PER_GRAM','IRR_PER_GRAM'), ('USD_IRR_FREE','IRR_PER_USD'),
              ('XAUUSD_USD_PER_TROY_OZ','USD_PER_TROY_OZ'), ('USDT_IRR','IRR_PER_USDT'))
            AND ((raw_unit=price_unit AND price=raw_value)
              OR ((raw_unit,price_unit) IN (
                ('TMN_PER_GRAM','IRR_PER_GRAM'), ('TMN_PER_USD','IRR_PER_USD'),
                ('TMN_PER_USDT','IRR_PER_USDT')) AND price=10*raw_value)))
        )""",
        """CREATE FUNCTION deepnull_private.guard_live_admission_epoch() RETURNS trigger
          LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $guard$
        DECLARE
          db_source public.sources%ROWTYPE;
          old_epoch deepnull_private.market_live_admission_epochs%ROWTYPE;
          pinned_mapping public.source_symbols%ROWTYPE;
        BEGIN
          IF public.dn_fixture_db() THEN
            RAISE EXCEPTION 'Authentic live epoch requires the non-fixture database' USING ERRCODE='42501';
          END IF;

          IF current_setting('transaction_isolation')<>'read committed' THEN
            RAISE EXCEPTION 'Live epoch requires READ COMMITTED for current rights' USING ERRCODE='25000';
          END IF;

          -- Lock source first for both epoch transitions and receipt insertions.
          SELECT * INTO db_source FROM public.sources WHERE source_id=NEW.source_id FOR UPDATE;
          IF NOT FOUND OR db_source.origin_kind<>'AUTHENTIC' THEN
            RAISE EXCEPTION 'Authentic source required for live epoch' USING ERRCODE='42501';
          END IF;
          SELECT * INTO old_epoch FROM deepnull_private.market_live_admission_epochs
            WHERE (source_id,stream_key)=(NEW.source_id,NEW.stream_key)
            ORDER BY generation DESC LIMIT 1;
          IF NEW.generation IS DISTINCT FROM coalesce(old_epoch.generation,0)+1 THEN
            RAISE EXCEPTION 'Live admission generation must advance exactly once' USING ERRCODE='23514';
          END IF;

          IF NEW.state='REVOKED' THEN
            IF old_epoch.state IS DISTINCT FROM 'APPROVED' OR
               (NEW.source_config_sha256,NEW.rights_evidence_sha256,NEW.mapping_id,NEW.max_event_age_seconds)
               IS DISTINCT FROM
               (old_epoch.source_config_sha256,old_epoch.rights_evidence_sha256,old_epoch.mapping_id,
                old_epoch.max_event_age_seconds) THEN
              RAISE EXCEPTION 'Revocation must bind the active live admission' USING ERRCODE='23514';
            END IF;
          ELSIF NEW.state='APPROVED' THEN
            IF old_epoch.state IS NOT DISTINCT FROM 'APPROVED' OR NOT db_source.enabled
              OR db_source.rights_status<>'APPROVED'
              OR db_source.config_version IS DISTINCT FROM NEW.source_config_sha256
              OR NOT coalesce(db_source.terms_url ~ '^https://[^/?#[:space:]]+',false) THEN
              RAISE EXCEPTION 'Live epoch needs current authenticated source rights and configuration'
                USING ERRCODE='42501';
            END IF;
            SELECT m.* INTO pinned_mapping
              FROM public.source_symbols AS m JOIN public.assets AS a ON a.asset_id=m.asset_id
              WHERE m.id=NEW.mapping_id AND m.source_id=NEW.source_id AND a.active
                AND (a.asset_id,a.unit,m.provider_unit) IN (
                  ('GOLD_18K_IRR_PER_GRAM','IRR_PER_GRAM','IRR_PER_GRAM'),
                  ('GOLD_18K_IRR_PER_GRAM','IRR_PER_GRAM','TMN_PER_GRAM'),
                  ('USD_IRR_FREE','IRR_PER_USD','IRR_PER_USD'), ('USD_IRR_FREE','IRR_PER_USD','TMN_PER_USD'),
                  ('XAUUSD_USD_PER_TROY_OZ','USD_PER_TROY_OZ','USD_PER_TROY_OZ'),
                  ('USDT_IRR','IRR_PER_USDT','IRR_PER_USDT'), ('USDT_IRR','IRR_PER_USDT','TMN_PER_USDT'))
              FOR SHARE OF m,a;
            IF NOT FOUND THEN
              RAISE EXCEPTION 'Live epoch needs a current canonical source mapping' USING ERRCODE='23514';
            END IF;
          END IF;
          -- The exact mapping and active asset are locked before stamping and
          -- comparing the same DB instant against the half-open mapping interval.
          NEW.recorded_at := clock_timestamp();
          IF NEW.state='APPROVED' AND (NEW.recorded_at<pinned_mapping.valid_from
            OR (pinned_mapping.valid_until IS NOT NULL AND NEW.recorded_at>=pinned_mapping.valid_until)) THEN
            RAISE EXCEPTION 'Live epoch mapping was not valid at DB record time' USING ERRCODE='23514';
          END IF;
          RETURN NEW;
        END
        $guard$""",
        """CREATE FUNCTION deepnull_private.revoke_live_admissions_on_source_change() RETURNS trigger
          LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $guard$
        BEGIN
          IF public.dn_fixture_db() THEN
            RETURN NULL;
          END IF;
          -- Even if no epoch is visible in an older snapshot, another transaction
          -- could already have pinned the unchanged source row before this UPDATE.
          IF current_setting('transaction_isolation')<>'read committed' THEN
            RAISE EXCEPTION 'Live-relevant source mutation requires READ COMMITTED' USING ERRCODE='25000';
          END IF;

          -- A disable/re-enable or configuration rollback cannot renew the old epoch.
          INSERT INTO deepnull_private.market_live_admission_epochs
            (source_id,stream_key,generation,state,source_config_sha256,rights_evidence_sha256,
             mapping_id,max_event_age_seconds)
          SELECT e.source_id,e.stream_key,e.generation+1,'REVOKED',e.source_config_sha256,
            e.rights_evidence_sha256,e.mapping_id,e.max_event_age_seconds
          FROM (
            SELECT DISTINCT ON (stream_key) *
            FROM deepnull_private.market_live_admission_epochs
            WHERE source_id=NEW.source_id
            ORDER BY stream_key,generation DESC
          ) AS e WHERE e.state='APPROVED' ORDER BY e.stream_key;
          RETURN NULL;
        END
        $guard$""",
        """CREATE FUNCTION deepnull_private.guard_pinned_live_mapping() RETURNS trigger
          LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $guard$
        BEGIN
          IF public.dn_fixture_db() OR
            (NEW.id,NEW.source_id,NEW.asset_id,NEW.provider_symbol,NEW.provider_unit,
             NEW.mapping_version,NEW.valid_from,NEW.valid_until)
            IS NOT DISTINCT FROM
            (OLD.id,OLD.source_id,OLD.asset_id,OLD.provider_symbol,OLD.provider_unit,
             OLD.mapping_version,OLD.valid_from,OLD.valid_until) THEN
            RETURN NEW;
          END IF;
          -- A mapping share lock pins a version without updating its tuple.
          -- A transaction with an old MVCC snapshot must not miss the new pin.
          IF current_setting('transaction_isolation')<>'read committed' THEN
            RAISE EXCEPTION 'Live-relevant mapping mutation requires READ COMMITTED' USING ERRCODE='25000';
          END IF;
          IF EXISTS (SELECT FROM deepnull_private.market_live_admission_epochs WHERE mapping_id=OLD.id)
            AND ((NEW.id,NEW.source_id,NEW.asset_id,NEW.provider_symbol,NEW.provider_unit,
                  NEW.mapping_version,NEW.valid_from)
                IS DISTINCT FROM
                 (OLD.id,OLD.source_id,OLD.asset_id,OLD.provider_symbol,OLD.provider_unit,
                  OLD.mapping_version,OLD.valid_from)
              OR (NEW.valid_until IS DISTINCT FROM OLD.valid_until AND
                (OLD.valid_until IS NOT NULL OR NEW.valid_until IS NULL OR NEW.valid_until<=clock_timestamp()
                  OR EXISTS (
                    SELECT FROM (
                      SELECT DISTINCT ON (source_id,stream_key) mapping_id,state
                      FROM deepnull_private.market_live_admission_epochs
                      ORDER BY source_id,stream_key,generation DESC
                    ) AS latest WHERE latest.mapping_id=OLD.id AND latest.state='APPROVED')))) THEN
            RAISE EXCEPTION 'A pinned live source mapping cannot be rewritten' USING ERRCODE='55000';
          END IF;
          RETURN NEW;
        END
        $guard$""",
        """CREATE FUNCTION deepnull_private.guard_live_quote_receipt() RETURNS trigger
          LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $guard$
        DECLARE
          db_source public.sources%ROWTYPE;
          live_epoch deepnull_private.market_live_admission_epochs%ROWTYPE;
          pinned_mapping public.source_symbols%ROWTYPE;
        BEGIN
          IF public.dn_fixture_db() THEN
            RAISE EXCEPTION 'Authentic live receipt requires the non-fixture database' USING ERRCODE='42501';
          END IF;
          -- Lock protects against new epochs, but an older RR snapshot can still
          -- hide a manual epoch-only revocation. Read current SPI snapshots at RC.
          IF current_setting('transaction_isolation')<>'read committed' THEN
            RAISE EXCEPTION 'Live receipt requires READ COMMITTED for current rights' USING ERRCODE='25000';
          END IF;
          SELECT * INTO db_source FROM public.sources WHERE source_id=NEW.source_id FOR SHARE;
          IF NOT FOUND OR db_source.origin_kind<>'AUTHENTIC' OR NOT db_source.enabled
            OR db_source.rights_status<>'APPROVED'
            OR NOT coalesce(db_source.terms_url ~ '^https://[^/?#[:space:]]+',false) THEN
            RAISE EXCEPTION 'Live receipt needs a lawful protected source' USING ERRCODE='42501';
          END IF;
          SELECT * INTO live_epoch FROM deepnull_private.market_live_admission_epochs
            WHERE (source_id,stream_key)=(NEW.source_id,NEW.stream_key)
            ORDER BY generation DESC LIMIT 1;
          IF live_epoch.state IS DISTINCT FROM 'APPROVED'
            OR live_epoch.generation IS DISTINCT FROM NEW.admission_generation
            OR db_source.config_version IS DISTINCT FROM live_epoch.source_config_sha256 THEN
            RAISE EXCEPTION 'Live receipt requires the current approved epoch' USING ERRCODE='42501';
          END IF;
          IF NOT coalesce(isfinite(NEW.event_at) AND isfinite(NEW.request_started_at)
                AND isfinite(NEW.received_at) AND isfinite(NEW.parsed_at),false) THEN
            RAISE EXCEPTION 'Live receipt needs finite timestamps' USING ERRCODE='23514';
          END IF;
          IF NEW.request_started_at<live_epoch.recorded_at OR
              NEW.received_at-NEW.event_at>make_interval(secs=>live_epoch.max_event_age_seconds) THEN
            RAISE EXCEPTION 'Live receipt is stale or predates the admission' USING ERRCODE='23514';
          END IF;
          SELECT m.* INTO pinned_mapping
            FROM public.source_symbols AS m JOIN public.assets AS a ON a.asset_id=m.asset_id
            WHERE m.id=live_epoch.mapping_id AND m.source_id=NEW.source_id
              AND m.asset_id=NEW.asset_id AND m.provider_unit=NEW.raw_unit
              AND a.active AND a.unit=NEW.price_unit
            FOR SHARE OF m,a;
          IF NOT FOUND THEN
            RAISE EXCEPTION 'Live receipt does not match the pinned asset, unit and active mapping'
              USING ERRCODE='23514';
          END IF;
          -- Locking can outlast valid_until without changing the mapping tuple.
          -- Compare its half-open interval to the exact clock stamped on the fact.
          NEW.recorded_at := clock_timestamp();
          IF NEW.event_at<pinned_mapping.valid_from OR NEW.recorded_at<pinned_mapping.valid_from
            OR (pinned_mapping.valid_until IS NOT NULL
              AND (NEW.event_at>=pinned_mapping.valid_until OR NEW.recorded_at>=pinned_mapping.valid_until)) THEN
            RAISE EXCEPTION 'Live receipt mapping was not valid at DB record time' USING ERRCODE='23514';
          END IF;
          RETURN NEW;
        END
        $guard$""",
        """CREATE TRIGGER validate_live_admission_epoch BEFORE INSERT
          ON deepnull_private.market_live_admission_epochs FOR EACH ROW
          EXECUTE FUNCTION deepnull_private.guard_live_admission_epoch()""",
        """CREATE TRIGGER validate_live_quote_receipt BEFORE INSERT
          ON deepnull_private.market_live_receipts FOR EACH ROW
          EXECUTE FUNCTION deepnull_private.guard_live_quote_receipt()""",
        """CREATE TRIGGER invalidate_live_admissions_on_source_change AFTER UPDATE
          ON public.sources FOR EACH ROW
          WHEN ((OLD.group_id,OLD.config_version,OLD.enabled,OLD.rights_status,OLD.terms_url,OLD.origin_kind)
               IS DISTINCT FROM
                (NEW.group_id,NEW.config_version,NEW.enabled,NEW.rights_status,NEW.terms_url,NEW.origin_kind))
          EXECUTE FUNCTION deepnull_private.revoke_live_admissions_on_source_change()""",
        """CREATE TRIGGER protect_pinned_live_mapping BEFORE UPDATE
          ON public.source_symbols FOR EACH ROW
          EXECUTE FUNCTION deepnull_private.guard_pinned_live_mapping()""",
    ):
        op.execute(statement)
    for table in _TABLES:
        op.execute(f"""CREATE TRIGGER immutable_live_evidence BEFORE UPDATE OR DELETE OR TRUNCATE
          ON {table} FOR EACH STATEMENT EXECUTE FUNCTION public.dn_immutable()""")
    for kind, names in (("TABLE", _TABLES), ("FUNCTION", _FUNCTIONS)):
        for name in names:
            op.execute(f"REVOKE ALL ON {kind} {name} FROM PUBLIC")
            op.execute(f"""DO $$ BEGIN
              IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname='deepnull_worker') THEN
                REVOKE ALL ON {kind} {name} FROM deepnull_worker;
              END IF;
              IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname='deepnull_api') THEN
                REVOKE ALL ON {kind} {name} FROM deepnull_api;
              END IF;
            END $$""")


def downgrade() -> None:
    op.execute("""DO $$ BEGIN IF NOT public.dn_fixture_db() THEN
        RAISE EXCEPTION 'Downgrade restricted to disposable fixture/test databases';
        END IF; END $$""")
    op.execute("DROP TRIGGER protect_pinned_live_mapping ON public.source_symbols")
    op.execute("DROP TRIGGER invalidate_live_admissions_on_source_change ON public.sources")
    for table in reversed(_TABLES):
        op.execute(f"DROP TABLE {table}")
    for function in reversed(_FUNCTIONS):
        op.execute(f"DROP FUNCTION {function}")
