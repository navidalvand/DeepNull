"""Deterministic preflight and final-candidate gate (V3 §3.2 and §9.2).

The worker authenticates committed calendar/cadence evidence and projects trusted slot/registry
rows into these DTOs, not arbitrary client input. The final transaction must still verify the
durable slot ID/cutoff, lease ownership/generation, evidence, current pointers, pause and deadline
before an atomic final write. No DTO can by itself authorize an issuance or mode change.
"""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Context, Decimal, localcontext
from enum import StrEnum
from typing import Final
from uuid import UUID

from deepnull.clock import as_utc, target_at, utc_iso
from deepnull.config import Grid
from deepnull.domain.assets import Asset
from deepnull.domain.forecast import (
    Direction,
    ForecastStatus,
    Probabilities,
    PublicationMode,
    Reason,
)
from deepnull.domain.observations import (
    AvailabilityBasis,
    DataOrigin,
    Observation,
    Quality,
    QuoteKind,
)
from deepnull.features.calendar import CalendarVersion, MarketCalendar, SessionState

_GOLD: Final = Asset.GOLD_18K_IRR_PER_GRAM
_FX: Final = Asset.USD_IRR_FREE
_ZERO: Final = timedelta()
_US: Final = timedelta(microseconds=1)
_LIVE_MODES: Final = (PublicationMode.PUBLISHED, PublicationMode.SHADOW)


def _sha(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def _gen(value: object) -> bool:
    return type(value) is int and value >= 0


def _valid_slot_hash(value: object, *, required: bool) -> bool:
    return _sha(value) or (value is None and not required)


def _digest(payload: object) -> str:
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()


def _is_grid(value: object) -> bool:
    return type(value) is int and value in (5, 10, 15, 30, 60)


@dataclass(frozen=True, slots=True, kw_only=True)
class VerifiedCadence:
    """Explicit phase anchor from the admitted calendar/provider audit, never UTC modulo."""

    grid_minutes: Grid
    anchor: datetime
    approval_sha256: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "anchor", as_utc(self.anchor))
        if not _is_grid(self.grid_minutes) or not _sha(self.approval_sha256):
            raise ValueError("verified cadence and phase approval evidence required")

    @property
    def sha256(self) -> str:
        return _digest(
            (
                "deepnull.verified-cadence.v1",
                self.grid_minutes,
                utc_iso(self.anchor),
                self.approval_sha256,
            )
        )

    def includes(self, as_of: datetime) -> bool:
        return (as_utc(as_of) - self.anchor) % timedelta(minutes=self.grid_minutes) == _ZERO


@dataclass(frozen=True, slots=True, kw_only=True)
class SlotCommitment:
    """Trusted scheduler projection. Final DB transaction must revalidate lease ownership."""

    slot_id: UUID
    as_of: datetime
    generation: int
    cadence_sha256: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "as_of", as_utc(self.as_of))
        if (
            not isinstance(self.slot_id, UUID)
            or self.slot_id.int == 0
            or not _gen(self.generation)
            or not _sha(self.cadence_sha256)
        ):
            raise ValueError("invalid durable slot identity, lease generation or cadence digest")

    @property
    def sha256(self) -> str:
        return _digest(
            (
                "deepnull.slot-commitment.v1",
                str(self.slot_id),
                utc_iso(self.as_of),
                self.generation,
                self.cadence_sha256,
            )
        )


def calendar_revision_sha256(calendar: CalendarVersion) -> str:
    """Canonical full revision fingerprint; verify its trusted source outside this pure module."""
    return _digest(
        (
            "deepnull.calendar-revision.v1",
            calendar.origin.value,
            calendar.version,
            utc_iso(calendar.known_at),
            [
                (
                    session.asset.value,
                    session.source_id,
                    utc_iso(session.starts_at),
                    utc_iso(session.ends_at),
                    session.state.value,
                )
                for session in calendar.sessions
            ],
        )
    )


class OptionalInput(StrEnum):
    NEWS = "NEWS"
    FOUNDATION = "FOUNDATION"


class Admission(StrEnum):
    RESEARCH = "RESEARCH"
    SHADOW = "SHADOW"
    APPROVED = "APPROVED"


class DriftState(StrEnum):
    CLEAR = "CLEAR"
    SEVERE = "SEVERE"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True, kw_only=True)
class QualityPolicy:
    grid_minutes: Grid
    gold_source: str
    fx_source: str
    gold_max_age: timedelta
    fx_max_age: timedelta
    freshness_policy_sha256: str  # pinned provider-audit/config evidence
    calendar_source_id: str | None = None  # exact scope, not an implicit alternate
    cadence: VerifiedCadence | None = None  # no authorized live grid by default
    max_issuance_delay: timedelta = timedelta(seconds=30)
    min_probability: Decimal = Decimal("0.65")
    min_margin: Decimal = Decimal("0.10")
    allow_validated_market_only: bool = True

    def __post_init__(self) -> None:
        if not _is_grid(self.grid_minutes):
            raise ValueError("unsupported cadence")
        if self.cadence is not None and self.cadence.grid_minutes != self.grid_minutes:
            raise ValueError("cadence evidence must match the policy grid")
        if not (self.gold_source.strip() and self.fx_source.strip()):
            raise ValueError("exact gold and FX source identities required")
        if self.calendar_source_id not in (None, self.gold_source):
            raise ValueError("pin either asset-wide or the exact benchmark provider calendar")
        if not _sha(self.freshness_policy_sha256):
            raise ValueError("freshness policy evidence hash required")
        for age in (self.gold_max_age, self.fx_max_age):
            if not isinstance(age, timedelta) or not _ZERO < age <= timedelta(days=1):
                raise ValueError("positive bounded source freshness required")
            if self.grid_minutes == 5 and age > timedelta(seconds=300):
                raise ValueError("five-minute data may not exceed 300 seconds freshness")
        if not _ZERO < self.max_issuance_delay <= timedelta(seconds=60):
            raise ValueError("positive issuance deadline of at most 60 seconds required")
        for floor in (self.min_probability, self.min_margin):
            if not isinstance(floor, Decimal) or not floor.is_finite() or not 0 <= floor <= 1:
                raise ValueError("probability and margin floors must be finite unit decimals")
        if type(self.allow_validated_market_only) is not bool:
            raise ValueError("explicit fallback setting required")

    @property
    def sha256(self) -> str:
        payload = (
            "deepnull.quality-policy.v2",
            self.grid_minutes,
            self.gold_source,
            self.fx_source,
            self.gold_max_age // _US,
            self.fx_max_age // _US,
            self.freshness_policy_sha256,
            self.calendar_source_id,
            self.cadence.sha256 if self.cadence is not None else None,
            self.max_issuance_delay // _US,
            str(self.min_probability),
            str(self.min_margin),
            self.allow_validated_market_only,
        )
        return _digest(payload)


@dataclass(frozen=True, slots=True, kw_only=True)
class ActiveBundle:
    """Authenticated pointer metadata projected from the registry; not owner approval itself."""

    bundle_sha256: str
    feature_schema_sha256: str
    calibration_sha256: str  # validated calibration evidence bound to this bundle
    policy_sha256: str
    review_sha256: str  # full evidence commitment, unique to this complete bundle
    generation: int
    grid_minutes: Grid
    admission: Admission
    origin: DataOrigin
    optional_inputs: frozenset[OptionalInput] = frozenset()
    integrity_verified: bool = False
    calibration_validated: bool = False

    def __post_init__(self) -> None:
        if not all(
            _sha(value)
            for value in (
                self.bundle_sha256,
                self.feature_schema_sha256,
                self.calibration_sha256,
                self.policy_sha256,
                self.review_sha256,
            )
        ):
            raise ValueError("bundle, feature, calibration, policy and review hashes required")
        if not _gen(self.generation):
            raise ValueError("explicit nonnegative active bundle generation required")
        if not _is_grid(self.grid_minutes):
            raise ValueError("unsupported bundle cadence")
        if not isinstance(self.admission, Admission) or not isinstance(self.origin, DataOrigin):
            raise ValueError("explicit bundle admission and cohort required")
        if not isinstance(self.optional_inputs, frozenset) or any(
            not isinstance(item, OptionalInput) for item in self.optional_inputs
        ):
            raise ValueError("unknown or mutable optional input requirements")
        if any(
            type(flag) is not bool for flag in (self.integrity_verified, self.calibration_validated)
        ):
            raise ValueError("explicit integrity and calibration verification status required")


@dataclass(frozen=True, slots=True, kw_only=True)
class GateContext:
    as_of: datetime
    mode: PublicationMode
    mode_generation: int
    origin: DataOrigin
    calendar: MarketCalendar | None
    approved_calendar_sha256: str | None = None  # authenticated cutoff revision, not latest
    slot: SlotCommitment | None = None
    gold: Observation | None
    fx: Observation | None
    primary: ActiveBundle | None
    market_fallback: ActiveBundle | None = None
    optional_inputs: frozenset[OptionalInput] = frozenset()
    drift: DriftState = DriftState.UNKNOWN
    fallback_drift: DriftState = DriftState.UNKNOWN
    source_conflict: bool
    unit_mismatch: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "as_of", as_utc(self.as_of))
        if self.approved_calendar_sha256 is not None and not _sha(self.approved_calendar_sha256):
            raise ValueError("invalid authenticated calendar revision digest")
        if not isinstance(self.mode, PublicationMode) or not _gen(self.mode_generation):
            raise ValueError("known publication mode and generation required")
        if not isinstance(self.origin, DataOrigin) or not all(
            isinstance(state, DriftState) for state in (self.drift, self.fallback_drift)
        ):
            raise ValueError("explicit data cohort and drift assessment required")
        if not isinstance(self.optional_inputs, frozenset) or any(
            not isinstance(item, OptionalInput) for item in self.optional_inputs
        ):
            raise ValueError("unknown or mutable available optional inputs")
        if type(self.source_conflict) is not bool or type(self.unit_mismatch) is not bool:
            raise ValueError("explicit source conflict and unit evidence required")


@dataclass(frozen=True, slots=True, kw_only=True)
class Fence:
    mode: PublicationMode
    mode_generation: int
    bundle_generation: int
    bundle_sha256: str
    primary_generation: int  # route also pinned while the secondary pointer is in use
    primary_sha256: str
    calendar_sha256: str
    slot_sha256: str | None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.mode, PublicationMode)
            or not _gen(self.mode_generation)
            or not _gen(self.bundle_generation)
            or not _gen(self.primary_generation)
            or not _sha(self.bundle_sha256)
            or not _sha(self.primary_sha256)
            or not _sha(self.calendar_sha256)
            or not _valid_slot_hash(self.slot_sha256, required=self.mode in _LIVE_MODES)
        ):
            raise ValueError("invalid mode/bundle fence")


@dataclass(frozen=True, slots=True)
class Selection:
    bundle: ActiveBundle | None
    fence: Fence | None
    reasons: tuple[Reason, ...]
    missing_optional: frozenset[OptionalInput]
    fallback: bool


@dataclass(frozen=True, slots=True, kw_only=True)
class FeatureCommitment:
    as_of: datetime
    schema_sha256: str
    snapshot_sha256: str
    calendar_sha256: str
    slot_sha256: str | None
    complete: bool

    def __post_init__(self) -> None:
        object.__setattr__(self, "as_of", as_utc(self.as_of))
        if not all(
            _sha(s) for s in (self.schema_sha256, self.snapshot_sha256, self.calendar_sha256)
        ) or not _valid_slot_hash(self.slot_sha256, required=False):
            raise ValueError("expected feature schema/snapshot/calendar and optional slot hashes")
        if type(self.complete) is not bool:
            raise ValueError("feature completeness must be explicit")


@dataclass(frozen=True, slots=True, kw_only=True)
class InferenceResult:
    """Adapter result pinned to the inference request, including calibrated class order."""

    fence: Fence
    features: FeatureCommitment
    completed_at: datetime
    calibration_sha256: str
    probabilities: object  # untrusted adapter shape, checked before creating domain value

    def __post_init__(self) -> None:
        object.__setattr__(self, "completed_at", as_utc(self.completed_at))


@dataclass(frozen=True, slots=True)
class Decision:
    status: ForecastStatus
    direction: Direction | None
    probabilities: Probabilities | None
    reasons: tuple[Reason, ...]
    selection: Selection

    @property
    def confidence(self) -> float | None:
        return self.probabilities.confidence if self.probabilities is not None else None


def _ordered(reasons: set[Reason]) -> tuple[Reason, ...]:
    return tuple(reason for reason in Reason if reason in reasons)


def _approved(bundle: ActiveBundle, context: GateContext) -> bool:
    if bundle.origin is not context.origin:
        return False
    if context.mode is PublicationMode.PUBLISHED:
        return context.origin is DataOrigin.OBSERVED and bundle.admission is Admission.APPROVED
    if context.mode is PublicationMode.SHADOW:
        return context.origin is DataOrigin.OBSERVED and bundle.admission in (
            Admission.SHADOW,
            Admission.APPROVED,
        )
    return context.mode is PublicationMode.RESEARCH


def _bundle_reasons(
    bundle: ActiveBundle, context: GateContext, policy: QualityPolicy
) -> set[Reason]:
    reasons: set[Reason] = set()
    if not _approved(bundle, context):
        reasons.add(Reason.NO_APPROVED_MODEL)
    if (
        not bundle.integrity_verified
        or not bundle.calibration_validated
        or bundle.policy_sha256 != policy.sha256
        or bundle.grid_minutes != policy.grid_minutes
    ):
        reasons.add(Reason.MODEL_INVALID)
    return reasons


def _calendar_at(context: GateContext, known_at: datetime) -> CalendarVersion | None:
    return context.calendar.asof(known_at, origin=context.origin) if context.calendar else None


def _session_reason(
    context: GateContext,
    policy: QualityPolicy,
    version: CalendarVersion | None,
) -> Reason | None:
    if version is None:
        return Reason.SESSION_UNKNOWN
    assessment = version.assess_span(
        asset=_GOLD,
        source_id=policy.calendar_source_id,
        starts_at=context.as_of,
        ends_at=target_at(context.as_of),
    )
    if assessment.state is SessionState.CLOSED:
        return Reason.MARKET_CLOSED
    return None if assessment.state is SessionState.OPEN else Reason.SESSION_UNKNOWN


def _slot_matches(context: GateContext, policy: QualityPolicy) -> bool:
    cadence, slot = policy.cadence, context.slot
    return (
        cadence is not None
        and slot is not None
        and slot.as_of == context.as_of
        and slot.cadence_sha256 == cadence.sha256
        and cadence.includes(context.as_of)
    )


def _cutoff_session_reason(
    context: GateContext,
    policy: QualityPolicy,
    version: CalendarVersion | None,
    version_hash: str | None,
) -> Reason | None:
    session_reason = _session_reason(context, policy, version)
    if session_reason is not None:
        return session_reason
    approved = context.approved_calendar_sha256
    if (context.mode in _LIVE_MODES or approved is not None) and approved != version_hash:
        return Reason.SESSION_UNKNOWN
    return None


def _observation_reasons(context: GateContext, policy: QualityPolicy) -> set[Reason]:
    reasons: set[Reason] = set()
    for observation, asset, source, age, stale in (
        (context.gold, _GOLD, policy.gold_source, policy.gold_max_age, Reason.STALE_GOLD),
        (context.fx, _FX, policy.fx_source, policy.fx_max_age, Reason.STALE_FX),
    ):
        if observation is not None and observation.quality is Quality.CONFLICT:
            reasons.add(Reason.SOURCE_CONFLICT)
        if (
            observation is None
            or observation.origin is not context.origin
            or observation.asset is not asset
            or observation.source_id != source
            or source.startswith("fixture:") != (context.origin is DataOrigin.FIXTURE)
            or observation.kind is not QuoteKind.QUOTE
            or observation.quality is not Quality.VALID
            or observation.basis
            not in (AvailabilityBasis.LIVE_OBSERVED, AvailabilityBasis.PROVIDER_RELEASE)
            or not observation.event_at <= observation.available_at <= context.as_of
            or (context.mode in _LIVE_MODES and observation.ingested_at > observation.available_at)
            or not _ZERO <= context.as_of - observation.event_at <= age
        ):
            reasons.add(stale)
    if context.source_conflict:
        reasons.add(Reason.SOURCE_CONFLICT)
    if context.unit_mismatch:
        reasons.add(Reason.UNIT_MISMATCH)
    if context.drift is not DriftState.CLEAR:
        reasons.add(Reason.DRIFT)
    return reasons


def choose_bundle(context: GateContext, policy: QualityPolicy) -> Selection:
    """Preflight: a separately reviewed fallback may replace a missing optional dependency only."""
    reasons = _observation_reasons(context, policy)
    version = _calendar_at(context, context.as_of)
    version_hash = calendar_revision_sha256(version) if version is not None else None
    session_reason = _cutoff_session_reason(context, policy, version, version_hash)
    if session_reason is not None:
        reasons.add(session_reason)
    if (context.mode in _LIVE_MODES or context.slot is not None) and not _slot_matches(
        context, policy
    ):
        reasons.add(Reason.FEATURE_SCHEMA_MISMATCH)
    if context.mode is PublicationMode.PAUSED:
        reasons.add(Reason.PAUSED)
    primary, fallback = context.primary, context.market_fallback
    if primary is None or context.mode in (PublicationMode.PAUSED, PublicationMode.COLLECT_ONLY):
        if primary is None or context.mode is PublicationMode.COLLECT_ONLY:
            reasons.add(Reason.NO_APPROVED_MODEL)
        return Selection(None, None, _ordered(reasons), frozenset(), False)
    missing = primary.optional_inputs - context.optional_inputs
    reasons.update(_bundle_reasons(primary, context, policy))
    use_fallback = False
    if missing:
        if (
            policy.allow_validated_market_only
            and fallback is not None
            and context.fallback_drift is DriftState.CLEAR
            and fallback.admission is Admission.APPROVED
            and not fallback.optional_inputs
            and fallback.bundle_sha256 != primary.bundle_sha256
            and fallback.review_sha256 != primary.review_sha256
            and fallback.calibration_sha256 != primary.calibration_sha256
            and not _bundle_reasons(fallback, context, policy)
            and not reasons
        ):
            use_fallback = True
        else:
            if fallback is not None and context.fallback_drift is not DriftState.CLEAR:
                reasons.add(Reason.DRIFT)
            if OptionalInput.NEWS in missing:
                reasons.add(Reason.NEWS_UNAVAILABLE)
            if OptionalInput.FOUNDATION in missing:
                reasons.add(Reason.MODEL_INVALID)  # canonical code set has no TSFM reason
    if reasons:
        return Selection(None, None, _ordered(reasons), missing, False)
    selected = fallback if use_fallback else primary
    assert selected is not None and version_hash is not None
    return Selection(
        selected,
        Fence(
            mode=context.mode,
            mode_generation=context.mode_generation,
            bundle_generation=selected.generation,
            bundle_sha256=selected.bundle_sha256,
            primary_generation=primary.generation,
            primary_sha256=primary.bundle_sha256,
            calendar_sha256=version_hash,
            slot_sha256=context.slot.sha256 if context.slot is not None else None,
        ),
        (),
        missing,
        use_fallback,
    )


def _probabilities(value: object) -> Probabilities | None:
    if not isinstance(value, tuple) or len(value) != 3:
        return None
    try:
        return Probabilities(*value)
    except ValueError:
        return None


def evaluate_candidate(
    context: GateContext,
    policy: QualityPolicy,
    *,
    features: FeatureCommitment | None,
    result: InferenceResult | None,
    issued_at: datetime,
    checked_at: datetime,
) -> Decision:
    """Re-evaluate against fresh registry/mode evidence before commit, never at API read time."""
    issued, checked = as_utc(issued_at), as_utc(checked_at)
    selection = choose_bundle(context, policy)
    reasons = set(selection.reasons)
    if (
        not context.as_of <= issued <= checked < target_at(context.as_of)
        or checked - context.as_of > policy.max_issuance_delay
    ):
        reasons.add(Reason.DEADLINE_EXCEEDED)
    elif context.mode in _LIVE_MODES:
        # Further calendar corrections may veto an issuance; they can never turn an
        # unknown/closed cutoff into an open one or supply a model feature retroactively.
        revised_session = _session_reason(context, policy, _calendar_at(context, checked))
        if revised_session is not None:
            reasons.add(revised_session)
    if features is not None and (not features.complete or features.as_of != context.as_of):
        reasons.add(Reason.FEATURE_SCHEMA_MISMATCH)
    if selection.bundle is not None and selection.fence is not None:
        if (
            features is None
            or features.schema_sha256 != selection.bundle.feature_schema_sha256
            or features.calendar_sha256 != selection.fence.calendar_sha256
            or features.slot_sha256 != selection.fence.slot_sha256
        ):
            reasons.add(Reason.FEATURE_SCHEMA_MISMATCH)
        if (
            result is None
            or result.fence != selection.fence
            or result.features != features
            or result.calibration_sha256 != selection.bundle.calibration_sha256
            or not context.as_of <= result.completed_at <= issued
        ):
            reasons.add(Reason.MODEL_INVALID)
    valid: Probabilities | None = None
    if not reasons and result is not None:
        valid = _probabilities(result.probabilities)
        if valid is None:
            reasons.add(Reason.MODEL_INVALID)
    direction: Direction | None = None
    if valid is not None:
        with localcontext(Context(prec=350)):
            top, runner_up, _ = sorted((Decimal(str(p)) for p in valid.values()), reverse=True)
            if top < policy.min_probability:
                reasons.add(Reason.LOW_CONFIDENCE)
            direction = valid.unique_argmax
            if direction is None or top - runner_up < policy.min_margin:
                reasons.add(Reason.LOW_MARGIN)
    if reasons:
        return Decision(ForecastStatus.NO_SIGNAL, None, valid, _ordered(reasons), selection)
    if context.mode is PublicationMode.PUBLISHED:
        return Decision(ForecastStatus.SIGNAL, direction, valid, (), selection)
    return Decision(ForecastStatus.RESEARCH_ONLY, None, valid, (), selection)
