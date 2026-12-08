"""Freeze causal split membership from a single-cadence snapshot, without reading target values.

Percentages are of the full eligible-origin calendar, before dropping rows, not of outcomes
that happened to resolve. All candidates must use the same snapshot and split digest.
This module neither evaluates the sealed holdout nor certifies research data sufficiency.
"""

import hashlib
import itertools
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Final, Literal

from deepnull.clock import HORIZON, as_utc, utc_iso
from deepnull.domain.forecast import Direction

# Cap intake before sorting/materialization, including for a generator with no end.
_MAX_ORIGINS: Final = 150_000


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _sequence_digest(rows: Iterable[object]) -> str:
    # Hash a canonical JSON array in a single pass rather than materializing its serialization.
    digest = hashlib.sha256(b"[")
    for i, row in enumerate(rows):
        if i:
            digest.update(b",")
        digest.update(_canonical(row))
    digest.update(b"]")
    return digest.hexdigest()


def _origins_digest(origins: tuple[datetime, ...]) -> str:
    return _sequence_digest(utc_iso(origin) for origin in origins)


@dataclass(frozen=True, slots=True)
class SplitPolicy:
    folds: int = 5
    calibration_percent: int = 15
    holdout_percent: int = 20
    tolerance_minutes: int = 5
    embargo_minutes: int = 65

    def __post_init__(self) -> None:
        if any(type(value) is not int for value in asdict(self).values()):
            raise ValueError("split policy requires integer parameters")
        if not 2 <= self.folds <= 20:
            raise ValueError("expected 2 to 20 expanding folds")
        if min(self.calibration_percent, self.holdout_percent) < 1 or (
            self.calibration_percent + self.holdout_percent >= 100
        ):
            raise ValueError("development, calibration and holdout must each be nonempty")
        if not 0 <= self.tolerance_minutes <= 5 or not (
            60 + self.tolerance_minutes
            <= self.embargo_minutes
            <= timedelta.max // timedelta(minutes=1)
        ):
            raise ValueError("embargo must cover the horizon plus the configured 0-5m tolerance")


@dataclass(frozen=True, slots=True)
class Partition:
    """Retained origins and a mutually exclusive audit of exclusions, in priority order."""

    origins: tuple[datetime, ...]
    raw_start: datetime
    boundary: datetime  # first raw origin of the next chronological partition
    embargoed: int  # origin + embargo >= next boundary (includes target overlap)
    unresolved: int  # no known outcome revision availability
    late: int  # frozen revision available at or after boundary minus embargo

    def _record(self) -> dict[str, object]:
        return {
            "raw_start": utc_iso(self.raw_start),
            "boundary_exclusive": utc_iso(self.boundary),
            "raw_count": len(self.origins) + self.embargoed + self.unresolved + self.late,
            "embargoed": self.embargoed,
            "unresolved": self.unresolved,
            "late": self.late,
            "kept": len(self.origins),
            "last_to_boundary_us": (self.boundary - self.origins[-1]) // timedelta(microseconds=1),
            "first_kept": utc_iso(self.origins[0]),
            "last_kept": utc_iso(self.origins[-1]),
            "kept_origins_sha256": _origins_digest(self.origins),
        }


@dataclass(frozen=True, slots=True)
class Fold:
    train: Partition
    validation: Partition


@dataclass(frozen=True, slots=True)
class HoldoutSeal:
    """Only a calendar range, count and membership digest, not a row loader or results."""

    first: datetime
    last: datetime
    count: int
    origins_sha256: str


@dataclass(frozen=True, slots=True)
class FrozenSplits:
    dataset_sha256: str
    data_mode: Literal["FIXTURE", "AUTHENTIC"]
    policy: SplitPolicy
    origins_sha256: str
    development_label_timing_sha256: str
    folds: tuple[Fold, ...]
    final_fit: Partition  # combine all eligible development rows only after dev model selection
    calibration: Partition
    holdout: HoldoutSeal

    def manifest_bytes(self) -> bytes:
        """Versioned canonical bytes; store immutably with the pinned dataset, code and config."""
        return _canonical(
            {
                "schema": "deepnull.temporal-split.v2",
                "label_availability_rule": "strictly-before-next-boundary-minus-embargo",
                "dataset_sha256": self.dataset_sha256,
                "data_mode": self.data_mode,
                "eligible_origins_sha256": self.origins_sha256,
                "pre_holdout_label_timing_sha256": self.development_label_timing_sha256,
                "horizon_minutes": 60,
                "class_order": [direction.value for direction in Direction],
                "policy": asdict(self.policy),
                "folds": [
                    {"train": f.train._record(), "validation": f.validation._record()}
                    for f in self.folds
                ],
                "final_fit": self.final_fit._record(),
                "calibration": self.calibration._record(),
                "sealed_holdout": {
                    "first": utc_iso(self.holdout.first),
                    "last": utc_iso(self.holdout.last),
                    "count": self.holdout.count,
                    "origins_sha256": self.holdout.origins_sha256,
                },
            }
        )

    @property
    def sha256(self) -> str:
        return _digest(self.manifest_bytes())


def freeze_splits(
    origins: Iterable[datetime],
    *,
    dataset_sha256: str,
    data_mode: Literal["FIXTURE", "AUTHENTIC"],
    label_available_at: Mapping[datetime, datetime],
    policy: SplitPolicy = SplitPolicy(),
) -> FrozenSplits:
    """Freeze membership before passing any prices, labels or features to a trainer.

    Pass *eligible scheduled origins*, not just rows with known labels or a given class.
    `label_available_at` keys are UTC origins and values are the defensible resolution times
    of the exact revisions referenced by the dataset. Missing means unresolved; no assumption
    that the label became available when its nominal target matured. We never iterate this map
    or query it for a holdout origin. Dataset storage is responsible for authenticating its hash.

    Allocate each reserved percentage by rounding up; divide the remaining development indices
    into folds+1 chronological blocks. The first is a warm-up. No resampling, automatic boundary
    shifts or fallback to another split if data are insufficient. For each pre-holdout
    partition the full embargo must follow the actual label-revision availability,
    not just the origin. Fit transforms on train only.
    """
    if not re.fullmatch(r"[0-9a-f]{64}", dataset_sha256):
        raise ValueError("expected canonical dataset SHA-256")
    if data_mode not in ("FIXTURE", "AUTHENTIC"):
        raise ValueError("unknown dataset mode")
    ordered = tuple(sorted(as_utc(t) for t in itertools.islice(origins, _MAX_ORIGINS + 1)))
    if len(ordered) > _MAX_ORIGINS:
        raise ValueError("eligible-origin count exceeds the snapshot row cap")
    if len(ordered) != len(set(ordered)):
        raise ValueError("duplicate eligible origin: expected one canonical target/grid snapshot")
    count = len(ordered)
    hold = count - (count * policy.holdout_percent + 99) // 100
    cal = hold - (count * policy.calibration_percent + 99) // 100
    if cal < policy.folds + 1:
        raise ValueError("insufficient eligible origins for all chronological blocks")
    window = HORIZON + timedelta(minutes=policy.tolerance_minutes)
    embargo = timedelta(minutes=policy.embargo_minutes)
    known: dict[datetime, datetime] = {}
    for origin in ordered[:hold]:
        stamp = label_available_at.get(origin)
        if stamp is not None:
            instant = as_utc(stamp)
            if instant - origin < window:
                raise ValueError("frozen label revision predates end of its matching window")
            known[origin] = instant

    def partition(start: int, stop: int) -> Partition:
        boundary = ordered[stop]
        kept: list[datetime] = []
        embargoed = unresolved = late = 0
        for origin in ordered[start:stop]:
            if boundary - origin <= embargo:
                embargoed += 1
            elif origin not in known:
                unresolved += 1
            elif boundary - known[origin] <= embargo:
                late += 1
            else:
                kept.append(origin)
        if not kept:
            raise ValueError("empty chronological partition after purging/embargo")
        return Partition(tuple(kept), ordered[start], boundary, embargoed, unresolved, late)

    edges = [cal * i // (policy.folds + 1) for i in range(1, policy.folds + 2)]
    folds = tuple(Fold(partition(0, a), partition(a, b)) for a, b in itertools.pairwise(edges))
    final = ordered[hold:]
    return FrozenSplits(
        dataset_sha256,
        data_mode,
        policy,
        _origins_digest(ordered),
        _sequence_digest(
            (utc_iso(t), utc_iso(known[t]) if t in known else None) for t in ordered[:hold]
        ),
        folds,
        partition(0, cal),
        partition(cal, hold),
        HoldoutSeal(final[0], final[-1], len(final), _origins_digest(final)),
    )
