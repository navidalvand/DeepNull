"""Private, read-only presentation of news, evaluation evidence and approved cards."""

import re
import unicodedata
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Final, cast
from urllib.parse import unquote_to_bytes, urlsplit

import streamlit as st
from pydantic import model_validator

from deepnull.api.evaluation_read import CompletedReport, EvaluationPage
from deepnull.api.models_read import ModelPage
from deepnull.api.news_read import NewsCard, NewsPage
from deepnull.api.schemas import Envelope, MarketStatus
from deepnull.dashboard.formatters import tehran, time_field

NEWS_VIEW: Final = "اخبار"
EVALUATION_VIEW: Final = "ارزیابی"
MODELS_VIEW: Final = "مدل‌ها"
NEWS_LIMIT: Final = 20
_RECENT_NEWS_RANGE: Final = timedelta(days=30)
_OLD_NEWS_WINDOW: Final = (
    datetime(2025, 1, 2, tzinfo=UTC),
    datetime(2025, 1, 4, tzinfo=UTC),
)
_FIXTURE_NEWS_PREFIXES: Mapping[tuple[str, str], str] = {
    ("fixture:synthetic-news-fa", "fa"): "[آزمایشی]",
    ("fixture:synthetic-news-en", "en"): "[SYNTHETIC]",
}
EVALUATION_LIMIT: Final = 10
_OLD_BENCHMARK_WINDOW: Final = (
    datetime(2025, 1, 1, tzinfo=UTC),
    datetime(2025, 1, 8, tzinfo=UTC),
)
MODELS_LIMIT: Final = 10
_MISSING: Final = "ثبت نشده"
_HOST_LABEL: Final = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST = re.compile(rf"(?:{_HOST_LABEL}\.)+[a-z]{{2,63}}")
_SPECIAL_SUFFIXES: Final = frozenset(
    {"localhost", "local", "internal", "invalid", "test", "example", "onion", "lan", "home", "corp"}
)
_PATH = re.compile(r"/(?:[A-Za-z0-9._~!$&()*+,;=:@/-]|%[0-9A-F]{2})+")
_CATEGORY: Mapping[str, str] = {
    "IRAN_FX": "بازار ارز ایران",
    "SANCTIONS": "تحریم",
    "DIPLOMACY": "دیپلماسی",
    "ESCALATION": "تشدید تنش",
    "DEESCALATION": "کاهش تنش",
    "FED_POLICY": "سیاست فدرال رزرو",
    "US_MACRO": "اقتصاد کلان آمریکا",
    "GOLD_MARKET": "بازار طلا",
    "OTHER": "سایر",
    "UNKNOWN": "نامشخص",
}
_RELEVANCE: Mapping[str, str] = {
    "RELEVANT": "مرتبط از روی متن",
    "NO_MATCH": "نشانهٔ ارتباط یافت نشد",
    "UNCLEAR": "نامشخص",
}
_MATERIALITY: Mapping[str, str] = {
    "NONE": "نشانه‌ای یافت نشد",
    "LOW": "کم",
    "MEDIUM": "متوسط",
    "UNCLEAR": "نامشخص",
}
_REPORTS: Mapping[str, str] = {
    "AS_REPORTED": "گزارش‌شده در متن؛ راستی‌آزمایی نشده",
    "ALLEGATION": "ادعا یا گزارش تأییدنشده",
    "OPINION": "نظر یا تحلیل",
    "FORECAST": "پیش‌بینیِ منبع، نه نتیجهٔ ثبت‌شده",
    "UNCLEAR": "نامشخص",
}
_LANGUAGE: Mapping[str, str] = {"fa": "فارسی", "en": "انگلیسی", "unknown": "نامشخص"}
_COHORT: Mapping[str, str] = {
    "FIXTURE_QA": "آزمایش نرم‌افزار با دادهٔ مصنوعی",
    "DEVELOPMENT": "نمونهٔ توسعه",
    "LOCKED_HOLDOUT": "نمونهٔ آزمون قفل‌شده",
    "PROSPECTIVE": "ارزیابی آینده‌نگر",
}
_FAMILY: Mapping[str, str] = {
    "CATBOOST": "CatBoost",
    "LOGISTIC": "رگرسیون لجستیک",
    "MARKET_PRIOR": "خط مبنای بازار",
}
_TRACK: Mapping[str, str] = {"MARKET_ONLY": "فقط دادهٔ بازار", "AUGMENTED": "ورودی‌های تکمیلی"}
_INTERVAL: Mapping[str, str] = {
    "PAIRED_SESSION_BOOTSTRAP": "بازنمونه‌گیری جفت‌شده بر پایهٔ جلسه",
    "PAIRED_DAY_BOOTSTRAP": "بازنمونه‌گیری جفت‌شده بر پایهٔ روز",
    "PAIRED_TIME_BLOCK_BOOTSTRAP": "بازنمونه‌گیری جفت‌شده در بلوک‌های زمانی",
}
_DIRECTION: Mapping[str, str] = {"UP": "افزایش", "FLAT": "خنثی", "DOWN": "کاهش"}


class EvaluationWire(EvaluationPage):
    """Check that the outbound-only coverage field agrees with the raw denominator."""

    @model_validator(mode="before")
    @classmethod
    def validate_serialized_coverage(cls, document: object) -> object:
        if not isinstance(document, dict):
            return document
        items = document.get("items")
        if not isinstance(items, list) or len(items) > EVALUATION_LIMIT:
            raise ValueError("Invalid evaluation response")
        reports: list[CompletedReport] = []
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("Invalid evaluation report")
            inputs = dict(item)
            claim = inputs.pop("eligible_coverage", None)
            report = CompletedReport.model_validate(inputs)
            if type(claim) not in (int, float) or claim != _eligible_coverage(report):
                raise ValueError("Evaluation coverage disagrees with its denominator")
            reports.append(report)
        return {**document, "items": reports}


def _eligible_coverage(report: CompletedReport) -> float:
    # Pydantic turns the API's decorated method into a runtime property.
    return cast(float, report.eligible_coverage)


def _scope(
    status: MarketStatus | None,
    page: Envelope,
    generated_at: datetime,
    *,
    limit: int,
    expected: int,
    count: int,
) -> bool:
    return (
        (status is None or status.data_mode == page.data_mode)
        and generated_at == page.server_time
        and (status is None or page.server_time >= status.server_time)
        and limit == expected
        and count <= expected
    )


def _range(start: datetime, end: datetime, generated: datetime) -> bool:
    return end <= generated and timedelta(0) < end - start <= timedelta(days=90)


def _qualify_fixtures(status: MarketStatus | None, page: Envelope | None) -> None:
    if any(item is not None and item.data_mode == "FIXTURE" for item in (status, page)):
        st.warning("دادهٔ آزمایشی؛ به بازار واقعی مربوط نیست.")


def safe_original_url(url: str) -> str | None:
    """Check syntax independently of the server's admission; never resolve or fetch."""
    if (
        len(url) > 1024
        or not url.startswith("https://")
        or not url.isascii()
        or any(ord(ch) < 33 or ord(ch) == 127 for ch in url)
        or "?" in url
        or "#" in url
    ):
        return None
    try:
        split = urlsplit(url)
        host = split.hostname
        if (
            host is None
            or len(host) > 253
            or not _HOST.fullmatch(host)
            or host.rpartition(".")[2] in _SPECIAL_SUFFIXES
            or split.netloc != host
            or not _PATH.fullmatch(split.path)
        ):
            return None
        decoded = unquote_to_bytes(split.path).decode("utf-8", "strict")
    except (ValueError, UnicodeError):
        return None
    if (
        "\\" in decoded
        or "//" in decoded
        or any(part in {".", ".."} for part in decoded.split("/"))
        or any(unicodedata.category(ch).startswith("C") or ch in "?#" for ch in decoded)
    ):
        return None
    return url


def _news_valid(status: MarketStatus | None, page: NewsPage) -> bool:
    scope = page.filters
    if (
        not _scope(
            status,
            page,
            page.generated_at,
            limit=scope.limit,
            expected=NEWS_LIMIT,
            count=len(page.items),
        )
        or not _range(scope.from_at, scope.to_at, page.generated_at)
        or scope.category is not None
        or scope.language is not None
        or (bool(page.items) != (page.status == "AVAILABLE"))
        or len({card.article_id for card in page.items}) != len(page.items)
    ):
        return False
    last: tuple[datetime, int] | None = None
    for card in page.items:
        key = (card.available_at, card.article_id.int)
        if (
            card.source_id.startswith("fixture:") != (page.data_mode == "FIXTURE")
            or not scope.from_at <= card.available_at < scope.to_at
            or (last is not None and key >= last)
            or any(
                t is not None and t > scope.to_at
                for t in (
                    card.cluster_available_at,
                    card.annotation_failed_at,
                    card.annotation.available_at if card.annotation is not None else None,
                )
            )
        ):
            return False
        last = key
    return True


def _article(card: NewsCard, *, fixture: bool) -> None:
    with st.container(border=True):
        # Literal text widget; a publisher-controlled title cannot render Markdown
        # or HTML, even if it is worded as an instruction or inline link.
        st.text(card.title)
        st.caption("شناسهٔ منبع")
        st.code(card.source_id, language=None, wrap_lines=True)
        st.caption("زبان: " + _LANGUAGE[card.language.value])
        time_field(
            "زمان انتشار نمونهٔ آزمایشی (تهران)" if fixture else "زمان انتشار منبع (تهران)",
            card.published_at,
        )
        time_field(
            "زمان اولین مشاهدهٔ آزمایشی (تهران)" if fixture else "اولین مشاهدهٔ سامانه (تهران)",
            card.first_seen_at,
        )
        if card.annotation is not None:
            annotation = card.annotation
            st.text("موضوع: " + _CATEGORY[annotation.category.value])
            st.text("ارتباط: " + _RELEVANCE[annotation.relevance.value])
            st.text("اهمیتِ برچسب: " + _MATERIALITY[annotation.materiality.value])
            st.text("نوع گزارش: " + _REPORTS[annotation.report_status.value])
        elif card.annotation_status == "PENDING":
            st.caption("تحلیل خبر در انتظار ثبت است؛ این وضعیت به معنی اثر خنثی نیست.")
        else:
            st.caption("تحلیل خبر در دسترس نیست؛ اثری برای آن استنباط نمی‌شود.")
        if card.cluster_id is not None:
            with st.expander("خوشهٔ مشابه؛ نه تأیید مستقل"):
                st.code(str(card.cluster_id), language=None, wrap_lines=True)
        link = (
            safe_original_url(card.original_url)
            if not fixture and card.link_status == "ORIGINAL" and card.original_url is not None
            else None
        )
        if link is not None:
            st.link_button(
                "باز کردن منبع اصلی", link, help="با انتخاب این دکمه، وب‌سایت ناشر باز می‌شود."
            )
        elif fixture:
            st.caption("این نمونه پیوند خارجی ندارد.")
        else:
            st.caption("پیوند اصلی قابل نمایش نیست.")


def _old_news_valid(status: MarketStatus, current: NewsPage, page: NewsPage) -> bool:
    start, end = _OLD_NEWS_WINDOW
    scope = page.filters
    if (
        page.data_mode != "FIXTURE"
        or page.generated_at < current.generated_at
        or (scope.from_at, scope.to_at) != (start, end)
        or page.next_cursor is not None
        or len(page.items) > 3
        or not _news_valid(status, page)
    ):
        return False
    for card in page.items:
        prefix = _FIXTURE_NEWS_PREFIXES.get((card.source_id, card.language.value))
        if (
            prefix is None
            or not card.title.startswith(prefix)
            or card.original_url is not None
            or card.first_seen_at < start
            or (card.published_at is not None and card.published_at < start)
        ):
            return False
    return True


def render_news(
    status: MarketStatus | None,
    page: NewsPage | None,
    *,
    load_old_fixture: Callable[[datetime, datetime], NewsPage | None],
) -> None:
    st.header(NEWS_VIEW)
    _qualify_fixtures(status, page)
    if page is None:
        st.warning("نمای اخبار در دسترس نیست. از نبود پاسخ، نبود خبر نتیجه‌گیری نمی‌شود.")
        return
    scope = page.filters
    if (
        not _news_valid(status, page)
        or scope.to_at != page.generated_at
        or scope.to_at - scope.from_at != _RECENT_NEWS_RANGE
        or (page.data_mode == "FIXTURE" and page.items)
    ):
        st.warning("منشأ یا زمان دادهٔ خبر تأیید نشد؛ اخبار نمایش داده نمی‌شوند.")
        return
    showing_old_fixture = False
    if (
        status is not None
        and status.data_mode == "FIXTURE"
        and page.data_mode == "FIXTURE"
        and page.generated_at >= _OLD_NEWS_WINDOW[1]
        and st.toggle(
            "نمایش خبرهای قدیمی آزمایشی",
            key="news_old_fixture",
            help="فقط ۲ و ۳ ژانویهٔ ۲۰۲۵ به وقت UTC، نه خبر واقعی یا تازه.",
        )
    ):
        start, end = _OLD_NEWS_WINDOW
        st.warning("این خبرهای آموزشی ساختگی‌اند؛ خبر زنده، خروجی مدل یا سیگنال نیستند.")
        old = load_old_fixture(start, end)
        if old is None:
            st.warning("نمونهٔ خبری قدیمی آزمایشی در دسترس نیست.")
            return
        if not _old_news_valid(status, page, old):
            st.warning("منشأ یا بازهٔ خبرهای قدیمی آزمایشی تأیید نشد؛ نمونه‌ها نمایش داده نمی‌شوند.")
            return
        page = old
        showing_old_fixture = True
        st.markdown("بازهٔ خبرهای آزمایشی به وقت تهران (پایان غیرشامل)")
        st.code(f"{tehran(start)} → {tehran(end)}", language=None, wrap_lines=True)
    time_field("زمان پاسخ API به وقت تهران", page.generated_at)
    if not page.items:
        if showing_old_fixture:
            st.info("نمونهٔ خبری آزمایشی در این بازه ثبت نشده است.")
        else:
            st.info("خبر مجاز برای نمایش در این بازه ثبت نشده است.")
            st.caption("این وضعیت به معنی نبود خبر یا تأیید پوشش منابع نیست.")
        return
    if not showing_old_fixture:
        st.caption("از تازه‌ترین خبرِ در دسترس سامانه، تا ۲۰ رکورد. برچسب خودکار راستی‌آزمایی نیست.")
    for card in page.items:
        _article(card, fixture=page.data_mode == "FIXTURE")
    if page.next_cursor is not None:
        st.caption("رکوردهای قدیمی‌تر در این نما نمایش داده نمی‌شوند.")


def _evaluation_valid(status: MarketStatus | None, page: EvaluationWire) -> bool:
    scope = page.filters
    default = "FIXTURE_QA" if page.data_mode == "FIXTURE" else "DEVELOPMENT"
    if (
        not _scope(
            status,
            page,
            page.generated_at,
            limit=scope.limit,
            expected=EVALUATION_LIMIT,
            count=len(page.items),
        )
        or not _range(scope.from_at, scope.to_at, page.generated_at)
        or scope.cohort != default
        or scope.bundle_id is not None
        or (bool(page.items) != (page.status == "RESEARCH_ONLY"))
        or len({report.report_id for report in page.items}) != len(page.items)
    ):
        return False
    last: tuple[datetime, int] | None = None
    for report in page.items:
        key = (report.completed_at, report.report_id.int)
        if (
            not scope.from_at <= report.period_start < report.period_end <= scope.to_at
            or report.completed_at > page.generated_at
            or (last is not None and key >= last)
        ):
            return False
        last = key
    return True


def _ratio(value: float | None) -> str:
    return _MISSING if value is None else f"{value:.2%}"


def _number(value: float | None) -> str:
    return _MISSING if value is None else str(value)


def _report(report: CompletedReport) -> None:
    with st.expander(f"گزارش {report.bundle_id}", expanded=True):
        versions = f"report = {report.report_version}\nmethodology = {report.methodology_version}"
        st.code(versions, language=None, wrap_lines=True)
        st.text("خط مبنا: " + (report.baseline_id or _MISSING))
        time_field("آغاز نمونه (تهران)", report.period_start)
        time_field("پایان نمونه (تهران)", report.period_end)
        time_field("زمان ثبت گزارش (تهران)", report.completed_at)
        counts, metrics = report.counts, report.metrics
        st.subheader("اندازهٔ نمونه و پوشش")
        st.table(
            {
                "شمارش": [
                    "زمان‌بندی‌شده",
                    "واجد شرایط",
                    "صادرشده",
                    "پذیرفته‌شده",
                    "نتیجه‌دار",
                    "بدون نتیجه",
                    "امتیازدهی‌شده",
                    "نتیجه‌دارِ بدون هم‌پوشانی",
                    "جلسه‌ها",
                ],
                "مقدار": [
                    counts.scheduled,
                    counts.eligible,
                    counts.issued,
                    counts.accepted,
                    counts.resolved,
                    counts.unresolved,
                    counts.scored,
                    counts.non_overlapping_resolved,
                    counts.sessions,
                ],
            }
        )
        st.text(
            f"پوشش (پذیرفته‌شده / واجد شرایط): {counts.accepted:,} / {counts.eligible:,} = "
            f"{_ratio(_eligible_coverage(report))}"
        )
        st.subheader("معیارهای ثبت‌شده")
        st.table(
            {
                "معیار": ["Log loss", "Brier", "Macro F1", "دقت متوازن", "خطای کالیبراسیون (ECE)"],
                "مقدار": [
                    _number(metrics.log_loss),
                    _number(metrics.brier),
                    _ratio(metrics.macro_f1),
                    _ratio(metrics.balanced_accuracy),
                    _ratio(metrics.ece),
                ],
            }
        )
        if metrics.class_recall is not None:
            recall = metrics.class_recall
            st.text(
                "یادآوری کلاس‌ها: "
                + " · ".join(
                    [
                        f"افزایش {_ratio(recall.up)}",
                        f"خنثی {_ratio(recall.flat)}",
                        f"کاهش {_ratio(recall.down)}",
                    ]
                )
            )
        if metrics.class_precision is not None:
            precision = metrics.class_precision
            st.subheader("صحت پیش‌بینی به تفکیک کلاس")
            st.markdown("از پیش‌بینی‌های هر کلاس، چه سهمی درست بوده است؟")
            st.table(
                {
                    "کلاس": [_DIRECTION[key] for key in ("UP", "FLAT", "DOWN")],
                    "صحت (Precision)": [
                        _ratio(precision.up),
                        _ratio(precision.flat),
                        _ratio(precision.down),
                    ],
                }
            )
        if metrics.confusion_matrix is not None:
            matrix = metrics.confusion_matrix
            classes = [_DIRECTION[key] for key in matrix.class_order]
            st.subheader("ماتریس خطا")
            st.markdown(
                "ردیف‌ها نتیجهٔ واقعی‌اند. ستون‌ها کلاس پیش‌بینی‌شده با بیشترین احتمالِ یکتا را نشان می‌دهند. "
                "موارد تساوی در بیشترین احتمال در این جدول شمرده نمی‌شوند."
            )
            st.text(f"تعداد نمونه‌های ماتریس: {matrix.hard_scored:,}")
            st.table(
                {
                    "نتیجهٔ واقعی": classes,
                    **{label: [row[i] for row in matrix.counts] for i, label in enumerate(classes)},
                }
            )
        if metrics.reliability:
            st.subheader("کالیبراسیون به تفکیک بازه")
            st.caption("بازه با نمونهٔ صفر، مقدار دقت یا میانگین احتمال ندارد.")
            st.table(
                {
                    "بازه": [
                        f"{_ratio(b.lower)} تا {_ratio(b.upper)}" for b in metrics.reliability
                    ],
                    "نمونه": [b.count for b in metrics.reliability],
                    "میانگین احتمال": [_ratio(b.mean_confidence) for b in metrics.reliability],
                    "دقت ثبت‌شده": [_ratio(b.accuracy) for b in metrics.reliability],
                }
            )
        else:
            st.caption("جدول کالیبراسیون برای این گزارش ثبت نشده است.")
        uncertainty = report.uncertainty
        if uncertainty is not None:
            st.caption("عدم قطعیت اختلاف Log loss با خط مبنا؛ " + _INTERVAL[uncertainty.method])
            st.text(
                f"سطح اطمینان: {_ratio(uncertainty.confidence_level)} · نمونه: {uncertainty.samples:,}"
            )
            st.code(
                f"estimate = {uncertainty.estimate}\ninterval = [{uncertainty.lower}, {uncertainty.upper}]",
                language=None,
                wrap_lines=True,
            )


def render_evaluation(
    status: MarketStatus | None,
    page: EvaluationWire | None,
    *,
    load_old_fixture: Callable[[datetime, datetime], EvaluationWire | None],
) -> None:
    st.header(EVALUATION_VIEW)
    _qualify_fixtures(status, page)
    if page is None:
        st.warning("گزارش‌های ارزیابی در دسترس نیستند؛ معیاری نمایش داده نمی‌شود.")
        return
    if not _evaluation_valid(status, page):
        st.warning("کوهورت، بازه یا شواهد ارزیابی تأیید نشد؛ گزارشی نمایش داده نمی‌شود.")
        return
    if page.data_mode == "FIXTURE":
        st.warning("امتیازهای آزمایشی مصنوعی‌اند؛ اعتبارسنجی بازار یا تولید نیستند.")
        if st.toggle(
            "نمایش ارزیابی قدیمی آزمایشی",
            key="evaluation_old_fixture",
            help="فقط بازهٔ ثابتِ آزمون نرم‌افزار با دادهٔ مصنوعی در ژانویهٔ ۲۰۲۵.",
        ):
            start, end = _OLD_BENCHMARK_WINDOW
            old = load_old_fixture(start, end)
            if old is None:
                st.warning("ارزیابی قدیمی آزمایشی در دسترس نیست.")
                return
            if (
                old.data_mode != "FIXTURE"
                or old.generated_at < page.generated_at
                or (old.filters.from_at, old.filters.to_at) != _OLD_BENCHMARK_WINDOW
                or not _evaluation_valid(status, old)
            ):
                st.warning("منشأ یا بازهٔ ارزیابی قدیمی آزمایشی تأیید نشد.")
                return
            page = old
            st.caption("این بازه فقط برای آزمون قدیمی نرم‌افزار است، نه ارزیابی بازار واقعی.")
            st.code(f"{tehran(start)} → {tehran(end)}", language=None, wrap_lines=True)
    st.text("گروه ارزیابی: " + _COHORT[page.filters.cohort])
    time_field("زمان پاسخ API به وقت تهران", page.generated_at)
    if not page.items:
        st.info("گزارش تکمیل‌شده‌ای برای این گروه و بازه ثبت نشده است؛ ارزیابی در انتظار شواهد است.")
        return
    st.info("گزارش پژوهشی؛ تأیید عملکرد تولید، مجوز انتشار یا توصیهٔ معاملاتی نیست.")
    for report in page.items:
        _report(report)


def render_models(status: MarketStatus | None, page: ModelPage | None) -> None:
    st.header(MODELS_VIEW)
    _qualify_fixtures(status, page)
    if page is None:
        st.warning("کارت‌های مدل در دسترس نیستند.")
        return
    if (
        not _scope(
            status,
            page,
            page.generated_at,
            limit=page.filters.limit,
            expected=MODELS_LIMIT,
            count=len(page.items),
        )
        or (bool(page.items) != (page.status == "APPROVED_CARDS"))
        or (page.data_mode == "FIXTURE" and page.items)
        or any(row.approved_at > page.generated_at for row in page.items)
        or len({row.card_id for row in page.items}) != len(page.items)
        or len({row.bundle_id for row in page.items}) != len(page.items)
    ):
        st.warning("منشأ کارت مدل تأیید نشد؛ کارتی نمایش داده نمی‌شود.")
        return
    time_field("زمان پاسخ API به وقت تهران", page.generated_at)
    if not page.items:
        st.info("کارت مدل تأییدشده‌ای برای نمایش ثبت نشده است.")
        return
    st.info("این‌ها کارت‌های تأییدشدهٔ ثبت‌شده‌اند؛ تأیید کارت به معنی فعال بودن یا انتشار فعلی نیست.")
    for row in page.items:
        with st.expander(f"کارت {row.bundle_id}"):
            st.text("خانوادهٔ مدل: " + _FAMILY[row.family])
            st.text("گروه ورودی: " + _TRACK[row.track])
            st.text(f"افق: {row.horizon_minutes} دقیقه · فاصلهٔ زمانی: {row.grid_minutes} دقیقه")
            st.code(
                f"model = {row.model_version}\nfeature = {row.feature_version}\n"
                f"calibration = {row.calibration_version}\npolicy = {row.policy_version}",
                language=None,
                wrap_lines=True,
            )
            time_field("زمان تأیید کارت (تهران)", row.approved_at)
    if page.next_cursor is not None:
        st.caption("کارت‌های قدیمی‌تر در این نما نمایش داده نمی‌شوند.")
