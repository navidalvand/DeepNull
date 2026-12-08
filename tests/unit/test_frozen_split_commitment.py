"""The versioned descriptor is a commitment, not an origin/label loader."""

import hashlib
import json
from collections.abc import Callable
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from test_registry_rehydrate import case as case
from test_registry_rehydrate import signers as signers
from test_registry_sidecars import _PrivateFiles
from test_registry_sidecars import evidence_store as evidence_store

from deepnull.operations.registry_sidecars import audit_registry_sidecars
from deepnull.storage.registry import _holdout_cohort
from deepnull.training.frozen_split_commitment import (
    FrozenSplitCommitmentRefused,
    offline_split_sha256,
    parse_frozen_split_commitment,
)
from deepnull.training.splits import FrozenSplits, SplitPolicy, freeze_splits

_DATASET = "d" * 64
_SAMPLE_START = datetime(2026, 2, 1, tzinfo=UTC)


def _hash(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _origins(count: int) -> tuple[datetime, ...]:
    return tuple(_SAMPLE_START + timedelta(days=i) for i in range(count))


def _fixture(folds: int = 5, *, tolerance: int = 5) -> FrozenSplits:
    orig = _origins(300)
    holdout = (len(orig) * 20 + 99) // 100
    return freeze_splits(
        orig,
        dataset_sha256=_DATASET,
        data_mode="FIXTURE",
        label_available_at={t: t + timedelta(minutes=66) for t in orig[:-holdout]},
        policy=SplitPolicy(folds=folds, tolerance_minutes=tolerance),
    )


@pytest.mark.parametrize(("folds", "tolerance"), [(2, 0), (5, 5), (20, 3)])
def test_canonical_producer_manifest_yields_only_digest_and_metadata(
    folds: int, tolerance: int
) -> None:
    actual = _fixture(folds, tolerance=tolerance)
    frozen = parse_frozen_split_commitment(
        actual.manifest_bytes(),
        expected_sha256=actual.sha256,
        expected_dataset_sha256=_DATASET,
        expected_mode="FIXTURE",
    )
    assert frozen.dataset_sha256 == actual.dataset_sha256
    assert frozen.data_mode == actual.data_mode
    assert frozen.policy == actual.policy
    assert frozen.holdout == actual.holdout
    assert frozen.verified_sha256 == actual.sha256
    assert offline_split_sha256(frozen) == offline_split_sha256(actual)
    assert not hasattr(frozen, "sha256")
    assert not hasattr(frozen, "manifest_bytes")
    assert not hasattr(frozen, "folds")
    assert not hasattr(frozen, "origins")
    with pytest.raises(FrozenInstanceError):
        frozen.verified_sha256 = "a" * 64  # type: ignore[misc]
    with pytest.raises(TypeError):
        replace(frozen, verified_sha256="a" * 64)


def test_only_authentic_mode_matches_private_scope_and_digest() -> None:
    actual = _fixture()
    raw = actual.manifest_bytes()
    with pytest.raises(FrozenSplitCommitmentRefused, match="pinned dataset/mode"):
        parse_frozen_split_commitment(
            raw,
            expected_sha256=actual.sha256,
            expected_dataset_sha256=_DATASET,
            expected_mode="AUTHENTIC",
        )
    with pytest.raises(FrozenSplitCommitmentRefused, match="pinned dataset/mode"):
        parse_frozen_split_commitment(
            raw,
            expected_sha256=actual.sha256,
            expected_dataset_sha256="a" * 64,
            expected_mode="FIXTURE",
        )
    with pytest.raises(FrozenSplitCommitmentRefused, match="pinned digest"):
        parse_frozen_split_commitment(
            raw, expected_sha256="a" * 64, expected_dataset_sha256=_DATASET, expected_mode="FIXTURE"
        )


@pytest.mark.parametrize(
    ("modify", "diagnostic"),
    [
        (lambda fields: fields.update(schema="deepnull.temporal-split.v1"), "split schema"),
        (lambda fields: fields.update(horizon_minutes=59), "split schema"),
        (lambda fields: fields.update(horizon_minutes=True), "exact integers"),
        (lambda fields: fields.update(class_order=["DOWN", "FLAT", "UP"]), "split schema"),
        (
            lambda fields: fields.update(label_availability_rule="event-at-is-enough"),
            "split schema",
        ),
        (lambda fields: fields.update(eligible_origins_sha256="a" * 63), "lowercase SHA-256"),
        (
            lambda fields: fields.update(pre_holdout_label_timing_sha256="b" * 65),
            "lowercase SHA-256",
        ),
        (lambda fields: fields.update(labels=[]), "unexpected fields"),
        (lambda fields: fields["policy"].update(tolerance_minutes=6), "policy is invalid"),
        (lambda fields: fields["policy"].update(embargo_minutes=64), "policy is invalid"),
        (lambda fields: fields["policy"].update(calibration_percent=True), "policy is invalid"),
        (lambda fields: fields["policy"].update(grid_minutes=30), "unexpected fields"),
        (lambda fields: fields["sealed_holdout"].update(count=1), "holdout count"),
        (lambda fields: fields["sealed_holdout"].update(count=0), "count is outside"),
        (lambda fields: fields["sealed_holdout"].update(count=61), "partition totals"),
        (lambda fields: fields["sealed_holdout"].update(count=True), "exact integers"),
        (
            lambda fields: fields["sealed_holdout"].update(origins_sha256="A" * 64),
            "lowercase SHA-256",
        ),
        (
            lambda fields: fields["sealed_holdout"].update(last=fields["sealed_holdout"]["first"]),
            "holdout count",
        ),
        (
            lambda fields: fields["sealed_holdout"].update(first="2026-02-01T00:00:00+00:00"),
            "canonical UTC",
        ),
        (lambda fields: fields["final_fit"].update(kept=300), "partition counts"),
        (lambda fields: fields["final_fit"].update(last_to_boundary_us=60), "partition counts"),
        (lambda fields: fields["calibration"].update(raw_count=151_000), "count is outside"),
        (lambda fields: fields["folds"].pop(), "wrong number"),
        (lambda fields: fields["folds"].reverse(), "expanding fold geometry"),
        (
            lambda fields: fields["folds"][0].update(train=fields["final_fit"]),
            "expanding fold geometry",
        ),
        (
            lambda fields: fields["folds"][0]["validation"].update(kept_origins_sha256="xyz"),
            "lowercase SHA-256",
        ),
    ],
)
def test_rehashed_malformed_shapes_policy_seals_and_counts_fail_closed(
    modify: Callable[[dict[str, Any]], object], diagnostic: str
) -> None:
    fields: dict[str, Any] = json.loads(_fixture().manifest_bytes())
    modify(fields)
    raw = _json(fields)
    with pytest.raises(FrozenSplitCommitmentRefused, match=diagnostic):
        parse_frozen_split_commitment(
            raw,
            expected_sha256=_hash(raw),
            expected_dataset_sha256=_DATASET,
            expected_mode="FIXTURE",
        )


@pytest.mark.parametrize(
    ("modify", "diagnostic"),
    [
        (lambda raw: b" " + raw, "not canonical"),
        (lambda raw: raw + b"\n", "not canonical"),
        (lambda raw: b'{"schema":"duplicate",' + raw[1:], "duplicate"),
        (lambda raw: raw.replace(b":60,", b":6e1,"), "non-integer"),
        (lambda raw: raw.replace(b":60,", b":NaN,"), "non-integer"),
        (lambda raw: raw.replace(b":60,", b":1000000000000000000000000,"), "wire bounds"),
        (lambda raw: b"\xff" + raw, "not canonical"),
        (lambda _: b"[" * 2000 + b"]" * 2000, "depth bound"),
        (lambda _: b"[]", "unexpected fields"),
        (lambda _: b"x" * (32 * 1024 + 1), "bounded"),
    ],
)
def test_even_pinned_bytes_must_be_exact_canonical_bounded_json(
    modify: Callable[[bytes], bytes], diagnostic: str
) -> None:
    raw = modify(_fixture().manifest_bytes())
    with pytest.raises(FrozenSplitCommitmentRefused, match=diagnostic):
        parse_frozen_split_commitment(
            raw,
            expected_sha256=_hash(raw),
            expected_dataset_sha256=_DATASET,
            expected_mode="FIXTURE",
        )


def test_metadata_only_authentic_shaped_sidecar_can_replay_but_not_write(
    evidence_store: _PrivateFiles,
) -> None:
    fixture = (
        evidence_store.case.split
    )  # synthetic exact-authentic-shaped commitment/ephemeral keys
    split = parse_frozen_split_commitment(
        fixture.manifest_bytes(),
        expected_sha256=evidence_store.snapshot.catalog.split_sha256,
        expected_dataset_sha256=evidence_store.snapshot.catalog.manifest.data_sha256,
        expected_mode="AUTHENTIC",
    )
    audit = audit_registry_sidecars(
        evidence_store.root,
        snapshot=evidence_store.snapshot,
        preregistration_receipt_sha256=evidence_store.case.final.preregistration.owner_receipt_sha256,
        frozen_split=split,
        prospective=evidence_store.case.evidence.prospective,
        trust=evidence_store.case.trust,
    )
    assert audit.replayed_head_sha256 == evidence_store.snapshot.approved_head_sha256
    assert audit.status == "REPLAY_VERIFIED_OFFLINE" and not audit.changed
    # Deliberately test the old writer's actual guard rather than editing its port.
    with pytest.raises(AttributeError, match="sha256"):
        _holdout_cohort(evidence_store.case.final, cast(FrozenSplits, split))


@pytest.mark.parametrize("where", ["later-fold", "final-fit"])
def test_rehashed_expanding_metadata_cannot_drop_previously_retained_origins(where: str) -> None:
    fields: dict[str, Any] = json.loads(_fixture().manifest_bytes())
    if where == "later-fold":
        previous = fields["folds"][0]
        edited = fields["folds"][1]["train"]
    else:
        previous = fields["folds"][-1]
        edited = fields["final_fit"]
    retained_floor = previous["train"]["kept"] + previous["validation"]["kept"]
    new_kept = retained_floor - 1
    edited["unresolved"] += edited["kept"] - new_kept
    edited["kept"] = new_kept
    raw = _json(fields)
    with pytest.raises(FrozenSplitCommitmentRefused, match="retained commitments"):
        parse_frozen_split_commitment(
            raw,
            expected_sha256=_hash(raw),
            expected_dataset_sha256=_DATASET,
            expected_mode="FIXTURE",
        )


def test_producer_with_missing_and_late_development_revisions_can_still_project() -> None:
    orig = tuple(_SAMPLE_START + timedelta(days=i + i // 7) for i in range(120))
    frozen = freeze_splits(
        orig,
        dataset_sha256=_DATASET,
        data_mode="FIXTURE",
        label_available_at={
            at: at + timedelta(days=3) if i % 11 == 0 else at + timedelta(minutes=64)
            for i, at in enumerate(orig[:96])
            if i % 7 != 0
        },
        policy=SplitPolicy(tolerance_minutes=2),
    )
    got = parse_frozen_split_commitment(
        frozen.manifest_bytes(),
        expected_sha256=frozen.sha256,
        expected_dataset_sha256=_DATASET,
        expected_mode="FIXTURE",
    )
    assert got.holdout == frozen.holdout and got.verified_sha256 == frozen.sha256
