"""Offline synthetic provider-schema fixtures, never real financial records."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from random import Random

import pytest

from deepnull.collectors import archive
from deepnull.collectors.archive import (
    ArchiveCode,
    ArchiveError,
    parse_hesabdari_snapshot,
    parse_pricedb_history,
)
from deepnull.domain.assets import Asset, Unit
from deepnull.domain.observations import AvailabilityBasis, QuoteKind

_RECEIPT = datetime(2026, 12, 4, 10, 0, tzinfo=UTC)
_EVENT = datetime(2026, 12, 3, 5, 30, tzinfo=UTC)


def _encode(obj: object) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def _pricedb(*rows: dict[str, object]) -> bytes:
    return _encode(rows)


def _hesabdari(fetched: str, *items: tuple[str, str, str]) -> bytes:
    # Construct the synthetic numeric tokens verbatim, not binary floats.
    fields = ",".join(
        f'{json.dumps(symbol)}:{{"p":{number},"ts":{json.dumps(stamp)}}}'
        for symbol, number, stamp in items
    )
    return f'{{"items":{{{fields}}},"fetched":{json.dumps(fetched)}}}'.encode()


def test_pricedb_pins_observed_benchmark_event_and_unknown_availability() -> None:
    data = _pricedb(
        {"p": "۱۲٬۳۴۵", "ts": "2026-12-03 09:00:00", "h": "99,999", "l": "1"},
        {"p": "1,234", "ts": "2026-12-03 00:00:00"},
    )
    digest = sha256(data).hexdigest()
    result = parse_pricedb_history(
        data, symbol="geram18", received_at=_RECEIPT, expected_sha256=digest
    )
    assert result.received_at == _RECEIPT
    assert (result.source_id, result.source_group, result.schema_version) == (
        "pricedb",
        "tgju",
        "pricedb-tgju-hourly-json:v1",
    )
    assert (result.payload_sha256, result.payload_bytes) == (digest, len(data))
    assert (result.rows, result.marker_rows, result.dropped_rows) == (2, 1, 1)
    (quote,) = result.quotes
    assert quote.asset is Asset.GOLD_18K_IRR_PER_GRAM
    assert quote.provider_symbol == "geram18"
    assert quote.unit is Unit.IRR_PER_GRAM
    assert quote.price == quote.value == Decimal("12345")
    assert quote.event_at == _EVENT
    assert quote.event_key == "GOLD_18K_IRR_PER_GRAM:2026-12-03T05:30:00Z"
    assert quote.first_capture_at is None
    assert quote.basis is AvailabilityBasis.UNKNOWN
    assert quote.kind is QuoteKind.QUOTE


def test_pricedb_free_market_usd_no_toman_conversion_or_asset_reassignment() -> None:
    result = parse_pricedb_history(
        _pricedb({"p": "12,345", "ts": "2026-12-03T09:00:00.004"}),
        symbol="price_dollar_rl",
        received_at=_RECEIPT,
    )
    (quote,) = result.quotes
    assert quote.asset is Asset.USD_IRR_FREE
    assert quote.unit is Unit.IRR_PER_USD
    assert quote.price == Decimal("12345")
    assert quote.event_at == _EVENT + timedelta(milliseconds=4)


def test_pricedb_closed_open_window_conflict_quarantine_and_deterministic_sort() -> None:
    records: list[dict[str, object]] = [
        {"p": "9001", "ts": "2026-12-03 08:59:59"},
        {"p": "9002", "ts": "2026-12-03 09:00:00"},
        {"p": "9,002", "ts": "2026-12-03T09:00:00.000"},
        {"p": "9003", "ts": "2026-12-03 09:30:00"},
        {"p": "9,003", "ts": "2026-12-03T09:30:00.0"},
        {"p": "9004", "ts": "2026-12-03 09:30:00"},
        {"p": "9005", "ts": "2026-12-03 10:00:00"},
        {"p": "9006", "ts": "2026-12-03 11:00:00"},
    ]
    first_payload = _pricedb(*records)

    def parse(payload: bytes) -> archive.ArchiveBatch:
        return parse_pricedb_history(
            payload,
            symbol="geram18",
            received_at=_RECEIPT,
            start_at=_EVENT,
            end_at=_EVENT + timedelta(hours=2),
        )

    first = parse(first_payload)
    Random(7).shuffle(records)
    second = parse(_pricedb(*records))
    assert first.quotes == second.quotes
    assert first.payload_sha256 != second.payload_sha256
    assert [row.value for row in first.quotes] == [Decimal(9002), Decimal(9005)]
    assert first.out_of_window_rows == 2
    assert first.duplicate_rows == 1
    assert first.conflict_rows == 3
    assert first.conflict_event_keys == ("GOLD_18K_IRR_PER_GRAM:2026-12-03T06:00:00Z",)
    assert first.dropped_rows == 6


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        (b"\x80", ArchiveCode.MALFORMED_JSON),
        (b"[", ArchiveCode.MALFORMED_JSON),
        (b"[" * 1500 + b"]" * 1500, ArchiveCode.MALFORMED_JSON),
        (b"[NaN]", ArchiveCode.MALFORMED_JSON),
        (b"[" + b"1" * 65 + b"]", ArchiveCode.MALFORMED_JSON),
        (b'{"items":[],"items":[]}', ArchiveCode.MALFORMED_JSON),
        (b'[{"p":"10","ts":"2026-12-03 09:00:00","p":"20"}]', ArchiveCode.MALFORMED_JSON),
        (b'{"data":[]}', ArchiveCode.SCHEMA_MISMATCH),
        (b"[true]", ArchiveCode.SCHEMA_MISMATCH),
        (b'[{"p":"10"}]', ArchiveCode.INVALID_TIME),
        (b'[{"ts":"2026-12-03 09:00:00"}]', ArchiveCode.INVALID_PRICE),
        (b'[{"p":"99","ts":"2026-12-03"}]', ArchiveCode.INVALID_TIME),
        (b'[{"p":"99","ts":"2026-12-03 09:00:00Z"}]', ArchiveCode.INVALID_TIME),
        (b'[{"p":"99","ts":"2026-02-31 09:00:00"}]', ArchiveCode.INVALID_TIME),
        (b'[{"p":"99","ts":"2026-12-05 09:00:00"}]', ArchiveCode.FUTURE_EVENT),
        (b'[{"p":"123,4","ts":"2026-12-03 09:00:00"}]', ArchiveCode.INVALID_PRICE),
        (b'[{"p":5.2,"ts":"2026-12-03 09:00:00"}]', ArchiveCode.INVALID_PRICE),
        (b'[{"p":"0","ts":"2026-12-03 09:00:00"}]', ArchiveCode.INVALID_PRICE),
        (b'[{"p":"100000000000000000000","ts":"2026-12-03 09:00:00"}]', ArchiveCode.INVALID_PRICE),
    ],
)
def test_invalid_archive_never_returns_partial_market_data(
    payload: bytes, code: ArchiveCode
) -> None:
    with pytest.raises(ArchiveError) as err:
        parse_pricedb_history(payload, symbol="geram18", received_at=_RECEIPT)
    assert err.value.code is code
    assert str(err.value) == code.value


def test_bounded_payload_and_row_count(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(archive, "MAX_PAYLOAD_BYTES", 20)
    with pytest.raises(ArchiveError, match="SIZE_LIMIT"):
        parse_pricedb_history(b" " * 21, received_at=_RECEIPT, symbol="geram18")
    monkeypatch.setattr(archive, "MAX_ARCHIVE_ROWS", 2)
    with pytest.raises(ArchiveError, match="ROW_LIMIT"):
        parse_pricedb_history(b"[{},{},{}]", received_at=_RECEIPT, symbol="geram18")


def test_unknown_signed_or_ambiguous_units_and_windows_fail_closed() -> None:
    for wrong_symbol in ("gold-18k", "USDTTMN", "ons"):
        with pytest.raises(ArchiveError, match="UNKNOWN_SYMBOL_OR_UNIT"):
            parse_pricedb_history(b"[]", received_at=_RECEIPT, symbol=wrong_symbol)
    for wrong_digest in ("a" * 64, sha256(b"[]").hexdigest().upper()):
        with pytest.raises(ArchiveError, match="DIGEST_MISMATCH"):
            parse_pricedb_history(
                b"[]", received_at=_RECEIPT, symbol="geram18", expected_sha256=wrong_digest
            )
    for received, start, end in (
        (_RECEIPT.replace(tzinfo=None), None, None),
        (_RECEIPT, _EVENT, _EVENT),
        (_RECEIPT, _RECEIPT + timedelta(seconds=1), None),
    ):
        with pytest.raises(ArchiveError, match="INVALID_WINDOW"):
            parse_pricedb_history(
                b"[]", received_at=received, symbol="geram18", start_at=start, end_at=end
            )


def test_hesabdari_separates_quote_capture_commit_and_local_receipt() -> None:
    payload = _hesabdari(
        "2026-12-03T06:01:07Z",
        ("geram18", "1234.0", "2026-12-03 09:00:00"),
        ("price_dollar_rl", "456.42", "2026-12-03 09:30:00"),
        ("ons", "42.1", "2026-12-03 09:30:00"),
    )
    commit_at = datetime(2026, 12, 3, 6, 3, tzinfo=UTC)
    result = parse_hesabdari_snapshot(
        payload,
        received_at=_RECEIPT,
        snapshot_commit_at=commit_at,
        snapshot_commit="b" * 40,
    )
    gold, usd = result.quotes
    assert (gold.asset, gold.event_at, gold.value, gold.unit) == (
        Asset.GOLD_18K_IRR_PER_GRAM,
        _EVENT,
        Decimal("1234"),
        Unit.IRR_PER_GRAM,
    )
    assert (usd.asset, usd.event_at, usd.value, usd.unit) == (
        Asset.USD_IRR_FREE,
        _EVENT + timedelta(minutes=30),
        Decimal("456.42"),
        Unit.IRR_PER_USD,
    )
    assert (result.snapshot_commit_at, result.snapshot_commit, result.received_at) == (
        commit_at,
        "b" * 40,
        _RECEIPT,
    )
    assert gold.first_capture_at == usd.first_capture_at == result.snapshot_fetched_at
    assert result.snapshot_fetched_at == datetime(2026, 12, 3, 6, 1, 7, tzinfo=UTC)
    assert gold.basis is usd.basis is AvailabilityBasis.UNKNOWN
    assert result.source_id == "hesabdari" and result.source_group == "tgju"
    assert result.rows == 2 and result.missing_symbols == ()


def test_hesabdari_stale_repeats_are_not_new_revisions_and_absent_fx_is_explicit() -> None:
    first_data = _hesabdari("2026-12-03T06:01:07Z", ("geram18", "100.1000", "2026-12-03 09:00:00"))
    later_data = _hesabdari("2026-12-03T07:01:07Z", ("geram18", "100.1", "2026-12-03 09:00:00"))
    first = parse_hesabdari_snapshot(first_data, received_at=_RECEIPT)
    later = parse_hesabdari_snapshot(later_data, received_at=_RECEIPT)
    assert first.payload_sha256 != later.payload_sha256
    assert first.missing_symbols == later.missing_symbols == ("price_dollar_rl",)
    assert first.quotes[0].event_at == later.quotes[0].event_at
    assert first.quotes[0].first_capture_at != later.quotes[0].first_capture_at
    assert first.quotes[0].payload_hash == later.quotes[0].payload_hash


def test_hesabdari_refuses_invalid_capture_relationship_and_commit() -> None:
    item = ("geram18", "12", "2026-12-03 09:00:00")
    with pytest.raises(ArchiveError, match="FUTURE_EVENT"):
        parse_hesabdari_snapshot(_hesabdari("2026-12-03T05:29:59Z", item), received_at=_RECEIPT)
    with pytest.raises(ArchiveError, match="INVALID_TIME"):
        parse_hesabdari_snapshot(_hesabdari("2026-12-03T09:00:03", item), received_at=_RECEIPT)
    data = _hesabdari("2026-12-03T05:30:01Z", item)
    for commit, commit_at in (
        ("a" * 40, None),
        (None, _RECEIPT),
        ("HEAD", _RECEIPT),
        ("a" * 40, _EVENT),
        ("a" * 40, _RECEIPT + timedelta(seconds=1)),
        ("a" * 40, _RECEIPT.replace(tzinfo=None)),
    ):
        with pytest.raises(ArchiveError, match="INVALID_SNAPSHOT"):
            parse_hesabdari_snapshot(
                data, received_at=_RECEIPT, snapshot_commit=commit, snapshot_commit_at=commit_at
            )
    with pytest.raises(ArchiveError, match="SCHEMA_MISMATCH"):
        parse_hesabdari_snapshot(
            _hesabdari("2026-12-03T05:30:01Z", ("ons", "12", "2026-12-03 09:00:00")),
            received_at=_RECEIPT,
        )


def _sb(
    points: str,
    *,
    range_: str = "24h",
    grain: str = "tick",
    unit: str = "USD per troy ounce",
    metal: str = "XAU",
    source: str = "Standard Bullion",
) -> bytes:
    return (
        f'{{"points":{points},"range":{json.dumps(range_)},"grain":{json.dumps(grain)},'
        f'"unit":{json.dumps(unit)},"metal":{json.dumps(metal)},"source":{json.dumps(source)}}}'
    ).encode()


def test_standard_bullion_is_exact_indicative_quote_no_bar_or_trade() -> None:
    payload = _sb(
        '[{"t":"2026-12-03T05:30:00Z","price":23.1234567890},'
        '{"t":"2026-12-03T05:30:00+00:00","price":23.123456789},'
        '{"t":"2026-12-03T05:45:00.001Z","price":25}]'
    )
    batch = archive.parse_standard_bullion_history(
        payload, received_at=_RECEIPT, expected_sha256=sha256(payload).hexdigest()
    )
    assert batch.source_id == batch.source_group == "standard-bullion"
    assert batch.rows == 3 and batch.duplicate_rows == batch.dropped_rows == 1
    first, second = batch.quotes
    assert (first.asset, first.unit, first.kind, first.basis) == (
        Asset.XAUUSD_USD_PER_TROY_OZ,
        Unit.USD_PER_TROY_OZ,
        QuoteKind.QUOTE,
        AvailabilityBasis.UNKNOWN,
    )
    assert first.value == first.price == Decimal("23.123456789")
    assert first.event_at == _EVENT
    assert second.event_at == _EVENT + timedelta(minutes=15, milliseconds=1)
    assert first.first_capture_at is None


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        (_sb("[]", unit="USD per gram"), ArchiveCode.UNKNOWN_SYMBOL_OR_UNIT),
        (_sb("[]", metal="XAG"), ArchiveCode.UNKNOWN_SYMBOL_OR_UNIT),
        (_sb("[]", source="other"), ArchiveCode.SCHEMA_MISMATCH),
        (_sb("[]", grain="hourly"), ArchiveCode.SCHEMA_MISMATCH),
        (_sb("[]", range_="1y"), ArchiveCode.SCHEMA_MISMATCH),
        (_sb("{}"), ArchiveCode.SCHEMA_MISMATCH),
        (_sb('[{"price":42,"t":"2026-12-03T05:30:00Z","volume":9}]'), ArchiveCode.SCHEMA_MISMATCH),
        (_sb('[{"price":42,"t":"2026-12-03T09:00:00+03:30"}]'), ArchiveCode.INVALID_TIME),
        (_sb('[{"price":"42","t":"2026-12-03T05:30:00Z"}]'), ArchiveCode.INVALID_PRICE),
        (_sb('[{"price":1e-12,"t":"2026-12-03T05:30:00Z"}]'), ArchiveCode.INVALID_PRICE),
    ],
)
def test_standard_bullion_units_source_timestamps_and_shape_fail_closed(
    payload: bytes, code: ArchiveCode
) -> None:
    with pytest.raises(ArchiveError) as err:
        archive.parse_standard_bullion_history(payload, received_at=_RECEIPT)
    assert err.value.code is code


def test_json_structure_guard_counts_only_unquoted_delimiters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(archive, "_MAX_JSON_DELIMITERS", 7)
    safe = _pricedb({"p": "12", "ts": "2026-12-03 09:00:00", "h": '"' + "[" * 100})
    assert len(parse_pricedb_history(safe, received_at=_RECEIPT, symbol="geram18").quotes) == 1
    with pytest.raises(ArchiveError, match="ROW_LIMIT"):
        parse_pricedb_history(b"[0,1,2,3,4,5,6,7,8]", received_at=_RECEIPT, symbol="geram18")


def test_provider_exponent_too_large_is_sanitized() -> None:
    data = _sb('[{"price":1e123456789012345678901234567890,"t":"2026-12-03T05:30:00Z"}]')
    with pytest.raises(ArchiveError, match="MALFORMED_JSON"):
        archive.parse_standard_bullion_history(data, received_at=_RECEIPT)


def test_archive_rejects_unknown_implicit_unit_change_even_for_kept_shape() -> None:
    data = _pricedb({"p": "12", "ts": "2026-12-03 09:00:00", "unit": "TMN_PER_GRAM"})
    with pytest.raises(ArchiveError, match="SCHEMA_MISMATCH"):
        parse_pricedb_history(data, received_at=_RECEIPT, symbol="geram18")
