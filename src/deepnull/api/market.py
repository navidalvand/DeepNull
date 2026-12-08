"""Read-only validation of separate fixture and attested live latest-quote projections."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, ConfigDict, Field, field_validator, model_validator

from deepnull.api.schemas import (
    DTO,
    AuthenticSourceID,
    FixtureQuote,
    FreshnessSeconds,
    MarketQuote,
    MarketUTC,
    MissingQuote,
    ObservedQuote,
    quote_recency,
)
from deepnull.clock import as_utc
from deepnull.domain.assets import Asset, Unit, canonical_price, canonical_unit, positive_price
from deepnull.domain.observations import (
    AvailabilityBasis,
    DataOrigin,
    Observation,
    Quality,
    QuoteKind,
)


class FixtureRow(DTO):
    asset_id: Asset
    source_id: Annotated[str, Field(pattern=r"^fixture:[A-Za-z0-9_.:-]{1,88}$")]
    unit: Unit
    price: Annotated[str, Field(pattern=r"^[0-9]{1,20}(\.[0-9]{1,10})?$")]
    event_at: AwareDatetime
    available_at: AwareDatetime
    origin_kind: Literal["FIXTURE"]

    @field_validator("event_at", "available_at", mode="before")
    @classmethod
    def timestamp_not_epoch(cls, value: object) -> object:
        if not isinstance(value, str) or not value.endswith("Z") or "T" not in value:
            raise ValueError("expected an explicit UTC timestamp")
        return value


def project(
    rows: Sequence[Mapping[str, object]], assets: list[Asset], now: datetime
) -> list[MarketQuote]:
    if len(rows) > len(Asset):
        raise ValueError("ambiguous latest projection")
    found: dict[Asset, FixtureQuote] = {}
    for raw in rows:
        row = FixtureRow.model_validate(raw)
        if (
            row.unit != canonical_unit(row.asset_id)
            or row.asset_id in found
            or not row.event_at <= row.available_at <= now
        ):
            raise ValueError("invalid latest projection")
        positive_price(Decimal(row.price))
        found[row.asset_id] = FixtureQuote(
            asset_id=row.asset_id,
            unit=row.unit,
            price=row.price,
            source_id=row.source_id,
            event_at=row.event_at.astimezone(UTC),
            available_at=row.available_at.astimezone(UTC),
            origin_kind=row.origin_kind,
            age_seconds=int((now - row.event_at).total_seconds()),
        )
    return [
        found[asset] if asset in found else MissingQuote(asset_id=asset, unit=canonical_unit(asset))
        for asset in assets
    ]


class LiveQuoteAdmission(DTO):
    """Reader-attested permission and an explicit, reviewed source freshness window."""

    model_config = ConfigDict(revalidate_instances="always")

    source_id: AuthenticSourceID
    asset: Asset
    raw_unit: Unit
    quote_kind: QuoteKind
    rights: Literal["APPROVED_INTERNAL"]
    capture_mode: Literal["ACTUAL_LIVE_QUOTE"]
    registry_version: Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}$")]
    known_at: MarketUTC
    valid_from: MarketUTC
    valid_until: MarketUTC
    freshness_limit_seconds: FreshnessSeconds

    @model_validator(mode="after")
    def valid_admission(self) -> Self:
        if not self.known_at < self.valid_until or not self.valid_from < self.valid_until:
            raise ValueError("Invalid observed source admission window")
        # Conflicting units fail even if the associated quote is later rejected.
        canonical_price(self.asset, Decimal(1), self.raw_unit)
        return self


class LiveQuoteReceipt(DTO):
    """Trusted in-process reference to the persisted live capture, not a wire credential."""

    model_config = ConfigDict(revalidate_instances="always")

    capture_id: UUID
    capture_mode: Literal["ACTUAL_LIVE_QUOTE"]
    source_id: AuthenticSourceID
    asset: Asset
    event_key: Annotated[str, Field(min_length=1, max_length=256)]
    revision: Annotated[int, Field(strict=True, ge=1)]
    received_at: MarketUTC
    payload_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


@dataclass(frozen=True, slots=True, kw_only=True)
class AttestedLatestQuote:
    """One current revision, its original live receipt and effective source admission."""

    observation: Observation
    receipt: LiveQuoteReceipt
    admission: LiveQuoteAdmission


@dataclass(frozen=True, slots=True, kw_only=True)
class LatestMarketRead:
    """The port selects the latest revision known at cutoff per requested asset.

    Invalidated, absent, or unadmitted assets must not be filled from an older
    revision or a different provider. This is not a query sent to a provider.
    """

    assets: tuple[Asset, ...]
    cutoff: datetime


type ObservedMarketReader = Callable[[LatestMarketRead], tuple[AttestedLatestQuote, ...]]


def _observed_row(raw: AttestedLatestQuote, cutoff: datetime) -> ObservedQuote:
    if (
        not isinstance(raw, AttestedLatestQuote)
        or not isinstance(raw.observation, Observation)
        or not isinstance(raw.admission, LiveQuoteAdmission)
        or not isinstance(raw.receipt, LiveQuoteReceipt)
    ):
        raise ValueError("Unexpected observed quote evidence")
    row = replace(raw.observation)
    receipt = LiveQuoteReceipt.model_validate(raw.receipt)
    admission = LiveQuoteAdmission.model_validate(raw.admission)
    if (
        row.origin is not DataOrigin.OBSERVED
        or row.basis is not AvailabilityBasis.LIVE_OBSERVED
        or row.quality is not Quality.VALID
        or receipt.capture_id.int == 0
        or not row.event_key.strip()
        or admission.source_id != row.source_id
        or admission.asset is not row.asset
        or admission.raw_unit is not row.raw_unit
        or admission.quote_kind is not row.kind
        or receipt.source_id != row.source_id
        or receipt.asset is not row.asset
        or receipt.event_key != row.event_key
        or receipt.revision != row.revision
        or receipt.payload_sha256 != row.payload_hash
        or receipt.received_at != row.ingested_at
        or not admission.known_at <= row.ingested_at
        or not admission.valid_from <= row.ingested_at <= cutoff < admission.valid_until
        or not row.event_at <= row.ingested_at <= row.available_at <= cutoff
    ):
        raise ValueError("Unattested, unadmitted, or non-causal observed quote")
    status, age_seconds = quote_recency(row.event_at, cutoff, admission.freshness_limit_seconds)
    # The validated Decimal already fits NUMERIC(30,10); only redundant scale
    # beyond ten decimal places may be removed, never a significant digit.
    price = format(row.price, "f")
    if len(price.partition(".")[2]) > 10:
        price = price.rstrip("0").rstrip(".")
    return ObservedQuote(
        asset_id=row.asset,
        unit=canonical_unit(row.asset),
        status=status,
        price=price,
        source_id=row.source_id,
        event_at=row.event_at,
        available_at=row.available_at,
        age_seconds=age_seconds,
        freshness_limit_seconds=admission.freshness_limit_seconds,
        origin_kind="OBSERVED",
        availability_basis="LIVE_OBSERVED",
        quote_kind=row.kind,
    )


def project_observed(
    reader: ObservedMarketReader | None, assets: list[Asset], now: datetime
) -> list[MarketQuote]:
    """Project validated trusted evidence only; an absent port is always collect-only.

    No authenticity/admission is established by constructing these Python values
    from HTTP or archived data. Only a protected durable live reader may attest
    them. Production composition does not install such a reader.
    """
    cutoff = as_utc(now)
    request = LatestMarketRead(assets=tuple(assets), cutoff=cutoff)
    rows = reader(request) if reader is not None else ()
    if not isinstance(rows, tuple) or len(rows) > len(assets):
        raise ValueError("Observed projection exceeded its bound")
    found: dict[Asset, ObservedQuote] = {}
    requested = set(assets)
    for raw in rows:
        quote = _observed_row(raw, cutoff)
        if quote.asset_id not in requested or quote.asset_id in found:
            raise ValueError("Ambiguous observed quote projection")
        found[quote.asset_id] = quote
    return [
        found[asset] if asset in found else MissingQuote(asset_id=asset, unit=canonical_unit(asset))
        for asset in assets
    ]
