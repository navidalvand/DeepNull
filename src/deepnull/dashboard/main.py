"""P01 Persian collect-only overview, without model or database access."""

import os
from collections.abc import Mapping
from urllib.parse import urlsplit

import httpx
import streamlit as st

type JsonObject = dict[str, object]
_LABELS: Mapping[str, str] = {
    "GOLD_18K_IRR_PER_GRAM": "طلای ۱۸ عیار / گرم",
    "USD_IRR_FREE": "دلار بازار آزاد",
    "XAUUSD_USD_PER_TROY_OZ": "اونس جهانی",
    "USDT_IRR": "تتر",
}


def _get(client: httpx.Client, path: str) -> JsonObject | None:
    try:
        response = client.get(path)
        response.raise_for_status()
        value: object = response.json()
        if isinstance(value, dict) and all(isinstance(k, str) for k in value):
            return dict(value)
    except (httpx.HTTPError, ValueError):
        return None
    return None


def render() -> None:
    st.set_page_config(page_title="DeepNull | نمای بازار", layout="wide")
    st.html("<style>article,main {direction:rtl;text-align:start} code {direction:ltr}</style>")
    st.title("DeepNull | نمای بازار")
    st.info("حالت جمع‌آوری داده: هیچ سیگنال تأییدشده‌ای منتشر نمی‌شود.")
    try:
        api_url = os.environ.get("DEEPNULL_API_URL", "http://127.0.0.1:8000")
        target = urlsplit(api_url)
        if (
            target.scheme not in {"http", "https"}
            or target.hostname not in {"api", "localhost", "127.0.0.1", "::1"}
            or target.username is not None
            or target.password is not None
            or target.path not in {"", "/"}
            or target.query
            or target.fragment
        ):
            raise ValueError("invalid private API URL")
        token = os.environ["DEEPNULL_READ_TOKEN"]
        if not token:
            raise ValueError("missing read token")
        with httpx.Client(
            base_url=api_url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=3.0,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            status = _get(client, "/v1/status")
            market = _get(client, "/v1/market/latest")
    except (KeyError, ValueError, httpx.InvalidURL):
        st.error("اتصال خصوصی API تنظیم نشده است.")
        return
    if status is None:
        st.warning("وضعیت فعلی سامانه در دسترس نیست.")
    data_mode = None if market is None else market.get("data_mode")
    if data_mode not in ("FIXTURE", "AUTHENTIC") or (
        status is not None and status.get("data_mode") != data_mode
    ):
        st.warning("منشأ دادهٔ بازار تأیید نشد؛ قیمت‌ها نمایش داده نمی‌شوند.")
        return
    if data_mode == "FIXTURE":
        st.warning("دادهٔ آزمایشی — به بازار واقعی مربوط نیست.")
    st.subheader("مشاهدات بازار")
    items = None if market is None else market.get("items")
    if not isinstance(items, list):
        st.warning("قیمت تأییدشده در دسترس نیست.")
        return
    for item in items:
        if not isinstance(item, dict):
            continue
        asset = str(item.get("asset_id", ""))
        if asset not in _LABELS:
            continue
        st.write(_LABELS[asset])
        price = item.get("price")
        if price is None:
            st.caption("داده موجود نیست")
            continue
        # P01 has no admitted authentic prices. Never show a fixture outside fixture mode.
        if (data_mode, item.get("status"), item.get("origin_kind")) != (
            "FIXTURE",
            "FIXTURE",
            "FIXTURE",
        ):
            st.caption("منشأ قیمت تأیید نشد")
            continue
        st.code(f"{price} {item.get('unit', '')}", language=None)
        st.text(f"{item.get('source_id', '')} · {item.get('event_at', '')}")
    st.caption("این صفحهٔ اولیه برای بررسی اتصال و دادهٔ آزمایشی است، نه توصیهٔ معاملاتی.")


if __name__ == "__main__":
    render()
