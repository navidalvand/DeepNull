"""Freeze an origin separately from its mature, auditable 60-minute label."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Final

from deepnull.clock import as_utc, target_at
from deepnull.domain.assets import Asset
from deepnull.domain.forecast import DEFAULT_DELTA, Direction, classify_return, log_return
from deepnull.domain.observations import (
    AvailabilityBasis,
    DataOrigin,
    Observation,
    Quality,
    QuoteKind,
)
from deepnull.features.calendar import MarketCalendar, MarketSession, SessionState

_GOLD: Final = Asset.GOLD_18K_IRR_PER_GRAM
_MAX_TOLERANCE: Final = timedelta(minutes=5)
_ZERO: Final = timedelta(0)
_KNOWN_TIME: Final = frozenset(
    {AvailabilityBasis.LIVE_OBSERVED, AvailabilityBasis.PROVIDER_RELEASE}
)


class LabelReason(StrEnum):
    SESSION_UNKNOWN = "SESSION_UNKNOWN"
    MARKET_CLOSED = "MARKET_CLOSED"
    BASE_UNAVAILABLE = "BASE_UNAVAILABLE"
    TARGET_UNAVAILABLE = "TARGET_UNAVAILABLE"
    SOURCE_CONFLICT = "SOURCE_CONFLICT"


class OutcomeStatus(StrEnum):
    PENDING = "PENDING"
    RESOLVED = "RESOLVED"
    UNRESOLVED = "UNRESOLVED"


@dataclass(frozen=True, slots=True, kw_only=True)
class LabelPolicy:
    source_id: str
    origin: DataOrigin
    version: str
    base_max_age: timedelta
    lateness: timedelta
    calendar_source_id: str | None = None
    tolerance: timedelta = _MAX_TOLERANCE
    delta: Decimal = DEFAULT_DELTA
    allow_estimates: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.origin, DataOrigin) or not (
            self.source_id.strip() and self.version.strip()
        ):
            raise ValueError("explicit label source, cohort, and policy version required")
        if self.source_id.startswith("fixture:") != (self.origin is DataOrigin.FIXTURE):
            raise ValueError("fixture label sources use the dedicated fixture namespace")
        if self.calendar_source_id not in (None, self.source_id):
            raise ValueError("calendar scope must be asset-wide or the pinned target source")
        if not _ZERO <= self.tolerance <= _MAX_TOLERANCE:
            raise ValueError("target tolerance must be between zero and five minutes")
        if self.base_max_age <= _ZERO or self.lateness < _ZERO:
            raise ValueError("explicit positive base freshness and nonnegative lateness required")
        if (
            not isinstance(self.delta, Decimal)
            or not self.delta.is_finite()
            or not 0 < self.delta < 1
        ):
            raise ValueError("delta must be a finite Decimal strictly between zero and one")
        if type(self.allow_estimates) is not bool:
            raise TypeError("estimated availability requires explicit opt-in")


@dataclass(frozen=True, slots=True)
class LabelOrigin:
    """Immutable origin selection. No future target observation is kept here."""

    as_of: datetime
    policy: LabelPolicy
    calendar_version: str | None
    session: MarketSession | None
    base: Observation | None
    reason: LabelReason | None

    def __post_init__(self) -> None:
        object.__setattr__(self, "as_of", as_utc(self.as_of))
        if self.reason is not None:
            if self.base is not None:
                raise ValueError("an ineligible origin cannot have an admitted base")
            return
        base, session = self.base, self.session
        if (
            base is None
            or session is None
            or not self.calendar_version
            or session.asset is not _GOLD
            or session.source_id != self.policy.calendar_source_id
            or session.state is not SessionState.OPEN
            or not all(session.contains(t) for t in (base.event_at, self.as_of, self.target_at))
            or not _usable(base, self.policy, self.as_of)
            or not _ZERO <= self.as_of - base.event_at <= self.policy.base_max_age
        ):
            raise ValueError("eligible origin requires a causal base and one known-open session")

    @property
    def target_at(self) -> datetime:
        return target_at(self.as_of)

    @property
    def matures_at(self) -> datetime:
        return self.target_at + self.policy.tolerance + self.policy.lateness

    @property
    def eligible(self) -> bool:
        return self.reason is None


@dataclass(frozen=True, slots=True, kw_only=True)
class LabelOutcome:
    """Resolution evidence. PENDING means no durable outcome revision."""

    origin: LabelOrigin
    checked_at: datetime
    status: OutcomeStatus
    revision: int | None = None
    availability_cutoff: datetime | None = None
    calendar_version: str | None = None
    reason: LabelReason | None = None
    target: Observation | None = None
    direction: Direction | None = None
    log_return: Decimal | None = None
    horizon_error: timedelta | None = None

    def __post_init__(self) -> None:
        when = as_utc(self.checked_at)
        object.__setattr__(self, "checked_at", when)
        if when < self.origin.as_of:
            raise ValueError("resolution clock cannot predate the origin")
        details = (self.target, self.direction, self.log_return, self.horizon_error)
        if self.status is OutcomeStatus.PENDING:
            if (
                when >= self.origin.matures_at
                or self.revision is not None
                or self.availability_cutoff is not None
                or self.calendar_version is not None
                or self.reason is not None
                or any(item is not None for item in details)
            ):
                raise ValueError("pending has no durable resolution evidence")
            return

        if type(self.revision) is not int or self.revision < 1 or self.availability_cutoff is None:
            raise ValueError("mature outcome requires a revision and availability cutoff")
        cutoff = as_utc(self.availability_cutoff)
        object.__setattr__(self, "availability_cutoff", cutoff)
        if not self.origin.matures_at <= cutoff <= when or (
            self.revision == 1 and cutoff != self.origin.matures_at
        ):
            raise ValueError("invalid outcome availability cutoff")
        if self.status is OutcomeStatus.UNRESOLVED:
            if not isinstance(self.reason, LabelReason) or any(
                item is not None for item in details
            ):
                raise ValueError("unresolved has only an explicit reason, never a class")
            return
        base, target, span = self.origin.base, self.target, self.origin.session
        if (
            self.status is not OutcomeStatus.RESOLVED
            or not self.calendar_version
            or base is None
            or target is None
            or span is None
            or not _usable(target, self.origin.policy, cutoff)
            or not span.contains(target.event_at)
            or target.event_at < base.event_at
            or self.horizon_error != target.event_at - self.origin.target_at
            or abs(target.event_at - self.origin.target_at) > self.origin.policy.tolerance
            or self.reason is not None
            or self.log_return != log_return(base.price, target.price)
            or self.log_return is None
            or self.direction is not classify_return(self.log_return, self.origin.policy.delta)
        ):
            raise ValueError("invalid resolved label evidence")

    @property
    def actual_elapsed(self) -> timedelta | None:
        if self.target is None or self.origin.base is None:
            return None
        return self.target.event_at - self.origin.base.event_at


def _in_scope(row: Observation, policy: LabelPolicy, cutoff: datetime) -> bool:
    # First choose the latest revision known by the cutoff for this key/source.
    # An UNKNOWN availability revision can suppress an older revision after its
    # actual ingest boundary, but is never evidence for a price.
    return (
        row.asset is _GOLD
        and row.source_id == policy.source_id
        and row.origin is policy.origin
        and row.available_at <= cutoff
    )


def _usable(row: Observation, policy: LabelPolicy, cutoff: datetime) -> bool:
    return (
        _in_scope(row, policy, cutoff)
        and row.event_at <= row.available_at
        and row.kind is QuoteKind.QUOTE
        and row.quality is Quality.VALID
        and (
            row.basis in _KNOWN_TIME
            or (policy.allow_estimates and row.basis is AvailabilityBasis.CONSERVATIVE_ESTIMATE)
        )
    )


def _match_quote(
    observations: Iterable[Observation],
    *,
    policy: LabelPolicy,
    cutoff: datetime,
    in_window: Callable[[Observation], bool],
    rank: Callable[[Observation], tuple[timedelta, datetime, str]],
) -> tuple[Observation | None, bool]:
    latest: dict[str, set[Observation]] = {}
    for row in observations:
        if not _in_scope(row, policy, cutoff):
            continue
        key = row.event_key
        revisions = latest.get(key)
        if not revisions:
            latest[key] = {row}
            continue
        revision = next(iter(revisions)).revision
        if row.revision > revision:
            latest[key] = {row}
        elif row.revision == revision:
            revisions.add(row)

    best: Observation | None = None
    by_instant: dict[datetime, Decimal] = {}
    for revisions in latest.values():
        # Window checks happen only AFTER collapsing known revisions. Conflicts
        # on completely irrelevant timestamps never taint an earlier window.
        relevant = tuple(row for row in revisions if in_window(row))
        if not relevant:
            continue
        if len(revisions) > 1 or any(row.quality is Quality.CONFLICT for row in relevant):
            return None, True
        row = relevant[0]
        if not _usable(row, policy, cutoff):
            continue
        price = row.price
        prior_price = by_instant.setdefault(row.event_at, price)
        if prior_price != price:
            return None, True
        if best is None or rank(row) < rank(best):
            best = row
    return best, False


def decide_label_origin(
    observations: Iterable[Observation],
    *,
    as_of: datetime,
    calendar: MarketCalendar,
    policy: LabelPolicy,
) -> LabelOrigin:
    """Use only the calendar and quote revisions knowable at scheduled cutoff.

    Callers may pass bounded candidates, but need all revisions of any logical
    key touching the lookback window. Filtering rows by event time before
    including superseding revisions can revive a revoked observation.
    """
    cutoff = as_utc(as_of)
    view = calendar.asof(cutoff, origin=policy.origin)
    if view is None:
        return LabelOrigin(cutoff, policy, None, None, None, LabelReason.SESSION_UNKNOWN)
    span = view.assess_span(
        asset=_GOLD,
        source_id=policy.calendar_source_id,
        starts_at=cutoff,
        ends_at=target_at(cutoff),
    )
    if span.session is None:
        return LabelOrigin(cutoff, policy, view.version, None, None, _session_reason(span.state))
    session = span.session
    base, conflict = _match_quote(
        observations,
        policy=policy,
        cutoff=cutoff,
        in_window=lambda row: (
            _ZERO <= cutoff - row.event_at <= policy.base_max_age and session.contains(row.event_at)
        ),
        rank=lambda row: (cutoff - row.event_at, row.event_at, row.event_key),
    )
    reason = (
        None
        if base is not None
        else (LabelReason.SOURCE_CONFLICT if conflict else LabelReason.BASE_UNAVAILABLE)
    )
    return LabelOrigin(cutoff, policy, view.version, session, base, reason)


def _session_reason(state: SessionState) -> LabelReason:
    return (
        LabelReason.MARKET_CLOSED if state is SessionState.CLOSED else LabelReason.SESSION_UNKNOWN
    )


def _resolve_candidate(
    origin: LabelOrigin,
    observations: Iterable[Observation],
    calendar: MarketCalendar,
    cutoff: datetime,
) -> tuple[Observation | None, LabelReason | None, str | None]:
    view = calendar.asof(cutoff, origin=origin.policy.origin)
    version = view.version if view is not None else None
    base, original_session = origin.base, origin.session
    if base is None or original_session is None:
        return None, origin.reason, version
    if view is None:
        return None, LabelReason.SESSION_UNKNOWN, None
    span = view.assess_span(
        asset=_GOLD,
        source_id=origin.policy.calendar_source_id,
        starts_at=base.event_at,
        ends_at=origin.target_at,
    )
    session = span.session
    if session is None:
        return None, _session_reason(span.state), version
    target, conflict = _match_quote(
        observations,
        policy=origin.policy,
        cutoff=cutoff,
        in_window=lambda row: (
            abs(row.event_at - origin.target_at) <= origin.policy.tolerance
            and row.event_at >= base.event_at
            and session.contains(row.event_at)
            and original_session.contains(row.event_at)
        ),
        rank=lambda row: (abs(row.event_at - origin.target_at), row.event_at, row.event_key),
    )
    reason = (
        None
        if target is not None
        else (LabelReason.SOURCE_CONFLICT if conflict else LabelReason.TARGET_UNAVAILABLE)
    )
    return target, reason, version


def resolve_label(
    origin: LabelOrigin,
    observations: Iterable[Observation],
    *,
    now: datetime,
    calendar: MarketCalendar,
    previous: LabelOutcome | None = None,
) -> LabelOutcome:
    """Resolve first against maturity; explicit corrections can observe later evidence.

    Persist each changed mature result as an append-only revision. Rechecking
    without material evidence change returns the prior object unchanged, even if
    called later. A late outcome never edits the origin's reference or eligibility.
    Pass all revisions of keys that touch the matching window (as with origins);
    a corrected timestamp can move the latest revision outside that window.
    """
    when = as_utc(now)
    if when < origin.as_of:
        raise ValueError("resolution clock cannot predate the origin")
    if previous is not None and (
        previous.origin != origin
        or previous.revision is None
        or previous.revision < 1
        or previous.status is OutcomeStatus.PENDING
        or previous.checked_at > when
    ):
        raise ValueError("a prior mature revision for this origin is required")
    if when < origin.matures_at:
        return LabelOutcome(origin=origin, checked_at=when, status=OutcomeStatus.PENDING)

    cutoff = origin.matures_at if previous is None else when
    target, reason, version = _resolve_candidate(origin, observations, calendar, cutoff)
    base = origin.base
    value = (
        log_return(base.price, target.price) if base is not None and target is not None else None
    )
    result = LabelOutcome(
        origin=origin,
        checked_at=when,
        status=OutcomeStatus.RESOLVED if value is not None else OutcomeStatus.UNRESOLVED,
        calendar_version=version,
        availability_cutoff=cutoff,
        revision=1 if previous is None or previous.revision is None else previous.revision + 1,
        target=target,
        reason=reason,
        direction=classify_return(value, origin.policy.delta) if value is not None else None,
        log_return=value,
        horizon_error=target.event_at - origin.target_at if target is not None else None,
    )

    if previous is None:
        return result
    semantic_result = (result.status, result.reason, result.target)
    semantic_previous = (previous.status, previous.reason, previous.target)
    if semantic_result == semantic_previous:
        return previous
    if when == previous.checked_at:
        raise ValueError("changed outcome revision requires a later check time")
    return result
