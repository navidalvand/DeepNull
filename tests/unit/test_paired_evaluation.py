import math
from datetime import UTC, datetime, timedelta, timezone

import pytest

from deepnull.evaluation.metrics import ScoredOrigin
from deepnull.evaluation.paired import (
    OriginScore,
    PairedOrigin,
    block_bootstrap,
    nonoverlapping,
    pair_cohort,
)

START = datetime(2026, 1, 1, tzinfo=UTC)


def origin(minute: int, block: str, p: float) -> OriginScore:
    return OriginScore(START + timedelta(minutes=minute), block, ScoredOrigin(0, (p, 1 - p, 0)))


def paired(minute: int, block: str, a: float = 0.8, b: float = 0.4) -> PairedOrigin:
    return PairedOrigin(origin(minute, block, a), origin(minute, block, b))


def test_exact_matching_order_and_timezone() -> None:
    a = [origin(90, "A", 0.8), origin(0, "A", 0.7)]
    local = timezone(timedelta(hours=3, minutes=30))
    b = [
        OriginScore(START.astimezone(local), "A", ScoredOrigin(0, (0.4, 0.6, 0))),
        origin(90, "A", 0.5),
    ]
    result = pair_cohort(a, b)
    assert tuple(row.candidate.as_of for row in result) == (START, START + timedelta(minutes=90))
    assert result[0].improvement == pytest.approx(math.log(0.7 / 0.4))


def test_reject_empty_mismatched_and_duplicate_cohorts() -> None:
    a = origin(0, "A", 0.8)
    b = origin(1, "A", 0.4)
    for left, right in [([], []), ([a], []), ([a], [b]), ([a, a], [a, b]), ([a, b], [a, a])]:
        with pytest.raises(ValueError):
            pair_cohort(left, right)
    with pytest.raises(ValueError):
        PairedOrigin(a, origin(0, "B", 0.8))
    with pytest.raises(ValueError):
        PairedOrigin(a, OriginScore(START, "A", ScoredOrigin(1, (0.5, 0.5, 0))))


def test_reject_invalid_origin() -> None:
    with pytest.raises(ValueError):
        OriginScore(START.replace(tzinfo=None), "A", ScoredOrigin(0, (1, 0, 0)))
    with pytest.raises(ValueError):
        origin(0, " ", 0.8)


def test_nonoverlap_includes_tolerance_and_ignores_predictions() -> None:
    rows = tuple(paired(i, "A") for i in (0, 60, 65, 66, 131, 132))
    result = nonoverlapping(rows)
    assert result == (rows[0], rows[3], rows[5])
    assert nonoverlapping(rows, tolerance=timedelta(0)) == (rows[0], rows[2], rows[4])
    assert nonoverlapping([]) == ()
    changed = tuple(paired(i, "A", 0.1, 0.9) for i in (0, 60, 65, 66, 131, 132))
    expected = [r.candidate.as_of for r in result]
    assert [r.candidate.as_of for r in nonoverlapping(changed)] == expected
    with pytest.raises(ValueError):
        nonoverlapping(rows, tolerance=timedelta(minutes=6))
    with pytest.raises(ValueError):
        nonoverlapping(tuple(reversed(rows)))


def test_constant_improvement_exact_interval() -> None:
    rows = [paired(90 * i, str(i)) for i in range(12)]
    result = block_bootstrap(rows, seed=5, replicates=100)
    assert result.origins == result.blocks == 12
    assert result.replicates == 100
    assert result.improvement == pytest.approx(math.log(2))
    assert result.lower == pytest.approx(math.log(2))
    assert result.upper == pytest.approx(math.log(2))


def test_origin_weighted_not_block_weighted_and_deterministic() -> None:
    rows = [paired(0, "A"), paired(30, "A"), paired(60, "A"), paired(100, "B", 0.4, 0.8)]
    result = block_bootstrap(rows, seed=15, replicates=200, minimum_blocks=2)
    assert result.improvement == pytest.approx(math.log(2) / 2)
    assert result.lower == pytest.approx(-math.log(2))
    assert result.upper == pytest.approx(math.log(2))
    assert result == block_bootstrap(rows, seed=15, replicates=200, minimum_blocks=2)


def test_insufficient_blocks_suppresses_interval() -> None:
    result = block_bootstrap([paired(0, "A"), paired(90, "B")], seed=2)
    assert result.lower is None and result.upper is None
    assert result.replicates == 0
    assert result.improvement > 0


def test_invalid_bootstrap_settings_and_noncontiguous_blocks() -> None:
    rows = [paired(0, "A"), paired(90, "B"), paired(180, "A")]
    with pytest.raises(ValueError, match="noncontiguous"):
        block_bootstrap(rows, seed=2)
    with pytest.raises(ValueError):
        block_bootstrap([], seed=2)
    with pytest.raises(ValueError):
        block_bootstrap(rows, seed=2, replicates=99)
    with pytest.raises(ValueError):
        block_bootstrap(rows, seed=2, confidence=math.nan)
    with pytest.raises(ValueError):
        block_bootstrap(rows, seed=2, minimum_blocks=1)
    with pytest.raises(ValueError):
        block_bootstrap(list(reversed(rows)), seed=2)
