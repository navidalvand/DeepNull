"""Conservative bilingual local news cues, never price predictions or fact checks."""

import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Final

from deepnull.clock import as_utc
from deepnull.news.normalize import Language, NormalizationCode, NormalizationError, NormalizedNews

ENCODER_VERSION: Final = "local-news-rules-fa-en:v1"
_TOKEN = re.compile(r"[^\W_]+")


class Relevance(StrEnum):
    RELEVANT = "RELEVANT"
    NO_MATCH = "NO_MATCH"
    UNCLEAR = "UNCLEAR"


class EventType(StrEnum):
    IRAN_FX = "IRAN_FX"
    SANCTIONS = "SANCTIONS"
    DIPLOMACY = "DIPLOMACY"
    ESCALATION = "ESCALATION"
    DEESCALATION = "DEESCALATION"
    FED_POLICY = "FED_POLICY"
    US_MACRO = "US_MACRO"
    GOLD_MARKET = "GOLD_MARKET"
    OTHER = "OTHER"
    UNKNOWN = "UNKNOWN"


class ReportStatus(StrEnum):
    AS_REPORTED = "AS_REPORTED"
    ALLEGATION = "ALLEGATION"
    OPINION = "OPINION"
    FORECAST = "FORECAST"
    UNCLEAR = "UNCLEAR"


class Materiality(StrEnum):
    NONE = "NONE"
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    UNCLEAR = "UNCLEAR"


class Semantics(StrEnum):
    UNCLEAR = "UNCLEAR"


@dataclass(frozen=True, slots=True, kw_only=True)
class RuleAnnotation:
    encoder_version: str
    article_id: str
    publisher_group: str
    source_id: str
    language: Language
    content_sha256: str
    published_at: datetime | None
    first_seen_at: datetime
    article_available_at: datetime
    available_at: datetime
    relevance: Relevance
    event_type: EventType
    candidate_events: tuple[EventType, ...]
    report_status: ReportStatus
    materiality: Materiality
    usd_pressure: Semantics = Semantics.UNCLEAR
    xau_pressure: Semantics = Semantics.UNCLEAR
    novelty: Semantics = Semantics.UNCLEAR


def _phrases(text: str) -> str:
    return " " + " ".join(_TOKEN.findall(text.casefold())) + " "


def _contains(words: str, terms: tuple[str, ...]) -> bool:
    # Literals only. Boundaries exclude words like golden, federation, or sanctioning
    # unless present in the explicit versioned vocabulary.
    return any(f" {phrase} " in words for phrase in terms)


_IRAN = ("iran", "iranian", "tehran", "ایران", "ایرانی", "تهران")
_REGION = (
    "middle east",
    "persian gulf",
    "strait of hormuz",
    "خاورمیانه",
    "خلیج فارس",
    "تنگه هرمز",
)
_CUES: tuple[tuple[EventType, tuple[str, ...], tuple[str, ...], tuple[str, ...]], ...] = (
    (
        EventType.IRAN_FX,
        (
            "usd irr",
            "usdirr",
            "iranian rial",
            "iran free market dollar",
            "ریال ایران",
            "دلار آزاد",
            "دلار بازار آزاد",
            "بانک مرکزی ایران",
        ),
        (
            "exchange rate",
            "currency intervention",
            "fx market",
            "currency market",
            "نرخ ارز",
            "بازار ارز",
            "سیاست ارزی",
            "مداخله ارزی",
            "تتر",
        ),
        _IRAN,
    ),
    (
        EventType.SANCTIONS,
        ("iran sanctions", "iranian sanctions", "تحریم ایران", "تحریم های ایران"),
        ("sanction", "sanctions", "sanctions relief", "embargo", "تحریم", "تحریم ها", "رفع تحریم"),
        _IRAN,
    ),
    (
        EventType.DIPLOMACY,
        ("jcpoa", "برجام", "مذاکرات هسته ای ایران", "iran nuclear talks"),
        (
            "nuclear talks",
            "nuclear deal",
            "nuclear negotiations",
            "negotiations",
            "diplomacy",
            "deal",
            "مذاکرات",
            "مذاکره",
            "توافق",
            "دیپلماسی",
        ),
        _IRAN,
    ),
    (
        EventType.ESCALATION,
        (),
        (
            "geopolitical risk",
            "military escalation",
            "war",
            "air strikes",
            "airstrike",
            "airstrikes",
            "military strike",
            "missile strike",
            "جنگ",
            "تنش نظامی",
            "تشدید تنش",
            "حمله نظامی",
            "درگیری",
        ),
        _IRAN + _REGION,
    ),
    (
        EventType.DEESCALATION,
        (),
        (
            "ceasefire",
            "truce",
            "de escalation",
            "deescalation",
            "آتش بس",
            "اتش بس",
            "کاهش تنش",
            "ترک مخاصمه",
        ),
        _IRAN + _REGION,
    ),
    (
        EventType.FED_POLICY,
        ("federal reserve", "fomc", "فدرال رزرو", "بانک مرکزی امریکا", "بانک مرکزی آمریکا"),
        ("fed", "us central bank", "بانک مرکزی"),
        (
            "rates",
            "rate",
            "fed funds",
            "monetary policy",
            "balance sheet",
            "سیاست پولی",
            "نرخ بهره",
        ),
    ),
    (
        EventType.US_MACRO,
        ("dxy", "dollar index", "us treasury yields", "شاخص دلار", "بازده اوراق خزانه امریکا"),
        (
            "cpi",
            "consumer price index",
            "pce",
            "inflation",
            "payrolls",
            "nonfarm payrolls",
            "yields",
            "تورم",
            "شاخص قیمت مصرف کننده",
            "اشتغال غیرکشاورزی",
            "بازده اوراق",
        ),
        ("us", "u s", "united states", "american", "usa", "آمریکا", "امریکا", "ایالات متحده"),
    ),
    (
        EventType.GOLD_MARKET,
        (
            "spot gold",
            "gold spot",
            "gold price",
            "gold prices",
            "gold market",
            "gold futures",
            "xauusd",
            "xau usd",
            "قیمت طلا",
            "بازار طلا",
            "اونس طلا",
            "طلای 18 عیار",
            "گرم طلا",
        ),
        ("gold", "bullion", "طلا", "اونس"),
        ("price", "prices", "futures", "market", "quotation", "قیمت", "معاملات", "بازار", "نرخ"),
    ),
)
_REPORT_TERMS: tuple[tuple[ReportStatus, tuple[str, ...]], ...] = (
    (
        ReportStatus.ALLEGATION,
        (
            "rumor",
            "rumour",
            "rumors",
            "rumours",
            "alleged",
            "allegation",
            "unconfirmed",
            "not confirmed",
            "شایعه",
            "شایعات",
            "ادعا",
            "تایید نشده",
            "تأیید نشده",
            "تکذیب",
        ),
    ),
    (
        ReportStatus.OPINION,
        (
            "opinion",
            "editorial",
            "commentary",
            "analysis column",
            "یادداشت تحلیلی",
            "دیدگاه",
            "سرمقاله",
            "یادداشت",
        ),
    ),
    (
        ReportStatus.FORECAST,
        (
            "forecast",
            "projects",
            "outlook",
            "expected to",
            "expects",
            "پیش بینی",
            "انتظار می رود",
            "پیش بینی می شود",
        ),
    ),
    (
        ReportStatus.AS_REPORTED,
        (
            "announced",
            "reported",
            "official statement",
            "released",
            "said in a statement",
            "اعلام کرد",
            "گزارش داد",
            "بیانیه رسمی",
            "منتشر شد",
            "اعلام شد",
        ),
    ),
)
_ACTION_CUES: Final = (
    "new sanctions",
    "sanctions relief",
    "raised rates",
    "cut rates",
    "left rates unchanged",
    "ceasefire agreement",
    "rate decision",
    "cpi release",
    "تحریم جدید",
    "رفع تحریم",
    "افزایش نرخ بهره",
    "کاهش نرخ بهره",
    "توافق اتش بس",
    "توافق آتش بس",
    "انتشار شاخص قیمت",
)


def _events(words: str) -> tuple[tuple[EventType, ...], bool]:
    matches: list[EventType] = []
    weak = False
    for event, exact, indicative, context in _CUES:
        keyword = _contains(words, indicative)
        if _contains(words, exact) or (keyword and _contains(words, context)):
            matches.append(event)
        elif keyword:
            weak = True
    return tuple(matches), weak


def _report(title: str, body: str) -> ReportStatus:
    # A rumor qualifier anywhere outweighs stronger-sounding title language.
    # This is deliberately about wording, not the event's factual status.
    for status, terms in _REPORT_TERMS:
        if _contains(title, terms) or _contains(body, terms):
            return status
    return ReportStatus.UNCLEAR


def _materiality(
    relevance: Relevance, title_events: tuple[EventType, ...], title: str, report: ReportStatus
) -> Materiality:
    # No rule claims HIGH materiality or empirical impact from a headline.
    if relevance is Relevance.NO_MATCH:
        return Materiality.NONE
    if relevance is Relevance.UNCLEAR or report in {ReportStatus.ALLEGATION, ReportStatus.UNCLEAR}:
        return Materiality.UNCLEAR
    if (
        len(title_events) == 1
        and report is ReportStatus.AS_REPORTED
        and _contains(title, _ACTION_CUES)
    ):
        return Materiality.MEDIUM
    return Materiality.LOW


def encode_rules(article: NormalizedNews, *, annotation_available_at: datetime) -> RuleAnnotation:
    """Encode local metadata, not content or trade/price signals.

    The caller must pass the actual moment the annotation became usable. A
    historical run must not equate that timestamp with article publication.
    """
    try:
        ready = as_utc(annotation_available_at)
    except (ValueError, OverflowError):
        raise NormalizationError(NormalizationCode.INVALID_TIME) from None
    if ready < article.available_at:
        raise NormalizationError(NormalizationCode.INVALID_TIME)

    title = _phrases(article.title)
    body = _phrases(article.body) if article.body is not None else ""
    title_events, title_weak = _events(title)
    body_events, body_weak = _events(body)
    events = tuple(e for e, *_ in _CUES if e in title_events or e in body_events)
    if events:
        relevance = Relevance.RELEVANT
        strongest = title_events or body_events
        event = strongest[0] if len(strongest) == 1 else EventType.UNKNOWN
    elif title_weak or body_weak:
        relevance, event = Relevance.UNCLEAR, EventType.UNKNOWN
    else:
        relevance, event = Relevance.NO_MATCH, EventType.OTHER
    report = _report(title, body)
    return RuleAnnotation(
        encoder_version=ENCODER_VERSION,
        article_id=article.article_id,
        publisher_group=article.publisher_group,
        source_id=article.source_id,
        language=article.language,
        content_sha256=article.content_sha256,
        published_at=article.published_at,
        first_seen_at=article.first_seen_at,
        article_available_at=article.available_at,
        available_at=ready,
        relevance=relevance,
        event_type=event,
        candidate_events=events,
        report_status=report,
        materiality=_materiality(relevance, title_events, title, report),
    )
