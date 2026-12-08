"""Synthetic timing metadata only: no market data, trained model or holdout evaluation."""

import hashlib
import itertools
import json
from collections.abc import Iterator, Mapping
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta, timezone

import pytest
from hypothesis import given
from hypothesis import strategies as st

from deepnull.training.splits import SplitPolicy, freeze_splits

BASE = datetime(2026, 1, 1, tzinfo=UTC)
DATASET = hashlib.sha256(b"explicitly synthetic calendar fixture").hexdigest()
MINUTE = timedelta(minutes=1)


def grid(count: int, step: int = 30) -> list[datetime]:
    return [BASE + MINUTE * i * step for i in range(count)]


def resolved(origins: list[datetime]) -> dict[datetime, datetime]:
    return {t: t + 65 * MINUTE for t in origins}


def build(origins: list[datetime], metadata: Mapping[datetime, datetime], **kwargs):
    return freeze_splits(
        origins, dataset_sha256=DATASET, data_mode="FIXTURE", label_available_at=metadata, **kwargs
    )


def test_five_folds_refit_calibration_and_sealed_tail():
    ts = grid(
        200, 30
    )  # 130 dev, 30 calibration, 40 sealed; two near origins and two late labels excluded
    plan = build(ts, resolved(ts))
    assert len(plan.folds) == 5
    assert plan.holdout.count == 40
    assert (plan.holdout.first, plan.holdout.last) == (ts[160], ts[199])
    assert plan.calibration.origins == tuple(ts[130:156])
    assert (plan.calibration.embargoed, plan.calibration.late) == (2, 2)
    assert plan.final_fit.origins == tuple(ts[:126])
    assert plan.folds[0].train.origins == tuple(ts[:17])
    assert plan.folds[0].validation.origins == tuple(ts[21:39])
    assert plan.folds[-1].validation.boundary == ts[130]
    manifest = json.loads(plan.manifest_bytes())
    assert manifest["schema"] == "deepnull.temporal-split.v2"
    assert manifest["label_availability_rule"] == "strictly-before-next-boundary-minus-embargo"
    assert manifest["class_order"] == ["UP", "FLAT", "DOWN"]
    assert manifest["data_mode"] == "FIXTURE"
    assert set(manifest["sealed_holdout"]) == {"count", "first", "last", "origins_sha256"}
    assert manifest["calibration"]["raw_count"] == 30
    assert manifest["calibration"]["last_to_boundary_us"] == 150 * 60 * 1_000_000
    assert plan.sha256 == hashlib.sha256(plan.manifest_bytes()).hexdigest()
    with pytest.raises(FrozenInstanceError):
        plan.holdout.count = 0


class GuardedMetadata(Mapping[datetime, datetime]):
    def __init__(self, cutoff: datetime, available: dict[datetime, datetime]):
        self.cutoff = cutoff
        self.available = available

    def __getitem__(self, key: datetime) -> datetime:
        assert key < self.cutoff, "final outcome metadata accessed"
        return self.available[key]

    def __iter__(self) -> Iterator[datetime]:
        raise AssertionError("metadata enumeration could open final outcomes")

    def __len__(self) -> int:
        raise AssertionError("length must not depend on holdout resolutions")


def test_no_peek_into_holdout_even_to_choose_boundaries_or_compute_digests():
    ts = grid(200)
    m = resolved(ts[:160])
    guarded = build(ts, GuardedMetadata(ts[160], m))
    # Corrupt even the types of withheld inputs; they must never be validated or consulted.
    polluted = m | {ts[199]: object(), ts[160]: None}
    assert guarded.manifest_bytes() == build(ts, polluted).manifest_bytes()


def test_equality_overlap_and_late_revisions_purged_not_moved_or_imputed():
    ts = grid(1000, 5)
    meta = resolved(ts)
    next_start = ts[650]
    assert ts[637] + 65 * MINUTE == next_start
    meta[ts[601]] = next_start  # resolved exactly at start: cannot have fitted before it
    meta[ts[602]] = next_start + MINUTE
    del meta[ts[603]]
    p = build(ts, meta).final_fit
    assert (p.late, p.unresolved, p.embargoed) == (15, 1, 13)
    assert ts[623] == p.origins[-1]
    assert not set(ts[601:604]) & set(p.origins)
    assert ts[637] not in p.origins
    # An entire dataset with an unresolved calibration block must fail, not shift the holdout.
    with pytest.raises(ValueError, match="empty chronological partition"):
        build(ts, {t: v for t, v in meta.items() if t < next_start})


@pytest.mark.parametrize("boundary_index", [650, 800])
def test_exact_release_embargo_excludes_equality_but_allows_one_microsecond_earlier(
    boundary_index: int,
):
    ts = grid(1000, 5)
    holdout = ts[800]
    meta = resolved(ts[:800])
    boundary = ts[boundary_index]
    before, exact, after = ts[boundary_index - 61 : boundary_index - 58]
    label_cutoff = boundary - 65 * MINUTE
    one_us = timedelta(microseconds=1)
    meta.update({before: label_cutoff - one_us, exact: label_cutoff, after: label_cutoff + one_us})
    # Origin purge stays independent even if there is no label at that origin.
    del meta[ts[boundary_index - 13]]
    original = build(ts, GuardedMetadata(holdout, resolved(ts[:800])))
    revised = build(ts, GuardedMetadata(holdout, meta))
    field = "calibration" if boundary_index == 800 else "final_fit"
    previous, actual = getattr(original, field), getattr(revised, field)
    assert before in actual.origins and exact not in actual.origins and after not in actual.origins
    assert actual.late == previous.late + 2
    assert actual.embargoed == previous.embargoed and actual.unresolved == previous.unresolved
    assert revised.holdout == original.holdout


def test_conservative_late_correction_affects_only_usable_folds():
    ts = grid(200)
    meta = resolved(ts)
    original = build(ts, meta)
    revised = build(ts, meta | {ts[4]: ts[60]})
    assert original.sha256 != revised.sha256
    assert ts[4] in original.folds[0].train.origins
    assert ts[4] not in revised.folds[0].train.origins
    assert ts[4] in revised.folds[-1].train.origins
    assert revised.calibration == original.calibration
    assert revised.holdout == original.holdout


def test_order_timezone_and_seal_binding():
    ts = grid(201)
    meta = resolved(ts)
    plan = build(ts, meta)
    assert plan.holdout.count == 41
    offset = timezone(timedelta(hours=3, minutes=30))
    alternate = [t.astimezone(offset) for t in reversed(ts)]
    assert (
        build(alternate, dict(reversed(list(meta.items())))).manifest_bytes()
        == plan.manifest_bytes()
    )
    assert replace(plan, dataset_sha256="1" * 64).sha256 != plan.sha256
    assert build(ts, meta, policy=SplitPolicy(embargo_minutes=66)).sha256 != plan.sha256
    # No volatile created_at. Changing even an INTERIOR sealed origin alters the commitment,
    # without reading any holdout label values or changing the dev schedule.
    other = ts.copy()
    other[-3] += MINUTE
    altered = build(other, meta)
    assert altered.folds == plan.folds and altered.calibration == plan.calibration
    assert altered.holdout.origins_sha256 != plan.holdout.origins_sha256


@pytest.mark.parametrize("n", [0, 1, 4, 8])
def test_tiny_snapshot_fails_before_any_reads(n):
    with pytest.raises(ValueError, match="insufficient eligible origins"):
        build(grid(n), GuardedMetadata(BASE, {}))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"folds": 1},
        {"folds": True},
        {"folds": 21},
        {"calibration_percent": 0},
        {"holdout_percent": 100},
        {"embargo_minutes": 64},
        {"embargo_minutes": 10**40},
        {"tolerance_minutes": -1},
        {"tolerance_minutes": 6},
        {"holdout_percent": 20.0},
    ],
)
def test_invalid_policy(kwargs):
    with pytest.raises(ValueError):
        SplitPolicy(**kwargs)


def test_ambiguity_fails_closed():
    ts = grid(200)
    with pytest.raises(ValueError, match="duplicate"):
        build([*ts, BASE.astimezone(timezone(timedelta(hours=1)))], {})
    with pytest.raises(ValueError, match="timezone-aware"):
        build([BASE.replace(tzinfo=None)], {})
    with pytest.raises(ValueError, match="timezone-aware"):
        build(ts, {ts[0]: BASE.replace(tzinfo=None)})
    with pytest.raises(ValueError, match="predates"):
        build(ts, resolved(ts) | {ts[12]: ts[12] + 64 * MINUTE})
    with pytest.raises(ValueError, match="dataset mode"):
        freeze_splits(ts, dataset_sha256=DATASET, data_mode="MIXED", label_available_at={})
    with pytest.raises(ValueError, match="SHA-256"):
        freeze_splits(ts, dataset_sha256="unbound", data_mode="FIXTURE", label_available_at={})


@given(
    steps=st.lists(st.integers(10, 90), min_size=130, max_size=130),
    delays=st.lists(st.integers(0, 170), min_size=16, max_size=16),
    embargo=st.integers(65, 75),
)
def test_irregular_grid_no_train_or_validation_dependency_crosses_its_boundary(
    steps, delays, embargo
):
    ts = [BASE]
    for step in steps:
        ts.append(ts[-1] + step * MINUTE)
    # Keep a punctual anchor every sixth origin so *every* generated block has a
    # nonempty solution, even if all other revisions arrive several hours late.
    meta = {
        t: t + (65 + (delays[i % len(delays)] if i % 6 else 0)) * MINUTE for i, t in enumerate(ts)
    }
    policy = SplitPolicy(folds=3, embargo_minutes=embargo)
    plan = build(ts, meta, policy=policy)
    old: set[datetime] = set()
    validation: set[datetime] = set()
    for fold in plan.folds:
        train = set(fold.train.origins)
        assert old < train
        old = train
        assert not train.intersection(fold.validation.origins)
        assert not validation.intersection(fold.validation.origins)
        validation.update(fold.validation.origins)
        assert fold.train.boundary == fold.validation.raw_start
    assert validation <= set(plan.final_fit.origins)
    assert not validation.intersection(plan.calibration.origins)
    assert plan.final_fit.boundary == plan.calibration.raw_start
    assert plan.calibration.boundary == plan.holdout.first
    for p in (
        plan.final_fit,
        plan.calibration,
        *(f.train for f in plan.folds),
        *(f.validation for f in plan.folds),
    ):
        assert all(
            p.boundary - meta[t] > embargo * MINUTE
            and p.boundary - t > embargo * MINUTE
            and meta[t] - t >= 65 * MINUTE
            for t in p.origins
        )
        assert tuple(sorted(set(p.origins))) == p.origins


def test_unchanged_membership_binds_revision_timing_without_holdout_access():
    ts = grid(200)
    meta = resolved(ts)
    a = build(ts, meta)
    b = build(ts, meta | {ts[0]: meta[ts[0]] + MINUTE})
    assert a.folds == b.folds and a.calibration == b.calibration
    assert a.development_label_timing_sha256 != b.development_label_timing_sha256
    assert a.sha256 != b.sha256
    # Manifest size tracks number of partitions rather than number of disclosed origin strings.
    many = grid(5000, 5)
    manifest = build(many, resolved(many)).manifest_bytes()
    assert len(manifest) < 10_000


def test_unbounded_input_is_stopped_before_any_label_lookup():
    with pytest.raises(ValueError, match="row cap"):
        freeze_splits(
            itertools.repeat(BASE),
            dataset_sha256=DATASET,
            data_mode="FIXTURE",
            label_available_at=GuardedMetadata(BASE, {}),
        )


def test_early_calendar_large_embargo_does_not_underflow_timestamp():
    start = datetime.min.replace(tzinfo=UTC)
    ts = [start + 30 * MINUTE * i for i in range(200)]
    maximum_embargo = timedelta.max // MINUTE
    with pytest.raises(ValueError, match="empty chronological partition"):
        build(ts, resolved(ts), policy=SplitPolicy(embargo_minutes=maximum_embargo))
