"""Version 1 read DTOs: absence is explicit, never a made-up price or direction."""

from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from deepnull.domain.assets import Asset, Unit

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
    source_degradation: list[Literal["FIXTURE_ONLY", "NO_ADMITTED_SOURCE"]]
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


class LatestMarket(Envelope):
    items: list[Annotated[MissingQuote | FixtureQuote, Field(discriminator="status")]]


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
