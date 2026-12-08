"""Synthetic chronology and numeric checks; no historical forecast outcomes."""

import json
import math
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest
from hypothesis import assume, given
from hypothesis import strategies as st

from deepnull.domain.forecast import Direction
from deepnull.models.baseline import CLASS_ORDER
from deepnull.models.calibration import (
    CalibrationFit,
    CalibrationRow,
    Logits,
    TemperatureScaler,
    fit_temperature,
)
from deepnull.training.splits import FrozenSplits, freeze_splits

_DATA_SHA = "d" * 64
_MODEL_SHA = "c" * 64
_MATURITY = timedelta(minutes=65)


@pytest.fixture
def splits() -> FrozenSplits:
    start = datetime(2030, 1, 1, tzinfo=UTC)
    origins = tuple(start + timedelta(hours=3 * i) for i in range(120))
    held_out = origins[-24:]

    class CalibrationAndDevelopmentOnly(dict[datetime, datetime]):
        def get(self, key: datetime, default: datetime | None = None):  # type: ignore[override]
            assert key not in held_out, "the outcome loader must not query holdout"
            return super().get(key, default)

    return freeze_splits(
        origins,
        dataset_sha256=_DATA_SHA,
        data_mode="FIXTURE",
        label_available_at=CalibrationAndDevelopmentOnly({t: t + _MATURITY for t in origins[:-24]}),
    )


def _logits(predicted: int, high: float, shift: float = 0.0) -> Logits:
    values = tuple(shift + high if predicted == i else shift for i in range(3))
    return Logits(up=values[0], flat=values[1], down=values[2])


def _rows(
    splits: FrozenSplits, *, top: float = 4.0, correct: int = 2, shift: float = 0.0
) -> tuple[CalibrationRow, ...]:
    return tuple(
        CalibrationRow(
            origin,
            origin + _MATURITY,
            _logits(i % 3 if i // 3 % 3 < correct else (i + 1) % 3, top, shift),
            CLASS_ORDER[i % 3],
        )
        for i, origin in enumerate(splits.calibration.origins)
    )


def _fit(splits: FrozenSplits, rows: tuple[CalibrationRow, ...] | None = None) -> CalibrationFit:
    return fit_temperature(
        _rows(splits) if rows is None else rows,
        splits=splits,
        model_sha256=_MODEL_SHA,
        min_per_class=2,
    )


@pytest.mark.parametrize("top", [0.2, 4.0, math.log(4)])
def test_fits_analytic_optimum_when_tempering_both_directions(
    splits: FrozenSplits, top: float
) -> None:
    fitted = _fit(splits, _rows(splits, top=top))
    assert fitted.scaler.temperature == pytest.approx(top / math.log(4), rel=1e-10)
    assert fitted.log_loss_after <= fitted.log_loss_before
    assert fitted.scaler.apply(_logits(0, top)).values() == pytest.approx((2 / 3, 1 / 6, 1 / 6))
    assert fitted.log_loss_after == pytest.approx(-(2 * math.log(2 / 3) + math.log(1 / 6)) / 3)


def test_reproducibility_provenance_and_canonical_manifest(splits: FrozenSplits) -> None:
    fitted = _fit(splits)
    assert fitted == _fit(splits)
    assert fitted.sha256 == _fit(splits).sha256
    shifted = _fit(splits, _rows(splits, shift=100))
    assert fitted.samples_sha256 != shifted.samples_sha256
    assert fitted.scaler == shifted.scaler
    assert fitted.dataset_sha256 == _DATA_SHA and fitted.split_sha256 == splits.sha256
    assert fitted.model_sha256 == _MODEL_SHA and fitted.class_counts == (6, 6, 6)
    assert fitted.fit_last < fitted.calibration_start <= fitted.calibration_first
    assert fitted.calibration_last <= fitted.latest_label_available_at
    assert fitted.holdout_start - fitted.latest_label_available_at > _MATURITY
    assert fitted.latest_label_available_at == fitted.calibration_last + _MATURITY
    payload = json.loads(fitted.manifest_bytes())
    assert payload["schema"] == "deepnull.temperature-scaling.v2"
    assert payload["embargo_minutes"] == 65
    assert payload["label_availability_rule"] == "strictly-before-holdout-start-minus-embargo"
    assert payload["class_order"] == ["UP", "FLAT", "DOWN"]
    assert payload["data_mode"] == "FIXTURE" and payload["rows"] == 18
    assert payload["at_search_bound"] is False
    assert payload["calibration_samples_sha256"] == fitted.samples_sha256
    assert "logits" not in payload and "approval" not in payload
    assert replace(fitted, model_sha256="e" * 64).sha256 != fitted.sha256


@pytest.mark.parametrize(("correct", "beta"), [(0, 0.05), (3, 20.0)])
def test_deterministically_bounds_separated_or_reversed_predictions(
    splits: FrozenSplits, correct: int, beta: float
) -> None:
    fitted = _fit(splits, _rows(splits, correct=correct))
    assert fitted.scaler.inverse_temperature == beta
    assert json.loads(fitted.manifest_bytes())["at_search_bound"] is True
    assert fitted.log_loss_after <= fitted.log_loss_before


def test_stable_extreme_logits_and_ties_without_clipping() -> None:
    sharp = TemperatureScaler(20)
    assert sharp.apply(Logits(up=1e6, flat=-1e6, down=-1e6)).values() == (1, 0, 0)
    tied = sharp.apply(Logits(up=-1e6, flat=1e6, down=1e6))
    assert tied.values() == (0, 0.5, 0.5) and tied.unique_argmax is None
    uniform = sharp.apply(Logits(up=-1e6, flat=-1e6, down=-1e6))
    assert uniform.values() == pytest.approx((1 / 3, 1 / 3, 1 / 3))


def test_separation_uses_unclipped_log_loss(splits: FrozenSplits) -> None:
    rows = tuple(
        replace(row, logits=_logits((i + 1) % 3, 1e6, -5e5)) for i, row in enumerate(_rows(splits))
    )
    fitted = _fit(splits, rows)
    assert all(fitted.scaler.apply(row.logits).values()[i % 3] == 0 for i, row in enumerate(rows))
    assert fitted.log_loss_before == 1e6 and fitted.log_loss_after == 5e4


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, 1e6 + 1, -1e6 - 1, True, "1"])
def test_logits_reject_bad_scalars(bad: float) -> None:
    with pytest.raises(ValueError):
        Logits(up=bad, flat=0, down=0)


@pytest.mark.parametrize("bad", [0, -1, math.nan, math.inf, 20.1, True, "1"])
def test_scaler_rejects_bad_temperature(bad: float) -> None:
    with pytest.raises(ValueError):
        TemperatureScaler(bad)


def test_rejects_noncanonical_values_and_naive_time(splits: FrozenSplits) -> None:
    row = _rows(splits)[0]
    with pytest.raises(ValueError, match="timezone-aware"):
        replace(row, as_of=row.as_of.replace(tzinfo=None))
    with pytest.raises(ValueError, match="resolved"):
        replace(row, actual="NO_SIGNAL")
    with pytest.raises(ValueError, match="named logits"):
        replace(row, logits=(4.0, 0.0, 0.0))
    with pytest.raises(ValueError, match="named raw logits"):
        TemperatureScaler(1).apply(row.logits.values())  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        Logits(4, 0, 0)  # type: ignore[misc]
    offset = timezone(timedelta(hours=3, minutes=30))
    assert replace(row, as_of=row.as_of.astimezone(offset)) == row


def test_missing_absent_and_uninformative_are_not_identity_fallbacks(splits: FrozenSplits) -> None:
    rows = _rows(splits)
    with pytest.raises(ValueError, match="exact immutable calibration batch"):
        _fit(splits, rows[:-1])
    with pytest.raises(ValueError, match="at least one class"):
        _fit(splits, tuple(replace(row, actual=Direction.UP) for row in rows))
    with pytest.raises(ValueError, match="not identifiable"):
        _fit(splits, tuple(replace(row, logits=Logits(up=4, flat=4, down=4)) for row in rows))
    with pytest.raises(ValueError, match="minimum support"):
        fit_temperature(rows, splits=splits, model_sha256=_MODEL_SHA)  # default 20/class
    with pytest.raises(ValueError, match="immutable"):
        _fit(splits, list(rows))  # type: ignore[arg-type]


def test_exact_membership_refuses_fit_holdout_duplicate_and_reordered_rows(
    splits: FrozenSplits,
) -> None:
    rows = _rows(splits)
    with pytest.raises(ValueError, match="exactly match frozen chronological membership"):
        _fit(splits, tuple(reversed(rows)))
    with pytest.raises(ValueError, match="exactly match frozen chronological membership"):
        _fit(splits, (rows[1], *rows[1:]))
    with pytest.raises(ValueError, match="exactly match frozen chronological membership"):
        _fit(splits, (replace(rows[0], as_of=splits.final_fit.origins[-1]), *rows[1:]))
    with pytest.raises(ValueError, match="exactly match frozen chronological membership"):
        _fit(splits, (*rows[:-1], replace(rows[-1], as_of=splits.holdout.first)))


def test_refuses_label_availability_at_holdout_or_before_resolver_maturity(
    splits: FrozenSplits,
) -> None:
    rows = _rows(splits)
    with pytest.raises(ValueError, match="revision timing"):
        _fit(
            splits,
            (
                replace(
                    rows[0],
                    label_available_at=rows[0].as_of + _MATURITY - timedelta(microseconds=1),
                ),
                *rows[1:],
            ),
        )
    with pytest.raises(ValueError, match="revision timing"):
        _fit(splits, (*rows[:-1], replace(rows[-1], label_available_at=splits.holdout.first)))


def test_latest_calibration_revision_has_the_entire_holdout_embargo(splits: FrozenSplits):
    rows = _rows(splits)
    cutoff = splits.holdout.first - _MATURITY
    one_us = timedelta(microseconds=1)
    earlier = replace(rows[-1], label_available_at=cutoff - one_us)
    assert _fit(splits, (*rows[:-1], earlier)).latest_label_available_at == cutoff - one_us
    for late in (cutoff, cutoff + one_us):
        with pytest.raises(ValueError, match="revision timing"):
            _fit(splits, (*rows[:-1], replace(rows[-1], label_available_at=late)))


def test_refuses_temporal_inconsistencies_in_claimed_frozen_partition(splits: FrozenSplits) -> None:
    rows = _rows(splits)
    fit, calibration, holdout = splits.final_fit, splits.calibration, splits.holdout
    malformed = (
        replace(splits, final_fit=replace(fit, boundary=holdout.first)),
        replace(splits, calibration=replace(calibration, boundary=holdout.last)),
        replace(splits, final_fit=replace(fit, origins=(*fit.origins[:-1], calibration.raw_start))),
        replace(
            splits,
            final_fit=replace(fit, origins=(*fit.origins[:-1], calibration.raw_start - _MATURITY)),
        ),
        replace(splits, final_fit=replace(fit, origins=tuple(reversed(fit.origins)))),
        replace(splits, calibration=replace(calibration, raw_start=calibration.origins[1])),
    )
    for variant in malformed:
        with pytest.raises(ValueError, match="boundaries must be disjoint"):
            _fit(variant, rows)
    with pytest.raises(ValueError, match="nonempty"):
        _fit(replace(splits, final_fit=replace(fit, origins=())), rows)
    near = holdout.first - _MATURITY
    with pytest.raises(ValueError, match="revision timing"):
        _fit(
            replace(
                splits, calibration=replace(calibration, origins=(*calibration.origins[:-1], near))
            ),
            (
                *rows[:-1],
                replace(
                    rows[-1],
                    as_of=near,
                    label_available_at=holdout.first - timedelta(microseconds=1),
                ),
            ),
        )


def test_requires_pinned_model_and_supported_batch(splits: FrozenSplits) -> None:
    for sha in ("A" * 64, "missing", None):
        with pytest.raises(ValueError, match="model SHA-256"):
            fit_temperature(_rows(splits), splits=splits, model_sha256=sha, min_per_class=1)  # type: ignore[arg-type]
    for floor in (True, 0, 50001):
        with pytest.raises(ValueError, match="bounded support"):
            fit_temperature(
                _rows(splits), splits=splits, model_sha256=_MODEL_SHA, min_per_class=floor
            )
    with pytest.raises(ValueError, match="known-mode"):
        _fit(replace(splits, data_mode="UNKNOWN"))


@given(
    st.tuples(*(st.integers(-100, 100) for _ in range(3))),
    st.integers(-100, 100),
    st.floats(0.05, 20, allow_nan=False, allow_infinity=False),
)
def test_scaling_preserves_probabilities_order_and_additive_invariance(
    z: tuple[int, int, int], shift: int, beta: float
) -> None:
    scaler = TemperatureScaler(beta)
    a = scaler.apply(Logits(up=z[0], flat=z[1], down=z[2]))
    b = scaler.apply(Logits(up=z[0] + shift, flat=z[1] + shift, down=z[2] + shift))
    assert a == b
    assert math.fsum(a.values()) == pytest.approx(1.0, abs=1e-14)
    # Underflow can tie non-leading classes; the unique maximum is preserved.
    assume(z.count(max(z)) == 1)
    # Adjacent constructed ints differ by at least 1, and the min beta is 0.05.
    assert a.unique_argmax is CLASS_ORDER[z.index(max(z))]
