"""Explicit, point-in-time market calendars. No market hours are inferred."""

from bisect import bisect_right
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from itertools import pairwise
from types import MappingProxyType
from typing import Final

from deepnull.clock import as_utc
from deepnull.domain.assets import Asset
from deepnull.domain.observations import DataOrigin


class SessionState(StrEnum):
    OPEN = "OPEN"
    CLOSED = "CLOSED"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True, kw_only=True)
class MarketSession:
    """A declared half-open interval for one exact asset/source scope."""

    asset: Asset
    source_id: str | None
    starts_at: datetime
    ends_at: datetime
    state: SessionState

    def __post_init__(self) -> None:
        if not isinstance(self.asset, Asset) or not isinstance(self.state, SessionState):
            raise TypeError("explicit calendar asset and state required")
        if self.source_id is not None and not self.source_id.strip():
            raise ValueError("use None for the asset-wide scope")
        start, end = as_utc(self.starts_at), as_utc(self.ends_at)
        if end <= start:
            raise ValueError("calendar interval must have positive duration")
        object.__setattr__(self, "starts_at", start)
        object.__setattr__(self, "ends_at", end)

    def contains(self, instant: datetime) -> bool:
        return self.starts_at <= as_utc(instant) < self.ends_at


type _Scope = tuple[Asset, str | None]


@dataclass(frozen=True, slots=True)
class _Intervals:
    starts: tuple[datetime, ...]
    sessions: tuple[MarketSession, ...]

    def at(self, instant: datetime) -> MarketSession | None:
        i = bisect_right(self.starts, instant) - 1
        if i >= 0 and self.sessions[i].contains(instant):
            return self.sessions[i]
        return None


@dataclass(frozen=True, slots=True)
class SessionAssessment:
    state: SessionState
    session: MarketSession | None = None


_UNKNOWN: Final = SessionAssessment(SessionState.UNKNOWN)
_CLOSED: Final = SessionAssessment(SessionState.CLOSED)


@dataclass(frozen=True, slots=True, kw_only=True)
class CalendarVersion:
    """Complete immutable snapshot, recorded as knowable at known_at."""

    version: str
    known_at: datetime
    sessions: tuple[MarketSession, ...]
    origin: DataOrigin
    _index: Mapping[_Scope, _Intervals] = field(init=False, repr=False, compare=False, hash=False)

    def __post_init__(self) -> None:
        if not self.version.strip() or not isinstance(self.origin, DataOrigin):
            raise ValueError("explicit calendar version and cohort required")
        object.__setattr__(self, "known_at", as_utc(self.known_at))
        groups: dict[_Scope, list[MarketSession]] = {}
        for row in self.sessions:
            if not isinstance(row, MarketSession):
                raise TypeError("market session records required")
            groups.setdefault((row.asset, row.source_id), []).append(row)
        index: dict[_Scope, _Intervals] = {}
        for scope, rows in groups.items():
            ordered = tuple(sorted(rows, key=lambda row: row.starts_at))
            if any(right.starts_at < left.ends_at for left, right in pairwise(ordered)):
                raise ValueError("overlapping calendar intervals in one version/scope")
            index[scope] = _Intervals(tuple(row.starts_at for row in ordered), ordered)
        normalized = tuple(
            sorted(
                (row for group in index.values() for row in group.sessions),
                key=lambda row: (row.asset.value, row.source_id or "", row.starts_at),
            )
        )
        object.__setattr__(self, "sessions", normalized)
        object.__setattr__(self, "_index", MappingProxyType(index))

    def session_at(
        self, *, asset: Asset, source_id: str | None, instant: datetime
    ) -> MarketSession | None:
        """Return the exact scope or no coverage. Never fall back to another source."""
        if not isinstance(asset, Asset):
            raise TypeError("explicit calendar asset required")
        if source_id is not None and not source_id.strip():
            raise ValueError("use None for the asset-wide scope")
        when = as_utc(instant)
        intervals = self._index.get((asset, source_id))
        return intervals.at(when) if intervals is not None else None

    def assess_span(
        self, *, asset: Asset, source_id: str | None, starts_at: datetime, ends_at: datetime
    ) -> SessionAssessment:
        """The closed time span, including the target instant, must be one open session."""
        start, end = as_utc(starts_at), as_utc(ends_at)
        if end < start:
            raise ValueError("inverted calendar span")
        first = self.session_at(asset=asset, source_id=source_id, instant=start)
        if first is None or first.state is SessionState.UNKNOWN:
            return _UNKNOWN
        if first.state is SessionState.CLOSED or not first.contains(end):
            # Even adjacent opens are different declared sessions. A base must
            # never be carried across an interval boundary.
            return _CLOSED
        return SessionAssessment(SessionState.OPEN, first)


@dataclass(frozen=True, slots=True)
class MarketCalendar:
    """Choose one whole calendar version available at cutoff, per cohort."""

    versions: tuple[CalendarVersion, ...]
    _versions: Mapping[DataOrigin, tuple[CalendarVersion, ...]] = field(
        init=False, repr=False, compare=False, hash=False
    )
    _known_times: Mapping[DataOrigin, tuple[datetime, ...]] = field(
        init=False, repr=False, compare=False, hash=False
    )

    def __post_init__(self) -> None:
        versions = tuple(sorted(self.versions, key=lambda v: (v.origin.value, v.known_at)))
        by_origin: dict[DataOrigin, list[CalendarVersion]] = {}
        seen: set[tuple[DataOrigin, str]] = set()
        for version in versions:
            key = (version.origin, version.version)
            group = by_origin.setdefault(version.origin, [])
            if key in seen or (group and group[-1].known_at == version.known_at):
                raise ValueError("ambiguous calendar version or effective time")
            seen.add(key)
            group.append(version)
        object.__setattr__(self, "versions", versions)
        object.__setattr__(
            self,
            "_versions",
            MappingProxyType({key: tuple(value) for key, value in by_origin.items()}),
        )
        object.__setattr__(
            self,
            "_known_times",
            MappingProxyType(
                {key: tuple(v.known_at for v in group) for key, group in by_origin.items()}
            ),
        )

    def asof(self, cutoff: datetime, *, origin: DataOrigin) -> CalendarVersion | None:
        if not isinstance(origin, DataOrigin):
            raise TypeError("explicit calendar cohort required")
        when = as_utc(cutoff)
        i = bisect_right(self._known_times.get(origin, ()), when) - 1
        return self._versions[origin][i] if i >= 0 else None
