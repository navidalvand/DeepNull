"""Explicit time zones, real elapsed time, and injected clocks."""

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Literal, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import jdatetime  # type: ignore[import-untyped]  # calendar conversion boundary

HORIZON = timedelta(minutes=60)
TEHRAN = ZoneInfo("Asia/Tehran")
_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_WALL = re.compile(
    r"(?P<y>[0-9]{4})(?P<sep>[-/])(?P<m>[0-9]{2})(?P=sep)(?P<d>[0-9]{2})"
    r"[ T](?P<time>[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?)"
    r"(?P<offset>Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?"
)


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class FrozenClock:
    instant: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "instant", as_utc(self.instant))

    def now(self) -> datetime:
        return self.instant


def as_utc(value: datetime) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise ValueError("timezone-aware datetime required")
    return value.astimezone(UTC)


def utc_iso(value: datetime) -> str:
    return as_utc(value).isoformat().replace("+00:00", "Z")


def target_at(cutoff: datetime) -> datetime:
    return as_utc(cutoff) + HORIZON


def _localize(naive: datetime, zone: ZoneInfo) -> datetime:
    # Validate by round trip. Attaching ZoneInfo alone silently accepts gaps
    # and chooses an arbitrary instant in folds.
    candidates = {
        instant
        for fold in (0, 1)
        if (instant := naive.replace(tzinfo=zone, fold=fold).astimezone(UTC))
        .astimezone(zone)
        .replace(tzinfo=None)
        == naive
    }
    if len(candidates) != 1:
        raise ValueError(
            "ambiguous or nonexistent provider wall time; explicit offset required"
        )
    return candidates.pop()


def parse_provider_time(
    text: str, *, calendar: Literal["gregorian", "jalali"], zone_name: str | None = None
) -> datetime:
    """Parse a provider timestamp without guessing calendar/zone or inventing midnight."""
    if not isinstance(text, str) or len(text) > 64:
        raise ValueError("invalid timestamp")
    parsed = _WALL.fullmatch(text.strip().translate(_DIGITS))
    if parsed is None:
        raise ValueError("invalid full timestamp")
    y, m, d = (int(parsed.group(k)) for k in ("y", "m", "d"))
    if calendar == "jalali":
        # Restrict to the modern supported data range; do not extrapolate a
        # calendar algorithm to historical/future astronomical dates.
        if not 1300 <= y <= 1499:
            raise ValueError("unsupported Jalali year")
        converted: date = jdatetime.date(y, m, d).togregorian()
    elif calendar == "gregorian":
        converted = date(y, m, d)
    else:
        raise ValueError("unknown source calendar")
    stamp = datetime.fromisoformat(
        f"{converted.isoformat()}T{parsed.group('time')}{parsed.group('offset') or ''}"
    )
    try:
        zone = ZoneInfo(zone_name) if zone_name is not None else None
    except ZoneInfoNotFoundError as e:
        raise ValueError("unknown provider timezone") from e
    if stamp.tzinfo is not None:
        instant = as_utc(stamp)
        if zone and instant.astimezone(zone).replace(tzinfo=None) != stamp.replace(
            tzinfo=None
        ):
            raise ValueError("provider offset conflicts with configured timezone")
        return instant
    if zone is None:
        raise ValueError("naive timestamp lacks configured source timezone")
    return _localize(stamp, zone)
