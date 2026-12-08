"""Synthetic state table: not real data, registry writes, activation or market signals."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from uuid import UUID

import pytest
from hypothesis import given
from hypothesis import strategies as st

from deepnull.domain.assets import Asset, Unit
from deepnull.domain.forecast import Direction, ForecastStatus, PublicationMode, Reason
from deepnull.domain.observations import (
    AvailabilityBasis,
    DataOrigin,
    Observation,
    Quality,
    QuoteKind,
)
from deepnull.features.calendar import CalendarVersion, MarketCalendar, MarketSession, SessionState
from deepnull.policy.quality import (
    ActiveBundle,
    Admission,
    DriftState,
    FeatureCommitment,
    Fence,
    GateContext,
    InferenceResult,
    OptionalInput,
    QualityPolicy,
    SlotCommitment,
    VerifiedCadence,
    calendar_revision_sha256,
    choose_bundle,
    evaluate_candidate,
)

T = datetime(2026, 1, 2, 8, tzinfo=UTC)
SEC = timedelta(seconds=1)


def h(s: str) -> str:
    return sha256(s.encode()).hexdigest()


def policy(**kwargs) -> QualityPolicy:
    fields = dict(
        grid_minutes=5,
        gold_source="test-gold",
        fx_source="test-fx",
        gold_max_age=300 * SEC,
        fx_max_age=300 * SEC,
        freshness_policy_sha256=h("source"),
    )
    fields.update(kwargs)
    if (
        "cadence" not in kwargs
        and fields["grid_minutes"] in (5, 10, 15, 30, 60)
        and type(fields["grid_minutes"]) is int
    ):
        fields["cadence"] = VerifiedCadence(
            grid_minutes=fields["grid_minutes"], anchor=T, approval_sha256=h("phase")
        )
    return QualityPolicy(**fields)


def quote(gold: bool, **kwargs) -> Observation:
    fields = dict(
        asset=Asset.GOLD_18K_IRR_PER_GRAM if gold else Asset.USD_IRR_FREE,
        raw_unit=Unit.IRR_PER_GRAM if gold else Unit.IRR_PER_USD,
        source_id="test-gold" if gold else "test-fx",
        event_key=str(gold),
        revision=1,
        event_at=T - SEC,
        ingested_at=T,
        available_at=T,
        basis=AvailabilityBasis.LIVE_OBSERVED,
        raw_value=Decimal(100 if gold else 1000),
        payload_hash=h(str(gold)),
        quality=Quality.VALID,
        kind=QuoteKind.QUOTE,
        origin=DataOrigin.OBSERVED,
    )
    return Observation(**(fields | kwargs))


def bundle(p: QualityPolicy, name: str = "primary", **kwargs) -> ActiveBundle:
    fields = dict(
        bundle_sha256=h(name),
        feature_schema_sha256=h(name + "schema"),
        calibration_sha256=h(name + "calibration"),
        review_sha256=h(name + "review"),
        policy_sha256=p.sha256,
        generation=2,
        grid_minutes=p.grid_minutes,
        integrity_verified=True,
        calibration_validated=True,
        admission=Admission.APPROVED,
        origin=DataOrigin.OBSERVED,
    )
    return ActiveBundle(**(fields | kwargs))


def calendar(
    *,
    origin=DataOrigin.OBSERVED,
    state=SessionState.OPEN,
    ends_at=T + 7200 * SEC,
    known_at=T - SEC,
    scope=None,
) -> MarketCalendar:
    session = MarketSession(
        asset=Asset.GOLD_18K_IRR_PER_GRAM,
        source_id=scope,
        starts_at=T - 3600 * SEC,
        ends_at=ends_at,
        state=state,
    )
    return MarketCalendar(
        (
            CalendarVersion(
                version=f"calendar-{state}", known_at=known_at, sessions=(session,), origin=origin
            ),
        )
    )


def context(p: QualityPolicy, **kwargs) -> GateContext:
    fields = dict(
        as_of=T,
        mode=PublicationMode.PUBLISHED,
        mode_generation=4,
        origin=DataOrigin.OBSERVED,
        calendar=calendar(),
        gold=quote(True),
        fx=quote(False),
        primary=bundle(p),
        drift=DriftState.CLEAR,
        source_conflict=False,
        unit_mismatch=False,
    )
    fields.update(kwargs)
    cohort = fields["origin"]
    cal = fields["calendar"]
    version = cal.asof(fields["as_of"], origin=cohort) if cal is not None else None
    if "approved_calendar_sha256" not in kwargs and version is not None:
        fields["approved_calendar_sha256"] = calendar_revision_sha256(version)
    if "slot" not in kwargs and p.cadence is not None:
        fields["slot"] = SlotCommitment(
            slot_id=UUID(int=7),
            as_of=fields["as_of"],
            generation=1,
            cadence_sha256=p.cadence.sha256,
        )
    return GateContext(**fields)


def candidate(p: QualityPolicy, ctx: GateContext, probs: object = (0.65, 0.325, 0.025)):
    selection = choose_bundle(ctx, p)
    assert selection.bundle is not None and selection.fence is not None, selection.reasons
    features = FeatureCommitment(
        as_of=ctx.as_of,
        schema_sha256=selection.bundle.feature_schema_sha256,
        calendar_sha256=selection.fence.calendar_sha256,
        slot_sha256=selection.fence.slot_sha256,
        snapshot_sha256=h("snapshot"),
        complete=True,
    )
    result = InferenceResult(
        fence=selection.fence,
        features=features,
        completed_at=T + SEC,
        calibration_sha256=selection.bundle.calibration_sha256,
        probabilities=probs,
    )
    return features, result


def decide(p, ctx, features=None, result=None, issued=T + 2 * SEC, checked=T + 3 * SEC):
    return evaluate_candidate(
        ctx, p, features=features, result=result, issued_at=issued, checked_at=checked
    )


def test_exact_threshold_and_deadline_and_freshness_endpoints():
    p = policy(min_margin=Decimal("0.10"), min_probability=Decimal("0.55"))
    ctx = context(
        p,
        gold=replace(quote(True), event_at=T - 300 * SEC),
        fx=replace(quote(False), event_at=T - 300 * SEC),
    )
    feat, result = candidate(p, ctx, (0.0, 0.55, 0.45))
    d = decide(p, ctx, feat, result, issued=T + 30 * SEC, checked=T + 30 * SEC)
    assert d.status is ForecastStatus.SIGNAL and d.direction is Direction.FLAT
    assert d.confidence == 0.55 and not d.reasons
    d = decide(
        p, ctx, feat, result, issued=T + 30 * SEC, checked=T + 30 * SEC + timedelta(microseconds=1)
    )
    assert d.status is ForecastStatus.NO_SIGNAL and d.reasons == (Reason.DEADLINE_EXCEEDED,)
    assert d.confidence is None and d.direction is None


@pytest.mark.parametrize(
    "mode,status",
    [
        (PublicationMode.RESEARCH, ForecastStatus.RESEARCH_ONLY),
        (PublicationMode.SHADOW, ForecastStatus.RESEARCH_ONLY),
        (PublicationMode.PUBLISHED, ForecastStatus.SIGNAL),
    ],
)
def test_candidate_only_mode_scopes(mode, status):
    p = policy()
    ctx = context(p, mode=mode)
    d = decide(p, ctx, *candidate(p, ctx, (0.05, 0.05, 0.90)))
    assert d.status is status and d.confidence == 0.9
    assert d.direction is (Direction.DOWN if mode is PublicationMode.PUBLISHED else None)


@pytest.mark.parametrize(
    "mode,reason",
    [
        (PublicationMode.PAUSED, Reason.PAUSED),
        (PublicationMode.COLLECT_ONLY, Reason.NO_APPROVED_MODEL),
    ],
)
def test_non_inference_modes_are_hard_abstentions(mode, reason):
    p = policy()
    ctx = context(p)
    feat, r = candidate(p, ctx)
    d = decide(p, replace(ctx, mode=mode), feat, r)
    assert d.status is ForecastStatus.NO_SIGNAL and d.probabilities is None and reason in d.reasons


@pytest.mark.parametrize("status", [Admission.RESEARCH, Admission.SHADOW])
def test_published_requires_approved_bundle(status):
    p = policy()
    assert choose_bundle(context(p, primary=bundle(p, admission=status)), p).reasons == (
        Reason.NO_APPROVED_MODEL,
    )


def test_fixture_can_be_research_but_not_shadow_or_published():
    p = policy(gold_source="fixture:gold", fx_source="fixture:fx")
    origin = DataOrigin.FIXTURE
    ctx = context(
        p,
        origin=origin,
        calendar=calendar(origin=origin),
        gold=quote(True, origin=origin, source_id=p.gold_source),
        fx=quote(False, origin=origin, source_id=p.fx_source),
        primary=bundle(p, origin=origin),
        mode=PublicationMode.RESEARCH,
    )
    assert decide(p, ctx, *candidate(p, ctx)).status is ForecastStatus.RESEARCH_ONLY
    for mode in PublicationMode.SHADOW, PublicationMode.PUBLISHED:
        assert decide(p, replace(ctx, mode=mode)).reasons == (Reason.NO_APPROVED_MODEL,)
    # The causal observation boundary now rejects this relabeling before the
    # policy sees it. A context-only relabel must also fail the quote gate.
    for row in (ctx.gold, ctx.fx):
        assert row is not None
        with pytest.raises(ValueError, match="fixture source namespace"):
            replace(row, origin=DataOrigin.OBSERVED)
    marked_observed = replace(
        ctx,
        mode=PublicationMode.PUBLISHED,
        origin=DataOrigin.OBSERVED,
        calendar=calendar(),
        approved_calendar_sha256=calendar_revision_sha256(calendar().versions[0]),
        primary=bundle(p),
    )
    assert decide(p, marked_observed).reasons == (Reason.STALE_GOLD, Reason.STALE_FX)


@pytest.mark.parametrize(
    "change,reason",
    [
        (dict(mode_generation=5), Reason.MODEL_INVALID),
        (dict(mode=PublicationMode.SHADOW), Reason.MODEL_INVALID),
        (dict(primary=None), Reason.NO_APPROVED_MODEL),
        (dict(drift=DriftState.SEVERE), Reason.DRIFT),
        (dict(drift=DriftState.UNKNOWN), Reason.DRIFT),
        (dict(gold=None), Reason.STALE_GOLD),
        (dict(fx=None), Reason.STALE_FX),
        (dict(source_conflict=True), Reason.SOURCE_CONFLICT),
        (dict(unit_mismatch=True), Reason.UNIT_MISMATCH),
    ],
)
def test_mutated_fence_or_failed_core_discard_probability(change, reason):
    p = policy()
    ctx = context(p)
    feat, result = candidate(p, ctx)
    d = decide(p, replace(ctx, **change), feat, result)
    assert d.status is ForecastStatus.NO_SIGNAL and reason in d.reasons and d.probabilities is None


@pytest.mark.parametrize(
    "change",
    [
        dict(generation=3),
        dict(bundle_sha256=h("rotated")),
        dict(policy_sha256=h("stale")),
        dict(calibration_sha256=h("rotated")),
        dict(integrity_verified=False),
        dict(calibration_validated=False),
        dict(grid_minutes=30),
    ],
)
def test_bundle_or_calibrator_changed_after_inference(change):
    p = policy()
    ctx = context(p)
    feat, result = candidate(p, ctx)
    now = replace(ctx, primary=replace(ctx.primary, **change))
    d = decide(p, now, feat, result)
    assert d.reasons == (Reason.MODEL_INVALID,) and d.probabilities is None


@pytest.mark.parametrize(
    "changed",
    [
        dict(event_at=T - 301 * SEC),
        dict(event_at=T + SEC),
        dict(available_at=T + SEC),
        dict(basis=AvailabilityBasis.UNKNOWN),
        dict(basis=AvailabilityBasis.CONSERVATIVE_ESTIMATE),
        dict(source_id="wrong"),
        dict(quality=Quality.QUARANTINED),
        dict(kind=QuoteKind.TRADE),
    ],
)
def test_stale_or_noncausal_gold_even_when_price_is_positive(changed):
    p = policy()
    ctx = context(p, gold=replace(quote(True), **changed))
    assert decide(p, ctx).reasons == (Reason.STALE_GOLD,)


def test_independent_market_fallback_uses_its_own_fence_snapshot_and_calibrator():
    p = policy()
    fallback = bundle(p, "fallback", generation=9)
    primary = bundle(p, optional_inputs=frozenset({OptionalInput.NEWS, OptionalInput.FOUNDATION}))
    available = context(
        p,
        primary=primary,
        market_fallback=fallback,
        fallback_drift=DriftState.CLEAR,
        optional_inputs=primary.optional_inputs,
    )
    orphaned = replace(available, optional_inputs=frozenset())
    chosen = choose_bundle(orphaned, p)
    assert chosen.fallback and chosen.bundle == fallback
    assert chosen.missing_optional == primary.optional_inputs
    assert chosen.fence.bundle_generation == 9
    assert decide(p, orphaned, *candidate(p, orphaned)).status is ForecastStatus.SIGNAL
    reused = decide(p, orphaned, *candidate(p, available))
    assert reused.reasons == (Reason.FEATURE_SCHEMA_MISMATCH, Reason.MODEL_INVALID)
    assert reused.probabilities is None
    inferred = candidate(p, orphaned)
    after_recovery = decide(p, available, *inferred)
    assert Reason.MODEL_INVALID in after_recovery.reasons
    changed_route = replace(orphaned, primary=replace(primary, generation=3))
    assert choose_bundle(changed_route, p).bundle == fallback
    assert decide(p, changed_route, *inferred).reasons == (Reason.MODEL_INVALID,)
    later_cutoff = replace(orphaned, as_of=T + SEC)
    assert decide(p, later_cutoff, *inferred).status is ForecastStatus.NO_SIGNAL


@pytest.mark.parametrize(
    "fallback_change",
    [
        None,
        dict(admission=Admission.SHADOW),
        dict(review_sha256=h("primaryreview")),
        dict(bundle_sha256=h("primary")),
        dict(calibration_sha256=h("primarycalibration")),
        dict(integrity_verified=False),
        dict(optional_inputs=frozenset({OptionalInput.NEWS})),
    ],
)
def test_unqualified_market_fallback_never_hides_optional_outage(fallback_change):
    p = policy()
    p1 = bundle(p, optional_inputs=frozenset({OptionalInput.NEWS}))
    fallback = bundle(p, "fallback", **fallback_change) if fallback_change is not None else None
    ctx = context(p, primary=p1, market_fallback=fallback, fallback_drift=DriftState.CLEAR)
    assert choose_bundle(ctx, p).reasons == (Reason.NEWS_UNAVAILABLE,)


def test_no_fallback_for_core_failure_or_corrupt_primary_or_policy_disabled():
    p = policy(allow_validated_market_only=False)
    ctx = context(
        p,
        primary=bundle(p, optional_inputs=frozenset({OptionalInput.NEWS})),
        market_fallback=bundle(p, "safe"),
        fallback_drift=DriftState.CLEAR,
    )
    assert choose_bundle(ctx, p).reasons == (Reason.NEWS_UNAVAILABLE,)
    p = policy()
    ctx = context(
        p,
        primary=bundle(p, optional_inputs=frozenset({OptionalInput.NEWS})),
        market_fallback=bundle(p, "safe"),
        fallback_drift=DriftState.CLEAR,
    )
    assert choose_bundle(replace(ctx, fx=None), p).reasons == (
        Reason.STALE_FX,
        Reason.NEWS_UNAVAILABLE,
    )
    assert choose_bundle(
        replace(ctx, primary=replace(ctx.primary, integrity_verified=False)), p
    ).reasons == (Reason.MODEL_INVALID, Reason.NEWS_UNAVAILABLE)
    assert choose_bundle(replace(ctx, fallback_drift=DriftState.UNKNOWN), p).reasons == (
        Reason.NEWS_UNAVAILABLE,
        Reason.DRIFT,
    )


def test_all_applicable_preflight_reasons_are_canonically_ordered():
    p = policy()
    ctx = context(
        p,
        primary=bundle(p, optional_inputs=frozenset(OptionalInput)),
        calendar=None,
        gold=quote(True, quality=Quality.CONFLICT),
        fx=None,
        unit_mismatch=True,
        drift=DriftState.SEVERE,
    )
    d = decide(p, ctx, issued=T + 900 * SEC, checked=T + 900 * SEC)
    assert d.reasons == (
        Reason.SESSION_UNKNOWN,
        Reason.STALE_GOLD,
        Reason.STALE_FX,
        Reason.SOURCE_CONFLICT,
        Reason.UNIT_MISMATCH,
        Reason.MODEL_INVALID,
        Reason.NEWS_UNAVAILABLE,
        Reason.DRIFT,
        Reason.DEADLINE_EXCEEDED,
    )


@pytest.mark.parametrize(
    "state,reason",
    [
        (SessionState.CLOSED, Reason.MARKET_CLOSED),
        (SessionState.UNKNOWN, Reason.SESSION_UNKNOWN),
        (SessionState.OPEN, Reason.SESSION_UNKNOWN),
    ],
)
def test_unknown_or_closed_calendar_does_not_infer(state, reason):
    p = policy()
    assert decide(
        p, context(p, calendar=calendar(state=state) if state is not SessionState.OPEN else None)
    ).reasons == (reason,)


def test_target_on_half_open_session_end_is_closed():
    p = policy()
    ctx = context(p)
    assert decide(p, replace(ctx, calendar=calendar(ends_at=T + 3600 * SEC))).reasons == (
        Reason.MARKET_CLOSED,
    )


@pytest.mark.parametrize(
    "issued,checked",
    [(T - SEC, T), (T + SEC, T), (T + 3600 * SEC, T + 3600 * SEC), (T + SEC, T + 3600 * SEC)],
)
def test_bad_clock_order_or_expiry_drops_even_valid_p(issued, checked):
    p = policy()
    ctx = context(p)
    features, result = candidate(p, ctx)
    d = decide(p, ctx, features, result, issued, checked)
    assert Reason.DEADLINE_EXCEEDED in d.reasons and d.probabilities is None


@pytest.mark.parametrize(
    "p_bad",
    [
        None,
        [],
        (1, 0),
        (1, 0, 0, 0),
        (True, 0, 0),
        (float("inf"), 0, 0),
        (float("nan"), 0, 0),
        (0.1, 0.2, 0.3),
        (1, -1, 1),
    ],
)
def test_invalid_probabilities_are_omitted_not_renormalized(p_bad):
    p = policy()
    ctx = context(p)
    d = decide(p, ctx, *candidate(p, ctx, p_bad))
    assert d.reasons == (Reason.MODEL_INVALID,) and d.probabilities is None


@pytest.mark.parametrize(
    "scores,reasons",
    [
        ((0.45, 0.41, 0.14), (Reason.LOW_CONFIDENCE, Reason.LOW_MARGIN)),
        ((0.6, 0.3, 0.1), (Reason.LOW_CONFIDENCE,)),
        ((0.5, 0.5, 0), (Reason.LOW_MARGIN,)),
    ],
)
def test_low_threshold_and_tie_may_keep_valid_p_without_direction(scores, reasons):
    p = policy(min_probability=Decimal("0.50" if scores[0] == 0.5 else "0.65"))
    ctx = context(p)
    d = decide(p, ctx, *candidate(p, ctx, scores))
    assert d.reasons == reasons and d.direction is None and d.confidence == max(scores)


def test_absent_incomplete_or_wrong_timing_and_snapshot():
    p = policy()
    ctx = context(p)
    f, r = candidate(p, ctx)
    for wrong in (
        None,
        replace(f, complete=False),
        replace(f, as_of=T + SEC),
        replace(f, schema_sha256=h("other")),
    ):
        assert Reason.FEATURE_SCHEMA_MISMATCH in decide(p, ctx, wrong, r).reasons
    for wrong in (
        None,
        replace(r, features=replace(f, snapshot_sha256=h("other"))),
        replace(r, completed_at=T - SEC),
        replace(r, completed_at=T + 3 * SEC),
    ):
        assert Reason.MODEL_INVALID in decide(p, ctx, f, wrong).reasons


@given(st.integers(0, 100), st.integers(0, 100), st.sampled_from(tuple(PublicationMode)))
def test_only_unique_argmax_above_thresholds_in_published_mode_can_be_a_signal(a, b, mode):
    p = policy()
    second = min(100 - a, b)
    weights = [a, second, 100 - a - second]
    ctx = context(p, mode=mode)
    ordered = sorted(weights, reverse=True)
    if mode in (PublicationMode.PAUSED, PublicationMode.COLLECT_ONLY):
        assert decide(p, ctx).status is ForecastStatus.NO_SIGNAL
        return
    d = decide(p, ctx, *candidate(p, ctx, tuple(w / 100 for w in weights)))
    assert (d.status is ForecastStatus.SIGNAL) == (
        mode is PublicationMode.PUBLISHED and ordered[0] >= 65 and ordered[0] - ordered[1] >= 10
    )
    if d.status is ForecastStatus.SIGNAL:
        assert d.direction is tuple(Direction)[weights.index(max(weights))]
    else:
        assert d.direction is None


def test_utc_offsets_have_identical_policy_outputs():
    p = policy()
    ctx = context(p)
    f, r = candidate(p, ctx)
    alt = timezone(timedelta(hours=3, minutes=30))
    assert decide(p, ctx, f, r) == decide(
        p, replace(ctx, as_of=T.astimezone(alt)), replace(f, as_of=T.astimezone(alt)), r
    )


@pytest.mark.parametrize(
    "kw",
    [
        dict(grid_minutes=True),
        dict(grid_minutes=7),
        dict(gold_source=" "),
        dict(calendar_source_id="other"),
        dict(freshness_policy_sha256="unbound"),
        dict(gold_max_age=timedelta(days=2)),
        dict(gold_max_age=301 * SEC),
        dict(max_issuance_delay=61 * SEC),
        dict(min_probability=Decimal("nan")),
        dict(min_margin=1.1),
        dict(allow_validated_market_only=1),
    ],
)
def test_unpinned_or_invalid_policy_config(kw):
    with pytest.raises(ValueError):
        policy(**kw)


def test_malformed_evidence_fails_before_eligibility_decision():
    p = policy()
    ctx = context(p)
    f, r = candidate(p, ctx)
    bad = [
        (ctx, dict(mode="PUBLISHED")),
        (ctx, dict(drift="CLEAR")),
        (ctx, dict(unit_mismatch=None)),
        (ctx, dict(optional_inputs=frozenset({"NEWS"}))),
        (ctx.primary, dict(review_sha256="x")),
        (ctx.primary, dict(generation=True)),
        (ctx.primary, dict(grid_minutes=33)),
        (ctx.primary, dict(origin="OBSERVED")),
        (ctx.primary, dict(optional_inputs={OptionalInput.NEWS})),
        (ctx.primary, dict(optional_inputs=frozenset({"NEWS"}))),
        (ctx.primary, dict(integrity_verified=1)),
        (r.fence, dict(mode_generation=-1)),
        (f, dict(complete=None)),
        (f, dict(snapshot_sha256="x")),
    ]
    for row, replacement in bad:
        with pytest.raises(ValueError):
            replace(row, **replacement)
    with pytest.raises(ValueError):
        Fence(
            mode=PublicationMode.SHADOW,
            mode_generation=0,
            bundle_generation=0,
            bundle_sha256="x",
            primary_generation=0,
            primary_sha256=h("primary"),
            calendar_sha256=h("calendar"),
            slot_sha256=h("slot"),
        )


def test_calendar_wrong_origin_scope_or_future_version_cannot_authorize():
    p = policy()
    ctx = context(p)
    features, result = candidate(p, ctx)
    for wrong in (
        calendar(origin=DataOrigin.FIXTURE),
        calendar(known_at=T + SEC),
        calendar(scope="other"),
    ):
        assert decide(p, replace(ctx, calendar=wrong), features, result).reasons == (
            Reason.SESSION_UNKNOWN,
        )
    later = calendar(known_at=T + 2 * SEC, state=SessionState.CLOSED)
    corrected = MarketCalendar(ctx.calendar.versions + later.versions)
    closed = decide(p, replace(ctx, calendar=corrected), features, result)
    assert closed.reasons == (Reason.MARKET_CLOSED,) and closed.probabilities is None


def test_early_availability_or_future_ingestion_cannot_authorize_live_quote():
    p = policy()
    inverted = quote(True, ingested_at=T - 3 * SEC, available_at=T - 2 * SEC, event_at=T - SEC)
    assert decide(p, context(p, gold=inverted)).reasons == (Reason.STALE_GOLD,)
    later = quote(True, basis=AvailabilityBasis.PROVIDER_RELEASE, ingested_at=T + SEC)
    assert decide(p, context(p, gold=later)).reasons == (Reason.STALE_GOLD,)
    research = context(p, mode=PublicationMode.RESEARCH, gold=later)
    assert decide(p, research, *candidate(p, research)).status is ForecastStatus.RESEARCH_ONLY


def test_wrong_bundle_cohort_and_foundation_only_outage_are_hard_blocks():
    p = policy()
    ctx = context(p, primary=bundle(p, origin=DataOrigin.FIXTURE))
    assert choose_bundle(ctx, p).reasons == (Reason.NO_APPROVED_MODEL,)
    tsfm = bundle(p, optional_inputs=frozenset({OptionalInput.FOUNDATION}))
    assert choose_bundle(replace(ctx, primary=tsfm), p).reasons == (Reason.MODEL_INVALID,)


def test_early_provider_release_availability_cannot_be_used_live_even_if_receipt_before_cutoff():
    p = policy()
    backdated = quote(
        True,
        basis=AvailabilityBasis.PROVIDER_RELEASE,
        event_at=T - 30 * SEC,
        available_at=T - 20 * SEC,
        ingested_at=T - 5 * SEC,
    )
    for mode in PublicationMode.PUBLISHED, PublicationMode.SHADOW:
        ctx = context(p, mode=mode)
        f, r = candidate(p, ctx)
        d = decide(p, replace(ctx, gold=backdated), f, r)
        assert d.reasons == (Reason.STALE_GOLD,) and d.probabilities is None
    ctx = context(p, mode=PublicationMode.RESEARCH, gold=backdated, slot=None)
    assert decide(p, ctx, *candidate(p, ctx)).status is ForecastStatus.RESEARCH_ONLY


def test_slot_or_phase_evidence_absent_mismatched_or_changed_fails_closed():
    p = policy()
    ctx = context(p)
    features, result = candidate(p, ctx)
    assert decide(p, replace(ctx, slot=None), features, result).reasons == (
        Reason.FEATURE_SCHEMA_MISMATCH,
    )
    no_phase = policy(cadence=None)
    assert choose_bundle(context(no_phase), no_phase).reasons == (Reason.FEATURE_SCHEMA_MISMATCH,)
    for wrong in (replace(ctx.slot, as_of=T + SEC), replace(ctx.slot, cadence_sha256=h("other"))):
        assert (
            Reason.FEATURE_SCHEMA_MISMATCH
            in decide(p, replace(ctx, slot=wrong), features, result).reasons
        )
    for changed in (replace(ctx.slot, generation=2), replace(ctx.slot, slot_id=UUID(int=8))):
        d = decide(p, replace(ctx, slot=changed), features, result)
        assert d.reasons == (Reason.FEATURE_SCHEMA_MISMATCH, Reason.MODEL_INVALID)
    assert (
        decide(p, ctx, replace(features, slot_sha256=h("different")), result).probabilities is None
    )


def test_grid_phase_is_authenticated_and_not_a_naive_utc_minute_modulo():
    # A true 60-minute Tehran-native phase starting at local hour 00 has UTC :30 slots.
    shifted = T + 1800 * SEC
    p = policy(
        grid_minutes=60,
        cadence=VerifiedCadence(grid_minutes=60, anchor=shifted, approval_sha256=h("phase")),
    )
    calendar60 = calendar(ends_at=shifted + 3601 * SEC)

    def make(cutoff):
        trade_timestamps = dict(event_at=cutoff - SEC, ingested_at=cutoff, available_at=cutoff)
        return context(
            p,
            as_of=cutoff,
            calendar=calendar60,
            gold=quote(True, **trade_timestamps),
            fx=quote(False, **trade_timestamps),
        )

    good = make(shifted)
    features, inferred = candidate(p, good)
    d = decide(
        p,
        good,
        features,
        replace(inferred, completed_at=shifted + SEC),
        shifted + SEC,
        shifted + 2 * SEC,
    )
    assert d.status is ForecastStatus.SIGNAL
    for invalid in (T, shifted + timedelta(microseconds=1)):
        # Even with an internally consistent slot echo, one off-phase origin is not eligible.
        assert choose_bundle(make(invalid), p).reasons == (Reason.FEATURE_SCHEMA_MISMATCH,)
    adversarial = VerifiedCadence(
        grid_minutes=60, anchor=T, approval_sha256=p.cadence.approval_sha256
    )
    assert adversarial.sha256 != p.cadence.sha256
    forged = make(T)
    forged = replace(forged, slot=replace(forged.slot, cadence_sha256=adversarial.sha256))
    assert choose_bundle(forged, p).reasons == (Reason.FEATURE_SCHEMA_MISMATCH,)


def test_authenticated_calendar_digest_and_bundle_features_are_both_pinned():
    p = policy()
    ctx = context(p)
    features, result = candidate(p, ctx)
    assert decide(p, replace(ctx, approved_calendar_sha256=None), features, result).reasons == (
        Reason.SESSION_UNKNOWN,
    )
    original = ctx.calendar.versions[0]
    changed = replace(
        original,
        version="correction",
        sessions=(replace(original.sessions[0], starts_at=T - 3599 * SEC),),
    )
    assert decide(
        p, replace(ctx, calendar=MarketCalendar((changed,))), features, result
    ).reasons == (Reason.SESSION_UNKNOWN,)
    changed_ctx = replace(
        ctx,
        calendar=MarketCalendar((changed,)),
        approved_calendar_sha256=calendar_revision_sha256(changed),
    )
    d = decide(p, changed_ctx, features, result)
    assert (
        d.reasons == (Reason.FEATURE_SCHEMA_MISMATCH, Reason.MODEL_INVALID)
        and d.probabilities is None
    )
    changed_features, changed_result = candidate(p, changed_ctx)
    assert (
        decide(
            p, changed_ctx, replace(changed_features, calendar_sha256=h("stale")), changed_result
        ).status
        is ForecastStatus.NO_SIGNAL
    )
    # Same textual version/known time with modified content also changes the identity.
    assert calendar_revision_sha256(
        replace(changed, version=original.version)
    ) != calendar_revision_sha256(original)


def test_malformed_new_calendar_or_slot_evidence_rejected():
    p = policy()
    ctx = context(p)
    f, r = candidate(p, ctx)
    for row, replacement in [
        (ctx, dict(approved_calendar_sha256="x")),
        (p, dict(cadence=VerifiedCadence(grid_minutes=60, anchor=T, approval_sha256=h("phase")))),
        (p.cadence, dict(approval_sha256="x")),
        (p.cadence, dict(grid_minutes=6)),
        (ctx.slot, dict(slot_id=UUID(int=0))),
        (ctx.slot, dict(slot_id=None)),
        (ctx.slot, dict(generation=-1)),
        (ctx.slot, dict(cadence_sha256="x")),
        (f, dict(calendar_sha256="x")),
        (f, dict(slot_sha256="x")),
        (r.fence, dict(calendar_sha256="x")),
        (r.fence, dict(slot_sha256=None)),
    ]:
        with pytest.raises(ValueError):
            replace(row, **replacement)
