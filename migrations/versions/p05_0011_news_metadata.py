"""Private, append-only news metadata. Authentic ingestion remains closed."""

from alembic import op

revision = "p05_0011"
down_revision = "p02_0010"
branch_labels = None
depends_on = None

_TABLES = (
    "deepnull_private.news_fixture_sources",
    "deepnull_private.news_clusters",
    "deepnull_private.news_articles",
    "deepnull_private.news_cluster_memberships",
)
_FUNCTIONS = (
    "deepnull_private.require_fixture_news()",
    "deepnull_private.lock_fixture_news_source(text)",
    "deepnull_private.guard_news_fixture_source()",
    "deepnull_private.guard_news_cluster()",
    "deepnull_private.guard_news_article()",
    "deepnull_private.guard_news_membership()",
)


def upgrade() -> None:
    for stmt in (
        """CREATE TABLE deepnull_private.news_fixture_sources (
          source_id text PRIMARY KEY REFERENCES public.sources(source_id),
          publisher_group text NOT NULL REFERENCES public.source_groups(group_id),
          config_version text NOT NULL CHECK(octet_length(config_version) BETWEEN 1 AND 128),
          fixture_manifest_sha256 text NOT NULL CHECK(fixture_manifest_sha256 ~ '^[0-9a-f]{64}$'),
          recorded_at timestamptz NOT NULL CHECK(isfinite(recorded_at)),
          CHECK(public.dn_fixture_db() AND left(source_id,8)='fixture:' AND left(publisher_group,8)='fixture:')
        )""",
        """CREATE TABLE deepnull_private.news_clusters (
          cluster_id uuid PRIMARY KEY CHECK(cluster_id<>'00000000-0000-0000-0000-000000000000'),
          origin_kind text NOT NULL CHECK(origin_kind='FIXTURE' AND public.dn_fixture_db()),
          dedup_version text NOT NULL CHECK(dedup_version COLLATE "C" ~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$'),
          cluster_key_sha256 text NOT NULL CHECK(cluster_key_sha256 ~ '^[0-9a-f]{64}$'),
          first_seen_at timestamptz NOT NULL CHECK(isfinite(first_seen_at)),
          UNIQUE(origin_kind,dedup_version,cluster_key_sha256)
        )""",
        """CREATE TABLE deepnull_private.news_articles (
          source_id text NOT NULL REFERENCES deepnull_private.news_fixture_sources(source_id),
          article_key_sha256 text NOT NULL CHECK(article_key_sha256 ~ '^[0-9a-f]{64}$'),
          revision integer NOT NULL CHECK(revision>0),
          origin_kind text NOT NULL CHECK(origin_kind='FIXTURE' AND public.dn_fixture_db()),
          publisher_group text NOT NULL REFERENCES public.source_groups(group_id),
          rights_scope text NOT NULL CHECK(rights_scope='FIXTURE_METADATA_ONLY'),
          content_sha256 text NOT NULL CHECK(content_sha256 ~ '^[0-9a-f]{64}$'),
          canonical_url_sha256 text NOT NULL CHECK(canonical_url_sha256 ~ '^[0-9a-f]{64}$'),
          language text NOT NULL CHECK(language IN ('fa','en','unknown')),
          state text NOT NULL CHECK(state IN ('AVAILABLE','WITHDRAWN')),
          published_at timestamptz CHECK(published_at IS NULL OR isfinite(published_at)),
          first_seen_at timestamptz NOT NULL CHECK(isfinite(first_seen_at)),
          available_at timestamptz NOT NULL CHECK(isfinite(available_at)),
          PRIMARY KEY(source_id,article_key_sha256,revision),
          CHECK(first_seen_at<=available_at AND (published_at IS NULL OR published_at<=available_at))
        )""",
        """CREATE INDEX ix_news_articles_known
          ON deepnull_private.news_articles(source_id,article_key_sha256,available_at DESC,revision DESC)""",
        """CREATE TABLE deepnull_private.news_cluster_memberships (
          source_id text NOT NULL,
          article_key_sha256 text NOT NULL,
          article_revision integer NOT NULL,
          revision integer NOT NULL CHECK(revision>0),
          origin_kind text NOT NULL CHECK(origin_kind='FIXTURE' AND public.dn_fixture_db()),
          cluster_id uuid REFERENCES deepnull_private.news_clusters(cluster_id),
          available_at timestamptz NOT NULL CHECK(isfinite(available_at)),
          PRIMARY KEY(source_id,article_key_sha256,article_revision,revision),
          FOREIGN KEY(source_id,article_key_sha256,article_revision)
            REFERENCES deepnull_private.news_articles(source_id,article_key_sha256,revision),
          CHECK(cluster_id IS NOT NULL OR revision>1)
        )""",
        """CREATE INDEX ix_news_memberships_known ON deepnull_private.news_cluster_memberships
          (source_id,article_key_sha256,article_revision,available_at DESC,revision DESC)""",
        """CREATE INDEX ix_news_memberships_cluster
          ON deepnull_private.news_cluster_memberships(cluster_id)""",
        """CREATE FUNCTION deepnull_private.require_fixture_news() RETURNS void
          LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $guard$
        BEGIN
          -- Market registration and a hash are not verified signed NEWS rights.
          -- A future migration must introduce independent source verification.
          IF NOT public.dn_fixture_db() THEN
            RAISE EXCEPTION 'Authentic news metadata requires a verified signed source contract'
              USING ERRCODE='42501';
          END IF;
          IF current_setting('transaction_isolation')<>'read committed' THEN
            RAISE EXCEPTION 'News metadata writes require READ COMMITTED' USING ERRCODE='25000';
          END IF;
        END
        $guard$""",
        """CREATE FUNCTION deepnull_private.lock_fixture_news_source(p_source_id text)
          RETURNS TABLE(approved_group text,approved_recorded_at timestamptz) LANGUAGE plpgsql
          SET search_path = pg_catalog, pg_temp AS $guard$
        DECLARE
          db_source public.sources%ROWTYPE;
          rights deepnull_private.news_fixture_sources%ROWTYPE;
        BEGIN
          PERFORM deepnull_private.require_fixture_news();
          -- Serializes revision allocation/assignment and conflicts with a source
          -- disable, config edit or publisher-group change through commit.
          SELECT * INTO db_source FROM public.sources WHERE source_id=p_source_id FOR UPDATE;
          IF NOT FOUND OR db_source.origin_kind<>'FIXTURE' OR db_source.rights_status<>'FIXTURE'
            OR NOT db_source.enabled THEN
            RAISE EXCEPTION 'An enabled fixture news source is required' USING ERRCODE='42501';
          END IF;
          SELECT * INTO rights FROM deepnull_private.news_fixture_sources WHERE source_id=p_source_id;
          IF NOT FOUND OR (rights.publisher_group,rights.config_version)
            IS DISTINCT FROM (db_source.group_id,db_source.config_version) THEN
            RAISE EXCEPTION 'Explicit fixture news metadata scope is required' USING ERRCODE='42501';
          END IF;
          RETURN QUERY SELECT rights.publisher_group,rights.recorded_at;
        END
        $guard$""",
        """CREATE FUNCTION deepnull_private.guard_news_fixture_source() RETURNS trigger
          LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $guard$
        BEGIN
          PERFORM deepnull_private.require_fixture_news();
          PERFORM FROM public.sources AS s WHERE s.source_id=NEW.source_id AND s.origin_kind='FIXTURE'
            AND s.rights_status='FIXTURE' AND s.enabled AND s.group_id=NEW.publisher_group
            AND s.config_version=NEW.config_version FOR UPDATE;
          IF NOT FOUND THEN
            RAISE EXCEPTION 'Fixture metadata scope must match the protected source and configuration'
              USING ERRCODE='42501';
          END IF;
          NEW.recorded_at := clock_timestamp();
          RETURN NEW;
        END
        $guard$""",
        """CREATE FUNCTION deepnull_private.guard_news_cluster() RETURNS trigger
          LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $guard$
        BEGIN
          PERFORM deepnull_private.require_fixture_news();
          NEW.first_seen_at := clock_timestamp();
          RETURN NEW;
        END
        $guard$""",
        """CREATE FUNCTION deepnull_private.guard_news_article() RETURNS trigger
          LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $guard$
        DECLARE
          approved_group text;
          approved_at timestamptz;
          previous deepnull_private.news_articles%ROWTYPE;
        BEGIN
          SELECT n.approved_group,n.approved_recorded_at INTO approved_group,approved_at
            FROM deepnull_private.lock_fixture_news_source(NEW.source_id) n;
          IF NEW.publisher_group IS DISTINCT FROM approved_group THEN
            RAISE EXCEPTION 'Article publisher group does not match fixture source' USING ERRCODE='42501';
          END IF;
          SELECT * INTO previous FROM deepnull_private.news_articles
            WHERE (source_id,article_key_sha256)=(NEW.source_id,NEW.article_key_sha256)
            ORDER BY revision DESC LIMIT 1;
          NEW.available_at := clock_timestamp();
          IF NEW.available_at<approved_at
            OR NEW.revision::bigint IS DISTINCT FROM coalesce(previous.revision::bigint,0)+1
            OR (previous.revision IS NOT NULL AND NEW.available_at<=previous.available_at) THEN
            RAISE EXCEPTION 'Article revisions must advance in causal order' USING ERRCODE='23514';
          END IF;
          IF NEW.state='WITHDRAWN' AND (previous.state IS DISTINCT FROM 'AVAILABLE'
            OR (NEW.content_sha256,NEW.canonical_url_sha256,NEW.published_at,NEW.language)
               IS DISTINCT FROM
               (previous.content_sha256,previous.canonical_url_sha256,previous.published_at,previous.language)) THEN
            RAISE EXCEPTION 'Article withdrawal must preserve the previous available revision'
              USING ERRCODE='23514';
          END IF;
          NEW.first_seen_at := coalesce(previous.first_seen_at,NEW.available_at);
          RETURN NEW;
        END
        $guard$""",
        """CREATE FUNCTION deepnull_private.guard_news_membership() RETURNS trigger
          LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $guard$
        DECLARE
          latest_article deepnull_private.news_articles%ROWTYPE;
          previous deepnull_private.news_cluster_memberships%ROWTYPE;
          cluster deepnull_private.news_clusters%ROWTYPE;
        BEGIN
          PERFORM deepnull_private.lock_fixture_news_source(NEW.source_id);
          SELECT * INTO latest_article FROM deepnull_private.news_articles
            WHERE (source_id,article_key_sha256)=(NEW.source_id,NEW.article_key_sha256)
            ORDER BY revision DESC LIMIT 1;
          IF latest_article.state IS DISTINCT FROM 'AVAILABLE'
            OR latest_article.revision IS DISTINCT FROM NEW.article_revision
            OR latest_article.origin_kind IS DISTINCT FROM NEW.origin_kind THEN
            RAISE EXCEPTION 'Cluster membership requires the exact current available article revision'
              USING ERRCODE='23514';
          END IF;
          SELECT * INTO previous FROM deepnull_private.news_cluster_memberships
            WHERE (source_id,article_key_sha256,article_revision)=
              (NEW.source_id,NEW.article_key_sha256,NEW.article_revision)
            ORDER BY revision DESC LIMIT 1;
          IF NEW.cluster_id IS NOT NULL THEN
            SELECT * INTO cluster FROM deepnull_private.news_clusters WHERE cluster_id=NEW.cluster_id;
            IF NOT FOUND OR cluster.origin_kind IS DISTINCT FROM NEW.origin_kind THEN
              RAISE EXCEPTION 'Cluster membership requires an existing same-cohort cluster'
                USING ERRCODE='23514';
            END IF;
          END IF;
          NEW.available_at := clock_timestamp();
          IF NEW.revision::bigint IS DISTINCT FROM coalesce(previous.revision::bigint,0)+1
            OR (previous.revision IS NOT NULL AND NEW.available_at<=previous.available_at)
            OR NEW.available_at<latest_article.available_at
            OR (NEW.cluster_id IS NOT NULL AND NEW.available_at<cluster.first_seen_at)
            OR NEW.cluster_id IS NOT DISTINCT FROM previous.cluster_id THEN
            RAISE EXCEPTION 'Cluster membership revisions must change in causal order' USING ERRCODE='23514';
          END IF;
          RETURN NEW;
        END
        $guard$""",
        """CREATE TRIGGER validate_news_fixture_source BEFORE INSERT
          ON deepnull_private.news_fixture_sources FOR EACH ROW
          EXECUTE FUNCTION deepnull_private.guard_news_fixture_source()""",
        """CREATE TRIGGER validate_news_cluster BEFORE INSERT
          ON deepnull_private.news_clusters FOR EACH ROW EXECUTE FUNCTION deepnull_private.guard_news_cluster()""",
        """CREATE TRIGGER validate_news_article BEFORE INSERT
          ON deepnull_private.news_articles FOR EACH ROW EXECUTE FUNCTION deepnull_private.guard_news_article()""",
        """CREATE TRIGGER validate_news_membership BEFORE INSERT
          ON deepnull_private.news_cluster_memberships FOR EACH ROW
          EXECUTE FUNCTION deepnull_private.guard_news_membership()""",
    ):
        op.execute(stmt)
    for table in _TABLES:
        op.execute(f"""CREATE TRIGGER immutable_news_metadata BEFORE UPDATE OR DELETE OR TRUNCATE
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
    for table in reversed(_TABLES):
        op.execute(f"DROP TABLE {table}")
    for function in reversed(_FUNCTIONS):
        op.execute(f"DROP FUNCTION {function}")
