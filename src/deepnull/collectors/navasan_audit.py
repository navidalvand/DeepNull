"""Offline-only Navasan day-pair coverage, never a dataset or admission path."""

import bisect
import json
import os
import re
import stat
from collections import Counter, defaultdict
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from itertools import pairwise
from pathlib import Path
from typing import Final

import jdatetime  # type: ignore[import-untyped]  # provider calendar boundary

from deepnull.clock import TEHRAN, utc_iso

_MAX_DAYS: Final = 60
_MAX_MANIFEST: Final = 16 * 1024
_MAX_BODY: Final = 512 * 1024
_MAX_ROWS: Final = 4096
_HOUR: Final = 3600
_TOLERANCE: Final = 300
_FX_LOOKBACK: Final = 900
_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_JALALI = re.compile(r"(1[34][0-9]{2})-([0-9]{2})-([0-9]{2})", re.ASCII)
_HASH = re.compile(r"[0-9a-f]{64}")
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]{0,20})(?:\.[0-9]{1,8})?")
_FIELDS: Final = {"date", "timestamp", "value", "change"}


class NavasanAuditError(ValueError):
    """Fixed diagnostic only; no untrusted names, paths, or price rows."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"Navasan audit refused: {reason}")


def _number(raw: str) -> Decimal:
    if _NUMBER.fullmatch(raw) is None:
        raise NavasanAuditError("invalid numeric field")
    return Decimal(raw)


def _reject_constant(_raw: str) -> None:
    raise NavasanAuditError("invalid numeric field")


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise NavasanAuditError("duplicate JSON key")
        result[key] = value
    return result


def _decode(raw: bytes) -> object:
    try:
        # File size is bounded before parsing. Exact fixed-point tokens keep
        # comparison independent of binary float rounding/exponent tricks.
        return json.loads(
            raw.decode("utf-8"),
            parse_float=_number,
            parse_int=_number,
            parse_constant=_reject_constant,
            object_pairs_hook=_pairs,
        )
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise NavasanAuditError("invalid JSON") from None


def _day(raw: object) -> tuple[str, date]:
    if not isinstance(raw, str) or len(raw) != 10:
        raise NavasanAuditError("invalid Jalali day")
    text = raw.translate(_DIGITS)
    match = _JALALI.fullmatch(text)
    if match is None:
        raise NavasanAuditError("invalid Jalali day")
    try:
        year, month, day = map(int, match.groups())
        converted: date = jdatetime.date(year, month, day).togregorian()
    except ValueError:
        raise NavasanAuditError("invalid Jalali day") from None
    return text, converted


def _read(directory: int, name: str, limit: int, expected: object) -> bytes:
    if not isinstance(expected, str) or _HASH.fullmatch(expected) is None:
        raise NavasanAuditError("expected lowercase SHA-256")
    try:
        flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(name, flags, dir_fd=directory)
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or not 1 <= before.st_size <= limit:
                raise NavasanAuditError("input must be a bounded regular file")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                raw = stream.read(limit + 1)
            after = os.fstat(fd)
            if (
                len(raw) != before.st_size
                or len(raw) != after.st_size
                or before.st_mtime_ns != after.st_mtime_ns
                or before.st_ctime_ns != after.st_ctime_ns
            ):
                raise NavasanAuditError("input changed during read")
        finally:
            os.close(fd)
    except OSError:
        raise NavasanAuditError("unable to open pinned input") from None
    if sha256(raw).hexdigest() != expected:
        raise NavasanAuditError("input digest mismatch")
    return raw


def _instant(seconds: int) -> datetime:
    return datetime.fromtimestamp(seconds, UTC)


def _stamp(value: object, day: date, checked_at: datetime) -> int:
    if (
        not isinstance(value, Decimal)
        or value.as_tuple().exponent != 0
        or not 0 <= value <= 7_258_118_400
    ):
        raise NavasanAuditError("invalid Unix update timestamp")
    seconds = int(value)
    instant = _instant(seconds)
    if instant > checked_at or instant.astimezone(TEHRAN).date() != day:
        raise NavasanAuditError("update time does not match historical Tehran day")
    return seconds


def _row_values(raw: bytes, day: date, checked_at: datetime) -> tuple[list[int], dict[str, object]]:
    obj = _decode(raw)
    if not isinstance(obj, list) or len(obj) > _MAX_ROWS:
        raise NavasanAuditError("unsupported daily response shape or size")
    by_time: dict[int, Counter[Decimal]] = defaultdict(Counter)
    for row in obj:
        if not isinstance(row, dict) or set(row) != _FIELDS:
            raise NavasanAuditError("unsupported archive row schema")
        if _day(row["date"])[1] != day:
            raise NavasanAuditError("archive row date differs from requested day")
        seconds = _stamp(row["timestamp"], day, checked_at)
        raw_value = row["value"]
        if isinstance(raw_value, str):
            value = _number(raw_value.translate(_DIGITS))
        elif isinstance(raw_value, Decimal):
            value = raw_value
        else:
            raise NavasanAuditError("invalid indicative value")
        if value <= 0:
            raise NavasanAuditError("invalid indicative value")
        # No canonical unit is inferred from sample magnitudes. Change is
        # not used for prices, duplicate identity, or estimating cadence.
        change = row["change"]
        if isinstance(change, str) and change:
            _number(change.translate(_DIGITS))
        elif not isinstance(change, Decimal) and change != "":
            raise NavasanAuditError("invalid change field")
        by_time[seconds][value] += 1
    times = sorted(second for second, values in by_time.items() if len(values) == 1)
    gaps = sorted(right - left for left, right in pairwise(times))
    duplicates = sum(sum(values.values()) - len(values) for values in by_time.values())
    conflicts = [values for values in by_time.values() if len(values) > 1]
    return times, {
        "input_rows": len(obj),
        "unambiguous_update_times": len(times),
        "duplicate_price_time_rows": duplicates,
        "conflicting_update_times": len(conflicts),
        "rows_at_conflicting_update_times": sum(sum(values.values()) for values in conflicts),
        "first_update_at": utc_iso(_instant(times[0])) if times else None,
        "last_update_at": utc_iso(_instant(times[-1])) if times else None,
        "spacing_p50_seconds": gaps[(len(gaps) - 1) // 2] if gaps else None,
        "spacing_p95_seconds": gaps[(95 * len(gaps) + 99) // 100 - 1] if gaps else None,
        "gaps_over_hour": sum(gap > _HOUR for gap in gaps),
        "reported_unit": "UNVERIFIED",
    }


def _coverage(gold: list[int], fx: list[int]) -> dict[str, int]:
    pairs = paired_fx = nonoverlap = 0
    busy_through: int | None = None
    for start in gold:
        target = start + _HOUR
        index = bisect.bisect_left(gold, target)
        nearby = [
            event
            for event in gold[max(0, index - 1) : index + 1]
            if abs(event - target) <= _TOLERANCE
        ]
        if not nearby:
            continue
        end = min(nearby, key=lambda event: (abs(event - target), event))
        pairs += 1
        fx_index = bisect.bisect_right(fx, start) - 1
        if fx_index < 0 or start - fx[fx_index] > _FX_LOOKBACK:
            continue
        paired_fx += 1
        # With one nearest match per ordered origin, target end is nondecreasing.
        # Deliberately disallow touching quote intervals.
        occupied_through = max(target, end)
        if busy_through is None or start > busy_through:
            nonoverlap += 1
            busy_through = occupied_through
    return {
        "gold_update_time_hour_pairs": pairs,
        "pairs_with_prior_or_equal_fx_update": paired_fx,
        "nonoverlapping_pairs_with_prior_or_equal_fx_update": nonoverlap,
    }


def audit_navasan_days(
    directory: Path, *, manifest_sha256: str, checked_at: datetime
) -> dict[str, object]:
    """Audit metadata only from a private, caller-supplied, hash-pinned day directory.

    Requested symbols are out-of-band assertions, not authenticated by the
    response. No unit, origin, rights, session, or historical availability
    admission may be inferred from this report.
    """
    if checked_at.tzinfo is not UTC:
        raise NavasanAuditError("audit clock must be UTC")
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
    except OSError:
        raise NavasanAuditError("unable to open private input directory") from None
    try:
        manifest = _decode(_read(fd, "manifest.json", _MAX_MANIFEST, manifest_sha256))
        if not isinstance(manifest, list) or not 1 <= len(manifest) <= _MAX_DAYS:
            raise NavasanAuditError("manifest must enumerate one to sixty paired days")
        reports: dict[str, dict[str, object]] = {}
        sums: Counter[str] = Counter()
        for row in manifest:
            if not isinstance(row, dict) or set(row) != {"date", "gold_sha256", "usd_sha256"}:
                raise NavasanAuditError("invalid manifest entry")
            jalali, gregorian = _day(row["date"])
            if jalali in reports or gregorian >= checked_at.astimezone(TEHRAN).date():
                raise NavasanAuditError("duplicate, current, or future manifest day")
            gold_raw = _read(fd, f"{jalali}.18ayar.json", _MAX_BODY, row["gold_sha256"])
            fx_raw = _read(fd, f"{jalali}.usd_sell.json", _MAX_BODY, row["usd_sha256"])
            gold, gold_report = _row_values(gold_raw, gregorian, checked_at)
            fx, fx_report = _row_values(fx_raw, gregorian, checked_at)
            if gold_report["input_rows"] != 0 and gold_raw == fx_raw:
                raise NavasanAuditError("same response supplied for both symbols")
            coverage = _coverage(gold, fx)
            sums.update(coverage)
            reports[jalali] = {
                "jalali_date": jalali,
                "tehran_gregorian_date": gregorian.isoformat(),
                "18ayar": {**gold_report, "sha256": row["gold_sha256"]},
                "usd_sell": {**fx_report, "sha256": row["usd_sha256"]},
                "provider_update_time_coverage": coverage,
            }
    finally:
        os.close(fd)
    return {
        "schema_version": 1,
        "source": "navasan",
        "manifest_sha256": manifest_sha256,
        "admission": "RESEARCH_ONLY",
        "publication_mode": "COLLECT_ONLY",
        "network_attempted": False,
        "writes_to_database": False,
        "forecast_eligible": False,
        "historical_availability": "UNKNOWN",
        "session_calendar": "UNVERIFIED",
        "market_event_time": "UNVERIFIED",
        "pairing_scope": "SAME_TEHRAN_DAY",
        "target_match": "NEAREST_UPDATE_WITHIN_TOLERANCE_EARLIER_ON_TIE",
        "synchronized_xauusd": "NOT_TESTED",
        "raw_retention_and_ml_rights": "UNVERIFIED",
        "candidate_hour_seconds": _HOUR,
        "target_tolerance_seconds": _TOLERANCE,
        "fx_update_lookback_seconds": _FX_LOOKBACK,
        "provider_update_time_coverage": dict(sums),
        "days": [reports[key] for key in sorted(reports)],
    }
