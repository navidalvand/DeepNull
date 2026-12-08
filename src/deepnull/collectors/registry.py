"""Typed source catalog and bounded local evidence for the P02 admission gate."""

from datetime import date
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from deepnull.domain.assets import Asset, Unit, canonical_price

Slug = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,47}$")]
Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Rights = Literal[
    "UNKNOWN", "PERSONAL_ONLY", "RESTRICTED", "TRIAL_ONLY", "ATTRIBUTION", "APPROVED_INTERNAL"
]
Timestamp = Literal[
    "TEHRAN_LOCAL", "UTC_OFFSET", "UTC_BAR_OPEN", "FIXED_EST_NO_DST", "PROVIDER_DOCUMENTATION_ONLY"
]
_MAX_CONFIG_BYTES = 64 * 1024


class RegistryError(ValueError):
    """Invalid source catalog. Never include request credentials or raw market rows."""


class _UniqueSafeLoader(yaml.SafeLoader):
    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[object, object]:
        keys: set[str] = set()
        for key, _value in node.value:
            if not isinstance(key, yaml.ScalarNode) or key.tag != "tag:yaml.org,2002:str":
                raise RegistryError("source registry requires explicit string keys")
            if key.value in keys:
                raise RegistryError("duplicate key in source registry")
            keys.add(key.value)
        return super().construct_mapping(node, deep=deep)


class SourceModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Mapping(SourceModel):
    asset: Asset
    symbol: Annotated[str, Field(min_length=1, max_length=70)]
    unit: Unit | None
    semantics: Literal["OBSERVED", "AUXILIARY", "DERIVED_PROXY", "UNVERIFIED"]
    mapping_version: Slug = "v1"

    @model_validator(mode="after")
    def unit_matches_asset(self) -> Self:
        if self.unit is not None:
            canonical_price(self.asset, Decimal(1), self.unit)
        return self


class Evidence(SourceModel):
    observed_on: date
    status: Literal["HTTP_200", "DOCUMENTATION_ONLY", "NO_RESPONSE_VERIFIED"]
    payload_sha256: Sha256 | None = None
    rows: Annotated[int, Field(ge=0, le=10_000_000)] | None = None
    median_spacing_minutes: Annotated[int, Field(gt=0, le=525_600)] | None = None
    detail: Annotated[str, Field(min_length=1, max_length=350)]

    @model_validator(mode="after")
    def response_evidence_requires_a_hash(self) -> Self:
        if (self.status == "HTTP_200") != (self.payload_sha256 is not None):
            raise ValueError("only a fetched body can supply a body digest")
        return self


def _check_https(value: str, *, endpoint: bool = False) -> str:
    parsed = urlsplit(value)
    try:
        if (
            parsed.scheme != "https"
            or parsed.hostname is None
            or "." not in parsed.hostname
            or parsed.port not in (443, None)
            or parsed.username is not None
            or parsed.password is not None
            or (endpoint and parsed.fragment)
            or any(c.isspace() for c in value)
        ):
            raise ValueError("invalid URL")
    except ValueError:
        raise ValueError("expected credential-free HTTPS") from None
    return parsed.hostname


class Source(SourceModel):
    source_id: Slug
    group: Slug
    products: Annotated[tuple[Mapping, ...], Field(min_length=1, max_length=12)]
    documentation: Annotated[str, Field(max_length=400)]
    terms: Annotated[str, Field(max_length=400)]
    endpoints: Annotated[tuple[str, ...], Field(max_length=8)] = ()
    allowed_hosts: Annotated[tuple[str, ...], Field(max_length=8)] = ()
    timestamp: Timestamp
    availability: Literal["UNKNOWN", "LIVE_OBSERVED", "PROVIDER_RELEASE"] = "UNKNOWN"
    expected_poll_seconds: Annotated[int, Field(ge=15, le=86_400)] | None = None
    timeout_seconds: Annotated[int, Field(ge=1, le=15)] = 10
    max_attempts: Annotated[int, Field(ge=1, le=3)] = 3
    parser_version: Annotated[str, Field(pattern=r"^[a-z][a-z0-9:-]{0,62}$")]
    rights: Rights
    authentication: Literal["PUBLIC", "TOKEN", "SUBSCRIPTION", "UNCHECKED"] = "UNCHECKED"
    requires_attribution: bool = False
    retained_raw: bool = False
    export_raw: Literal[False] = False
    enabled: bool = False
    approval_ref: Annotated[str, Field(min_length=5, max_length=100)] | None = None
    evidence: tuple[Evidence, ...] = ()

    @model_validator(mode="after")
    def closed_source(self) -> Self:
        _check_https(self.documentation)
        _check_https(self.terms)
        if len(set(self.allowed_hosts)) != len(self.allowed_hosts):
            raise ValueError("duplicate host")
        for host in self.allowed_hosts:
            if _check_https(f"https://{host}", endpoint=True) != host:
                raise ValueError("expected an exact lowercase host")
        if any(_check_https(u, endpoint=True) not in self.allowed_hosts for u in self.endpoints):
            raise ValueError("an endpoint hostname is not on its source allowlist")
        if len({p.symbol for p in self.products}) != len(self.products):
            raise ValueError("duplicate provider symbol")
        if self.enabled and (
            self.rights != "APPROVED_INTERNAL"
            or self.approval_ref is None
            or not self.endpoints
            or self.expected_poll_seconds is None
            or self.availability == "UNKNOWN"
            or any(p.unit is None or p.semantics == "UNVERIFIED" for p in self.products)
        ):
            raise ValueError("source admission is not documented")
        if self.retained_raw and self.rights != "APPROVED_INTERNAL":
            raise ValueError("raw retention is not authorized by source rights")
        return self


class Catalog(SourceModel):
    version: Literal[1]
    sources: Annotated[tuple[Source, ...], Field(min_length=1, max_length=60)]

    @model_validator(mode="after")
    def catalog_has_unique_ids(self) -> Self:
        if len({s.source_id for s in self.sources}) != len(self.sources):
            raise ValueError("duplicate source ID")
        return self


class LoadedCatalog(SourceModel):
    content: Catalog
    sha256: Sha256


def load_catalog(path: Path) -> LoadedCatalog:
    try:
        with path.open("rb") as stream:
            raw = stream.read(_MAX_CONFIG_BYTES + 1)
        if len(raw) > _MAX_CONFIG_BYTES:
            raise RegistryError("source registry exceeds 64 KiB")
        document = yaml.load(raw, Loader=_UniqueSafeLoader)
        digest = sha256(raw).hexdigest()
        return LoadedCatalog(content=Catalog.model_validate(document), sha256=digest)
    except ValidationError as exc:
        paths = {
            ".".join(map(str, err["loc"][:-1] if err["type"] == "extra_forbidden" else err["loc"]))
            or "source registry"
            for err in exc.errors(include_input=False)
        }
        raise RegistryError("invalid source registry: " + ", ".join(sorted(paths))) from None
    except (OSError, UnicodeError, yaml.YAMLError):
        raise RegistryError("unable to read source registry") from None


def source_report(catalog: LoadedCatalog, source_id: str | None = None) -> dict[str, object]:
    """Report pinned observed evidence and rights without launching provider traffic."""
    sources = [s for s in catalog.content.sources if source_id is None or s.source_id == source_id]
    if not sources:
        raise RegistryError("unknown source ID")
    return {
        "schema_version": 1,
        "catalog_sha256": catalog.sha256,
        "network_attempted": False,
        "sources": [
            {
                "source_id": s.source_id,
                "group": s.group,
                "rights": s.rights,
                "enabled": s.enabled,
                "terms": s.terms,
                "assets": [p.asset.value for p in s.products],
                "availability": s.availability,
                "evidence": [e.model_dump(mode="json") for e in s.evidence],
            }
            for s in sources
        ],
    }


def readiness_report(catalog: LoadedCatalog) -> dict[str, object]:
    """Never infer historical causality or market permission from endpoint reachability."""
    ready = {
        p.asset
        for s in catalog.content.sources
        if s.enabled
        for p in s.products
        if p.semantics in {"OBSERVED", "AUXILIARY"}
    }
    required = {Asset.GOLD_18K_IRR_PER_GRAM, Asset.USD_IRR_FREE, Asset.XAUUSD_USD_PER_TROY_OZ}
    reasons = ["ALIGNED_POINT_IN_TIME_DATASET_NOT_VERIFIED"]
    if required - ready:
        reasons.insert(0, "REQUIRED_SOURCES_NOT_ADMITTED")
    return {
        "schema_version": 1,
        "catalog_sha256": catalog.sha256,
        "status": "BLOCKED_FOR_1H_VALIDATION",
        "publication_mode": "COLLECT_ONLY",
        "missing_source_assets": sorted(a.value for a in required - ready),
        "reason_codes": reasons,
        "network_attempted": False,
    }
