"""Private point-in-time news cards, never article bodies or outbound requests."""

import hashlib
import re
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Annotated, Literal, Self
from urllib.parse import unquote_to_bytes, urlsplit
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from deepnull.api.cursor import CursorCodec, PageBoundary, PageScope
from deepnull.api.forecast_history import Identifier, ReadDTO, UTCStamp
from deepnull.api.read_paging import DateQuery, PageGate, ReadRefused, bound_page, dates
from deepnull.api.schemas import DTO, DataMode, Envelope
from deepnull.news.normalize import Language
from deepnull.news.rules import EventType, Materiality, Relevance, ReportStatus

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST = re.compile(rf"(?:{_LABEL}\.)+[a-z]{{2,63}}")
_SPECIAL_SUFFIXES = {"localhost", "local", "internal", "invalid", "test", "example", "onion"}
_SOURCE_ID = re.compile(r"(?:fixture:)?[a-z][a-z0-9-]{0,47}")
_PATH = re.compile(r"/(?:[A-Za-z0-9._~!$&()*+,;=:@/-]|%[0-9A-F]{2})+")
type SourceID = Annotated[str, Field(pattern=r"^(fixture:)?[a-z][a-z0-9-]{0,47}$")]
type ArticleStatus = Literal["AVAILABLE", "PENDING", "UNAVAILABLE"]
type NewsLimit = Annotated[int, Field(ge=1, le=200)]


class NewsQuery(DateQuery):
    category: EventType | None = None
    language: Language | None = None
    cursor: (
        Annotated[
            str,
            Field(
                min_length=1,
                max_length=768,
                description="Repeat from, to, limit and all non-null filters",
            ),
        ]
        | None
    ) = None
    limit: NewsLimit = 50


class NewsFilters(DTO):
    from_at: UTCStamp = Field(alias="from")
    to_at: UTCStamp = Field(alias="to")
    category: EventType | None
    language: Language | None
    limit: NewsLimit


class NewsSemantics(ReadDTO):
    available_at: UTCStamp
    encoder_version: Identifier
    category: EventType
    relevance: Relevance
    materiality: Materiality
    report_status: ReportStatus


class NewsCard(ReadDTO):
    article_id: UUID
    cluster_id: UUID | None = None
    cluster_available_at: UTCStamp | None = None
    source_id: SourceID
    title: Annotated[str, Field(min_length=1, max_length=400)]
    original_url: Annotated[str, Field(min_length=1, max_length=1024)] | None
    link_status: Literal["ORIGINAL", "UNSUPPORTED_LINK_POLICY"] = "ORIGINAL"
    language: Language
    published_at: UTCStamp | None = None
    first_seen_at: UTCStamp
    available_at: UTCStamp
    annotation_status: ArticleStatus
    annotation: NewsSemantics | None = None
    annotation_failed_at: UTCStamp | None = None

    @field_validator("title")
    @classmethod
    def plain_title(cls, value: str) -> str:
        if (
            not value.strip()
            or value != value.strip()
            or any(
                c in "<>"
                or (unicodedata.category(c).startswith("C") and c not in {"\u200c", "\u200d"})
                for c in value
            )
        ):
            raise ValueError("Unsafe article title metadata")
        return value

    @model_validator(mode="after")
    def availability(self) -> Self:
        if (
            (self.original_url is not None) != (self.link_status == "ORIGINAL")
            or (self.cluster_id is None) != (self.cluster_available_at is None)
            or (
                self.cluster_available_at is not None
                and self.cluster_available_at < self.available_at
            )
            or (self.annotation_status == "UNAVAILABLE") != (self.annotation_failed_at is not None)
            or (
                self.annotation_failed_at is not None
                and self.annotation_failed_at < self.available_at
            )
            or self.first_seen_at > self.available_at
            or (self.published_at is not None and self.published_at > self.available_at)
            or (self.annotation_status == "AVAILABLE") != (self.annotation is not None)
            or (self.annotation is not None and self.annotation.available_at < self.available_at)
        ):
            raise ValueError("Invalid news time or annotation evidence")
        return self


class NewsReadRecord(ReadDTO):
    card: NewsCard
    data_mode: DataMode
    metadata_permitted: Annotated[bool, Field(strict=True)]


class NewsPage(Envelope):
    generated_at: UTCStamp
    status: Literal["AVAILABLE", "NO_PERMITTED_ARTICLES"]
    items: Annotated[tuple[NewsCard, ...], Field(max_length=200)]
    next_cursor: str | None
    filters: NewsFilters


@dataclass(frozen=True, slots=True, kw_only=True)
class NewsRead:
    """The port filters rights/cohort and causal category before doing one bounded read."""

    filters: NewsFilters
    data_mode: DataMode
    after: PageBoundary | None
    maximum_rows: int


type NewsReadPort = Callable[[NewsRead], tuple[NewsReadRecord, ...]]


class NewsLinkPolicy:
    """Immutable set of reviewed publisher hosts supplied at app composition, never by HTTP."""

    __slots__ = ("_hosts", "_metadata_only_fixture", "digest")

    def __init__(
        self,
        hosts: Mapping[str, frozenset[str]] | None = None,
        *,
        metadata_only_fixture: frozenset[str] = frozenset(),
    ) -> None:
        admitted = dict(hosts or {})
        if (
            type(metadata_only_fixture) is not frozenset
            or len(metadata_only_fixture) > 8
            or len(admitted) + len(metadata_only_fixture) > 60
            or any(
                not isinstance(source_id, str)
                or not source_id.startswith("fixture:")
                or not _SOURCE_ID.fullmatch(source_id)
                or source_id in admitted
                for source_id in metadata_only_fixture
            )
        ):
            raise ValueError("Invalid fixture-only metadata policy")
        if any(
            not _SOURCE_ID.fullmatch(source_id)
            or not isinstance(names, frozenset)
            or not 1 <= len(names) <= 8
            or any(
                len(name) > 253
                or not _HOST.fullmatch(name)
                or name.rpartition(".")[2] in _SPECIAL_SUFFIXES
                for name in names
            )
            for source_id, names in admitted.items()
        ):
            raise ValueError("Invalid reviewed article-host configuration")
        self._hosts = MappingProxyType(admitted)
        self._metadata_only_fixture = metadata_only_fixture
        fields = [f"{key}={','.join(sorted(names))}" for key, names in sorted(admitted.items())]
        fields.extend(f"{key}=~fixture-metadata-only" for key in sorted(metadata_only_fixture))
        self.digest = hashlib.sha256("\n".join(fields).encode("ascii")).hexdigest()

    def is_admitted(self, source_id: str) -> bool:
        return source_id in self._hosts or source_id in self._metadata_only_fixture

    def check_link(self, source_id: str, original_url: str) -> None:
        if (
            not original_url.startswith("https://")
            or not original_url.isascii()
            or any(ch.isspace() or ord(ch) < 33 or ord(ch) == 127 for ch in original_url)
        ):
            raise ValueError("Unsafe article link")
        url = urlsplit(original_url)
        if (
            url.netloc not in self._hosts.get(source_id, frozenset())
            or url.query
            or url.fragment
            or not _PATH.fullmatch(url.path)
            or "?" in original_url
            or "#" in original_url
        ):
            raise ValueError("Unsafe or noncanonical article link")
        path = unquote_to_bytes(url.path).decode("utf-8", "strict")
        if (
            "\\" in path
            or "//" in path
            or any(part in {".", ".."} for part in path.split("/"))
            or any(unicodedata.category(ch).startswith("C") or ch in "?#" for ch in path)
        ):
            raise ValueError("Unsafe decoded article path")


def news_page(
    query: NewsQuery,
    *,
    cutoff: datetime,
    data_mode: DataMode,
    codec: CursorCodec | None,
    policy: NewsLinkPolicy,
    port: NewsReadPort | None,
) -> NewsPage:
    if query.cursor is not None and (query.from_at is None or query.to_at is None):
        raise ReadRefused("INVALID_CURSOR")
    start, end = dates(query, cutoff)
    filters = NewsFilters.model_validate(
        {
            "from": start,
            "to": end,
            "category": query.category,
            "language": query.language,
            "limit": query.limit,
        }
    )
    gate = PageGate.open(
        scope=PageScope.NEWS,
        filters=filters,
        data_mode=data_mode,
        cutoff=cutoff,
        token=query.cursor,
        codec=codec,
        visibility=f"permitted-news-v1-{policy.digest}",
    )
    if gate.after is not None and not start <= gate.after.at < end:
        raise ReadRefused("INVALID_CURSOR")
    request = NewsRead(
        filters=filters, data_mode=data_mode, after=gate.after, maximum_rows=query.limit + 1
    )
    raw = port(request) if port is not None else ()
    bound_page(raw, request.maximum_rows)
    items: list[NewsCard] = []
    seen: set[UUID] = set()
    previous = (gate.after.at, gate.after.entity_id.int) if gate.after is not None else None
    for candidate in raw:
        if not isinstance(candidate, NewsReadRecord):
            raise ValueError("Unexpected news projection")
        if candidate.metadata_permitted is not True or candidate.data_mode != data_mode:
            continue
        row = NewsReadRecord.model_validate(candidate).card
        if not policy.is_admitted(row.source_id):
            continue
        if row.source_id.startswith("fixture:") != (data_mode == "FIXTURE"):
            raise ValueError("Mixed news source origin")
        if row.original_url is not None:
            try:
                policy.check_link(row.source_id, row.original_url)
            except ValueError:
                # Do not silently drop query IDs or rewrite a URL before
                # calling it original. Permitted plain metadata can remain.
                row = row.model_copy(
                    update={"original_url": None, "link_status": "UNSUPPORTED_LINK_POLICY"}
                )
        if row.cluster_available_at is not None and row.cluster_available_at > end:
            row = row.model_copy(update={"cluster_id": None, "cluster_available_at": None})
        if (row.annotation is not None and row.annotation.available_at > end) or (
            row.annotation_failed_at is not None and row.annotation_failed_at > end
        ):
            row = row.model_copy(
                update={
                    "annotation": None,
                    "annotation_status": "PENDING",
                    "annotation_failed_at": None,
                }
            )
        key = (row.available_at, row.article_id.int)
        if (
            (previous is not None and key >= previous)
            or row.article_id in seen
            or not start <= row.available_at < end
            or (query.language is not None and row.language is not query.language)
            or (
                query.category is not None
                and (row.annotation is None or row.annotation.category is not query.category)
            )
        ):
            raise ValueError("News backend violated the causal range, order or filters")
        previous = key
        seen.add(row.article_id)
        items.append(row)

    cursor = None
    if len(items) > query.limit:
        last = items[query.limit - 1]
        cursor = gate.seal(PageBoundary(at=last.available_at, entity_id=last.article_id))
    return NewsPage(
        server_time=cutoff,
        generated_at=cutoff,
        data_mode=data_mode,
        filters=filters,
        status="AVAILABLE" if items else "NO_PERMITTED_ARTICLES",
        items=tuple(items[: query.limit]),
        next_cursor=cursor,
    )
