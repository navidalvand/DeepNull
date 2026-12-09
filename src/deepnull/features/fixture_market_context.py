"""Price context for trusted point-in-time fixture snapshots, never market evidence.

The caller must supply the exact in-process builder projection and its independently
selected cutoff, fixture source policy and snapshot identity. The declared digest
is not rehashed here; this helper neither verifies custody nor authenticates
provider, revision or calendar history. The builder provenance omits observation
kind; a captured synthetic price is not classified here as a quote or trade.
Never pass untrusted/deserialized snapshots.
"""

import math
import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Context, Decimal, localcontext
from enum import StrEnum
from hmac import compare_digest
from typing import Final, Literal

from deepnull.clock import as_utc
from deepnull.domain.assets import Asset, Unit, canonical_unit, economic_reference, positive_price
from deepnull.domain.forecast import Reason
from deepnull.domain.observations import DataOrigin
from deepnull.features.builder import FeatureIssue, FeatureSnapshot, Provenance, QuoteRequirement

_REQUIRED: Final = (
    ("gold", Asset.GOLD_18K_IRR_PER_GRAM),
    ("usd", Asset.USD_IRR_FREE),
    ("xau", Asset.XAUUSD_USD_PER_TROY_OZ),
)
_SHA256 = re.compile(r"[0-9a-f]{64}")
_SOURCE = re.compile(r"fixture:[A-Za-z0-9][A-Za-z0-9_.:-]{0,87}")
_PRICE = re.compile(r"(?:0|[1-9][0-9]{0,19})(?:\.[0-9]{1,43})?")


class FixtureMarketContextRefused(ValueError):
    """Fixed diagnostics, without submitted values, IDs or source text."""


class QuoteUnavailable(StrEnum):
    MISSING_OR_STALE = "MISSING_OR_STALE"
    FRESHNESS_EXCEEDED = "FRESHNESS_EXCEEDED"
    MARKET_CLOSED = "MARKET_CLOSED"
    SESSION_UNKNOWN = "SESSION_UNKNOWN"
    SOURCE_CONFLICT = "SOURCE_CONFLICT"


_ISSUES: Final = {
    Reason.MARKET_CLOSED: QuoteUnavailable.MARKET_CLOSED,
    Reason.SESSION_UNKNOWN: QuoteUnavailable.SESSION_UNKNOWN,
    Reason.SOURCE_CONFLICT: QuoteUnavailable.SOURCE_CONFLICT,
}


@dataclass(frozen=True, slots=True)
class FixtureObservationContext:
    asset: Asset
    unit: Unit
    price_decimal: str
    source_id: str
    revision: int
    payload_sha256: str
    event_at: datetime
    available_at: datetime
    kind: Literal["OBSERVED_SYNTHETIC_INPUT"] = field(
        default="OBSERVED_SYNTHETIC_INPUT", init=False
    )


@dataclass(frozen=True, slots=True)
class FixtureEconomicComparison:
    usd: FixtureObservationContext
    xau: FixtureObservationContext
    theoretical_18k_irr_per_gram_decimal: str
    premium_log_decimal: str
    unit: Literal[Unit.IRR_PER_GRAM] = field(default=Unit.IRR_PER_GRAM, init=False)
    kind: Literal["DERIVED_THEORETICAL_REFERENCE"] = field(
        default="DERIVED_THEORETICAL_REFERENCE", init=False
    )
    ground_truth: Literal[False] = field(default=False, init=False)


@dataclass(frozen=True, slots=True)
class FixtureMarketContext:
    cutoff: datetime
    snapshot_sha256: str
    calendar_version: str | None
    observed_gold: FixtureObservationContext | None
    comparison: FixtureEconomicComparison | None
    unavailable: tuple[tuple[Asset, QuoteUnavailable], ...]
    origin: Literal[DataOrigin.FIXTURE] = field(default=DataOrigin.FIXTURE, init=False)


def _sha(value: object) -> bool:
    return type(value) is str and _SHA256.fullmatch(value) is not None


def _clock(value: datetime) -> datetime:
    if type(value) is not datetime:
        raise FixtureMarketContextRefused("Invalid fixture context clock")
    try:
        return as_utc(value)
    except (ValueError, TypeError, OverflowError):
        raise FixtureMarketContextRefused("Invalid fixture context clock") from None


def _requirements(rows: tuple[QuoteRequirement, ...]) -> dict[Asset, QuoteRequirement]:
    if (
        type(rows) is not tuple
        or len(rows) != len(_REQUIRED)
        or any(
            type(row) is not QuoteRequirement
            or type(row.source_id) is not str
            or _SOURCE.fullmatch(row.source_id) is None
            for row in rows
        )
        or {row.asset for row in rows} != {asset for _, asset in _REQUIRED}
    ):
        raise FixtureMarketContextRefused(
            "Exact fixture requirements for gold, USD and XAU required"
        )
    return {req.asset: req for req in rows}


def _current_quote(
    fact: Provenance,
    *,
    expected: QuoteRequirement,
    cutoff: datetime,
    calendar_version: str | None,
    display_price: float | None,
    display_age: float | None,
) -> tuple[Decimal, FixtureObservationContext, bool]:
    if (
        fact.asset is not expected.asset
        or fact.source_id != expected.source_id
        or not calendar_version
        or fact.calendar_version != calendar_version
        or type(fact.revision) is not int
        or not 1 <= fact.revision <= 2**31 - 1
        or not _sha(fact.payload_sha256)
        or type(fact.event_key) is not str
        or not 1 <= len(fact.event_key) <= 256
        or type(fact.price_decimal) is not str
        or len(fact.price_decimal) > 64
        or _PRICE.fullmatch(fact.price_decimal) is None
    ):
        raise FixtureMarketContextRefused("Inconsistent fixture source or exact quote evidence")
    event, ready = _clock(fact.event_at), _clock(fact.available_at)
    if not event <= ready <= cutoff:
        raise FixtureMarketContextRefused("Fixture quote was not known by the exact cutoff")
    try:
        price = positive_price(Decimal(fact.price_decimal))
    except ValueError:
        raise FixtureMarketContextRefused("Fixture quote exceeds exact decimal bounds") from None
    # Float feature fields are consistency checks only, never price inputs.
    age = cutoff - event
    if (
        type(display_price) is not float
        or not math.isfinite(display_price)
        or display_price != float(price)
        or type(display_age) is not float
        or display_age != age.total_seconds()
    ):
        raise FixtureMarketContextRefused(
            "Fixture feature fields disagree with their quote evidence"
        )
    return (
        price,
        FixtureObservationContext(
            expected.asset,
            canonical_unit(expected.asset),
            fact.price_decimal,
            fact.source_id,
            fact.revision,
            fact.payload_sha256,
            event,
            ready,
        ),
        age <= expected.max_age,
    )


def project_fixture_market_context(
    snapshot: FeatureSnapshot,
    *,
    expected_snapshot_sha256: str,
    expected_cutoff: datetime,
    requirements: tuple[QuoteRequirement, ...],
) -> FixtureMarketContext:
    """Expose current synthetic observation context and a separate derived comparison.

    An absent/stale/conflicting/closed input never receives a substitute price.
    Comparison is all-or-nothing; an independently usable gold price may remain.
    Inputs are each known by the common cutoff, not necessarily simultaneous.
    """
    cutoff = _clock(expected_cutoff)
    pinned = _requirements(requirements)
    if (
        type(snapshot) is not FeatureSnapshot
        or snapshot.origin is not DataOrigin.FIXTURE
        or snapshot.feature_version != "market-v1"
        or type(snapshot.grid_minutes) is not int
        or snapshot.grid_minutes not in (5, 10, 15, 30, 60)
        or not _sha(snapshot.snapshot_sha256)
        or not _sha(expected_snapshot_sha256)
        or not compare_digest(snapshot.snapshot_sha256, expected_snapshot_sha256)
        or _clock(snapshot.as_of) != cutoff
        or (
            snapshot.calendar_version is not None
            and (
                type(snapshot.calendar_version) is not str
                or not 1 <= len(snapshot.calendar_version) <= 128
            )
        )
        or type(snapshot.values) is not tuple
        or len(snapshot.values) > 32
        or any(
            type(pair) is not tuple
            or len(pair) != 2
            or type(pair[0]) is not str
            or not 1 <= len(pair[0]) <= 64
            for pair in snapshot.values
        )
        or type(snapshot.provenance) is not tuple
        or len(snapshot.provenance) > 24
        or type(snapshot.missing) is not tuple
        or len(snapshot.missing) > 4
        or any(
            type(key) is not str or key not in ("gold", "usd", "xau", "usdt")
            for key in snapshot.missing
        )
        or type(snapshot.issues) is not tuple
        or len(snapshot.issues) > 24
    ):
        raise FixtureMarketContextRefused("Exact bounded fixture snapshot and cutoff required")
    values = snapshot.vector()
    if len(values) != len(snapshot.values) or len(set(snapshot.missing)) != len(snapshot.missing):
        raise FixtureMarketContextRefused("Duplicate fixture feature or missingness field")
    facts: dict[str, Provenance] = {}
    for point in snapshot.provenance:
        if type(point) is not Provenance or type(point.key) is not str or point.key in facts:
            raise FixtureMarketContextRefused("Duplicate or untyped fixture quote provenance")
        facts[point.key] = point
    current_issues: dict[str, FeatureIssue] = {}
    current_keys = {name for name, _ in _REQUIRED}
    for mark in snapshot.issues:
        if type(mark) is not FeatureIssue or type(mark.key) is not str:
            raise FixtureMarketContextRefused("Invalid fixture input issue")
        if mark.key in current_keys:
            if mark.key in current_issues:
                raise FixtureMarketContextRefused("Duplicate current fixture input issue")
            current_issues[mark.key] = mark

    usable: dict[str, tuple[Decimal, FixtureObservationContext]] = {}
    unavailable: list[tuple[Asset, QuoteUnavailable]] = []
    for key, asset in _REQUIRED:
        price_key, age_key = f"{key}_price", f"{key}_age_seconds"
        if price_key not in values or age_key not in values:
            raise FixtureMarketContextRefused("Required fixture feature field is absent")
        fact, issue = facts.get(key), current_issues.get(key)
        price, age = values[price_key], values[age_key]
        if fact is None:
            if price is not None or age is not None or key not in snapshot.missing:
                raise FixtureMarketContextRefused(
                    "Fixture missingness contradicts current evidence"
                )
            reason = QuoteUnavailable.MISSING_OR_STALE
            if issue is not None:
                if (
                    issue.asset is not asset
                    or issue.source_id != pinned[asset].source_id
                    or _clock(issue.at) != cutoff
                    or issue.calendar_version != snapshot.calendar_version
                    or not isinstance(issue.reason, Reason)
                    or issue.reason not in _ISSUES
                ):
                    raise FixtureMarketContextRefused("Inconsistent current fixture input issue")
                reason = _ISSUES[issue.reason]
            unavailable.append((asset, reason))
            continue
        if key in snapshot.missing or issue is not None:
            raise FixtureMarketContextRefused("Fixture missingness contradicts current evidence")
        exact, quote, fresh = _current_quote(
            fact,
            expected=pinned[asset],
            cutoff=cutoff,
            calendar_version=snapshot.calendar_version,
            display_price=price,
            display_age=age,
        )
        if fresh:
            usable[key] = (exact, quote)
        else:
            unavailable.append((asset, QuoteUnavailable.FRESHNESS_EXCEEDED))

    comparison: FixtureEconomicComparison | None = None
    if not unavailable:
        gold, _ = usable["gold"]
        usd, usd_context = usable["usd"]
        xau, xau_context = usable["xau"]
        reference = economic_reference(xau, usd)
        with localcontext(Context(prec=50)):
            premium = (gold / reference).ln()
        amount, premium_log = format(reference, "f"), format(premium, "f")
        if (
            not reference.is_finite()
            or not premium.is_finite()
            or max(len(amount), len(premium_log)) > 96
        ):
            raise FixtureMarketContextRefused("Derived fixture comparison is outside exact bounds")
        comparison = FixtureEconomicComparison(usd_context, xau_context, amount, premium_log)
    return FixtureMarketContext(
        cutoff,
        snapshot.snapshot_sha256,
        snapshot.calendar_version,
        usable["gold"][1] if "gold" in usable else None,
        comparison,
        tuple(unavailable),
    )
