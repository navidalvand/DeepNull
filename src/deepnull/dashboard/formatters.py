"""Exact financial and civil-time display at the private dashboard boundary."""

from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal, InvalidOperation

import streamlit as st

from deepnull.clock import TEHRAN
from deepnull.domain.assets import Asset, Unit, canonical_unit, irr_to_toman, positive_price

_TOMAN: Mapping[Unit, Unit] = {
    Unit.IRR_PER_GRAM: Unit.TMN_PER_GRAM,
    Unit.IRR_PER_USD: Unit.TMN_PER_USD,
    Unit.IRR_PER_USDT: Unit.TMN_PER_USDT,
}
_UNKNOWN = "نامشخص"


def tehran(when: datetime) -> str:
    return when.astimezone(TEHRAN).isoformat(sep=" ")


def time_field(label: str, when: datetime | None) -> None:
    st.caption(label)
    if when is None:
        st.text(_UNKNOWN)
    else:
        st.code(tehran(when), language=None, wrap_lines=True)


def display_money(raw: str, unit: Unit, asset: Asset, *, in_toman: bool) -> tuple[Decimal, Unit]:
    if len(raw) > 48 or unit is not canonical_unit(asset):
        raise ValueError("unexpected quote representation")
    try:
        value = positive_price(Decimal(raw))
    except InvalidOperation:
        raise ValueError("invalid Decimal price") from None
    if in_toman and unit in _TOMAN:
        value, unit = irr_to_toman(value), _TOMAN[unit]
    return value, unit


def amount(raw: str, unit: Unit, asset: Asset, *, in_toman: bool) -> str:
    value, display_unit = display_money(raw, unit, asset, in_toman=in_toman)
    return f"{value:,f} {display_unit.value}"
