"""Small immutable artifact contracts. Safe to import without Polars."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Annotated, Final, Literal, Self
from urllib.parse import urlsplit

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from deepnull.clock import as_utc

MAX_ROWS: Final = 150_000
MAX_FEATURES: Final = 64
MAX_SOURCES: Final = 24
MAX_ARTIFACT_BYTES: Final = 256 * 1024 * 1024
MAX_MANIFEST_BYTES: Final = 128 * 1024
Sha256 = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
CodeCommit = Annotated[str, Field(pattern=r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")]
Slug = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")]
Version = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")]
SourceID = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_.:-]{0,95}$")]
Count = Annotated[int, Field(ge=0, le=MAX_ROWS)]
PositiveCount = Annotated[int, Field(ge=1, le=MAX_ROWS)]
Grid = Literal[5, 10, 15, 30, 60]
_RESERVED: Final = frozenset({"origin_utc", "source_ids", "snapshot_sha256", "label", "direction"})
_RESERVED_PREFIXES: Final = ("target_", "label_", "future_", "outcome_", "actual_", "realized_")


class ArtifactError(ValueError):
    """Artifact refused, invalid, or not intact; no partial publish."""


class DataMode(StrEnum):
    FIXTURE = "FIXTURE"
    AUTHENTIC = "AUTHENTIC"


class _ManifestModel(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")


class FeatureField(_ManifestModel):
    name: Slug
    unit: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_./%:-]{0,63}$")]
    nullable: bool = False
    dtype: Literal["Float64"] = "Float64"

    @model_validator(mode="after")
    def forbid_target_columns(self) -> Self:
        if self.name in _RESERVED or self.name.startswith(_RESERVED_PREFIXES):
            raise ValueError("Reserved feature column; targets and metadata are separate")
        return self


class SourceProvenance(_ManifestModel):
    source_id: SourceID
    group_id: SourceID
    version: Version
    input_sha256: Sha256
    permitted_use: Literal["FIXTURE_ONLY", "PRIVATE_RESEARCH"]
    terms_url: Annotated[str, Field(max_length=768)] | None = None
    target_eligible: bool = False

    @model_validator(mode="after")
    def match_rights(self) -> Self:
        fixture = self.permitted_use == "FIXTURE_ONLY"
        if self.source_id.startswith("fixture:") != fixture:
            raise ValueError("Fixture source ID and rights must agree")
        if fixture:
            if self.terms_url is not None:
                raise ValueError("Synthetic fixtures do not claim provider rights")
        else:
            url = self.terms_url
            if url is None or any(c.isspace() or not c.isprintable() for c in url):
                raise ValueError("Private research requires a documented source rights reference")
            parsed = urlsplit(url)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.port not in (None, 443)
                or parsed.query
            ):
                raise ValueError("Source rights reference must be HTTPS without credentials")
        return self


class DatasetProvenance(_ManifestModel):
    mode: DataMode
    sources: Annotated[tuple[SourceProvenance, ...], Field(min_length=1, max_length=MAX_SOURCES)]
    calendar_version: Version
    calendar_sha256: Sha256
    feature_version: Version
    feature_spec_sha256: Sha256
    label_version: Version
    label_spec_sha256: Sha256
    cutoff_policy: Version
    cutoff_policy_sha256: Sha256
    availability_policy: Literal["FIXTURE", "STRICT", "ESTIMATED_SENSITIVITY"]
    code_commit: CodeCommit
    grid_minutes: Grid
    target_tolerance_seconds: Annotated[int, Field(ge=0, le=300)] = 300
    target_asset: Literal["GOLD_18K_IRR_PER_GRAM"] = "GOLD_18K_IRR_PER_GRAM"
    target_unit: Literal["IRR_PER_GRAM"] = "IRR_PER_GRAM"
    horizon_minutes: Literal[60] = 60
    export_permitted: Literal[False] = False

    @model_validator(mode="after")
    def match_scope(self) -> Self:
        fixture = self.mode is DataMode.FIXTURE
        expected_use = "FIXTURE_ONLY" if fixture else "PRIVATE_RESEARCH"
        source_ids = [source.source_id for source in self.sources]
        if len(set(source_ids)) != len(source_ids):
            raise ValueError("Dataset source IDs must be unique")
        if (self.availability_policy == "FIXTURE") != fixture:
            raise ValueError("Availability scope does not match data mode")
        if any(source.permitted_use != expected_use for source in self.sources):
            raise ValueError("Fixture and authentic source provenance cannot be mixed")
        if not any(source.target_eligible for source in self.sources):
            raise ValueError("A canonical observed benchmark source must be identified")
        return self


class FrozenSplit(_ManifestModel):
    """UTC [start,end) interval; embargo applies before the next named split."""

    name: Slug
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    embargo_seconds: Annotated[int, Field(ge=0, le=365 * 86400)] = 0

    @model_validator(mode="after")
    def increasing(self) -> Self:
        if self.starts_at >= self.ends_at:
            raise ValueError("A split must end after it starts")
        return self

    def normalized(self) -> FrozenSplit:
        return self.model_copy(
            update={"starts_at": as_utc(self.starts_at), "ends_at": as_utc(self.ends_at)}
        )


class SplitEntry(_ManifestModel):
    interval: FrozenSplit
    rows: PositiveCount
    labeled_rows: Count

    @model_validator(mode="after")
    def counts_agree(self) -> Self:
        if self.labeled_rows > self.rows:
            raise ValueError("Labeled split rows cannot exceed total rows")
        return self


class FileEntry(_ManifestModel):
    path: Literal["features.parquet", "labels.parquet"]
    sha256: Sha256
    size_bytes: Annotated[int, Field(gt=0, le=MAX_ARTIFACT_BYTES)]
    rows: PositiveCount


class DatasetManifest(_ManifestModel):
    format_version: Literal[1] = 1
    parquet_writer: Version
    provenance: DatasetProvenance
    features: Annotated[tuple[FeatureField, ...], Field(min_length=1, max_length=MAX_FEATURES)]
    feature_file: FileEntry
    label_file: FileEntry | None
    min_origin_utc: AwareDatetime
    max_origin_utc: AwareDatetime
    splits: Annotated[tuple[SplitEntry, ...], Field(max_length=24)]
    split_sha256: Sha256

    @model_validator(mode="after")
    def validate_manifest(self) -> Self:
        names = [feature.name for feature in self.features]
        ids = [source.source_id for source in self.provenance.sources]
        if len(set(names)) != len(names):
            raise ValueError("Feature column names must be unique")
        if ids != sorted(ids):
            raise ValueError("Manifest sources must have stable sorted order")
        if self.min_origin_utc > self.max_origin_utc:
            raise ValueError("Dataset timestamp bounds are reversed")
        timestamps = (
            self.min_origin_utc,
            self.max_origin_utc,
            *(
                value
                for split in self.splits
                for value in (split.interval.starts_at, split.interval.ends_at)
            ),
        )
        if any(value.utcoffset() != timedelta(0) for value in timestamps):
            raise ValueError("Manifest timestamps must be UTC")
        if self.feature_file.path != "features.parquet":
            raise ValueError("Unexpected feature artifact name")
        if self.label_file and (
            self.label_file.path != "labels.parquet"
            or self.label_file.rows > self.feature_file.rows
        ):
            raise ValueError("Unexpected label artifact or row count")
        if split_digest(self.splits) != self.split_sha256:
            raise ValueError("Frozen split digest mismatch")
        if sum(split.rows for split in self.splits) > self.feature_file.rows:
            raise ValueError("Frozen splits count more rows than the dataset")
        if sum(split.labeled_rows for split in self.splits) > (
            self.label_file.rows if self.label_file else 0
        ):
            raise ValueError("Frozen splits count more labeled rows than exist")
        return self

    @property
    def dataset_id(self) -> str:
        return hashlib.sha256(self.canonical_bytes()).hexdigest()

    def canonical_bytes(self) -> bytes:
        return canonical_json(self.model_dump(mode="json"))


def canonical_json(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("ascii")


def split_digest(splits: tuple[SplitEntry, ...]) -> str:
    return hashlib.sha256(canonical_json([s.model_dump(mode="json") for s in splits])).hexdigest()


def manifest_from_bytes(content: bytes, *, mode: DataMode, dataset_id: str) -> DatasetManifest:
    if len(content) > MAX_MANIFEST_BYTES or hashlib.sha256(content).hexdigest() != dataset_id:
        raise ArtifactError("Manifest size or digest does not match dataset ID")
    try:
        manifest = DatasetManifest.model_validate_json(content)
    except ValueError as exc:
        raise ArtifactError("Invalid dataset manifest") from exc
    if manifest.provenance.mode is not mode or manifest.canonical_bytes() != content:
        raise ArtifactError("Dataset is not canonical or belongs to a different data mode")
    return manifest


def utc(value: datetime) -> datetime:
    try:
        return as_utc(value)
    except ValueError as exc:
        raise ArtifactError("Dataset timestamps must carry a valid timezone") from exc
