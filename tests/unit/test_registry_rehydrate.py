"""Synthetic offline registry replay; no hidden labels, real data or persisted signing key."""

import hashlib
import json
import subprocess
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

import pytest

from deepnull.clock import utc_iso
from deepnull.domain.observations import DataOrigin
from deepnull.models.registry_policy import (
    Action,
    Actor,
    BundleManifest,
    Candidate,
    Change,
    Command,
    OwnerApproval,
    Preregistration,
    ProspectiveReport,
    Review,
    ReviewKind,
    Role,
    Scope,
    Stage,
    Track,
    admit_shadow,
    approve_candidate,
    register_candidate,
    validate_candidate,
)
from deepnull.operations.registry_rehydrate import (
    ApprovalDecision,
    CommittedHoldout,
    HoldoutDecision,
    LifecycleEvidence,
    LifecycleRow,
    LifecycleSnapshot,
    ProspectiveContent,
    RehydrationRefused,
    rehydrate_approved,
)
from deepnull.operations.signed_receipts import (
    ReceiptKey,
    ReceiptPurpose,
    ReceiptTrust,
    canonical_statement,
    key_fingerprint,
)
from deepnull.storage.registry import _holdout_cohort
from deepnull.training.splits import FrozenSplits, freeze_splits

_KEYGEN = Path("/usr/bin/ssh-keygen")
_MIGRATOR = "deepnull_migrate"
_ORIGIN = datetime(2026, 2, 1, tzinfo=UTC)
_ACCESS = UUID("9e94d4c6-f8e4-4ffb-87fa-8b7075deb38c")
_ENGINEER = Actor(subject="synthetic.engineer", role=Role.ENGINEER)
_OPERATOR = Actor(subject="synthetic.operator", role=Role.OPERATOR)


def _hash(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _day(n: int) -> datetime:
    return _ORIGIN + timedelta(days=n)


def _receipt(
    keys: tuple[Path, Path, ReceiptTrust],
    purpose: ReceiptPurpose,
    at: datetime,
    fields: Mapping[str, object],
) -> bytes:
    statement = {"schema": purpose.value, "signed_at": utc_iso(at), **fields}
    i = 0 if purpose.role is Role.OWNER else 1
    signer = keys[i]
    assert isinstance(signer, Path)
    armored = subprocess.run(
        [str(_KEYGEN), "-Y", "sign", "-f", str(signer), "-n", purpose.value],
        input=canonical_statement(statement, purpose),
        cwd=signer.parent,
        env={"HOME": str(signer.parent), "LC_ALL": "C"},
        capture_output=True,
        timeout=3,
        check=True,
    ).stdout.decode("ascii")
    return json.dumps(
        {
            "schema": "deepnull.signed-receipt.v1",
            "key_sha256": keys[2].keys[i].key_sha256,
            "statement": statement,
            "signature": "".join(armored.splitlines()[1:-1]),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("ascii")


@pytest.fixture(scope="module")
def signers() -> Iterator[tuple[Path, Path, ReceiptTrust]]:
    if not _KEYGEN.is_file():
        pytest.skip("optional protected Ed25519 OpenSSH verifier unavailable")
    with TemporaryDirectory(prefix="deepnull-synthetic-lifecycle-signers-", dir="/tmp") as work:
        actors = (
            Actor(subject="synthetic.owner", role=Role.OWNER),
            Actor(subject="synthetic.reviewer", role=Role.REVIEWER),
        )
        paths: list[Path] = []
        enrollments: list[ReceiptKey] = []
        for actor in actors:
            path = Path(work) / actor.subject
            subprocess.run(
                [str(_KEYGEN), "-q", "-t", "ed25519", "-N", "", "-f", str(path)],
                env={"HOME": work, "LC_ALL": "C"},
                cwd=work,
                capture_output=True,
                timeout=3,
                check=True,
            )
            key = " ".join(Path(f"{path}.pub").read_text(encoding="ascii").split()[:2])
            paths.append(path)
            enrollments.append(
                ReceiptKey(
                    actor=actor,
                    public_key=key,
                    key_sha256=key_fingerprint(key),
                    purposes=frozenset(
                        purpose for purpose in ReceiptPurpose if purpose.role is actor.role
                    ),
                    valid_from=_day(-1),
                    valid_until=_day(101),
                )
            )
        yield paths[0], paths[1], ReceiptTrust(keys=tuple(enrollments))


@dataclass(frozen=True, slots=True)
class _Case:
    snapshot: LifecycleSnapshot
    split: FrozenSplits
    evidence: LifecycleEvidence
    scope: Scope
    final: Candidate
    trust: ReceiptTrust

    def replay(
        self,
        *,
        scope: Scope | None = None,
        bundle: str | None = None,
        head: str | None = None,
        observed_at: datetime | None = None,
    ) -> Candidate:
        return rehydrate_approved(
            scope=scope if scope is not None else self.scope,
            bundle_sha256=bundle if bundle is not None else self.final.manifest.sha256,
            approved_head_sha256=head if head is not None else self.final.sha256,
            snapshot=self.snapshot,
            frozen_split=self.split,
            evidence=self.evidence,
            trust=self.trust,
            observed_at=observed_at if observed_at is not None else _day(100),
        )

    def modify_row(self, i: int, **change: object) -> "_Case":
        rows = self.snapshot.events
        return replace(
            self,
            snapshot=replace(
                self.snapshot, events=(*rows[:i], replace(rows[i], **change), *rows[i + 1 :])
            ),
        )


def _command(actor: Actor, generation: int, day: int) -> Command:
    return Command(
        actor=actor,
        expected_generation=generation,
        at=_day(day),
        reason_sha256=str(generation) * 64,
    )


def _row(
    change: Change[Candidate],
    holdout: HoldoutDecision | None = None,
    approval: ApprovalDecision | None = None,
) -> LifecycleRow:
    c, event = change.state, change.event
    return LifecycleRow(
        event_sha256=event.sha256,
        bundle_sha256=c.manifest.sha256,
        generation=c.generation,
        previous_sha256=event.before_sha256,
        state_sha256=c.sha256,
        action=event.action,
        stage=c.stage,
        actor=event.command.actor,
        reason_sha256=event.command.reason_sha256,
        evidence_sha256=event.evidence_sha256,
        action_at=event.command.at,
        recorded_at=event.command.at + timedelta(microseconds=200),
        recorded_by_db_role=_MIGRATOR,
        pointer_guard_sha256=event.pointer_guard_sha256,
        holdout=holdout,
        approval=approval,
    )


@pytest.fixture(scope="module")
def case(signers: tuple[Path, Path, ReceiptTrust]) -> _Case:
    """All dates, commitments and summary bytes below are synthetic test properties."""
    owner, reviewer = (key.actor for key in signers[2].keys)
    scope = Scope(grid_minutes=30, track=Track.MARKET_ONLY)
    orig = tuple(_day(i - 88) - timedelta(minutes=15) for i in range(90))
    dataset = "1" * 64
    split = freeze_splits(
        orig,
        dataset_sha256=dataset,
        data_mode="AUTHENTIC",  # test-only projection shaped like the protected mode
        label_available_at={t: t + timedelta(minutes=66) for t in orig},
    )
    prereg_receipt = _receipt(
        signers,
        ReceiptPurpose.PREREGISTER,
        _day(1),
        {
            "asset_id": scope.key[0],
            "horizon_minutes": 60,
            "grid_minutes": 30,
            "track": scope.track.value,
            "dataset_sha256": dataset,
            "split_sha256": split.sha256,
            "acceptance_sha256": "2" * 64,
            "min_eligible_sessions": 30,
            "min_nonoverlapping_matured": 200,
        },
    )
    prereg = Preregistration(
        frozen_at=_day(1),
        owner=owner,
        owner_receipt_sha256=_hash(prereg_receipt),
        acceptance_sha256="2" * 64,
        split_sha256=split.sha256,
    )
    manifest = BundleManifest(
        scope=scope,
        origin=DataOrigin.OBSERVED,  # projected condition only; no observations are used
        research_only=False,
        model_sha256="3" * 64,
        feature_sha256="4" * 64,
        calibration_sha256="5" * 64,
        policy_sha256="6" * 64,
        data_sha256=dataset,
        preregistration_sha256=prereg.sha256,
        build_sha256="7" * 64,
    )
    registered = register_candidate(
        manifest, prereg, replace(_command(_ENGINEER, 0, 1), at=_day(1) + timedelta(minutes=15))
    )
    cohort = _holdout_cohort(registered.state, split)
    holdout_summary = b'{"synthetic_test_summary":"locked holdout"}'
    holdout_fields = {
        "bundle_sha256": manifest.sha256,
        "report_sha256": _hash(holdout_summary),
        "input_sha256": manifest.holdout_input_sha256,
        "access_id": str(_ACCESS),
        "holdout_cohort_sha256": cohort,
        "created_at": utc_iso(_day(4)),
        "passed": True,
    }
    holdout_receipt = _receipt(signers, ReceiptPurpose.HOLDOUT_REVIEW, _day(5), holdout_fields)
    holdout = Review(
        reviewer=reviewer,
        kind=ReviewKind.HOLDOUT,
        bundle_sha256=manifest.sha256,
        report_sha256=_hash(holdout_summary),
        input_sha256=manifest.holdout_input_sha256,
        attestation_sha256=_hash(holdout_receipt),
        created_at=_day(4),
        reviewed_at=_day(5),
        passed=True,
    )
    validated = validate_candidate(registered.state, holdout, _command(reviewer, 1, 6))
    shadow = admit_shadow(validated.state, _command(_OPERATOR, 2, 7))
    prospective_summary = b'{"synthetic_test_summary":"prospective review"}'
    review = Review(
        reviewer=reviewer,
        kind=ReviewKind.PROSPECTIVE,
        bundle_sha256=manifest.sha256,
        report_sha256=_hash(prospective_summary),
        input_sha256="8" * 64,  # only to compute projection; replaced before transition
        attestation_sha256="9" * 64,
        created_at=_day(42),
        reviewed_at=_day(43),
        passed=True,
    )
    projection = ProspectiveReport(
        review=review,
        shadow_ledger_sha256="a" * 64,
        first_origin=_day(8),
        last_matured_origin=_day(41),
        eligible_sessions=31,
        eligible_origins=250,
        matured=215,
        nonoverlapping_matured=200,
    )
    prospective_receipt = _receipt(
        signers,
        ReceiptPurpose.PROSPECTIVE_REVIEW,
        _day(43),
        {
            "bundle_sha256": manifest.sha256,
            "report_sha256": _hash(prospective_summary),
            "input_sha256": projection.projection_sha256,
            "created_at": utc_iso(_day(42)),
            "passed": True,
        },
    )
    report = replace(
        projection,
        review=replace(
            review,
            input_sha256=projection.projection_sha256,
            attestation_sha256=_hash(prospective_receipt),
        ),
    )
    approval_receipt = _receipt(
        signers,
        ReceiptPurpose.APPROVE,
        _day(44),
        {"bundle_sha256": manifest.sha256, "prospective_sha256": report.sha256},
    )
    approval = OwnerApproval(
        owner=owner,
        bundle_sha256=manifest.sha256,
        prospective_sha256=report.sha256,
        receipt_sha256=_hash(approval_receipt),
        at=_day(44),
    )
    final = approve_candidate(shadow.state, report, approval, _command(owner, 3, 45))
    holdout_decision = HoldoutDecision(
        access_id=_ACCESS,
        report_sha256=holdout.report_sha256,
        review_receipt_sha256=holdout.attestation_sha256,
        cohort_sha256=cohort,
    )
    seeded_holdout = CommittedHoldout(
        access_id=_ACCESS,
        asset_id=scope.key[0],
        grid_minutes=scope.grid_minutes,
        origin_kind="AUTHENTIC",
        first_origin=split.holdout.first,
        last_origin=split.holdout.last,
        origin_count=split.holdout.count,
        origins_sha256=split.holdout.origins_sha256,
        dataset_sha256=dataset,
        split_sha256=split.sha256,
        preregistration_sha256=prereg.sha256,
        comparison_sha256=manifest.sha256,
        preregistered_at=_day(1),
        reserved_at=_day(3),
        reserved_by_db_role=_MIGRATOR,
        result_status="PASS",
        result_actor=reviewer.subject,
        result_report_sha256=holdout.report_sha256,
        result_review_receipt_sha256=holdout.attestation_sha256,
        result_recorded_at=_day(5) + timedelta(hours=1),
        result_recorded_by_db_role=_MIGRATOR,
    )
    approval_decision = ApprovalDecision(
        prospective_sha256=report.sha256,
        prospective_receipt_sha256=report.review.attestation_sha256,
        shadow_ledger_sha256=report.shadow_ledger_sha256,
        owner_receipt_sha256=approval.receipt_sha256,
        eligible_sessions=report.eligible_sessions,
        nonoverlapping_matured=report.nonoverlapping_matured,
    )
    return _Case(
        LifecycleSnapshot(
            manifest=manifest,
            preregistration=prereg,
            submitting_actor=_ENGINEER.subject,
            events=(
                _row(registered),
                _row(validated, holdout=holdout_decision),
                _row(shadow),
                _row(final, approval=approval_decision),
            ),
            holdout=seeded_holdout,
        ),
        split,
        LifecycleEvidence(
            preregistration_receipt=prereg_receipt,
            holdout_review_receipt=holdout_receipt,
            prospective_review_receipt=prospective_receipt,
            owner_approval_receipt=approval_receipt,
            holdout_summary=holdout_summary,
            prospective_summary=prospective_summary,
            prospective=ProspectiveContent(
                shadow_ledger_sha256=report.shadow_ledger_sha256,
                first_origin=report.first_origin,
                last_matured_origin=report.last_matured_origin,
                eligible_sessions=report.eligible_sessions,
                eligible_origins=report.eligible_origins,
                matured=report.matured,
                nonoverlapping_matured=report.nonoverlapping_matured,
            ),
        ),
        scope,
        final.state,
        signers[2],
    )


def test_exact_approved_replay_is_deterministic_without_any_outcomes(case: _Case) -> None:
    assert case.replay() == case.final
    assert case.replay().sha256 == case.snapshot.events[-1].state_sha256
    assert case.final.stage is Stage.APPROVED


@pytest.mark.parametrize(
    "variant", ["scope", "bundle", "head", "future", "truncated", "retired", "fixture"]
)
def test_only_current_exact_authentic_scope_and_complete_head_replays(
    case: _Case, variant: str
) -> None:
    snapshot = case.snapshot
    with pytest.raises(RehydrationRefused):
        match variant:
            case "scope":
                case.replay(scope=replace(case.scope, track=Track.AUGMENTED))
            case "bundle":
                case.replay(bundle="b" * 64)
            case "head":
                case.replay(head="b" * 64)
            case "future":
                case.replay(observed_at=_day(44))
            case "truncated":
                replace(case, snapshot=replace(snapshot, events=snapshot.events[:-1])).replay()
            case "retired":
                retired = replace(snapshot.events[-1], action=Action.RETIRE, stage=Stage.RETIRED)
                replace(
                    case, snapshot=replace(snapshot, events=(*snapshot.events, retired))
                ).replay()
            case "fixture":
                fixture = replace(snapshot.manifest, origin=DataOrigin.FIXTURE, research_only=True)
                replace(case, snapshot=replace(snapshot, manifest=fixture)).replay(
                    bundle=fixture.sha256
                )


@pytest.mark.parametrize(
    ("row", "fields"),
    [
        (0, {"event_sha256": "b" * 64}),
        (0, {"stage": Stage.VALIDATED}),
        (0, {"evidence_sha256": "b" * 64}),
        (1, {"actor": _ENGINEER}),
        (1, {"previous_sha256": "b" * 64}),
        (1, {"state_sha256": "b" * 64}),
        (1, {"generation": 3}),
        (1, {"holdout": None}),
        (2, {"action": Action.VALIDATE}),
        (2, {"reason_sha256": "b" * 64}),
        (2, {"recorded_by_db_role": "worker"}),
        (2, {"recorded_at": _day(6)}),
        (3, {"actor": Actor(subject="second.synthetic.owner", role=Role.OWNER)}),
        (3, {"approval": None}),
    ],
)
def test_equivocation_and_reordered_or_relabelled_events_fail_closed(
    case: _Case, row: int, fields: dict[str, object]
) -> None:
    with pytest.raises(RehydrationRefused):
        case.modify_row(row, **fields).replay()


@pytest.mark.parametrize(
    "change",
    [
        {"comparison_sha256": "b" * 64},
        {"origins_sha256": "b" * 64},
        {"first_origin": _day(3)},
        {"origin_count": 9999},
        {"reserved_at": _day(1)},  # backdated ahead of physical registration
        {"result_recorded_at": _day(3)},  # same time as reservation
        {"result_recorded_at": _day(4)},  # supposedly persisted before signature
        {"result_status": "FAIL"},
        {"result_actor": "synthetic.owner"},
        {"result_review_receipt_sha256": "b" * 64},
    ],
)
def test_locked_result_binds_the_original_cohort_and_physical_order(
    case: _Case, change: dict[str, object]
) -> None:
    snapshot = replace(case.snapshot, holdout=replace(case.snapshot.holdout, **change))
    with pytest.raises(RehydrationRefused, match=r"(holdout|authentic)"):
        replace(case, snapshot=snapshot).replay()


@pytest.mark.parametrize(
    "change",
    [
        {"holdout_summary": b"wrong report"},
        {"prospective_summary": b""},
        {"prospective_summary": b"x" * (1_048_576 + 1)},
        {"owner_approval_receipt": b"not exact signature"},
    ],
)
def test_review_receipts_and_summary_bytes_must_match_expected_hashes(
    case: _Case, change: dict[str, object]
) -> None:
    with pytest.raises(RehydrationRefused):
        replace(case, evidence=replace(case.evidence, **change)).replay()


def test_signed_reports_do_not_allow_substituted_shadow_denominators(case: _Case) -> None:
    content = replace(case.evidence.prospective, eligible_origins=251)
    with pytest.raises(RehydrationRefused, match="prospective projection"):
        replace(case, evidence=replace(case.evidence, prospective=content)).replay()


@pytest.mark.parametrize(
    ("field", "different", "diagnostic"),
    [
        ("access_id", "9e94d4c6-f8e4-4ffb-87fa-8b7075deb38d", "committed cohort"),
        ("holdout_cohort_sha256", "b" * 64, "committed cohort"),
        ("bundle_sha256", "b" * 64, "failed verification"),
    ],
)
def test_cryptographically_valid_but_wrong_context_cannot_be_replayed(
    case: _Case,
    signers: tuple[Path, Path, ReceiptTrust],
    field: str,
    different: str,
    diagnostic: str,
) -> None:
    # Test attacker even changes DB receipt digests to point at another valid review.
    raw_fields = json.loads(case.evidence.holdout_review_receipt)["statement"]
    fields = {k: v for k, v in raw_fields.items() if k not in {"schema", "signed_at"}}
    signature = _receipt(
        signers, ReceiptPurpose.HOLDOUT_REVIEW, _day(5), fields | {field: different}
    )
    old = case.snapshot.events[1].holdout
    assert old is not None
    edited = case.modify_row(1, holdout=replace(old, review_receipt_sha256=_hash(signature)))
    snapshot = replace(
        edited.snapshot,
        holdout=replace(edited.snapshot.holdout, result_review_receipt_sha256=_hash(signature)),
    )
    with pytest.raises(RehydrationRefused, match=diagnostic):
        replace(
            edited,
            snapshot=snapshot,
            evidence=replace(edited.evidence, holdout_review_receipt=signature),
        ).replay()


def test_holdout_tolerance_is_stricter_than_nominal_database_floor(case: _Case) -> None:
    minimum = case.split.holdout.last + timedelta(
        hours=1, minutes=case.split.policy.tolerance_minutes
    )
    early = minimum - timedelta(microseconds=1)
    assert case.snapshot.events[0].recorded_at < early
    assert case.split.holdout.last + timedelta(hours=1) < early
    early_db = replace(case.snapshot.holdout, reserved_at=early)
    with pytest.raises(RehydrationRefused, match="locked holdout reservation"):
        replace(case, snapshot=replace(case.snapshot, holdout=early_db)).replay()
    exact_db = replace(case.snapshot.holdout, reserved_at=minimum)
    assert replace(case, snapshot=replace(case.snapshot, holdout=exact_db)).replay() == case.final


def test_prospective_final_origin_cannot_be_reviewed_before_tolerance_ends(case: _Case) -> None:
    content = replace(
        case.evidence.prospective,
        last_matured_origin=_day(42) - timedelta(hours=1, minutes=4),
    )
    with pytest.raises(RehydrationRefused, match="frozen maturity tolerance"):
        replace(case, evidence=replace(case.evidence, prospective=content)).replay()
