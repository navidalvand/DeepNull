"""Offline scorecard for one frozen cohort, one model, and one data mode (V3 §7.3).

Callers supply *every scheduled slot*, not only successful predictions. Named
probabilities use UP, FLAT, DOWN order. Log loss alone floors true-class mass
at epsilon. Nothing is renormalized; no absent metric is replaced with zero.
No result here can authorize a signal or model promotion.
"""

import math
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from random import Random

from deepnull.domain.forecast import Direction, ForecastStatus, Probabilities

CLASS_ORDER = (Direction.UP, Direction.FLAT, Direction.DOWN)
LOG_LOSS_EPSILON = 1e-15


class Eligibility(StrEnum):
    ELIGIBLE = "ELIGIBLE"
    CLOSED = "CLOSED"
    OTHER_INELIGIBLE = "OTHER_INELIGIBLE"


class Resolution(StrEnum):
    RESOLVED = "RESOLVED"
    UNRESOLVED = "UNRESOLVED"  # resolution attempted; no valid label
    PENDING = "PENDING"  # not yet resolved; not a fourth class
    NOT_APPLICABLE = "NOT_APPLICABLE"  # ineligible origin


def _key(value: str) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise ValueError("nonempty bounded cohort identifier required")


def _unit(value: float) -> None:
    if type(value) not in (int, float) or not 0 <= value <= 1:
        raise ValueError("finite numeric value in [0,1] required")


def _epsilon(value: float) -> None:
    _unit(value)
    if not 0 < value < 1:
        raise ValueError("metric epsilon must be strictly between zero and one")


@dataclass(frozen=True, slots=True)
class EvaluationSlot:
    origin_id: str
    eligibility: Eligibility
    resolution: Resolution
    actual: Direction | None = None
    status: ForecastStatus | None = None  # None = no forecast row, not NO_SIGNAL
    probabilities: Probabilities | None = None

    def __post_init__(self) -> None:
        _key(self.origin_id)
        if not isinstance(self.eligibility, Eligibility) or not isinstance(
            self.resolution, Resolution
        ):
            raise ValueError("explicit eligibility and resolution required")
        if self.actual is not None and not isinstance(self.actual, Direction):
            raise ValueError("unknown observed class")
        if self.status is not None and not isinstance(self.status, ForecastStatus):
            raise ValueError("unknown forecast status")
        if self.probabilities is not None and not isinstance(self.probabilities, Probabilities):
            raise ValueError("use validated named probabilities")
        if (self.resolution is Resolution.RESOLVED) != (self.actual is not None):
            raise ValueError("only a resolved outcome has an observed class")
        if (self.eligibility is Eligibility.ELIGIBLE) == (
            self.resolution is Resolution.NOT_APPLICABLE
        ):
            raise ValueError("ineligible origins must be marked not applicable")
        if self.probabilities is not None and (
            self.eligibility is not Eligibility.ELIGIBLE or self.status is None
        ):
            raise ValueError("probabilities require an issued forecast on an eligible origin")
        if self.status is ForecastStatus.SIGNAL and (
            self.probabilities is None or self.probabilities.unique_argmax is None
        ):
            raise ValueError("an accepted signal requires a validated unique direction")


@dataclass(frozen=True, slots=True)
class ClassScore:
    direction: Direction
    support: int  # on the explicit hard-decision cohort; actual labels, not predicted
    predicted: int
    precision: float | None
    recall: float | None
    f1: float | None


@dataclass(frozen=True, slots=True)
class ReliabilityBin:
    lower: float
    upper: float
    count: int
    mean_confidence: float | None
    accuracy: float | None


@dataclass(frozen=True, slots=True)
class SelectivePoint:
    """Coverage is origin-based; accuracy/risk use only resolved selected origins."""

    minimum_confidence: float | None  # None = recorded SIGNAL status, not a threshold sweep
    selected: int
    eligible: int
    all_slots: int
    resolved_selected: int
    correct: int

    @property
    def coverage(self) -> float | None:
        return _ratio(self.selected, self.eligible)

    @property
    def all_slot_coverage(self) -> float | None:
        return _ratio(self.selected, self.all_slots)

    @property
    def accuracy(self) -> float | None:
        return _ratio(self.correct, self.resolved_selected)

    @property
    def risk(self) -> float | None:
        return _ratio(self.resolved_selected - self.correct, self.resolved_selected)


@dataclass(frozen=True, slots=True)
class Scorecard:
    all_slots: int
    closed: int
    other_ineligible: int
    eligible: int
    issued_eligible: int  # includes NO_SIGNAL; excludes missed slots
    no_signal_eligible: int
    resolved_eligible: int
    pending_eligible: int
    unresolved_eligible: int
    missing_prediction_eligible: int  # no valid p, including when a forecast row exists
    valid_prediction_eligible: int
    probability_scored: int  # all valid p with observed label; includes ties
    actual_scored_counts: tuple[int, ...]  # class order, including ties
    ties_scored_by_class: tuple[int, ...]
    hard_scored: int  # valid resolved unique argmax only; confusion, reliability and macro metrics
    log_loss_epsilon: float
    log_loss: float | None
    brier: float | None
    class_scores: tuple[ClassScore, ...]
    confusion: tuple[tuple[int, ...], ...]  # row=actual, col=unique argmax, both CLASS_ORDER
    macro_f1: float | None
    balanced_accuracy: float | None
    ece: float | None
    reliability: tuple[ReliabilityBin, ...]
    policy: SelectivePoint
    threshold_sensitivity: tuple[SelectivePoint, ...]  # hypothetical; never recorded signals


def _ratio(numerator: float, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def _mean_defined(values: Iterable[float | None]) -> float | None:
    present = [v for v in values if v is not None]
    return _ratio(math.fsum(present), len(present))


def _loss(p: Probabilities, actual: int, epsilon: float) -> float:
    return -math.log(max(epsilon, p.values()[actual]))


def evaluate(
    slots: Iterable[EvaluationSlot],
    *,
    n_bins: int = 10,
    confidence_thresholds: Sequence[float] = (),
    epsilon: float = LOG_LOSS_EPSILON,
) -> Scorecard:
    """Evaluate unique scheduled origins. Undefined values are None, never NaN.

    Macro recall averages classes with true support. Macro F1 averages classes
    with nonzero (true support + predicted support); a missed present class has
    F1=0, whereas a class absent from both sides has no estimable F1. Ties
    retain proper probability scores but never supply a direction, accuracy,
    or top-label ECE observation. ECE bins [lo, hi) include 1 in the final bin.
    Caller-provided thresholds are predeclared *research* points; they ignore
    recorded policy status and must not be interpreted as accepted signals.
    """
    _epsilon(epsilon)
    if type(n_bins) is not int or not 1 <= n_bins <= 100:
        raise ValueError("n_bins must be an integer between 1 and 100")
    if len(confidence_thresholds) > 101:
        raise ValueError("at most 101 predeclared thresholds")
    for threshold in confidence_thresholds:
        _unit(threshold)
    if tuple(confidence_thresholds) != tuple(sorted(set(confidence_thresholds))):
        raise ValueError("thresholds must be unique and increasing")
    confusion = [[0] * 3 for _ in CLASS_ORDER]
    actual_counts, tie_counts = [0] * 3, [0] * 3
    bin_edges = tuple(k / n_bins for k in range(1, n_bins))
    bin_members: list[list[float]] = [[] for _ in range(n_bins)]
    bin_n, bin_correct = [0] * n_bins, [0] * n_bins
    losses: list[float] = []
    briers: list[float] = []
    closed = other = eligible = issued = abstained = resolved = pending = unresolved = valid = 0
    selected = [[0, 0, 0] for _ in range(1 + len(confidence_thresholds))]
    seen: set[str] = set()
    for row in slots:
        if not isinstance(row, EvaluationSlot) or row.origin_id in seen:
            raise ValueError("each origin must be a unique EvaluationSlot")
        seen.add(row.origin_id)
        if row.eligibility is not Eligibility.ELIGIBLE:
            closed += int(row.eligibility is Eligibility.CLOSED)
            other += int(row.eligibility is Eligibility.OTHER_INELIGIBLE)
            continue
        eligible += 1
        issued += int(row.status is not None)
        abstained += int(row.status is ForecastStatus.NO_SIGNAL)
        resolved += int(row.resolution is Resolution.RESOLVED)
        pending += int(row.resolution is Resolution.PENDING)
        unresolved += int(row.resolution is Resolution.UNRESOLVED)
        p = row.probabilities
        if p is None:
            continue
        valid += 1
        top = p.unique_argmax
        if top is not None:
            choices = (
                row.status is ForecastStatus.SIGNAL,
                *(p.confidence >= t for t in confidence_thresholds),
            )
            for choice, counts in zip(choices, selected, strict=True):
                if choice:
                    counts[0] += 1
                    counts[1] += int(row.actual is not None)
                    counts[2] += int(row.actual is top)
        if row.actual is None:
            continue
        i = CLASS_ORDER.index(row.actual)
        actual_counts[i] += 1
        losses.append(_loss(p, i, epsilon))
        briers.append(math.fsum((v - int(j == i)) ** 2 for j, v in enumerate(p.values())))
        if top is None:
            tie_counts[i] += 1
            continue
        j = CLASS_ORDER.index(top)
        confusion[i][j] += 1
        # bisect against actual edge floats: floor(conf*n) can round a number
        # immediately below a bin boundary up to that boundary.
        b = bisect_right(bin_edges, p.confidence)
        bin_n[b] += 1
        bin_correct[b] += int(i == j)
        bin_members[b].append(p.confidence)
    class_scores: list[ClassScore] = []
    for k, direction in enumerate(CLASS_ORDER):
        hits, support = confusion[k][k], sum(confusion[k])
        predicted = sum(row_counts[k] for row_counts in confusion)
        class_scores.append(
            ClassScore(
                direction,
                support,
                predicted,
                _ratio(hits, predicted),
                _ratio(hits, support),
                _ratio(2 * hits, support + predicted),
            )
        )
    # fsum keeps replay scores stable when row retrieval order differs.
    bin_conf = [math.fsum(values) for values in bin_members]
    bins = tuple(
        ReliabilityBin(
            k / n_bins, (k + 1) / n_bins, n, _ratio(bin_conf[k], n), _ratio(bin_correct[k], n)
        )
        for k, n in enumerate(bin_n)
    )
    hard = sum(bin_n)
    # Weighted ECE = sum_b |sum(conf)_b - sum(correct)_b| / hard_scored.
    error = _ratio(math.fsum(abs(c - h) for c, h in zip(bin_conf, bin_correct, strict=True)), hard)
    thresholds = (None, *confidence_thresholds)
    points = tuple(
        SelectivePoint(t, s, eligible, len(seen), r, c)
        for t, (s, r, c) in zip(thresholds, selected, strict=True)
    )
    return Scorecard(
        all_slots=len(seen),
        closed=closed,
        other_ineligible=other,
        eligible=eligible,
        issued_eligible=issued,
        no_signal_eligible=abstained,
        resolved_eligible=resolved,
        pending_eligible=pending,
        unresolved_eligible=unresolved,
        missing_prediction_eligible=eligible - valid,
        valid_prediction_eligible=valid,
        probability_scored=len(losses),
        actual_scored_counts=tuple(actual_counts),
        ties_scored_by_class=tuple(tie_counts),
        hard_scored=hard,
        log_loss_epsilon=epsilon,
        log_loss=_ratio(math.fsum(losses), len(losses)),
        brier=_ratio(math.fsum(briers), len(briers)),
        class_scores=tuple(class_scores),
        confusion=tuple(tuple(r) for r in confusion),
        macro_f1=_mean_defined(s.f1 for s in class_scores),
        balanced_accuracy=_mean_defined(s.recall for s in class_scores),
        ece=error,
        reliability=bins,
        policy=points[0],
        threshold_sensitivity=points[1:],
    )


@dataclass(frozen=True, slots=True)
class PairedPrediction:
    """One unique matched, resolved origin from a preregistered comparison."""

    origin_id: str
    session_id: str
    actual: Direction
    candidate: Probabilities
    control: Probabilities

    def __post_init__(self) -> None:
        _key(self.origin_id)
        _key(self.session_id)
        if not isinstance(self.actual, Direction) or not all(
            isinstance(p, Probabilities) for p in (self.candidate, self.control)
        ):
            raise ValueError("paired resolved label and validated candidate/control required")


@dataclass(frozen=True, slots=True)
class PairedBlockResult:
    n_origins: int
    n_sessions: int
    mean_log_loss_gain: float | None  # control minus candidate; positive favors candidate
    candidate_loss: float | None
    control_loss: float | None
    relative_skill: float | None  # 1 - candidate/control; undefined for zero control loss
    lower: float | None
    upper: float | None
    confidence_level: float
    replicates_used: int
    seed: int
    epsilon: float


def _quantile(sorted_values: list[float], q: float) -> float:
    at = (len(sorted_values) - 1) * q
    lo = int(at)
    part = at - lo
    return (1 - part) * sorted_values[lo] + part * sorted_values[math.ceil(at)]


def paired_session_bootstrap(
    pairs: Iterable[PairedPrediction],
    *,
    seed: int,
    replicates: int = 2000,
    confidence_level: float = 0.95,
    epsilon: float = LOG_LOSS_EPSILON,
) -> PairedBlockResult:
    """Paired session-cluster percentile CI for row-weighted mean log-loss gain.

    Sample whole sessions with replacement (same draws for candidate/control),
    retaining every origin in each selected cluster. Inputs must use fixed
    session assignments and identical eligible origin/label definitions across
    candidates. The estimator targets performance per origin, not per session.
    No CI for fewer than two sessions; few clusters never certify admission.
    """
    _epsilon(epsilon)
    _unit(confidence_level)
    if not 0 < confidence_level < 1:
        raise ValueError("confidence level must be strictly between zero and one")
    if type(seed) is not int or type(replicates) is not int or not 2 <= replicates <= 10000:
        raise ValueError("integer seed and 2-10000 replicates required")
    seen: set[str] = set()
    groups: defaultdict[str, list[float]] = defaultdict(list)
    candidate_losses: list[float] = []
    control_losses: list[float] = []
    for p in pairs:
        if not isinstance(p, PairedPrediction) or p.origin_id in seen:
            raise ValueError("each origin must be a unique paired observation")
        seen.add(p.origin_id)
        k = CLASS_ORDER.index(p.actual)
        candidate_loss, control_loss = _loss(p.candidate, k, epsilon), _loss(p.control, k, epsilon)
        candidate_losses.append(candidate_loss)
        control_losses.append(control_loss)
        groups[p.session_id].append(control_loss - candidate_loss)
    blocks = [(math.fsum(groups[key]), len(groups[key])) for key in sorted(groups)]
    estimate = _ratio(math.fsum(total for total, _ in blocks), len(seen))
    candidate_mean = _ratio(math.fsum(candidate_losses), len(seen))
    control_mean = _ratio(math.fsum(control_losses), len(seen))
    relative_skill = (
        1 - candidate_mean / control_mean if control_mean and candidate_mean is not None else None
    )
    n = len(blocks)
    if n < 2:
        return PairedBlockResult(
            len(seen),
            n,
            estimate,
            candidate_mean,
            control_mean,
            relative_skill,
            None,
            None,
            confidence_level,
            0,
            seed,
            epsilon,
        )
    rng = Random(seed)
    draws: list[float] = []
    for _ in range(replicates):
        # Whole session draws with paired differences; replicate size may vary.
        sampled = [blocks[rng.randrange(n)] for _ in range(n)]
        draws.append(math.fsum(total for total, _ in sampled) / sum(count for _, count in sampled))
    draws.sort()
    alpha = (1 - confidence_level) / 2
    return PairedBlockResult(
        len(seen),
        n,
        estimate,
        candidate_mean,
        control_mean,
        relative_skill,
        _quantile(draws, alpha),
        _quantile(draws, 1 - alpha),
        confidence_level,
        replicates,
        seed,
        epsilon,
    )
