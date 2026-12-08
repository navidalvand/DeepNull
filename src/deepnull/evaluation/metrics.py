"""Offline three-class scoring; no data admission or publication decisions.

Input columns and labels are fixed UP=0, FLAT=1, DOWN=2. The caller must
supply matched, resolved origins from an eligible frozen evaluation cohort.
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Context, Decimal, localcontext
from typing import Literal

ClassIndex = Literal[0, 1, 2]
Vector = tuple[float, float, float]
CLASS_ORDER = ("UP", "FLAT", "DOWN")
EPSILON = 1e-15


@dataclass(frozen=True, slots=True)
class ScoredOrigin:
    actual: ClassIndex
    probabilities: Vector

    def __post_init__(self) -> None:
        if type(self.actual) is not int or self.actual not in (0, 1, 2):
            raise ValueError("actual must be an eligible three-class label")
        p = self.probabilities
        if (
            not isinstance(p, tuple)
            or len(p) != 3
            or any(
                type(x) not in (int, float) or not math.isfinite(x) or not 0 <= x <= 1 for x in p
            )
        ):
            raise ValueError("three finite probabilities required")
        with localcontext(Context(prec=350)):
            if abs(sum((Decimal(str(x)) for x in p), Decimal(0)) - 1) > Decimal("0.000001"):
                raise ValueError("probability sum outside tolerance")

    @property
    def predicted_index(self) -> int:
        # Deterministic first-column tie break for classification metrics only.
        # A tie remains ineligible for selective signals.
        return self.probabilities.index(max(self.probabilities))


@dataclass(frozen=True, slots=True)
class ReliabilityBin:
    lower: float
    upper: float
    count: int
    confidence: float | None
    accuracy: float | None


@dataclass(frozen=True, slots=True)
class ScoreReport:
    count: int
    class_counts: tuple[int, ...]
    confusion: tuple[tuple[int, ...], ...]
    log_loss: float
    brier: float
    accuracy: float
    balanced_accuracy: float | None
    macro_f1: float | None
    precision: tuple[float | None, ...]
    recall: tuple[float | None, ...]
    ece: float
    reliability: tuple[ReliabilityBin, ...]
    ties: int


def score(rows: Sequence[ScoredOrigin], *, bins: int = 10) -> ScoreReport:
    """Fixed-width top-label ECE; no probability normalization or imputation.

    Confusion rows are actual classes, columns are predicted classes. Macro
    metrics are null if any actual class is absent; undefined precision is
    null, while F1 is zero for a supported class never predicted correctly.
    """
    n = len(rows)
    if n == 0 or type(bins) is not int or not 1 <= bins <= 100:
        raise ValueError("nonempty resolved cohort and 1–100 bins required")
    matrix = [[0] * 3 for _ in range(3)]
    bin_counts = [0] * bins
    bin_correct = [0] * bins
    bin_confidence = [0.0] * bins
    ties = 0
    for row in rows:
        predicted = row.predicted_index
        p = row.probabilities
        conf = max(p)
        with localcontext(Context(prec=350)):
            idx = min(bins - 1, int(Decimal(str(conf)) * bins))
        correct = int(predicted == row.actual)
        matrix[row.actual][predicted] += 1
        bin_counts[idx] += 1
        bin_correct[idx] += correct
        bin_confidence[idx] += conf
        ties += int(p.count(conf) > 1)
    counts = tuple(sum(line) for line in matrix)
    predicted_counts = tuple(sum(line[i] for line in matrix) for i in range(3))
    precision = tuple(
        matrix[i][i] / predicted_counts[i] if predicted_counts[i] else None for i in range(3)
    )
    recall = tuple(matrix[i][i] / counts[i] if counts[i] else None for i in range(3))
    balanced = sum(matrix[i][i] / counts[i] for i in range(3)) / 3 if all(counts) else None
    macro_f1 = (
        sum(2 * matrix[i][i] / (counts[i] + predicted_counts[i]) for i in range(3)) / 3
        if all(counts)
        else None
    )
    reliability = tuple(
        ReliabilityBin(
            i / bins,
            (i + 1) / bins,
            count,
            bin_confidence[i] / count if count else None,
            bin_correct[i] / count if count else None,
        )
        for i, count in enumerate(bin_counts)
    )
    ece = math.fsum(abs(bin_confidence[i] - bin_correct[i]) / n for i in range(bins))
    return ScoreReport(
        count=n,
        class_counts=counts,
        confusion=tuple(tuple(line) for line in matrix),
        log_loss=math.fsum(-math.log(max(EPSILON, row.probabilities[row.actual])) for row in rows)
        / n,
        brier=math.fsum(
            (p - int(i == row.actual)) ** 2 for row in rows for i, p in enumerate(row.probabilities)
        )
        / n,
        accuracy=sum(matrix[i][i] for i in range(3)) / n,
        balanced_accuracy=balanced,
        macro_f1=macro_f1,
        precision=precision,
        recall=recall,
        ece=ece,
        reliability=reliability,
        ties=ties,
    )


@dataclass(frozen=True, slots=True)
class SelectivePoint:
    threshold: float
    eligible: int
    scored: int
    accepted: int
    errors: int
    coverage: float
    risk: float | None


def selective_curve(
    rows: Sequence[ScoredOrigin],
    *,
    eligible_count: int,
    thresholds: Sequence[float],
    min_margin: float = 0.10,
) -> tuple[SelectivePoint, ...]:
    """Offline threshold sweep over resolved scores, not live policy approval.

    Eligible denominator includes origins without scored predictions; missing
    outcomes are not classified as errors. Risk is conditional on accepted
    resolved scores; callers must label this separate from live coverage.
    """
    if type(eligible_count) is not int or eligible_count < max(1, len(rows)):
        raise ValueError("eligible denominator must cover all scored origins")
    if not math.isfinite(min_margin) or not 0 <= min_margin <= 1:
        raise ValueError("margin outside [0,1]")
    points = []
    for threshold in thresholds:
        if not math.isfinite(threshold) or not 0 <= threshold <= 1:
            raise ValueError("threshold outside [0,1]")
        accepted = errors = 0
        for row in rows:
            top, runner_up, _ = sorted(row.probabilities, reverse=True)
            with localcontext(Context(prec=350)):
                margin = Decimal(str(top)) - Decimal(str(runner_up))
            if top < threshold or top == runner_up or margin < Decimal(str(min_margin)):
                continue
            accepted += 1
            errors += int(row.predicted_index != row.actual)
        points.append(
            SelectivePoint(
                threshold,
                eligible_count,
                len(rows),
                accepted,
                errors,
                accepted / eligible_count,
                errors / accepted if accepted else None,
            )
        )
    return tuple(points)
