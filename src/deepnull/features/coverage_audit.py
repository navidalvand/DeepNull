"""Fixture-only historical co-coverage audit, not a source or model admission check."""

import math
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Final

from deepnull.clock import as_utc, target_at
from deepnull.config import Grid
from deepnull.domain.assets import Asset, positive_price
from deepnull.domain.forecast import Direction
from deepnull.domain.observations import DataOrigin, Observation
from deepnull.features.builder import FeatureSnapshot, Provenance, QuoteRequirement
from deepnull.features.calendar import SessionState
from deepnull.features.labels import (
    LabelOrigin,
    LabelOutcome,
    LabelPolicy,
    LabelReason,
    OutcomeStatus,
)

_MAX_CUTOFFS: Final = 50_000
_GOLD: Final = Asset.GOLD_18K_IRR_PER_GRAM
_REQUIRED: Final = (
    (_GOLD, "gold"),
    (Asset.USD_IRR_FREE, "usd"),
    (Asset.XAUUSD_USD_PER_TROY_OZ, "xau"),
)
_CLASSES: Final = (Direction.UP, Direction.FLAT, Direction.DOWN)
_SHA = re.compile(r"[a-f0-9]{64}")
_PREFIX = {asset: key for asset, key in _REQUIRED}
_LAG = re.compile(r"(?P<key>gold|usd|xau)_return_(?P<window>15|30|60|120|240)m")


@dataclass(frozen=True, slots=True, kw_only=True)
class CoverageCutoff:
    cutoff: datetime
    session_state: (
        SessionState  # predeclared calendar state through the target, independent of prices
    )

    def __post_init__(self) -> None:
        if not isinstance(self.session_state, SessionState):
            raise ValueError("explicit predeclared session state required")
        object.__setattr__(self, "cutoff", as_utc(self.cutoff))


@dataclass(frozen=True, slots=True, kw_only=True)
class CoveragePlan:
    """An exact historical population and policy supplied before inspecting evidence."""

    cutoffs: tuple[CoverageCutoff, ...]
    requirements: tuple[QuoteRequirement, ...]
    grid_minutes: Grid
    label_policy: LabelPolicy

    def __post_init__(self) -> None:
        if (
            type(self.cutoffs) is not tuple
            or not 1 <= len(self.cutoffs) <= _MAX_CUTOFFS
            or any(not isinstance(slot, CoverageCutoff) for slot in self.cutoffs)
            or type(self.grid_minutes) is not int
            or self.grid_minutes not in (5, 10, 15, 30, 60)
            or type(self.requirements) is not tuple
            or len(self.requirements) != len(_REQUIRED)
            or any(
                not isinstance(req, QuoteRequirement)
                or not req.source_id.startswith("fixture:")
                or len(req.source_id) > 96
                for req in self.requirements
            )
            or {req.asset for req in self.requirements} != {asset for asset, _ in _REQUIRED}
            or not isinstance(self.label_policy, LabelPolicy)
            or self.label_policy.origin is not DataOrigin.FIXTURE
            or self.label_policy.allow_estimates
        ):
            raise ValueError(
                "bounded fixture plan, exact three source requirements and strict labels required"
            )
        ordered = tuple(slot.cutoff for slot in self.cutoffs)
        if ordered != tuple(sorted(set(ordered))):
            raise ValueError("predeclared cutoffs must be unique and strictly chronological")
        gold = next(req for req in self.requirements if req.asset is _GOLD)
        if self.label_policy.source_id != gold.source_id:
            raise ValueError("label benchmark must match the pinned gold feature source")
        try:
            target_at(ordered[-1]) + self.label_policy.tolerance + self.label_policy.lateness
        except OverflowError:
            raise ValueError(
                "predeclared cutoff cannot form a full label maturity interval"
            ) from None


@dataclass(frozen=True, slots=True, kw_only=True)
class CoverageEvidence:
    cutoff: datetime
    snapshot: FeatureSnapshot | None = None  # absence is explicit, never a dropped origin
    label_origin: LabelOrigin | None = None
    outcome: LabelOutcome | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "cutoff", as_utc(self.cutoff))


@dataclass(frozen=True, slots=True, kw_only=True)
class HistoricalCoverage:
    origin: DataOrigin  # FIXTURE only
    analysis_at: datetime
    scheduled: int
    open_slots: int
    closed_slots: int
    unknown_slots: int
    open_missing_snapshots: int
    open_available_by_asset: tuple[tuple[Asset, int], ...]
    open_all_required: int
    open_resolved: int  # irrespective of all-asset availability
    open_unresolved: int
    open_pending: int  # no mature revision supplied, regardless of planned maturity
    open_pending_before_maturity: int
    open_no_final_after_maturity: int
    paired_resolved: int
    paired_classes: tuple[tuple[Direction, int], ...]
    nonoverlap_open_cutoffs: tuple[datetime, ...]
    nonoverlap_paired_resolved: int
    nonoverlap_paired_classes: tuple[tuple[Direction, int], ...]

    @property
    def open_co_coverage(self) -> float | None:
        return self.open_all_required / self.open_slots if self.open_slots else None


def _provenance_at_cutoff(
    p: Provenance, pinned: dict[Asset, QuoteRequirement], cutoff: datetime
) -> None:
    if (
        not isinstance(p, Provenance)
        or not isinstance(p.asset, Asset)
        or p.asset not in pinned
        or p.source_id != pinned[p.asset].source_id
        or type(p.revision) is not int
        or p.revision < 1
        or not p.event_key
        or not p.calendar_version
        or _SHA.fullmatch(p.payload_sha256) is None
    ):
        raise ValueError("snapshot provenance is outside declared source or origin cutoff")
    prefix = _PREFIX[p.asset]
    point = cutoff
    if p.key != prefix:
        lag = _LAG.fullmatch(p.key)
        if lag is None or lag["key"] != prefix:
            raise ValueError("snapshot provenance does not identify a declared feature family")
        point -= timedelta(minutes=int(lag["window"]))
    event, known = as_utc(p.event_at), as_utc(p.available_at)
    if not event <= known <= point or point - event > pinned[p.asset].max_age:
        raise ValueError("snapshot provenance is outside declared source or origin cutoff")


def _projected_price(fact: Provenance) -> float:
    if not isinstance(fact.price_decimal, str) or not 1 <= len(fact.price_decimal) <= 64:
        raise ValueError("snapshot quote evidence lacks a bounded decimal")
    try:
        return float(positive_price(Decimal(fact.price_decimal)))
    except (InvalidOperation, ValueError):
        raise ValueError("snapshot quote evidence lacks an exact positive decimal") from None


def _current_evidence(
    snapshot: FeatureSnapshot | None,
    pinned: dict[Asset, QuoteRequirement],
    cutoff: datetime,
    grid: Grid,
) -> dict[Asset, Provenance]:
    if snapshot is None:
        return {}
    if (
        not isinstance(snapshot, FeatureSnapshot)
        or snapshot.origin is not DataOrigin.FIXTURE
        or as_utc(snapshot.as_of) != cutoff
        or snapshot.grid_minutes != grid
        or snapshot.feature_version != "market-v1"
        or _SHA.fullmatch(snapshot.snapshot_sha256) is None
        or type(snapshot.values) is not tuple
        or len(snapshot.values) > 32
        or type(snapshot.provenance) is not tuple
        or len(snapshot.provenance) > 24
    ):
        raise ValueError("snapshot must match the exact declared fixture cutoff and grid")
    values = snapshot.vector()
    if len(values) != len(snapshot.values):
        raise ValueError("snapshot cannot repeat a feature field")
    points: dict[str, Provenance] = {}
    for prov in snapshot.provenance:
        _provenance_at_cutoff(prov, pinned, cutoff)
        if prov.key in points:
            raise ValueError("snapshot cannot repeat feature provenance")
        points[prov.key] = prov
    available: dict[Asset, Provenance] = {}
    for asset, key in _REQUIRED:
        if key + "_price" not in values or key + "_age_seconds" not in values:
            raise ValueError("snapshot omits a required asset field")
        value, age, fact = values[key + "_price"], values[key + "_age_seconds"], points.get(key)
        missing = value is None and age is None and fact is None
        if (key in snapshot.missing) != missing:
            raise ValueError("snapshot missingness contradicts its current spot evidence")
        if missing:
            continue
        if (
            fact is None
            or fact.asset is not asset
            or fact.calendar_version != snapshot.calendar_version
            or type(value) is not float
            or not math.isfinite(value)
            or value != _projected_price(fact)
            or type(age) is not float
            or age != (cutoff - as_utc(fact.event_at)).total_seconds()
        ):
            raise ValueError("current asset availability lacks exact causal snapshot evidence")
        available[asset] = fact
    return available


def _matches_gold(fact: Provenance, base: Observation) -> bool:
    return (
        fact.asset is base.asset
        and fact.source_id == base.source_id
        and fact.event_key == base.event_key
        and fact.revision == base.revision
        and fact.payload_sha256 == base.payload_hash
        and as_utc(fact.event_at) == base.event_at
        and as_utc(fact.available_at) == base.available_at
        and fact.price_decimal == format(base.price, "f")
    )


def _class_outcome(
    row: CoverageEvidence,
    slot: CoverageCutoff,
    policy: LabelPolicy,
    gold: Provenance | None,
    analysis_at: datetime,
) -> tuple[OutcomeStatus, Direction | None]:
    label = row.label_origin
    if label is not None and (
        not isinstance(label, LabelOrigin)
        or label.as_of != slot.cutoff
        or label.policy != policy
        or (label.reason is LabelReason.MARKET_CLOSED)
        != (slot.session_state is SessionState.CLOSED)
        or (label.reason is LabelReason.SESSION_UNKNOWN)
        != (slot.session_state is SessionState.UNKNOWN)
        or (row.snapshot is not None and label.calendar_version != row.snapshot.calendar_version)
        or (gold is not None and label.base is not None and not _matches_gold(gold, label.base))
    ):
        raise ValueError("label origin does not match cutoff, session, calendar or gold revision")
    outcome = row.outcome
    if outcome is None:
        return OutcomeStatus.PENDING, None
    if not isinstance(outcome, LabelOutcome) or label is None or outcome.origin != label:
        raise ValueError("outcome must belong to the exact supplied label origin")
    if outcome.checked_at > analysis_at:
        raise ValueError("outcome revision was not known by the analysis cutoff")
    return outcome.status, outcome.direction


def audit_historical_coverage(
    plan: CoveragePlan,
    evidence: tuple[CoverageEvidence, ...],
    *,
    analysis_at: datetime,
) -> HistoricalCoverage:
    """Count every predeclared slot once, separating origin-known inputs from later labels.

    Callers must supply the entire declared fixture ledger in chronological order.
    Supply the latest eligible label revision known at the analysis cutoff, or
    explicit absence. This helper cannot open opaque digests, attest external
    custody, or verify a provider. Nonoverlap covers nominal scheduled intervals,
    not proven quote-to-quote independence. OBSERVED inputs are deliberately refused.
    """
    now = as_utc(analysis_at)
    if (
        not isinstance(plan, CoveragePlan)
        or type(evidence) is not tuple
        or len(evidence) != len(plan.cutoffs)
        or plan.cutoffs[-1].cutoff > now
    ):
        raise ValueError("an exact one-for-one reached cutoff population is required")
    selected: set[datetime] = set()
    until: datetime | None = None
    for slot in plan.cutoffs:
        if slot.session_state is SessionState.OPEN and (until is None or slot.cutoff > until):
            selected.add(slot.cutoff)
            until = target_at(slot.cutoff) + plan.label_policy.tolerance
    pinned = {req.asset: req for req in plan.requirements}
    sessions: Counter[SessionState] = Counter()
    available_per_asset: Counter[Asset] = Counter()
    outcomes: Counter[OutcomeStatus] = Counter()
    paired: Counter[Direction] = Counter()
    nonoverlap_paired: Counter[Direction] = Counter()
    missing_snapshots = complete = no_final_after_maturity = 0
    for slot, row in zip(plan.cutoffs, evidence, strict=True):
        if not isinstance(row, CoverageEvidence) or row.cutoff != slot.cutoff:
            raise ValueError("evidence order and cutoff must equal the predeclared population")
        available = _current_evidence(row.snapshot, pinned, slot.cutoff, plan.grid_minutes)
        status, actual = _class_outcome(row, slot, plan.label_policy, available.get(_GOLD), now)
        sessions[slot.session_state] += 1
        if slot.session_state is not SessionState.OPEN:
            continue
        missing_snapshots += int(row.snapshot is None)
        available_per_asset.update(available.keys())
        outcomes[status] += 1
        if status is OutcomeStatus.PENDING:
            maturity = (
                target_at(slot.cutoff) + plan.label_policy.tolerance + plan.label_policy.lateness
            )
            no_final_after_maturity += int(now >= maturity)
        if len(available) == len(_REQUIRED):
            complete += 1
            if actual is not None:
                paired[actual] += 1
                if slot.cutoff in selected:
                    nonoverlap_paired[actual] += 1
    return HistoricalCoverage(
        origin=DataOrigin.FIXTURE,
        analysis_at=now,
        scheduled=len(plan.cutoffs),
        open_slots=sessions[SessionState.OPEN],
        closed_slots=sessions[SessionState.CLOSED],
        unknown_slots=sessions[SessionState.UNKNOWN],
        open_missing_snapshots=missing_snapshots,
        open_available_by_asset=tuple((a, available_per_asset[a]) for a, _ in _REQUIRED),
        open_all_required=complete,
        open_resolved=outcomes[OutcomeStatus.RESOLVED],
        open_unresolved=outcomes[OutcomeStatus.UNRESOLVED],
        open_pending=outcomes[OutcomeStatus.PENDING],
        open_pending_before_maturity=outcomes[OutcomeStatus.PENDING] - no_final_after_maturity,
        open_no_final_after_maturity=no_final_after_maturity,
        paired_resolved=paired.total(),
        paired_classes=tuple((c, paired[c]) for c in _CLASSES),
        nonoverlap_open_cutoffs=tuple(sorted(selected)),
        nonoverlap_paired_resolved=nonoverlap_paired.total(),
        nonoverlap_paired_classes=tuple((c, nonoverlap_paired[c]) for c in _CLASSES),
    )
