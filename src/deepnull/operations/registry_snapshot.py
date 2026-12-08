"""Read exact paused-prior registry commitments from one protected PG snapshot.

This is metadata only. It does not open reports, receipts, held outcomes, or
model artifacts; reconstruct a Candidate; prove approval; or write anything.
The expected pointer/head come from preflight on an authenticated deployment.
A later operation would still need original sidecars, full replay, independent
artifact/health truth and a new transactional fence before any mutation.
"""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Literal
from uuid import UUID

from sqlalchemy import Connection, Engine, RowMapping, text
from sqlalchemy.exc import SQLAlchemyError

from deepnull.clock import as_utc
from deepnull.domain.observations import DataOrigin
from deepnull.models.registry_policy import Action, Actor, BundleManifest, Role, Scope, Stage
from deepnull.operations.registry_rehydrate import (
    ApprovalDecision,
    CommittedHoldout,
    HoldoutDecision,
    LifecycleRow,
)
from deepnull.operations.rollback_preflight import _require_read_migrator
from deepnull.storage.registry import read_pointer

_MIGRATOR: Final = "deepnull_migrate"
_SHA = re.compile(r"[a-f0-9]{64}")
_MAX_GENERATION: Final = (1 << 63) - 1


type Sidecar = Literal[
    "ORIGINAL_PREREGISTRATION_RECEIPT",
    "FROZEN_SPLIT_METADATA",
    "ACCEPTANCE_POLICY",
    "HOLDOUT_UNLOCK_AUTHORIZATION",
    "REVIEW_RECEIPTS_AND_REPORT_SUMMARIES",
    "PROSPECTIVE_EVIDENCE_AND_OWNER_APPROVAL",
]
_SIDECARS: Final[tuple[Sidecar, ...]] = (
    "ORIGINAL_PREREGISTRATION_RECEIPT",
    "FROZEN_SPLIT_METADATA",
    "ACCEPTANCE_POLICY",
    "HOLDOUT_UNLOCK_AUTHORIZATION",
    "REVIEW_RECEIPTS_AND_REPORT_SUMMARIES",
    "PROSPECTIVE_EVIDENCE_AND_OWNER_APPROVAL",
)


class RegistrySnapshotRefused(ValueError):
    """Fixed private error; no untrusted IDs, raw SQL/config or DSN details."""


@dataclass(frozen=True, slots=True, kw_only=True)
class CatalogCommitments:
    manifest: BundleManifest
    submitting_actor: str
    preregistered_owner: str
    preregistered_at: datetime
    split_sha256: str
    min_eligible_sessions: int
    min_nonoverlapping_matured: int


@dataclass(frozen=True, slots=True, kw_only=True)
class RegistrySnapshot:
    scope: Scope
    actor: str  # physically attested DB principal, not the human owner
    observed_at: datetime
    pointer_generation: int
    pointer_sha256: str
    approved_head_sha256: str
    catalog: CatalogCommitments
    events: tuple[LifecycleRow, LifecycleRow, LifecycleRow, LifecycleRow]
    holdout: CommittedHoldout
    holdout_unlock_authorization_sha256: str  # commitment only, never permission to unlock
    required_sidecars: tuple[Sidecar, ...] = _SIDECARS
    changed: Literal[False] = False


_HOLDOUT_ACCESS = text("""
    SELECT count(*) = 2
    FROM pg_catalog.pg_class c
    JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
    JOIN pg_catalog.pg_roles r ON r.oid=c.relowner
    WHERE n.nspname='deepnull_private' AND r.rolname=SESSION_USER
      AND c.relkind='r' AND c.relname IN ('holdout_accesses','holdout_results')
""")

_CATALOG = text("""
    SELECT b.bundle_sha,b.origin_kind,b.research_only,b.model_sha,b.feature_sha,b.calibration_sha,
      b.policy_sha,b.dataset_sha,b.split_sha,b.preregistration_sha,b.build_sha,b.submitting_actor,
      b.preregistered_owner,b.preregistered_at,b.min_sessions,b.min_nonoverlap
    FROM deepnull_private.model_bundles b
    WHERE b.bundle_sha=:bundle AND (b.asset_id,b.grid_minutes,b.track)=(:asset,:grid,:track)
      AND b.origin_kind='AUTHENTIC' AND NOT b.research_only
      AND EXISTS (
        SELECT 1 FROM deepnull_private.model_pointer_events p
        WHERE (p.asset_id,p.grid_minutes,p.track)=(b.asset_id,b.grid_minutes,b.track)
          AND p.active_sha=b.bundle_sha AND p.generation<:generation
    )
""")

# LIMIT 5 detects a trailing retirement or any other extra event without
# potentially materializing unbounded history or omitting the current head.
_LIFECYCLE = text("""
    SELECT event_sha,bundle_sha,generation,previous_sha,state_sha,action,stage,actor,actor_role,
      reason_sha,evidence_sha,pointer_guard_sha,holdout_access_id,holdout_report_sha,holdout_review_sha,
      holdout_cohort_sha,prospective_sha,prospective_review_sha,shadow_ledger_sha,owner_receipt_sha,
      eligible_sessions,nonoverlap_matured,action_at,recorded_at,recorded_by_db_role::text
    FROM deepnull_private.model_lifecycle_events WHERE bundle_sha=:bundle
    ORDER BY generation LIMIT 5
""")

_HOLDOUT = text("""
    SELECT h.access_id,h.asset_id,h.grid_minutes,h.origin_kind,h.first_origin,h.last_origin,
      h.origin_count,h.origins_sha256,h.dataset_sha256,h.split_sha256,h.preregistration_sha256,
      h.comparison_sha256,h.authorization_sha256,h.preregistered_at,h.reserved_at,
      h.reserved_by_db_role::text,r.status,r.actor,r.report_sha256,r.review_sha256,
      r.recorded_at AS result_recorded_at,r.recorded_by_db_role::text AS result_recorded_by_db_role,
      encode(sha256(convert_to(concat_ws('|','deepnull.holdout-cohort.v1',h.asset_id,h.grid_minutes,
        h.dataset_sha256,h.split_sha256,h.preregistration_sha256,h.origins_sha256,h.origin_count,
        (extract(epoch FROM h.first_origin)*1000000)::bigint,
        (extract(epoch FROM h.last_origin)*1000000)::bigint),'UTF8')),'hex') AS cohort_sha
    FROM deepnull_private.holdout_accesses h
    JOIN deepnull_private.holdout_results r USING(access_id)
    WHERE h.access_id=:access
""")


def _must(check: bool, error: str) -> None:
    if not check:
        raise RegistrySnapshotRefused(error)


def _digest(value: object) -> str:
    if isinstance(value, str) and _SHA.fullmatch(value) is not None:
        return value
    raise RegistrySnapshotRefused("protected registry digest is invalid")


def _optional_digest(value: object) -> str | None:
    return None if value is None else _digest(value)


def _count(value: object, minimum: int) -> int:
    if type(value) is int and minimum <= value <= _MAX_GENERATION:
        return value
    raise RegistrySnapshotRefused("protected registry count or generation is invalid")


def _catalog(row: RowMapping, scope: Scope, bundle: str) -> CatalogCommitments:
    manifest = BundleManifest(
        scope=scope,
        origin=DataOrigin.OBSERVED,  # constrained by exact SQL origin/mode filter
        research_only=False,
        model_sha256=_digest(row.model_sha),
        feature_sha256=_digest(row.feature_sha),
        calibration_sha256=_digest(row.calibration_sha),
        policy_sha256=_digest(row.policy_sha),
        data_sha256=_digest(row.dataset_sha),
        preregistration_sha256=_digest(row.preregistration_sha),
        build_sha256=_digest(row.build_sha),
    )
    _must(
        manifest.sha256 == bundle == row.bundle_sha
        and row.origin_kind == "AUTHENTIC"
        and row.research_only is False,
        "protected catalog does not match the exact authentic bundle commitment",
    )
    return CatalogCommitments(
        manifest=manifest,
        submitting_actor=Actor(subject=row.submitting_actor, role=Role.ENGINEER).subject,
        preregistered_owner=Actor(subject=row.preregistered_owner, role=Role.OWNER).subject,
        preregistered_at=as_utc(row.preregistered_at),
        split_sha256=_digest(row.split_sha),
        min_eligible_sessions=_count(row.min_sessions, 30),
        min_nonoverlapping_matured=_count(row.min_nonoverlap, 200),
    )


def _event(row: RowMapping) -> LifecycleRow:
    action = Action(row.action)
    access_id = row.holdout_access_id
    holdout = None
    if access_id is not None:
        if not isinstance(access_id, UUID) or access_id.int == 0:
            raise RegistrySnapshotRefused("protected holdout access reference is invalid")
        holdout = HoldoutDecision(
            access_id=access_id,
            report_sha256=_digest(row.holdout_report_sha),
            review_receipt_sha256=_digest(row.holdout_review_sha),
            cohort_sha256=_digest(row.holdout_cohort_sha),
        )
    approval = None
    if action is Action.APPROVE:
        approval = ApprovalDecision(
            prospective_sha256=_digest(row.prospective_sha),
            prospective_receipt_sha256=_digest(row.prospective_review_sha),
            shadow_ledger_sha256=_digest(row.shadow_ledger_sha),
            owner_receipt_sha256=_digest(row.owner_receipt_sha),
            eligible_sessions=_count(row.eligible_sessions, 30),
            nonoverlapping_matured=_count(row.nonoverlap_matured, 200),
        )
    _must(
        (holdout is not None) == (action is Action.VALIDATE)
        and (
            holdout is not None
            or all(
                row[i] is None
                for i in ("holdout_report_sha", "holdout_review_sha", "holdout_cohort_sha")
            )
        )
        and (
            approval is not None
            or all(
                row[i] is None
                for i in (
                    "prospective_sha",
                    "prospective_review_sha",
                    "shadow_ledger_sha",
                    "owner_receipt_sha",
                    "eligible_sessions",
                    "nonoverlap_matured",
                )
            )
        ),
        "protected lifecycle has inconsistent placement of commitments",
    )
    return LifecycleRow(
        event_sha256=_digest(row.event_sha),
        bundle_sha256=_digest(row.bundle_sha),
        generation=_count(row.generation, 1),
        previous_sha256=_optional_digest(row.previous_sha),
        state_sha256=_digest(row.state_sha),
        action=action,
        stage=Stage(row.stage),
        actor=Actor(subject=row.actor, role=Role(row.actor_role)),
        reason_sha256=_digest(row.reason_sha),
        evidence_sha256=_optional_digest(row.evidence_sha),
        action_at=as_utc(row.action_at),
        recorded_at=as_utc(row.recorded_at),
        recorded_by_db_role=row.recorded_by_db_role,
        pointer_guard_sha256=_optional_digest(row.pointer_guard_sha),
        holdout=holdout,
        approval=approval,
    )


def _verify_lifecycle(
    conn: Connection, catalog: CatalogCommitments, approved_head: str, observed_at: datetime
) -> tuple[LifecycleRow, LifecycleRow, LifecycleRow, LifecycleRow]:
    bundle = catalog.manifest.sha256
    rows = conn.execute(_LIFECYCLE, {"bundle": bundle}).mappings().all()
    _must(len(rows) == 4, "current protected lifecycle is not a complete approved chain")
    register, validate, shadow, approve = map(_event, rows)
    _must(
        approve.state_sha256 == approved_head
        and approve.action is Action.APPROVE
        and approve.stage is Stage.APPROVED
        and approve.actor.role is Role.OWNER
        and approve.actor.subject == catalog.preregistered_owner
        and register.actor.subject == catalog.submitting_actor
        and register.actor.role in (Role.ENGINEER, Role.OWNER)
        and validate.actor.role is Role.REVIEWER
        and validate.actor.subject not in (catalog.submitting_actor, catalog.preregistered_owner)
        and shadow.actor.role in (Role.OPERATOR, Role.OWNER),
        "protected lifecycle head or recorded authority does not match the expected approval",
    )
    expected = (
        (register, Action.REGISTER, Stage.CANDIDATE),
        (validate, Action.VALIDATE, Stage.VALIDATED),
        (shadow, Action.ADMIT_SHADOW, Stage.SHADOW),
        (approve, Action.APPROVE, Stage.APPROVED),
    )
    prior = None
    recorded = catalog.preregistered_at
    for generation, (event, action, stage) in enumerate(expected, start=1):
        _must(
            event.bundle_sha256 == bundle
            and event.generation == generation
            and event.action is action
            and event.stage is stage
            and event.recorded_by_db_role == _MIGRATOR
            and event.evidence_sha256 is not None
            and event.pointer_guard_sha256 is None
            and event.previous_sha256 == prior
            and event.state_sha256 != prior
            and recorded <= event.action_at <= event.recorded_at <= observed_at,
            "protected lifecycle ordering or provenance is inconsistent",
        )
        prior, recorded = event.state_sha256, event.recorded_at
    _must(
        register.evidence_sha256 == catalog.manifest.preregistration_sha256
        and shadow.evidence_sha256 == validate.evidence_sha256,
        "protected lifecycle evidence links do not match",
    )
    return register, validate, shadow, approve


def _locked(
    conn: Connection, catalog: CatalogCommitments, register: LifecycleRow, validation: LifecycleRow
) -> tuple[CommittedHoldout, str]:
    decision = validation.holdout
    if decision is None:
        raise RegistrySnapshotRefused("protected holdout decision is absent")
    sql = conn.execute(_HOLDOUT, {"access": decision.access_id}).mappings().one_or_none()
    if sql is None:
        raise RegistrySnapshotRefused("protected holdout reservation or result is absent")
    asset_id, _, grid, _ = catalog.manifest.scope.key
    first, last = as_utc(sql.first_origin), as_utc(sql.last_origin)
    count = _count(sql.origin_count, 1)
    registered, reserved, result_at = (
        as_utc(sql.preregistered_at),
        as_utc(sql.reserved_at),
        as_utc(sql.result_recorded_at),
    )
    _must(
        sql.access_id == decision.access_id
        and sql.asset_id == asset_id
        and sql.grid_minutes == grid
        and sql.origin_kind == "AUTHENTIC"
        and sql.dataset_sha256 == catalog.manifest.data_sha256
        and sql.split_sha256 == catalog.split_sha256
        and sql.preregistration_sha256 == catalog.manifest.preregistration_sha256
        and sql.comparison_sha256 == catalog.manifest.sha256
        and sql.cohort_sha == decision.cohort_sha256
        and registered == catalog.preregistered_at
        and first <= last
        and (first == last) == (count == 1)
        and register.recorded_at < reserved < result_at <= validation.action_at
        and sql.reserved_by_db_role == sql.result_recorded_by_db_role == _MIGRATOR
        and sql.status == "PASS"
        and sql.actor == validation.actor.subject
        and sql.report_sha256 == decision.report_sha256
        and sql.review_sha256 == decision.review_receipt_sha256,
        "protected holdout commitment is inconsistent with the locked decision",
    )
    return CommittedHoldout(
        access_id=decision.access_id,
        asset_id=asset_id,
        grid_minutes=grid,
        origin_kind="AUTHENTIC",
        first_origin=first,
        last_origin=last,
        origin_count=count,
        origins_sha256=_digest(sql.origins_sha256),
        dataset_sha256=catalog.manifest.data_sha256,
        split_sha256=catalog.split_sha256,
        preregistration_sha256=catalog.manifest.preregistration_sha256,
        comparison_sha256=catalog.manifest.sha256,
        preregistered_at=registered,
        reserved_at=reserved,
        reserved_by_db_role=_MIGRATOR,
        result_status="PASS",
        result_actor=validation.actor.subject,
        result_report_sha256=decision.report_sha256,
        result_review_receipt_sha256=decision.review_receipt_sha256,
        result_recorded_at=result_at,
        result_recorded_by_db_role=_MIGRATOR,
    ), _digest(sql.authorization_sha256)


def read_registry_snapshot(
    engine: Engine,
    *,
    scope: Scope,
    previous_bundle_sha256: str,
    expected_pointer_generation: int,
    expected_pointer_sha256: str,
    expected_approved_head_sha256: str,
) -> RegistrySnapshot:
    """Read a bounded private catalog view; no sidecar or rollback is authorized."""
    if not isinstance(scope, Scope):
        raise RegistrySnapshotRefused("exact protected pointer scope is required")
    bundle = _digest(previous_bundle_sha256)
    pointer_sha = _digest(expected_pointer_sha256)
    head = _digest(expected_approved_head_sha256)
    generation = _count(expected_pointer_generation, 1)
    if (
        engine.url.drivername != "postgresql+psycopg"
        or engine.url.username != _MIGRATOR
        or not engine.url.database
    ):
        raise RegistrySnapshotRefused("registry snapshot requires the dedicated authentic migrator")
    try:
        with (
            engine.connect().execution_options(
                isolation_level="REPEATABLE READ", postgresql_readonly=True
            ) as conn,
            conn.begin(),
        ):
            conn.exec_driver_sql("SET LOCAL statement_timeout = '5000ms'")
            conn.exec_driver_sql("SET LOCAL lock_timeout = '3000ms'")
            actor = _require_read_migrator(conn)
            _must(
                conn.execute(_HOLDOUT_ACCESS).scalar_one() is True,
                "protected holdout tables are unavailable",
            )
            pointer = read_pointer(conn, scope)
            _must(
                pointer is not None
                and pointer.paused
                and pointer.active_sha256 is not None
                and pointer.previous_approved_sha256 == bundle
                and pointer.generation == generation
                and pointer.sha256 == pointer_sha,
                "exact currently paused historical pointer no longer matches preflight",
            )
            moment: datetime = conn.execute(
                text("SELECT pg_catalog.clock_timestamp()")
            ).scalar_one()
            observed_at = as_utc(moment)
            asset, _, grid, track = scope.key
            row = (
                conn.execute(
                    _CATALOG,
                    {
                        "bundle": bundle,
                        "asset": asset,
                        "grid": grid,
                        "track": track,
                        "generation": generation,
                    },
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise RegistrySnapshotRefused("protected prior bundle catalog is unavailable")
            catalog = _catalog(row, scope, bundle)
            events = _verify_lifecycle(conn, catalog, head, observed_at)
            holdout, authorization = _locked(conn, catalog, events[0], events[1])
            return RegistrySnapshot(
                scope=scope,
                actor=actor,
                observed_at=observed_at,
                pointer_generation=generation,
                pointer_sha256=pointer_sha,
                approved_head_sha256=head,
                catalog=catalog,
                events=events,
                holdout=holdout,
                holdout_unlock_authorization_sha256=authorization,
            )
    except RegistrySnapshotRefused:
        raise
    except (SQLAlchemyError, ValueError, TypeError, OverflowError):
        raise RegistrySnapshotRefused(
            "protected registry metadata requires an attested authentic migrator and current schema"
        ) from None
