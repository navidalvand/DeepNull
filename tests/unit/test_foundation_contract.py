"""Synthetic TSFM input/artifact tests. No model runtime, downloads, or real prices."""

import io
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from typing import cast

import pytest

from deepnull.domain.assets import Asset, Unit, canonical_unit
from deepnull.domain.observations import (
    AvailabilityBasis,
    DataOrigin,
    Observation,
    Quality,
    QuoteKind,
)
from deepnull.models.foundation import (
    ArtifactRole,
    BarEvidence,
    CalendarFeature,
    CheckpointPointer,
    ChronosInput,
    FoundationError,
    InputEvidence,
    KnownCalendarValue,
    KronosInput,
    ObservedBar,
    QuantileFeature,
    StudyModel,
    VerifiedCheckpoint,
    VerifiedModelArtifacts,
    verify_checkpoint,
)

_SCOPE = InputEvidence(
    origin=DataOrigin.FIXTURE,
    dataset_sha256="1" * 64,
    calendar_sha256="2" * 64,
    source_ids=frozenset({"fixture:gold", "fixture:fx"}),
)
_CUTOFF = datetime(2026, 12, 8, 12, 1, tzinfo=UTC)
_LAST = _CUTOFF - timedelta(minutes=1)
_STEP = timedelta(minutes=30)
_GOLD = Asset.GOLD_18K_IRR_PER_GRAM
_FX = Asset.USD_IRR_FREE
_SAMPLE = b"synthetic-checksum-fixture-not-a-publisher-checkpoint"


def _pointer(
    model: StudyModel = StudyModel.CHRONOS_2, role: ArtifactRole = ArtifactRole.WEIGHTS
) -> CheckpointPointer:
    repo = {
        (StudyModel.CHRONOS_2, ArtifactRole.WEIGHTS): "amazon/chronos-2",
        (StudyModel.KRONOS_MINI, ArtifactRole.WEIGHTS): "NeoQuasar/Kronos-mini",
        (StudyModel.KRONOS_MINI, ArtifactRole.TOKENIZER): "NeoQuasar/Kronos-Tokenizer-2k",
    }[(model, role)]
    return CheckpointPointer(
        model=model,
        role=role,
        repository=repo,
        revision="a" * 40,
        license_id="Apache-2.0" if model is StudyModel.CHRONOS_2 else "MIT",
        expected_sha256=sha256(_SAMPLE).hexdigest(),
        size_bytes=len(_SAMPLE),
    )


def _point(at: datetime, asset: Asset = _GOLD) -> Observation:
    return Observation(
        asset=asset,
        source_id="fixture:gold" if asset is _GOLD else "fixture:fx",
        event_key=at.isoformat(),
        revision=1,
        event_at=at,
        ingested_at=at,
        available_at=at,
        basis=AvailabilityBasis.PROVIDER_RELEASE,
        raw_value=Decimal("101.3"),
        raw_unit=canonical_unit(asset),
        payload_hash="3" * 64,
        quality=Quality.VALID,
        kind=QuoteKind.QUOTE,
        origin=DataOrigin.FIXTURE,
    )


def _series(asset: Asset = _GOLD, last: datetime = _LAST) -> tuple[Observation, ...]:
    return tuple(_point(last - _STEP * n, asset) for n in (2, 1, 0))


def _calendar(seq: int, step: timedelta = _STEP) -> KnownCalendarValue:
    return KnownCalendarValue(
        feature=CalendarFeature.KNOWN_RELEASE,
        target_at=_LAST + step * seq,
        known_at=_LAST - timedelta(days=1),
        calendar_sha256=_SCOPE.calendar_sha256,
        value=1 if seq == 1 else 0,
    )


def _chronos() -> ChronosInput:
    return ChronosInput(
        evidence=_SCOPE,
        cutoff=_CUTOFF,
        grid_minutes=30,
        target_asset=_GOLD,
        series=(_series(), _series(_FX)),
        future_calendar=(_calendar(1), _calendar(2)),
    )


def _bar(end: datetime) -> ObservedBar:
    return ObservedBar(
        asset=_GOLD,
        unit=Unit.IRR_PER_GRAM,
        source_id="fixture:gold",
        origin=DataOrigin.FIXTURE,
        starts_at=end - _STEP,
        ends_at=end,
        available_at=end + timedelta(seconds=1),
        availability_basis=AvailabilityBasis.PROVIDER_RELEASE,
        evidence_kind=BarEvidence.FIXTURE_ONLY,
        evidence_sha256="c" * 64,
        open=Decimal("101.1"),
        high=Decimal("106.3"),
        low=Decimal("100.2"),
        close=Decimal("103.5"),
    )


def _kronos() -> KronosInput:
    return KronosInput(
        evidence=_SCOPE, cutoff=_CUTOFF, grid_minutes=30, bars=(_bar(_LAST - _STEP), _bar(_LAST))
    )


def test_publisher_pointer_not_treated_as_verified_weight_bytes() -> None:
    pointer = _pointer()
    assert not isinstance(pointer, VerifiedCheckpoint)
    actual = verify_checkpoint(pointer, io.BytesIO(_SAMPLE))
    assert actual.pointer is pointer
    assert actual.observed_sha256 == pointer.expected_sha256
    assert actual.observed_size_bytes == pointer.size_bytes
    assert VerifiedModelArtifacts(weights=actual).tokenizer is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("revision", "main"),
        ("revision", "95a9710"),
        ("repository", "relative/path"),
        ("license_id", "MIT"),
        ("expected_sha256", "short-hash"),
        ("size_bytes", 0),
        ("size_bytes", 1024**3 + 1),
    ],
)
def test_checkpoint_requires_full_pinned_metadata(field: str, value: object) -> None:
    with pytest.raises(FoundationError, match="unpinned checkpoint"):
        replace(_pointer(), **{field: value})


@pytest.mark.parametrize("bytes_", [_SAMPLE[:-1], _SAMPLE + b"x", b"x" + _SAMPLE[1:]])
def test_checkpoint_refuses_truncated_extra_or_tampered_bytes(bytes_: bytes) -> None:
    with pytest.raises(FoundationError, match=r"length mismatch|byte evidence"):
        verify_checkpoint(_pointer(), io.BytesIO(bytes_))


def test_checkpoint_reads_bounded_chunks_from_caller_owned_position() -> None:
    class ShortReader(io.BytesIO):
        def read(self, size: int = -1) -> bytes:
            assert 0 < size <= 1024**2
            return super().read(min(size, 65_536))

    content = b"z" * (1024**2 + 40)
    ptr = replace(_pointer(), size_bytes=len(content), expected_sha256=sha256(content).hexdigest())
    stream = ShortReader(b"prefix" + content)
    stream.seek(6)
    assert verify_checkpoint(ptr, stream).observed_size_bytes == len(content)
    assert not stream.closed
    stream.close()
    with pytest.raises(FoundationError, match="stream unavailable"):
        verify_checkpoint(ptr, stream)


def test_kronos_requires_verified_tokenizer_role_not_second_weights() -> None:
    weight = verify_checkpoint(_pointer(StudyModel.KRONOS_MINI), io.BytesIO(_SAMPLE))
    tokenizer = verify_checkpoint(
        _pointer(StudyModel.KRONOS_MINI, ArtifactRole.TOKENIZER), io.BytesIO(_SAMPLE)
    )
    assert VerifiedModelArtifacts(weights=weight, tokenizer=tokenizer).tokenizer == tokenizer
    for invalid in (None, weight):
        with pytest.raises(FoundationError, match="Tokenizer-2k"):
            VerifiedModelArtifacts(weights=weight, tokenizer=invalid)
    with pytest.raises(FoundationError, match="model weights"):
        VerifiedModelArtifacts(weights=tokenizer)
    chrono = verify_checkpoint(_pointer(), io.BytesIO(_SAMPLE))
    with pytest.raises(FoundationError, match="unexpected"):
        VerifiedModelArtifacts(weights=chrono, tokenizer=tokenizer)


def test_explicit_dataset_cohort_matches_source_names_and_manifests() -> None:
    assert _chronos().evidence.origin is DataOrigin.FIXTURE
    with pytest.raises(FoundationError, match="cohort"):
        replace(_SCOPE, origin=DataOrigin.OBSERVED)
    with pytest.raises(FoundationError, match="cohort"):
        replace(_SCOPE, dataset_sha256="wrong")
    with pytest.raises(FoundationError, match="cohort"):
        replace(_SCOPE, source_ids=frozenset({"another:source"}))


def test_chronos_past_target_covariates_share_regular_synchronized_grid() -> None:
    request = _chronos()
    assert request.target_asset == _GOLD
    assert request.cutoff == _CUTOFF
    assert request.series[0][-1].event_at == _LAST
    assert request.series[1][-1].asset == _FX
    assert len(request.future_calendar) == 2
    assert replace(request, future_calendar=tuple(reversed(request.future_calendar))) == request
    assert replace(request, future_calendar=()).future_calendar == ()
    with pytest.raises(FoundationError, match="fixed input cadence"):
        replace(request, grid_minutes=7)
    with pytest.raises(FoundationError, match="target first"):
        replace(request, series=tuple(reversed(request.series)))
    with pytest.raises(FoundationError, match="contiguous"):
        replace(request, series=((request.series[0][0], request.series[0][-1]),))
    with pytest.raises(FoundationError, match="contiguous"):
        replace(request, series=(tuple(reversed(request.series[0])),))
    with pytest.raises(FoundationError, match="exact target grid"):
        replace(request, series=(request.series[0], _series(_FX, _LAST - timedelta(minutes=1))))
    with pytest.raises(FoundationError, match="contiguous"):
        replace(request, cutoff=_CUTOFF + 3 * _STEP)


def test_chronos_rejects_late_unverified_or_cherry_picked_source_rows() -> None:
    request = _chronos()
    sample = request.series[0][-1]
    for replacement in (
        replace(sample, available_at=_CUTOFF + timedelta(seconds=1)),
        replace(sample, basis=AvailabilityBasis.CONSERVATIVE_ESTIMATE),
        replace(sample, quality=Quality.QUARANTINED),
        replace(sample, source_id="fixture:other"),
    ):
        with pytest.raises(FoundationError, match="mixed quote evidence"):
            replace(request, series=((*request.series[0][:-1], replacement),))


@pytest.mark.parametrize(
    ("action", "detail"),
    [
        ("late", "not known at cutoff"),
        ("missing", "missing step"),
        ("duplicate", "duplicate grid"),
        ("offgrid", "invalid or duplicate"),
        ("old_calendar", "not known at cutoff"),
        ("not_calendar", "not known at cutoff"),
    ],
)
def test_chronos_only_accepts_complete_future_calendar_known_as_of(
    action: str, detail: str
) -> None:
    base = _calendar(1)
    other = _calendar(2)
    updates = {
        "late": (replace(base, known_at=_CUTOFF + timedelta(seconds=1)), other),
        "missing": (base,),
        "duplicate": (base, base),
        "offgrid": (_calendar(1, timedelta(minutes=31)), other),
        "old_calendar": (replace(base, calendar_sha256="f" * 64), other),
        "not_calendar": (cast(KnownCalendarValue, object()), other),
    }
    with pytest.raises(FoundationError, match=detail):
        replace(_chronos(), future_calendar=updates[action])


def test_kronos_consolidated_complete_ohlc_without_fake_volume() -> None:
    sample = _kronos()
    assert sample.evidence.origin is DataOrigin.FIXTURE
    assert all(bar.volume is None for bar in sample.bars)
    assert not sample.has_observed_volume
    full = tuple(
        replace(bar, volume=Decimal("10.2"), volume_evidence_sha256="4" * 64) for bar in sample.bars
    )
    assert replace(sample, bars=full).has_observed_volume
    with pytest.raises(FoundationError, match="mixed Kronos"):
        replace(sample, bars=(sample.bars[0], full[1]))
    with pytest.raises(FoundationError, match="contiguous"):
        replace(sample, bars=(_bar(_LAST - 2 * _STEP), _bar(_LAST)))
    with pytest.raises(FoundationError, match="mixed Kronos"):
        replace(
            sample, bars=(sample.bars[0], replace(sample.bars[1], available_at=_CUTOFF + _STEP))
        )
    with pytest.raises(FoundationError, match="bounded ordered OHLC"):
        replace(sample, bars=())


@pytest.mark.parametrize(
    ("patches", "detail"),
    [
        ({"close": Decimal("109")}, "ordering"),
        ({"open": Decimal("NaN")}, "not valid canonical"),
        ({"low": Decimal("-1")}, "not valid canonical"),
        ({"unit": Unit.TMN_PER_GRAM}, "OHLC provenance"),
        ({"available_at": _LAST - _STEP}, "OHLC provenance"),
        ({"evidence_kind": BarEvidence.PROVIDER_OHLC}, "OHLC provenance"),
        ({"availability_basis": AvailabilityBasis.UNKNOWN}, "OHLC provenance"),
        ({"volume": Decimal(0)}, "its own observed evidence"),
        ({"volume_evidence_sha256": "3" * 64}, "absent volume"),
    ],
)
def test_kronos_never_substitutes_quote_only_inferred_or_badly_ordered_values(
    patches: dict[str, object], detail: str
) -> None:
    with pytest.raises(FoundationError, match=detail):
        replace(_bar(_LAST), **patches)


def test_quantiles_are_timestamped_typed_numeric_features_not_class_probabilities() -> None:
    example = QuantileFeature(
        model=StudyModel.CHRONOS_2,
        origin=DataOrigin.FIXTURE,
        weights_sha256=_pointer().expected_sha256,
        dataset_sha256=_SCOPE.dataset_sha256,
        as_of=_CUTOFF.astimezone(timezone(timedelta(hours=3.5))),
        target_at=_CUTOFF + timedelta(hours=1),
        available_at=_CUTOFF + timedelta(seconds=3),
        q10=Decimal("120"),
        q50=Decimal("130"),
        q90=Decimal("141"),
    )
    assert example.as_of == _CUTOFF and example.as_of.tzinfo is UTC
    assert not hasattr(example, "probabilities")
    for patches in (
        {"q10": Decimal("140")},
        {"q50": Decimal("Infinity")},
        {"target_at": _CUTOFF},
        {"available_at": _CUTOFF - timedelta(seconds=1)},
    ):
        with pytest.raises(FoundationError, match="quantile feature"):
            replace(example, **patches)


def test_import_does_not_import_optional_runtime_or_open_any_network() -> None:
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import deepnull.models.foundation; "
            "assert not {'torch','chronos','transformers','catboost','numpy'}.intersection(sys.modules)",
        ],
        check=True,
        timeout=10,
    )
