"""Offline RSS 2.0 and Atom parser. This module never fetches or admits a source."""

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from email.utils import parsedate_to_datetime
from enum import StrEnum
from hashlib import sha256
from html.parser import HTMLParser
from typing import Final, NoReturn
from urllib.parse import urlsplit
from xml.etree.ElementTree import Element, TreeBuilder
from xml.parsers import expat

from deepnull.clock import as_utc

MAX_FEED_BYTES: Final = 512 * 1024
MAX_ITEMS: Final = 128
MAX_TITLE_BYTES: Final = 2 * 1024
_MAX_NODES: Final = 4096
_MAX_DEPTH: Final = 32
_MAX_LINK: Final = 2048
_MAX_ID: Final = 512
_MAX_DATE: Final = 80
_MAX_HOSTS: Final = 16
_ATOM = "{http://www.w3.org/2005/Atom}"
_XHTML = "{http://www.w3.org/1999/xhtml}"
_XINCLUDE = "{http://www.w3.org/2001/XInclude}"
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_RSS_DATE = re.compile(
    r"(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun), )?[0-9]{1,2} "
    r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) [0-9]{4} "
    r"[0-9]{2}:[0-9]{2}(?::[0-9]{2})? (?:GMT|UTC|[+-](?:[01][0-9]|2[0-3])[0-5][0-9])",
    re.ASCII | re.IGNORECASE,
)
_ATOM_DATE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
    re.ASCII,
)
_HIDDEN = frozenset(
    {
        "head",
        "script",
        "style",
        "template",
        "iframe",
        "object",
        "svg",
        "math",
        "xmp",
        "noembed",
        "noframes",
        "textarea",
        "noscript",
    }
)
_ENCODED_CONTROL = re.compile(r"%(?:[01][0-9a-f]|7f|5c)", re.IGNORECASE)


class FeedFormat(StrEnum):
    RSS = "RSS"
    ATOM = "ATOM"


class FeedErrorCode(StrEnum):
    SOURCE_NOT_APPROVED = "SOURCE_NOT_APPROVED"
    INVALID_TIME = "INVALID_TIME"
    SIZE_LIMIT = "SIZE_LIMIT"
    UNSAFE_XML = "UNSAFE_XML"
    INVALID_XML = "INVALID_XML"
    FORMAT_MISMATCH = "FORMAT_MISMATCH"
    INVALID_ITEM = "INVALID_ITEM"
    INVALID_LINK = "INVALID_LINK"


class FeedError(ValueError):
    """Fixed diagnostics; never interpolate an XML exception, title, URL or secret."""

    def __init__(self, code: FeedErrorCode) -> None:
        self.code = code
        super().__init__(code.value)


def _looks_like_dns(value: str) -> bool:
    labels = value.split(".")
    return (
        0 < len(value) <= 253
        and len(labels) >= 2
        and any(ch in "abcdefghijklmnopqrstuvwxyz" for ch in labels[-1])
        and all(_DNS_LABEL.fullmatch(label) is not None for label in labels)
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class FeedSource:
    """Trusted, static registry input; XML metadata cannot supply or override it."""

    source_id: str
    publisher_group: str
    format: FeedFormat
    article_hosts: frozenset[str]
    approved: bool = False

    def __post_init__(self) -> None:
        if (
            not all(
                isinstance(value, str) and _ID.fullmatch(value)
                for value in (self.source_id, self.publisher_group)
            )
            or not isinstance(self.format, FeedFormat)
            or not isinstance(self.article_hosts, frozenset)
            or not 1 <= len(self.article_hosts) <= _MAX_HOSTS
            or not all(isinstance(h, str) and _looks_like_dns(h) for h in self.article_hosts)
            or type(self.approved) is not bool
        ):
            raise FeedError(FeedErrorCode.SOURCE_NOT_APPROVED)


@dataclass(frozen=True, slots=True, kw_only=True)
class FeedArticle:
    source_id: str
    publisher_group: str
    article_id: str
    published_at: datetime | None
    first_seen_at: datetime
    available_at: datetime
    original_url: str = field(repr=False)
    title: str = field(repr=False)


def _deny_xml(*_args: object) -> NoReturn:
    raise FeedError(FeedErrorCode.UNSAFE_XML)


def _xml_decl(version: str, encoding: str | None, _standalone: int) -> None:
    if version != "1.0" or (encoding is not None and encoding.lower() != "utf-8"):
        _deny_xml()


def _qname(tag: str) -> str:
    return "{" + tag if "}" in tag else tag


def _parse_xml(payload: bytes) -> Element:
    if not isinstance(payload, bytes):
        raise FeedError(FeedErrorCode.INVALID_XML)
    if not 0 < len(payload) <= MAX_FEED_BYTES:
        raise FeedError(FeedErrorCode.SIZE_LIMIT)
    try:
        # Fixed, strict decoder: no UTF-16/32, compressed objects or other codepages.
        text = payload.decode("utf-8-sig", "strict")
    except UnicodeError:
        raise FeedError(FeedErrorCode.INVALID_XML) from None

    parser = expat.ParserCreate(namespace_separator="}")
    parser.XmlDeclHandler = _xml_decl
    parser.StartDoctypeDeclHandler = _deny_xml
    parser.EntityDeclHandler = _deny_xml
    parser.ExternalEntityRefHandler = _deny_xml
    parser.ProcessingInstructionHandler = _deny_xml
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    builder = TreeBuilder()
    nodes = depth = 0

    def begin(tag: str, attrs: dict[str, str]) -> None:
        nonlocal nodes, depth
        nodes += 1
        depth += 1
        if (
            nodes > _MAX_NODES
            or depth > _MAX_DEPTH
            or len(tag) > _MAX_LINK
            or len(attrs) > 24
            or any(len(name) > 256 or len(value) > _MAX_LINK for name, value in attrs.items())
        ):
            raise FeedError(FeedErrorCode.SIZE_LIMIT)
        full_tag = _qname(tag)
        if full_tag.startswith(_XINCLUDE):
            _deny_xml()
        builder.start(full_tag, {_qname(name): value for name, value in attrs.items()})

    def end(tag: str) -> None:
        nonlocal depth
        builder.end(_qname(tag))
        depth -= 1

    parser.StartElementHandler = begin
    parser.EndElementHandler = end
    parser.CharacterDataHandler = builder.data
    try:
        parser.Parse(text, True)
        return builder.close()
    except (expat.ExpatError, ValueError, AssertionError) as error:
        if isinstance(error, FeedError):
            raise
        raise FeedError(FeedErrorCode.INVALID_XML) from None


def _single(node: Element, name: str, *, required: bool = False) -> Element | None:
    matches = node.findall(name)
    if len(matches) > 1 or (required and not matches):
        raise FeedError(FeedErrorCode.INVALID_ITEM)
    return matches[0] if matches else None


def _bounded(value: str, limit: int) -> str:
    if len(value.encode("utf-8")) > limit:
        raise FeedError(FeedErrorCode.SIZE_LIMIT)
    return value.strip()


def _text(node: Element | None, limit: int) -> str | None:
    if node is None:
        return None
    if len(node):
        raise FeedError(FeedErrorCode.INVALID_ITEM)
    text = _bounded(node.text or "", limit)
    if not text:
        raise FeedError(FeedErrorCode.INVALID_ITEM)
    return text


def _article_url(value: str | None, source: FeedSource) -> str:
    if not value:
        raise FeedError(FeedErrorCode.INVALID_LINK)
    original = _bounded(value, _MAX_LINK)
    if (
        original != value
        or _ENCODED_CONTROL.search(original)
        or any(
            c in "\\<>\"'" or c.isspace() or unicodedata.category(c).startswith("C")
            for c in original
        )
    ):
        raise FeedError(FeedErrorCode.INVALID_LINK)
    try:
        link = urlsplit(original)
        if (
            link.scheme != "https"
            or link.hostname not in source.article_hosts
            or link.username is not None
            or link.password is not None
            or link.port not in (443, None)
            or link.netloc.lower() not in {link.hostname, f"{link.hostname}:443"}
        ):
            raise FeedError(FeedErrorCode.INVALID_LINK)
    except ValueError:
        raise FeedError(FeedErrorCode.INVALID_LINK) from None
    # Link only. Do not fetch, resolve, replace query ids, or follow redirects here.
    return original


def _utc(value: datetime) -> datetime:
    try:
        return as_utc(value)
    except (TypeError, ValueError, OverflowError):
        raise FeedError(FeedErrorCode.INVALID_TIME) from None


def _publication(node: Element | None, format_: FeedFormat) -> datetime | None:
    text = _text(node, _MAX_DATE)
    if text is None:
        return None
    try:
        if format_ is FeedFormat.ATOM:
            if not _ATOM_DATE.fullmatch(text) or text.endswith("-00:00"):
                raise ValueError
            result = datetime.fromisoformat(text)
        else:
            if not _RSS_DATE.fullmatch(text) or text.endswith("-0000"):
                raise ValueError
            result = parsedate_to_datetime(text)
    except (ValueError, OverflowError):
        raise FeedError(FeedErrorCode.INVALID_TIME) from None
    return _utc(result)


class _VisibleText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _HIDDEN:
            self.hidden.append(tag)
            if len(self.hidden) > _MAX_DEPTH:
                raise FeedError(FeedErrorCode.SIZE_LIMIT)
        elif not self.hidden:
            self.parts.append(" ")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if not self.hidden and tag not in _HIDDEN:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
        else:
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)


def _xhtml_text(node: Element, pieces: list[str]) -> None:
    if not node.tag.startswith(_XHTML) or node.tag.removeprefix(_XHTML).lower() in _HIDDEN:
        return
    if node.text:
        pieces.append(node.text)
    for child in node:
        _xhtml_text(child, pieces)
        if child.tail:
            pieces.append(child.tail)


def _title(node: Element, format_: FeedFormat) -> str:
    atom_type = node.get("type", "text")
    if format_ is FeedFormat.ATOM and atom_type == "xhtml":
        div = _single(node, _XHTML + "div", required=True)
        if div is None or len(node) != 1 or (node.text or "").strip() or (div.tail or "").strip():
            raise FeedError(FeedErrorCode.INVALID_ITEM)
        pieces: list[str] = []
        _xhtml_text(div, pieces)
        visible = " ".join(pieces)
    else:
        text = _text(node, MAX_TITLE_BYTES)
        if text is None or (format_ is FeedFormat.ATOM and atom_type not in {"text", "html"}):
            raise FeedError(FeedErrorCode.INVALID_ITEM)
        visible = text
        if (format_ is FeedFormat.RSS and "<" in text) or atom_type == "html":
            stripper = _VisibleText()
            try:
                stripper.feed(text)
                stripper.close()
            except (ValueError, AssertionError) as error:
                if isinstance(error, FeedError):
                    raise
                raise FeedError(FeedErrorCode.INVALID_ITEM) from None
            visible = "".join(stripper.parts)

    safe = "".join(
        " " if ch.isspace() or ch in "<>" else ch
        for ch in visible
        if ch in {"\u200c", "\u200d"}
        or ch.isspace()
        or not unicodedata.category(ch).startswith("C")
    )
    result = _bounded(" ".join(safe.split()), MAX_TITLE_BYTES)
    if not result:
        raise FeedError(FeedErrorCode.INVALID_ITEM)
    return result


def _atom_entry(node: Element, source: FeedSource) -> tuple[str, str, str, datetime | None]:
    candidates = [
        link.get("href")
        for link in node.findall(_ATOM + "link")
        if link.get("rel", "alternate") == "alternate"
        and link.get("type", "text/html") in {"text/html", "application/xhtml+xml"}
    ]
    if len(candidates) != 1:
        raise FeedError(FeedErrorCode.INVALID_LINK)
    original = _article_url(candidates[0], source)
    article_id = _text(_single(node, _ATOM + "id", required=True), _MAX_ID)
    title = _single(node, _ATOM + "title", required=True)
    if article_id is None or title is None:
        raise FeedError(FeedErrorCode.INVALID_ITEM)
    # Atom updated is not publication time; never use it as a fallback.
    return (
        article_id,
        original,
        _title(title, source.format),
        _publication(_single(node, _ATOM + "published"), source.format),
    )


def _rss_item(node: Element, source: FeedSource) -> tuple[str, str, str, datetime | None]:
    guid = _single(node, "guid")
    article_id = _text(guid, _MAX_ID)
    link = _text(_single(node, "link"), _MAX_LINK)
    if link is None and guid is not None and guid.get("isPermaLink", "true") == "true":
        link = article_id
    original = _article_url(link, source)
    title = _single(node, "title", required=True)
    if title is None:
        raise FeedError(FeedErrorCode.INVALID_ITEM)
    return (
        article_id or original,
        original,
        _title(title, source.format),
        _publication(_single(node, "pubDate"), source.format),
    )


def parse_feed(
    payload: bytes,
    source: FeedSource,
    *,
    first_seen_at: datetime,
    available_at: datetime,
) -> tuple[FeedArticle, ...]:
    """Parse an approved prefetched UTF-8 feed atomically, delivering headlines only.

    Caller supplies the actual receipt and availability cutoffs; neither is inferred
    from publication dates. No article link is opened. Reject the entire snapshot if
    structure/provenance is ambiguous, because partial data could advance a cursor.
    """
    if not isinstance(source, FeedSource) or not source.approved:
        raise FeedError(FeedErrorCode.SOURCE_NOT_APPROVED)
    seen, available = _utc(first_seen_at), _utc(available_at)
    if available < seen:
        raise FeedError(FeedErrorCode.INVALID_TIME)
    root = _parse_xml(payload)
    if source.format is FeedFormat.RSS and (root.tag, root.get("version")) == ("rss", "2.0"):
        channels = root.findall("channel")
        if len(channels) != 1:
            raise FeedError(FeedErrorCode.FORMAT_MISMATCH)
        nodes = channels[0].findall("item")
        decode = _rss_item
    elif source.format is FeedFormat.ATOM and root.tag == _ATOM + "feed":
        nodes = root.findall(_ATOM + "entry")
        decode = _atom_entry
    else:
        raise FeedError(FeedErrorCode.FORMAT_MISMATCH)
    if len(nodes) > MAX_ITEMS:
        raise FeedError(FeedErrorCode.SIZE_LIMIT)
    articles = []
    identities: set[str] = set()
    for node in nodes:
        provider_id, link, title, published = decode(node, source)
        if published is not None and published > available:
            raise FeedError(FeedErrorCode.INVALID_TIME)
        digest = sha256(f"{source.source_id}\x00{provider_id}".encode()).hexdigest()
        if digest in identities:
            raise FeedError(FeedErrorCode.INVALID_ITEM)
        identities.add(digest)
        articles.append(
            FeedArticle(
                source_id=source.source_id,
                publisher_group=source.publisher_group,
                article_id=f"feed:{digest}",
                original_url=link,
                title=title,
                published_at=published,
                first_seen_at=seen,
                available_at=available,
            )
        )
    return tuple(articles)
