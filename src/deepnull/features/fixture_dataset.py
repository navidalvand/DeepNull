"""Explicit synthetic causal pipeline for certification of software, not model skill."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Final

from deepnull.clock import HORIZON, target_at, utc_iso
from deepnull.domain.assets import Asset, Unit
from deepnull.domain.observations import (
    AvailabilityBasis,
    DataOrigin,
    Observation,
    Quality,
    QuoteKind,
)
from deepnull.features.builder import QuoteRequirement, build_market_snapshot
from deepnull.features.calendar import CalendarVersion, MarketCalendar, MarketSession, SessionState
from deepnull.features.coverage_audit import (
    CoverageCutoff,
    CoverageEvidence,
    CoveragePlan,
    audit_historical_coverage,
)
from deepnull.features.labels import LabelPolicy, OutcomeStatus, decide_label_origin, resolve_label
from deepnull.storage.manifests import (
    DataMode,
    DatasetProvenance,
    FeatureField,
    SourceProvenance,
)
from deepnull.storage.parquet import DatasetArtifact, FeatureRecord, LabelRecord, write_dataset

_DAY0: Final = datetime(2025, 1, 2, 8, tzinfo=UTC)
_STEP: Final = timedelta(minutes=30)
_STARTS: Final = tuple(_DAY0 + timedelta(days=d) for d in range(8))
# Declared before inspecting observations. Initial histories can be missing;
# positions 14 and 15 are excluded by recipe, not by whether they yield labels.
_CUTOFFS: Final = tuple(tuple(start + slot * _STEP for slot in range(1, 14)) for start in _STARTS)
_EVALUATED_AT: Final = datetime(2025, 1, 9, 16, tzinfo=UTC)
_PATTERN: Final = (0, 5, 50, 5, 55, 50, 0, 49, 10, 9, 65, 123, 62, 70, 31, 34)
_GOLD = Asset.GOLD_18K_IRR_PER_GRAM
_INPUTS: Final = (
    (_GOLD, "fixture:gold", Unit.IRR_PER_GRAM),
    (Asset.USD_IRR_FREE, "fixture:usd", Unit.IRR_PER_USD),
    (Asset.XAUUSD_USD_PER_TROY_OZ, "fixture:xau", Unit.USD_PER_TROY_OZ),
)
_CALENDAR_VERSION: Final = "fixture-calendar-v2"
_LABEL_VERSION: Final = "fixture-label-v1"
_CUTOFF: Final = "fixture-causal-cutoff-v2"


def _hash(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


def _observations(start: datetime, day: int) -> tuple[Observation, ...]:
    rows: list[Observation] = []
    for i, inc in enumerate(_PATTERN):
        at = start + i * _STEP
        prices = (10_000 + 35 * day + inc, 50_000 + day + i, 3_100 + day + i)
        for (asset, source_id, unit), p in zip(_INPUTS, prices, strict=True):
            token = f"{source_id}:{at.isoformat()}:{p}"
            rows.append(
                Observation(
                    asset=asset,
                    source_id=source_id,
                    event_key=token,
                    revision=1,
                    event_at=at,
                    ingested_at=at,
                    available_at=at,
                    basis=AvailabilityBasis.LIVE_OBSERVED,
                    raw_value=Decimal(p),
                    raw_unit=unit,
                    payload_hash=_hash(token),
                    quality=Quality.VALID,
                    kind=QuoteKind.QUOTE,
                    origin=DataOrigin.FIXTURE,
                )
            )
    return tuple(rows)


def _unit(name: str) -> str:
    if name in {"gold_price", "economic_reference_18k"}:
        return "IRR_PER_GRAM"
    if name == "usd_price":
        return "IRR_PER_USD"
    if name == "xau_price":
        return "USD_PER_TROY_OZ"
    return "SECONDS" if name.endswith("_seconds") else "LOG_RETURN"


def _session_state(calendar: MarketCalendar, policy: LabelPolicy, cutoff: datetime) -> SessionState:
    view = calendar.asof(cutoff, origin=policy.origin)
    if view is None:
        return SessionState.UNKNOWN
    return view.assess_span(
        asset=_GOLD,
        source_id=policy.calendar_source_id,
        starts_at=cutoff,
        ends_at=target_at(cutoff),
    ).state


def _fixture_recipe() -> tuple[MarketCalendar, CoveragePlan]:
    sessions = tuple(
        MarketSession(
            asset=asset,
            source_id=source_id,
            starts_at=start,
            ends_at=start + 16 * _STEP,
            state=SessionState.OPEN,
        )
        for start in _STARTS
        for asset, source_id, _ in _INPUTS
    )
    calendar = MarketCalendar(
        versions=(
            CalendarVersion(
                version=_CALENDAR_VERSION,
                known_at=_DAY0 - timedelta(days=1),
                sessions=sessions,
                origin=DataOrigin.FIXTURE,
            ),
        )
    )
    requirements = tuple(
        QuoteRequirement(asset=a, source_id=s, max_age=timedelta(minutes=1)) for a, s, _ in _INPUTS
    )
    policy = LabelPolicy(
        source_id="fixture:gold",
        origin=DataOrigin.FIXTURE,
        calendar_source_id="fixture:gold",
        version=_LABEL_VERSION,
        base_max_age=timedelta(minutes=1),
        lateness=timedelta(minutes=1),
    )
    plan = CoveragePlan(
        cutoffs=tuple(
            CoverageCutoff(cutoff=cutoff, session_state=_session_state(calendar, policy, cutoff))
            for cutoffs in _CUTOFFS
            for cutoff in cutoffs
        ),
        requirements=requirements,
        grid_minutes=30,
        label_policy=policy,
    )
    return calendar, plan


def _fixture_evidence(
    calendar: MarketCalendar, plan: CoveragePlan, *, evaluated_at: datetime
) -> tuple[tuple[CoverageEvidence, ...], tuple[Observation, ...]]:
    evidence: list[CoverageEvidence] = []
    all_rows: list[Observation] = []
    for day, (start, cutoffs) in enumerate(zip(_STARTS, _CUTOFFS, strict=True)):
        observations = _observations(start, day)
        all_rows.extend(observations)
        for as_of in cutoffs:
            origin = decide_label_origin(
                observations, as_of=as_of, calendar=calendar, policy=plan.label_policy
            )
            # Reconstruct the synthetic first check at its original maturity, not
            # at today's clock or before the fixed analysis cutoff has reached it.
            outcome = (
                resolve_label(origin, observations, now=origin.matures_at, calendar=calendar)
                if origin.matures_at <= evaluated_at
                else None
            )
            evidence.append(
                CoverageEvidence(
                    cutoff=as_of,
                    snapshot=build_market_snapshot(
                        observations,
                        plan.requirements,
                        as_of=as_of,
                        calendar=calendar,
                        grid_minutes=plan.grid_minutes,
                        origin=DataOrigin.FIXTURE,
                    ),
                    label_origin=origin,
                    outcome=outcome,
                )
            )
    return tuple(evidence), tuple(all_rows)


def audit_fixture_dataset() -> dict[str, object]:
    """Advisory coverage over the existing fixture recipe; stdout is the CLI's only output."""
    calendar, plan = _fixture_recipe()
    evidence, _ = _fixture_evidence(calendar, plan, evaluated_at=_EVALUATED_AT)
    report = audit_historical_coverage(plan, evidence, analysis_at=_EVALUATED_AT)
    policy = plan.label_policy
    return {
        "schema": "deepnull.fixture-coverage.v1",
        "status": "FIXTURE_COVERAGE_EVALUATED",
        "data_mode": report.origin.value,
        "authentic_data_validation_established": False,
        "statistical_independence_established": False,
        "evaluated_at": utc_iso(report.analysis_at),
        "population": {
            "recipe": _CUTOFF,
            "calendar_version": _CALENDAR_VERSION,
            "label_policy_version": policy.version,
            "first_scheduled_cutoff": utc_iso(plan.cutoffs[0].cutoff),
            "last_scheduled_cutoff": utc_iso(plan.cutoffs[-1].cutoff),
            "declared_session_count": len(_STARTS),
            "declared_cutoffs_per_session": len(_CUTOFFS[0]),
            "grid_minutes": plan.grid_minutes,
            "horizon_minutes": HORIZON // timedelta(minutes=1),
            "target_tolerance_seconds": int(policy.tolerance.total_seconds()),
            "label_lateness_seconds": int(policy.lateness.total_seconds()),
            "log_return_delta": format(policy.delta, "f"),
            "required_sources_by_asset": {
                req.asset.value: req.source_id for req in plan.requirements
            },
        },
        "coverage": {
            "scheduled": report.scheduled,
            "open_slots": report.open_slots,
            "closed_slots": report.closed_slots,
            "unknown_slots": report.unknown_slots,
            "open_missing_snapshots": report.open_missing_snapshots,
            "open_available_by_asset": {
                asset.value: count for asset, count in report.open_available_by_asset
            },
            "open_all_required": report.open_all_required,
            "open_co_coverage_fraction": report.open_co_coverage,
            "open_co_coverage_formula": "open_all_required / open_slots",
        },
        "labels": {
            "open_resolved": report.open_resolved,
            "open_unresolved": report.open_unresolved,
            "open_pending": report.open_pending,
            "open_pending_before_maturity": report.open_pending_before_maturity,
            "open_no_final_after_maturity": report.open_no_final_after_maturity,
            "paired_resolved": report.paired_resolved,
            "paired_classes": {
                direction.value: count for direction, count in report.paired_classes
            },
        },
        "scheduled_nonoverlap": {
            "membership_rule": "earliest open cutoff strictly after prior selected target plus tolerance",
            "open_cutoff_count": len(report.nonoverlap_open_cutoffs),
            "open_cutoffs": [utc_iso(t) for t in report.nonoverlap_open_cutoffs],
            "paired_resolved": report.nonoverlap_paired_resolved,
            "paired_classes": {
                direction.value: count for direction, count in report.nonoverlap_paired_classes
            },
        },
    }


def write_fixture_dataset(root: Path, code_commit: str) -> DatasetArtifact:
    """Build a reproducible eight-session, all-fixture 30m dataset with one-hour labels."""
    calendar, plan = _fixture_recipe()
    evidence, all_rows = _fixture_evidence(calendar, plan, evaluated_at=_EVALUATED_AT)
    records: list[FeatureRecord] = []
    for row in evidence:
        origin, outcome, snapshot = row.label_origin, row.outcome, row.snapshot
        if (
            origin is None
            or not origin.eligible
            or origin.session is None
            or origin.base is None
            or snapshot is None
            or outcome is None
            or outcome.status is not OutcomeStatus.RESOLVED
            or outcome.target is None
            or outcome.direction is None
            or outcome.log_return is None
            or outcome.horizon_error is None
        ):
            raise ValueError("synthetic QA calendar failed to produce its declared label")
        records.append(
            FeatureRecord(
                origin_utc=row.cutoff,
                mode=DataMode.FIXTURE,
                features=snapshot.vector(),
                snapshot_sha256=snapshot.snapshot_sha256,
                source_ids=tuple(sorted({p.source_id for p in snapshot.provenance})),
                label=LabelRecord(
                    target_at=origin.target_at,
                    actual_target_at=outcome.target.event_at,
                    label_available_at=outcome.checked_at,
                    direction=outcome.direction,
                    log_return=float(outcome.log_return),
                    horizon_error_us=outcome.horizon_error // timedelta(microseconds=1),
                    source_id=origin.base.source_id,
                    base_payload_sha256=origin.base.payload_hash,
                    target_payload_sha256=outcome.target.payload_hash,
                ),
            )
        )
    policy = plan.label_policy
    fields = tuple(
        FeatureField(name=name, unit=_unit(name), nullable=True) for name in records[0].features
    )
    provenance = DatasetProvenance(
        mode=DataMode.FIXTURE,
        grid_minutes=plan.grid_minutes,
        code_commit=code_commit,
        sources=tuple(
            SourceProvenance(
                source_id=s,
                group_id=s,
                version="fixture-v1",
                permitted_use="FIXTURE_ONLY",
                input_sha256=_hash("\n".join(q.payload_hash for q in all_rows if q.source_id == s)),
                target_eligible=(a is _GOLD),
            )
            for a, s, _ in _INPUTS
        ),
        calendar_version=_CALENDAR_VERSION,
        calendar_sha256=_hash(
            f"{_CALENDAR_VERSION}|{calendar.versions[0].known_at.isoformat()}|{DataOrigin.FIXTURE}"
            + "|".join(
                f"{s.asset}|{s.source_id}|{s.state}|{s.starts_at.isoformat()}/{s.ends_at.isoformat()}"
                for s in calendar.versions[0].sessions
            )
        ),
        feature_version="market-v1",
        feature_spec_sha256=_hash(
            "|".join(f"{f.name}:{f.unit}:{f.dtype}:{f.nullable}" for f in fields)
        ),
        label_version=_LABEL_VERSION,
        label_spec_sha256=_hash(
            f"{policy.version}|{policy.delta}|{policy.tolerance}|{policy.lateness}"
        ),
        cutoff_policy=_CUTOFF,
        cutoff_policy_sha256=_hash(_CUTOFF),
        availability_policy="FIXTURE",
    )
    return write_dataset(root, provenance=provenance, fields=fields, rows=tuple(records))
