"""Fictional v1 wire examples only; never use licensed/live payloads here."""

import json
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal, localcontext
from hashlib import sha256
from typing import cast

import pytest

from deepnull.collectors.nerkhara_preview import (
    MAX_PREVIEW_BYTES,
    NerkhAraSymbol,
    PreviewCode,
    PreviewError,
    parse_nerkhara_preview,
)

_INSPECTED = datetime(2035, 5, 7, 12, 9, tzinfo=UTC)
_READ = datetime(2035, 5, 7, 12, 6, 40, tzinfo=UTC)
_GENERATED = datetime(2035, 5, 7, 12, 8, 21, tzinfo=UTC)


def _fake(
    *, symbol: NerkhAraSymbol = "usd", **overrides: object
) -> tuple[dict[str, object], dict[str, object]]:
    item: dict[str, object] = {
        "id": symbol,
        "family": "currency" if symbol == "usd" else "gold",
        "name": {"en": "Fictional symbol", "fa": "نمونه"},
        "unit": "IRT",
        "price": 123,
        "price_irt": None,
        "change_pct": None,
        "low_24h": None,
        "high_24h": None,
        "spread_pct": None,
        "sources": 2,
        "method": "average",
        "as_of": None,
        "updated_utc": "2035-05-07T12:06:40",
        "stale": False,
        "page": {"en": "/fake-en", "fa": "/fake-fa"},
        "history": {"json": "/fake.json", "csv": "/fake.csv", "first": None, "last": None},
    }
    item.update(overrides)
    return {
        "api": "nerkhara/v1",
        "generated_utc": "2035-05-07T12:08:21",
        "item": item,
    }, item


def _wire(root: dict[str, object]) -> bytes:
    return json.dumps(root, ensure_ascii=False).encode("utf-8")


@pytest.mark.parametrize("symbol", ["usd", "gold-18k"])
def test_preview_is_exact_but_exposes_no_canonical_or_lineage_authority(symbol: NerkhAraSymbol):
    root, item = _fake(symbol=symbol)
    root["attribution"] = 'Fictional escaped "quote" and \\ with ignored [[[[[[ brackets'
    root["documentation"] = "https://example.invalid/do-not-follow"
    item["history"] = {
        "json": "file:///ignored",
        "csv": "https://example.invalid/ignored",
        "first": "2035-05-01",
        "last": "2035-05-06",
    }
    raw = _wire(root).replace(b'"price": 123,', b'"price": 12345678901234567.000321,')
    digest = sha256(raw).hexdigest()
    with localcontext() as context:
        context.prec = 3  # parsing and scale conversion must not round ambient-context digits
        preview = parse_nerkhara_preview(
            raw, expected_symbol=symbol, inspected_at=_INSPECTED, expected_payload_sha256=digest
        )
    assert preview.provider_symbol == symbol
    assert preview.source_id == "nerkhara"
    assert preview.schema_version == "nerkhara/v1"
    assert preview.admission == "NOT_ADMITTED"
    assert preview.kind == "AUXILIARY_INDICATIVE"
    assert preview.indicative_value_irt == Decimal("12345678901234567.000321")
    assert preview.indicative_value_irr == Decimal("123456789012345670.00321")
    assert preview.provider_read_at == _READ
    assert preview.provider_generated_at == _GENERATED
    assert preview.caller_inspected_at == _INSPECTED
    assert preview.provider_stale is False
    assert preview.provider_described_sources == 2  # count, not independent sources
    assert preview.payload_sha256 == digest
    assert len(preview.reading_sha256) == 64
    for name in (
        "asset",
        "event_at",
        "available_at",
        "first_capture_at",
        "source_group",
        "attribution",
        "history",
        "page",
        "price",
        "payload",
        "independent_source_count",
    ):
        assert not hasattr(preview, name)
    assert "example.invalid" not in repr(preview)
    assert "file:///" not in repr(preview)


def test_same_provider_read_time_is_not_ordering_or_upstream_revision_authority():
    root, item = _fake()
    first = parse_nerkhara_preview(_wire(root), expected_symbol="usd", inspected_at=_INSPECTED)
    item["stale"] = True
    root["generated_utc"] = "2035-05-07T12:09:00"
    reshaped = _wire(root).replace(b'"price": 123,', b'"price": 123.000000,')
    same = parse_nerkhara_preview(reshaped, expected_symbol="usd", inspected_at=_INSPECTED)
    assert first.payload_sha256 != same.payload_sha256
    assert first.reading_sha256 == same.reading_sha256
    assert same.provider_stale is True
    assert same.provider_read_at == first.provider_read_at
    for edit, value in (("price", 124), ("sources", 3)):
        before = item[edit]
        item[edit] = value
        disagreeing = parse_nerkhara_preview(
            _wire(root), expected_symbol="usd", inspected_at=_INSPECTED
        )
        assert disagreeing.provider_read_at == first.provider_read_at
        assert disagreeing.reading_sha256 != first.reading_sha256
        item[edit] = before
    item["updated_utc"] = "2035-05-07T12:09:00"
    next_read = parse_nerkhara_preview(_wire(root), expected_symbol="usd", inspected_at=_INSPECTED)
    assert next_read.provider_read_at == next_read.provider_generated_at == _INSPECTED
    assert next_read.reading_sha256 != first.reading_sha256


@pytest.mark.parametrize(
    ("item_fields", "code"),
    [
        ({"id": "gold-18k"}, PreviewCode.WRONG_SYMBOL),
        ({"family": "gold"}, PreviewCode.WRONG_SYMBOL),
        ({"unit": "IRR"}, PreviewCode.WRONG_UNIT),
        ({"unit": "irt"}, PreviewCode.WRONG_UNIT),
        ({"unit": "USD"}, PreviewCode.WRONG_UNIT),
        ({"unit": "TMN"}, PreviewCode.WRONG_UNIT),
        ({"price_irt": 123}, PreviewCode.WRONG_UNIT),
        ({"method": "lead"}, PreviewCode.UNSUPPORTED_METHOD),
        ({"method": "derived"}, PreviewCode.UNSUPPORTED_METHOD),
        ({"method": "volume-weighted"}, PreviewCode.UNSUPPORTED_METHOD),
        ({"method": "published"}, PreviewCode.UNSUPPORTED_METHOD),
        ({"method": "invented"}, PreviewCode.UNSUPPORTED_METHOD),
        ({"as_of": "2035-05-07"}, PreviewCode.UNSUPPORTED_METHOD),
        ({"sources": True}, PreviewCode.INVALID_SOURCE_COUNT),
        ({"sources": 2.0}, PreviewCode.INVALID_SOURCE_COUNT),
        ({"sources": "2"}, PreviewCode.INVALID_SOURCE_COUNT),
        ({"sources": 1}, PreviewCode.INVALID_SOURCE_COUNT),
        ({"sources": 0}, PreviewCode.INVALID_SOURCE_COUNT),
        ({"sources": -1}, PreviewCode.INVALID_SOURCE_COUNT),
        ({"sources": 65}, PreviewCode.INVALID_SOURCE_COUNT),
        ({"stale": 0}, PreviewCode.UNSUPPORTED_SCHEMA),
        ({"stale": "false"}, PreviewCode.UNSUPPORTED_SCHEMA),
        ({"stale": None}, PreviewCode.UNSUPPORTED_SCHEMA),
        ({"price": -1}, PreviewCode.INVALID_PRICE),
        ({"price": 0}, PreviewCode.INVALID_PRICE),
        ({"price": True}, PreviewCode.INVALID_PRICE),
        ({"price": None}, PreviewCode.INVALID_PRICE),
        ({"price": "123"}, PreviewCode.INVALID_PRICE),
        ({"price": 10**19}, PreviewCode.INVALID_PRICE),  # IRT fits; converted IRR overflows
        ({"price": 10**20}, PreviewCode.INVALID_PRICE),
        ({"low_24h": -1}, PreviewCode.INVALID_PRICE),
        ({"low_24h": 4, "high_24h": 3}, PreviewCode.INVALID_PRICE),
        ({"spread_pct": -1}, PreviewCode.INVALID_PRICE),
        ({"change_pct": -101}, PreviewCode.INVALID_PRICE),
        ({"spread_pct": 100001}, PreviewCode.INVALID_PRICE),
        ({"page": {"en": "present"}}, PreviewCode.UNSUPPORTED_SCHEMA),
        ({"name": {"en": {}, "fa": "name"}}, PreviewCode.UNSUPPORTED_SCHEMA),
        ({"name": {"en": "", "fa": "name"}}, PreviewCode.UNSUPPORTED_SCHEMA),
        ({"name": {"en": "x" * 257, "fa": "name"}}, PreviewCode.UNSUPPORTED_SCHEMA),
        (
            {"history": {"json": "/x", "csv": "/x", "first": [], "last": None}},
            PreviewCode.UNSUPPORTED_SCHEMA,
        ),
        ({"secret": "not raw retained"}, PreviewCode.UNSUPPORTED_SCHEMA),
    ],
)
def test_wrong_shape_unit_method_scope_or_prices_fail_closed(
    item_fields: dict[str, object], code: PreviewCode
):
    root, _ = _fake(**item_fields)
    with pytest.raises(PreviewError, match=f"^{code.value}$") as error:
        parse_nerkhara_preview(_wire(root), expected_symbol="usd", inspected_at=_INSPECTED)
    assert error.value.code is code


@pytest.mark.parametrize(
    "stamp",
    [
        "2035-05-07",
        "2035-05-07T12:06",
        "2035-05-07 12:06:40",
        "2035-05-07T12:06:40.001",
        "2035-05-07T12:06:40+03:30",
        "2035-05-07T12:06:40-00:00",
        "2035-05-07T12:06:40Z",
        "2035-05-07T12:06:40+00:00",
        "2035-02-29T12:06:40",
        "2035-05-07T12:07:60",
        "۲۰۳۵-05-07T12:06:40",
        "2035-05-07T12:08:22",
        1423021191,
        None,
    ],
)
def test_only_documented_utc_wire_fields_accepted_and_not_after_generation(stamp: object):
    root, _ = _fake(updated_utc=stamp)
    with pytest.raises(PreviewError, match=r"^INVALID_CLOCK$"):
        parse_nerkhara_preview(_wire(root), expected_symbol="usd", inspected_at=_INSPECTED)


def test_caller_clock_fixed_to_explicit_utc_and_no_future_generation():
    root, _ = _fake()
    for clock in (
        _INSPECTED.replace(tzinfo=None),
        _INSPECTED.astimezone(timezone(timedelta(hours=3, minutes=30))),
        _GENERATED - timedelta(microseconds=1),
        cast(datetime, None),
    ):
        with pytest.raises(PreviewError, match=r"^INVALID_CLOCK$"):
            parse_nerkhara_preview(_wire(root), expected_symbol="usd", inspected_at=clock)
    with pytest.raises(PreviewError, match=r"^WRONG_SYMBOL$"):
        parse_nerkhara_preview(
            _wire(root), expected_symbol=cast(NerkhAraSymbol, "xau"), inspected_at=_INSPECTED
        )
    # Equality at a trusted caller cutoff is permissible (not an availability claim).
    parse_nerkhara_preview(_wire(root), expected_symbol="usd", inspected_at=_GENERATED)


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (b"", PreviewCode.SIZE_LIMIT),
        (b" " * (MAX_PREVIEW_BYTES + 1), PreviewCode.SIZE_LIMIT),
        (b"\x00", PreviewCode.INVALID_JSON),
        (b"\xff", PreviewCode.INVALID_JSON),
        (b"\xef\xbb\xbf{}", PreviewCode.INVALID_JSON),
        (b'{"api":"nerkhara/v1","api":"secret"}', PreviewCode.INVALID_JSON),
        (b'{"x":{"\x61":2,"\\u0061":1}}', PreviewCode.INVALID_JSON),
        (b'{"x":NaN}', PreviewCode.INVALID_JSON),
        (b'{"x":Infinity}', PreviewCode.INVALID_JSON),
        (b'{"x":-Infinity}', PreviewCode.INVALID_JSON),
        (b'{"x":1e99999999}', PreviewCode.INVALID_JSON),
        (b'{"x":1e2}', PreviewCode.INVALID_JSON),
        (b'{"x":1.1234567890123456789012345}', PreviewCode.INVALID_JSON),
        (b'{"x":123456789012345678901234567890}', PreviewCode.INVALID_JSON),
        (b"[" * 2000 + b"]" * 2000, PreviewCode.INVALID_JSON),
        (b"}{}]", PreviewCode.INVALID_JSON),
        (b"[]", PreviewCode.UNSUPPORTED_SCHEMA),
        (b'{"api":"fake","generated_utc":null,"item":{}}', PreviewCode.UNSUPPORTED_SCHEMA),
    ],
)
def test_bounded_untrusted_json_failure_codes(body: bytes, code: PreviewCode):
    with pytest.raises(PreviewError, match=f"^{code.value}$"):
        parse_nerkhara_preview(body, expected_symbol="usd", inspected_at=_INSPECTED)


@pytest.mark.parametrize("token", [b"0.00000000001", b"0.000000000000", b"0.000000000001"])
def test_exact_price_capacity_underflow_fails_without_rounding(token: bytes):
    root, _ = _fake()
    raw = _wire(root).replace(b'"price": 123,', b'"price": ' + token + b",")
    with pytest.raises(PreviewError, match=r"^INVALID_PRICE$"):
        parse_nerkhara_preview(raw, expected_symbol="usd", inspected_at=_INSPECTED)


def test_known_optional_numbers_metadata_and_syntax_only_digest_pin():
    root, _ = _fake(
        low_24h=100,
        high_24h=140,
        spread_pct=0,
        change_pct=-1.05,
        sources=64,
        page=None,
        history=None,
    )
    parsed = parse_nerkhara_preview(_wire(root), expected_symbol="usd", inspected_at=_INSPECTED)
    assert parsed.provider_described_sources == 64
    for digest in ("0" * 64, "FOUND_SECRET", "A" * 64):
        with pytest.raises(PreviewError, match=r"^DIGEST_MISMATCH$"):
            parse_nerkhara_preview(
                _wire(root),
                expected_symbol="usd",
                inspected_at=_INSPECTED,
                expected_payload_sha256=digest,
            )
    for invalid in ("", "x" * 1025, {}):
        root["attribution"] = invalid
        with pytest.raises(PreviewError, match=r"^UNSUPPORTED_SCHEMA$"):
            parse_nerkhara_preview(_wire(root), expected_symbol="usd", inspected_at=_INSPECTED)
    root, item = _fake()
    del item["price"]
    with pytest.raises(PreviewError, match=r"^UNSUPPORTED_SCHEMA$"):
        parse_nerkhara_preview(_wire(root), expected_symbol="usd", inspected_at=_INSPECTED)
    root, _ = _fake()
    root["items"] = [root["item"]]
    with pytest.raises(PreviewError, match=r"^UNSUPPORTED_SCHEMA$"):
        parse_nerkhara_preview(_wire(root), expected_symbol="usd", inspected_at=_INSPECTED)
