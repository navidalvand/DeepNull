"""Validate the storage projection before exposing it as explicitly non-market fixture data."""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, field_validator

from deepnull.api.schemas import DTO, FixtureQuote, MissingQuote
from deepnull.domain.assets import Asset, Unit, canonical_unit, positive_price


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
) -> list[MissingQuote | FixtureQuote]:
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
