import math
from typing import cast

import pytest

from deepnull.evaluation.metrics import (
    EPSILON,
    ClassIndex,
    ScoredOrigin,
    Vector,
    score,
    selective_curve,
)


def test_perfect_forecasts() -> None:
    rows = [
        ScoredOrigin(0, (1, 0, 0)),
        ScoredOrigin(1, (0, 1, 0)),
        ScoredOrigin(2, (0, 0, 1)),
    ]
    result = score(rows)
    assert result.count == 3
    assert result.class_counts == (1, 1, 1)
    assert result.confusion == ((1, 0, 0), (0, 1, 0), (0, 0, 1))
    assert result.log_loss == result.brier == result.ece == 0
    assert result.accuracy == result.balanced_accuracy == result.macro_f1 == 1
    assert result.precision == result.recall == (1, 1, 1)
    assert result.reliability[-1].count == 3
    assert result.reliability[0].accuracy is None


def test_hand_computed_scores_and_absent_classes() -> None:
    result = score([ScoredOrigin(0, (0.8, 0.1, 0.1)), ScoredOrigin(1, (0.6, 0.3, 0.1))])
    assert result.log_loss == pytest.approx(-(math.log(0.8) + math.log(0.3)) / 2)
    assert result.brier == pytest.approx((0.06 + 0.86) / 2)
    assert result.accuracy == 0.5
    assert result.balanced_accuracy is None and result.macro_f1 is None
    assert result.precision == (0.5, None, None)
    assert result.recall == (1, 0, None)
    assert result.ece == pytest.approx(0.4)
    assert result.confusion == ((1, 0, 0), (1, 0, 0), (0, 0, 0))


def test_wrong_certainty_clips_metric_only() -> None:
    row = ScoredOrigin(2, (1, 0, 0))
    result = score([row])
    assert result.log_loss == -math.log(EPSILON)
    assert result.brier == 2
    assert result.ece == 1
    assert row.probabilities == (1, 0, 0)


def test_ties_counted_but_excluded_from_selective_scores() -> None:
    rows = [
        ScoredOrigin(0, (0.5, 0.5, 0)),
        ScoredOrigin(1, (0.1, 0.8, 0.1)),
        ScoredOrigin(2, (0.7, 0.1, 0.2)),
    ]
    assert score(rows).ties == 1
    low, high, none = selective_curve(rows, eligible_count=5, thresholds=(0, 0.75, 1), min_margin=0)
    assert (low.accepted, low.errors, low.coverage, low.risk) == (2, 1, 0.4, 0.5)
    assert (high.accepted, high.errors, high.coverage, high.risk) == (1, 0, 0.2, 0)
    assert none.risk is None and none.coverage == 0


def test_margin_and_coverage_denominator() -> None:
    rows = [ScoredOrigin(0, (0.5, 0.45, 0.05))]
    assert selective_curve(rows, eligible_count=10, thresholds=(0.4,))[0].accepted == 0
    assert selective_curve([], eligible_count=5, thresholds=(0.4,))[0].scored == 0
    with pytest.raises(ValueError):
        selective_curve(rows, eligible_count=0, thresholds=(0.4,))


@pytest.mark.parametrize(
    "p",
    [(math.nan, 0, 1), (math.inf, 0, 1), (-0.1, 0.1, 1), (0.4, 0.4, 0.4), (True, 0, 0), (1, 0)],
)
def test_invalid_vectors(p: tuple[float, ...]) -> None:
    with pytest.raises(ValueError):
        ScoredOrigin(0, cast(Vector, p))


@pytest.mark.parametrize("actual", [True, -1, 3, "UP"])
def test_invalid_labels(actual: object) -> None:
    with pytest.raises(ValueError):
        ScoredOrigin(cast(ClassIndex, actual), (1, 0, 0))


def test_empty_and_invalid_settings() -> None:
    with pytest.raises(ValueError):
        score([])
    row = ScoredOrigin(0, (1, 0, 0))
    with pytest.raises(ValueError):
        score([row], bins=0)
    with pytest.raises(ValueError):
        selective_curve([row], eligible_count=1, thresholds=(math.nan,))
    with pytest.raises(ValueError):
        selective_curve([row], eligible_count=1, thresholds=(0.5,), min_margin=-1)


def test_decimal_margin_and_bin_boundaries() -> None:
    row = ScoredOrigin(0, (0.5, 0.4, 0.1))
    assert selective_curve([row], eligible_count=1, thresholds=(0.5,))[0].accepted == 1
    edge = ScoredOrigin(0, (0.58, 0.21, 0.21))
    assert score([edge], bins=50).reliability[29].count == 1
