"""Strict point-in-time market features, shared by offline and online paths."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Context, localcontext
from hashlib import sha256
from itertools import islice
from json import dumps
from typing import Final

from deepnull.clock import as_utc, utc_iso
from deepnull.domain.assets import Asset, economic_reference
from deepnull.domain.forecast import Reason, log_return
from deepnull.domain.observations import DataOrigin, Observation, ObservationConflict, latest_asof
from deepnull.features.calendar import MarketCalendar, MarketSession, SessionState

_VERSION: Final = "market-v1"
_MAX_OBSERVATIONS: Final = 50_000
_ALLOWED_WINDOWS: Final = (15, 30, 60, 120, 240)
_PREFIX: Final = {
    Asset.GOLD_18K_IRR_PER_GRAM: "gold",
    Asset.USD_IRR_FREE: "usd",
    Asset.XAUUSD_USD_PER_TROY_OZ: "xau",
    Asset.USDT_IRR: "usdt",
}


class FeatureInputError(ValueError):
    """Invalid or unverifiable feature input."""


@dataclass(frozen=True, slots=True, kw_only=True)
class QuoteRequirement:
    asset: Asset
    source_id: str
    max_age: timedelta

    def __post_init__(self) -> None:
        if (
            not isinstance(self.asset, Asset)
            or not self.source_id.strip()
            or not timedelta(0) < self.max_age <= timedelta(hours=4)
        ):
            raise FeatureInputError("invalid point-in-time quote requirement")


@dataclass(frozen=True, slots=True)
class Provenance:
    key: str
    asset: Asset
    source_id: str
    event_key: str
    revision: int
    payload_sha256: str
    event_at: datetime
    available_at: datetime
    calendar_version: str
    price_decimal: str

    def fingerprint(self) -> tuple[object, ...]:
        return (
            self.key,
            self.asset.value,
            self.source_id,
            self.event_key,
            self.revision,
            self.payload_sha256,
            utc_iso(self.event_at),
            utc_iso(self.available_at),
            self.calendar_version,
            self.price_decimal,
        )


@dataclass(frozen=True, slots=True)
class FeatureIssue:
    key: str
    asset: Asset
    source_id: str
    at: datetime
    reason: Reason
    calendar_version: str | None
    conflicts: tuple[Provenance, ...] = ()


@dataclass(frozen=True, slots=True)
class FeatureSnapshot:
    as_of: datetime
    grid_minutes: int
    origin: DataOrigin
    calendar_version: str | None
    feature_version: str
    values: tuple[tuple[str, float | None], ...]
    provenance: tuple[Provenance, ...]
    missing: tuple[str, ...]
    issues: tuple[FeatureIssue, ...]
    snapshot_sha256: str

    def vector(self) -> dict[str, float | None]:
        return dict(self.values)


def build_market_snapshot(
    observations: Iterable[Observation],
    requirements: tuple[QuoteRequirement, ...],
    *,
    as_of: datetime,
    grid_minutes: int,
    origin: DataOrigin,
    calendar: MarketCalendar | None = None,
    session_start: datetime | None = None,
    session_end: datetime | None = None,
    calendar_version: str | None = None,
    windows: tuple[int, ...] = _ALLOWED_WINDOWS,
) -> FeatureSnapshot:
    """Use the exact source's schedule and revisions knowable at each point.

    Observed features require versioned calendars: a single supplied interval
    cannot establish independent FX/XAU/USDT sessions or historical openings.
    Legacy bounds are retained solely for an entirely synthetic pure caller.
    """
    t = as_utc(as_of)
    if (
        grid_minutes not in (5, 10, 15, 30, 60)
        or not isinstance(origin, DataOrigin)
        or not 1 <= len(requirements) <= len(Asset)
        or len({q.asset for q in requirements}) != len(requirements)
        or not windows
        or tuple(sorted(set(windows))) != windows
        or any(w not in _ALLOWED_WINDOWS for w in windows)
    ):
        raise FeatureInputError("invalid or unaligned market feature window")
    if calendar is not None and not isinstance(calendar, MarketCalendar):
        raise FeatureInputError("versioned market calendar required")
    if origin is DataOrigin.OBSERVED and (
        calendar is None
        or any(q.source_id.strip().casefold().startswith("fixture:") for q in requirements)
    ):
        raise FeatureInputError("observed features require a calendar and non-fixture sources")
    observed_version = calendar.asof(t, origin=origin) if calendar is not None else None
    legacy: tuple[datetime, datetime, str] | None = None
    if calendar is None:
        if session_start is None or session_end is None or not calendar_version:
            raise FeatureInputError("fixture bounds and calendar version are required")
        start, end = as_utc(session_start), as_utc(session_end)
        if not calendar_version.strip() or not start <= t < end:
            raise FeatureInputError("invalid fixture session bounds")
        legacy = (start, end, calendar_version)
    elif any(value is not None for value in (session_start, session_end, calendar_version)):
        raise FeatureInputError("do not mix versioned calendars with legacy fixture bounds")

    def interval(req: QuoteRequirement, point: datetime) -> tuple[MarketSession | None, str | None]:
        if calendar is not None:
            v = calendar.asof(point, origin=origin)
            if v is None:
                return None, None
            return v.session_at(asset=req.asset, source_id=req.source_id, instant=point), v.version
        assert legacy is not None
        start, end, version = legacy
        if not start <= point < end:
            return None, version
        return MarketSession(
            asset=req.asset,
            source_id=req.source_id,
            starts_at=start,
            ends_at=end,
            state=SessionState.OPEN,
        ), version

    gold_req = next((q for q in requirements if q.asset is Asset.GOLD_18K_IRR_PER_GRAM), None)
    reference_session, _ = interval(gold_req, t) if gold_req else (None, None)
    if legacy is not None:
        alignment_start = legacy[0]
    elif reference_session is not None and reference_session.state is SessionState.OPEN:
        alignment_start = reference_session.starts_at
    else:
        alignment_start = None
    if alignment_start is not None and (t - alignment_start) % timedelta(minutes=grid_minutes):
        raise FeatureInputError("invalid or unaligned market feature window")

    rows = tuple(islice(observations, _MAX_OBSERVATIONS + 1))
    if len(rows) > _MAX_OBSERVATIONS:
        raise FeatureInputError("market feature input exceeds the observation limit")
    if any(not isinstance(q, Observation) for q in rows):
        raise FeatureInputError("market features require typed observations")
    cohort: dict[tuple[Asset, str], list[Observation]] = {}
    for q in rows:
        if q.origin is origin and q.available_at <= t:
            cohort.setdefault((q.asset, q.source_id), []).append(q)

    values: list[tuple[str, float | None]] = []
    provenance: list[Provenance] = []
    missing: list[str] = []
    issues: list[FeatureIssue] = []
    current: dict[Asset, Observation] = {}

    def evidence(key: str, quote: Observation, version: str) -> Provenance:
        return Provenance(
            key,
            quote.asset,
            quote.source_id,
            quote.event_key,
            quote.revision,
            quote.payload_hash,
            quote.event_at,
            quote.available_at,
            version,
            format(quote.price, "f"),
        )

    def at(
        req: QuoteRequirement,
        point: datetime,
        key: str,
        current_session: MarketSession | None,
    ) -> Observation | None:
        session, version = interval(req, point)
        reason: Reason | None = None
        if session is None or session.state is SessionState.UNKNOWN or version is None:
            reason = Reason.SESSION_UNKNOWN
        elif (
            session.state is SessionState.CLOSED
            or current_session is None
            or not current_session.contains(point)
            or not session.contains(t)
            or current_session.starts_at != session.starts_at
        ):
            reason = Reason.MARKET_CLOSED
        if reason is not None:
            issues.append(FeatureIssue(key, req.asset, req.source_id, point, reason, version))
            return None
        assert session is not None and version is not None
        try:
            quote = latest_asof(
                cohort.get((req.asset, req.source_id), ()),
                cutoff=point,
                asset=req.asset,
                source_id=req.source_id,
                max_age=min(req.max_age, point - session.starts_at),
                origin=origin,
            )
        except ObservationConflict as conflict:
            issues.append(
                FeatureIssue(
                    key,
                    req.asset,
                    req.source_id,
                    point,
                    Reason.SOURCE_CONFLICT,
                    version,
                    tuple(evidence(key, row, version) for row in conflict.observations),
                )
            )
            return None
        if quote is not None:
            provenance.append(evidence(key, quote, version))
        return quote

    for requirement in sorted(requirements, key=lambda x: x.asset.value):
        prefix = _PREFIX[requirement.asset]
        session, _ = interval(requirement, t)
        quote = at(requirement, t, prefix, session)
        if quote is None:
            missing.append(prefix)
        else:
            current[requirement.asset] = quote
        values.extend(
            [
                (f"{prefix}_price", float(quote.price) if quote else None),
                (f"{prefix}_age_seconds", (t - quote.event_at).total_seconds() if quote else None),
            ]
        )
        for window in windows:
            key = f"{prefix}_return_{window}m"
            prior = at(requirement, t - timedelta(minutes=window), key, session) if quote else None
            values.append(
                (key, float(log_return(prior.price, quote.price)) if prior and quote else None)
            )

    gold = current.get(Asset.GOLD_18K_IRR_PER_GRAM)
    usd = current.get(Asset.USD_IRR_FREE)
    xau = current.get(Asset.XAUUSD_USD_PER_TROY_OZ)
    derived = economic_reference(xau.price, usd.price) if xau and usd else None
    with localcontext(Context(prec=50)):
        # The derived reference is intentionally not quantized as if it were a market quote.
        premium = float((gold.price / derived).ln()) if derived and gold else None

    known_version = (
        observed_version.version if observed_version else (legacy[2] if legacy else None)
    )
    duration: float | None
    remaining: float | None
    if reference_session is not None and reference_session.state is SessionState.OPEN:
        duration = (t - reference_session.starts_at).total_seconds()
        remaining = (reference_session.ends_at - t).total_seconds()
    else:
        duration = remaining = None

    values.extend(
        [
            ("economic_reference_18k", float(derived) if derived is not None else None),
            ("premium_log", premium),
            ("session_elapsed_seconds", duration),
            ("session_remaining_seconds", remaining),
        ]
    )
    manifest = [
        _VERSION,
        utc_iso(t),
        origin.value,
        known_version,
        grid_minutes,
        [
            [q.asset.value, q.source_id, q.max_age.total_seconds()]
            for q in sorted(requirements, key=lambda x: x.asset.value)
        ],
        windows,
        values,
        missing,
        [p.fingerprint() for p in provenance],
        [
            [
                i.key,
                i.asset.value,
                i.source_id,
                utc_iso(i.at),
                i.reason.value,
                i.calendar_version,
                [p.fingerprint() for p in i.conflicts],
            ]
            for i in issues
        ],
    ]
    signature = sha256(
        dumps(manifest, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()
    ).hexdigest()
    return FeatureSnapshot(
        as_of=t,
        grid_minutes=grid_minutes,
        origin=origin,
        calendar_version=known_version,
        feature_version=_VERSION,
        values=tuple(values),
        provenance=tuple(provenance),
        missing=tuple(missing),
        issues=tuple(issues),
        snapshot_sha256=signature,
    )
