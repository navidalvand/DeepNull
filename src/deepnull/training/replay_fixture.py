"""Purely synthetic point-in-time replay, with no dataset/DB/API/runtime reads or writes.

Calibration is a separate offline step. Replay consumes only pinned native bytes and
receipt bytes, never the calibration/holdout artifact's original feature or label rows.
All forecast/availability times below are explicit virtual fixture times, not claims that
a model was available historically. Authentic providers and live/shadow issuance are excluded.
"""

import hashlib
import hmac
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Final

from deepnull.clock import HORIZON, as_utc, utc_iso
from deepnull.domain.assets import Asset, Unit
from deepnull.domain.forecast import Direction, Reason
from deepnull.domain.observations import (
    AvailabilityBasis,
    DataOrigin,
    Observation,
    Quality,
    QuoteKind,
)
from deepnull.features.builder import QuoteRequirement, build_market_snapshot
from deepnull.features.calendar import CalendarVersion, MarketCalendar, MarketSession, SessionState
from deepnull.features.labels import (
    LabelOrigin,
    LabelOutcome,
    LabelPolicy,
    LabelReason,
    decide_label_origin,
    resolve_label,
)
from deepnull.models.baseline import FeatureColumn, FeatureMatrix
from deepnull.models.calibration import TemperatureScaler
from deepnull.models.catboost import CatBoostVariant, load_native
from deepnull.storage.manifests import canonical_json
from deepnull.training import benchmark_fixture as bench
from deepnull.training import calibrate_fixture as calibration

_SHA256: Final = re.compile(r"[0-9a-f]{64}")
_STEP: Final = timedelta(minutes=30)
_SESSION: Final = _STEP * 16
_MAX_OBSERVATIONS: Final = 256
_GOLD: Final = Asset.GOLD_18K_IRR_PER_GRAM
_INPUTS: Final = (
    (_GOLD, "fixture:replay:gold", Unit.IRR_PER_GRAM),
    (Asset.USD_IRR_FREE, "fixture:replay:usd", Unit.IRR_PER_USD),
    (Asset.XAUUSD_USD_PER_TROY_OZ, "fixture:replay:xau", Unit.USD_PER_TROY_OZ),
)
_PRICE_PATH: Final = (0, 4, 17, -8, 21, 64, 11, 37, 40, 100, 79, 45, 80, 77, 29, 94)
_CALENDAR: Final = "fixture-replay-calendar-v1"
_ORIGIN_REASONS: Final = {
    LabelReason.SESSION_UNKNOWN: Reason.SESSION_UNKNOWN,
    LabelReason.MARKET_CLOSED: Reason.MARKET_CLOSED,
    LabelReason.BASE_UNAVAILABLE: Reason.STALE_GOLD,
    LabelReason.SOURCE_CONFLICT: Reason.SOURCE_CONFLICT,
}


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


class FixtureReplayError(ValueError):
    """Fixture replay refused invalid scope, custody, model, or temporal evidence."""


@dataclass(frozen=True, slots=True)
class FixtureReplayBundle:
    """Memory-only; the trusted caller supplies the pinned calibration receipt digest."""

    cbm_bytes: bytes = field(repr=False)
    calibration_report_bytes: bytes = field(repr=False)
    calibration_report_sha256: str


def prepare_fixture_replay_bundle(
    artifact_root: Path,
    dataset_id: str,
    *,
    benchmark_report: bytes,
    benchmark_sha256: str,
    experiment: CatBoostVariant,
    code_commit: str,
) -> FixtureReplayBundle:
    """Run the separate pinned fixture calibration step and retain its exact CBM privately."""
    report, cbm = calibration._calibrate_fixture_native(
        artifact_root,
        dataset_id,
        benchmark_report=benchmark_report,
        benchmark_sha256=benchmark_sha256,
        experiment=experiment,
        code_commit=code_commit,
    )
    return FixtureReplayBundle(cbm, report.report_bytes, report.report_sha256)


@dataclass(frozen=True, slots=True)
class ReplayCohort:
    """Dedicated synthetic session and its bounded raw observations (including optional later corrections)."""

    starts_at: datetime
    observations: tuple[Observation, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "starts_at", as_utc(self.starts_at))
        if not isinstance(self.observations, tuple) or len(self.observations) > _MAX_OBSERVATIONS:
            raise FixtureReplayError("bounded immutable replay observations required")
        scopes = {(asset, source) for asset, source, _ in _INPUTS}
        if any(
            not isinstance(q, Observation)
            or q.origin is not DataOrigin.FIXTURE
            or (q.asset, q.source_id) not in scopes
            or q.kind is not QuoteKind.QUOTE
            or q.basis is not AvailabilityBasis.LIVE_OBSERVED
            or not self.starts_at <= q.event_at < self.ends_at
            or not q.event_at <= q.ingested_at <= q.available_at
            for q in self.observations
        ):
            raise FixtureReplayError(
                "dedicated replay quote scope and causal receipt times required"
            )

    @property
    def ends_at(self) -> datetime:
        return self.starts_at + _SESSION

    @property
    def calendar(self) -> MarketCalendar:
        return MarketCalendar(
            (
                CalendarVersion(
                    version=_CALENDAR,
                    known_at=self.starts_at - _STEP,
                    origin=DataOrigin.FIXTURE,
                    sessions=tuple(
                        MarketSession(
                            asset=asset,
                            source_id=source,
                            starts_at=self.starts_at,
                            ends_at=self.ends_at,
                            state=SessionState.OPEN,
                        )
                        for asset, source, _ in _INPUTS
                    ),
                ),
            )
        )


def synthetic_replay_cohort(starts_at: datetime) -> ReplayCohort:
    """Generate a separate fixed 30-minute fixture, with no shared market/holdout observations."""
    start = as_utc(starts_at)
    rows = []
    for i, wobble in enumerate(_PRICE_PATH):
        observed = start + i * _STEP
        prices = (10_050 + wobble, 50_100 + 2 * i, 3_070 + i // 2)
        for (asset, source, unit), price in zip(_INPUTS, prices, strict=True):
            key = f"{source}:{utc_iso(observed)}"
            rows.append(
                Observation(
                    asset=asset,
                    source_id=source,
                    event_key=key,
                    revision=1,
                    event_at=observed,
                    ingested_at=observed,
                    available_at=observed,
                    basis=AvailabilityBasis.LIVE_OBSERVED,
                    raw_value=Decimal(price),
                    raw_unit=unit,
                    payload_hash=_sha(canonical_json((key, price, unit.value))),
                    quality=Quality.VALID,
                    kind=QuoteKind.QUOTE,
                    origin=DataOrigin.FIXTURE,
                )
            )
    return ReplayCohort(start, tuple(rows))


@dataclass(frozen=True, slots=True)
class _Binding:
    experiment: CatBoostVariant
    features: tuple[str, ...]
    scaler: TemperatureScaler
    dataset_id: str
    split_sha256: str
    model_sha256: str
    calibration_fit_sha256: str
    last_label_available: datetime
    holdout_last: datetime
    tolerance: timedelta
    embargo: timedelta


def _digest_field(obj: dict[str, object], field: str) -> str:
    value = obj.get(field)
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise FixtureReplayError(f"missing checksum-pinned {field}")
    return value


def _stamp(obj: dict[str, object], field: str) -> datetime:
    value = obj.get(field)
    try:
        if isinstance(value, str):
            stamp = as_utc(datetime.fromisoformat(value))
            if utc_iso(stamp) == value:
                return stamp
    except ValueError:
        pass
    raise FixtureReplayError(f"missing canonical UTC {field}")


def _read_binding(bundle: FixtureReplayBundle) -> _Binding:
    try:
        report = calibration._read_report(
            bundle.calibration_report_bytes, bundle.calibration_report_sha256
        )
    except calibration.FixtureCalibrationError as exc:
        raise FixtureReplayError(
            "calibration receipt is missing, noncanonical or tampered"
        ) from exc
    raw_experiment = report.get("experiment")
    if not isinstance(raw_experiment, str) or raw_experiment not in calibration._CORE_EXPERIMENTS:
        raise FixtureReplayError("fixture core replay supports only E01 or E02 receipts")
    experiment = CatBoostVariant(raw_experiment)
    if (
        type(report.get("schema_version")) is not int
        or report["schema_version"] != 1
        or report.get("data_mode") != "FIXTURE"
        or report.get("status") != "RESEARCH_ONLY"
        or report.get("publication_mode") != "COLLECT_ONLY"
        or report.get("suite") != "core"
        or report.get("calibration_scored") is not True
        or report.get("holdout_scored") is not False
        or report.get("holdout_payload_consumed_by_harness") is not False
        or report.get("admitted") is not False
        or report.get("market_claim_permitted") is not False
        or report.get("model_artifact_written") is not False
        or report.get("calibration_harness_sha256")
        != calibration._file_sha("deepnull.training", "calibrate_fixture.py")
        or report.get("calibration_implementation_sha256")
        != calibration._file_sha("deepnull.models", "calibration.py")
        or report.get("dependencies") != bench._dependencies()
    ):
        raise FixtureReplayError(
            "expected a verified native, research-only fixture calibration receipt"
        )
    model_sha = _digest_field(report, "model_sha256")
    size = report.get("native_model_bytes")
    if (
        type(bundle.cbm_bytes) is not bytes
        or type(size) is not int
        or not 1 <= size <= 64 * 1024 * 1024
        or len(bundle.cbm_bytes) != size
        or not hmac.compare_digest(_sha(bundle.cbm_bytes), model_sha)
    ):
        raise FixtureReplayError("missing or tampered pinned native fixture model")
    manifest = report.get("calibration")
    cal_sha = _digest_field(report, "calibration_fit_sha256")
    data_sha, split_sha = _digest_field(report, "dataset_id"), _digest_field(report, "split_sha256")
    if (
        not isinstance(manifest, dict)
        or not hmac.compare_digest(_sha(canonical_json(manifest)), cal_sha)
        or manifest.get("schema") != "deepnull.temperature-scaling.v2"
        or manifest.get("data_mode") != "FIXTURE"
        or manifest.get("class_order") != [d.value for d in Direction]
        or manifest.get("model_sha256") != model_sha
        or manifest.get("dataset_sha256") != data_sha
        or manifest.get("split_sha256") != split_sha
        or manifest.get("min_per_class") != calibration._MIN_FIXTURE_SUPPORT_PER_CLASS
        or manifest.get("method") != "bounded-convex-temperature-scaling"
    ):
        raise FixtureReplayError(
            "pinned calibrator does not match the fixture model, split and dataset"
        )
    inverse = manifest.get("inverse_temperature")
    embargo = manifest.get("embargo_minutes")
    tolerance = report.get("target_tolerance_seconds")
    fields = report.get("model_features")
    try:
        if (
            type(inverse) not in (int, float)
            or type(tolerance) is not int
            or not 0 <= tolerance <= 300
            or type(embargo) is not int
            or not 60 + tolerance / 60 <= embargo <= 120
            or not isinstance(fields, list)
            or not fields
            or any(not isinstance(x, str) for x in fields)
        ):
            raise ValueError("unsupported fixture recipe, grid or calibration payload")
        assert isinstance(inverse, (int, float))
        scaler = TemperatureScaler(inverse)
    except (TypeError, ValueError) as exc:
        raise FixtureReplayError("unsupported fixture recipe or calibrator") from exc
    label_time = _stamp(manifest, "latest_label_available_at")
    first, last = _stamp(manifest, "holdout_start_exclusive"), _stamp(report, "sealed_holdout_last")
    matured_span, embargo_span = timedelta(seconds=tolerance), timedelta(minutes=embargo)
    if not (
        _stamp(manifest, "calibration_last") + HORIZON + matured_span <= label_time
        and label_time + embargo_span < first <= last
    ):
        raise FixtureReplayError(
            "calibration label evidence and sealed holdout chronology disagree"
        )
    return _Binding(
        experiment,
        tuple(fields),
        scaler,
        data_sha,
        split_sha,
        model_sha,
        cal_sha,
        label_time,
        last,
        matured_span,
        embargo_span,
    )


@dataclass(frozen=True, slots=True)
class FixtureReplayRecord:
    report_bytes: bytes
    origin: LabelOrigin
    cohort_start: datetime

    @property
    def sha256(self) -> str:
        return _sha(self.report_bytes)


def replay_fixture(
    bundle: FixtureReplayBundle,
    cohort: ReplayCohort,
    *,
    as_of: datetime,
    code_commit: str,
) -> FixtureReplayRecord:
    """Return a research replay record only, rebasing knowledge to its synthetic event timeline."""
    if not bench._REV.fullmatch(code_commit):
        raise FixtureReplayError("replay requires a pinned code commit SHA")
    binding = _read_binding(bundle)
    cutoff = as_utc(as_of)
    model_ready = binding.last_label_available + binding.embargo
    untouched_until = binding.holdout_last + HORIZON + binding.tolerance
    if cohort.starts_at <= max(model_ready, untouched_until):
        raise FixtureReplayError(
            "replay history must be distinct and later than calibration and sealed holdout"
        )
    if not cohort.starts_at <= cutoff < cohort.ends_at or (cutoff - cohort.starts_at) % _STEP:
        raise FixtureReplayError(
            "requested replay origin is not on its separate 30-minute fixture grid"
        )
    label_policy = LabelPolicy(
        source_id=_INPUTS[0][1],
        calendar_source_id=_INPUTS[0][1],
        origin=DataOrigin.FIXTURE,
        version="fixture-replay-label-v1",
        base_max_age=timedelta(minutes=1),
        tolerance=binding.tolerance,
        lateness=timedelta(minutes=1),
    )
    calendar = cohort.calendar
    origin = decide_label_origin(
        cohort.observations, as_of=cutoff, calendar=calendar, policy=label_policy
    )
    requirements = tuple(
        QuoteRequirement(asset=asset, source_id=source, max_age=timedelta(minutes=1))
        for asset, source, _ in _INPUTS
    )
    snapshot = build_market_snapshot(
        cohort.observations,
        requirements,
        as_of=cutoff,
        calendar=calendar,
        grid_minutes=30,
        origin=DataOrigin.FIXTURE,
    )
    vector = snapshot.vector()
    recipe = next(
        r for r in bench._recipes(tuple(vector)) if r.experiment == binding.experiment.value
    )
    if recipe.fields != binding.features:
        raise FixtureReplayError(
            "replay feature names or order do not match the checked native recipe"
        )
    if any(p.event_at > cutoff or p.available_at > cutoff for p in snapshot.provenance):
        raise FixtureReplayError("replay snapshot included evidence not knowable at cutoff")
    blockers = set[Reason]()
    if origin.reason is not None:
        blockers.add(_ORIGIN_REASONS.get(origin.reason, Reason.MODEL_INVALID))
    if vector.get("gold_price") is None:
        blockers.add(Reason.STALE_GOLD)
    if vector.get("usd_price") is None:
        blockers.add(Reason.STALE_FX)
    if binding.experiment is CatBoostVariant.CROSS_MARKET and vector.get("xau_price") is None:
        blockers.add(Reason.FEATURE_SCHEMA_MISMATCH)
    reasons = [reason.value for reason in Reason if reason in blockers]
    probabilities = None
    confidence = None
    if not reasons:
        columns = tuple(FeatureColumn(name, bench._family(name)) for name in recipe.fields)
        matrix = FeatureMatrix(columns, (tuple(vector[name] for name in recipe.fields),))
        native = load_native(
            bundle.cbm_bytes,
            expected_sha256=binding.model_sha256,
            schema=columns,
            variant=binding.experiment,
        )
        (logits,) = native.predict_logits(matrix)
        calibrated = binding.scaler.apply(logits)
        confidence = calibrated.confidence
        probabilities = dict(
            zip((d.value.lower() for d in Direction), calibrated.values(), strict=True)
        )
    result = canonical_json(
        {
            "schema": "deepnull.fixture-replay.v1",
            "issuance_kind": "REPLAY",
            "data_mode": "FIXTURE",
            "publication_mode": "COLLECT_ONLY",
            "status": "NO_SIGNAL" if reasons else "RESEARCH_ONLY",
            "active": False,
            "admitted": False,
            "market_claim_permitted": False,
            "direction": None,
            "simulated_time": True,
            "dataset_id": binding.dataset_id,
            "split_sha256": binding.split_sha256,
            "model_sha256": binding.model_sha256,
            "calibration_fit_sha256": binding.calibration_fit_sha256,
            "calibration_report_sha256": bundle.calibration_report_sha256,
            "code_commit": code_commit,
            "replay_implementation_sha256": calibration._file_sha(
                "deepnull.training", "replay_fixture.py"
            ),
            "feature_implementation_sha256": calibration._file_sha(
                "deepnull.features", "builder.py"
            ),
            "snapshot_sha256": snapshot.snapshot_sha256,
            "feature_version": snapshot.feature_version,
            "latest_calibration_label_available_at": utc_iso(binding.last_label_available),
            "simulated_model_ready_at": utc_iso(model_ready),
            "untouched_holdout_through": utc_iso(untouched_until),
            "cohort_start": utc_iso(cohort.starts_at),
            "as_of": utc_iso(cutoff),
            "simulated_issued_at": utc_iso(cutoff),
            "target_at": utc_iso(origin.target_at),
            "outcome_matures_at": utc_iso(origin.matures_at),
            "grid_minutes": 30,
            "base_price_irr": format(origin.base.price, "f") if origin.base is not None else None,
            "base_quote_sha256": origin.base.payload_hash if origin.base is not None else None,
            "probabilities": probabilities,
            "confidence": confidence,
            "reasons": reasons,
        }
    )
    return FixtureReplayRecord(result, origin, cohort.starts_at)


def resolve_fixture_replay(
    record: FixtureReplayRecord,
    cohort: ReplayCohort,
    *,
    checked_at: datetime,
    previous: LabelOutcome | None = None,
) -> LabelOutcome:
    """Resolve separately without touching the probability record, or return PENDING/UNRESOLVED."""
    if (
        record.cohort_start != cohort.starts_at
        or record.origin.policy.source_id != _INPUTS[0][1]
        or record.origin.policy.origin is not DataOrigin.FIXTURE
    ):
        raise FixtureReplayError("outcome resolver needs the same isolated replay cohort")
    if type(record.report_bytes) is not bytes or not 1 <= len(record.report_bytes) <= 8192:
        raise FixtureReplayError("invalid frozen replay record")
    try:
        report = json.loads(record.report_bytes)
        canonical = canonical_json(report)
    except (ValueError, RecursionError) as exc:
        raise FixtureReplayError("invalid frozen replay record") from exc
    base = record.origin.base
    expected = {
        "issuance_kind": "REPLAY",
        "data_mode": "FIXTURE",
        "active": False,
        "cohort_start": utc_iso(cohort.starts_at),
        "as_of": utc_iso(record.origin.as_of),
        "target_at": utc_iso(record.origin.target_at),
        "outcome_matures_at": utc_iso(record.origin.matures_at),
        "base_quote_sha256": base.payload_hash if base is not None else None,
        "base_price_irr": format(base.price, "f") if base is not None else None,
    }
    if (
        canonical != record.report_bytes
        or not isinstance(report, dict)
        or any(report.get(k) != v for k, v in expected.items())
    ):
        raise FixtureReplayError("replay record no longer matches its frozen outcome origin")
    return resolve_label(
        record.origin,
        cohort.observations,
        now=checked_at,
        calendar=cohort.calendar,
        previous=previous,
    )
