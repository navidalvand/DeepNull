"""Bounded fixture replay of checked native models; no authentic artifacts or persistence."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256

import pytest
from hypothesis import given
from hypothesis import strategies as st

from deepnull.domain.assets import Asset
from deepnull.domain.forecast import Direction
from deepnull.domain.observations import DataOrigin
from deepnull.features.fixture_dataset import write_fixture_dataset
from deepnull.features.labels import OutcomeStatus
from deepnull.models.catboost import CatBoostVariant
from deepnull.storage.manifests import canonical_json
from deepnull.training import calibrate_fixture as calibration
from deepnull.training import replay_fixture as replay_harness
from deepnull.training.benchmark_fixture import run_fixture_benchmark
from deepnull.training.replay_fixture import (
    FixtureReplayError,
    prepare_fixture_replay_bundle,
    replay_fixture,
    resolve_fixture_replay,
    synthetic_replay_cohort,
)

_CODE = "a" * 40
_CODE_REPLAY = "b" * 40
_SESSION = datetime(2026, 1, 1, 8, tzinfo=UTC)
_CUTOFF = _SESSION + timedelta(hours=4)
_GOLD = Asset.GOLD_18K_IRR_PER_GRAM


def _hash(data: bytes) -> str:
    return sha256(data).hexdigest()


@pytest.fixture(scope="module")
def bundles(tmp_path_factory):
    pytest.importorskip("catboost")
    pytest.importorskip("polars")
    pytest.importorskip("sklearn")
    root = tmp_path_factory.mktemp("fixture-replay")
    dataset = write_fixture_dataset(root, _CODE)
    report = canonical_json(run_fixture_benchmark(root, dataset.dataset_id, code_commit=_CODE))
    return {
        variant: prepare_fixture_replay_bundle(
            root,
            dataset.dataset_id,
            benchmark_report=report,
            benchmark_sha256=_hash(report),
            experiment=variant,
            code_commit=_CODE,
        )
        for variant in (CatBoostVariant.GOLD_ONLY, CatBoostVariant.CROSS_MARKET)
    }


def _replay(bundle, cohort=None, *, as_of=_CUTOFF):
    return replay_fixture(
        bundle,
        synthetic_replay_cohort(_SESSION) if cohort is None else cohort,
        as_of=as_of,
        code_commit=_CODE_REPLAY,
    )


@pytest.mark.parametrize("variant", [CatBoostVariant.GOLD_ONLY, CatBoostVariant.CROSS_MARKET])
def test_exact_pinned_bundle_replay_no_original_dataset_or_model_fit(bundles, monkeypatch, variant):
    b = bundles[variant]
    for name in ("_calibrate_fixture_native", "read_verified_dataset", "fit_catboost"):
        monkeypatch.setattr(
            calibration,
            name,
            lambda *a, **kw: pytest.fail("replay tried to fit or read original dataset"),
        )
    record = _replay(b)
    doc = json.loads(record.report_bytes)
    assert _replay(b).report_bytes == record.report_bytes and record.sha256 == _hash(
        record.report_bytes
    )
    assert (doc["data_mode"], doc["issuance_kind"], doc["status"], doc["publication_mode"]) == (
        "FIXTURE",
        "REPLAY",
        "RESEARCH_ONLY",
        "COLLECT_ONLY",
    )
    assert all(not doc[k] for k in ("active", "admitted", "market_claim_permitted"))
    assert doc["direction"] is None and doc["simulated_time"] is True
    assert sum(doc["probabilities"].values()) == pytest.approx(1.0)
    assert doc["model_sha256"] == _hash(b.cbm_bytes) and doc["calibration_report_sha256"] == _hash(
        b.calibration_report_bytes
    )
    assert doc["cohort_start"] > doc["untouched_holdout_through"]
    assert (
        doc["as_of"]
        > doc["simulated_model_ready_at"]
        > doc["latest_calibration_label_available_at"]
    )
    assert (
        record.origin.base.source_id == "fixture:replay:gold"
        and record.origin.base.event_at == _CUTOFF
    )
    assert record.origin.target_at - _CUTOFF == timedelta(minutes=60)


def test_future_quotes_late_prior_revisions_and_reordered_rows_cannot_affect_forecast(bundles):
    b = bundles[CatBoostVariant.CROSS_MARKET]
    cohort = synthetic_replay_cohort(_SESSION)
    current = tuple(r for r in cohort.observations if r.available_at <= _CUTOFF)
    base = _replay(b, replace(cohort, observations=current))
    future = [
        replace(
            r, raw_value=r.raw_value * 3, payload_hash=_hash((r.event_key + "wild future").encode())
        )
        for r in cohort.observations
        if r.available_at > _CUTOFF
    ]
    old_gold = base.origin.base
    late = replace(
        old_gold,
        revision=old_gold.revision + 1,
        raw_value=old_gold.raw_value * 4,
        ingested_at=_CUTOFF + timedelta(seconds=1),
        available_at=_CUTOFF + timedelta(seconds=1),
        payload_hash=_hash(b"future receipt for an old base observation"),
    )
    changed = replace(cohort, observations=tuple(reversed((*current, *future, late))))
    assert _replay(b, changed).report_bytes == base.report_bytes


def test_resolution_exact_target_tolerance_and_pending_not_flat(bundles):
    cohort = synthetic_replay_cohort(_SESSION)
    record = _replay(bundles[CatBoostVariant.GOLD_ONLY], cohort)
    target = record.origin.target_at
    matures = record.origin.matures_at
    assert matures - target == timedelta(minutes=6)
    # Quote exactly at the positive tolerance boundary; no exact-time gold quote.
    raw = next(r for r in cohort.observations if r.asset is _GOLD and r.event_at == target)
    moved_at = target + timedelta(minutes=5)
    moved = replace(
        raw,
        event_at=moved_at,
        ingested_at=moved_at,
        available_at=moved_at,
        payload_hash=_hash(b"moved synthetic gold quote"),
    )
    shifted = replace(
        cohort, observations=tuple(moved if r is raw else r for r in cohort.observations)
    )
    pending = resolve_fixture_replay(
        record, shifted, checked_at=matures - timedelta(microseconds=1)
    )
    assert (
        pending.status is OutcomeStatus.PENDING
        and pending.direction is None
        and pending.target is None
    )
    outcome = resolve_fixture_replay(record, shifted, checked_at=matures)
    assert outcome.status is OutcomeStatus.RESOLVED and outcome.target == moved
    assert outcome.horizon_error == timedelta(minutes=5) and outcome.revision == 1
    just_late = replace(
        moved,
        event_at=moved_at + timedelta(microseconds=1),
        ingested_at=moved_at + timedelta(microseconds=1),
        available_at=moved_at + timedelta(microseconds=1),
    )
    absent = replace(
        cohort, observations=tuple(just_late if r is raw else r for r in cohort.observations)
    )
    missing = resolve_fixture_replay(record, absent, checked_at=matures)
    assert (
        missing.status is OutcomeStatus.UNRESOLVED
        and missing.direction is None
        and missing.target is None
    )


def test_late_correction_is_separate_revision_and_never_updates_origin_or_record(bundles):
    cohort = synthetic_replay_cohort(_SESSION)
    record = _replay(bundles[CatBoostVariant.GOLD_ONLY], cohort)
    first = resolve_fixture_replay(record, cohort, checked_at=record.origin.matures_at)
    assert first.status is OutcomeStatus.RESOLVED
    received = record.origin.matures_at + timedelta(minutes=3)
    raw = first.target
    new = replace(
        raw,
        raw_value=record.origin.base.raw_value * Decimal("1.10"),
        revision=raw.revision + 1,
        ingested_at=received,
        available_at=received,
        payload_hash=_hash(b"after maturity synthetic correction"),
    )
    correction = replace(cohort, observations=(*cohort.observations, new))
    duplicate = resolve_fixture_replay(record, correction, checked_at=received)
    assert (
        duplicate.target == raw
    )  # cannot retroactively resolve first as if late revision were known
    amended = resolve_fixture_replay(record, correction, checked_at=received, previous=first)
    assert amended.revision == 2 and amended.target == new and amended.direction is Direction.UP
    assert amended.origin == first.origin == record.origin
    assert _replay(bundles[CatBoostVariant.GOLD_ONLY], correction).sha256 == record.sha256
    with pytest.raises(FixtureReplayError, match="same isolated"):
        resolve_fixture_replay(
            record, synthetic_replay_cohort(_SESSION + timedelta(days=1)), checked_at=received
        )


@pytest.mark.parametrize("which", ["gold", "fx", "closing"])
def test_missing_or_closed_is_not_inferred_or_flat(bundles, which, monkeypatch):
    cohort = synthetic_replay_cohort(_SESSION)
    from deepnull.training import replay_fixture as module

    monkeypatch.setattr(
        module, "load_native", lambda *_, **__: pytest.fail("invalid inputs reached model")
    )
    if which == "closing":
        record = _replay(
            bundles[CatBoostVariant.GOLD_ONLY], cohort, as_of=cohort.ends_at - timedelta(minutes=30)
        )
    else:
        asset = _GOLD if which == "gold" else Asset.USD_IRR_FREE
        missing = tuple(
            x for x in cohort.observations if x.event_at != _CUTOFF or x.asset is not asset
        )
        record = _replay(bundles[CatBoostVariant.GOLD_ONLY], replace(cohort, observations=missing))
    obj = json.loads(record.report_bytes)
    assert (
        obj["status"] == "NO_SIGNAL" and obj["direction"] is None and obj["probabilities"] is None
    )
    assert obj["reasons"]


def _amend(bundle, change):
    report = json.loads(bundle.calibration_report_bytes)
    change(report)
    raw = canonical_json(report)
    return replace(bundle, calibration_report_bytes=raw, calibration_report_sha256=_hash(raw))


@pytest.mark.parametrize(
    "key,value",
    [
        ("data_mode", "AUTHENTIC"),
        ("holdout_scored", True),
        ("admitted", True),
        ("publication_mode", "PUBLISHED"),
        ("dependencies", {}),
    ],
)
def test_tampered_receipt_never_becomes_a_real_model(bundles, key, value):
    b = bundles[CatBoostVariant.GOLD_ONLY]
    bad = _amend(b, lambda d: d.update({key: value}))
    with pytest.raises(FixtureReplayError, match="research-only fixture"):
        _replay(bad)


@pytest.mark.parametrize("experiment", ["E03", "E00", "e01", True])
def test_non_core_receipt_refused_before_dependencies_model_binding_or_load(
    bundles, monkeypatch, experiment
):
    b = bundles[CatBoostVariant.GOLD_ONLY]
    bad = _amend(b, lambda doc: doc.update(experiment=experiment))
    for name in ("load_native", "build_market_snapshot", "_digest_field"):
        monkeypatch.setattr(
            replay_harness,
            name,
            lambda *a, **k: pytest.fail("unsupported experiment reached replay"),
        )
    monkeypatch.setattr(
        replay_harness.bench,
        "_dependencies",
        lambda: pytest.fail("unsupported receipt reached dependencies"),
    )
    with pytest.raises(FixtureReplayError, match="supports only E01 or E02 receipts"):
        _replay(bad)


def test_checksum_and_calibration_linkage_fail_closed(bundles):
    b = bundles[CatBoostVariant.GOLD_ONLY]
    with pytest.raises(FixtureReplayError, match="receipt"):
        _replay(replace(b, calibration_report_bytes=b"{}"))
    with pytest.raises(FixtureReplayError, match="pinned native"):
        _replay(replace(b, cbm_bytes=b.cbm_bytes[:-1] + bytes([b.cbm_bytes[-1] ^ 1])))
    with pytest.raises(FixtureReplayError, match="pinned calibrator"):
        _replay(_amend(b, lambda doc: doc["calibration"].update({"model_sha256": "0" * 64})))
    with pytest.raises(FixtureReplayError, match="recipe"):
        _replay(
            _amend(b, lambda doc: doc.update(model_features=list(reversed(doc["model_features"]))))
        )


def test_replay_history_boundary_and_source_isolation(bundles):
    b = bundles[CatBoostVariant.GOLD_ONLY]
    last = datetime.fromisoformat(json.loads(b.calibration_report_bytes)["sealed_holdout_last"])
    for start in (last, last + timedelta(minutes=65)):
        with pytest.raises(FixtureReplayError, match="distinct and later"):
            _replay(b, synthetic_replay_cohort(start), as_of=start + timedelta(hours=4))
    with pytest.raises(FixtureReplayError, match="30-minute fixture grid"):
        _replay(b, as_of=_CUTOFF + timedelta(microseconds=1))
    cohort = synthetic_replay_cohort(_SESSION)
    q = cohort.observations[0]
    for adulterated in (
        replace(q, source_id="fixture:gold"),
        replace(q, source_id="observed:gold", origin=DataOrigin.OBSERVED),
    ):
        with pytest.raises(FixtureReplayError, match="dedicated replay quote scope"):
            replace(cohort, observations=(adulterated, *cohort.observations[1:]))


@given(st.integers(0, 100), st.integers(0, 100))
def test_synthetic_cohort_contains_no_observed_sources_even_for_different_dates(day, shift):
    start = _SESSION + timedelta(days=day, minutes=shift)
    cohort = synthetic_replay_cohort(start)
    assert all(
        q.origin is DataOrigin.FIXTURE
        and q.source_id.startswith("fixture:replay:")
        and start <= q.event_at < cohort.ends_at
        for q in cohort.observations
    )


def test_outcome_refuses_replaced_base_and_cutoff_even_if_cohort_matches(bundles):
    cohort = synthetic_replay_cohort(_SESSION)
    b = bundles[CatBoostVariant.GOLD_ONLY]
    first = _replay(b, cohort)
    other = _replay(b, cohort, as_of=_CUTOFF + timedelta(minutes=30))
    with pytest.raises(FixtureReplayError, match="frozen outcome origin"):
        resolve_fixture_replay(
            replace(first, origin=other.origin), cohort, checked_at=other.origin.matures_at
        )


def test_pinned_code_required_and_cross_market_reports_missing_xau(bundles):
    cohort = synthetic_replay_cohort(_SESSION)
    b = bundles[CatBoostVariant.CROSS_MARKET]
    with pytest.raises(FixtureReplayError, match="pinned code"):
        replay_fixture(b, cohort, as_of=_CUTOFF, code_commit="HEAD")
    without_xau = replace(
        cohort,
        observations=tuple(
            r for r in cohort.observations if r.asset is not Asset.XAUUSD_USD_PER_TROY_OZ
        ),
    )
    obj = json.loads(_replay(b, without_xau).report_bytes)
    assert obj["reasons"] == ["FEATURE_SCHEMA_MISMATCH"] and obj["confidence"] is None


@pytest.mark.parametrize("bad", [b"", b"{", b"{}", b"{" * 9000])
def test_outcome_refuses_malformed_frozen_receipt(bundles, bad):
    record = _replay(bundles[CatBoostVariant.GOLD_ONLY])
    cohort = synthetic_replay_cohort(_SESSION)
    with pytest.raises(FixtureReplayError, match=r"invalid frozen|frozen outcome origin"):
        resolve_fixture_replay(
            replace(record, report_bytes=bad), cohort, checked_at=record.origin.matures_at
        )
