"""Bounded offline source parsers. Successful parsing is not source admission."""

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, time
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from hashlib import sha256
from typing import Final

from deepnull.clock import TEHRAN, as_utc, parse_provider_time, utc_iso
from deepnull.domain.assets import Asset, Unit, canonical_price
from deepnull.domain.observations import AvailabilityBasis, QuoteKind

MAX_PAYLOAD_BYTES: Final = 4 * 1024 * 1024
MAX_ARCHIVE_ROWS: Final = 50_000
_TOKEN_LIMIT: Final = 64
_MAX_JSON_DEPTH: Final = 16
_MAX_JSON_DELIMITERS: Final = 500_000
_SHA256 = re.compile(r"[0-9a-f]{64}")
_GIT_HASH = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_GROUPED_WHOLE = re.compile(r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)")
_UTC_STAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)"
)
_LOCAL_STAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?"
)
_PRICE_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩٬", "01234567890123456789,")


class ArchiveCode(StrEnum):
    SIZE_LIMIT = "SIZE_LIMIT"
    ROW_LIMIT = "ROW_LIMIT"
    MALFORMED_JSON = "MALFORMED_JSON"
    DIGEST_MISMATCH = "DIGEST_MISMATCH"
    SCHEMA_MISMATCH = "SCHEMA_MISMATCH"
    UNKNOWN_SYMBOL_OR_UNIT = "UNKNOWN_SYMBOL_OR_UNIT"
    INVALID_TIME = "INVALID_TIME"
    INVALID_PRICE = "INVALID_PRICE"
    FUTURE_EVENT = "FUTURE_EVENT"
    INVALID_WINDOW = "INVALID_WINDOW"
    INVALID_SNAPSHOT = "INVALID_SNAPSHOT"


class ArchiveError(ValueError):
    """Sanitized failure; do not put untrusted data into logs or issue fields."""

    def __init__(self, code: ArchiveCode) -> None:
        self.code = code
        super().__init__(code.value)


@dataclass(frozen=True, slots=True)
class ArchiveQuote:
    """A normalized quote, not an admitted observation or availability claim.

    first_capture_at is the fetch time claimed by this supplied snapshot, when
    present; it does not attest historical first availability or Git publication.
    """

    asset: Asset
    provider_symbol: str
    event_key: str
    event_at: datetime
    first_capture_at: datetime | None
    value: Decimal
    unit: Unit
    payload_hash: str
    basis: AvailabilityBasis = AvailabilityBasis.UNKNOWN
    kind: QuoteKind = QuoteKind.QUOTE

    @property
    def price(self) -> Decimal:
        return canonical_price(self.asset, self.value, self.unit)


@dataclass(frozen=True, slots=True)
class ArchiveBatch:
    source_id: str
    source_group: str
    schema_version: str
    payload_sha256: str
    payload_bytes: int
    received_at: datetime
    quotes: tuple[ArchiveQuote, ...]
    rows: int
    marker_rows: int
    out_of_window_rows: int
    duplicate_rows: int
    conflict_event_keys: tuple[str, ...]
    conflict_rows: int
    missing_symbols: tuple[str, ...]
    snapshot_fetched_at: datetime | None = None
    snapshot_commit_at: datetime | None = None
    snapshot_commit: str | None = None

    @property
    def dropped_rows(self) -> int:
        return self.rows - len(self.quotes)


@dataclass(frozen=True, slots=True)
class _Source:
    id: str
    group: str
    version: str


@dataclass(frozen=True, slots=True)
class _Symbol:
    external: str
    asset: Asset
    unit: Unit


@dataclass(frozen=True, slots=True)
class _Envelope:
    digest: str
    size: int
    received_at: datetime
    start_at: datetime | None
    end_at: datetime | None


_PRICE_DB: Final = _Source("pricedb", "tgju", "pricedb-tgju-hourly-json:v1")
_HESABDARI: Final = _Source("hesabdari", "tgju", "hesabdari-tgju-rates-json:v1")
_STANDARD_BULLION: Final = _Source("standard-bullion", "standard-bullion", "sb-xau-history-json:v1")
_GOLD: Final = _Symbol("geram18", Asset.GOLD_18K_IRR_PER_GRAM, Unit.IRR_PER_GRAM)
_USD: Final = _Symbol("price_dollar_rl", Asset.USD_IRR_FREE, Unit.IRR_PER_USD)
_XAU: Final = _Symbol("XAU", Asset.XAUUSD_USD_PER_TROY_OZ, Unit.USD_PER_TROY_OZ)
_DOMESTIC: Final = {_GOLD.external: _GOLD, _USD.external: _USD}


def _exact_number(text: str) -> Decimal:
    if len(text) > _TOKEN_LIMIT:
        raise ArchiveError(ArchiveCode.MALFORMED_JSON)
    try:
        return Decimal(text)
    except InvalidOperation:
        raise ArchiveError(ArchiveCode.MALFORMED_JSON) from None


def _nonfinite(_: str) -> Decimal:
    raise ArchiveError(ArchiveCode.MALFORMED_JSON)


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ArchiveError(ArchiveCode.MALFORMED_JSON)
        result[key] = value
    return result


def _guard_json(text: str) -> None:
    # Bound object expansion before json.loads allocates numbers and containers.
    depth = delimiters = 0
    quoted = escaped = False
    for char in text:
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
            delimiters += 1
            if depth > _MAX_JSON_DEPTH:
                raise ArchiveError(ArchiveCode.MALFORMED_JSON)
        elif char in "]}":
            depth -= 1
        elif char in ",:":
            delimiters += 1
    if delimiters > _MAX_JSON_DELIMITERS:
        raise ArchiveError(ArchiveCode.ROW_LIMIT)


def _load(
    payload: bytes,
    *,
    received_at: datetime,
    expected_sha256: str | None,
    start_at: datetime | None,
    end_at: datetime | None,
) -> tuple[object, _Envelope]:
    if not isinstance(payload, bytes) or len(payload) > MAX_PAYLOAD_BYTES:
        raise ArchiveError(ArchiveCode.SIZE_LIMIT)
    digest = sha256(payload).hexdigest()
    if expected_sha256 is not None and (
        _SHA256.fullmatch(expected_sha256) is None or digest != expected_sha256
    ):
        raise ArchiveError(ArchiveCode.DIGEST_MISMATCH)
    try:
        received = as_utc(received_at)
        start = as_utc(start_at) if start_at is not None else None
        end = as_utc(end_at) if end_at is not None else None
    except (ValueError, OverflowError):
        raise ArchiveError(ArchiveCode.INVALID_WINDOW) from None
    if start is not None and (start > received or (end is not None and end <= start)):
        raise ArchiveError(ArchiveCode.INVALID_WINDOW)
    try:
        decoded = payload.decode("utf-8")
        _guard_json(decoded)
        document: object = json.loads(
            decoded,
            parse_float=_exact_number,
            parse_int=_exact_number,
            parse_constant=_nonfinite,
            object_pairs_hook=_unique_pairs,
        )
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise ArchiveError(ArchiveCode.MALFORMED_JSON) from None
    return document, _Envelope(digest, len(payload), received, start, end)


def _rows(document: object) -> list[object]:
    if not isinstance(document, list):
        raise ArchiveError(ArchiveCode.SCHEMA_MISMATCH)
    if len(document) > MAX_ARCHIVE_ROWS:
        raise ArchiveError(ArchiveCode.ROW_LIMIT)
    return document


def _mapping(document: object) -> dict[str, object]:
    if not isinstance(document, dict):
        raise ArchiveError(ArchiveCode.SCHEMA_MISMATCH)
    return document


def _known_fields(row: dict[str, object], known: set[str]) -> None:
    if row.keys() - known:
        raise ArchiveError(ArchiveCode.SCHEMA_MISMATCH)


def _event(row: dict[str, object], key: str, *, local: bool, no_later_than: datetime) -> datetime:
    stamp = row.get(key)
    if not isinstance(stamp, str) or len(stamp) > _TOKEN_LIMIT:
        raise ArchiveError(ArchiveCode.INVALID_TIME)
    timestamp_format = _LOCAL_STAMP if local else _UTC_STAMP
    if timestamp_format.fullmatch(stamp.translate(_PRICE_DIGITS)) is None:
        raise ArchiveError(ArchiveCode.INVALID_TIME)
    try:
        event = parse_provider_time(
            stamp, calendar="gregorian", zone_name="Asia/Tehran" if local else "UTC"
        )
    except (ValueError, OverflowError):
        raise ArchiveError(ArchiveCode.INVALID_TIME) from None
    if event > no_later_than:
        raise ArchiveError(ArchiveCode.FUTURE_EVENT)
    return event


def _value(
    row: dict[str, object], key: str, symbol: _Symbol, *, whole_text: bool = False
) -> Decimal:
    raw = row.get(key)
    if whole_text:
        if not isinstance(raw, str) or len(raw) > _TOKEN_LIMIT:
            raise ArchiveError(ArchiveCode.INVALID_PRICE)
        rendered = raw.translate(_PRICE_DIGITS)
        if _GROUPED_WHOLE.fullmatch(rendered) is None:
            raise ArchiveError(ArchiveCode.INVALID_PRICE)
        candidate = _exact_number(rendered.replace(",", ""))
    elif isinstance(raw, Decimal):
        candidate = raw
    else:
        raise ArchiveError(ArchiveCode.INVALID_PRICE)
    try:
        canonical_price(symbol.asset, candidate, symbol.unit)
    except ValueError:
        raise ArchiveError(ArchiveCode.INVALID_PRICE) from None
    return candidate


def _quote(
    source: _Source,
    symbol: _Symbol,
    event_at: datetime,
    value: Decimal,
    *,
    capture_at: datetime | None = None,
) -> ArchiveQuote:
    key = f"{symbol.asset.value}:{utc_iso(event_at)}"
    rendered = format(value, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    # Keep snapshot/transport clocks separate from point identity: later stale
    # copies of the same quote must not generate a new observed revision.
    record_hash = sha256(
        f"{source.id}|{source.version}|{symbol.external}|{key}|{symbol.unit}|{rendered}".encode(
            "ascii"
        )
    ).hexdigest()
    return ArchiveQuote(
        symbol.asset,
        symbol.external,
        key,
        event_at,
        capture_at,
        Decimal(rendered),
        symbol.unit,
        record_hash,
    )


def _batch(
    source: _Source,
    envelope: _Envelope,
    records: Iterable[ArchiveQuote | None],
    *,
    missing: tuple[str, ...] = (),
    fetched: datetime | None = None,
    committed: datetime | None = None,
    commit: str | None = None,
) -> ArchiveBatch:
    # None explicitly represents a known PriceDB calendar marker, not a row
    # with a broken schema. Duplicate and conflict counts never double count.
    unique: dict[str, dict[str, ArchiveQuote]] = {}
    counts: dict[str, int] = {}
    rows = markers = outside = 0
    for quote in records:
        rows += 1
        if quote is None:
            markers += 1
        elif (envelope.start_at is not None and quote.event_at < envelope.start_at) or (
            envelope.end_at is not None and quote.event_at >= envelope.end_at
        ):
            outside += 1
        else:
            counts[quote.event_key] = 1 + counts.get(quote.event_key, 0)
            unique.setdefault(quote.event_key, {}).setdefault(quote.payload_hash, quote)
    keys = tuple(sorted(key for key, revisions in unique.items() if len(revisions) > 1))
    quotes = tuple(
        sorted(
            (next(iter(revs.values())) for revs in unique.values() if len(revs) == 1),
            key=lambda q: (q.event_at, q.asset.value),
        )
    )
    conflicts = sum(counts[key] for key in keys)
    return ArchiveBatch(
        source.id,
        source.group,
        source.version,
        envelope.digest,
        envelope.size,
        envelope.received_at,
        quotes,
        rows,
        markers,
        outside,
        rows - len(quotes) - markers - outside - conflicts,
        keys,
        conflicts,
        missing,
        fetched,
        committed,
        commit,
    )


def parse_pricedb_history(
    payload: bytes,
    *,
    symbol: str,
    received_at: datetime,
    expected_sha256: str | None = None,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
) -> ArchiveBatch:
    """Parse only the pinned TGJU intraday shape, not daily history/releases."""
    instrument = _DOMESTIC.get(symbol)
    if instrument is None:
        raise ArchiveError(ArchiveCode.UNKNOWN_SYMBOL_OR_UNIT)
    doc, env = _load(
        payload,
        received_at=received_at,
        expected_sha256=expected_sha256,
        start_at=start_at,
        end_at=end_at,
    )

    def normalize() -> Iterable[ArchiveQuote | None]:
        for raw in _rows(doc):
            row = _mapping(raw)
            _known_fields(row, {"ts", "p", "h", "l"})
            event = _event(row, "ts", local=True, no_later_than=env.received_at)
            value = _value(row, "p", instrument, whole_text=True)
            if event.astimezone(TEHRAN).time() == time.min:
                yield None
            else:
                yield _quote(_PRICE_DB, instrument, event, value)

    return _batch(_PRICE_DB, env, normalize())


def parse_hesabdari_snapshot(
    payload: bytes,
    *,
    received_at: datetime,
    expected_sha256: str | None = None,
    snapshot_commit: str | None = None,
    snapshot_commit_at: datetime | None = None,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
) -> ArchiveBatch:
    """Separate source-local quote time, upstream fetch, Git and local receipt."""
    doc, env = _load(
        payload,
        received_at=received_at,
        expected_sha256=expected_sha256,
        start_at=start_at,
        end_at=end_at,
    )
    body = _mapping(doc)
    _known_fields(body, {"items", "fetched"})
    items = _mapping(body.get("items"))
    if not items.keys() & _DOMESTIC.keys():
        raise ArchiveError(ArchiveCode.SCHEMA_MISMATCH)
    captured = _event(body, "fetched", local=False, no_later_than=env.received_at)
    committed: datetime | None = None
    if snapshot_commit is not None or snapshot_commit_at is not None:
        if (
            snapshot_commit is None
            or _GIT_HASH.fullmatch(snapshot_commit) is None
            or snapshot_commit_at is None
        ):
            raise ArchiveError(ArchiveCode.INVALID_SNAPSHOT)
        try:
            committed = as_utc(snapshot_commit_at)
        except (ValueError, OverflowError):
            raise ArchiveError(ArchiveCode.INVALID_SNAPSHOT) from None
        if not captured <= committed <= env.received_at:
            raise ArchiveError(ArchiveCode.INVALID_SNAPSHOT)

    def normalize() -> Iterable[ArchiveQuote]:
        for symbol in _DOMESTIC.values():
            if symbol.external in items:
                row = _mapping(items[symbol.external])
                _known_fields(row, {"p", "ts", "dp", "d"})
                event = _event(row, "ts", local=True, no_later_than=captured)
                yield _quote(
                    _HESABDARI, symbol, event, _value(row, "p", symbol), capture_at=captured
                )

    return _batch(
        _HESABDARI,
        env,
        normalize(),
        missing=tuple(sorted(_DOMESTIC.keys() - items.keys())),
        fetched=captured,
        committed=committed,
        commit=snapshot_commit,
    )


def parse_standard_bullion_history(
    payload: bytes,
    *,
    received_at: datetime,
    expected_sha256: str | None = None,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
) -> ArchiveBatch:
    """Parse known indicative USD/troy-oz XAU samples, not trades or OHLCV."""
    doc, env = _load(
        payload,
        received_at=received_at,
        expected_sha256=expected_sha256,
        start_at=start_at,
        end_at=end_at,
    )
    body = _mapping(doc)
    _known_fields(
        body,
        {
            "attribution",
            "grain",
            "metal",
            "name",
            "page",
            "points",
            "range",
            "source",
            "unit",
            "url",
        },
    )
    if body.get("metal") != "XAU" or body.get("unit") != "USD per troy ounce":
        raise ArchiveError(ArchiveCode.UNKNOWN_SYMBOL_OR_UNIT)
    if body.get("source") != "Standard Bullion" or (body.get("range"), body.get("grain")) != (
        "24h",
        "tick",
    ):
        raise ArchiveError(ArchiveCode.SCHEMA_MISMATCH)

    def normalize() -> Iterable[ArchiveQuote]:
        for raw in _rows(body.get("points")):
            row = _mapping(raw)
            _known_fields(row, {"t", "price"})
            event = _event(row, "t", local=False, no_later_than=env.received_at)
            yield _quote(_STANDARD_BULLION, _XAU, event, _value(row, "price", _XAU))

    return _batch(_STANDARD_BULLION, env, normalize())
