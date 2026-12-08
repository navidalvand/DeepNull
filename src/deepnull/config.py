"""Validated, explicitly loaded project and deployment settings."""

from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, model_validator

Grid = Literal[5, 10, 15, 30, 60]
UnitInterval = Annotated[Decimal, Field(ge=0, le=1, allow_inf_nan=False)]


class ConfigError(ValueError):
    """Invalid or unsafe config, without secret-bearing diagnostics."""


class ClosedModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class LabelConfig(ClosedModel):
    return_type: Literal["log"] = "log"
    flat_threshold: Annotated[Decimal, Field(gt=0, lt=1, allow_inf_nan=False)] = Decimal("0.002")
    match_tolerance_minutes: Annotated[int, Field(ge=0, le=5)] = 5


class FreshnessConfig(ClosedModel):
    gold: Annotated[int, Field(gt=0, le=300)] = 300
    usd: Annotated[int, Field(gt=0, le=300)] = 300


class QualityConfig(ClosedModel):
    min_probability: UnitInterval = Decimal("0.65")
    min_margin: UnitInterval = Decimal("0.10")
    max_issuance_delay_seconds: Annotated[int, Field(gt=0, le=60)] = 30
    require_open_session_through_target: Literal[True] = True
    allow_validated_market_only: bool = True
    freshness_5m_seconds: FreshnessConfig = Field(default_factory=FreshnessConfig)


class ModelConfig(ClosedModel):
    champion_candidate: Literal["catboost"] = "catboost"
    enable_chronos: Literal[False] = False
    enable_kronos: Literal[False] = False


class NewsConfig(ClosedModel):
    enable_jev: Literal[False] = False
    approved_monthly_budget_usd: Annotated[Decimal, Field(ge=0, le=0)] = Decimal(0)
    enable_external_search: Literal[False] = False


class RuntimeConfig(ClosedModel):
    io_concurrency: Annotated[int, Field(ge=1, le=16)] = 4
    inference_concurrency: Literal[1] = 1
    max_queue_depth: Annotated[int, Field(ge=1, le=100)] = 100
    http_timeout_seconds: Annotated[int, Field(ge=1, le=30)] = 15
    http_max_attempts: Annotated[int, Field(ge=1, le=3)] = 3
    db_pool_size: Annotated[int, Field(ge=1, le=10)] = 5
    max_page_size: Annotated[int, Field(ge=1, le=200)] = 200


class DeepNullConfig(ClosedModel):
    asset: Literal["GOLD_18K_IRR_PER_GRAM"] = "GOLD_18K_IRR_PER_GRAM"
    horizon_minutes: Literal[60] = 60
    research_grid_minutes: Grid = 30
    live_grid_minutes: Grid = 5
    publication_mode: Literal["COLLECT_ONLY"] = "COLLECT_ONLY"
    label: LabelConfig = Field(default_factory=LabelConfig)
    quality: QualityConfig = Field(default_factory=QualityConfig)
    models: ModelConfig = Field(default_factory=ModelConfig)
    news: NewsConfig = Field(default_factory=NewsConfig)
    runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)


class Deployment(ClosedModel):
    profile: Literal["development", "test", "staging", "production"] = "development"
    fixture_mode: bool = False
    database_url: SecretStr | None = None
    read_token: SecretStr | None = None
    ops_token: SecretStr | None = None
    requests_per_minute: Annotated[int, Field(ge=1, le=600)] = 60

    @model_validator(mode="after")
    def fixture_only_in_nonproduction(self) -> "Deployment":
        if self.fixture_mode and self.profile not in {"development", "test"}:
            raise ValueError("fixture mode is restricted to development and test")
        return self


def load_config(path: Path | None = None) -> DeepNullConfig:
    if path is None:
        return DeepNullConfig()
    try:
        with path.open("rb") as stream:
            raw = stream.read(65_537)
        if len(raw) > 65_536:
            raise ConfigError("configuration exceeds 64 KiB")
        document = yaml.safe_load(raw)
        if not isinstance(document, dict):
            raise ConfigError("configuration must be a mapping")
        return DeepNullConfig.model_validate(document)
    except ValidationError as exc:
        paths = {
            (*map(str, err["loc"][:-1]), "unknown key")
            if err["type"] == "extra_forbidden"
            else tuple(map(str, err["loc"]))
            for err in exc.errors(include_input=False)
        }
        locations = ", ".join(sorted(".".join(p) for p in paths))
        raise ConfigError(f"invalid project configuration: {locations}") from None
    except (OSError, yaml.YAMLError, UnicodeError):
        raise ConfigError("unable to read project configuration") from None


def load_deployment(env: Mapping[str, str]) -> Deployment:
    if env.get("DEEPNULL_MODE", "COLLECT_ONLY") != "COLLECT_ONLY":
        raise ConfigError("this build only supports COLLECT_ONLY")
    fixture = env.get("DEEPNULL_FIXTURE_MODE", "false").strip().lower()
    if fixture not in {"0", "1", "false", "true"}:
        raise ConfigError("DEEPNULL_FIXTURE_MODE must be true or false")
    try:
        return Deployment.model_validate(
            {
                "profile": env.get("DEEPNULL_PROFILE", "development"),
                "fixture_mode": fixture in {"1", "true"},
                "database_url": env.get("DEEPNULL_DATABASE_URL") or None,
                "read_token": env.get("DEEPNULL_READ_TOKEN") or None,
                "ops_token": env.get("DEEPNULL_OPS_TOKEN") or None,
                "requests_per_minute": env.get("DEEPNULL_API_REQUESTS_PER_MINUTE", "60"),
            }
        )
    except ValidationError:
        raise ConfigError(
            "invalid deployment profile, fixture mode or private API request limit"
        ) from None
