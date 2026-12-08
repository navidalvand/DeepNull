"""Version 1 read DTOs: absence is explicit, never a made-up price or direction."""

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from deepnull.clock import as_utc
from deepnull.domain.assets import Asset, Unit, canonical_unit, positive_price
from deepnull.domain.observations import QuoteKind

DataMode = Literal["FIXTURE", "AUTHENTIC"]


class DTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TargetFilter(DTO):
    asset: Literal["GOLD_18K_IRR_PER_GRAM"] = "GOLD_18K_IRR_PER_GRAM"


class MarketFilter(DTO):
    assets: Annotated[list[Asset], Field(min_length=1, max_length=4)] = Field(
        default_factory=lambda: list(Asset)
    )

    @field_validator("assets")
    @classmethod
    def unique_assets(cls, value: list[Asset]) -> list[Asset]:
        if len(set(value)) != len(value):
            raise ValueError("assets must be unique")
        return value


class Health(DTO):
    status: Literal["live", "ready"]


class Envelope(DTO):
    schema_version: Literal[1] = 1
    server_time: AwareDatetime
    data_mode: DataMode
    mode: Literal["COLLECT_ONLY"] = "COLLECT_ONLY"


class MarketStatus(Envelope):
    asset: Literal["GOLD_18K_IRR_PER_GRAM"] = "GOLD_18K_IRR_PER_GRAM"
    cadence_minutes: None = None
    current_session: Literal["UNKNOWN"] = "UNKNOWN"
    expected_slot: None = None
    source_degradation: list[
        Literal["FIXTURE_ONLY", "NO_ADMITTED_SOURCE", "LATEST_READ_UNVERIFIED"]
    ]
    last_forecast: None = None


class LatestForecast(Envelope):
    current_state: Literal["COLLECT_ONLY"] = "COLLECT_ONLY"
    expected_as_of: None = None
    valid_until: None = None
    forecast: None = None
    reason_codes: tuple[Literal["NO_APPROVED_MODEL"]] = ("NO_APPROVED_MODEL",)


class MissingQuote(DTO):
    asset_id: Asset
    unit: Unit
    status: Literal["MISSING"] = "MISSING"
    price: None = None
    source_id: None = None
    event_at: None = None
    available_at: None = None
    age_seconds: None = None
    origin_kind: None = None


class FixtureQuote(DTO):
    asset_id: Asset
    unit: Unit
    status: Literal["FIXTURE"] = "FIXTURE"
    price: Annotated[str, Field(pattern=r"^[0-9]+(\.[0-9]+)?$")]
    source_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:-]{1,96}$")]
    event_at: AwareDatetime
    available_at: AwareDatetime
    age_seconds: Annotated[int, Field(ge=0)]
    origin_kind: Literal["FIXTURE"]


type AuthenticSourceID = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,47}$")]
type FreshnessSeconds = Annotated[int, Field(strict=True, ge=1, le=3600)]
type MarketUTC = Annotated[AwareDatetime, AfterValidator(as_utc)]
type ActualQuoteStatus = Literal["OBSERVED", "STALE"]


def quote_recency(
    event_at: datetime, cutoff: datetime, max_age_seconds: int
) -> tuple[ActualQuoteStatus, int]:
    """Whole seconds for display, exact elapsed duration for the stale boundary."""
    elapsed = as_utc(cutoff) - as_utc(event_at)
    if elapsed < timedelta(0) or not 1 <= max_age_seconds <= 3600:
        raise ValueError("Invalid observed quote recency")
    status: ActualQuoteStatus = (
        "OBSERVED" if elapsed <= timedelta(seconds=max_age_seconds) else "STALE"
    )
    return status, elapsed // timedelta(seconds=1)


class ObservedQuote(DTO):
    """Admitted authentic observation; STALE is a last known value, not a current price."""

    asset_id: Asset
    unit: Unit
    status: ActualQuoteStatus
    price: Annotated[str, Field(pattern=r"^[0-9]{1,20}(\.[0-9]{1,10})?$")]
    source_id: AuthenticSourceID
    event_at: MarketUTC
    available_at: MarketUTC
    age_seconds: Annotated[int, Field(strict=True, ge=0)]
    freshness_limit_seconds: FreshnessSeconds
    origin_kind: Literal["OBSERVED"]
    availability_basis: Literal["LIVE_OBSERVED"]
    quote_kind: QuoteKind

    @model_validator(mode="after")
    def observed_semantics(self) -> Self:
        positive_price(Decimal(self.price))
        if self.unit is not canonical_unit(self.asset_id) or self.event_at > self.available_at:
            raise ValueError("Inconsistent observed quote unit or availability")
        return self

    def matches_cutoff(self, cutoff: datetime) -> bool:
        now = as_utc(cutoff)
        return self.available_at <= now and quote_recency(
            self.event_at, now, self.freshness_limit_seconds
        ) == (self.status, self.age_seconds)


type MarketQuote = Annotated[
    MissingQuote | FixtureQuote | ObservedQuote, Field(discriminator="status")
]


class LatestMarket(Envelope):
    items: Annotated[list[MarketQuote], Field(max_length=4)]


class ErrorDetail(DTO):
    field: str
    rule: str


class Error(DTO):
    code: str
    message: str
    request_id: str
    details: list[ErrorDetail] = Field(default_factory=list)


class ErrorEnvelope(DTO):
    error: Error
