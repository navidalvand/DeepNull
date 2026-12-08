"""Causal text-free features over bounded collections and declared feed coverage."""

import re
from collections.abc import Callable, Hashable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from math import fsum
from typing import Final

from deepnull.clock import as_utc
from deepnull.domain.observations import DataOrigin
from deepnull.news.rules import (
    ENCODER_VERSION,
    EventType,
    Materiality,
    Relevance,
    ReportStatus,
    RuleAnnotation,
)

WINDOWS_MINUTES: Final = (15, 30, 60, 240)
AGGREGATE_VERSION: Final = "causal-news-windows:v1"
MAX_INPUT_ROWS: Final = 4096  # per input stream; never silently truncate evidence
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_SHA = re.compile(r"[a-f0-9]{64}")
_EVENTS: Final = tuple(
    event for event in EventType if event not in (EventType.OTHER, EventType.UNKNOWN)
)


class AggregationError(ValueError):
    """Fixed diagnostic only; does not echo article/source payloads."""


class CoverageState(StrEnum):
    COMPLETE = "COMPLETE"
    PARTIAL = "PARTIAL"
    UNAVAILABLE = "UNAVAILABLE"


class Pressure(StrEnum):
    UP = "UP"
    DOWN = "DOWN"
    NEUTRAL = "NEUTRAL"
    UNCLEAR = "UNCLEAR"


def _checked_time(value: datetime) -> datetime:
    try:
        return as_utc(value)
    except (ValueError, OverflowError):
        raise AggregationError("INVALID_TIME") from None


def _check_inputs(*ids: str) -> None:
    if not all(
        isinstance(value, str) and len(value) <= 128 and _ID.fullmatch(value) for value in ids
    ):
        raise AggregationError("INVALID_ID")


def _versioned(revision: int, origin: DataOrigin) -> None:
    if type(revision) is not int or not 1 <= revision < 2**31 or not isinstance(origin, DataOrigin):
        raise AggregationError("INVALID_REVISION")


def _sha(value: str) -> None:
    if not isinstance(value, str) or len(value) != 64 or not _SHA.fullmatch(value):
        raise AggregationError("INVALID_DIGEST")


def _in_origin(source_id: str, origin: DataOrigin) -> None:
    if source_id.startswith("fixture:") != (origin is DataOrigin.FIXTURE):
        raise AggregationError("INVALID_ORIGIN")


@dataclass(frozen=True, slots=True, kw_only=True)
class NewsEventRevision:
    """Immutable article + annotation revision; semantic scores here are not probabilities."""

    annotation: RuleAnnotation
    recorded_at: datetime
    origin: DataOrigin
    revision: int = 1
    withdrawn: bool = False
    usd_pressure: Pressure = Pressure.UNCLEAR
    xau_pressure: Pressure = Pressure.UNCLEAR

    def __post_init__(self) -> None:
        _versioned(self.revision, self.origin)
        if (
            not isinstance(self.annotation, RuleAnnotation)
            or not isinstance(self.usd_pressure, Pressure)
            or not isinstance(self.xau_pressure, Pressure)
            or type(self.withdrawn) is not bool
        ):
            raise AggregationError("INVALID_ANNOTATION")
        a = self.annotation
        _check_inputs(a.source_id, a.article_id, a.publisher_group)
        _in_origin(a.source_id, self.origin)
        _sha(a.content_sha256)
        if (
            a.encoder_version != ENCODER_VERSION
            or not isinstance(a.relevance, Relevance)
            or not isinstance(a.event_type, EventType)
            or not isinstance(a.materiality, Materiality)
            or not isinstance(a.report_status, ReportStatus)
            or not isinstance(a.candidate_events, tuple)
            or len(a.candidate_events) > len(_EVENTS)
            or any(not isinstance(e, EventType) or e not in _EVENTS for e in a.candidate_events)
            or len(a.candidate_events) != len(set(a.candidate_events))
            or ((a.relevance is Relevance.RELEVANT) != bool(a.candidate_events))
            or (
                a.relevance is Relevance.RELEVANT
                and a.event_type is not EventType.UNKNOWN
                and a.event_type not in a.candidate_events
            )
        ):
            raise AggregationError("INVALID_ANNOTATION")
        first, article_at, annotation_at, recorded_at = (
            _checked_time(a.first_seen_at),
            _checked_time(a.article_available_at),
            _checked_time(a.available_at),
            _checked_time(self.recorded_at),
        )
        published = _checked_time(a.published_at) if a.published_at is not None else None
        if not first <= article_at <= annotation_at <= recorded_at:
            raise AggregationError("INVALID_TIME")
        object.__setattr__(
            self,
            "annotation",
            replace(
                a,
                first_seen_at=first,
                article_available_at=article_at,
                available_at=annotation_at,
                published_at=published,
            ),
        )
        object.__setattr__(self, "recorded_at", recorded_at)

    @property
    def event_at(self) -> datetime:
        return self.annotation.published_at or self.annotation.first_seen_at

    @property
    def event_key(self) -> tuple[str, str]:
        return self.annotation.source_id, self.annotation.article_id

    @property
    def versioned_key(self) -> tuple[str, str, str]:
        return *self.event_key, self.annotation.content_sha256


@dataclass(frozen=True, slots=True, kw_only=True)
class ClusterMembershipRevision:
    """Membership for the exact article content revision, known only from available_at."""

    source_id: str
    article_id: str
    content_sha256: str
    cluster_id: str | None
    available_at: datetime
    origin: DataOrigin
    revision: int = 1

    def __post_init__(self) -> None:
        _versioned(self.revision, self.origin)
        _check_inputs(self.source_id, self.article_id)
        _in_origin(self.source_id, self.origin)
        _sha(self.content_sha256)
        if self.cluster_id is not None:
            _check_inputs(self.cluster_id)
        object.__setattr__(self, "available_at", _checked_time(self.available_at))

    @property
    def versioned_key(self) -> tuple[str, str, str]:
        return self.source_id, self.article_id, self.content_sha256


@dataclass(frozen=True, slots=True, kw_only=True)
class NewsCoverage:
    """Coverage of a declared publisher scope, not a claim about all news."""

    origin: DataOrigin
    state: CoverageState
    available_at: datetime
    publisher_groups: tuple[str, ...]
    covered_from: datetime | None = None
    covered_until: datetime | None = None
    revision: int = 1

    def __post_init__(self) -> None:
        _versioned(self.revision, self.origin)
        if (
            not isinstance(self.state, CoverageState)
            or not isinstance(self.publisher_groups, tuple)
            or len(self.publisher_groups) > 256
        ):
            raise AggregationError("INVALID_COVERAGE")
        _check_inputs(*self.publisher_groups)
        groups = tuple(sorted(set(self.publisher_groups)))
        if len(groups) != len(self.publisher_groups):
            raise AggregationError("INVALID_COVERAGE")
        available = _checked_time(self.available_at)
        if self.state is CoverageState.UNAVAILABLE:
            if self.covered_from is not None or self.covered_until is not None:
                raise AggregationError("INVALID_COVERAGE")
        else:
            if not groups or self.covered_from is None or self.covered_until is None:
                raise AggregationError("INVALID_COVERAGE")
            start, end = _checked_time(self.covered_from), _checked_time(self.covered_until)
            if not start < end <= available:
                raise AggregationError("INVALID_COVERAGE")
            object.__setattr__(self, "covered_from", start)
            object.__setattr__(self, "covered_until", end)
        object.__setattr__(self, "publisher_groups", groups)
        object.__setattr__(self, "available_at", available)


@dataclass(frozen=True, slots=True, kw_only=True)
class WindowFeatures:
    minutes: int
    coverage: CoverageState
    relevant_articles: int | None = None
    relevant_clusters: int | None = None
    unclear_clusters: int | None = None
    publisher_group_count: int | None = None
    multi_publisher_clusters: int | None = None
    # Counts of clusters (not articles) with at least one mention of each topic;
    # totals can exceed relevant_clusters when a cluster has multiple topics.
    event_counts: tuple[tuple[EventType, int], ...] | None = None
    materiality_counts: tuple[tuple[Materiality, int], ...] | None = None
    report_status_counts: tuple[tuple[ReportStatus, int], ...] | None = None
    first_seen_only_articles: int | None = None
    newest_event_age_seconds: float | None = None
    usd_pressure_clusters: int | None = None
    xau_pressure_clusters: int | None = None
    decayed_usd_pressure: float | None = None
    decayed_xau_pressure: float | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class NewsAggregate:
    as_of: datetime
    origin: DataOrigin
    windows: tuple[WindowFeatures, ...]
    coverage: NewsCoverage | None
    pressure_half_life: timedelta | None
    # (source_id, article_id, visible event revision, content hash, membership revision)
    lineage: tuple[tuple[str, str, int, str, int | None], ...]
    version: str = AGGREGATE_VERSION


def _bounded[T](rows: Iterable[T]) -> Iterable[T]:
    for i, row in enumerate(rows):
        if i >= MAX_INPUT_ROWS:
            raise AggregationError("INPUT_LIMIT")
        yield row


def _latest[T, R: (int, tuple[datetime, int])](
    rows: Iterable[T], key: Callable[[T], Hashable], rank: Callable[[T], R]
) -> dict[Hashable, T]:
    latest: dict[Hashable, T] = {}
    conflicts: set[Hashable] = set()
    for row in rows:
        identity = key(row)
        old = latest.get(identity)
        if old is None or rank(row) > rank(old):
            latest[identity] = row
            conflicts.discard(identity)
        elif rank(row) == rank(old) and row != old:
            conflicts.add(identity)
    if conflicts:
        raise AggregationError("CONFLICTING_REVISION")
    return latest


def _window_coverage(view: NewsCoverage | None, start: datetime, end: datetime) -> CoverageState:
    if (
        view is None
        or view.state is CoverageState.UNAVAILABLE
        or view.covered_from is None
        or view.covered_until is None
        or view.covered_until <= start
        or view.covered_from > end
    ):
        return CoverageState.UNAVAILABLE
    if (
        view.state is CoverageState.COMPLETE
        and view.covered_from <= start
        and view.covered_until >= end
    ):
        return CoverageState.COMPLETE
    return CoverageState.PARTIAL


def _clusters(
    rows: list[NewsEventRevision],
    memberships: dict[Hashable, ClusterMembershipRevision],
) -> tuple[tuple[NewsEventRevision, ...], ...]:
    # Transitive exact-content and explicit as-of membership edges. If an exact
    # repost has a different cluster ID neither cluster may be counted twice.
    parents = list(range(len(rows)))

    def root(i: int) -> int:
        while parents[i] != i:
            parents[i] = parents[parents[i]]
            i = parents[i]
        return i

    edges: dict[tuple[str, str], int] = {}
    for i, row in enumerate(rows):
        keys = [("digest", row.annotation.content_sha256)]
        membership = memberships.get(row.versioned_key)
        if membership is not None and membership.cluster_id is not None:
            keys.append(("cluster", membership.cluster_id))
        for key in keys:
            other = edges.setdefault(key, i)
            parents[root(other)] = root(i)

    grouped: dict[int, list[NewsEventRevision]] = {}
    for i, row in enumerate(rows):
        grouped.setdefault(root(i), []).append(row)
    return tuple(tuple(group) for group in grouped.values())


def _dedup_content(rows: tuple[NewsEventRevision, ...]) -> tuple[NewsEventRevision, ...]:
    # Earliest captured copy represents an exact syndication group; many
    # publisher names for those exact bytes cannot imply independent reports.
    unique: dict[str, NewsEventRevision] = {}
    for row in sorted(rows, key=lambda a: (a.annotation.first_seen_at, a.recorded_at, a.event_key)):
        unique.setdefault(row.annotation.content_sha256, row)
    return tuple(unique.values())


def _decayed(
    evidence: list[tuple[datetime, Pressure]], cutoff: datetime, half_life: timedelta | None
) -> float | None:
    if not evidence or half_life is None:
        return None
    # Relative weights have the same normalized mean as absolute exponential
    # decay and keep at least one nonzero weight even with tiny half-lives.
    newest = max(time for time, _ in evidence)
    if newest > cutoff:  # defensive: window eligibility has already checked this
        raise AggregationError("INVALID_TIME")
    weights = [0.5 ** ((newest - time) / half_life) for time, _ in evidence]
    polarity = {Pressure.UP: 1.0, Pressure.DOWN: -1.0, Pressure.NEUTRAL: 0.0}
    return fsum(w * polarity[p] for w, (_, p) in zip(weights, evidence, strict=True)) / fsum(
        weights
    )


def _cluster_pressure(
    rows: tuple[NewsEventRevision, ...], *, usd: bool
) -> tuple[datetime, Pressure] | None:
    informative = [(row.event_at, row.usd_pressure if usd else row.xau_pressure) for row in rows]
    valid = [record for record in informative if record[1] is not Pressure.UNCLEAR]
    if len({p for _, p in valid}) != 1:
        # Distinct known wordings disagree; no majority vote or fake neutral.
        return None
    return min(valid, key=lambda record: record[0])


def _analyze_window(
    *,
    rows: list[NewsEventRevision],
    minutes: int,
    cutoff: datetime,
    memberships: dict[Hashable, ClusterMembershipRevision],
    pressure_half_life: timedelta | None,
) -> WindowFeatures:
    count = unclear = multi = n_articles = first_seen_only = 0
    newest: datetime | None = None
    all_groups: set[str] = set()
    event_counts = dict.fromkeys(_EVENTS, 0)
    materiality_counts = dict.fromkeys(Materiality, 0)
    report_counts = dict.fromkeys(ReportStatus, 0)
    usd: list[tuple[datetime, Pressure]] = []
    xau: list[tuple[datetime, Pressure]] = []

    for cluster in _clusters(rows, memberships):
        relevant = tuple(row for row in cluster if row.annotation.relevance is Relevance.RELEVANT)
        if not relevant:
            unclear += 1
            continue
        same_event = _dedup_content(relevant)
        groups = {item.annotation.publisher_group for item in same_event}
        count += 1
        n_articles += len(same_event)
        first_seen_only += sum(item.annotation.published_at is None for item in same_event)
        multi += int(len(groups) >= 2)
        all_groups.update(groups)
        current = max(row.event_at for row in same_event)
        newest = current if newest is None else max(newest, current)
        for event in {event for row in same_event for event in row.annotation.candidate_events}:
            event_counts[event] += 1
        materialities = {row.annotation.materiality for row in same_event}
        materiality = next(iter(materialities)) if len(materialities) == 1 else Materiality.UNCLEAR
        materiality_counts[materiality] += 1
        report_states = {row.annotation.report_status for row in same_event}
        report = next(iter(report_states)) if len(report_states) == 1 else ReportStatus.UNCLEAR
        report_counts[report] += 1
        # Exact copies do not create more votes; conflicting present semantic
        # evidence (even among exact copies) is explicitly unknown.
        u, x = _cluster_pressure(relevant, usd=True), _cluster_pressure(relevant, usd=False)
        if u is not None:
            usd.append(u)
        if x is not None:
            xau.append(x)

    return WindowFeatures(
        minutes=minutes,
        coverage=CoverageState.COMPLETE,
        relevant_articles=n_articles,
        relevant_clusters=count,
        unclear_clusters=unclear,
        publisher_group_count=len(all_groups),
        multi_publisher_clusters=multi,
        event_counts=tuple(event_counts.items()),
        materiality_counts=tuple(materiality_counts.items()),
        report_status_counts=tuple(report_counts.items()),
        first_seen_only_articles=first_seen_only,
        newest_event_age_seconds=(cutoff - newest).total_seconds() if newest is not None else None,
        usd_pressure_clusters=len(usd),
        xau_pressure_clusters=len(xau),
        decayed_usd_pressure=_decayed(usd, cutoff, pressure_half_life),
        decayed_xau_pressure=_decayed(xau, cutoff, pressure_half_life),
    )


def aggregate_news(
    *,
    as_of: datetime,
    origin: DataOrigin,
    events: Iterable[NewsEventRevision],
    memberships: Iterable[ClusterMembershipRevision] = (),
    coverage: Iterable[NewsCoverage] = (),
    pressure_half_life: timedelta | None = None,
) -> NewsAggregate:
    """Active distinct clusters in (cutoff - window, cutoff], never novel events.

    Callers must pass all known revisions of any candidate article (even if a
    later correction moves the timestamp outside the query window). Explicitly
    complete coverage of the approved scope is required to represent a zero.
    The half-life is an experiment parameter, not a trading/forecast coefficient.
    """
    cutoff = _checked_time(as_of)
    if not isinstance(origin, DataOrigin) or (
        pressure_half_life is not None
        and (not isinstance(pressure_half_life, timedelta) or pressure_half_life <= timedelta(0))
    ):
        raise AggregationError("INVALID_AGGREGATION_CONFIG")
    coverage_view = _latest(
        (v for v in _bounded(coverage) if v.origin is origin and v.available_at <= cutoff),
        key=lambda _: 0,
        rank=lambda r: (r.available_at, r.revision),
    ).get(0)
    groups = frozenset(coverage_view.publisher_groups) if coverage_view is not None else frozenset()
    revisions = _latest(
        (v for v in _bounded(events) if v.origin is origin and v.recorded_at <= cutoff),
        key=lambda r: r.event_key,
        rank=lambda r: r.revision,
    )
    recent: list[NewsEventRevision] = []
    try:
        horizon = cutoff - timedelta(minutes=max(WINDOWS_MINUTES))
    except OverflowError:
        raise AggregationError("INVALID_TIME") from None
    for row in revisions.values():
        article = row.annotation
        if (
            not row.withdrawn
            and article.publisher_group in groups
            and horizon < row.event_at <= cutoff
            and (
                article.published_at is None or article.published_at <= article.article_available_at
            )
            and article.relevance is not Relevance.NO_MATCH
        ):
            recent.append(row)
    recent.sort(key=lambda row: (row.event_at, row.event_key))
    eligible_keys = {row.versioned_key for row in recent}
    active_memberships = _latest(
        (
            m
            for m in _bounded(memberships)
            if m.origin is origin and m.available_at <= cutoff and m.versioned_key in eligible_keys
        ),
        key=lambda r: r.versioned_key,
        rank=lambda r: r.revision,
    )
    for row in recent:
        membership = active_memberships.get(row.versioned_key)
        if membership is not None and membership.available_at < row.annotation.article_available_at:
            raise AggregationError("INVALID_MEMBERSHIP_TIME")
    windows: list[WindowFeatures] = []
    used: set[tuple[str, str, int, str, int | None]] = set()
    for minutes in WINDOWS_MINUTES:
        start = cutoff - timedelta(minutes=minutes)
        status = _window_coverage(coverage_view, start, cutoff)
        if status is not CoverageState.COMPLETE:
            windows.append(WindowFeatures(minutes=minutes, coverage=status))
            continue
        rows = [row for row in recent if row.event_at > start]
        windows.append(
            _analyze_window(
                rows=rows,
                minutes=minutes,
                cutoff=cutoff,
                memberships=active_memberships,
                pressure_half_life=pressure_half_life,
            )
        )
        for row in rows:
            member = active_memberships.get(row.versioned_key)
            used.add(
                (
                    *row.event_key,
                    row.revision,
                    row.annotation.content_sha256,
                    member.revision if member is not None else None,
                )
            )
    return NewsAggregate(
        as_of=cutoff,
        origin=origin,
        windows=tuple(windows),
        coverage=coverage_view,
        pressure_half_life=pressure_half_life,
        lineage=tuple(sorted(used)),
    )
