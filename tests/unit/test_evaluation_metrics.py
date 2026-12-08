"""Synthetic cohort verification; nothing scored here describes an actual market."""

import math
from dataclasses import replace

import pytest
from hypothesis import given
from hypothesis import strategies as st

from deepnull.domain.forecast import Direction as D
from deepnull.domain.forecast import ForecastStatus as S
from deepnull.domain.forecast import Probabilities as P
from deepnull.evaluation.metrics import (
    CLASS_ORDER,
    EvaluationSlot,
    PairedPrediction,
    evaluate,
    paired_session_bootstrap,
)
from deepnull.evaluation.metrics import (
    Eligibility as E,
)
from deepnull.evaluation.metrics import (
    Resolution as R,
)

EXAMPLE_P = P(0.7, 0.2, 0.1)


def row(
    key: str = "fixture/a", actual: D = D.UP, p: P = EXAMPLE_P, status: S = S.RESEARCH_ONLY
) -> EvaluationSlot:
    return EvaluationSlot(key, E.ELIGIBLE, R.RESOLVED, actual, status, p)


def test_known_probability_scores_absence_and_clipping_only_in_log() -> None:
    s = evaluate([row(p=P(0, 0, 1))], epsilon=1e-12)
    assert s.log_loss == pytest.approx(-math.log(1e-12))
    assert s.brier == 2  # unscaled three-class Brier; floor never changes p
    assert s.confusion == ((0, 0, 1), (0, 0, 0), (0, 0, 0))
    up, flat, down = s.class_scores
    assert up.precision is None and up.recall == 0 and up.f1 == 0
    assert flat.precision is flat.recall is flat.f1 is None
    assert down.precision == 0 and down.recall is None and down.f1 == 0
    assert s.reliability[-1].count == 1 and s.ece == 1
    assert s.macro_f1 == s.balanced_accuracy == 0
    uniform = evaluate([row(p=P(1 / 3, 1 / 3, 1 / 3))])
    assert uniform.log_loss == pytest.approx(math.log(3))
    assert uniform.brier == pytest.approx(2 / 3)
    assert uniform.probability_scored == 1 and uniform.hard_scored == 0
    assert uniform.ties_scored_by_class == (1, 0, 0)
    assert uniform.macro_f1 is uniform.balanced_accuracy is uniform.ece is None
    assert uniform.policy.coverage == 0 and uniform.policy.accuracy is None
    perfect = evaluate([row(p=P(1, 0, 0))])
    assert perfect.log_loss == perfect.brier == perfect.ece == 0
    assert perfect.macro_f1 == perfect.balanced_accuracy == 1


def test_distinct_coverage_and_accuracy_denominators() -> None:
    slots = [
        row("correct", D.FLAT, P(0.1, 0.8, 0.1), S.SIGNAL),
        row("incorrect", D.DOWN, P(0.2, 0.7, 0.1), S.SIGNAL),
        row("no-signal-valid", D.DOWN, P(0.2, 0.1, 0.7), S.NO_SIGNAL),
        row("tie", D.FLAT, P(0.4, 0.4, 0.2), S.NO_SIGNAL),
        EvaluationSlot(
            "pending-signal", E.ELIGIBLE, R.PENDING, status=S.SIGNAL, probabilities=P(1, 0, 0)
        ),
        EvaluationSlot("unresolved", E.ELIGIBLE, R.UNRESOLVED, status=S.NO_SIGNAL),
        EvaluationSlot("missing", E.ELIGIBLE, R.RESOLVED, D.UP),
        EvaluationSlot("closed", E.CLOSED, R.NOT_APPLICABLE, status=S.NO_SIGNAL),
        EvaluationSlot("unknown-session", E.OTHER_INELIGIBLE, R.NOT_APPLICABLE),
    ]
    scored = evaluate(slots, confidence_thresholds=(0, 0.7, 0.8, 1))
    assert (scored.all_slots, scored.closed, scored.other_ineligible, scored.eligible) == (
        9,
        1,
        1,
        7,
    )
    assert (
        scored.issued_eligible,
        scored.no_signal_eligible,
        scored.valid_prediction_eligible,
        scored.missing_prediction_eligible,
    ) == (6, 3, 5, 2)
    assert (scored.resolved_eligible, scored.pending_eligible, scored.unresolved_eligible) == (
        5,
        1,
        1,
    )
    assert (scored.probability_scored, scored.hard_scored) == (4, 3)
    assert scored.actual_scored_counts == (0, 2, 2) and scored.ties_scored_by_class == (0, 1, 0)
    assert scored.confusion == ((0, 0, 0), (0, 1, 0), (0, 1, 1))
    assert scored.policy.coverage == pytest.approx(
        3 / 7
    ) and scored.policy.all_slot_coverage == pytest.approx(3 / 9)
    assert (
        scored.policy.resolved_selected,
        scored.policy.correct,
        scored.policy.risk,
        scored.policy.accuracy,
    ) == (2, 1, 0.5, 0.5)
    assert [pt.selected for pt in scored.threshold_sensitivity] == [4, 4, 2, 1]
    assert scored.threshold_sensitivity[-1].risk is None  # only pending at 1.0


def test_ece_half_open_bins_empty_bins_and_overall_weighted_absolute_error() -> None:
    below = math.nextafter(0.6, 0.0)
    report = evaluate(
        [
            row("below", D.UP, P(below, 1 - below, 0)),
            row("at", D.FLAT, P(0.6, 0.4, 0)),
            row("one", D.DOWN, P(0, 0, 1)),
        ]
    )
    assert [b.count for b in report.reliability] == [0, 0, 0, 0, 0, 1, 1, 0, 0, 1]
    assert report.reliability[0].mean_confidence is report.reliability[0].accuracy is None
    assert report.reliability[5].mean_confidence == below and report.reliability[5].accuracy == 1
    assert report.reliability[6].mean_confidence == 0.6 and report.reliability[6].accuracy == 0
    assert report.ece == pytest.approx((1 - below + 0.6) / 3)
    grouped = evaluate([row("u"), row("f", D.FLAT)], n_bins=1)
    assert grouped.ece == pytest.approx(0.2)


def test_no_observations_distinct_from_only_unresolved() -> None:
    empty = evaluate([])
    unresolved = evaluate(
        [
            EvaluationSlot(
                "absent",
                E.ELIGIBLE,
                R.UNRESOLVED,
                status=S.RESEARCH_ONLY,
                probabilities=P(0.3, 0.4, 0.3),
            )
        ]
    )
    for x in [empty, unresolved]:
        assert x.log_loss is x.brier is x.ece is x.policy.accuracy is x.policy.risk is None
        assert all(c.precision is c.recall is c.f1 is None for c in x.class_scores)
        assert x.probability_scored == x.hard_scored == 0
    assert empty.eligible == 0 and empty.policy.coverage is empty.policy.all_slot_coverage is None
    assert (
        unresolved.eligible == unresolved.unresolved_eligible == 1
        and unresolved.policy.coverage == 0
    )


@pytest.mark.parametrize(
    "bad",
    [
        {"actual": "NO_SIGNAL"},
        {"actual": "UP"},
        {"eligibility": "ELIGIBLE"},
        {"resolution": "RESOLVED"},
        {"resolution": R.PENDING},
        {"resolution": R.NOT_APPLICABLE, "actual": None},
        {"actual": None},
        {"status": "SIGNAL"},
        {"status": None},
        {"probabilities": (0.7, 0.2, 0.1)},
        {"origin_id": " "},
        {"eligibility": E.CLOSED},
        {"eligibility": E.CLOSED, "resolution": R.NOT_APPLICABLE, "actual": None},
        {"status": S.SIGNAL, "probabilities": P(0.4, 0.2, 0.4)},
        {"status": S.SIGNAL, "probabilities": None},
    ],
)
def test_refuses_contradictory_slot_state(bad: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        replace(row(), **bad)


@pytest.mark.parametrize(
    "vector",
    [
        (2, -1, 0),
        (0.5, 0.4, 0.2),
        (True, 0, 0),
        (math.nan, 0.5, 0.5),
        (math.inf, 0, 0),
        (-math.inf, 0, 0),
    ],
)
def test_rejects_bad_probability_vectors(vector: tuple[float, float, float]) -> None:
    with pytest.raises(ValueError):
        row(p=P(*vector))


@pytest.mark.parametrize(
    "bad",
    [
        {"n_bins": 0},
        {"n_bins": 101},
        {"n_bins": True},
        {"epsilon": 0},
        {"epsilon": 1},
        {"epsilon": math.nan},
        {"confidence_thresholds": [0.7, 0.6]},
        {"confidence_thresholds": [0.5, 0.5]},
        {"confidence_thresholds": [True]},
        {"confidence_thresholds": [math.inf]},
        {"confidence_thresholds": [0] * 102},
    ],
)
def test_refuses_ill_defined_metrics(bad: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        evaluate([], **bad)


def test_repeated_origin_is_not_double_counted() -> None:
    with pytest.raises(ValueError, match="unique"):
        evaluate([row(), row()])


def test_sklearn_crosscheck_when_optional_ml_profile_installed() -> None:
    sk = pytest.importorskip("sklearn.metrics")
    vectors = [
        P(0.8, 0.1, 0.1),
        P(0.1, 0.7, 0.2),
        P(0.2, 0.2, 0.6),
        P(0.5, 0.4, 0.1),
        P(0.7, 0.2, 0.1),
    ]
    y = [0, 1, 2, 1, 2]
    x = [p.values() for p in vectors]
    pred = [max(range(3), key=v.__getitem__) for v in x]
    s = evaluate(
        [row(str(i), CLASS_ORDER[k], p) for i, (k, p) in enumerate(zip(y, vectors, strict=True))]
    )
    assert s.log_loss == pytest.approx(sk.log_loss(y, x, labels=[0, 1, 2]))
    # Sum per-class binary Brier, independently of sklearn multiclass version.
    assert s.brier == pytest.approx(
        sum(sk.brier_score_loss([int(k == j) for k in y], [v[j] for v in x]) for j in range(3))
    )
    assert s.confusion == tuple(
        tuple(r) for r in sk.confusion_matrix(y, pred, labels=[0, 1, 2]).tolist()
    )
    assert s.balanced_accuracy == pytest.approx(sk.balanced_accuracy_score(y, pred))
    assert s.macro_f1 == pytest.approx(sk.f1_score(y, pred, average="macro"))
    for j, c in enumerate(s.class_scores):
        assert c.precision == pytest.approx(sk.precision_score(y, pred, average=None)[j])
        assert c.recall == pytest.approx(sk.recall_score(y, pred, average=None)[j])


def pair(key: str, session: str, win: bool) -> PairedPrediction:
    a, b = P(0.8, 0.1, 0.1), P(0.2, 0.4, 0.4)
    return PairedPrediction(key, session, D.UP, a if win else b, b if win else a)


def test_paired_session_bootstrap_weighting_seed_and_percentile() -> None:
    # Three gains in A, one loss in B; drawing two sessions yields AA, AB/BA or BB.
    pairs = [
        pair("1", "A", True),
        pair("2", "A", True),
        pair("3", "A", True),
        pair("4", "B", False),
    ]
    s = paired_session_bootstrap(pairs, seed=13, replicates=256)
    assert s == paired_session_bootstrap(reversed(pairs), seed=13, replicates=256)
    assert (s.n_origins, s.n_sessions, s.replicates_used, s.seed) == (4, 2, 256, 13)
    assert s.mean_log_loss_gain == pytest.approx(math.log(4) / 2)
    assert s.control_loss is not None and s.candidate_loss is not None
    assert s.relative_skill == pytest.approx(1 - s.candidate_loss / s.control_loss)
    assert s.lower == pytest.approx(-math.log(4)) and s.upper == pytest.approx(math.log(4))
    assert paired_session_bootstrap(pairs[:3], seed=0).lower is None
    empty = paired_session_bootstrap([], seed=8)
    assert (
        empty.mean_log_loss_gain is empty.relative_skill is empty.upper is None
        and empty.replicates_used == 0
    )
    perfect = paired_session_bootstrap(
        [PairedPrediction("1", "a", D.UP, P(1, 0, 0), P(1, 0, 0))], seed=0
    )
    assert perfect.mean_log_loss_gain == 0 and perfect.relative_skill is None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"seed": True},
        {"seed": 0, "replicates": 1},
        {"seed": 0, "replicates": 10001},
        {"seed": 0, "confidence_level": 1},
        {"seed": 0, "confidence_level": math.nan},
    ],
)
def test_bootstrap_refuses_invalid_configuration(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        paired_session_bootstrap([], **kwargs)


def test_bootstrap_refuses_incomplete_or_duplicate_pairs() -> None:
    p = pair("a", "s", True)
    with pytest.raises(ValueError):
        replace(p, actual="NO_SIGNAL")
    with pytest.raises(ValueError):
        replace(p, session_id="")
    with pytest.raises(ValueError):
        replace(p, control=None)
    with pytest.raises(ValueError, match="unique"):
        paired_session_bootstrap([p, replace(p, session_id="t")], seed=0)


@given(
    st.lists(
        st.tuples(st.integers(1, 100), st.integers(1, 100), st.integers(1, 100), st.integers(0, 2)),
        min_size=1,
        max_size=30,
    )
)
def test_fixture_metric_bounds_and_conservation(counts: list[tuple[int, int, int, int]]) -> None:
    slots = []
    for i, (a, b, c, k) in enumerate(counts):
        total = a + b + c
        slots.append(row(f"fixture/{i}", CLASS_ORDER[k], P(a / total, b / total, c / total)))
    s = evaluate(slots, confidence_thresholds=(0, 0.5, 1))
    assert s == evaluate(reversed(slots), confidence_thresholds=(0, 0.5, 1))
    assert (
        s.probability_scored
        == sum(s.actual_scored_counts)
        == s.hard_scored + sum(s.ties_scored_by_class)
        == len(slots)
    )
    assert s.hard_scored == sum(b.count for b in s.reliability) == sum(sum(v) for v in s.confusion)
    assert s.brier is not None and 0 <= s.brier <= 2
    assert s.log_loss is not None and s.log_loss >= 0
    assert s.ece is None or 0 <= s.ece <= 1
    assert (
        s.threshold_sensitivity[0].selected
        >= s.threshold_sensitivity[1].selected
        >= s.threshold_sensitivity[2].selected
    )
