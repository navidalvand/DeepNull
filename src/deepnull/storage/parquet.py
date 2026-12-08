"""Offline-only immutable, content-addressed Parquet datasets.

Paths below the explicitly supplied data root are not trusted. All operations
use directory-relative descriptors, no symlinks, and private permissions.
Publishing needs Linux renameat2(RENAME_NOREPLACE), as used by the deployment.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import math
import os
import re
import stat
from bisect import bisect_left
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, BinaryIO, Final, Literal
from uuid import uuid4

from deepnull.domain.forecast import Direction
from deepnull.storage.manifests import (
    MAX_ARTIFACT_BYTES,
    MAX_FEATURES,
    MAX_MANIFEST_BYTES,
    MAX_ROWS,
    MAX_SOURCES,
    ArtifactError,
    DataMode,
    DatasetManifest,
    DatasetProvenance,
    FeatureField,
    FileEntry,
    FrozenSplit,
    SplitEntry,
    manifest_from_bytes,
    split_digest,
    utc,
)

if TYPE_CHECKING:
    import polars as pl  # type: ignore[import-not-found, unused-ignore]

_MANIFEST: Final = "manifest.json"
_FEATURES: Final = "features.parquet"
_LABELS: Final = "labels.parquet"
_SHA: Final = re.compile(r"[a-f0-9]{64}")
_DIR_FLAGS: Final = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
_LABEL_COLUMNS: Final = (
    "origin_utc",
    "target_at",
    "actual_target_at",
    "label_available_at",
    "direction",
    "log_return",
    "horizon_error_us",
    "source_id",
    "base_payload_sha256",
    "target_payload_sha256",
)
_HOUR: Final = timedelta(hours=1)


@dataclass(frozen=True, slots=True, kw_only=True)
class LabelRecord:
    """A mature resolved revision, with the time this exact revision became known.

    Use the frozen resolver's checked_at, never the market target event timestamp
    or a later retrospective reconstruction of when it might have been known.
    """

    target_at: datetime
    actual_target_at: datetime
    label_available_at: datetime
    direction: Direction
    log_return: float
    horizon_error_us: int
    source_id: str
    base_payload_sha256: str
    target_payload_sha256: str


@dataclass(frozen=True, slots=True, kw_only=True)
class FeatureRecord:
    origin_utc: datetime
    mode: DataMode
    features: Mapping[str, float | None]
    snapshot_sha256: str
    source_ids: tuple[str, ...]
    label: LabelRecord | None = None


@dataclass(frozen=True, slots=True)
class DatasetArtifact:
    dataset_id: str
    relative_directory: Path
    manifest: DatasetManifest


def _safe_id(value: object) -> bool:
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


def _directory(mode: DataMode, dataset_id: str) -> Path:
    return Path("features") / mode.value.lower() / f"dataset={dataset_id}"


@contextmanager
def _open_dir(parent: int, name: str, *, create: bool, private: bool) -> Iterator[int]:
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
        else:
            os.fsync(parent)
    fd = os.open(name, _DIR_FLAGS, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if private and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
            raise ArtifactError("Artifact directories must be private and owned by this user")
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _mode_dir(root: Path, mode: DataMode, *, create: bool) -> Iterator[int]:
    if not isinstance(mode, DataMode):
        raise ArtifactError("Explicit data mode is required")
    absolute = root.absolute()
    if ".." in absolute.parts:
        raise ArtifactError("Data root cannot contain a traversing path component")
    with (
        _anchored_root(absolute) as fd,
        _open_dir(fd, "features", create=create, private=True) as features,
        _open_dir(features, mode.value.lower(), create=create, private=True) as destination,
    ):
        yield destination


@contextmanager
def _anchored_root(root: Path) -> Iterator[int]:
    # The caller designates an existing trusted root. Do not follow symlinks
    # even in its parent components; later lookups are relative to the open fd.
    fd = os.open(root.anchor, _DIR_FLAGS)
    try:
        for component in root.parts[1:]:
            child = os.open(component, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise ArtifactError("Data root must be owner-controlled")
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _new_file(parent: int, name: str) -> Iterator[BinaryIO]:
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
    with os.fdopen(fd, "wb") as stream:
        yield stream
        stream.flush()
        os.fchmod(stream.fileno(), 0o400)
        os.fsync(stream.fileno())


@contextmanager
def _read_file(parent: int, name: str, *, size_cap: int) -> Iterator[BinaryIO]:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o400
            or info.st_nlink != 1
            or not 0 < info.st_size <= size_cap
        ):
            raise ArtifactError("Unexpected artifact file type, permissions or size")
        stream = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    with stream:
        yield stream


def _publish(parent: int, old: str, final: str) -> bool:
    # Plain POSIX rename can replace an existing empty directory. Use an
    # exclusive atomic rename and fail closed on platforms lacking it.
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, "renameat2", None)
    if rename is None:
        raise ArtifactError("Artifact publication requires Linux atomic no-replace rename")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(parent, os.fsencode(old), parent, os.fsencode(final), 1) == 0:
        return True
    error = ctypes.get_errno()
    if error in (errno.EEXIST, errno.ENOTEMPTY):
        return False
    raise OSError(error, os.strerror(error))


def _us(value: timedelta) -> int:
    return (value.days * 86400 + value.seconds) * 1_000_000 + value.microseconds


def _finite(value: object) -> bool:
    return type(value) is float and math.isfinite(value)


def _values(
    row: FeatureRecord, fields: tuple[FeatureField, ...], sources: set[str], mode: DataMode
) -> tuple[float | None, ...]:
    if (
        row.mode is not mode
        or not _safe_id(row.snapshot_sha256)
        or type(row.source_ids) is not tuple
        or len(row.source_ids) > MAX_SOURCES
        or any(not isinstance(source, str) for source in row.source_ids)
        or len(set(row.source_ids)) != len(row.source_ids)
        or not set(row.source_ids) <= sources
        or len(row.features) != len(fields)
        or set(row.features) != {field.name for field in fields}
    ):
        raise ArtifactError("Feature schema, data mode or source provenance mismatch")
    values: list[float | None] = []
    for field in fields:
        value = row.features[field.name]
        if (value is None and not field.nullable) or (value is not None and not _finite(value)):
            raise ArtifactError("Feature must be finite Float64 or explicitly nullable")
        values.append(value)
    return tuple(values)


def _label_values(
    origin: datetime,
    row: FeatureRecord,
    label: LabelRecord,
    target_sources: set[str],
    tolerance: int,
) -> tuple[object, ...]:
    target = utc(label.target_at)
    actual = utc(label.actual_target_at)
    available = utc(label.label_available_at)
    if (
        target != origin + _HOUR
        or abs(_us(actual - target)) > tolerance * 1_000_000
        or type(label.horizon_error_us) is not int
        or label.horizon_error_us != _us(actual - target)
        or not isinstance(label.direction, Direction)
        or not _finite(label.log_return)
        or label.source_id not in target_sources
        or label.source_id not in row.source_ids
        or not _safe_id(label.base_payload_sha256)
        or not _safe_id(label.target_payload_sha256)
    ):
        raise ArtifactError("Invalid resolved label horizon, schema or benchmark provenance")
    if available < max(actual, target + timedelta(seconds=tolerance)):
        raise ArtifactError(
            "Resolved label is unavailable before the target/tolerance window matures"
        )
    return (
        origin,
        target,
        actual,
        available,
        label.direction.value,
        label.log_return,
        label.horizon_error_us,
        label.source_id,
        label.base_payload_sha256,
        label.target_payload_sha256,
    )


@dataclass(frozen=True, slots=True)
class _Validated:
    feature_rows: list[tuple[object, ...]]
    label_rows: list[tuple[object, ...]]
    origins: list[datetime]
    splits: tuple[SplitEntry, ...]


def _splits(
    intervals: tuple[FrozenSplit, ...],
    origins: list[datetime],
    label_availability: Mapping[datetime, datetime],
    tolerance: int,
) -> tuple[SplitEntry, ...]:
    if len(intervals) > 24 or len({s.name for s in intervals}) != len(intervals):
        raise ArtifactError("Frozen split count or names are invalid")
    ordered = sorted((split.normalized() for split in intervals), key=lambda s: s.starts_at)
    entries: list[SplitEntry] = []
    for i, current in enumerate(ordered):
        lower = bisect_left(origins, current.starts_at)
        upper = bisect_left(origins, current.ends_at)
        if lower == upper:
            raise ArtifactError("A frozen split cannot claim an empty interval")
        labels = [
            label_availability[origin]
            for origin in origins[lower:upper]
            if origin in label_availability
        ]
        if i + 1 < len(ordered):
            next_start = ordered[i + 1].starts_at
            embargo = timedelta(seconds=current.embargo_seconds)
            if (
                current.ends_at + embargo > next_start
                or (embargo and current.embargo_seconds < 3600 + tolerance)
                # Every stored availability is at/after maturity, so this also
                # covers the complete scheduled target/tolerance window.
                or any(available >= next_start - embargo for available in labels)
            ):
                raise ArtifactError(
                    "Frozen split overlaps, violates embargo or leaks a target window or late label"
                )
        entries.append(SplitEntry(interval=current, rows=upper - lower, labeled_rows=len(labels)))
    return tuple(entries)


def _prepare(
    provenance: DatasetProvenance,
    fields: tuple[FeatureField, ...],
    rows: tuple[FeatureRecord, ...],
    intervals: tuple[FrozenSplit, ...],
) -> _Validated:
    if (
        not 0 < len(rows) <= MAX_ROWS
        or not 0 < len(fields) <= MAX_FEATURES
        or len({field.name for field in fields}) != len(fields)
    ):
        raise ArtifactError("Dataset row/column count or schema is invalid")

    origin_rows = sorted(((utc(row.origin_utc), row) for row in rows), key=lambda pair: pair[0])
    sources = {source.source_id for source in provenance.sources}
    targets = {source.source_id for source in provenance.sources if source.target_eligible}
    features: list[tuple[object, ...]] = []
    labels: list[tuple[object, ...]] = []
    label_availability: dict[datetime, datetime] = {}
    origins: list[datetime] = []
    for origin, row in origin_rows:
        if origins and origin == origins[-1]:
            raise ArtifactError("Duplicate UTC origin")
        origins.append(origin)
        values = _values(row, fields, sources, provenance.mode)
        features.append((origin, row.snapshot_sha256, sorted(row.source_ids), *values))
        if row.label is not None:
            labels.append(
                _label_values(origin, row, row.label, targets, provenance.target_tolerance_seconds)
            )
            label_availability[origin] = utc(row.label.label_available_at)
    splits = _splits(intervals, origins, label_availability, provenance.target_tolerance_seconds)
    return _Validated(features, labels, origins, splits)


def _feature_schema(fields: tuple[FeatureField, ...]) -> dict[str, pl.DataType | type[pl.DataType]]:
    import polars as pl  # type: ignore[import-not-found, unused-ignore]

    return {
        "origin_utc": pl.Datetime("us", "UTC"),
        "snapshot_sha256": pl.String,
        "source_ids": pl.List(pl.String),
        **{field.name: pl.Float64 for field in fields},
    }


def _label_schema() -> dict[str, pl.DataType | type[pl.DataType]]:
    import polars as pl  # type: ignore[import-not-found, unused-ignore]

    stamp = pl.Datetime("us", "UTC")
    return dict(
        zip(
            _LABEL_COLUMNS,
            (
                stamp,
                stamp,
                stamp,
                stamp,
                pl.String,
                pl.Float64,
                pl.Int64,
                pl.String,
                pl.String,
                pl.String,
            ),
            strict=True,
        )
    )


def _fingerprint(stream: BinaryIO) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    while part := stream.read(1024 * 1024):
        size += len(part)
        if size > MAX_ARTIFACT_BYTES:
            raise ArtifactError("Parquet artifact exceeds the file size bound")
        digest.update(part)
    return digest.hexdigest(), size


def _write_frame(
    fd: int, name: Literal["features.parquet", "labels.parquet"], frame: pl.DataFrame
) -> FileEntry:
    with _new_file(fd, name) as stream:
        frame.write_parquet(stream, compression="zstd", compression_level=3, row_group_size=8192)
    with _read_file(fd, name, size_cap=MAX_ARTIFACT_BYTES) as stream:
        sha, size = _fingerprint(stream)
    return FileEntry(path=name, sha256=sha, size_bytes=size, rows=frame.height)


def _read_frame(
    fd: int, entry: FileEntry, schema: dict[str, pl.DataType | type[pl.DataType]]
) -> pl.DataFrame:
    import polars as pl  # type: ignore[import-not-found, unused-ignore]

    with _read_file(fd, entry.path, size_cap=MAX_ARTIFACT_BYTES) as stream:
        before = os.fstat(stream.fileno())
        if _fingerprint(stream) != (entry.sha256, entry.size_bytes):
            raise ArtifactError("Parquet artifact checksum or size mismatch")
        try:
            stream.seek(0)
            if list(pl.read_parquet_schema(stream).items()) != list(schema.items()):
                raise ArtifactError("Parquet physical schema or column order mismatch")
            stream.seek(0)
            frame = pl.read_parquet(
                stream, n_rows=entry.rows + 1, parallel="none", low_memory=True, memory_map=False
            )
        except pl.exceptions.PolarsError as exc:
            raise ArtifactError("Parquet artifact could not be decoded") from exc
        after = os.fstat(stream.fileno())
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        ):
            raise ArtifactError("Parquet artifact changed during checked read")
    if frame.height != entry.rows:
        raise ArtifactError("Parquet row count mismatch")
    return frame


def _verify_fd(
    fd: int, *, mode: DataMode, dataset_id: str
) -> tuple[DatasetManifest, tuple[FeatureRecord, ...]]:
    with _read_file(fd, _MANIFEST, size_cap=MAX_MANIFEST_BYTES) as stream:
        manifest = manifest_from_bytes(
            stream.read(MAX_MANIFEST_BYTES + 1), mode=mode, dataset_id=dataset_id
        )
    expected = {_MANIFEST, _FEATURES}
    if manifest.label_file is not None:
        expected.add(_LABELS)
    if set(os.listdir(fd)) != expected:
        raise ArtifactError("Dataset directory contains missing or unexpected entries")

    features = _read_frame(fd, manifest.feature_file, _feature_schema(manifest.features))
    label_rows = (
        _read_frame(fd, manifest.label_file, _label_schema()).iter_rows()
        if manifest.label_file
        else iter(())
    )
    labels: dict[datetime, LabelRecord] = {}
    prior_label: datetime | None = None
    for (
        origin,
        at,
        actual,
        available,
        direction,
        result,
        error,
        source,
        base,
        observed,
    ) in label_rows:
        origin = utc(origin)
        if prior_label is not None and prior_label >= origin:
            raise ArtifactError("Label origins must be strictly increasing")
        prior_label = origin
        try:
            typed_direction = Direction(direction)
        except ValueError as exc:
            raise ArtifactError("Invalid stored label direction") from exc
        labels[origin] = LabelRecord(
            target_at=utc(at),
            actual_target_at=utc(actual),
            label_available_at=utc(available),
            direction=typed_direction,
            log_return=result,
            horizon_error_us=error,
            source_id=source,
            base_payload_sha256=base,
            target_payload_sha256=observed,
        )
    rows: list[FeatureRecord] = []
    prior: datetime | None = None
    for origin, sha, sources, *values in features.iter_rows():
        origin = utc(origin)
        if prior is not None and prior >= origin:
            raise ArtifactError("Feature origins must be strictly increasing")
        prior = origin
        if sources is None or any(not isinstance(source, str) for source in sources):
            raise ArtifactError("Invalid row provenance")
        if sorted(sources) != sources:
            raise ArtifactError("Unsorted source provenance")
        rows.append(
            FeatureRecord(
                origin_utc=origin,
                mode=mode,
                features=MappingProxyType(
                    dict(zip((field.name for field in manifest.features), values, strict=True))
                ),
                snapshot_sha256=sha,
                source_ids=tuple(sources),
                label=labels.pop(origin, None),
            )
        )
    if labels:
        raise ArtifactError("Label origin lacks a corresponding feature record")
    verified = _prepare(
        manifest.provenance,
        manifest.features,
        tuple(rows),
        tuple(s.interval for s in manifest.splits),
    )
    if (
        verified.origins[0] != manifest.min_origin_utc
        or verified.origins[-1] != manifest.max_origin_utc
        or verified.splits != manifest.splits
    ):
        raise ArtifactError("Manifest date or split bounds do not match Parquet")
    return manifest, tuple(rows)


def read_verified_dataset(
    root: Path,
    *,
    mode: DataMode,
    dataset_id: str,
) -> tuple[DatasetArtifact, tuple[FeatureRecord, ...]]:
    """Read pinned owner-produced Parquet from one checked set of descriptors.

    This offline helper returns the selected immutable dataset, including any
    label artifact, to a caller already authorized to read that local root.
    A valid manifest does not authorize public export or source reuse.
    """
    if not _safe_id(dataset_id):
        raise ArtifactError("Dataset ID must be a lowercase SHA-256 digest")
    try:
        with (
            _mode_dir(root, mode, create=False) as parent,
            _open_dir(parent, f"dataset={dataset_id}", create=False, private=True) as fd,
        ):
            manifest, rows = _verify_fd(fd, mode=mode, dataset_id=dataset_id)
    except ModuleNotFoundError as exc:
        raise ArtifactError("Verifying offline datasets requires the optional ml extra") from exc
    except OSError as exc:
        raise ArtifactError("Dataset directory or file is unavailable or unsafe") from exc
    return DatasetArtifact(dataset_id, _directory(mode, dataset_id), manifest), rows


def verify_dataset(root: Path, *, mode: DataMode, dataset_id: str) -> DatasetArtifact:
    """Verify a pinned digest, mode, permissions, bytes, schemas and causal splits."""
    artifact, _ = read_verified_dataset(root, mode=mode, dataset_id=dataset_id)
    return artifact


def write_dataset(
    root: Path,
    *,
    provenance: DatasetProvenance,
    fields: tuple[FeatureField, ...],
    rows: tuple[FeatureRecord, ...],
    splits: tuple[FrozenSplit, ...] = (),
) -> DatasetArtifact:
    """Write, fsync, fully verify, and atomically publish a private dataset.

    Callers supply pre-admitted source rights and causal snapshots. Hashes
    attest bytes and immutable lineage references, not a provider's legal
    terms, the truth of observations, or the absence of upstream leakage.
    """
    try:
        import polars as pl  # type: ignore[import-not-found, unused-ignore]
    except ModuleNotFoundError as exc:
        raise ArtifactError("Writing offline datasets requires the optional ml extra") from exc
    validated = _prepare(provenance, fields, rows, splits)
    normalized = provenance.model_copy(
        update={"sources": tuple(sorted(provenance.sources, key=lambda source: source.source_id))}
    )
    stage = ".staging-" + uuid4().hex
    try:
        with _mode_dir(root, provenance.mode, create=True) as parent:
            os.mkdir(stage, 0o700, dir_fd=parent)
            published = False
            try:
                with _open_dir(parent, stage, create=False, private=True) as fd:
                    feature_file = _write_frame(
                        fd,
                        _FEATURES,
                        pl.DataFrame(
                            validated.feature_rows, schema=_feature_schema(fields), orient="row"
                        ),
                    )
                    label_file = (
                        _write_frame(
                            fd,
                            _LABELS,
                            pl.DataFrame(
                                validated.label_rows, schema=_label_schema(), orient="row"
                            ),
                        )
                        if validated.label_rows
                        else None
                    )
                    manifest = DatasetManifest(
                        parquet_writer=pl.__version__,
                        provenance=normalized,
                        features=fields,
                        feature_file=feature_file,
                        label_file=label_file,
                        min_origin_utc=validated.origins[0],
                        max_origin_utc=validated.origins[-1],
                        splits=validated.splits,
                        split_sha256=split_digest(validated.splits),
                    )
                    dataset_id = manifest.dataset_id
                    with _new_file(fd, _MANIFEST) as stream:
                        stream.write(manifest.canonical_bytes())
                    _verify_fd(fd, mode=provenance.mode, dataset_id=dataset_id)
                    os.fsync(fd)
                    final = f"dataset={dataset_id}"
                    published = _publish(parent, stage, final)
                    if published:
                        os.fsync(parent)
                    else:
                        # Identical concurrent/restarted writes are safe, but an
                        # empty, tampered, or wrongly linked directory is not.
                        with _open_dir(parent, final, create=False, private=True) as existing:
                            _verify_fd(existing, mode=provenance.mode, dataset_id=dataset_id)
            finally:
                if not published:
                    with _open_dir(parent, stage, create=False, private=True) as fd:
                        for name in (_MANIFEST, _FEATURES, _LABELS):
                            with suppress(FileNotFoundError):
                                os.unlink(name, dir_fd=fd)
                    os.rmdir(stage, dir_fd=parent)
                    os.fsync(parent)
    except OSError as exc:
        raise ArtifactError("Dataset write could not be safely completed") from exc
    return DatasetArtifact(dataset_id, _directory(provenance.mode, dataset_id), manifest)
