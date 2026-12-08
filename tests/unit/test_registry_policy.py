"""Synthetic lifecycle evidence only; never reads any model holdout or shadow records."""

from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta, timezone
from hashlib import sha256

import pytest
from hypothesis import given
from hypothesis import strategies as st

from deepnull.domain.observations import DataOrigin
from deepnull.models.registry_policy import (
    Action,
    Actor,
    BundleHealth,
    BundleManifest,
    Command,
    OwnerApproval,
    Pointer,
    Preregistration,
    ProspectiveReport,
    RegistryRefused,
    Review,
    ReviewKind,
    Role,
    Scope,
    Stage,
    Track,
    admit_shadow,
    approve_candidate,
    end_candidate,
    pause_pointer,
    register_candidate,
    resume_pointer,
    rollback_pointer,
    select_pointer,
    validate_candidate,
)

T = datetime(2026, 1, 1, tzinfo=UTC)
DAY = timedelta(days=1)
SCOPE = Scope(grid_minutes=30, track=Track.MARKET_ONLY)
ENGINEER = Actor(subject="engineer", role=Role.ENGINEER)
REVIEWER = Actor(subject="reviewer", role=Role.REVIEWER)
OPERATOR = Actor(subject="operator", role=Role.OPERATOR)
OWNER = Actor(subject="owner", role=Role.OWNER)


def h(s):
    return sha256(s.encode()).hexdigest()


def command(actor, generation, days=50, **kwargs):
    name = dict(
        actor=actor, expected_generation=generation, at=T + days * DAY, reason_sha256=h("ticket")
    )
    return Command(**(name | kwargs))


def frozen(**kwargs):
    fields = dict(
        frozen_at=T,
        owner=OWNER,
        owner_receipt_sha256=h("prereg owner"),
        acceptance_sha256=h("criteria"),
        split_sha256=h("split"),
    )
    return Preregistration(**(fields | kwargs))


def manifest(plan, name="first", **kwargs):
    fields = dict(
        scope=SCOPE,
        origin=DataOrigin.OBSERVED,
        research_only=False,
        model_sha256=h("model " + name),
        feature_sha256=h("features"),
        calibration_sha256=h("calibration"),
        policy_sha256=h("fixed policy"),
        data_sha256=h("data"),
        preregistration_sha256=plan.sha256,
        build_sha256=h("code"),
    )
    return BundleManifest(**(fields | kwargs))


def candidate(name="first", plan=None, **kwargs):
    if plan is None:
        plan = frozen()
    return register_candidate(manifest(plan, name, **kwargs), plan, command(ENGINEER, 0, 1)).state


def review(c, kind=ReviewKind.HOLDOUT, **kwargs):
    fields = dict(
        reviewer=REVIEWER,
        kind=kind,
        bundle_sha256=c.manifest.sha256,
        report_sha256=h("report " + kind),
        input_sha256=c.manifest.holdout_input_sha256
        if kind is ReviewKind.HOLDOUT
        else h("unbound projection"),
        attestation_sha256=h("proof " + kind),
        created_at=T + (3 if kind is ReviewKind.HOLDOUT else 46) * DAY,
        reviewed_at=T + (4 if kind is ReviewKind.HOLDOUT else 48) * DAY,
        passed=True,
    )
    return Review(**(fields | kwargs))


def validated(c):
    return validate_candidate(c, review(c), command(REVIEWER, c.generation, 5)).state


def shadow(c):
    c = validated(c)
    return admit_shadow(c, command(OPERATOR, c.generation, 6)).state


def prospective(c, **kwargs):
    fields = dict(
        review=review(c, ReviewKind.PROSPECTIVE),
        shadow_ledger_sha256=h("ledger"),
        first_origin=T + 6 * DAY,
        last_matured_origin=T + 44 * DAY,
        eligible_sessions=32,
        eligible_origins=500,
        matured=350,
        nonoverlapping_matured=240,
    )
    projected = ProspectiveReport(**(fields | kwargs))
    return replace(
        projected, review=replace(projected.review, input_sha256=projected.projection_sha256)
    )


def owner_ok(c, p, **kwargs):
    fields = dict(
        owner=OWNER,
        bundle_sha256=c.manifest.sha256,
        prospective_sha256=p.sha256,
        receipt_sha256=h("permission"),
        at=T + 49 * DAY,
    )
    return OwnerApproval(**(fields | kwargs))


def approved(name="first", **kwargs):
    c = shadow(candidate(name, **kwargs))
    p = prospective(c)
    return approve_candidate(c, p, owner_ok(c, p), command(OWNER, c.generation)).state


def healthy(c, days=50, **kwargs):
    fields = dict(
        bundle_sha256=c.manifest.sha256,
        report_sha256=h("health"),
        checked_at=T + days * DAY,
        healthy=True,
    )
    return BundleHealth(**(fields | kwargs))


def test_full_state_progression_is_explicit_audited_and_immutable():
    plan = frozen()
    m = manifest(plan)
    states = [register_candidate(m, plan, command(ENGINEER, 0, 1))]
    c = states[-1].state
    states.append(validate_candidate(c, review(c), command(REVIEWER, 1, 5)))
    c = states[-1].state
    states.append(admit_shadow(c, command(OPERATOR, 2, 6)))
    c = states[-1].state
    p = prospective(c)
    states.append(approve_candidate(c, p, owner_ok(c, p), command(OWNER, 3)))
    assert [s.state.stage for s in states] == [
        Stage.CANDIDATE,
        Stage.VALIDATED,
        Stage.SHADOW,
        Stage.APPROVED,
    ]
    assert [s.event.action for s in states] == [
        Action.REGISTER,
        Action.VALIDATE,
        Action.ADMIT_SHADOW,
        Action.APPROVE,
    ]
    assert [s.state.generation for s in states] == list(range(1, 5))
    assert [s.event.before_sha256 for s in states] == [None, *(s.state.sha256 for s in states[:-1])]
    assert len({s.event.sha256 for s in states}) == 4
    assert all(s.event.after_sha256 == s.state.sha256 and s.state.manifest == m for s in states)
    assert states[-1].event.evidence_sha256 == states[-1].state.approval.sha256
    assert (
        end_candidate(
            states[-1].state, command(OWNER, 4), current_pointer=Pointer(scope=SCOPE, updated_at=T)
        ).state.stage
        is Stage.RETIRED
    )
    assert end_candidate(c, command(OPERATOR, 3)).state.stage is Stage.REJECTED
    with pytest.raises(FrozenInstanceError):
        c.stage = Stage.APPROVED


@pytest.mark.parametrize(
    "field",
    [
        "model_sha256",
        "feature_sha256",
        "calibration_sha256",
        "policy_sha256",
        "data_sha256",
        "preregistration_sha256",
        "build_sha256",
    ],
)
def test_whole_bundle_digest_binds_each_component(field):
    m = manifest(frozen())
    assert replace(m, **{field: h("different")}).sha256 != m.sha256


def test_canonical_time_and_hash_no_runtime_clock_or_data_dependencies():
    a = frozen()
    b = replace(a, frozen_at=T.astimezone(timezone(timedelta(hours=3, minutes=30))))
    assert a.sha256 == b.sha256
    c = candidate()
    v = validate_candidate(c, review(c), command(REVIEWER, 1, 5))
    assert v == validate_candidate(c, review(c), command(REVIEWER, 1, 5))
    assert (
        v.event.sha256
        != replace(v.event, command=command(REVIEWER, 1, 5, reason_sha256=h("other"))).sha256
    )


@pytest.mark.parametrize(
    "kw", [dict(research_only=True), dict(origin=DataOrigin.FIXTURE, research_only=True)]
)
def test_no_research_or_fixture_promotion(kw):
    c = candidate(**kw)
    with pytest.raises(RegistryRefused, match="research-only"):
        validate_candidate(c, review(c), command(REVIEWER, 1, 5))
    with pytest.raises(RegistryRefused, match="research-only"):
        admit_shadow(
            replace(c, stage=Stage.VALIDATED, holdout_review=review(c)), command(OPERATOR, 1, 6)
        )


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(bundle_sha256=h("other")),
        dict(input_sha256=h("wrong holdout data/split")),
        dict(reviewer=Actor(subject=ENGINEER.subject, role=Role.REVIEWER)),
        dict(reviewer=Actor(subject=OWNER.subject, role=Role.REVIEWER)),
        dict(created_at=T + DAY),
        dict(reviewed_at=T + 8 * DAY),
        dict(kind=ReviewKind.PROSPECTIVE),
    ],
)
def test_wrong_review_principal_binding_verdict_phase_or_time_fail(kwargs):
    c = candidate()
    bad = review(c, **kwargs)
    with pytest.raises(RegistryRefused):
        validate_candidate(c, bad, command(bad.reviewer, 1, 5))


def test_no_stage_skip_no_misbound_plan_no_terminal_reopen():
    c = candidate()
    with pytest.raises(RegistryRefused, match="preregistration"):
        register_candidate(
            c.manifest,
            replace(c.preregistration, acceptance_sha256=h("moved threshold")),
            command(ENGINEER, 0, 1),
        )
    with pytest.raises(RegistryRefused):
        admit_shadow(c, command(OPERATOR, 1, 6))
    p = prospective(c)
    with pytest.raises(RegistryRefused):
        approve_candidate(c, p, owner_ok(c, p), command(OWNER, 1))
    unbound = replace(c, preregistration=replace(c.preregistration, split_sha256=h("other split")))
    with pytest.raises(RegistryRefused, match="unbound preregistration"):
        validate_candidate(unbound, review(unbound), command(REVIEWER, 1, 5))
    rejected = end_candidate(c, command(OWNER, 1)).state
    with pytest.raises(RegistryRefused):
        end_candidate(rejected, command(OWNER, 2))
    with pytest.raises(RegistryRefused):
        validate_candidate(rejected, review(rejected), command(REVIEWER, 2))


@pytest.mark.parametrize(
    "kw",
    [
        dict(eligible_sessions=29),
        dict(nonoverlapping_matured=199),
        dict(first_origin=T + DAY),
        dict(reviewed_at=T + DAY * 51),
        dict(reuse=True),
    ],
)
def test_prospective_projection_cannot_override_prespecified_readiness(kw):
    c = shadow(candidate())
    opts = dict(kw)
    if "reviewed_at" in opts:
        opts["review"] = review(c, ReviewKind.PROSPECTIVE, reviewed_at=opts.pop("reviewed_at"))
    if opts.pop("reuse", False):
        opts["review"] = review(
            c, ReviewKind.PROSPECTIVE, report_sha256=c.holdout_review.report_sha256
        )
    p = prospective(c, **opts)
    with pytest.raises(RegistryRefused):
        approve_candidate(c, p, owner_ok(c, p), command(OWNER, 3))


def test_preregistered_larger_sample_cannot_be_replaced_with_v3_minimum():
    c = shadow(candidate(plan=frozen(min_eligible_sessions=70, min_nonoverlapping_matured=300)))
    p = prospective(c)
    with pytest.raises(RegistryRefused):
        approve_candidate(c, p, owner_ok(c, p), command(OWNER, 3))
    p = prospective(c, eligible_sessions=70, nonoverlapping_matured=300)
    assert approve_candidate(c, p, owner_ok(c, p), command(OWNER, 3)).state.stage is Stage.APPROVED


@pytest.mark.parametrize(
    "kw",
    [
        dict(bundle_sha256=h("other")),
        dict(prospective_sha256=h("old")),
        dict(receipt_sha256=h("prereg owner")),
        dict(owner=Actor(subject="other", role=Role.OWNER)),
        dict(at=T + 47 * DAY),
        dict(at=T + 51 * DAY),
    ],
)
def test_specific_post_review_owner_approval_is_nontransferable(kw):
    c = shadow(candidate())
    p = prospective(c)
    with pytest.raises(RegistryRefused):
        approve_candidate(c, p, owner_ok(c, p, **kw), command(OWNER, 3))


def test_atomic_pointer_plan_pause_rollback_and_deliberate_resume_only():
    first, second, other = approved(), approved("second"), approved("never selected")
    empty = Pointer(scope=SCOPE, updated_at=T)
    one = select_pointer(empty, first, healthy(first), command(OWNER, 0)).state
    assert one.paused and one.previous_approved_sha256 is None
    one = resume_pointer(one, first, healthy(first), command(OWNER, 1)).state
    assert not one.paused
    assert pause_pointer(one, command(OPERATOR, 2)).state.paused
    two = select_pointer(one, second, healthy(second), command(OWNER, 2)).state
    assert two.paused and two.previous_approved_sha256 == first.manifest.sha256
    assert two.generation == 3
    badcases = (
        other,
        replace(first, manifest=replace(first.manifest, calibration_sha256=h("tampered"))),
        end_candidate(first, command(OWNER, 4), current_pointer=two).state,
    )
    for wrong in badcases:
        with pytest.raises(RegistryRefused):
            rollback_pointer(two, wrong, healthy(wrong), command(OPERATOR, 3))
    reverted = rollback_pointer(two, first, healthy(first), command(OPERATOR, 3))
    assert reverted.event.action is Action.ROLLBACK
    assert reverted.event.candidate_guard_sha256 == first.sha256
    assert (
        reverted.event.before_sha256 == two.sha256
        and reverted.event.after_sha256 == reverted.state.sha256
    )
    assert reverted.state.paused and reverted.state.active_sha256 == first.manifest.sha256
    assert (
        reverted.state.previous_approved_sha256 is None
    )  # broken bundle never becomes an implicit rollback
    with pytest.raises(RegistryRefused, match="stale"):
        resume_pointer(reverted.state, first, healthy(first), command(OWNER, 3))
    with pytest.raises(RegistryRefused):
        resume_pointer(reverted.state, first, healthy(first), command(OPERATOR, 4))
    assert not resume_pointer(reverted.state, first, healthy(first), command(OWNER, 4)).state.paused


@pytest.mark.parametrize(
    "chosen,match",
    [
        ("health", "healthy"),
        ("different health identity", "healthy"),
        ("stale health", "healthy"),
        ("future health", "healthy"),
        ("wrong scope", "healthy"),
        ("unapproved", "healthy"),
        ("different owner", "owner"),
    ],
)
def test_pointer_health_scope_independent_approval_and_authorship(chosen, match):
    c = (
        approved(scope=Scope(grid_minutes=60, track=Track.AUGMENTED))
        if chosen == "wrong scope"
        else approved()
    )
    if chosen == "unapproved":
        c = replace(c, stage=Stage.SHADOW)
    checks = {
        "health": dict(healthy=False),
        "different health identity": dict(bundle_sha256=h("other")),
        "stale health": dict(checked_at=T + 50 * DAY - timedelta(minutes=5, microseconds=1)),
        "future health": dict(checked_at=T + 50 * DAY + timedelta(microseconds=1)),
    }
    health = healthy(c, **checks.get(chosen, {}))
    operator = (
        Actor(subject="not-approver", role=Role.OWNER) if chosen == "different owner" else OWNER
    )
    with pytest.raises(RegistryRefused, match=match):
        select_pointer(Pointer(scope=SCOPE, updated_at=T), c, health, command(operator, 0))


def test_repeat_or_nonpaused_or_different_bundle_commands_cannot_mutate_pointer():
    first, second = approved(), approved("second")
    initial = Pointer(scope=SCOPE, updated_at=T)
    one = select_pointer(initial, first, healthy(first), command(OWNER, 0)).state
    with pytest.raises(RegistryRefused):
        select_pointer(one, first, healthy(first), command(OWNER, 1))
    with pytest.raises(RegistryRefused):
        pause_pointer(one, command(OWNER, 1))
    with pytest.raises(RegistryRefused):
        resume_pointer(one, second, healthy(second), command(OWNER, 1))
    two = select_pointer(one, second, healthy(second), command(OWNER, 1)).state
    two = resume_pointer(two, second, healthy(second), command(OWNER, 2)).state
    with pytest.raises(RegistryRefused):
        rollback_pointer(two, first, healthy(first), command(OWNER, 3))


@given(st.integers(1, 128), st.integers(1, 128))
def test_pointer_cas_has_no_stale_success_or_generation_rollback(generation, delta):
    c = approved()
    state = Pointer(
        scope=SCOPE,
        updated_at=T,
        active_sha256=c.manifest.sha256,
        generation=generation,
        paused=False,
    )
    with pytest.raises(RegistryRefused, match="stale"):
        pause_pointer(state, command(OPERATOR, generation + delta))
    ok = pause_pointer(state, command(OPERATOR, generation))
    assert ok.state.generation == generation + 1 and ok.state.active_sha256 == state.active_sha256
    assert ok.state.paused and not state.paused


@pytest.mark.parametrize(
    "change",
    [
        dict(matured=501),
        dict(nonoverlapping_matured=999),
        dict(eligible_sessions=0),
        dict(eligible_sessions=501),
        dict(shadow_ledger_sha256="unknown"),
        dict(last_matured_origin=T + 46 * DAY),
        dict(last_matured_origin=T),
        dict(last_matured_origin=T + 7 * DAY),
    ],
)
def test_report_denominator_and_maturity_bounds(change):
    with pytest.raises(RegistryRefused):
        prospective(shadow(candidate()), **change)


def test_invalid_types_roles_and_dates_are_refused():
    c = candidate()
    cases = (
        (OWNER, dict(subject="not canonical owner")),
        (OWNER, dict(role="OWNER")),
        (c.manifest.scope, dict(grid_minutes=True)),
        (c.manifest.scope, dict(track="MARKET_ONLY")),
        (c.manifest, dict(origin="OBSERVED")),
        (c.manifest, dict(origin=DataOrigin.FIXTURE)),
        (c.preregistration, dict(owner=OPERATOR)),
        (c.preregistration, dict(min_eligible_sessions=29)),
        (c.preregistration, dict(min_nonoverlapping_matured=199)),
        (command(OWNER, 1), dict(expected_generation=True)),
        (review(c), dict(reviewed_at=T)),
        (review(c), dict(reviewer=ENGINEER)),
        (review(c), dict(kind="LOCKED_HOLDOUT")),
        (healthy(c), dict(healthy=None)),
    )
    for obj, change in cases:
        with pytest.raises(RegistryRefused):
            replace(obj, **change)
    with pytest.raises(RegistryRefused, match="predates"):
        validate_candidate(c, review(c), command(REVIEWER, 1, 0))
    with pytest.raises(RegistryRefused, match="generation"):
        pause_pointer(
            Pointer(
                scope=SCOPE,
                updated_at=T,
                active_sha256=c.manifest.sha256,
                generation=(1 << 63) - 1,
                paused=False,
            ),
            command(OPERATOR, (1 << 63) - 1),
        )
    with pytest.raises(RegistryRefused):
        OwnerApproval(
            owner=OPERATOR,
            bundle_sha256=c.manifest.sha256,
            prospective_sha256=h("report"),
            receipt_sha256=h("receipt"),
            at=T,
        )
    for kwargs in (dict(paused=False), dict(previous_approved_sha256=c.manifest.sha256)):
        with pytest.raises(RegistryRefused):
            Pointer(scope=SCOPE, updated_at=T, **kwargs)


def test_signed_failed_holdout_is_terminal_and_retains_audit_evidence():
    c = candidate()
    negative = review(c, passed=False)
    out = validate_candidate(c, negative, command(REVIEWER, 1, 5))
    assert out.state.stage is Stage.REJECTED and out.state.generation == 2
    assert out.event.action is Action.REJECT and out.event.evidence_sha256 == negative.sha256
    assert out.state.holdout_review == negative
    with pytest.raises(RegistryRefused):
        validate_candidate(out.state, review(c), command(REVIEWER, 2, 6))
    with pytest.raises(RegistryRefused):
        admit_shadow(replace(out.state, stage=Stage.VALIDATED), command(OPERATOR, 2, 6))


@pytest.mark.parametrize(
    "edit",
    [
        dict(nonoverlapping_matured=250),
        dict(eligible_sessions=50),
        dict(first_origin=T + 8 * DAY),
        dict(shadow_ledger_sha256=h("unreviewed ledger")),
    ],
)
def test_owner_receipt_cannot_launder_altered_prospective_counts_or_shadow_ledger(edit):
    c = shadow(candidate())
    signed = prospective(c)
    tampered = replace(signed, **edit)
    assert (
        tampered.review == signed.review and tampered.projection_sha256 != signed.projection_sha256
    )
    with pytest.raises(RegistryRefused, match="bind this bundle and evidence"):
        approve_candidate(c, tampered, owner_ok(c, tampered), command(OWNER, 3))


def test_approved_retirement_cannot_race_a_selected_or_unchecked_pointer():
    c = approved()
    empty = Pointer(scope=SCOPE, updated_at=T)
    on = select_pointer(empty, c, healthy(c), command(OWNER, 0)).state
    for wrong in (
        None,
        on,
        replace(empty, scope=Scope(grid_minutes=60, track=Track.MARKET_ONLY)),
        replace(empty, updated_at=T + 51 * DAY),
    ):
        with pytest.raises(RegistryRefused, match="off-pointer"):
            end_candidate(c, command(OPERATOR, 4), current_pointer=wrong)
    retirement = end_candidate(c, command(OPERATOR, 4), current_pointer=empty)
    assert retirement.state.stage is Stage.RETIRED
    assert retirement.event.pointer_guard_sha256 == empty.sha256
    assert retirement.event.pointer_guard_sha256 != on.sha256
