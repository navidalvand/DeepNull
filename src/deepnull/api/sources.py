"""Private, read-only source health projection; no provider or activation port."""

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Final, Literal, Self

from pydantic import AwareDatetime, ConfigDict, Field, model_validator
from sqlalchemy import Engine

from deepnull.api.schemas import DTO, DataMode, Envelope
from deepnull.collectors.registry import LoadedCatalog, RegistryError, Rights, load_catalog
from deepnull.domain.assets import Asset
from deepnull.storage.source_health import read_source_health

_MAX_SOURCES: Final = 60
type SourceId = Annotated[
    str, Field(pattern=r"^(?:(?:fixture:)?[a-z][a-z0-9-]{0,47}|fixture:archive-demo:v1)$")
]
type Assets = Annotated[tuple[Asset, ...], Field(min_length=1, max_length=4)]
type Admission = Literal["NOT_ADMITTED", "CONFIGURED_ONLY", "ADMITTED", "FIXTURE_ONLY"]
type RightsVisibility = Rights | Literal["FIXTURE"]
type ReportedHealth = Literal["HEALTHY", "DEGRADED", "UNAVAILABLE"]
type QuotaStatus = Literal["AVAILABLE", "NEAR_LIMIT", "EXHAUSTED"]
type ErrorCategory = Literal[
    "NETWORK",
    "TIMEOUT",
    "HTTP_STATUS",
    "RATE_LIMITED",
    "PARSE",
    "UNIT",
    "RIGHTS",
    "STALE",
    "INTERNAL",
]
type Degradation = Literal[
    "NOT_ADMITTED",
    "CONFIG_ONLY",
    "NOT_MONITORED",
    "TELEMETRY_EXPIRED",
    "SOURCE_DEGRADED",
    "SOURCE_UNAVAILABLE",
    "FIXTURE_ONLY",
]


class SourceFilter(DTO):
    asset: Asset | None = None


class SourceTelemetry(DTO):
    """Sanitized, time-bounded worker evidence, not live inference from configuration."""

    model_config = ConfigDict(revalidate_instances="always")

    health: ReportedHealth
    checked_at: AwareDatetime
    valid_until: AwareDatetime
    last_success_at: AwareDatetime | None = None
    observed_at: AwareDatetime | None = None
    quota_status: QuotaStatus | None = None
    error_category: ErrorCategory | None = None

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if (
            self.valid_until <= self.checked_at
            or (self.last_success_at is not None and self.last_success_at > self.checked_at)
            or (
                self.observed_at is not None
                and (self.last_success_at is None or self.observed_at > self.last_success_at)
            )
            or (
                self.health == "HEALTHY"
                and (
                    self.last_success_at is None
                    or self.observed_at is None
                    or self.error_category is not None
                    or self.quota_status == "EXHAUSTED"
                )
            )
        ):
            raise ValueError("Inconsistent source telemetry")
        return self


class SourceReadRecord(DTO):
    """Input port record. It contains no endpoint, symbol, secret or raw error text."""

    model_config = ConfigDict(revalidate_instances="always")

    source_id: SourceId
    assets: Assets
    admission: Admission
    rights: RightsVisibility
    telemetry: SourceTelemetry | None = None

    @model_validator(mode="after")
    def cohort_matches(self) -> Self:
        fixture = self.admission == "FIXTURE_ONLY"
        if (
            (self.rights == "FIXTURE") != fixture
            or self.source_id.startswith("fixture:") != fixture
            or len(set(self.assets)) != len(self.assets)
            or (self.admission == "ADMITTED" and self.rights != "APPROVED_INTERNAL")
            or (self.admission != "ADMITTED" and self.telemetry is not None)
        ):
            raise ValueError("Invalid source-health evidence scope")
        return self


class SourceItem(DTO):
    source_id: SourceId
    assets: Assets
    admission: Admission
    rights: RightsVisibility
    health: ReportedHealth | Literal["UNKNOWN"]
    checked_at: AwareDatetime | None
    last_success_at: AwareDatetime | None
    observed_at: AwareDatetime | None
    lag_seconds: (
        Annotated[
            int, Field(ge=0, description="Age of the last recorded observation at server_time")
        ]
        | None
    )
    quota_status: QuotaStatus | None
    error_category: ErrorCategory | None
    degradation: tuple[Degradation, ...]


class Sources(Envelope):
    asset: Asset | None
    status: Literal[
        "NO_ADMITTED_SOURCE", "SOURCE_HEALTH_UNAVAILABLE", "SOURCE_HEALTH_RECORDED", "FIXTURE_ONLY"
    ]
    items: Annotated[tuple[SourceItem, ...], Field(max_length=_MAX_SOURCES)]


type SourceReadPort = Callable[[], tuple[SourceReadRecord, ...]]


def catalog_source_port(catalog: LoadedCatalog) -> SourceReadPort:
    """Snapshot only safe catalog facts. Config enablement is not observed health/admission."""
    records = tuple(
        SourceReadRecord(
            source_id=source.source_id,
            assets=tuple(sorted({product.asset for product in source.products})),
            admission="CONFIGURED_ONLY" if source.enabled else "NOT_ADMITTED",
            rights=source.rights,
        )
        for source in catalog.content.sources
    )
    return lambda: records


def load_source_port(path: Path) -> SourceReadPort:
    """Read trusted deployment configuration exactly once, not on HTTP requests."""
    try:
        return catalog_source_port(load_catalog(path))
    except RegistryError:
        raise ValueError("Unable to load source-health registry") from None


def database_source_port(
    engine: Engine, *, fixture_mode: bool, catalog: SourceReadPort | None = None
) -> SourceReadPort:
    """Combine static descriptions with the database's qualified admission, never telemetry."""
    configured = catalog() if not fixture_mode and catalog is not None else ()

    def read() -> tuple[SourceReadRecord, ...]:
        admitted = {
            row.source_id: SourceReadRecord(
                source_id=row.source_id,
                assets=row.assets,
                admission=row.admission,
                rights=row.rights,
            )
            for row in read_source_health(engine, fixture_mode=fixture_mode)
        }
        return (*admitted.values(), *(row for row in configured if row.source_id not in admitted))

    return read


def _utc(value: datetime | None) -> datetime | None:
    return value.astimezone(UTC) if value is not None else None


def _item(record: SourceReadRecord, cutoff: datetime) -> SourceItem:
    evidence = record.telemetry
    health: ReportedHealth | Literal["UNKNOWN"] = "UNKNOWN"
    degradation: tuple[Degradation, ...]
    current = evidence is not None and cutoff < evidence.valid_until
    if evidence is not None and evidence.checked_at > cutoff:
        raise ValueError("Source telemetry is dated after the response cutoff")
    if record.admission == "FIXTURE_ONLY":
        degradation = ("FIXTURE_ONLY",)
    elif record.admission == "NOT_ADMITTED":
        degradation = ("NOT_ADMITTED",)
    elif record.admission == "CONFIGURED_ONLY":
        degradation = ("CONFIG_ONLY",)
    elif evidence is None:
        degradation = ("NOT_MONITORED",)
    elif not current:
        degradation = ("TELEMETRY_EXPIRED",)
    else:
        health = evidence.health
        if health == "DEGRADED":
            degradation = ("SOURCE_DEGRADED",)
        elif health == "UNAVAILABLE":
            degradation = ("SOURCE_UNAVAILABLE",)
        else:
            degradation = ()
    observed_at = _utc(evidence.observed_at) if evidence is not None else None
    return SourceItem(
        source_id=record.source_id,
        assets=tuple(sorted(record.assets)),
        admission=record.admission,
        rights=record.rights,
        health=health,
        checked_at=_utc(evidence.checked_at) if evidence is not None else None,
        last_success_at=_utc(evidence.last_success_at) if evidence is not None else None,
        observed_at=observed_at,
        lag_seconds=int((cutoff - observed_at).total_seconds())
        if observed_at is not None
        else None,
        quota_status=evidence.quota_status if evidence is not None and current else None,
        error_category=evidence.error_category if evidence is not None and current else None,
        degradation=degradation,
    )


def source_response(
    port: SourceReadPort | None,
    *,
    cutoff: datetime,
    data_mode: DataMode,
    asset: Asset | None,
) -> Sources:
    rows = port() if port is not None else ()
    if not isinstance(rows, tuple) or len(rows) > _MAX_SOURCES:
        raise ValueError("Source health read port exceeded its bound")

    indexed: dict[str, SourceItem] = {}
    seen: set[str] = set()
    for raw in rows:
        if not isinstance(raw, SourceReadRecord):
            raise ValueError("Source health port returned an unexpected record")
        row = SourceReadRecord.model_validate(raw)
        if row.source_id in seen or ((row.admission == "FIXTURE_ONLY") != (data_mode == "FIXTURE")):
            raise ValueError("Ambiguous or mixed-cohort source health")
        seen.add(row.source_id)
        item = _item(row, cutoff)
        if asset is None or asset in item.assets:
            indexed[item.source_id] = item
    items = tuple(item for _, item in sorted(indexed.items()))

    status: Literal[
        "NO_ADMITTED_SOURCE", "SOURCE_HEALTH_UNAVAILABLE", "SOURCE_HEALTH_RECORDED", "FIXTURE_ONLY"
    ]
    if data_mode == "FIXTURE":
        status = "FIXTURE_ONLY"
    elif any(item.health != "UNKNOWN" for item in items):
        status = "SOURCE_HEALTH_RECORDED"
    elif any(item.admission == "ADMITTED" for item in items):
        status = "SOURCE_HEALTH_UNAVAILABLE"
    else:
        status = "NO_ADMITTED_SOURCE"
    return Sources(server_time=cutoff, data_mode=data_mode, asset=asset, status=status, items=items)
