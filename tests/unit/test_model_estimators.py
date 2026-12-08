"""Synthetic fixture-only checks; distributions do not demonstrate financial skill."""

import hashlib
import math
import subprocess
import sys
from dataclasses import replace
from typing import cast

import pytest

from deepnull.domain.forecast import Direction
from deepnull.models import (
    CLASS_ORDER,
    CatBoostConfig,
    CatBoostVariant,
    FeatureColumn,
    FeatureFamily,
    FeatureMatrix,
    RawPredictions,
    TrainingMatrix,
    fit_catboost,
    fit_economic_reference,
    fit_logistic,
    fit_persistence,
    fit_prior,
    load_native,
)
from deepnull.models.baseline import _probabilities
from deepnull.models.calibration import TemperatureScaler

_GOLD = FeatureColumn("gold_return", FeatureFamily.GOLD)
_FX = FeatureColumn("usd_return", FeatureFamily.CROSS_MARKET)
_REF = FeatureColumn("premium_log", FeatureFamily.ECONOMIC)
_NEWS = FeatureColumn("news_pressure", FeatureFamily.NEWS)
_CTX = FeatureColumn("gold_age", FeatureFamily.CONTEXT)
_COLUMNS = (_GOLD, _FX, _REF, _NEWS, _CTX)


@pytest.fixture
def synthetic_training() -> TrainingMatrix:
    rows = []
    labels = []
    for i in range(24):
        axis = i % 3
        shift = float(axis - 1)
        rows.append((float(i % 7), shift, shift * 3 if i % 5 else None, shift * 50, None))
        labels.append(CLASS_ORDER[axis])
    return TrainingMatrix(FeatureMatrix(_COLUMNS, tuple(rows)), tuple(labels))


def _assert_raw(rows: RawPredictions, count: int) -> None:
    assert len(rows) == count
    for row in rows:
        assert len(row) == len(CLASS_ORDER)
        assert all(math.isfinite(value) and 0 <= value <= 1 for value in row)
        assert math.fsum(row) == pytest.approx(1.0, abs=1e-12)


def test_control_distributions_and_axis() -> None:
    assert CLASS_ORDER == (Direction.UP, Direction.FLAT, Direction.DOWN)
    features = FeatureMatrix((_GOLD,), ((1.0,), (None,), (2.0,), (2.1,)))
    batch = TrainingMatrix(features, (Direction.UP, Direction.DOWN, Direction.UP, Direction.UP))
    inference = FeatureMatrix((_GOLD,), ((0.0,),))
    assert fit_prior(batch).predict_proba(inference) == ((0.75, 0.0, 0.25),)
    assert fit_persistence(batch).predict_proba(inference) == ((0.0, 1.0, 0.0),)
    for estimator in [fit_prior(batch), fit_persistence(batch)]:
        assert estimator.predict_proba(FeatureMatrix((_GOLD,), ())) == ()
        with pytest.raises(ValueError, match="schema or order"):
            estimator.predict_proba(FeatureMatrix((_FX,), ((0.0,),)))


@pytest.mark.parametrize("name", ["gold_target_price", "future_fx", "future", " label", "OUTCOME"])
def test_known_noncausal_schema_is_rejected(name: str) -> None:
    with pytest.raises(ValueError, match="invalid or forbidden"):
        FeatureColumn(name, FeatureFamily.GOLD)


@pytest.mark.parametrize(
    ("columns", "rows", "match"),
    [
        ((), (), "nonempty"),
        ((_GOLD, _GOLD), ((1.0, 1.0),), "uniquely"),
        ((_GOLD,), ((1.0, 2.0),), "match"),
        ((_GOLD,), ((True,),), "finite"),
        ((_GOLD,), ((float("nan"),),), "finite"),
        ((_GOLD,), ((float("inf"),),), "finite"),
        ((_GOLD,), ((-float("inf"),),), "finite"),
        ((_GOLD,), ((1e31,),), "bounded"),
    ],
)
def test_matrix_bad_data(columns, rows, match) -> None:
    with pytest.raises(ValueError, match=match):
        FeatureMatrix(columns, rows)


def test_training_rejects_spurious_labels_and_disagreement() -> None:
    features = FeatureMatrix((_GOLD,), ((0.0,),))
    for labels in [(), (cast(Direction, "NO_SIGNAL"),), (Direction.UP, Direction.DOWN)]:
        with pytest.raises(ValueError, match="one valid direction"):
            TrainingMatrix(features, labels)


def test_core_package_never_imports_optional_ml_on_startup() -> None:
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import deepnull.models; "
            "assert not {'catboost', 'sklearn', 'numpy', 'polars'}.intersection(sys.modules)",
        ],
        check=True,
        timeout=10,
    )


def test_logistic_inference_is_batch_independent_and_market_only(
    synthetic_training: TrainingMatrix,
) -> None:
    pytest.importorskip("sklearn")
    make_vector = FeatureMatrix(
        _COLUMNS, ((1.25, 0.0, None, 50.0, None), (1e20, 1.0, 3.0, None, None))
    )
    estimator = fit_logistic(synthetic_training)
    first, later = estimator.predict_proba(make_vector)
    _assert_raw((first, later), 2)
    same_origin = FeatureMatrix(_COLUMNS, ((1.25, 0.0, None, -1e20, None),))
    repeated = estimator.predict_proba(same_origin)
    assert repeated[0] == pytest.approx(first)
    assert estimator.predict_proba(FeatureMatrix(_COLUMNS, ())) == ()
    with pytest.raises(ValueError, match="schema or order"):
        estimator.predict_proba(FeatureMatrix(tuple(reversed(_COLUMNS)), make_vector.rows))


def test_economic_reference_control_only_uses_the_declared_causal_subset(
    synthetic_training: TrainingMatrix,
) -> None:
    pytest.importorskip("sklearn")
    estimator = fit_economic_reference(synthetic_training)
    same_features = FeatureMatrix(
        _COLUMNS,
        ((10.0, 30.0, None, None, None), (-10.0, -30.0, None, 1000.0, 1e5)),
    )
    probabilities = estimator.predict_proba(same_features)
    _assert_raw(probabilities, 2)
    assert probabilities[0] == pytest.approx(probabilities[1])
    other_reference = FeatureMatrix(_COLUMNS, ((10.0, 30.0, 3.0, None, None),))
    assert estimator.predict_proba(other_reference)[0] != pytest.approx(probabilities[0])


def test_trainable_estimators_require_both_role_and_complete_class_support() -> None:
    only_gold = TrainingMatrix(FeatureMatrix((_GOLD,), ((0.0,),) * 3), CLASS_ORDER)
    lacking_classes = replace(only_gold, labels=(Direction.FLAT,) * 3)
    with pytest.raises(ValueError, match="all three"):
        fit_logistic(lacking_classes)
    with pytest.raises(ValueError, match="all three"):
        fit_catboost(lacking_classes, CatBoostVariant.GOLD_ONLY)
    with pytest.raises(ValueError, match="required feature family"):
        fit_economic_reference(only_gold)
    with pytest.raises(ValueError, match="required feature family"):
        fit_catboost(only_gold, CatBoostVariant.CROSS_MARKET)
    with pytest.raises(ValueError, match="unknown"):
        fit_catboost(only_gold, cast(CatBoostVariant, "news"))


def test_strict_raw_probability_checks_do_not_renormalize() -> None:
    assert _probabilities((2, 0, 1), ((0.1, 0.7, 0.2),), 1) == ((0.7, 0.2, 0.1),)
    with pytest.raises(ValueError, match="axis"):
        _probabilities((0, 2, 2), ((0.7, 0.2, 0.1),), 1)
    for rows in [((0.3, 0.3, 0.3),), ((math.nan, 0.0, 0.0),), ((-1.0, 1.0, 1.0),)]:
        with pytest.raises(ValueError, match="invalid raw"):
            _probabilities((0, 1, 2), rows, 1)
    with pytest.raises(ValueError, match="number of predictions"):
        _probabilities((0, 1, 2), (), 1)


@pytest.mark.parametrize("key", ["depth", "iterations", "learning_rate", "l2_leaf_reg", "seed"])
def test_catboost_rejects_unbounded_parameters(key: str) -> None:
    with pytest.raises(ValueError, match="bounded CPU"):
        replace(CatBoostConfig(), **{key: 1e6})
    with pytest.raises(ValueError, match="1 to 4"):
        CatBoostConfig(threads=-1)


@pytest.mark.parametrize("variant", list(CatBoostVariant))
def test_catboost_fixed_cpu_config_projection_determinism_and_native_roundtrip(
    synthetic_training: TrainingMatrix, variant: CatBoostVariant
) -> None:
    pytest.importorskip("catboost")
    estimator = fit_catboost(synthetic_training, variant)
    retrained = fit_catboost(synthetic_training, variant)
    fixture = FeatureMatrix(_COLUMNS, ((2.0, 1.0, 3.0, 10.0, None), (2.0, -1.0, None, None, 1.0)))
    expected_columns = {
        CatBoostVariant.GOLD_ONLY: (_GOLD.name,),
        CatBoostVariant.CROSS_MARKET: (_GOLD.name, _FX.name, _REF.name),
        CatBoostVariant.CROSS_MARKET_NEWS: (_GOLD.name, _FX.name, _REF.name, _NEWS.name),
    }
    assert estimator.feature_names == expected_columns[variant]

    before = estimator.predict_proba(fixture)
    logits = estimator.predict_logits(fixture)
    _assert_raw(before, 2)
    for probabilities, raw in zip(before, logits, strict=True):
        assert TemperatureScaler(1.0).apply(raw).values() == pytest.approx(probabilities, abs=1e-15)
    if variant is CatBoostVariant.GOLD_ONLY:
        assert before[0] == pytest.approx(before[1])
    for expected, result in zip(before, retrained.predict_proba(fixture), strict=True):
        assert result == pytest.approx(expected, abs=1e-15)
    assert estimator.predict_proba(FeatureMatrix(_COLUMNS, ())) == ()
    assert estimator.predict_logits(FeatureMatrix(_COLUMNS, ())) == ()
    with pytest.raises(ValueError, match="schema or order"):
        estimator.predict_proba(FeatureMatrix(tuple(reversed(_COLUMNS)), fixture.rows))

    cbm = estimator.native_bytes()
    kwargs = {"expected_sha256": hashlib.sha256(cbm).hexdigest(), "variant": variant}
    loaded = load_native(cbm, schema=_COLUMNS, **kwargs)
    assert loaded.predict_proba(fixture) == before
    assert loaded.predict_logits(fixture) == logits
    with pytest.raises(ValueError, match="checksum"):
        load_native(cbm + b"bad", schema=_COLUMNS, **kwargs)
    with pytest.raises(ValueError, match="invalid size"):
        load_native(b"", schema=_COLUMNS, **kwargs)
    bad_schema = (FeatureColumn("other_gold", FeatureFamily.GOLD), *_COLUMNS[1:])
    with pytest.raises(ValueError, match="feature names"):
        load_native(cbm, schema=bad_schema, **kwargs)
