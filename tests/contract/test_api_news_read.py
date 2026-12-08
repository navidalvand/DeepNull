"""News API tests use in-memory permitted fixtures and never fetch article links."""

from datetime import UTC, datetime, timedelta, timezone
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from deepnull.api.cursor import CursorCodec
from deepnull.api.main import create_app
from deepnull.api.news_read import NewsCard, NewsRead, NewsReadRecord, NewsSemantics
from deepnull.clock import utc_iso
from deepnull.news.normalize import Language
from deepnull.news.rules import EventType, Materiality, Relevance, ReportStatus

READ = "read-test-credential-not-for-deployments"
HEADERS = {"Authorization": f"Bearer {READ}"}
NOW = datetime(2026, 12, 8, 20, 10, tzinfo=UTC)
AT = NOW - timedelta(days=2)
MIN = timedelta(minutes=1)
BASE = "/v1/news"
RANGE = {"from": utc_iso(AT - 10 * MIN), "to": utc_iso(AT + 10 * MIN)}
OFFSET = timezone(timedelta(hours=3, minutes=30))
HOSTS = {"qa-publisher": frozenset({"news.example.org"})}


def _row(
    i: int = 8, *, link: str = "https://news.example.org/archive/a-1", late: bool = False
) -> NewsReadRecord:
    local = AT.astimezone(OFFSET)
    stamp = (AT + 20 * MIN if late else AT + 2 * MIN).astimezone(OFFSET)
    card = NewsCard(
        article_id=UUID(int=i),
        cluster_id=UUID(int=7),
        cluster_available_at=stamp,
        source_id="qa-publisher",
        title="گزارش نمونه",
        original_url=link,
        language=Language.FA,
        published_at=local - 3 * MIN,
        first_seen_at=local - MIN,
        available_at=local,
        annotation_status="AVAILABLE",
        annotation=NewsSemantics(
            available_at=stamp,
            encoder_version="rules-v1",
            category=EventType.GOLD_MARKET,
            relevance=Relevance.RELEVANT,
            materiality=Materiality.MEDIUM,
            report_status=ReportStatus.ALLEGATION,
        ),
    )
    return NewsReadRecord(card=card, data_mode="AUTHENTIC", metadata_permitted=True)


def _client(reader=None, *, source_hosts=HOSTS, fixture=False, ready=True) -> TestClient:
    return TestClient(
        create_app(
            ready=lambda: ready,
            clock=lambda: NOW,
            read_token=READ,
            news_reader=reader,
            news_article_hosts=source_hosts,
            cursor_codec=CursorCodec(key=bytes(range(32))),
            fixture_mode=fixture,
            fixture_reader=tuple if fixture else None,
        )
    )


def test_default_empty_and_private_routes_never_call_news_provider() -> None:
    with _client() as c:
        unauthorized = c.get(BASE)
        response = c.get(BASE, headers=HEADERS)
    assert unauthorized.status_code == 401
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    payload = response.json()
    assert payload["status"] == "NO_PERMITTED_ARTICLES" and payload["items"] == []
    assert payload["next_cursor"] is None and payload["mode"] == "COLLECT_ONLY"


def test_original_permitted_link_preserves_all_causal_clocks_and_plain_metadata() -> None:
    candidate = _row()
    requests: list[NewsRead] = []

    def port(request: NewsRead):
        requests.append(request)
        return (candidate,)

    with _client(port) as c:
        result = c.get(
            BASE,
            params={**RANGE, "category": "GOLD_MARKET", "language": "fa", "limit": 200},
            headers=HEADERS,
        )
    assert result.status_code == 200 and requests[0].maximum_rows == 201
    article = result.json()["items"][0]
    assert (
        article["original_url"] == candidate.card.original_url
        and article["link_status"] == "ORIGINAL"
    )
    assert article["title"] == "گزارش نمونه" and not any(
        k in article for k in ("body", "content", "metadata_permitted")
    )
    assert article["published_at"] == utc_iso(AT - 3 * MIN)
    assert article["first_seen_at"] == utc_iso(AT - MIN)
    assert article["available_at"] == utc_iso(AT)
    assert article["annotation"]["available_at"] == utc_iso(AT + 2 * MIN)
    assert article["annotation"]["report_status"] == "ALLEGATION"
    assert article["cluster_available_at"] == utc_iso(AT + 2 * MIN)


@pytest.mark.parametrize(
    "link",
    [
        "https://news.example.org/page?id=qa-id",
        "https://news.example.org/page?qa_key=unpublished",
        "http://news.example.org/page",
        "https://other.example.org/page",
        "https://news.example.org/page#section",
        "https://news.example.org:443/page",
        "https://news.example.org/archive/%2E%2E/page",
    ],
)
def test_unsupported_links_withheld_without_rewriting_original(link: str) -> None:
    with _client(lambda _: (_row(link=link),)) as c:
        result = c.get(BASE, params=RANGE, headers=HEADERS)
    assert result.status_code == 200
    card = result.json()["items"][0]
    assert card["original_url"] is None and card["link_status"] == "UNSUPPORTED_LINK_POLICY"
    assert link not in result.text and "unpublished" not in result.text


def test_historical_request_never_exposes_later_cluster_semantics_or_failure() -> None:
    late = _row(late=True)
    failed = late.model_copy(
        update={
            "card": late.card.model_copy(
                update={
                    "annotation": None,
                    "annotation_status": "UNAVAILABLE",
                    "annotation_failed_at": AT + 20 * MIN,
                }
            )
        }
    )
    for candidate in (late, failed):
        with _client(lambda _, record=candidate: (record,)) as c:
            response = c.get(BASE, params=RANGE, headers=HEADERS)
        assert response.status_code == 200
        article = response.json()["items"][0]
        assert article["annotation_status"] == "PENDING" and article["annotation"] is None
        assert article["annotation_failed_at"] is None
        assert article["cluster_id"] is article["cluster_available_at"] is None


def test_withheld_wrong_origin_and_unreviewed_host_scope_all_look_empty() -> None:
    candidate = _row()
    denied = candidate.model_copy(update={"metadata_permitted": False})
    wrong_scope = candidate.model_copy(update={"data_mode": "FIXTURE"})
    for rows, policy in (((denied, wrong_scope), HOSTS), ((candidate,), {})):
        with _client(lambda _, records=rows: records, source_hosts=policy) as c:
            p = c.get(BASE, params=RANGE, headers=HEADERS)
        assert p.status_code == 200 and p.json()["status"] == "NO_PERMITTED_ARTICLES"
        assert p.json()["items"] == []


def test_signed_pagination_scope_and_explicit_utc_filter_binding() -> None:
    seen: list[NewsRead] = []

    def reader(query: NewsRead) -> tuple[NewsReadRecord, ...]:
        seen.append(query)
        available = (_row(9), _row(8), _row(6))
        if query.after is not None:
            available = tuple(
                item for item in available if item.card.article_id.int < query.after.entity_id.int
            )
        return available[: query.maximum_rows]

    with _client(reader) as c:
        p = c.get(BASE, params={**RANGE, "limit": 2}, headers=HEADERS).json()
        cursor = p["next_cursor"]
        assert [x["article_id"] for x in p["items"]] == [str(UUID(int=9)), str(UUID(int=8))]
        subsequent = c.get(BASE, params={**RANGE, "limit": 2, "cursor": cursor}, headers=HEADERS)
        assert subsequent.status_code == 200
        assert [x["article_id"] for x in subsequent.json()["items"]] == [str(UUID(int=6))]
        assert (
            c.get(BASE, params={"limit": 2, "cursor": cursor}, headers=HEADERS).status_code == 400
        )
        assert (
            c.get(
                BASE,
                params={**RANGE, "limit": 2, "cursor": cursor, "language": "en"},
                headers=HEADERS,
            ).status_code
            == 400
        )
        assert (
            c.get(
                "/v1/forecasts", params={**RANGE, "limit": 2, "cursor": cursor}, headers=HEADERS
            ).status_code
            == 400
        )
    assert len(seen) == 2 and seen[0].maximum_rows == 3


@pytest.mark.parametrize(
    ("changes", "status"),
    [
        ({"from": "2026-12-01"}, 422),
        ({"from": utc_iso(AT - timedelta(days=91))}, 400),
        ({"to": utc_iso(NOW + MIN)}, 400),
        ({"category": "UNSAFE"}, 422),
        ({"language": "false"}, 422),
        ({"limit": 201}, 422),
    ],
)
def test_bad_filters_fail_before_read(changes: dict[str, object], status: int) -> None:
    with _client(lambda _: pytest.fail("Invalid filter reached port")) as c:
        assert c.get(BASE, params={**RANGE, **changes}, headers=HEADERS).status_code == status


def test_secret_or_broken_record_never_reaches_response() -> None:
    candidate = _row()
    invalid = candidate.model_copy(
        update={"card": candidate.card.model_copy(update={"title": "<qa-secret>"})}
    )
    with _client(lambda _: (invalid,)) as c:
        r = c.get(BASE, params=RANGE, headers=HEADERS)
    assert r.status_code == 503 and "qa-secret" not in r.text
    assert r.json()["error"]["request_id"] == r.headers["X-Request-ID"]


@pytest.mark.parametrize(
    "host", ["127.0.0.1", "qa.local", "A.Example.org", "user@news.example.org"]
)
def test_configured_hosts_are_restricted_to_explicit_canonical_dns_names(host: str) -> None:
    with pytest.raises(ValueError, match="reviewed article-host"):
        create_app(ready=lambda: True, news_article_hosts={"qa-publisher": frozenset({host})})
