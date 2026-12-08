"""Immutable observed quotes and their point-in-time eligibility."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from re import fullmatch

from deepnull.clock import as_utc
from deepnull.domain.assets import Asset, Unit, canonical_price


class AvailabilityBasis(StrEnum):
    LIVE_OBSERVED = "LIVE_OBSERVED"
    PROVIDER_RELEASE = "PROVIDER_RELEASE"
    CONSERVATIVE_ESTIMATE = "CONSERVATIVE_ESTIMATE"
    UNKNOWN = "UNKNOWN"


class Quality(StrEnum):
    VALID = "VALID"
    QUARANTINED = "QUARANTINED"
    CONFLICT = "CONFLICT"


class QuoteKind(StrEnum):
    QUOTE = "QUOTE"
    TRADE = "TRADE"


class DataOrigin(StrEnum):
    OBSERVED = "OBSERVED"
    FIXTURE = "FIXTURE"


@dataclass(frozen=True, slots=True, kw_only=True)
class Observation:
    """One immutable observation revision. A model output cannot be a quote kind."""

    asset: Asset
    source_id: str
    event_key: str
    revision: int
    event_at: datetime
    ingested_at: datetime
    available_at: datetime
    basis: AvailabilityBasis
    raw_value: Decimal
    raw_unit: Unit
    payload_hash: str
    quality: Quality
    kind: QuoteKind
    origin: DataOrigin

    def __post_init__(self) -> None:
        if not (self.source_id.strip() and self.event_key.strip()):
            raise ValueError("source and event key required")
        if type(self.revision) is not int or self.revision < 1:
            raise ValueError("revision must be a positive integer")
        if not fullmatch(r"[a-f0-9]{64}", self.payload_hash):
            raise ValueError("expected lowercase SHA-256 payload hash")
        if (
            not isinstance(self.basis, AvailabilityBasis)
            or not isinstance(self.origin, DataOrigin)
            or not isinstance(self.quality, Quality)
            or not isinstance(self.kind, QuoteKind)
        ):
            raise TypeError("undeclared observation semantics")
        canonical_price(self.asset, self.raw_value, self.raw_unit)
        for key in ("event_at", "ingested_at", "available_at"):
            object.__setattr__(self, key, as_utc(getattr(self, key)))
        if (
            self.basis is AvailabilityBasis.LIVE_OBSERVED
            and self.available_at < self.ingested_at
        ):
            raise ValueError("live availability cannot predate ingestion")

    @property
    def price(self) -> Decimal:
        return canonical_price(self.asset, self.raw_value, self.raw_unit)


def latest_asof(
    observations: Iterable[Observation],
    *,
    cutoff: datetime,
    asset: Asset,
    source_id: str,
    max_age: timedelta,
    origin: DataOrigin,
    include_estimated: bool = False,
) -> Observation | None:
    """Choose revisions known by cutoff *before* checking event time/quality.

    Selects one specified source and origin only. A changed event_at or a
    quarantine correction cannot resurrect an older revision of the same key.
    Historical estimates are opt-in and separate from strict headline cohorts.
    """
    t = as_utc(cutoff)
    if max_age < timedelta(0) or not source_id.strip():
        raise ValueError("nonnegative freshness and explicit source required")
    if not isinstance(asset, Asset) or not isinstance(origin, DataOrigin):
        raise TypeError("undeclared asset or provenance")
    known: dict[str, Observation] = {}
    conflicts: set[str] = set()
    for row in observations:
        if (
            row.source_id != source_id
            or row.asset is not asset
            or row.origin is not origin
            or row.available_at > t
        ):
            continue
        prev = known.get(row.event_key)
        if prev is None or row.revision > prev.revision:
            known[row.event_key] = row
            conflicts.discard(row.event_key)
        elif prev.revision == row.revision and prev != row:
            conflicts.add(row.event_key)
    if conflicts:
        raise ValueError("conflicting data for the same event revision")
    allowed_basis = {
        AvailabilityBasis.LIVE_OBSERVED,
        AvailabilityBasis.PROVIDER_RELEASE,
    }
    if include_estimated:
        allowed_basis.add(AvailabilityBasis.CONSERVATIVE_ESTIMATE)
    eligible = (
        row
        for row in known.values()
        if row.quality is Quality.VALID
        and row.basis in allowed_basis
        and timedelta(0) <= t - row.event_at <= max_age
    )
    return max(
        eligible,
        key=lambda row: (row.event_at, row.revision, row.event_key),
        default=None,
    )
