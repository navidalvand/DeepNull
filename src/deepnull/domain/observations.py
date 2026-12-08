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
        if self.origin is DataOrigin.OBSERVED and self.source_id.strip().casefold().startswith(
            "fixture:"
        ):
            raise ValueError("observed quotes may not use the fixture source namespace")
        canonical_price(self.asset, self.raw_value, self.raw_unit)
        for key in ("event_at", "ingested_at", "available_at"):
            object.__setattr__(self, key, as_utc(getattr(self, key)))
        if self.basis is AvailabilityBasis.LIVE_OBSERVED and self.available_at < self.ingested_at:
            raise ValueError("live availability cannot predate ingestion")
        if self.basis is AvailabilityBasis.UNKNOWN and self.available_at != self.ingested_at:
            raise ValueError("unknown availability must equal the recorded receipt time")

    @property
    def price(self) -> Decimal:
        return canonical_price(self.asset, self.raw_value, self.raw_unit)


class ObservationConflict(ValueError):
    """Known latest revisions disagree within the requested source/time window."""

    def __init__(self, rows: Iterable[Observation]) -> None:
        self.observations = tuple(
            sorted(
                rows,
                key=lambda row: (
                    row.event_at,
                    row.event_key,
                    row.revision,
                    row.available_at,
                    row.payload_hash,
                    row.price,
                    row.raw_unit.value,
                    row.raw_value,
                    row.ingested_at,
                    row.basis.value,
                    row.quality.value,
                    row.kind.value,
                ),
            )
        )
        super().__init__("conflicting observations in the eligible time window")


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
    known: dict[str, set[Observation]] = {}
    for row in observations:
        if (
            row.source_id != source_id
            or row.asset is not asset
            or row.origin is not origin
            or row.available_at > t
        ):
            continue
        peers = known.get(row.event_key)
        highest = next(iter(peers)).revision if peers else 0
        if row.revision > highest:
            known[row.event_key] = {row}
        elif peers is not None and row.revision == highest:
            peers.add(row)

    allowed_basis = {AvailabilityBasis.LIVE_OBSERVED, AvailabilityBasis.PROVIDER_RELEASE}
    if include_estimated:
        allowed_basis.add(AvailabilityBasis.CONSERVATIVE_ESTIMATE)
    eligible: dict[datetime, list[Observation]] = {}
    conflicted: set[Observation] = set()
    for revisions in known.values():
        # Revision is chosen by what was known at cutoff. Only then ask
        # whether its corrected event time can actually enter this window.
        relevant = {
            row
            for row in revisions
            if row.event_at <= row.available_at and timedelta(0) <= t - row.event_at <= max_age
        }
        if not relevant:
            continue
        if len(revisions) > 1:
            conflicted.update(relevant)
            continue
        row = next(iter(relevant))
        if row.quality is Quality.CONFLICT:
            conflicted.add(row)
        elif row.quality is Quality.VALID and row.basis in allowed_basis:
            eligible.setdefault(row.event_at, []).append(row)
    for simultaneous in eligible.values():
        if len({row.price for row in simultaneous}) > 1:
            conflicted.update(simultaneous)
    if conflicted:
        raise ObservationConflict(conflicted)
    if not eligible:
        return None
    # Distinct event keys can report the same exact canonical price. Pick a
    # deterministic representative for provenance, never a conflicting price.
    return max(eligible[max(eligible)], key=lambda row: (row.revision, row.event_key))
