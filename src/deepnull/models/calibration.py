"""Offline DN-026 multiclass temperature scaling on one frozen calibration block.

This component neither fetches nor sees holdout values, predicts raw logits,
certifies calibration quality, nor changes model/publication state. The upstream
loader is responsible for authenticating the frozen dataset, labels and model
bytes represented by the supplied hashes.
"""

import hashlib
import json
import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import pairwise
from typing import Final

from deepnull.clock import HORIZON, as_utc, utc_iso
from deepnull.domain.forecast import Direction, Probabilities
from deepnull.models.baseline import CLASS_ORDER
from deepnull.training.splits import FrozenSplits

_SCHEMA: Final = "deepnull.temperature-scaling.v2"
_MAX_CALIBRATION_ROWS: Final = 150_000
_MAX_LOGIT: Final = 1_000_000
_MIN_INVERSE_TEMPERATURE: Final = 0.05
_MAX_INVERSE_TEMPERATURE: Final = 20.0
_BISECTION_STEPS: Final = 48
_LABEL_INDEX = {direction: i for i, direction in enumerate(CLASS_ORDER)}


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True, slots=True, kw_only=True)
class Logits:
    """Explicitly named raw model scores in canonical UP, FLAT, DOWN order.

    Pass model logits, not calibrated or raw probabilities. Additive location
    has no effect; the bound keeps centering/multiplication finite and rejects
    corrupted output well outside the scale of supported CPU models.
    """

    up: float
    flat: float
    down: float

    def __post_init__(self) -> None:
        if any(
            type(value) not in (int, float) or not -_MAX_LOGIT <= value <= _MAX_LOGIT
            for value in self.values()
        ):
            raise ValueError("finite numeric logits within [-1000000, 1000000] required")
        object.__setattr__(self, "up", float(self.up))
        object.__setattr__(self, "flat", float(self.flat))
        object.__setattr__(self, "down", float(self.down))

    def values(self) -> tuple[float, float, float]:
        return self.up, self.flat, self.down

    def _center(self) -> tuple[float, float, float]:
        maximum = max(self.values())
        return self.up - maximum, self.flat - maximum, self.down - maximum


@dataclass(frozen=True, slots=True)
class CalibrationRow:
    """One calibration prediction and availability of its exact outcome revision."""

    as_of: datetime
    label_available_at: datetime
    logits: Logits
    actual: Direction

    def __post_init__(self) -> None:
        object.__setattr__(self, "as_of", as_utc(self.as_of))
        object.__setattr__(self, "label_available_at", as_utc(self.label_available_at))
        if not isinstance(self.logits, Logits) or not isinstance(self.actual, Direction):
            raise ValueError("calibration requires named logits and a resolved UP/FLAT/DOWN label")


@dataclass(frozen=True, slots=True)
class TemperatureScaler:
    """Reusable numeric transform, never a release/publication status."""

    inverse_temperature: float

    def __post_init__(self) -> None:
        if type(self.inverse_temperature) not in (int, float) or not (
            _MIN_INVERSE_TEMPERATURE <= self.inverse_temperature <= _MAX_INVERSE_TEMPERATURE
        ):
            raise ValueError("inverse temperature is outside supported finite bounds")
        object.__setattr__(self, "inverse_temperature", float(self.inverse_temperature))

    @property
    def temperature(self) -> float:
        return 1.0 / self.inverse_temperature

    def apply(self, logits: Logits) -> Probabilities:
        if not isinstance(logits, Logits):
            raise ValueError("temperature scaling requires named raw logits")
        a, b, c = (math.exp(score * self.inverse_temperature) for score in logits._center())
        total = math.fsum((a, b, c))  # at least one centered score is zero, so total >= 1
        return Probabilities(a / total, b / total, c / total)


@dataclass(frozen=True, slots=True)
class CalibrationFit:
    """Pinned derivation evidence, not an admission report or a serving bundle."""

    scaler: TemperatureScaler
    dataset_sha256: str
    split_sha256: str
    model_sha256: str
    samples_sha256: str
    data_mode: str
    fit_last: datetime
    calibration_start: datetime
    calibration_first: datetime
    calibration_last: datetime
    latest_label_available_at: datetime
    holdout_start: datetime
    embargo_minutes: int
    rows: int
    class_counts: tuple[int, int, int]
    min_per_class: int
    log_loss_before: float
    log_loss_after: float

    def manifest_bytes(self) -> bytes:
        return _canonical(
            {
                "schema": _SCHEMA,
                "method": "bounded-convex-temperature-scaling",
                "calibration_objective": "unclipped_multiclass_nll_from_logits",
                "class_order": [value.value for value in CLASS_ORDER],
                "dataset_sha256": self.dataset_sha256,
                "split_sha256": self.split_sha256,
                "model_sha256": self.model_sha256,
                "calibration_samples_sha256": self.samples_sha256,
                "data_mode": self.data_mode,
                "fit_last": utc_iso(self.fit_last),
                "calibration_start": utc_iso(self.calibration_start),
                "calibration_first": utc_iso(self.calibration_first),
                "calibration_last": utc_iso(self.calibration_last),
                "latest_label_available_at": utc_iso(self.latest_label_available_at),
                "holdout_start_exclusive": utc_iso(self.holdout_start),
                "embargo_minutes": self.embargo_minutes,
                "label_availability_rule": "strictly-before-holdout-start-minus-embargo",
                "rows": self.rows,
                "class_counts": self.class_counts,
                "min_per_class": self.min_per_class,
                "inverse_temperature_bounds": [_MIN_INVERSE_TEMPERATURE, _MAX_INVERSE_TEMPERATURE],
                "max_abs_logit": _MAX_LOGIT,
                "bisection_steps": _BISECTION_STEPS,
                "inverse_temperature": self.scaler.inverse_temperature,
                "temperature": self.scaler.temperature,
                "at_search_bound": self.scaler.inverse_temperature
                in (_MIN_INVERSE_TEMPERATURE, _MAX_INVERSE_TEMPERATURE),
                "calibration_log_loss_before": self.log_loss_before,
                "calibration_log_loss_after": self.log_loss_after,
            }
        )

    @property
    def sha256(self) -> str:
        return _sha256(self.manifest_bytes())


type _CenteredExample = tuple[tuple[float, float, float], int]


def _nll(example: _CenteredExample, beta: float) -> float:
    z, target = example
    # With a maximum centered at exactly zero: logsumexp = log1p(sum of
    # exp(other logits)). Avoid both clipping and cancellation at high confidence.
    maximum = z.index(0.0)
    normalizer = math.log1p(math.fsum(math.exp(v * beta) for i, v in enumerate(z) if i != maximum))
    return normalizer - beta * z[target]


def _gradient(examples: list[_CenteredExample], beta: float) -> float:
    def contribution(example: _CenteredExample) -> float:
        z, target = example
        a, b, c = (math.exp(value * beta) for value in z)
        # Compute E[z - z_true] directly for better accuracy near separation.
        t = z[target]
        return math.fsum((a * (z[0] - t), b * (z[1] - t), c * (z[2] - t))) / (a + b + c)

    return math.fsum(contribution(example) for example in examples)


def _fit_inverse_temperature(examples: list[_CenteredExample]) -> float:
    # NLL is convex in positive beta = 1/T; d(NLL)/d(beta) is nondecreasing.
    lo, hi = _MIN_INVERSE_TEMPERATURE, _MAX_INVERSE_TEMPERATURE
    if _gradient(examples, lo) >= 0:
        return lo
    if _gradient(examples, hi) <= 0:
        return hi
    for _ in range(_BISECTION_STEPS):
        middle = (lo + hi) / 2
        if _gradient(examples, middle) < 0:
            lo = middle
        else:
            hi = middle
    return (lo + hi) / 2


def fit_temperature(
    rows: tuple[CalibrationRow, ...],
    *,
    splits: FrozenSplits,
    model_sha256: str,
    min_per_class: int = 20,
) -> CalibrationFit:
    """Minimize unweighted multiclass log loss only on exact calibration membership.

    Require an immutable batch from an already pinned model, in frozen UTC order.
    Every retained origin must be present; no choosing a subset based on labels
    or failure to predict. The final fit and calibration periods are distinct,
    both embargoed from their next partition, and all exact calibration outcome
    revisions must mature and leave a full embargo before the holdout begins.
    Holdout *calendar metadata* is accepted solely to enforce separation.

    `min_per_class` is a preregistered support floor, not a significance/admission
    rule. The default 20 is a defensible research guard, not a V3 fixed threshold.
    A failure raises instead of silently turning uncalibrated outputs into signals.
    """
    if not isinstance(splits, FrozenSplits) or splits.data_mode not in ("FIXTURE", "AUTHENTIC"):
        raise ValueError("known-mode frozen temporal splits required")
    if not isinstance(model_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", model_sha256):
        raise ValueError("canonical pinned model SHA-256 required")
    if type(min_per_class) is not int or not 1 <= min_per_class <= _MAX_CALIBRATION_ROWS // 3:
        raise ValueError("require positive, bounded support for every class")
    cal, fit, holdout = splits.calibration, splits.final_fit, splits.holdout
    if (
        not isinstance(rows, tuple)
        or not 3 * min_per_class <= len(rows) <= _MAX_CALIBRATION_ROWS
        or len(rows) != len(cal.origins)
        or any(not isinstance(row, CalibrationRow) for row in rows)
    ):
        raise ValueError("require exact immutable calibration batch and minimum support")
    if not fit.origins or not cal.origins:
        raise ValueError("nonempty fit and calibration partitions required")
    embargo = timedelta(minutes=splits.policy.embargo_minutes)
    maturity = HORIZON + timedelta(minutes=splits.policy.tolerance_minutes)
    if (
        fit.boundary != cal.raw_start
        or cal.boundary != holdout.first
        or fit.raw_start > fit.origins[0]
        or cal.raw_start > cal.origins[0]
        or fit.origins[-1] >= cal.raw_start
        or cal.raw_start - fit.origins[-1] <= embargo
        or any(a >= b for a, b in pairwise(fit.origins))
    ):
        raise ValueError("fit, calibration and holdout calendar boundaries must be disjoint")
    if tuple(row.as_of for row in rows) != cal.origins:
        raise ValueError("calibration origins must exactly match frozen chronological membership")
    for i, row in enumerate(rows):
        if (
            (i and row.as_of <= rows[i - 1].as_of)
            or holdout.first - row.as_of <= embargo
            or row.label_available_at - row.as_of < maturity
            or holdout.first - row.label_available_at <= embargo
        ):
            raise ValueError("calibration revision timing violates chronology, maturity or embargo")

    counts = [0, 0, 0]
    latest_label = rows[0].label_available_at
    samples = hashlib.sha256()
    examples: list[_CenteredExample] = []
    for row in rows:
        i = _LABEL_INDEX[row.actual]
        counts[i] += 1
        latest_label = max(latest_label, row.label_available_at)
        examples.append((row.logits._center(), i))
        samples.update(
            _canonical(
                (
                    utc_iso(row.as_of),
                    utc_iso(row.label_available_at),
                    row.logits.values(),
                    row.actual.value,
                )
            )
            + b"\n"
        )
    if min(counts) < min_per_class:
        raise ValueError("insufficient calibration examples for at least one class")
    if all(z == (0.0, 0.0, 0.0) for z, _ in examples):
        raise ValueError("temperature is not identifiable from uniform logits only")
    beta = _fit_inverse_temperature(examples)
    before = math.fsum(_nll(example, 1.0) for example in examples) / len(rows)
    after = math.fsum(_nll(example, beta) for example in examples) / len(rows)
    if after >= before:  # Keep the canonical identity on numerical ties or lack of improvement.
        beta, after = 1.0, before
    return CalibrationFit(
        scaler=TemperatureScaler(beta),
        dataset_sha256=splits.dataset_sha256,
        split_sha256=splits.sha256,
        model_sha256=model_sha256,
        samples_sha256=samples.hexdigest(),
        data_mode=splits.data_mode,
        fit_last=fit.origins[-1],
        calibration_start=cal.raw_start,
        calibration_first=rows[0].as_of,
        calibration_last=rows[-1].as_of,
        latest_label_available_at=latest_label,
        holdout_start=holdout.first,
        embargo_minutes=splits.policy.embargo_minutes,
        rows=len(rows),
        class_counts=(counts[0], counts[1], counts[2]),
        min_per_class=min_per_class,
        log_loss_before=before,
        log_loss_after=after,
    )
