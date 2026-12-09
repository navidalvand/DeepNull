"""Fixed bilingual synthetic card preview. No sources, links, claims or persistence."""

from datetime import UTC, datetime, timedelta
from typing import Final
from uuid import UUID, uuid5

from deepnull.api.news_read import NewsCard, NewsRead, NewsReadPort, NewsReadRecord, NewsSemantics
from deepnull.news.normalize import Language, NewsInput, normalize_news
from deepnull.news.rules import encode_rules

_FA: Final = "fixture:synthetic-news-fa"
_EN: Final = "fixture:synthetic-news-en"
FIXTURE_NEWS_SOURCES: Final = frozenset({_FA, _EN})
_NAMESPACE: Final = UUID("916f478d-7bee-4385-bc42-14d4eaa7a7ef")
_WINDOW_START: Final = datetime(2025, 1, 2, tzinfo=UTC)
_WINDOW_END: Final = datetime(2025, 1, 4, tzinfo=UTC)
_CARD_INPUT: Final = (
    (
        "gold-fa-v1",
        _FA,
        Language.FA,
        datetime(2025, 1, 3, 12, tzinfo=UTC),
        "[آزمایشی] نمونه یادداشت فرضی درباره بازار طلا",
    ),
    (
        "fed-en-v1",
        _EN,
        Language.EN,
        datetime(2025, 1, 2, 14, tzinfo=UTC),
        "[SYNTHETIC] Federal Reserve policy wording in a fictional example",
    ),
    (
        "fx-fa-v1",
        _FA,
        Language.FA,
        datetime(2025, 1, 2, 9, tzinfo=UTC),
        "[آزمایشی] نمونه عنوان فرضی درباره دلار آزاد",
    ),
)


def _card(
    item: str, source: str, language: Language, available_at: datetime, title: str
) -> NewsReadRecord:
    article_id = uuid5(_NAMESPACE, item)
    # These are deterministic QA clocks relative to a fictional item, not
    # claims about actual publication or backfilled first availability.
    normalized = normalize_news(
        NewsInput(
            source_id=source,
            publisher_group="fixture:synthetic-news",
            article_id=str(article_id),
            language=language,
            title=title,
            available_at=available_at,
            published_at=available_at - timedelta(minutes=3),
            first_seen_at=available_at - timedelta(minutes=1),
        )
    )
    annotation = encode_rules(
        normalized, annotation_available_at=available_at + timedelta(minutes=2)
    )
    return NewsReadRecord(
        data_mode="FIXTURE",
        metadata_permitted=True,
        card=NewsCard(
            article_id=article_id,
            source_id=normalized.source_id,
            language=normalized.language,
            title=normalized.title,
            published_at=normalized.published_at,
            first_seen_at=normalized.first_seen_at,
            available_at=normalized.available_at,
            original_url=None,
            link_status="UNSUPPORTED_LINK_POLICY",
            annotation_status="AVAILABLE",
            annotation=NewsSemantics(
                available_at=annotation.available_at,
                # The public archive identifier grammar does not allow colons.
                encoder_version=annotation.encoder_version.replace(":", "."),
                category=annotation.event_type,
                relevance=annotation.relevance,
                materiality=annotation.materiality,
                report_status=annotation.report_status,
            ),
        ),
    )


def fixture_news_port() -> NewsReadPort:
    """Expose the frozen three-card QA ledger only in a fixture read scope."""
    cards = tuple(
        sorted(
            (_card(*seed) for seed in _CARD_INPUT),
            key=lambda row: (row.card.available_at, row.card.article_id.int),
            reverse=True,
        )
    )

    def read(request: NewsRead) -> tuple[NewsReadRecord, ...]:
        filters = request.filters
        if (
            request.data_mode != "FIXTURE"
            or filters.to_at <= _WINDOW_START
            or filters.from_at >= _WINDOW_END
        ):
            return ()
        after = (
            (request.after.at, request.after.entity_id.int) if request.after is not None else None
        )
        selected: list[NewsReadRecord] = []
        for record in cards:
            row = record.card
            if (
                not filters.from_at <= row.available_at < filters.to_at
                or (after is not None and (row.available_at, row.article_id.int) >= after)
                or (filters.language is not None and row.language != filters.language)
            ):
                continue
            if filters.category is not None and (
                row.annotation is None
                or row.annotation.available_at > filters.to_at
                or row.annotation.category != filters.category
            ):
                continue
            selected.append(record)
        return tuple(selected[: request.maximum_rows])

    return read
