"""Offline GDELT DOC 2.0 ArtList JSON parser. Never fetches or admits a source.

A selected search result is not coverage evidence or a historical release-time
archive. No result from this module establishes that a publisher permits use.
"""

import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from hashlib import sha256
from typing import Final, NoReturn
from urllib.parse import unquote_to_bytes, urlsplit

from deepnull.clock import as_utc
from deepnull.domain.observations import DataOrigin
from deepnull.news.feed import _looks_like_dns
from deepnull.news.normalize import (
    Language,
    NewsInput,
    NormalizationError,
    NormalizedNews,
    TextFormat,
    normalize_news,
)

MAX_DOC_BYTES: Final = 512 * 1024
MAX_DOC_RECORDS: Final = 250
ATTRIBUTION: Final = "GDELT Project, DOC 2.0 ArtList"
_REQUIRED = frozenset({"url", "title", "seendate", "domain", "language"})
_FIELDS = _REQUIRED | {"url_mobile", "socialimage", "sourcecountry"}
_STAMP = re.compile(r"[0-9]{8}T[0-9]{6}Z")
_SHA = re.compile(r"[a-f0-9]{64}")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_KEY = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,31}")
_QUERY_ID = re.compile(r"[A-Za-z0-9._~-]{1,128}")
_PREFIX = re.compile(r"/(?:[A-Za-z0-9_~-]+/)*")
_PATH = re.compile(r"/(?:[A-Za-z0-9._~!$&()*+,;=:@/-]|%[0-9A-Fa-f]{2})+")
_NONPUBLIC = frozenset({"localhost", "local", "internal", "invalid", "test", "example", "onion"})
_LANGUAGES = {"english": Language.EN, "persian": Language.FA}


class GdeltCode(StrEnum):
    SOURCE_NOT_APPROVED = "SOURCE_NOT_APPROVED"
    INVALID_CAPTURE = "INVALID_CAPTURE"
    INVALID_TIME = "INVALID_TIME"
    SIZE_LIMIT = "SIZE_LIMIT"
    INVALID_JSON = "INVALID_JSON"
    UNSUPPORTED_SCHEMA = "UNSUPPORTED_SCHEMA"
    INVALID_TITLE = "INVALID_TITLE"
    CONFLICTING_ARTICLE = "CONFLICTING_ARTICLE"


class GdeltArchiveError(ValueError):
    """Fixed safe diagnostic; never serialize a source exception or submitted text."""

    def __init__(self, code: GdeltCode) -> None:
        self.code = code
        super().__init__(code.value)


class ResultLimit(StrEnum):
    EMPTY_UNVERIFIED = "EMPTY_UNVERIFIED"
    SELECTED_UNVERIFIED = "SELECTED_UNVERIFIED"
    CAP_REACHED_UNVERIFIED = "CAP_REACHED_UNVERIFIED"


def _digest(value: object) -> bool:
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


@dataclass(frozen=True, slots=True, kw_only=True)
class GdeltPublisher:
    """Trusted metadata rights for an exact publisher host and literal path scope."""

    host: str
    path_prefix: str
    publisher_group: str
    query_id_keys: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if (
            not isinstance(self.host, str)
            or not _looks_like_dns(self.host)
            or not re.fullmatch(r"[a-z]{2,63}", self.host.rpartition(".")[2])
            or not isinstance(self.path_prefix, str)
            or len(self.path_prefix) > 160
            or not _PREFIX.fullmatch(self.path_prefix)
            or not isinstance(self.publisher_group, str)
            or not _ID.fullmatch(self.publisher_group)
            or not isinstance(self.query_id_keys, frozenset)
            or len(self.query_id_keys) > 8
            or not all(isinstance(k, str) and _KEY.fullmatch(k) for k in self.query_id_keys)
        ):
            raise GdeltArchiveError(GdeltCode.SOURCE_NOT_APPROVED)


@dataclass(frozen=True, slots=True, kw_only=True)
class GdeltDocSource:
    """Registry assertion only, not a rights grant, transport, or trust decision."""

    origin: DataOrigin
    registry_sha256: str
    publishers: tuple[GdeltPublisher, ...]
    metadata_permitted: bool = False

    def __post_init__(self) -> None:
        fixture = self.origin is DataOrigin.FIXTURE
        if (
            not isinstance(self.origin, DataOrigin)
            or not _digest(self.registry_sha256)
            or not isinstance(self.publishers, tuple)
            or not 1 <= len(self.publishers) <= 64
            or any(
                not isinstance(p, GdeltPublisher)
                or p.publisher_group.startswith("fixture:") != fixture
                or (not fixture and p.host.rpartition(".")[2] in _NONPUBLIC)
                for p in self.publishers
            )
            or len({p.host for p in self.publishers}) != len(self.publishers)
            or type(self.metadata_permitted) is not bool
        ):
            raise GdeltArchiveError(GdeltCode.SOURCE_NOT_APPROVED)

    @property
    def source_id(self) -> str:
        return "fixture:gdelt-doc" if self.origin is DataOrigin.FIXTURE else "gdelt-doc"


@dataclass(frozen=True, slots=True, kw_only=True)
class GdeltArticle:
    metadata: NormalizedNews
    provider_discovered_at: datetime
    original_url: str = field(repr=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class GdeltDocArchive:
    source_id: str
    origin: DataOrigin
    query_sha256: str
    registry_sha256: str
    payload_sha256: str
    received_at: datetime
    available_at: datetime
    requested_limit: int
    returned_count: int
    excluded_link_count: int
    result_limit: ResultLimit
    articles: tuple[GdeltArticle, ...]


def _invalid_json(*_args: object) -> NoReturn:
    raise GdeltArchiveError(GdeltCode.INVALID_JSON)


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out: dict[str, object] = {}
    for key, value in pairs:
        if key in out:
            _invalid_json()
        out[key] = value
    return out


def _check_json_depth(payload: bytes) -> None:
    # ArtList has exactly three container levels. Check the cap before the
    # stdlib decoder (its recursion limit can be changed by the host).
    depth = 0
    quoted = escaped = False
    for char in payload:
        if quoted:
            if escaped:
                escaped = False
            elif char == 92:  # backslash
                escaped = True
            elif char == 34:  # quote
                quoted = False
        elif char == 34:
            quoted = True
        elif char in (91, 123):  # '[' and '{'
            depth += 1
            if depth > 3:
                raise GdeltArchiveError(GdeltCode.SIZE_LIMIT)
        elif char in (93, 125):  # ']' and '}'
            depth -= 1
            if depth < 0:
                _invalid_json()


def _article_list(payload: bytes, limit: int) -> list[object]:
    if not isinstance(payload, bytes) or not 0 < len(payload) <= MAX_DOC_BYTES:
        raise GdeltArchiveError(GdeltCode.SIZE_LIMIT)
    _check_json_depth(payload)
    try:
        value: object = json.loads(
            payload.decode("utf-8", "strict"),
            object_pairs_hook=_unique,
            parse_int=_invalid_json,
            parse_float=_invalid_json,
            parse_constant=_invalid_json,
        )
    except (ValueError, RecursionError):
        raise GdeltArchiveError(GdeltCode.INVALID_JSON) from None
    if not isinstance(value, dict) or set(value) != {"articles"}:
        raise GdeltArchiveError(GdeltCode.UNSUPPORTED_SCHEMA)
    rows = value["articles"]
    if not isinstance(rows, list):
        raise GdeltArchiveError(GdeltCode.UNSUPPORTED_SCHEMA)
    if len(rows) > limit:
        raise GdeltArchiveError(GdeltCode.SIZE_LIMIT)
    return rows


def _field(value: object) -> str:
    if not isinstance(value, str):
        raise GdeltArchiveError(GdeltCode.UNSUPPORTED_SCHEMA)
    try:
        if len(value.encode("utf-8")) > 2048:
            raise GdeltArchiveError(GdeltCode.SIZE_LIMIT)
    except UnicodeError:
        raise GdeltArchiveError(GdeltCode.UNSUPPORTED_SCHEMA) from None
    return value


def _discovery(value: str, received_at: datetime) -> datetime:
    if not _STAMP.fullmatch(value):
        raise GdeltArchiveError(GdeltCode.INVALID_TIME)
    try:
        stamp = datetime.fromisoformat(value).astimezone(UTC)
    except ValueError:
        raise GdeltArchiveError(GdeltCode.INVALID_TIME) from None
    if stamp > received_at:
        raise GdeltArchiveError(GdeltCode.INVALID_TIME)
    return stamp


def _query_allowed(query: str, keys: frozenset[str]) -> bool:
    seen: set[str] = set()
    for pair in query.split("&"):
        key, sep, val = pair.partition("=")
        if not sep or key not in keys or key in seen or not _QUERY_ID.fullmatch(val):
            return False
        seen.add(key)
    return True


def _publisher(url: str, domain: str, policies: dict[str, GdeltPublisher]) -> GdeltPublisher | None:
    if (
        not url.startswith("https://")
        or len(url) > 1024
        or not url.isascii()
        or "#" in url
        or any(ord(c) < 33 or ord(c) == 127 for c in url)
    ):
        return None
    try:
        parsed = urlsplit(url)
        # Exact raw netloc check excludes credentials, ports and aliases.
        scope = policies.get(parsed.netloc)
        if (
            scope is None
            or domain not in {scope.host, scope.host.removeprefix("www.")}
            or not _PATH.fullmatch(parsed.path)
            or not parsed.path.startswith(scope.path_prefix)
            or ("?" in url and not _query_allowed(parsed.query, scope.query_id_keys))
        ):
            return None
        path = unquote_to_bytes(parsed.path).decode("utf-8", "strict")
    except ValueError:
        return None
    if (
        "//" in path
        or any(segment in {".", ".."} for segment in path.split("/"))
        or any(
            c in "\\%?#<>\"'" or c.isspace() or unicodedata.category(c).startswith("C")
            for c in path
        )
        or len(path.split("/")) != len(parsed.path.split("/"))
    ):
        return None
    return scope


def parse_gdelt_doc(
    payload: bytes,
    source: GdeltDocSource,
    *,
    received_at: datetime,
    available_at: datetime,
    query_sha256: str,
    requested_limit: int,
) -> GdeltDocArchive:
    """Parse bounded supplied ArtList bytes, keeping actual receipt/ready times.

    The caller supplies recorded receipt and readiness, never historical guesses.
    Out-of-scope links are not retained, and any returned set is unverified
    coverage. No conversion to a feature-coverage certificate is provided.
    """
    if not isinstance(source, GdeltDocSource) or not source.metadata_permitted:
        raise GdeltArchiveError(GdeltCode.SOURCE_NOT_APPROVED)
    if (
        not _digest(query_sha256)
        or type(requested_limit) is not int
        or not (1 <= requested_limit <= MAX_DOC_RECORDS)
    ):
        raise GdeltArchiveError(GdeltCode.INVALID_CAPTURE)
    try:
        receipt, ready = as_utc(received_at), as_utc(available_at)
    except (ValueError, OverflowError):
        raise GdeltArchiveError(GdeltCode.INVALID_TIME) from None
    if ready < receipt:
        raise GdeltArchiveError(GdeltCode.INVALID_TIME)
    raw = _article_list(payload, requested_limit)
    policies = {p.host: p for p in source.publishers}
    accepted: dict[str, GdeltArticle] = {}
    excluded = 0
    for row in raw:
        if not isinstance(row, dict) or not _REQUIRED <= row.keys() <= _FIELDS:
            raise GdeltArchiveError(GdeltCode.UNSUPPORTED_SCHEMA)
        values = {k: _field(v) for k, v in row.items()}
        discover = _discovery(values["seendate"], receipt)
        url = values["url"]
        publisher = _publisher(url, values["domain"], policies)
        if publisher is None:
            excluded += 1
            continue
        article_id = "gdelt:" + sha256(f"{source.source_id}\x00{url}".encode("ascii")).hexdigest()
        try:
            metadata = normalize_news(
                NewsInput(
                    source_id=source.source_id,
                    publisher_group=publisher.publisher_group,
                    article_id=article_id,
                    first_seen_at=receipt,
                    available_at=ready,
                    # No publisher publication timestamp exists in this contract.
                    title=values["title"],
                    title_format=TextFormat.HTML,
                    language=_LANGUAGES.get(values["language"].lower(), Language.UNKNOWN),
                )
            )
        except NormalizationError:
            raise GdeltArchiveError(GdeltCode.INVALID_TITLE) from None
        if len(metadata.title) > 400:
            raise GdeltArchiveError(GdeltCode.INVALID_TITLE)
        article = GdeltArticle(metadata=metadata, provider_discovered_at=discover, original_url=url)
        if url in accepted and accepted[url] != article:
            raise GdeltArchiveError(GdeltCode.CONFLICTING_ARTICLE)
        accepted[url] = article
    if not raw:
        result_limit = ResultLimit.EMPTY_UNVERIFIED
    elif len(raw) == requested_limit:
        result_limit = ResultLimit.CAP_REACHED_UNVERIFIED
    else:
        result_limit = ResultLimit.SELECTED_UNVERIFIED
    return GdeltDocArchive(
        source_id=source.source_id,
        origin=source.origin,
        query_sha256=query_sha256,
        registry_sha256=source.registry_sha256,
        payload_sha256=sha256(payload).hexdigest(),
        received_at=receipt,
        available_at=ready,
        requested_limit=requested_limit,
        returned_count=len(raw),
        excluded_link_count=excluded,
        result_limit=result_limit,
        articles=tuple(accepted.values()),
    )
