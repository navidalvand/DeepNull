"""Offline, deterministic CPU CatBoost candidates. No admission or serving path."""

import hashlib
import hmac
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol, cast

from deepnull.models.baseline import (
    FeatureColumn,
    FeatureFamily,
    FeatureMatrix,
    RawPredictions,
    TrainingMatrix,
    _class_axis,
    _probabilities,
    _Projection,
    _training_classes,
)
from deepnull.models.calibration import Logits

_MAX_NATIVE_BYTES = 64 * 1024 * 1024


class CatBoostVariant(StrEnum):
    GOLD_ONLY = "E01"
    CROSS_MARKET = "E02"
    CROSS_MARKET_NEWS = "E03"


@dataclass(frozen=True, slots=True)
class CatBoostConfig:
    """Bounded QA defaults, not statistically tuned production parameters."""

    depth: int = 4
    iterations: int = 32
    learning_rate: float = 0.05
    l2_leaf_reg: float = 3.0
    seed: int = 2026
    threads: int = 1

    def __post_init__(self) -> None:
        if (
            type(self.depth) is not int
            or not 1 <= self.depth <= 8
            or type(self.iterations) is not int
            or not 1 <= self.iterations <= 1000
            or type(self.learning_rate) not in (int, float)
            or not 0.01 <= self.learning_rate <= 0.2
            or type(self.l2_leaf_reg) not in (int, float)
            or not 0.1 <= self.l2_leaf_reg <= 100
            or type(self.seed) is not int
            or not 0 <= self.seed < 2**31
        ):
            raise ValueError("CatBoost configuration exceeds bounded CPU training policy")
        _check_threads(self.threads)


def _check_threads(threads: int) -> None:
    if type(threads) is not int or not 1 <= threads <= 4:
        raise ValueError("CatBoost permits 1 to 4 CPU threads")


def _selection(schema: tuple[FeatureColumn, ...], variant: CatBoostVariant) -> _Projection:
    if variant is CatBoostVariant.GOLD_ONLY:
        return _Projection.select(schema, frozenset({FeatureFamily.GOLD}))
    if variant is CatBoostVariant.CROSS_MARKET:
        return _Projection.select(
            schema,
            frozenset({FeatureFamily.GOLD, FeatureFamily.CROSS_MARKET, FeatureFamily.ECONOMIC}),
            required=frozenset({FeatureFamily.GOLD, FeatureFamily.CROSS_MARKET}),
        )
    if variant is CatBoostVariant.CROSS_MARKET_NEWS:
        return _Projection.select(
            schema,
            frozenset(
                {
                    FeatureFamily.GOLD,
                    FeatureFamily.CROSS_MARKET,
                    FeatureFamily.ECONOMIC,
                    FeatureFamily.NEWS,
                }
            ),
            required=frozenset(
                {FeatureFamily.GOLD, FeatureFamily.CROSS_MARKET, FeatureFamily.NEWS}
            ),
        )
    raise ValueError("unknown CatBoost variant")


class _NativeClassifier(Protocol):
    @property
    def feature_names_(self) -> Iterable[str]: ...
    @property
    def classes_(self) -> Iterable[int]: ...
    def fit(self, data: object) -> object: ...
    def predict_proba(self, data: object, *, thread_count: int) -> Iterable[Iterable[float]]: ...
    def predict(
        self, data: object, *, prediction_type: str, thread_count: int
    ) -> Iterable[Iterable[float]]: ...
    def save_model(self, path: str, *, format: str) -> object: ...
    def load_model(self, path: str, *, format: str) -> object: ...


@dataclass(frozen=True, slots=True)
class CatBoostEstimator:
    variant: CatBoostVariant
    _projection: _Projection
    _model: _NativeClassifier
    _threads: int

    @property
    def feature_names(self) -> tuple[str, ...]:
        return self._projection.names

    def predict_proba(self, features: FeatureMatrix) -> RawPredictions:
        matrix = self._projection.convert(features)
        if not matrix:
            return ()
        rows = self._model.predict_proba(matrix, thread_count=self._threads)
        return _probabilities(self._model.classes_, rows, len(matrix))

    def predict_logits(self, features: FeatureMatrix) -> tuple[Logits, ...]:
        """Use native raw class logits for explicit offline temperature scaling."""
        matrix = self._projection.convert(features)
        if not matrix:
            return ()
        up, flat, down = _class_axis(self._model.classes_)
        direct = self._model.predict(
            matrix, prediction_type="RawFormulaVal", thread_count=self._threads
        )
        result: list[Logits] = []
        for row in direct:
            values = tuple(float(value) for value in row)
            if len(values) != 3:
                raise ValueError("model returned an invalid logit axis")
            result.append(Logits(up=values[up], flat=values[flat], down=values[down]))
        if len(result) != len(matrix):
            raise ValueError("model returned a wrong number of raw logit rows")
        return tuple(result)

    def native_bytes(self) -> bytes:
        """Return bounded native CBM bytes, not a pickle or a serving bundle."""
        with TemporaryDirectory(prefix="deepnull-cbm-") as directory:
            path = Path(directory) / "model.cbm"
            self._model.save_model(str(path), format="cbm")
            if not 0 < path.stat().st_size <= _MAX_NATIVE_BYTES:
                raise ValueError("native CatBoost artifact has invalid size")
            return path.read_bytes()


def fit_catboost(
    training: TrainingMatrix,
    variant: CatBoostVariant,
    config: CatBoostConfig = CatBoostConfig(),
) -> CatBoostEstimator:
    """Fit on the supplied training fold only. No implicit early-stop or holdout."""
    selection = _selection(training.features.columns, variant)
    y = _training_classes(training)
    x = selection.convert(training.features)
    catboost = import_module("catboost")
    data = catboost.Pool(
        x, label=y, feature_names=list(selection.names), thread_count=config.threads
    )
    model = cast(
        _NativeClassifier,
        catboost.CatBoostClassifier(
            loss_function="MultiClass",
            task_type="CPU",
            classes_count=len(set(y)),
            iterations=config.iterations,
            depth=config.depth,
            learning_rate=config.learning_rate,
            l2_leaf_reg=config.l2_leaf_reg,
            random_seed=config.seed,
            thread_count=config.threads,
            nan_mode="Min",
            has_time=True,
            verbose=False,
            allow_writing_files=False,
        ),
    )
    model.fit(data)
    return CatBoostEstimator(variant, selection, model, config.threads)


def load_native(
    payload: bytes,
    *,
    expected_sha256: str,
    schema: tuple[FeatureColumn, ...],
    variant: CatBoostVariant,
    threads: int = 1,
) -> CatBoostEstimator:
    """Load a pinned CBM under a private temp path for offline parity checks.

    The caller must obtain the digest from an independently trusted manifest.
    Matching a hash is not producer authentication, bundle admission or approval.
    """
    selection = _selection(schema, variant)
    _check_threads(threads)
    if not isinstance(payload, bytes) or not 0 < len(payload) <= _MAX_NATIVE_BYTES:
        raise ValueError("native CatBoost artifact has invalid size")
    if (
        not isinstance(expected_sha256, str)
        or not expected_sha256.isascii()
        or not hmac.compare_digest(hashlib.sha256(payload).hexdigest(), expected_sha256)
    ):
        raise ValueError("native CatBoost artifact checksum mismatch")
    catboost = import_module("catboost")
    model = cast(_NativeClassifier, catboost.CatBoostClassifier())
    with TemporaryDirectory(prefix="deepnull-cbm-") as directory:
        path = Path(directory) / "model.cbm"
        path.write_bytes(payload)
        model.load_model(str(path), format="cbm")
    if tuple(model.feature_names_) != selection.names:
        raise ValueError("native CatBoost feature names or order do not match the manifest")
    _probabilities(model.classes_, (), 0)
    return CatBoostEstimator(variant, selection, model, threads)
