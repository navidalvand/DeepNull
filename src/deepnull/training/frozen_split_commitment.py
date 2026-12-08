"""Verify the existing split manifest without reconstructing rows or membership.

This projection is for offline audit only. Exact canonical bytes authenticate
metadata and commitments, not held labels, a lawful dataset, or authorization
to score a holdout. The v2 manifest has no independent asset/track assertion;
the registry combines the pinned dataset/split with its separate bundle scope.
"""

import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, Literal, cast

from deepnull.clock import utc_iso
from deepnull.domain.forecast import Direction
from deepnull.training.splits import FrozenSplits, HoldoutSeal, SplitPolicy

_MAX_BYTES: Final = 32 * 1024  # > two bounded partition records for each of the maximum 20 folds
_MAX_ORIGINS: Final = 150_000
_MAX_DEPTH: Final = 4  # document -> folds -> fold -> one partition
_US: Final = timedelta(microseconds=1)
_MINUTE_US: Final = 60 * 1_000_000
_SHA = re.compile(r"[a-f0-9]{64}")
type SplitDataMode = Literal["FIXTURE", "AUTHENTIC"]
_MANIFEST_KEYS: Final = frozenset(
    {
        "schema",
        "label_availability_rule",
        "dataset_sha256",
        "data_mode",
        "eligible_origins_sha256",
        "pre_holdout_label_timing_sha256",
        "horizon_minutes",
        "class_order",
        "policy",
        "folds",
        "final_fit",
        "calibration",
        "sealed_holdout",
    }
)
_POLICY_KEYS: Final = frozenset(
    {"folds", "calibration_percent", "holdout_percent", "tolerance_minutes", "embargo_minutes"}
)
_PARTITION_KEYS: Final = frozenset(
    {
        "raw_start",
        "boundary_exclusive",
        "raw_count",
        "embargoed",
        "unresolved",
        "late",
        "kept",
        "last_to_boundary_us",
        "first_kept",
        "last_kept",
        "kept_origins_sha256",
    }
)
_SEAL_KEYS: Final = frozenset({"first", "last", "count", "origins_sha256"})


class FrozenSplitCommitmentRefused(ValueError):
    """Fixed offline metadata error, excluding raw document contents or digests."""


@dataclass(frozen=True, slots=True, init=False)
class FrozenSplitCommitment:
    """A verified digest-only split; intentionally no rows, manifest writer or `.sha256`."""

    dataset_sha256: str
    data_mode: SplitDataMode
    policy: SplitPolicy
    holdout: HoldoutSeal
    verified_sha256: str

    def __init__(
        self,
        raw: bytes,
        *,
        expected_sha256: str,
        expected_dataset_sha256: str,
        expected_mode: SplitDataMode,
    ) -> None:
        dataset = _digest(expected_dataset_sha256)
        managed = _digest(expected_sha256)
        if expected_mode not in ("AUTHENTIC", "FIXTURE"):
            raise FrozenSplitCommitmentRefused("a separately pinned split data mode is required")
        if not isinstance(raw, bytes) or not 1 <= len(raw) <= _MAX_BYTES:
            raise FrozenSplitCommitmentRefused("bounded frozen split bytes are required")
        verified = hashlib.sha256(raw).hexdigest()
        if not hmac.compare_digest(verified, managed):
            raise FrozenSplitCommitmentRefused("split bytes do not match the pinned digest")
        policy, holdout = _verify_manifest(raw, dataset, expected_mode)
        object.__setattr__(self, "dataset_sha256", dataset)
        object.__setattr__(self, "data_mode", expected_mode)
        object.__setattr__(self, "policy", policy)
        object.__setattr__(self, "holdout", holdout)
        object.__setattr__(self, "verified_sha256", verified)


def parse_frozen_split_commitment(
    raw: bytes,
    *,
    expected_sha256: str,
    expected_dataset_sha256: str,
    expected_mode: SplitDataMode,
) -> FrozenSplitCommitment:
    """Return only authenticated v2 metadata tied to independent catalog commitments."""
    return FrozenSplitCommitment(
        raw,
        expected_sha256=expected_sha256,
        expected_dataset_sha256=expected_dataset_sha256,
        expected_mode=expected_mode,
    )


type OfflineSplitEvidence = FrozenSplits | FrozenSplitCommitment


def offline_split_sha256(split: OfflineSplitEvidence) -> str:
    """Digest dispatch for offline consumers, never for a live split writer."""
    if isinstance(split, FrozenSplitCommitment):
        return split.verified_sha256
    if isinstance(split, FrozenSplits):
        return split.sha256
    raise FrozenSplitCommitmentRefused("a frozen offline split commitment is required")


def _must(check: bool, diagnostic: str) -> None:
    if not check:
        raise FrozenSplitCommitmentRefused(diagnostic)


def _digest(value: object) -> str:
    if isinstance(value, str) and _SHA.fullmatch(value) is not None:
        return value
    raise FrozenSplitCommitmentRefused("split commitment must be a lowercase SHA-256 digest")


def _int(value: object) -> int:
    if type(value) is int:
        return value
    raise FrozenSplitCommitmentRefused("split counts and policy values must be exact integers")


def _count(value: object, *, minimum: int = 0) -> int:
    result = _int(value)
    if minimum <= result <= _MAX_ORIGINS:
        return result
    raise FrozenSplitCommitmentRefused("split count is outside its supported bound")


def _utc(value: object) -> datetime:
    if isinstance(value, str) and 20 <= len(value) <= 27 and value.endswith("Z"):
        try:
            instant = datetime.fromisoformat(value)
            if utc_iso(instant) == value:
                return instant
        except (ValueError, OverflowError):
            pass
    raise FrozenSplitCommitmentRefused("split instant must use canonical UTC")


def _shape(value: object, keys: frozenset[str]) -> dict[str, object]:
    if isinstance(value, dict) and value.keys() == keys:
        return cast(dict[str, object], value)
    raise FrozenSplitCommitmentRefused("split manifest has unexpected fields or structure")


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    clean: dict[str, object] = {}
    for key, value in pairs:
        if key in clean:
            raise FrozenSplitCommitmentRefused("duplicate split manifest field")
        clean[key] = value
    return clean


def _no_fraction(_: str) -> object:
    raise FrozenSplitCommitmentRefused("non-integer split manifest numbers are forbidden")


def _parse_integer(value: str) -> int:
    if len(value) > 19:
        raise FrozenSplitCommitmentRefused("split manifest integer exceeds wire bounds")
    return int(value)


def _bound_depth(raw: bytes) -> None:
    # Apply the known wire shape's depth ceiling before recursive JSON parsing.
    # Delimiters in (including escaped) quoted strings are not structure.
    depth = 0
    quoted = escaped = False
    for token in raw:
        if quoted:
            if escaped:
                escaped = False
            elif token == 92:  # backslash
                escaped = True
            elif token == 34:  # quote
                quoted = False
        elif token == 34:
            quoted = True
        elif token in (91, 123):  # [ or {
            depth += 1
            if depth > _MAX_DEPTH:
                raise FrozenSplitCommitmentRefused("split JSON exceeds the wire depth bound")
        elif token in (93, 125):  # ] or }
            depth -= 1
            if depth < 0:
                raise FrozenSplitCommitmentRefused("split manifest is not canonical JSON")


def _canonical_document(raw: bytes) -> dict[str, object]:
    _bound_depth(raw)
    try:
        model: object = json.loads(
            raw.decode("ascii"),
            object_pairs_hook=_unique,
            parse_int=_parse_integer,
            parse_float=_no_fraction,
            parse_constant=_no_fraction,
        )
        if (
            json.dumps(model, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
            == raw
        ):
            return _shape(model, _MANIFEST_KEYS)
    except (UnicodeError, RecursionError, json.JSONDecodeError):
        pass
    raise FrozenSplitCommitmentRefused("split manifest is not canonical JSON")


@dataclass(frozen=True, slots=True)
class _PartitionCommitment:
    start: datetime
    boundary: datetime
    count: int
    kept: int
    first_kept: datetime
    last_kept: datetime


def _partition(value: object, *, embargo_and_window_us: int) -> _PartitionCommitment:
    fields = _shape(value, _PARTITION_KEYS)
    start, boundary = _utc(fields["raw_start"]), _utc(fields["boundary_exclusive"])
    first, last = _utc(fields["first_kept"]), _utc(fields["last_kept"])
    total, kept = _count(fields["raw_count"], minimum=1), _count(fields["kept"], minimum=1)
    excluded = sum(_count(fields[key]) for key in ("embargoed", "unresolved", "late"))
    last_gap = (boundary - last) // _US
    _digest(fields["kept_origins_sha256"])
    _must(
        total == kept + excluded
        and start <= first <= last < boundary
        and (first == last) == (kept == 1)
        and (total != 1 or start == first)
        and kept <= (last - first) // _US + 1
        and total <= (boundary - start) // _US
        and _int(fields["last_to_boundary_us"]) == last_gap
        and last_gap > embargo_and_window_us,
        "split partition counts or temporal commitments are inconsistent",
    )
    return _PartitionCommitment(start, boundary, total, kept, first, last)


def _retains(
    expanded: _PartitionCommitment, prior: tuple[_PartitionCommitment, _PartitionCommitment]
) -> None:
    train, validation = prior
    retained = train.kept + validation.kept  # disjoint previous raw blocks
    # The same frozen revision map is used in each fold. The widened
    # boundary can admit more old train rows, but cannot remove any kept row.
    # The previous validation keeps exactly its old right-edge cutoff.
    _must(
        expanded.kept >= retained
        and expanded.first_kept <= train.first_kept
        and (expanded.kept != retained or expanded.first_kept == train.first_kept)
        and expanded.last_kept == validation.last_kept,
        "expanding fold retained commitments are contradictory",
    )


def _seal(value: object) -> HoldoutSeal:
    fields = _shape(value, _SEAL_KEYS)
    first, last = _utc(fields["first"]), _utc(fields["last"])
    count = _count(fields["count"], minimum=1)
    _must(
        first <= last and (first == last) == (count == 1) and count <= (last - first) // _US + 1,
        "sealed holdout count or time span is inconsistent",
    )
    return HoldoutSeal(first, last, count, _digest(fields["origins_sha256"]))


def _verify_manifest(
    raw: bytes, dataset: str, mode: SplitDataMode
) -> tuple[SplitPolicy, HoldoutSeal]:
    fields = _canonical_document(raw)
    _must(
        fields["schema"] == "deepnull.temporal-split.v2"
        and fields["label_availability_rule"] == "strictly-before-next-boundary-minus-embargo"
        and _int(fields["horizon_minutes"]) == 60
        and fields["class_order"] == [direction.value for direction in Direction]
        and _digest(fields["dataset_sha256"]) == dataset
        and fields["data_mode"] == mode,
        "split schema, class order, horizon or pinned dataset/mode disagrees",
    )
    _digest(fields["eligible_origins_sha256"])
    _digest(fields["pre_holdout_label_timing_sha256"])
    policy_fields = _shape(fields["policy"], _POLICY_KEYS)
    try:
        policy = SplitPolicy(**{key: _int(value) for key, value in policy_fields.items()})
    except ValueError:
        raise FrozenSplitCommitmentRefused("frozen split policy is invalid") from None
    cutoff_us = (policy.embargo_minutes + 60 + policy.tolerance_minutes) * _MINUTE_US
    final_fit = _partition(fields["final_fit"], embargo_and_window_us=cutoff_us)
    calibration = _partition(fields["calibration"], embargo_and_window_us=cutoff_us)
    holdout = _seal(fields["sealed_holdout"])
    total = final_fit.count + calibration.count + holdout.count
    folds = fields["folds"]
    if not isinstance(folds, list) or len(folds) != policy.folds:
        raise FrozenSplitCommitmentRefused("wrong number of frozen chronological folds")
    _must(
        total <= _MAX_ORIGINS
        and final_fit.count >= policy.folds + 1
        and holdout.count == (total * policy.holdout_percent + 99) // 100
        and calibration.count == (total * policy.calibration_percent + 99) // 100
        and final_fit.boundary == calibration.start
        and calibration.boundary == holdout.first,
        "split partition totals or reserved chronology disagree with policy",
    )
    prior: tuple[_PartitionCommitment, _PartitionCommitment] | None = None
    for i, record in enumerate(folds, start=1):
        fold = _shape(record, frozenset({"train", "validation"}))
        train = _partition(fold["train"], embargo_and_window_us=cutoff_us)
        validation = _partition(fold["validation"], embargo_and_window_us=cutoff_us)
        expected_train_size = final_fit.count * i // (policy.folds + 1)
        expected_end = final_fit.count * (i + 1) // (policy.folds + 1)
        _must(
            train.start == final_fit.start
            and train.boundary == validation.start
            and (prior is None or prior[1].boundary == validation.start)
            and train.count == expected_train_size
            and validation.count == expected_end - expected_train_size,
            "expanding fold geometry disagrees with frozen metadata",
        )
        if prior is not None:
            _retains(train, prior)
        prior = (train, validation)
    if prior is None or prior[1].boundary != final_fit.boundary:
        raise FrozenSplitCommitmentRefused("final fold does not reach the frozen fit boundary")
    _retains(final_fit, prior)
    return policy, holdout
