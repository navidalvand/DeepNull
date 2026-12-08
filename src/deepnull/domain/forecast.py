"""Horizon, class, probability and abstention contracts. No live model or signal activation."""

import math
from dataclasses import dataclass
from datetime import datetime
from decimal import Context, Decimal, localcontext
from enum import StrEnum

from deepnull.clock import as_utc, target_at
from deepnull.domain.assets import positive_price

DEFAULT_DELTA = Decimal("0.002")


class Direction(StrEnum):
    UP = "UP"
    FLAT = "FLAT"
    DOWN = "DOWN"


class PublicationMode(StrEnum):
    COLLECT_ONLY = "COLLECT_ONLY"
    RESEARCH = "RESEARCH"
    SHADOW = "SHADOW"
    PUBLISHED = "PUBLISHED"
    PAUSED = "PAUSED"


class ForecastStatus(StrEnum):
    RESEARCH_ONLY = "RESEARCH_ONLY"
    SIGNAL = "SIGNAL"
    NO_SIGNAL = "NO_SIGNAL"


class Reason(StrEnum):
    # Definition order is the V3 canonical presentation order.
    PAUSED = "PAUSED"
    MARKET_CLOSED = "MARKET_CLOSED"
    SESSION_UNKNOWN = "SESSION_UNKNOWN"
    NO_APPROVED_MODEL = "NO_APPROVED_MODEL"
    STALE_GOLD = "STALE_GOLD"
    STALE_FX = "STALE_FX"
    SOURCE_CONFLICT = "SOURCE_CONFLICT"
    UNIT_MISMATCH = "UNIT_MISMATCH"
    FEATURE_SCHEMA_MISMATCH = "FEATURE_SCHEMA_MISMATCH"
    MODEL_INVALID = "MODEL_INVALID"
    NEWS_UNAVAILABLE = "NEWS_UNAVAILABLE"
    LOW_CONFIDENCE = "LOW_CONFIDENCE"
    LOW_MARGIN = "LOW_MARGIN"
    DRIFT = "DRIFT"
    DEADLINE_EXCEEDED = "DEADLINE_EXCEEDED"
    MISSED_SLOT = "MISSED_SLOT"


def log_return(base: Decimal, target: Decimal) -> Decimal:
    """Financial return: natural logarithm, not simple percent change."""
    positive_price(base)
    positive_price(target)
    with localcontext(Context(prec=50)):
        return (target / base).ln()


def classify_return(value: Decimal, delta: Decimal = DEFAULT_DELTA) -> Direction:
    if (
        not isinstance(value, Decimal)
        or not value.is_finite()
        or not isinstance(delta, Decimal)
        or not delta.is_finite()
        or delta < 0
    ):
        raise ValueError("finite log return and finite, nonnegative threshold required")
    if value > delta:
        return Direction.UP
    if value < delta.copy_negate():
        return Direction.DOWN
    return Direction.FLAT


def classify_prices(
    base: Decimal, target: Decimal, delta: Decimal = DEFAULT_DELTA
) -> Direction:
    return classify_return(log_return(base, target), delta)


@dataclass(frozen=True, slots=True)
class Probabilities:
    """Validated *calibrated* values supplied by the caller, in UP/FLAT/DOWN order.

    This type checks the numeric contract; it cannot certify calibration.
    Invalid vectors must be omitted by the issuance policy, never renormalized.
    """

    up: float
    flat: float
    down: float

    def __post_init__(self) -> None:
        members = self.values()
        if any(
            type(p) not in (int, float) or not (0 <= p <= 1) or not math.isfinite(p)
            for p in members
        ):
            raise ValueError("each probability must be a finite JSON number in [0,1]")
        with localcontext(Context(prec=350)):
            # Bounded by IEEE 754 binary64 exponent range. Use decimal spelling for inclusive JSON boundary 1 ± 0.000001.
            total = sum((Decimal(str(p)) for p in members), Decimal(0))
            if abs(total - 1) > Decimal("0.000001"):
                raise ValueError("invalid probability sum")

    def values(self) -> tuple[float, float, float]:
        return self.up, self.flat, self.down

    @property
    def confidence(self) -> float:
        return max(self.values())

    @property
    def unique_argmax(self) -> Direction | None:
        values = self.values()
        greatest = max(values)
        if values.count(greatest) != 1:
            return None
        return (Direction.UP, Direction.FLAT, Direction.DOWN)[values.index(greatest)]


@dataclass(frozen=True, slots=True)
class ForecastWindow:
    as_of: datetime
    issued_at: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "as_of", as_utc(self.as_of))
        object.__setattr__(self, "issued_at", as_utc(self.issued_at))
        if self.issued_at < self.as_of:
            raise ValueError("issuance cannot predate cutoff")

    @property
    def target_at(self) -> datetime:
        return target_at(self.as_of)
