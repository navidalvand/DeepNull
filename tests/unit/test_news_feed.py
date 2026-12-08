"""Private offline fixtures only. Reserved domains are never resolved or requested."""

import socket
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from typing import cast
from xml.sax.saxutils import escape

import pytest
from hypothesis import given
from hypothesis import strategies as st

from deepnull.news.feed import (
    MAX_FEED_BYTES,
    MAX_ITEMS,
    MAX_TITLE_BYTES,
    FeedArticle,
    FeedError,
    FeedErrorCode,
    FeedFormat,
    FeedSource,
    parse_feed,
)

_SOURCE = FeedSource(
    source_id="fixture:rss",
    publisher_group="fixture:publisher",
    format=FeedFormat.RSS,
    article_hosts=frozenset({"news.example"}),
    approved=True,
)
_ATOM = replace(_SOURCE, format=FeedFormat.ATOM, source_id="fixture:atom")
_SEEN = datetime(2026, 12, 8, 12, tzinfo=UTC)
_AVAILABLE = _SEEN + timedelta(seconds=3)
_URL = "https://news.example/story?id=141&keep=true"


def _rss(items: str) -> bytes:
    return f'<rss version="2.0"><channel>{items}</channel></rss>'.encode()


def _rss_item(
    *,
    title: str = "Gold and FX",
    url: str = _URL,
    guid: str = '<guid isPermaLink="false">provider-101</guid>',
    date: str = "Tue, 08 Dec 2026 15:29:00 +0330",
) -> str:
    stamp = f"<pubDate>{escape(date)}</pubDate>" if date else ""
    return f"<item><title>{title}</title><link>{escape(url)}</link>{guid}{stamp}</item>"


def _atom(items: str) -> bytes:
    return f'<feed xmlns="http://www.w3.org/2005/Atom">{items}</feed>'.encode()


def _atom_item(
    *,
    title: str = "<title>Domestic gold</title>",
    date: str = "",
    link: str = '<link href="https://news.example/story?id=4"/>',
) -> str:
    stamp = f"<published>{escape(date)}</published>" if date else ""
    return (
        f"<entry><id>urn:uuid:fixture-atom</id>{title}"
        f"{link}{stamp}<updated>2026-12-07T10:52:01Z</updated></entry>"
    )


def _parse(payload: bytes, source: FeedSource = _SOURCE) -> tuple[FeedArticle, ...]:
    return parse_feed(payload, source, first_seen_at=_SEEN, available_at=_AVAILABLE)


def _error(payload: bytes, code: FeedErrorCode, source: FeedSource = _SOURCE) -> None:
    with pytest.raises(FeedError) as error:
        _parse(payload, source)
    assert error.value.code is code
    assert str(error.value) == code.value


def test_rss_contract_preserves_verified_source_and_original_link_without_body() -> None:
    item = _rss_item(title="سیاست طلا &amp; ارز").replace(
        "</item>",
        "<source>UNTRUSTED CLAIM</source><description>NOT RETAINED</description></item>",
    )
    (result,) = _parse(b"\xef\xbb\xbf" + b'<?xml version="1.0" encoding="UTF-8"?>' + _rss(item))
    assert result.title == "سیاست طلا & ارز"
    assert result.original_url == _URL
    assert result.source_id == _SOURCE.source_id
    assert result.publisher_group == _SOURCE.publisher_group
    assert result.published_at == _SEEN - timedelta(minutes=1)
    assert result.first_seen_at == _SEEN
    assert result.available_at == _AVAILABLE
    assert result.article_id[:5] == "feed:"
    assert not hasattr(result, "body")
    assert result.title not in repr(result)
    assert result.original_url not in repr(result)
    (republished,) = _parse(_rss(_rss_item(title="Corrected headline", url=_URL + "2")))
    assert republished.article_id == result.article_id
    assert (
        _parse(_rss(item), replace(_SOURCE, source_id="fixture:other"))[0].article_id
        != result.article_id
    )


def test_contract_never_uses_network_resolution_or_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(*_args: object, **_kwargs: object) -> None:
        pytest.fail("the offline feed parser attempted network access")

    monkeypatch.setattr(socket, "getaddrinfo", unavailable)
    monkeypatch.setattr(socket, "socket", unavailable)
    assert _parse(_rss(_rss_item()))[0].original_url == _URL
    _error(
        b'<!DOCTYPE rss SYSTEM "https://example.invalid/fixture.dtd">' + _rss(""),
        FeedErrorCode.UNSAFE_XML,
    )


def test_rss_guid_permalink_and_alternate_ids_are_not_assumed() -> None:
    (result,) = _parse(
        _rss("<item><title>Fixture</title><guid>https://news.example/a</guid></item>")
    )
    assert result.original_url == "https://news.example/a"
    with pytest.raises(FeedError, match="INVALID_LINK"):
        _parse(
            _rss(
                '<item><title>Fixture</title><guid isPermaLink="false">'
                "https://news.example/a</guid></item>"
            )
        )
    fallback = _parse(_rss(_rss_item(guid="", date="")))[0]
    assert fallback.published_at is None
    assert fallback.original_url == _URL
    assert fallback.article_id != result.article_id


def test_atom_requires_namespaces_and_preserves_no_publication_as_unknown() -> None:
    linked = _atom_item(
        link=(
            '<link rel="self" href="https://news.example/feed"/>'
            '<link rel="alternate" href="https://news.example/story?id=9&amp;q=gold"/>'
        )
    )
    (result,) = _parse(_atom(linked), _ATOM)
    assert result.original_url == "https://news.example/story?id=9&q=gold"
    assert result.published_at is None
    _error(_atom(linked), FeedErrorCode.FORMAT_MISMATCH)
    _error(b"<feed><entry/></feed>", FeedErrorCode.FORMAT_MISMATCH, _ATOM)
    published = _parse(_atom(_atom_item(date="2026-12-08T15:29:00.500+03:30")), _ATOM)[0]
    assert published.published_at == _SEEN - timedelta(seconds=59.5)


def test_normalized_headlines_never_emit_markup_attributes_or_hidden_text() -> None:
    rss_headline = "<![CDATA[<em>Gold</em> <script>NOT-HEADLINE</script> &amp; FX]]>"
    atom_html = (
        '<title type="html">&lt;style&gt;NOT-HEADLINE&lt;/style&gt;Gold &amp;amp; FX</title>'
    )
    atom_xhtml = (
        '<title type="xhtml"><div xmlns="http://www.w3.org/1999/xhtml">'
        '<b title="NOT-HEADLINE">Gold</b><style>NOT-HEADLINE</style> &amp; FX</div></title>'
    )
    for headline in (
        _parse(_rss(_rss_item(title=rss_headline)))[0].title,
        _parse(_atom(_atom_item(title=atom_html)), _ATOM)[0].title,
        _parse(_atom(_atom_item(title=atom_xhtml)), _ATOM)[0].title,
    ):
        assert headline == "Gold & FX"
        assert not any(token in headline for token in ("<", ">", "NOT-HEADLINE"))


def test_renderable_xhtml_requires_exact_supported_root_and_namespace() -> None:
    for headline in (
        '<title type="mathml">Gold</title>',
        '<title type="xhtml"><div>Gold</div></title>',
        '<title type="xhtml"><div xmlns="http://www.w3.org/1999/xhtml">Gold</div>tail</title>',
        '<title type="html">&lt;script&gt;HIDDEN&lt;/script&gt;</title>',
        "<title>\u202e</title>",
        "<title><b>Existing XML child</b></title>",
    ):
        _error(_atom(_atom_item(title=headline)), FeedErrorCode.INVALID_ITEM, _ATOM)


@pytest.mark.parametrize(
    "xml_prefix",
    [
        b"<!DOCTYPE rss>",
        b'<!DOCTYPE rss [<!ENTITY harmless "text">]>',
        b'<!DOCTYPE rss SYSTEM "https://example.invalid/fixture.dtd">',
        b'<?xml-stylesheet type="text/xsl" href="https://example.invalid/fixture.xsl"?>',
        b"<?news-source extra?>",
        b'<?xml version="1.0" encoding="iso-8859-1"?>',
        b'<?xml version="1.1"?>',
    ],
)
def test_xml_features_blocked_by_parser_not_fetched(xml_prefix: bytes) -> None:
    _error(xml_prefix + _rss(_rss_item()), FeedErrorCode.UNSAFE_XML)


def test_markup_like_text_in_comments_does_not_turn_into_xml_directive() -> None:
    (result,) = _parse(b"<!-- benign literal <!DOCTYPE item> -->" + _rss(_rss_item()))
    assert result.title == "Gold and FX"
    included = (
        '<xi:include xmlns:xi="http://www.w3.org/2001/XInclude" '
        'href="https://example.invalid/not-opened"/>'
    )
    _error(_rss(included), FeedErrorCode.UNSAFE_XML)


@pytest.mark.parametrize(
    "body",
    [
        b"\x1f\x8b\xff",
        b"\xff\xfe<\x00r\x00",
        b"<rss>",
        b"<rss><channel>&unknown;</channel></rss>",
        b"<rss><channel><item></channel></rss>",
        b"<rss>\x00</rss>",
        "ر".encode("utf-16"),
    ],
)
def test_non_utf8_compression_and_invalid_xml_fail_without_echo(body: bytes) -> None:
    _error(body, FeedErrorCode.INVALID_XML)


def test_admission_is_outside_xml_and_invalid_registry_metadata_fails() -> None:
    _error(
        _rss(_rss_item()) + b"\xff",
        FeedErrorCode.SOURCE_NOT_APPROVED,
        replace(_SOURCE, approved=False),
    )
    for override in [
        {"source_id": "untrusted url"},
        {"publisher_group": "/etc/invalid"},
        {"article_hosts": frozenset()},
        {"article_hosts": frozenset({"127.0.0.1"})},
        {"article_hosts": frozenset({"*.example"})},
        {"article_hosts": frozenset({"https://news.example"})},
        {"format": "RSS"},
        {"approved": 1},
    ]:
        with pytest.raises(FeedError) as error:
            replace(_SOURCE, **override)
        assert error.value.code is FeedErrorCode.SOURCE_NOT_APPROVED
    with pytest.raises(FeedError, match="SOURCE_NOT_APPROVED"):
        parse_feed(
            _rss(""), cast(FeedSource, object()), first_seen_at=_SEEN, available_at=_AVAILABLE
        )


@pytest.mark.parametrize(
    "link",
    [
        "http://news.example/article",
        "javascript:alert",
        "/pub/article",
        "//news.example/article",
        "https://news.example@else.example/article",
        "https://sample:secret@news.example/article",
        "https://news.example.evil.example/article",
        "https://news.example./article",
        "https://news.example:bad/article",
        "https://news.example:1443/article",
        "https://news.example\\else.example/article",
        "https://news.example/article\u202e",
        "https://news.example/article%0Acontinued",
    ],
)
def test_links_are_exact_allowlisted_https_display_references(link: str) -> None:
    _error(_rss(_rss_item(url=link)), FeedErrorCode.INVALID_LINK)


def test_atom_relative_base_or_multiple_alternates_do_not_get_resolved() -> None:
    for links in (
        '<link xml:base="https://news.example/" href="story"/>',
        '<link href="https://news.example/first"/><link href="https://news.example/second"/>',
        '<link rel="enclosure" href="https://news.example/unopened.mp3"/>',
    ):
        _error(_atom(_atom_item(link=links)), FeedErrorCode.INVALID_LINK, _ATOM)


def test_temporal_cutoffs_utc_overflow_future_publication_and_ambiguous_time() -> None:
    tehran = timezone(timedelta(hours=3.5))
    result = parse_feed(
        _rss(_rss_item()), _SOURCE, first_seen_at=_SEEN.astimezone(tehran), available_at=_AVAILABLE
    )[0]
    assert result.first_seen_at == _SEEN
    assert result.first_seen_at.tzinfo is UTC
    for seen, available in [
        (_SEEN.replace(tzinfo=None), _AVAILABLE),
        (_AVAILABLE, _SEEN),
        (datetime.min.replace(tzinfo=timezone(timedelta(hours=1))), _AVAILABLE),
    ]:
        with pytest.raises(FeedError, match="INVALID_TIME"):
            parse_feed(_rss(""), _SOURCE, first_seen_at=seen, available_at=available)
    for date in (
        "Tue, 08 Dec 2026 12:00:10 GMT",
        "Tue, 08 Dec 2026 11:59:00 -0000",
        "Tue, 08 Dec 2026 11:59:00",
        "Tue, 98 Dec 2026 11:59:00 GMT",
    ):
        _error(_rss(_rss_item(date=date)), FeedErrorCode.INVALID_TIME)
    for atom_date in ("2026-12-08T09:00:00", "2026-12-08T09:00:00-00:00", "2026-12-08T09:99:00Z"):
        _error(_atom(_atom_item(date=atom_date)), FeedErrorCode.INVALID_TIME, _ATOM)


def test_reject_ambiguous_records_and_duplicates_without_a_partial_batch() -> None:
    _error(_rss(_rss_item() + _rss_item()), FeedErrorCode.INVALID_ITEM)
    title = _rss_item().replace("</title>", "</title><title>ambiguous</title>")
    _error(_rss(_rss_item() + title), FeedErrorCode.INVALID_ITEM)
    _error(
        _rss(_rss_item(guid="") + "<item><title>no-provenance</title></item>"),
        FeedErrorCode.INVALID_LINK,
    )
    _error(b'<rss version="2.0"><channel/><channel/></rss>', FeedErrorCode.FORMAT_MISMATCH)
    _error(b'<rss version="0.91"><channel/></rss>', FeedErrorCode.FORMAT_MISMATCH)
    assert _parse(_rss("")) == ()


def test_feed_item_field_and_tree_budgets_are_hard_limits() -> None:
    for data in (
        b"",
        b" " * (MAX_FEED_BYTES + 1),
        _rss(_rss_item() * (MAX_ITEMS + 1)),
        _rss(_rss_item(title="س" * (MAX_TITLE_BYTES // 2 + 1))),
        _rss(_rss_item(title="&lt;object&gt;" * 33)),
        _rss(_rss_item(date="n" * 81)),
        _rss(_rss_item(url=_URL + "a" * 2112)),
        _rss("<a>" * 33 + "</a>" * 33),
        _rss("<empty/>" * 4097),
    ):
        _error(data, FeedErrorCode.SIZE_LIMIT)


@given(st.binary(max_size=200))
def test_arbitrary_prefetched_bytes_only_raise_sanitized_errors(payload: bytes) -> None:
    try:
        assert all(isinstance(item, FeedArticle) for item in _parse(payload))
    except FeedError as error:
        assert str(error) == error.code.value
