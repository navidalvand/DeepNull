"""E00 offline estimators. Their distributions are raw, never issuance confidence."""

import math
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from importlib import import_module
from typing import Protocol, cast

from deepnull.domain.forecast import Direction

CLASS_ORDER = (Direction.UP, Direction.FLAT, Direction.DOWN)
_CLASS_INDEX = {label: index for index, label in enumerate(CLASS_ORDER)}
_FORBIDDEN_NAME = frozenset({"future", "outcome", "label", "labels", "target", "lead"})
type RawDistribution = tuple[float, float, float]
type RawPredictions = tuple[RawDistribution, ...]
type FeatureValue = float | None


class FeatureFamily(StrEnum):
    GOLD = "GOLD"
    CROSS_MARKET = "CROSS_MARKET"
    ECONOMIC = "ECONOMIC"
    CONTEXT = "CONTEXT"
    NEWS = "NEWS"


@dataclass(frozen=True, slots=True)
class FeatureColumn:
    """Governed names and roles supplied by the point-in-time feature registry."""

    name: str
    family: FeatureFamily

    def __post_init__(self) -> None:
        if (
            not isinstance(self.name, str)
            or not re.fullmatch(r"[a-z][a-z0-9_]{0,95}", self.name)
            or _FORBIDDEN_NAME.intersection(self.name.split("_"))
            or not isinstance(self.family, FeatureFamily)
        ):
            raise ValueError("invalid or forbidden inference feature")


def _validate_schema(columns: tuple[FeatureColumn, ...]) -> None:
    if (
        not isinstance(columns, tuple)
        or not columns
        or any(not isinstance(column, FeatureColumn) for column in columns)
        or len({column.name for column in columns}) != len(columns)
    ):
        raise ValueError("a nonempty, ordered and uniquely named feature schema is required")


@dataclass(frozen=True, slots=True)
class FeatureMatrix:
    """Numeric input; None represents missing. No labels or release semantics."""

    columns: tuple[FeatureColumn, ...]
    rows: tuple[tuple[FeatureValue, ...], ...]

    def __post_init__(self) -> None:
        _validate_schema(self.columns)
        if not isinstance(self.rows, tuple):
            raise ValueError("feature rows must be immutable")
        for row in self.rows:
            if not isinstance(row, tuple) or len(row) != len(self.columns):
                raise ValueError("rows must be immutable and match the feature schema")
            for value in row:
                if value is not None and (
                    type(value) not in (int, float)
                    or not -1e30 <= value <= 1e30
                    or not math.isfinite(value)
                ):
                    raise ValueError(
                        "feature values must be finite and bounded, or explicitly missing"
                    )


@dataclass(frozen=True, slots=True)
class TrainingMatrix:
    """A fixed training batch only. The caller must enforce point-in-time splits.

    The estimator does not see timestamps, holdout rows, or calibration data.
    Separate controls require callers to compare on the same eligible origins.
    """

    features: FeatureMatrix
    labels: tuple[Direction, ...]

    def __post_init__(self) -> None:
        if (
            not isinstance(self.features, FeatureMatrix)
            or not isinstance(self.labels, tuple)
            or not self.labels
            or len(self.labels) != len(self.features.rows)
            or any(not isinstance(label, Direction) for label in self.labels)
        ):
            raise ValueError("training requires one valid direction per row")


class Estimator(Protocol):
    def predict_proba(self, features: FeatureMatrix) -> RawPredictions: ...


@dataclass(frozen=True, slots=True)
class _Projection:
    schema: tuple[FeatureColumn, ...]
    indices: tuple[int, ...]

    @classmethod
    def select(
        cls,
        schema: tuple[FeatureColumn, ...],
        families: frozenset[FeatureFamily],
        *,
        required: frozenset[FeatureFamily] = frozenset(),
    ) -> "_Projection":
        _validate_schema(schema)
        indices = tuple(i for i, column in enumerate(schema) if column.family in families)
        if not indices or not required.issubset({schema[i].family for i in indices}):
            raise ValueError("missing required feature family for selected estimator")
        return cls(schema, indices)

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(self.schema[i].name for i in self.indices)

    def convert(self, features: FeatureMatrix) -> list[list[float]]:
        if features.columns != self.schema:
            raise ValueError("inference schema or order differs from training")
        # NaN is a library implementation detail, never a public matrix value.
        return [
            [math.nan if (value := row[i]) is None else float(value) for i in self.indices]
            for row in features.rows
        ]


def _training_classes(training: TrainingMatrix) -> list[int]:
    if set(training.labels) != set(CLASS_ORDER):
        raise ValueError("trainable estimators require observations of all three classes")
    return [_CLASS_INDEX[label] for label in training.labels]


def _class_axis(classes: Iterable[int]) -> tuple[int, int, int]:
    order = tuple(classes)
    if len(order) != 3 or set(order) != {0, 1, 2}:
        raise ValueError("model has invalid class axis")
    return order.index(0), order.index(1), order.index(2)


def _probabilities(
    classes: Iterable[int], rows: Iterable[Iterable[float]], count: int
) -> RawPredictions:
    up, flat, down = _class_axis(classes)
    output: list[RawDistribution] = []
    for row in rows:
        values = tuple(float(value) for value in row)
        if (
            len(values) != 3
            or any(not (0 <= value <= 1) for value in values)
            or abs(math.fsum(values) - 1) > 1e-6
        ):
            raise ValueError("model returned invalid raw probabilities")
        output.append((values[up], values[flat], values[down]))
    if len(output) != count:
        raise ValueError("model returned a wrong number of predictions")
    return tuple(output)


@dataclass(frozen=True, slots=True)
class _ConstantEstimator:
    _schema: tuple[FeatureColumn, ...]
    _distribution: RawDistribution

    def predict_proba(self, features: FeatureMatrix) -> RawPredictions:
        if features.columns != self._schema:
            raise ValueError("inference schema or order differs from training")
        return (self._distribution,) * len(features.rows)


def fit_prior(training: TrainingMatrix) -> Estimator:
    """Unsmoothed empirical prior computed only from the training labels."""
    n = len(training.labels)
    counts = Counter(training.labels)
    return _ConstantEstimator(
        training.features.columns,
        (counts[Direction.UP] / n, counts[Direction.FLAT] / n, counts[Direction.DOWN] / n),
    )


def fit_persistence(training: TrainingMatrix) -> Estimator:
    """Carry the last domestic quote unchanged for 60 minutes (return = 0)."""
    return _ConstantEstimator(training.features.columns, (0.0, 1.0, 0.0))


class _LogisticPipeline(Protocol):
    @property
    def classes_(self) -> Iterable[int]: ...
    def fit(self, x: list[list[float]], y: list[int]) -> object: ...
    def predict_proba(self, x: list[list[float]]) -> Iterable[Iterable[float]]: ...


@dataclass(frozen=True, slots=True)
class _LogisticEstimator:
    _projection: _Projection
    _model: _LogisticPipeline

    @property
    def feature_names(self) -> tuple[str, ...]:
        return self._projection.names

    def predict_proba(self, features: FeatureMatrix) -> RawPredictions:
        matrix = self._projection.convert(features)
        if not matrix:
            return ()
        return _probabilities(self._model.classes_, self._model.predict_proba(matrix), len(matrix))


def _fit_logistic(training: TrainingMatrix, projection: _Projection) -> _LogisticEstimator:
    y = _training_classes(training)
    # Lazy imports keep the serving environment independent of the ML extra.
    make_pipeline = import_module("sklearn.pipeline").make_pipeline
    imputer = import_module("sklearn.impute").SimpleImputer
    scaler = import_module("sklearn.preprocessing").StandardScaler
    classifier = import_module("sklearn.linear_model").LogisticRegression
    pipeline = cast(
        _LogisticPipeline,
        make_pipeline(
            imputer(strategy="median", add_indicator=True, keep_empty_features=True),
            scaler(),
            classifier(solver="lbfgs", C=1.0, max_iter=500),
        ),
    )
    pipeline.fit(projection.convert(training.features), y)
    return _LogisticEstimator(projection, pipeline)


def fit_logistic(training: TrainingMatrix) -> Estimator:
    """Regularized market-only control; imputer, scaler and classifier fit once."""
    return _fit_logistic(
        training,
        _Projection.select(
            training.features.columns,
            frozenset(
                {
                    FeatureFamily.GOLD,
                    FeatureFamily.CROSS_MARKET,
                    FeatureFamily.ECONOMIC,
                    FeatureFamily.CONTEXT,
                }
            ),
            required=frozenset({FeatureFamily.GOLD}),
        ),
    )


def fit_economic_reference(training: TrainingMatrix) -> Estimator:
    """Same logistic control on causal reference/premium features only.

    The expected input is the point-in-time economic reference/premium subset
    derived from observed domestic, free FX and global gold quotes, not substitute
    labels from the theoretical price. Missing quotes stay explicitly missing.
    """
    return _fit_logistic(
        training,
        _Projection.select(training.features.columns, frozenset({FeatureFamily.ECONOMIC})),
    )
