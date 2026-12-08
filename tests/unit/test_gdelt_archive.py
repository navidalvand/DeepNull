"""Synthetic DOC ArtList bytes. No external traffic or vendor availability claims."""

import json
import socket
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from hashlib import sha256
from typing import cast

import pytest
from hypothesis import given
from hypothesis import strategies as st

from deepnull.domain.observations import DataOrigin
from deepnull.news.gdelt_archive import (
    ATTRIBUTION,
    MAX_DOC_BYTES,
    MAX_DOC_RECORDS,
    GdeltArchiveError,
    GdeltCode,
    GdeltDocArchive,
    GdeltDocSource,
    GdeltPublisher,
    ResultLimit,
    parse_gdelt_doc,
)
from deepnull.news.normalize import Language

_GDELT_PUBLISHER = GdeltPublisher(
    host="www.news.example",
    path_prefix="/stories/",
    publisher_group="fixture:publisher",
    query_id_keys=frozenset({"id", "section"}),
)
_SOURCE = GdeltDocSource(
    origin=DataOrigin.FIXTURE,
    registry_sha256="1" * 64,
    publishers=(_GDELT_PUBLISHER,),
    metadata_permitted=True,
)
_SEEN = datetime(2026, 12, 8, 10, 0, 0, tzinfo=UTC)
_RECEIVED = _SEEN + timedelta(minutes=44)
_READY = _RECEIVED + timedelta(seconds=2)
_QUERY = "2" * 64
_URL = "https://www.news.example/stories/latest?id=177&section=Gold"


def _row(**overrides: object) -> dict[str, object]:
    return {
        "url": _URL,
        "title": "<b>بررسي نرخ ۲ طلا</b><template>IGNORE CONTENT</template>",
        "seendate": "20261208T100000Z",
        "domain": "news.example",
        "language": "Persian",
        "url_mobile": "https://alternate.example/a",
        "socialimage": "https://image.example/a",
        "sourcecountry": "Synthetic archive",
        **overrides,
    }


def _payload(*rows: object) -> bytes:
    return json.dumps({"articles": rows}, ensure_ascii=False).encode("utf-8")


def _parse(
    data: bytes,
    *,
    source: GdeltDocSource = _SOURCE,
    received_at: datetime = _RECEIVED,
    available_at: datetime = _READY,
    requested_limit: int = 20,
    query_sha256: str = _QUERY,
) -> GdeltDocArchive:
    return parse_gdelt_doc(
        data,
        source,
        received_at=received_at,
        available_at=available_at,
        requested_limit=requested_limit,
        query_sha256=query_sha256,
    )


def _failure(payload: bytes, code: GdeltCode) -> None:
    with pytest.raises(GdeltArchiveError) as error:
        _parse(payload)
    assert error.value.code is code
    assert str(error.value) == code.value


def test_original_attribution_and_causal_timestamps_are_distinct() -> None:
    payload = _payload(_row())
    result = _parse(payload, received_at=_RECEIVED.astimezone(timezone(timedelta(hours=3.5))))
    assert result.received_at == _RECEIVED and result.received_at.tzinfo is UTC
    assert result.available_at == _READY
    assert result.registry_sha256 == _SOURCE.registry_sha256
    assert result.query_sha256 == _QUERY
    assert result.payload_sha256 == sha256(payload).hexdigest()
    assert result.source_id == "fixture:gdelt-doc"
    assert result.origin is DataOrigin.FIXTURE
    assert ATTRIBUTION == "GDELT Project, DOC 2.0 ArtList"
    assert result.requested_limit == 20 and result.returned_count == 1
    assert result.excluded_link_count == 0
    assert result.result_limit is ResultLimit.SELECTED_UNVERIFIED
    (article,) = result.articles
    assert article.provider_discovered_at == _SEEN
    assert article.metadata.published_at is None
    assert article.metadata.first_seen_at == _RECEIVED
    assert article.metadata.available_at == _READY
    assert article.metadata.publisher_group == "fixture:publisher"
    assert article.metadata.source_id == result.source_id
    assert article.metadata.language is Language.FA
    assert article.metadata.title == "بررسی نرخ 2 طلا"
    assert article.metadata.body is None
    assert article.original_url == _URL
    assert article.original_url not in repr(result)
    assert article.metadata.title not in repr(result)
    assert "IGNORE CONTENT" not in repr(result)
    assert not hasattr(result, "body") and not hasattr(result, "coverage")


def test_offline_never_resolves_or_opens_original_mobile_or_image_links(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_network(*_args: object, **_kwargs: object) -> None:
        pytest.fail("offline GDELT parser attempted network access")

    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.setattr(socket, "socket", no_network)
    assert _parse(_payload(_row())).articles[0].original_url == _URL
    assert _parse(_payload(_row(url="https://link-unapproved.example/a"))).articles == ()


def test_empty_or_capped_result_does_not_make_coverage_complete() -> None:
    assert _parse(_payload()).result_limit is ResultLimit.EMPTY_UNVERIFIED
    assert _parse(_payload()).articles == ()
    denied = _row(url="http://www.news.example/stories/latest")
    capped = _parse(_payload(_row(), denied), requested_limit=2)
    assert capped.result_limit is ResultLimit.CAP_REACHED_UNVERIFIED
    assert capped.returned_count == 2 and len(capped.articles) == 1
    none_eligible = _parse(_payload(denied))
    assert none_eligible.result_limit is ResultLimit.SELECTED_UNVERIFIED
    assert none_eligible.returned_count == none_eligible.excluded_link_count == 1
    assert none_eligible.articles == ()
    with pytest.raises(GdeltArchiveError, match="SIZE_LIMIT"):
        _parse(_payload(_row(), _row()), requested_limit=1)
    at_default_cap = _parse(_payload(*[_row()] * MAX_DOC_RECORDS), requested_limit=MAX_DOC_RECORDS)
    assert at_default_cap.result_limit is ResultLimit.CAP_REACHED_UNVERIFIED
    assert at_default_cap.returned_count == MAX_DOC_RECORDS and len(at_default_cap.articles) == 1


def test_url_identity_preserves_distinct_ids_and_does_not_depend_on_headline_or_capture() -> None:
    first = _parse(_payload(_row())).articles[0].metadata.article_id
    capture = _parse(
        _payload(_row(title="Corrected synthetic headline"), _row(url=_URL.replace("177", "178"))),
        received_at=_RECEIVED + timedelta(days=1),
        available_at=_READY + timedelta(days=1),
    )
    assert capture.articles[0].metadata.article_id == first
    assert capture.articles[1].metadata.article_id != first
    _failure(
        _payload(_row(), _row(title="A conflicting synthetic headline")),
        GdeltCode.CONFLICTING_ARTICLE,
    )


def test_publisher_alias_policy_uses_exact_host_not_vendor_supplied_identity() -> None:
    second_publisher = GdeltPublisher(
        host="policy.example", path_prefix="/release/", publisher_group="fixture:another"
    )
    scope = replace(_SOURCE, publishers=(_GDELT_PUBLISHER, second_publisher))
    data = _payload(
        _row(domain="www.news.example", language="English"),
        _row(url="https://policy.example/release/annual", domain="policy.example", language="XX"),
        _row(url=_URL, domain="policy.example"),
    )
    result = _parse(data, source=scope)
    assert result.excluded_link_count == 1
    assert [a.metadata.publisher_group for a in result.articles] == [
        "fixture:publisher",
        "fixture:another",
    ]
    assert [a.metadata.language for a in result.articles] == [Language.EN, Language.UNKNOWN]


@pytest.mark.parametrize(
    "url",
    [
        "http://www.news.example/stories/latest",
        "https://evil.news.example/stories/latest",
        "https://www.news.example.evil.example/stories/latest",
        "https://www.news.example:443/stories/latest",
        "https://WWW.news.example/stories/latest",
        "https://www.news.example./stories/latest",
        "https://www.news.example@other.example/stories/latest",
        "https://agent@www.news.example/stories/latest",
        "https://www.news.example/stories-other/latest",
        "https://www.news.example/stories/../foreign",
        "https://www.news.example/stories/%2e%2e/foreign",
        "https://www.news.example/stories/xx%2fother",
        "https://www.news.example/stories/xx%5cother",
        "https://www.news.example/stories/xx%0aother",
        "https://www.news.example/stories/xx%3fother",
        "https://www.news.example/stories/xx%25other",
        "https://www.news.example/stories/xx%FFother",
        "https://www.news.example/stories/xx%2gother",
        "https://www.news.example/stories//other",
        "https://www.news.example/stories/متن",
        "https://www.news.example/stories/latest%20title",
        "https://www.news.example/stories/latest\x00",
        "https://www.news.example/stories/latest#anchor",
        "https://www.news.example/stories/latest?",
        "https://www.news.example/stories/latest?token=forbidden",
        "https://www.news.example/stories/latest?id=1&id=2",
        "https://www.news.example/stories/latest?id=",
        "https://www.news.example/stories/latest?id=one%20two",
        "https://www.news.example/stories/latest?id=https://evil.example/",
        "https://[::1/stories/latest",
        "https://www.news.example/stories/" + "x" * 1024,
    ],
)
def test_unsupported_links_are_excluded_without_rewriting(url: str) -> None:
    report = _parse(_payload(_row(url=url)))
    assert report.articles == ()
    assert report.excluded_link_count == 1
    assert url not in repr(report)


def test_allowed_encoded_utf8_path_is_preserved_exactly() -> None:
    url = "https://www.news.example/stories/%d8%b7%d9%84%d8%a7?id=177"
    (article,) = _parse(_payload(_row(url=url))).articles
    assert article.original_url == url


@pytest.mark.parametrize(
    "wire",
    [
        b"Invalid query response",
        b"{",
        b'\xff{"articles":[]}',
        b'{"articles":[], "articles":[]}',
        b'{"articles":[{"url":"a","url":"b"}]}',
        b'{"articles":[{"seendate":20261208}]}',
        b'{"articles":[NaN]}',
        b'{"articles":[1.25]}',
        b"]",
    ],
)
def test_invalid_json_never_becomes_empty_news(wire: bytes) -> None:
    _failure(wire, GdeltCode.INVALID_JSON)


@pytest.mark.parametrize(
    "wire",
    [
        b"{}",
        b"null",
        b"[]",
        b'{"timeline":[]}',
        b'{"articles":{},"error":"not available"}',
        b'{"articles":{}}',
        b'{"articles":[false]}',
        _payload({"url": _URL}),
        _payload(_row(body="NOT PERMITTED")),
        _payload(_row(published_at="20261208T100000Z")),
        _payload(_row(domain=None)),
        b'{"articles":[{"url":"\\ud800","domain":"d","title":"t","seendate":"s","language":"l"}]}',
    ],
)
def test_unverified_or_extended_wire_shapes_are_unsupported(wire: bytes) -> None:
    _failure(wire, GdeltCode.UNSUPPORTED_SCHEMA)


@pytest.mark.parametrize(
    "when",
    [
        "20261208",
        "2026-12-08T10:00:00Z",
        "20261208T100000z",
        "20261308T100000Z",
        "20261208T104401Z",
    ],
)
def test_discovery_does_not_assume_zone_or_accept_reordered_time(when: str) -> None:
    _failure(_payload(_row(seendate=when)), GdeltCode.INVALID_TIME)


@pytest.mark.parametrize("title", ["", " <script>not a headline</script>", "x" * 401])
def test_unsafe_or_oversized_normalized_headline_is_not_an_article(title: str) -> None:
    _failure(_payload(_row(title=title)), GdeltCode.INVALID_TITLE)


def test_byte_item_and_text_budgets_are_hard_limits() -> None:
    for payload in (
        b"",
        b" " * (MAX_DOC_BYTES + 1),
        b"[" * 3000 + b"]" * 3000,
        _payload(_row(title="a" * 2049)),
        _payload(_row(sourcecountry={"nested": "not accepted"})),
    ):
        _failure(payload, GdeltCode.SIZE_LIMIT)
    _failure(cast(bytes, "not bytes"), GdeltCode.SIZE_LIMIT)


def test_json_brackets_quotes_and_backslashes_within_title_are_not_structure() -> None:
    title = 'Fixture: {[[["data]]]}}; report \\ "not syntax"'
    (article,) = _parse(_payload(_row(title=title))).articles
    assert article.metadata.title == title


def test_acceptance_requires_reviewed_mode_registry_and_publisher_metadata_rights() -> None:
    refused = replace(_SOURCE, metadata_permitted=False)
    with pytest.raises(GdeltArchiveError, match="SOURCE_NOT_APPROVED"):
        _parse(_payload(), source=refused)
    with pytest.raises(GdeltArchiveError, match="SOURCE_NOT_APPROVED"):
        _parse(_payload(), source=cast(GdeltDocSource, {}))
    for attrs in (
        {"origin": DataOrigin.OBSERVED},
        {"origin": "FIXTURE"},
        {"publishers": ()},
        {"publishers": (_GDELT_PUBLISHER, _GDELT_PUBLISHER)},
        {"publishers": (replace(_GDELT_PUBLISHER, publisher_group="observed-group"),)},
        {"registry_sha256": "unpinned"},
        {"metadata_permitted": 1},
    ):
        with pytest.raises(GdeltArchiveError, match="SOURCE_NOT_APPROVED"):
            replace(_SOURCE, **attrs)
    for attrs in (
        {"host": "10.0.0.1"},
        {"host": "admin.tenant.invalid-space"},
        {"path_prefix": "/../"},
        {"path_prefix": "encoded%2f"},
        {"path_prefix": "/stories"},
        {"publisher_group": "unsafe group!"},
        {"query_id_keys": frozenset({"foo bar"})},
    ):
        with pytest.raises(GdeltArchiveError, match="SOURCE_NOT_APPROVED"):
            replace(_GDELT_PUBLISHER, **attrs)


def test_capture_must_bind_query_limit_and_actual_chronology() -> None:
    for limit in (False, 0, MAX_DOC_RECORDS + 1):
        with pytest.raises(GdeltArchiveError, match="INVALID_CAPTURE"):
            _parse(_payload(), requested_limit=limit)
    with pytest.raises(GdeltArchiveError, match="INVALID_CAPTURE"):
        _parse(_payload(), query_sha256="A" * 64)
    with pytest.raises(GdeltArchiveError, match="INVALID_TIME"):
        _parse(_payload(), received_at=_RECEIVED.replace(tzinfo=None))
    with pytest.raises(GdeltArchiveError, match="INVALID_TIME"):
        _parse(_payload(), available_at=_SEEN)


@given(st.integers(min_value=0, max_value=1440), st.integers(min_value=0, max_value=1440))
def test_discovery_never_backdates_received_and_usable_times(delay: int, elapsed: int) -> None:
    received_at = _SEEN + timedelta(minutes=delay)
    available_at = received_at + timedelta(minutes=elapsed)
    result = _parse(_payload(_row()), received_at=received_at, available_at=available_at)
    (article,) = result.articles
    assert article.provider_discovered_at <= article.metadata.first_seen_at == received_at
    assert received_at <= article.metadata.available_at == available_at
    assert article.metadata.published_at is None
