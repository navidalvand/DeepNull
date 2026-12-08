"""Private persistence for trusted, authenticated model-registry policy changes.

This owner/migrator-only adapter accepts in-process policy results, not request payloads.
Authenticate receipts, artifacts and principals before calling pure policy; these functions
never load artifacts, start inference, or switch system publication mode. Callers must
commit or roll back their explicit READ COMMITTED transaction as a unit.
"""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import UUID

from sqlalchemy import Connection, text

from deepnull.clock import as_utc
from deepnull.domain.observations import DataOrigin
from deepnull.models.registry_policy import (
    Action,
    BundleHealth,
    Candidate,
    Change,
    Pointer,
    RegistryRefused,
    Scope,
)
from deepnull.training.splits import FrozenSplits

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)

_SCOPE = text("""
    SELECT generation,state_sha,updated_at,active_sha,prior_approved_sha,paused
    FROM deepnull_private.active_bundles
    WHERE asset_id=:asset AND grid_minutes=:grid AND track=:track
""")


def _scope(scope: Scope) -> dict[str, str | int]:
    asset, _, cadence, track = scope.key
    return {"asset": asset, "grid": cadence, "track": track}


def _transaction(conn: Connection) -> None:
    if not conn.in_transaction():
        raise RegistryRefused("registry writes require an explicit transaction")


def read_pointer(conn: Connection, scope: Scope) -> Pointer | None:
    """Read private pointer metadata; not proof of readiness or active publication."""
    row = conn.execute(_SCOPE, _scope(scope)).mappings().one_or_none()
    if row is None:
        return None
    pointer = Pointer(
        scope=scope,
        generation=row.generation,
        updated_at=row.updated_at,
        active_sha256=row.active_sha,
        previous_approved_sha256=row.prior_approved_sha,
        paused=row.paused,
    )
    if pointer.sha256 != row.state_sha:
        raise RegistryRefused("stored pointer digest disagrees with its whole state")
    return pointer


def prepare_scope(conn: Connection, scope: Scope) -> Pointer:
    """Establish a private empty paused pointer, idempotently; never set active mode."""
    _transaction(conn)
    at: datetime = conn.execute(text("SELECT clock_timestamp()")).scalar_one()
    initial = Pointer(scope=scope, updated_at=at)
    conn.execute(
        text("""
        INSERT INTO deepnull_private.registry_scopes(asset_id,grid_minutes,track,initial_at,initial_state_sha)
        VALUES (:asset,:grid,:track,:at,:sha) ON CONFLICT(asset_id,grid_minutes,track) DO NOTHING
    """),
        {**_scope(scope), "at": initial.updated_at, "sha": initial.sha256},
    )
    pointer = read_pointer(conn, scope)
    if pointer is None:
        raise RegistryRefused("private pointer scope could not be established")
    return pointer


def _holdout_cohort(candidate: Candidate, split: FrozenSplits) -> str:
    """Derive from the original authenticated split metadata; do not read held outcomes."""
    manifest, prereg = candidate.manifest, candidate.preregistration
    if (
        split.sha256 != prereg.split_sha256
        or split.dataset_sha256 != manifest.data_sha256
        or manifest.preregistration_sha256 != prereg.sha256
        or split.data_mode != "AUTHENTIC"
    ):
        raise RegistryRefused("sealed split is not the authenticated preregistered dataset")
    seal = split.holdout
    first, last = as_utc(seal.first), as_utc(seal.last)
    if (
        type(seal.count) is not int
        or seal.count <= 0
        or first > last
        or (first == last) != (seal.count == 1)
    ):
        raise RegistryRefused("invalid sealed holdout span or origin count")
    asset, _, grid, _ = manifest.scope.key
    contents = "|".join(
        (
            "deepnull.holdout-cohort.v1",
            asset,
            str(grid),
            manifest.data_sha256,
            prereg.split_sha256,
            prereg.sha256,
            seal.origins_sha256,
            str(seal.count),
            str((first - _EPOCH) // _MICROSECOND),
            str((last - _EPOCH) // _MICROSECOND),
        )
    )
    return sha256(contents.encode("utf-8")).hexdigest()


def persist_candidate(
    conn: Connection,
    change: Change[Candidate],
    *,
    holdout_access_id: UUID | None = None,
    frozen_split: FrozenSplits | None = None,
) -> None:
    """Append a policy decision without committing a caller transaction.

    Locked review requires the exact immutable FrozenSplits projected from authenticated
    artifacts, not metadata supplied by an operator or reconstructed from held outcomes.
    PostgreSQL independently matches its commitment against the recorded reservation.
    """
    _transaction(conn)
    candidate, event = change.state, change.event
    manifest, prereg = candidate.manifest, candidate.preregistration
    if (
        event.after_sha256 != candidate.sha256
        or event.command.expected_generation + 1 != candidate.generation
        or event.command.at != candidate.updated_at
    ):
        raise RegistryRefused("invalid candidate change projection")
    requires_holdout = event.action is Action.VALIDATE or (
        event.action is Action.REJECT and event.evidence_sha256 is not None
    )
    holdout = candidate.holdout_review if requires_holdout else None
    if any(
        (value is not None) != requires_holdout
        for value in (holdout, holdout_access_id, frozen_split)
    ):
        raise RegistryRefused(
            "locked judgment requires the committed reservation and original frozen split"
        )
    cohort = _holdout_cohort(candidate, frozen_split) if frozen_split is not None else None
    if event.action is Action.REGISTER:
        prepare_scope(conn, manifest.scope)
        conn.execute(
            text("""
            INSERT INTO deepnull_private.model_bundles(
              bundle_sha,asset_id,grid_minutes,track,origin_kind,research_only,model_sha,feature_sha,
              calibration_sha,policy_sha,dataset_sha,split_sha,preregistration_sha,build_sha,
              submitting_actor,preregistered_owner,preregistered_at,min_sessions,min_nonoverlap)
            VALUES (:bundle,:asset,:grid,:track,:origin,:research,:model,:feature,:calibration,
              :policy,:data,:split,:prereg,:build,:submitter,:owner,:frozen,:sessions,:nonoverlap)
        """),
            {
                **_scope(manifest.scope),
                "bundle": manifest.sha256,
                "origin": "FIXTURE" if manifest.origin is DataOrigin.FIXTURE else "AUTHENTIC",
                "research": manifest.research_only,
                "model": manifest.model_sha256,
                "feature": manifest.feature_sha256,
                "calibration": manifest.calibration_sha256,
                "policy": manifest.policy_sha256,
                "data": manifest.data_sha256,
                "split": prereg.split_sha256,
                "prereg": manifest.preregistration_sha256,
                "build": manifest.build_sha256,
                "submitter": candidate.submitted_by.subject,
                "owner": prereg.owner.subject,
                "frozen": prereg.frozen_at,
                "sessions": prereg.min_eligible_sessions,
                "nonoverlap": prereg.min_nonoverlapping_matured,
            },
        )
    prospective = candidate.prospective if event.action is Action.APPROVE else None
    approval = candidate.approval if event.action is Action.APPROVE else None
    conn.execute(
        text("""
        INSERT INTO deepnull_private.model_lifecycle_events (
          event_sha,bundle_sha,generation,previous_sha,state_sha,action,stage,actor,actor_role,reason_sha,
          evidence_sha,pointer_guard_sha,holdout_access_id,holdout_report_sha,holdout_review_sha,holdout_cohort_sha,
          prospective_sha,prospective_review_sha,shadow_ledger_sha,owner_receipt_sha,eligible_sessions,nonoverlap_matured,action_at)
        VALUES (:event,:bundle,:generation,:prev,:state,:action,:stage,:actor,:role,:reason,:evidence,:guard,
          :access,:holdout,:attestation,:cohort,:prospective,:prospective_attestation,:ledger,:receipt,:sessions,:nonoverlap,:at)
    """),
        {
            "event": event.sha256,
            "bundle": manifest.sha256,
            "generation": candidate.generation,
            "prev": event.before_sha256,
            "state": candidate.sha256,
            "action": event.action.value,
            "stage": candidate.stage.value,
            "actor": event.command.actor.subject,
            "role": event.command.actor.role.value,
            "reason": event.command.reason_sha256,
            "evidence": event.evidence_sha256,
            "guard": event.pointer_guard_sha256,
            "access": holdout_access_id,
            "holdout": holdout.report_sha256 if holdout is not None else None,
            "attestation": holdout.attestation_sha256 if holdout is not None else None,
            "cohort": cohort,
            "prospective": prospective.sha256 if prospective is not None else None,
            "prospective_attestation": prospective.review.attestation_sha256
            if prospective is not None
            else None,
            "ledger": prospective.shadow_ledger_sha256 if prospective is not None else None,
            "receipt": approval.receipt_sha256 if approval is not None else None,
            "sessions": prospective.eligible_sessions if prospective is not None else None,
            "nonoverlap": prospective.nonoverlapping_matured if prospective is not None else None,
            "at": event.command.at,
        },
    )


def persist_pointer(
    conn: Connection, change: Change[Pointer], *, health: BundleHealth | None = None
) -> None:
    """Append an audited whole-bundle intent. No public pointer, signal, or mode is modified."""
    _transaction(conn)
    pointer, event = change.state, change.event
    if (
        event.after_sha256 != pointer.sha256
        or event.command.expected_generation + 1 != pointer.generation
        or event.command.at != pointer.updated_at
        or (health is None) != (event.action is Action.PAUSE)
        or (
            health is not None
            and (
                not health.healthy
                or health.sha256 != event.evidence_sha256
                or health.bundle_sha256 != pointer.active_sha256
            )
        )
    ):
        raise RegistryRefused("invalid pointer change or exact health proof")
    conn.execute(
        text("""
        INSERT INTO deepnull_private.model_pointer_events (
          event_sha,asset_id,grid_minutes,track,generation,previous_state_sha,state_sha,action,active_sha,
          prior_approved_sha,paused,actor,actor_role,reason_sha,candidate_guard_sha,health_sha,health_at,action_at)
        VALUES (:event,:asset,:grid,:track,:generation,:prev,:state,:action,:active,:prior,:paused,
          :actor,:role,:reason,:guard,:health,:health_at,:at)
    """),
        {
            **_scope(pointer.scope),
            "event": event.sha256,
            "generation": pointer.generation,
            "prev": event.before_sha256,
            "state": pointer.sha256,
            "action": event.action.value,
            "active": pointer.active_sha256,
            "prior": pointer.previous_approved_sha256,
            "paused": pointer.paused,
            "actor": event.command.actor.subject,
            "role": event.command.actor.role.value,
            "reason": event.command.reason_sha256,
            "guard": event.candidate_guard_sha256,
            "health": event.evidence_sha256,
            "health_at": health.checked_at if health is not None else None,
            "at": event.command.at,
        },
    )
