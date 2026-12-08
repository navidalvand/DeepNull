"""Paired offline log-loss evaluation and whole-session bootstrap.

Callers must freeze the eligible resolved cohort and session assignments before
model comparison. This module does not certify source provenance or admission.
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from random import Random

from deepnull.evaluation.metrics import EPSILON, ScoredOrigin


@dataclass(frozen=True, slots=True)
class OriginScore:
    as_of: datetime
    block_id: str
    score: ScoredOrigin

    def __post_init__(self) -> None:
        if self.as_of.utcoffset() is None:
            raise ValueError("aware origin required")
        if not self.block_id.strip():
            raise ValueError("explicit preassigned session block required")
        object.__setattr__(self, "as_of", self.as_of.astimezone(UTC))


@dataclass(frozen=True, slots=True)
class PairedOrigin:
    candidate: OriginScore
    control: OriginScore

    def __post_init__(self) -> None:
        a, b = self.candidate, self.control
        if (a.as_of, a.block_id, a.score.actual) != (b.as_of, b.block_id, b.score.actual):
            raise ValueError("origin, session and actual label must agree")

    @property
    def improvement(self) -> float:
        """Positive means candidate has lower loss than control."""
        a, b = self.candidate.score, self.control.score
        return math.log(max(EPSILON, a.probabilities[a.actual])) - math.log(
            max(EPSILON, b.probabilities[b.actual])
        )


def pair_cohort(
    candidate: Sequence[OriginScore], control: Sequence[OriginScore]
) -> tuple[PairedOrigin, ...]:
    """Require exact common origins, with no silent dropping or deduplication."""
    if not candidate or len(candidate) != len(control):
        raise ValueError("nonempty identical cohorts required")
    a = sorted(candidate, key=lambda row: row.as_of)
    b = sorted(control, key=lambda row: row.as_of)
    if any(x.as_of == y.as_of for x, y in pairwise(a)) or any(
        x.as_of == y.as_of for x, y in pairwise(b)
    ):
        raise ValueError("duplicate origins")
    return tuple(PairedOrigin(x, y) for x, y in zip(a, b, strict=True))


def _validate_order(rows: Sequence[PairedOrigin]) -> None:
    if any(a.candidate.as_of >= b.candidate.as_of for a, b in pairwise(rows)):
        raise ValueError("paired origins must be unique and chronological")


def nonoverlapping(
    rows: Sequence[PairedOrigin], *, tolerance: timedelta = timedelta(minutes=5)
) -> tuple[PairedOrigin, ...]:
    """Greedy earliest-origin selection, independent of labels and predictions.

    Conservatively space cutoffs strictly beyond 60m + target matching
    tolerance. Actual base quote ages are not known to this helper; callers
    must further guard overlap of real base/target quote intervals if needed.
    """
    if not timedelta(0) <= tolerance <= timedelta(minutes=5):
        raise ValueError("invalid target tolerance")
    _validate_order(rows)
    result: list[PairedOrigin] = []
    spacing = timedelta(hours=1) + tolerance
    for row in rows:
        if not result or row.candidate.as_of - result[-1].candidate.as_of > spacing:
            result.append(row)
    return tuple(result)


@dataclass(frozen=True, slots=True)
class PairedInterval:
    origins: int
    blocks: int
    improvement: float
    lower: float | None
    upper: float | None
    confidence: float
    replicates: int
    seed: int
    minimum_blocks: int


def _quantile(values: Sequence[float], q: float) -> float:
    index = (len(values) - 1) * q
    lo = math.floor(index)
    hi = math.ceil(index)
    return values[lo] + (values[hi] - values[lo]) * (index - lo)


def block_bootstrap(
    rows: Sequence[PairedOrigin],
    *,
    seed: int,
    replicates: int = 2000,
    confidence: float = 0.95,
    minimum_blocks: int = 10,
) -> PairedInterval:
    """Percentile interval resampling entire contiguous session/day blocks.

    Each draw samples B blocks with replacement and divides the total paired
    loss difference by the sampled origin count, not the block count. The
    minimum block count is a configurable screening floor, not a significance
    guarantee. Dependence across blocks may invalidate the interval.
    """
    if not rows:
        raise ValueError("nonempty paired cohort required")
    if type(seed) is not int or type(replicates) is not int or not 100 <= replicates <= 10000:
        raise ValueError("integer seed and 100–10000 replicates required")
    if not math.isfinite(confidence) or not 0 < confidence < 1:
        raise ValueError("confidence must be between zero and one")
    if type(minimum_blocks) is not int or minimum_blocks < 2:
        raise ValueError("at least two blocks required for uncertainty estimation")
    _validate_order(rows)
    groups: dict[str, list[float]] = {}
    previous: str | None = None
    for row in rows:
        key = row.candidate.block_id
        if key in groups and key != previous:
            raise ValueError("noncontiguous block assignment")
        groups.setdefault(key, []).append(row.improvement)
        previous = key
    stats = tuple((math.fsum(values), len(values)) for values in groups.values())
    n = len(rows)
    improvement = math.fsum(total for total, _ in stats) / n
    lower = upper = None
    actual_replicates = 0
    if len(stats) >= minimum_blocks:
        rng = Random(seed)
        draws: list[float] = []
        for _ in range(replicates):
            selected = rng.choices(stats, k=len(stats))
            draws.append(math.fsum(total for total, _ in selected) / sum(k for _, k in selected))
        draws.sort()
        alpha = (1 - confidence) / 2
        lower, upper = _quantile(draws, alpha), _quantile(draws, 1 - alpha)
        actual_replicates = replicates
    return PairedInterval(
        origins=n,
        blocks=len(stats),
        improvement=improvement,
        lower=lower,
        upper=upper,
        confidence=confidence,
        replicates=actual_replicates,
        seed=seed,
        minimum_blocks=minimum_blocks,
    )
