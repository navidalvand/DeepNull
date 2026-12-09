"""Offline v1 NerkhAra average preview; never an admitted market observation.

Only a bounded documented single-item response is understood. No endpoint is
fetched or consumed, no upstream timestamp or rights are inferred, and this
projection intentionally has no canonical asset, event time or availability.
"""

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from hashlib import sha256
from typing import Final, Literal, cast

from deepnull.domain.assets import positive_price, toman_to_irr

NerkhAraSymbol = Literal["usd", "gold-18k"]
MAX_PREVIEW_BYTES: Final = 8192
MAX_DESCRIBED_SOURCES: Final = 64
_MAX_JSON_DEPTH: Final = 4
_SOURCE: Final = "nerkhara"
_SCHEMA: Final = "nerkhara/v1"
_FAMILIES: Final = {"usd": "currency", "gold-18k": "gold"}
_ROOT: Final = frozenset({"api", "generated_utc", "item"})
_ROOT_OPTIONAL: Final = frozenset({"attribution", "documentation"})
_ITEM: Final = frozenset(
    {
        "id",
        "family",
        "name",
        "unit",
        "price",
        "price_irt",
        "change_pct",
        "low_24h",
        "high_24h",
        "spread_pct",
        "sources",
        "method",
        "as_of",
        "updated_utc",
        "stale",
        "page",
        "history",
    }
)
_LOCALES: Final = frozenset({"en", "fa"})
_HISTORY: Final = frozenset({"json", "csv", "first", "last"})
_PROVIDER_SECONDS = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}")
_INTEGER = re.compile(r"-?(?:0|[1-9][0-9]{0,28})")
_FIXED_POINT = re.compile(r"-?(?:0|[1-9][0-9]{0,28})\.[0-9]{1,24}")
_SHA256 = re.compile(r"[0-9a-f]{64}")


class PreviewCode(StrEnum):
    SIZE_LIMIT = "SIZE_LIMIT"
    INVALID_JSON = "INVALID_JSON"
    DIGEST_MISMATCH = "DIGEST_MISMATCH"
    UNSUPPORTED_SCHEMA = "UNSUPPORTED_SCHEMA"
    WRONG_SYMBOL = "WRONG_SYMBOL"
    WRONG_UNIT = "WRONG_UNIT"
    UNSUPPORTED_METHOD = "UNSUPPORTED_METHOD"
    INVALID_SOURCE_COUNT = "INVALID_SOURCE_COUNT"
    INVALID_CLOCK = "INVALID_CLOCK"
    INVALID_PRICE = "INVALID_PRICE"


class PreviewError(ValueError):
    """Sanitized code only; callers should never log the input body."""

    def __init__(self, code: PreviewCode) -> None:
        self.code = code
        super().__init__(code.value)


@dataclass(frozen=True, slots=True)
class NerkhAraPreview:
    """An indicative provider aggregate, not a feature, target or independent source.

    An unchanged reading digest does not attest unchanged upstream inputs. A
    changed digest at the same provider-read time does not establish an upstream
    revision or which value is authoritative. The exact payload digest also
    differs for new delivery metadata or JSON formatting alone. Never
    deduplicate delivery/quality changes by this reading digest: it deliberately
    excludes the stale claim, generation time and caller inspection time.
    """

    provider_symbol: NerkhAraSymbol
    indicative_value_irt: Decimal
    indicative_value_irr: Decimal
    provider_read_at: datetime
    provider_generated_at: datetime
    caller_inspected_at: datetime
    provider_stale: bool
    provider_described_sources: int
    payload_sha256: str
    reading_sha256: str
    source_id: Literal["nerkhara"] = field(default=_SOURCE, init=False)
    schema_version: Literal["nerkhara/v1"] = field(default=_SCHEMA, init=False)
    admission: Literal["NOT_ADMITTED"] = field(default="NOT_ADMITTED", init=False)
    kind: Literal["AUXILIARY_INDICATIVE"] = field(default="AUXILIARY_INDICATIVE", init=False)
    method: Literal["average"] = field(default="average", init=False)


def _guard_depth(body: str) -> None:
    # Bound nesting independently from the process's Python recursion limit.
    depth = 0
    quoted = escaped = False
    for char in body:
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "{[":
            depth += 1
            if depth > _MAX_JSON_DEPTH:
                raise PreviewError(PreviewCode.INVALID_JSON)
        elif char in "}]":
            depth -= 1
            if depth < 0:
                raise PreviewError(PreviewCode.INVALID_JSON)


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise PreviewError(PreviewCode.INVALID_JSON)
        result[key] = value
    return result


def _integer(raw: str) -> int:
    if _INTEGER.fullmatch(raw) is None:
        raise PreviewError(PreviewCode.INVALID_JSON)
    return int(raw)


def _decimal(raw: str) -> Decimal:
    if _FIXED_POINT.fullmatch(raw) is None:
        raise PreviewError(PreviewCode.INVALID_JSON)
    return Decimal(raw)


def _constant(_: str) -> None:
    raise PreviewError(PreviewCode.INVALID_JSON)


def _shape(
    value: object, keys: frozenset[str], *, optional: frozenset[str] = frozenset()
) -> dict[str, object]:
    if not isinstance(value, dict) or not keys <= value.keys() <= keys | optional:
        raise PreviewError(PreviewCode.UNSUPPORTED_SCHEMA)
    return cast(dict[str, object], value)


def _discard_display_fields(item: dict[str, object]) -> None:
    # Plain bounded shape validation only: none of these texts/paths are
    # returned, resolved, fetched, logged or otherwise used.
    name = _shape(item["name"], _LOCALES)
    labels = [name["en"], name["fa"]]
    if item["page"] is not None:
        page = _shape(item["page"], _LOCALES)
        labels.extend((page["en"], page["fa"]))
    if item["history"] is not None:
        history = _shape(item["history"], _HISTORY)
        labels.extend((history["json"], history["csv"]))
        for value in (history["first"], history["last"]):
            if value is not None and (not isinstance(value, str) or not 1 <= len(value) <= 32):
                raise PreviewError(PreviewCode.UNSUPPORTED_SCHEMA)
    if any(not isinstance(value, str) or not 1 <= len(value) <= 256 for value in labels):
        raise PreviewError(PreviewCode.UNSUPPORTED_SCHEMA)


def _number(value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int)):
        raise PreviewError(PreviewCode.INVALID_PRICE)
    return Decimal(value)


def _price(value: object) -> Decimal:
    number = _number(value)
    try:
        return positive_price(number)
    except ValueError:
        raise PreviewError(PreviewCode.INVALID_PRICE) from None


def _check_optional_numbers(item: dict[str, object]) -> None:
    low = _price(item["low_24h"]) if item["low_24h"] is not None else None
    high = _price(item["high_24h"]) if item["high_24h"] is not None else None
    if low is not None and high is not None and low > high:
        raise PreviewError(PreviewCode.INVALID_PRICE)
    for key in ("change_pct", "spread_pct"):
        value = item[key]
        if value is not None:
            number = _number(value)
            lower = -100 if key == "change_pct" else 0
            if not lower <= number <= 100_000:
                raise PreviewError(PreviewCode.INVALID_PRICE)


def _provider_stamp(value: object) -> datetime:
    # The v1 *_utc fields explicitly declare UTC despite no offset in their
    # documented wire format. This rule must never be reused for other fields.
    if not isinstance(value, str) or _PROVIDER_SECONDS.fullmatch(value) is None:
        raise PreviewError(PreviewCode.INVALID_CLOCK)
    try:
        return datetime.fromisoformat(value).replace(tzinfo=UTC)
    except ValueError:
        raise PreviewError(PreviewCode.INVALID_CLOCK) from None


def _fingerprint(symbol: NerkhAraSymbol, read_at: datetime, irr: Decimal, sources: int) -> str:
    price = format(irr, "f")
    if "." in price:
        price = price.rstrip("0").rstrip(".")
    stamp = read_at.isoformat()
    value = f"{_SOURCE}\n{_SCHEMA}\naverage\n{symbol}\n{stamp}\n{price}\n{sources}\n"
    return sha256(value.encode("ascii")).hexdigest()


def parse_nerkhara_preview(
    payload: bytes,
    *,
    expected_symbol: NerkhAraSymbol,
    inspected_at: datetime,
    expected_payload_sha256: str | None = None,
) -> NerkhAraPreview:
    """Parse only fictional/offline inputs; do not make admission or rights decisions.

    inspected_at is an explicit caller-supplied UTC bound on the preview, not
    authenticated receipt or first availability. A hash pin verifies bytes
    only and cannot confer provider authenticity or authorized retention.
    """

    if type(payload) is not bytes or not 1 <= len(payload) <= MAX_PREVIEW_BYTES:
        raise PreviewError(PreviewCode.SIZE_LIMIT)
    digest = sha256(payload).hexdigest()
    if expected_payload_sha256 is not None and (
        not isinstance(expected_payload_sha256, str)
        or _SHA256.fullmatch(expected_payload_sha256) is None
        or digest != expected_payload_sha256
    ):
        raise PreviewError(PreviewCode.DIGEST_MISMATCH)
    if type(expected_symbol) is not str or expected_symbol not in _FAMILIES:
        raise PreviewError(PreviewCode.WRONG_SYMBOL)
    if not isinstance(inspected_at, datetime) or inspected_at.utcoffset() != timedelta(0):
        raise PreviewError(PreviewCode.INVALID_CLOCK)
    try:
        body = payload.decode("utf-8")
        _guard_depth(body)
        decoded: object = json.loads(
            body,
            object_pairs_hook=_unique_pairs,
            parse_int=_integer,
            parse_float=_decimal,
            parse_constant=_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise PreviewError(PreviewCode.INVALID_JSON) from None
    root = _shape(decoded, _ROOT, optional=_ROOT_OPTIONAL)
    for key in root.keys() & _ROOT_OPTIONAL:
        value = root[key]
        if not isinstance(value, str) or not 1 <= len(value) <= 1024:
            raise PreviewError(PreviewCode.UNSUPPORTED_SCHEMA)
    if root["api"] != _SCHEMA:
        raise PreviewError(PreviewCode.UNSUPPORTED_SCHEMA)
    item = _shape(root["item"], _ITEM)
    if item["id"] != expected_symbol or item["family"] != _FAMILIES[expected_symbol]:
        raise PreviewError(PreviewCode.WRONG_SYMBOL)
    if item["unit"] != "IRT" or item["price_irt"] is not None:
        raise PreviewError(PreviewCode.WRONG_UNIT)
    if item["method"] != "average" or item["as_of"] is not None:
        raise PreviewError(PreviewCode.UNSUPPORTED_METHOD)
    sources = item["sources"]
    if type(sources) is not int or not 2 <= sources <= MAX_DESCRIBED_SOURCES:
        raise PreviewError(PreviewCode.INVALID_SOURCE_COUNT)
    stale = item["stale"]
    if not isinstance(stale, bool):
        raise PreviewError(PreviewCode.UNSUPPORTED_SCHEMA)
    read_at = _provider_stamp(item["updated_utc"])
    generated_at = _provider_stamp(root["generated_utc"])
    if not read_at <= generated_at <= inspected_at:
        raise PreviewError(PreviewCode.INVALID_CLOCK)
    _discard_display_fields(item)
    _check_optional_numbers(item)
    irt = _price(item["price"])
    irr = _price(toman_to_irr(irt))
    return NerkhAraPreview(
        provider_symbol=expected_symbol,
        indicative_value_irt=irt,
        indicative_value_irr=irr,
        provider_read_at=read_at,
        provider_generated_at=generated_at,
        caller_inspected_at=inspected_at.astimezone(UTC),
        provider_stale=stale,
        provider_described_sources=sources,
        payload_sha256=digest,
        reading_sha256=_fingerprint(expected_symbol, read_at, irr, sources),
    )
