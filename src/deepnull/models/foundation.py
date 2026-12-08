"""Offline-only input and artifact contracts for optional TSFM research."""

import hmac
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from hashlib import sha256
from itertools import pairwise
from typing import BinaryIO, Final

from deepnull.clock import as_utc
from deepnull.domain.assets import Asset, Unit, canonical_unit, positive_price
from deepnull.domain.observations import AvailabilityBasis, DataOrigin, Observation, Quality

MAX_CHECKPOINT_BYTES: Final = 1024**3
MAX_CONTEXT_ROWS: Final = 512
_MAX_CHUNK = 1024**2
_STEPS = frozenset({5, 10, 15, 30, 60})
_VERIFIED_AVAILABILITY = frozenset(
    {AvailabilityBasis.LIVE_OBSERVED, AvailabilityBasis.PROVIDER_RELEASE}
)
_SHA = re.compile(r"[a-f0-9]{64}")
_REV = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
_SOURCE = re.compile(r"[a-z][a-z0-9_.:-]{0,95}")


class FoundationError(ValueError):
    """Fixed diagnostic. No raw publisher payload, file path, or artifact content."""


class StudyModel(StrEnum):
    CHRONOS_2 = "CHRONOS_2"
    KRONOS_MINI = "KRONOS_MINI"


class ArtifactRole(StrEnum):
    WEIGHTS = "WEIGHTS"
    TOKENIZER = "TOKENIZER"


_ARTIFACTS = {
    (StudyModel.CHRONOS_2, ArtifactRole.WEIGHTS): ("amazon/chronos-2", "Apache-2.0"),
    (StudyModel.KRONOS_MINI, ArtifactRole.WEIGHTS): ("NeoQuasar/Kronos-mini", "MIT"),
    (StudyModel.KRONOS_MINI, ArtifactRole.TOKENIZER): ("NeoQuasar/Kronos-Tokenizer-2k", "MIT"),
}


def _is_sha(value: str) -> bool:
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


@dataclass(frozen=True, slots=True, kw_only=True)
class CheckpointPointer:
    """Trusted, reviewed publisher metadata; no proof of locally verified bytes."""

    model: StudyModel
    role: ArtifactRole
    repository: str
    revision: str
    license_id: str
    expected_sha256: str
    size_bytes: int

    def __post_init__(self) -> None:
        if (
            not isinstance(self.model, StudyModel)
            or not isinstance(self.role, ArtifactRole)
            or _ARTIFACTS.get((self.model, self.role)) != (self.repository, self.license_id)
            or not isinstance(self.revision, str)
            or not _REV.fullmatch(self.revision)
            or not _is_sha(self.expected_sha256)
            or type(self.size_bytes) is not int
            or not 1 <= self.size_bytes <= MAX_CHECKPOINT_BYTES
        ):
            raise FoundationError("invalid or unpinned checkpoint pointer")


@dataclass(frozen=True, slots=True)
class VerifiedCheckpoint:
    pointer: CheckpointPointer
    observed_sha256: str
    observed_size_bytes: int

    def __post_init__(self) -> None:
        if (
            not isinstance(self.pointer, CheckpointPointer)
            or not _is_sha(self.observed_sha256)
            or not hmac.compare_digest(self.observed_sha256, self.pointer.expected_sha256)
            or type(self.observed_size_bytes) is not int
            or self.observed_size_bytes != self.pointer.size_bytes
        ):
            raise FoundationError("verified byte evidence must match the pinned pointer")


def verify_checkpoint(pointer: CheckpointPointer, stream: BinaryIO) -> VerifiedCheckpoint:
    """Hash a caller-owned binary stream from current position through exact EOF.

    This does not resolve a path, load weights, authenticate a publisher, verify
    executable code, or authorize a later load from possibly different bytes.
    """
    if not isinstance(pointer, CheckpointPointer):
        raise FoundationError("checkpoint verification requires a pinned pointer")
    digest = sha256()
    observed = 0
    try:
        while observed < pointer.size_bytes:
            cap = min(pointer.size_bytes - observed, _MAX_CHUNK)
            chunk = stream.read(cap)
            if not isinstance(chunk, bytes) or not 0 < len(chunk) <= cap:
                raise FoundationError("checkpoint byte length mismatch")
            observed += len(chunk)
            digest.update(chunk)
        if stream.read(1) != b"":
            raise FoundationError("checkpoint byte length mismatch")
    except FoundationError:
        raise
    except (OSError, ValueError):
        raise FoundationError("checkpoint stream unavailable") from None
    return VerifiedCheckpoint(pointer, digest.hexdigest(), observed)


@dataclass(frozen=True, slots=True, kw_only=True)
class VerifiedModelArtifacts:
    weights: VerifiedCheckpoint
    tokenizer: VerifiedCheckpoint | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.weights, VerifiedCheckpoint)
            or self.weights.pointer.role is not ArtifactRole.WEIGHTS
        ):
            raise FoundationError("verified model weights are required")
        if self.weights.pointer.model is StudyModel.KRONOS_MINI:
            if (
                not isinstance(self.tokenizer, VerifiedCheckpoint)
                or self.tokenizer.pointer.model is not StudyModel.KRONOS_MINI
                or self.tokenizer.pointer.role is not ArtifactRole.TOKENIZER
            ):
                raise FoundationError("Kronos-mini requires the verified Tokenizer-2k checkpoint")
        elif self.tokenizer is not None:
            raise FoundationError("unexpected external tokenizer")


def _utc(value: datetime) -> datetime:
    try:
        return as_utc(value)
    except (ValueError, OverflowError):
        raise FoundationError("explicit UTC-normalizable timestamp required") from None


@dataclass(frozen=True, slots=True, kw_only=True)
class InputEvidence:
    """Dataset/calendar manifest identities; source rights are reviewed elsewhere."""

    origin: DataOrigin
    dataset_sha256: str
    calendar_sha256: str
    source_ids: frozenset[str]

    def __post_init__(self) -> None:
        if (
            not isinstance(self.origin, DataOrigin)
            or not _is_sha(self.dataset_sha256)
            or not _is_sha(self.calendar_sha256)
            or not isinstance(self.source_ids, frozenset)
            or not 1 <= len(self.source_ids) <= 24
            or not all(
                isinstance(source, str)
                and _SOURCE.fullmatch(source)
                and (source.startswith("fixture:") == (self.origin is DataOrigin.FIXTURE))
                for source in self.source_ids
            )
        ):
            raise FoundationError("explicit matched dataset cohort and provenance required")


def _grid(minutes: int) -> timedelta:
    if type(minutes) is not int or minutes not in _STEPS:
        raise FoundationError("unsupported fixed input cadence")
    return timedelta(minutes=minutes)


def _contiguous(stamps: tuple[datetime, ...], step: timedelta, cutoff: datetime) -> None:
    if (
        not 2 <= len(stamps) <= MAX_CONTEXT_ROWS
        or not timedelta(0) <= cutoff - stamps[-1] < step
        or any(b - a != step for a, b in pairwise(stamps))
    ):
        raise FoundationError(
            "past context is not ordered, contiguous, and current at this cadence"
        )


class CalendarFeature(StrEnum):
    MARKET_OPEN = "MARKET_OPEN"
    KNOWN_RELEASE = "KNOWN_RELEASE"
    MINUTES_TO_CLOSE = "MINUTES_TO_CLOSE"


@dataclass(frozen=True, slots=True, kw_only=True)
class KnownCalendarValue:
    feature: CalendarFeature
    target_at: datetime
    known_at: datetime
    value: int
    calendar_sha256: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "target_at", _utc(self.target_at))
        object.__setattr__(self, "known_at", _utc(self.known_at))
        if (
            not isinstance(self.feature, CalendarFeature)
            or not _is_sha(self.calendar_sha256)
            or type(self.value) is not int
            or not 0
            <= self.value
            <= (1440 if self.feature is CalendarFeature.MINUTES_TO_CLOSE else 1)
        ):
            raise FoundationError("unsupported calendar covariate")


@dataclass(frozen=True, slots=True, kw_only=True)
class ChronosInput:
    evidence: InputEvidence
    cutoff: datetime
    grid_minutes: int
    target_asset: Asset
    # First series is the target, additional series are observed past covariates.
    series: tuple[tuple[Observation, ...], ...]
    future_calendar: tuple[KnownCalendarValue, ...] = ()

    def __post_init__(self) -> None:
        cadence = _grid(self.grid_minutes)
        cutoff = _utc(self.cutoff)
        object.__setattr__(self, "cutoff", cutoff)
        if (
            not isinstance(self.evidence, InputEvidence)
            or not isinstance(self.target_asset, Asset)
            or not isinstance(self.series, tuple)
            or not 1 <= len(self.series) <= len(Asset)
        ):
            raise FoundationError("explicit Chronos target, cohort and series are required")
        stamps: tuple[datetime, ...] = ()
        assets: set[Asset] = set()
        for index, series in enumerate(self.series):
            if (
                not isinstance(series, tuple)
                or not 2 <= len(series) <= MAX_CONTEXT_ROWS
                or not all(isinstance(point, Observation) for point in series)
            ):
                raise FoundationError("invalid past observation series")
            asset = series[0].asset
            if (index == 0 and asset is not self.target_asset) or asset in assets:
                raise FoundationError("Chronos expects one ordered series per asset, target first")
            assets.add(asset)
            if any(
                row.asset is not asset
                or row.origin is not self.evidence.origin
                or row.source_id != series[0].source_id
                or row.source_id not in self.evidence.source_ids
                or row.quality is not Quality.VALID
                or row.basis not in _VERIFIED_AVAILABILITY
                or not row.event_at <= row.available_at <= cutoff
                for row in series
            ):
                raise FoundationError("unavailable, untrusted or mixed quote evidence")
            times = tuple(row.event_at for row in series)
            _contiguous(times, cadence, cutoff)
            if stamps and times != stamps:
                raise FoundationError("past covariates do not share the exact target grid")
            stamps = times
        self._check_calendar(stamps[-1], cadence, cutoff)

    def _check_calendar(self, latest: datetime, cadence: timedelta, cutoff: datetime) -> None:
        count = 60 // self.grid_minutes
        if (
            not isinstance(self.future_calendar, tuple)
            or len(self.future_calendar) > len(CalendarFeature) * count
        ):
            raise FoundationError("future calendar context is oversized")
        slots: dict[CalendarFeature, set[int]] = {}
        for row in self.future_calendar:
            if (
                not isinstance(row, KnownCalendarValue)
                or row.calendar_sha256 != self.evidence.calendar_sha256
                or not row.known_at <= cutoff < row.target_at
            ):
                raise FoundationError("future covariate was not known at cutoff")
            seq, remainder = divmod(row.target_at - latest, cadence)
            seen = slots.setdefault(row.feature, set())
            if remainder or not 1 <= seq <= count or seq in seen:
                raise FoundationError("future calendar has invalid or duplicate grid slots")
            seen.add(seq)
        if any(len(covered) != count for covered in slots.values()):
            raise FoundationError("future calendar covariate has a missing step")
        object.__setattr__(
            self,
            "future_calendar",
            tuple(sorted(self.future_calendar, key=lambda row: (row.feature, row.target_at))),
        )


class BarEvidence(StrEnum):
    PROVIDER_OHLC = "PROVIDER_OHLC"
    VERIFIED_TRADES = "VERIFIED_TRADES"
    FIXTURE_ONLY = "FIXTURE_ONLY"


@dataclass(frozen=True, slots=True, kw_only=True)
class ObservedBar:
    asset: Asset
    unit: Unit
    source_id: str
    origin: DataOrigin
    starts_at: datetime
    ends_at: datetime
    available_at: datetime
    availability_basis: AvailabilityBasis
    evidence_kind: BarEvidence
    evidence_sha256: str
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal | None = None
    volume_evidence_sha256: str | None = None

    def __post_init__(self) -> None:
        for name in ("starts_at", "ends_at", "available_at"):
            object.__setattr__(self, name, _utc(getattr(self, name)))
        if (
            not isinstance(self.asset, Asset)
            or self.unit is not canonical_unit(self.asset)
            or not isinstance(self.origin, DataOrigin)
            or not isinstance(self.evidence_kind, BarEvidence)
            or (self.evidence_kind is BarEvidence.FIXTURE_ONLY)
            != (self.origin is DataOrigin.FIXTURE)
            or not isinstance(self.availability_basis, AvailabilityBasis)
            or self.availability_basis not in _VERIFIED_AVAILABILITY
            or not _is_sha(self.evidence_sha256)
            or not self.starts_at < self.ends_at <= self.available_at
        ):
            raise FoundationError("bar lacks observed, complete or available OHLC provenance")
        try:
            for price in (self.open, self.high, self.low, self.close):
                positive_price(price)
        except ValueError:
            raise FoundationError("bar prices are not valid canonical Decimal values") from None
        if not (self.low <= self.open <= self.high and self.low <= self.close <= self.high):
            raise FoundationError("bar OHLC ordering is invalid")
        if self.volume is None:
            if self.volume_evidence_sha256 is not None:
                raise FoundationError("absent volume must not claim evidence")
        elif (
            not isinstance(self.volume, Decimal)
            or not self.volume.is_finite()
            or not 0 <= self.volume <= Decimal("1e20")
            or self.volume_evidence_sha256 is None
            or not _is_sha(self.volume_evidence_sha256)
        ):
            raise FoundationError("volume requires its own observed evidence")


@dataclass(frozen=True, slots=True, kw_only=True)
class KronosInput:
    evidence: InputEvidence
    cutoff: datetime
    grid_minutes: int
    bars: tuple[ObservedBar, ...]

    def __post_init__(self) -> None:
        cadence = _grid(self.grid_minutes)
        cutoff = _utc(self.cutoff)
        object.__setattr__(self, "cutoff", cutoff)
        if (
            not isinstance(self.evidence, InputEvidence)
            or not isinstance(self.bars, tuple)
            or not 2 <= len(self.bars) <= MAX_CONTEXT_ROWS
            or any(not isinstance(bar, ObservedBar) for bar in self.bars)
        ):
            raise FoundationError("Kronos requires bounded ordered OHLC data")
        first = self.bars[0]
        if any(
            row.asset is not first.asset
            or row.source_id != first.source_id
            or row.source_id not in self.evidence.source_ids
            or row.origin is not self.evidence.origin
            or row.ends_at - row.starts_at != cadence
            or row.available_at > cutoff
            or (row.volume is None) != (first.volume is None)
            for row in self.bars
        ):
            raise FoundationError("invalid, missing or mixed Kronos bar evidence")
        _contiguous(tuple(row.ends_at for row in self.bars), cadence, cutoff)

    @property
    def has_observed_volume(self) -> bool:
        """False does not license a zero fill; use no-volume only if independently supported."""
        return self.bars[0].volume is not None


@dataclass(frozen=True, slots=True, kw_only=True)
class QuantileFeature:
    """Offline timestamped numeric feature; no class confidence or publication semantics."""

    model: StudyModel
    origin: DataOrigin
    weights_sha256: str
    dataset_sha256: str
    as_of: datetime
    target_at: datetime
    available_at: datetime
    q10: Decimal
    q50: Decimal
    q90: Decimal

    def __post_init__(self) -> None:
        for name in ("as_of", "target_at", "available_at"):
            object.__setattr__(self, name, _utc(getattr(self, name)))
        if (
            not isinstance(self.model, StudyModel)
            or not isinstance(self.origin, DataOrigin)
            or not _is_sha(self.weights_sha256)
            or not _is_sha(self.dataset_sha256)
            or not self.as_of < self.target_at
            or not self.as_of <= self.available_at
            or not all(
                isinstance(q, Decimal) and q.is_finite() for q in (self.q10, self.q50, self.q90)
            )
            or not self.q10 <= self.q50 <= self.q90
        ):
            raise FoundationError("invalid timestamped quantile feature")
