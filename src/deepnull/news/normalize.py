"""Bounded bilingual normalization; publisher text is data, never instructions."""

import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from hashlib import sha256
from html.parser import HTMLParser
from typing import Final

from deepnull.clock import as_utc

MAX_TITLE_BYTES: Final = 2 * 1024
MAX_BODY_BYTES: Final = 48 * 1024
_MAX_HIDDEN_TAGS: Final = 64
_OPAQUE_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}")
_FOLD = str.maketrans(
    {
        "ي": "ی",
        "ى": "ی",
        "ك": "ک",
        "ۀ": "ه",
        "ة": "ه",
        "أ": "ا",
        "إ": "ا",
        "ٱ": "ا",
        "ـ": "",
        "\u200c": " ",
        **dict(zip("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789", strict=True)),
    }
)
_ARABIC_MARKS = re.compile("[\u0610-\u061a\u064b-\u065f\u0670\u06d6-\u06ed]")
_HIDDEN = frozenset({"head", "script", "style", "template", "iframe", "object", "svg", "math"})
_BLOCK = frozenset(
    {
        "article",
        "aside",
        "br",
        "blockquote",
        "dd",
        "div",
        "dl",
        "dt",
        "figcaption",
        "footer",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "ol",
        "p",
        "section",
        "table",
        "td",
        "th",
        "tr",
        "ul",
    }
)


class TextFormat(StrEnum):
    PLAIN = "PLAIN"
    HTML = "HTML"


class Language(StrEnum):
    FA = "fa"
    EN = "en"
    UNKNOWN = "unknown"


class NormalizationCode(StrEnum):
    INVALID_TEXT = "INVALID_TEXT"
    SIZE_LIMIT = "SIZE_LIMIT"
    INVALID_HTML = "INVALID_HTML"
    INVALID_PROVENANCE = "INVALID_PROVENANCE"
    INVALID_TIME = "INVALID_TIME"
    BODY_NOT_PERMITTED = "BODY_NOT_PERMITTED"
    EMPTY_TITLE = "EMPTY_TITLE"


class NormalizationError(ValueError):
    """Fixed safe diagnostic; never serialize a source exception or submitted text."""

    def __init__(self, code: NormalizationCode) -> None:
        self.code = code
        super().__init__(code.value)


@dataclass(frozen=True, slots=True, kw_only=True)
class NewsInput:
    source_id: str
    publisher_group: str
    article_id: str
    first_seen_at: datetime
    available_at: datetime
    title: str = field(repr=False)
    published_at: datetime | None = None
    language: Language = Language.UNKNOWN
    body: str | None = field(default=None, repr=False)
    title_format: TextFormat = TextFormat.PLAIN
    body_format: TextFormat = TextFormat.PLAIN
    body_permitted: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class NormalizedNews:
    source_id: str
    publisher_group: str
    article_id: str
    first_seen_at: datetime
    available_at: datetime
    published_at: datetime | None
    language: Language
    content_sha256: str
    title: str = field(repr=False)
    body: str | None = field(repr=False)


class _VisibleText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _HIDDEN:
            self.hidden.append(tag)
            if len(self.hidden) > _MAX_HIDDEN_TAGS:
                raise NormalizationError(NormalizationCode.INVALID_HTML)
        elif not self.hidden and tag in _BLOCK:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
        elif tag in _BLOCK:
            self.parts.append(" ")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if not self.hidden and tag in _BLOCK:
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)


def normalize_text(
    raw: str, *, format_: TextFormat = TextFormat.PLAIN, max_bytes: int = MAX_BODY_BYTES
) -> str:
    """Return bounded literal visible text, without markup or attributes."""
    if not isinstance(raw, str) or not isinstance(format_, TextFormat):
        raise NormalizationError(NormalizationCode.INVALID_TEXT)
    if type(max_bytes) is not int or not 1 <= max_bytes <= MAX_BODY_BYTES or len(raw) > max_bytes:
        raise NormalizationError(NormalizationCode.SIZE_LIMIT)
    try:
        if len(raw.encode("utf-8")) > max_bytes:
            raise NormalizationError(NormalizationCode.SIZE_LIMIT)
    except UnicodeError:
        raise NormalizationError(NormalizationCode.INVALID_TEXT) from None

    text = raw
    if format_ is TextFormat.HTML:
        parser = _VisibleText()
        try:
            parser.feed(raw)
            parser.close()
        except NormalizationError:
            raise
        except (ValueError, AssertionError, RecursionError):
            raise NormalizationError(NormalizationCode.INVALID_HTML) from None
        text = "".join(parser.parts)
    # Remove invisible format controls before Unicode normalization. Otherwise
    # a bidi marker between a letter and combining mark can alter the digest.
    visible = "".join(
        ch
        for ch in text
        if ch == "\u200c" or ch.isspace() or not unicodedata.category(ch).startswith("C")
    )
    normalized = _ARABIC_MARKS.sub("", unicodedata.normalize("NFKC", visible).translate(_FOLD))
    # Preserve real token separators (including Persian half-space); never
    # emit literal angle delimiters, including those from entity decoding.
    normalized = "".join(" " if ch in "<>" else ch for ch in normalized)
    result = unicodedata.normalize("NFC", " ".join(normalized.split()))
    if len(result.encode("utf-8")) > max_bytes:
        raise NormalizationError(NormalizationCode.SIZE_LIMIT)
    return result


def normalize_news(article: NewsInput) -> NormalizedNews:
    """Keep distinct event, first-seen and availability times; never backdate."""
    if (
        not all(
            isinstance(value, str) and len(value) <= 128 and _OPAQUE_ID.fullmatch(value)
            for value in (article.source_id, article.publisher_group, article.article_id)
        )
        or not isinstance(article.language, Language)
        or type(article.body_permitted) is not bool
    ):
        raise NormalizationError(NormalizationCode.INVALID_PROVENANCE)
    try:
        first_seen = as_utc(article.first_seen_at)
        available = as_utc(article.available_at)
        published = as_utc(article.published_at) if article.published_at is not None else None
    except (ValueError, OverflowError):
        raise NormalizationError(NormalizationCode.INVALID_TIME) from None
    if available < first_seen or (published is not None and published > available):
        raise NormalizationError(NormalizationCode.INVALID_TIME)
    title = normalize_text(article.title, format_=article.title_format, max_bytes=MAX_TITLE_BYTES)
    if not title:
        raise NormalizationError(NormalizationCode.EMPTY_TITLE)
    body = None
    if article.body is not None:
        if not article.body_permitted:
            raise NormalizationError(NormalizationCode.BODY_NOT_PERMITTED)
        body = normalize_text(article.body, format_=article.body_format) or None
    # Same visible words from different publisher records share an exact
    # duplicate fingerprint. This is not a near-duplicate cluster or corroboration.
    lowered = (title.casefold(), body.casefold() if body is not None else None)
    canonical = json.dumps(lowered, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return NormalizedNews(
        source_id=article.source_id,
        publisher_group=article.publisher_group,
        article_id=article.article_id,
        first_seen_at=first_seen,
        available_at=available,
        published_at=published,
        language=article.language,
        content_sha256=sha256(canonical).hexdigest(),
        title=title,
        body=body,
    )
