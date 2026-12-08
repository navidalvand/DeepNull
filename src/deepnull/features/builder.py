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
from deepnull.domain.forecast import log_return
from deepnull.domain.observations import DataOrigin, Observation, latest_asof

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


@dataclass(frozen=True, slots=True, kw_only=True)
class FeatureSnapshot:
    as_of: datetime
    grid_minutes: int
    origin: DataOrigin
    calendar_version: str
    feature_version: str
    values: tuple[tuple[str, float | None], ...]
    provenance: tuple[Provenance, ...]
    missing: tuple[str, ...]
    snapshot_sha256: str

    def vector(self) -> dict[str, float | None]:
        return dict(self.values)


def build_market_snapshot(
    observations: Iterable[Observation],
    requirements: tuple[QuoteRequirement, ...],
    *,
    as_of: datetime,
    session_start: datetime,
    session_end: datetime,
    calendar_version: str,
    grid_minutes: int,
    origin: DataOrigin,
    windows: tuple[int, ...] = _ALLOWED_WINDOWS,
) -> FeatureSnapshot:
    """Build only from source events known as of each point, from one known session.

    Past anchors also enforce the availability cutoff at the anchor itself; late
    revisions do not rewrite what was observable then. Calendar callers must
    supply the known session version rather than guessing local holidays.
    """
    t, start, end = map(as_utc, (as_of, session_start, session_end))
    if (
        not start <= t < end
        or not calendar_version.strip()
        or grid_minutes not in (5, 10, 15, 30, 60)
        or (t - start) % timedelta(minutes=grid_minutes)
        or not isinstance(origin, DataOrigin)
        or not 1 <= len(requirements) <= len(Asset)
        or len({q.asset for q in requirements}) != len(requirements)
        or not windows
        or tuple(sorted(set(windows))) != windows
        or any(w not in _ALLOWED_WINDOWS for w in windows)
    ):
        raise FeatureInputError("invalid or unaligned market feature window")
    rows = tuple(islice(observations, _MAX_OBSERVATIONS + 1))
    if len(rows) > _MAX_OBSERVATIONS:
        raise FeatureInputError("market feature input exceeds the observation limit")
    if any(not isinstance(q, Observation) for q in rows):
        raise FeatureInputError("market features require typed observations")

    # Retain known revisions outside the event-time window until after the
    # revision choice. Filtering rows by event time first can resurrect a
    # corrected/revoked quote. Restrict freshness to the current session below.
    cohort: dict[tuple[Asset, str], list[Observation]] = {}
    for q in rows:
        if q.origin is origin and q.available_at <= t:
            cohort.setdefault((q.asset, q.source_id), []).append(q)
    values: list[tuple[str, float | None]] = []
    provenance: list[Provenance] = []
    missing: list[str] = []
    current: dict[Asset, Observation] = {}

    def add(key: str, quote: Observation | None) -> None:
        if quote is not None:
            provenance.append(
                Provenance(
                    key,
                    quote.asset,
                    quote.source_id,
                    quote.event_key,
                    quote.revision,
                    quote.payload_hash,
                    quote.event_at,
                    quote.available_at,
                )
            )

    def at(req: QuoteRequirement, point: datetime) -> Observation | None:
        if not start <= point < end:
            return None
        return latest_asof(
            cohort.get((req.asset, req.source_id), ()),
            cutoff=point,
            asset=req.asset,
            source_id=req.source_id,
            max_age=min(req.max_age, point - start),
            origin=origin,
        )

    for requirement in sorted(requirements, key=lambda x: x.asset.value):
        prefix = _PREFIX[requirement.asset]
        quote = at(requirement, t)
        if quote is None:
            missing.append(prefix)
        else:
            current[requirement.asset] = quote
        add(prefix, quote)
        values.extend(
            [
                (f"{prefix}_price", float(quote.price) if quote else None),
                (f"{prefix}_age_seconds", (t - quote.event_at).total_seconds() if quote else None),
            ]
        )
        for window in windows:
            key = f"{prefix}_return_{window}m"
            prior = at(requirement, t - timedelta(minutes=window)) if quote else None
            add(key, prior)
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

    values.extend(
        [
            ("economic_reference_18k", float(derived) if derived is not None else None),
            ("premium_log", premium),
            ("session_elapsed_seconds", (t - start).total_seconds()),
            ("session_remaining_seconds", (end - t).total_seconds()),
        ]
    )
    manifest = [
        _VERSION,
        utc_iso(t),
        utc_iso(start),
        utc_iso(end),
        origin.value,
        calendar_version,
        grid_minutes,
        [
            [q.asset.value, q.source_id, q.max_age.total_seconds()]
            for q in sorted(requirements, key=lambda x: x.asset.value)
        ],
        windows,
        values,
        missing,
        [
            [
                p.key,
                p.asset.value,
                p.source_id,
                p.event_key,
                p.revision,
                p.payload_sha256,
                utc_iso(p.event_at),
                utc_iso(p.available_at),
            ]
            for p in provenance
        ],
    ]
    signature = sha256(
        dumps(manifest, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()
    ).hexdigest()
    return FeatureSnapshot(
        as_of=t,
        grid_minutes=grid_minutes,
        origin=origin,
        calendar_version=calendar_version,
        feature_version=_VERSION,
        values=tuple(values),
        provenance=tuple(provenance),
        missing=tuple(missing),
        snapshot_sha256=signature,
    )
