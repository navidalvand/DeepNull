"""Read-only, approved model cards. No model binary, storage pointer or action."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field

from deepnull.api.cursor import CursorCodec, PageBoundary, PageScope
from deepnull.api.forecast_history import Identifier, ReadDTO, UTCStamp
from deepnull.api.read_paging import PageGate, bound_page
from deepnull.api.schemas import DTO, DataMode, Envelope
from deepnull.config import Grid
from deepnull.models.registry_policy import Stage, Track


class ModelQuery(DTO):
    cursor: Annotated[str, Field(min_length=1, max_length=768)] | None = None
    limit: Annotated[int, Field(ge=1, le=200)] = 50


class ModelFilters(DTO):
    limit: Annotated[int, Field(ge=1, le=200)]


class ModelCard(ReadDTO):
    card_id: UUID
    bundle_id: Identifier
    model_version: Identifier
    family: Literal["CATBOOST", "LOGISTIC", "MARKET_PRIOR"]
    asset_id: Literal["GOLD_18K_IRR_PER_GRAM"] = "GOLD_18K_IRR_PER_GRAM"
    horizon_minutes: Literal[60] = 60
    grid_minutes: Grid
    track: Track
    approved_at: UTCStamp
    feature_version: Identifier
    calibration_version: Identifier
    policy_version: Identifier
    status: Literal["APPROVED"] = "APPROVED"


class ModelReadRecord(ReadDTO):
    card: ModelCard
    data_mode: DataMode
    registry_stage: Stage
    metadata_permitted: Annotated[bool, Field(strict=True)]


class ModelPage(Envelope):
    generated_at: UTCStamp
    status: Literal["APPROVED_CARDS", "NO_APPROVED_MODELS"]
    filters: ModelFilters
    items: Annotated[tuple[ModelCard, ...], Field(max_length=200)]
    next_cursor: str | None


@dataclass(frozen=True, slots=True, kw_only=True)
class ModelRead:
    """Port requests are authentic approved cards only: not shadow or fixture."""

    cutoff: datetime
    after: PageBoundary | None
    maximum_rows: int


type ModelReadPort = Callable[[ModelRead], tuple[ModelReadRecord, ...]]


def model_page(
    query: ModelQuery,
    *,
    cutoff: datetime,
    data_mode: DataMode,
    codec: CursorCodec | None,
    port: ModelReadPort | None,
) -> ModelPage:
    filters = ModelFilters(limit=query.limit)
    gate = PageGate.open(
        scope=PageScope.MODELS,
        filters=filters,
        data_mode=data_mode,
        cutoff=cutoff,
        codec=codec,
        token=query.cursor,
        visibility="authentic-approved-model-cards-v1",
    )
    request = ModelRead(cutoff=cutoff, after=gate.after, maximum_rows=query.limit + 1)
    raw = port(request) if port is not None and data_mode == "AUTHENTIC" else ()
    bound_page(raw, request.maximum_rows)
    previous = (gate.after.at, gate.after.entity_id.int) if gate.after is not None else None
    ids: set[UUID] = set()
    bundles: set[str] = set()
    items: list[ModelCard] = []
    for candidate in raw:
        if not isinstance(candidate, ModelReadRecord):
            raise ValueError("Unexpected model card projection")
        if (
            candidate.metadata_permitted is not True
            or candidate.registry_stage is not Stage.APPROVED
            or candidate.data_mode != "AUTHENTIC"
        ):
            continue
        row = ModelReadRecord.model_validate(candidate).card
        key = (row.approved_at, row.card_id.int)
        if (
            row.card_id in ids
            or row.bundle_id in bundles
            or (previous is not None and key >= previous)
            or row.approved_at > cutoff
        ):
            raise ValueError("Unexpected model card provenance or ordering")
        previous = key
        ids.add(row.card_id)
        bundles.add(row.bundle_id)
        items.append(row)
    next_cursor = None
    if len(items) > query.limit:
        last = items[query.limit - 1]
        next_cursor = gate.seal(PageBoundary(at=last.approved_at, entity_id=last.card_id))
    return ModelPage(
        server_time=cutoff,
        generated_at=cutoff,
        data_mode=data_mode,
        filters=filters,
        status="APPROVED_CARDS" if items else "NO_APPROVED_MODELS",
        items=tuple(items[: query.limit]),
        next_cursor=next_cursor,
    )
