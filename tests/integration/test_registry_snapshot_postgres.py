"""Disposable PostgreSQL registry metadata; no authentic observations or secret evidence."""

import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from hashlib import sha256

import pytest
from sqlalchemy import Connection, Engine, make_url, text
from test_model_registry_postgres import _OWNER, _intent, _qualified
from test_registry_pause_postgres import engine_for

from deepnull.domain.observations import DataOrigin
from deepnull.models.registry_policy import Action, Scope, Stage, Track
from deepnull.operations import registry_snapshot
from deepnull.operations.registry_snapshot import (
    RegistrySnapshot,
    RegistrySnapshotRefused,
    read_registry_snapshot,
)
from deepnull.storage import make_engine
from deepnull.storage.registry import persist_pointer, read_pointer

pytestmark = pytest.mark.integration
_SCOPE = Scope(grid_minutes=10, track=Track.AUGMENTED)
_OTHER_SCOPE = Scope(grid_minutes=10, track=Track.MARKET_ONLY)
_UNKNOWN = sha256(b"synthetic unmatched catalog commitment").hexdigest()


@pytest.fixture(scope="module")
def auth_snapshot_db() -> Iterator[Engine]:
    yield from engine_for(
        "DEEPNULL_TEST_AUTH_MIGRATE_DATABASE_URL", r"deepnull_collectcheck_[a-z0-9_]+"
    )


@pytest.fixture(scope="module")
def fixture_snapshot_db() -> Iterator[Engine]:
    yield from engine_for("DEEPNULL_TEST_DATABASE_URL", r"deepnull_test(?:_[a-z0-9_]+)?")


@dataclass(frozen=True, slots=True)
class _Seeded:
    bundle: str
    head: str
    pointer: str
    generation: int

    def read(
        self,
        engine: Engine,
        *,
        scope: Scope = _SCOPE,
        bundle: str | None = None,
        head: str | None = None,
        pointer: str | None = None,
        generation: int | None = None,
    ) -> RegistrySnapshot:
        return read_registry_snapshot(
            engine,
            scope=scope,
            previous_bundle_sha256=self.bundle if bundle is None else bundle,
            expected_pointer_generation=self.generation if generation is None else generation,
            expected_pointer_sha256=self.pointer if pointer is None else pointer,
            expected_approved_head_sha256=self.head if head is None else head,
        )


@pytest.fixture(scope="module")
def seeded(auth_snapshot_db: Engine) -> _Seeded:
    # These are hypothetical synthetic hashes in a local throwaway database.
    # No actual receipts, model data or financial evidence are created/read.
    first, second = (_qualified(auth_snapshot_db, _SCOPE) for _ in range(2))
    with auth_snapshot_db.begin() as conn:
        initial = read_pointer(conn, _SCOPE)
        first_pick, synthetic_health = _intent(conn, initial, first, Action.SELECT, _OWNER)
        persist_pointer(conn, first_pick, health=synthetic_health)
        second_pick, synthetic_health = _intent(
            conn, first_pick.state, second, Action.SELECT, _OWNER
        )
        persist_pointer(conn, second_pick, health=synthetic_health)
    return _Seeded(first[0], first[1], second_pick.state.sha256, second_pick.state.generation)


def _counts(engine: Engine) -> tuple[int, int, int, int, int]:
    with engine.connect() as conn:
        row = conn.exec_driver_sql("""
            SELECT (SELECT count(*) FROM deepnull_private.model_bundles),
              (SELECT count(*) FROM deepnull_private.model_lifecycle_events),
              (SELECT count(*) FROM deepnull_private.model_pointer_events),
              (SELECT count(*) FROM deepnull_private.holdout_accesses),
              (SELECT count(*) FROM deepnull_private.holdout_results)
        """).one()
    return row[0], row[1], row[2], row[3], row[4]


def test_attested_repeatable_read_projects_exact_current_commitments_without_writes(
    auth_snapshot_db: Engine, seeded: _Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _counts(auth_snapshot_db)
    flags: list[tuple[str, str, str]] = []
    original = registry_snapshot.read_pointer

    def observe_transaction(conn: Connection, scope: Scope):
        flags.append(
            (
                conn.exec_driver_sql("SHOW transaction_read_only").scalar_one(),
                conn.exec_driver_sql("SHOW transaction_isolation").scalar_one(),
                conn.exec_driver_sql("SELECT session_user").scalar_one(),
            )
        )
        return original(conn, scope)

    monkeypatch.setattr(registry_snapshot, "read_pointer", observe_transaction)
    snapshot = seeded.read(auth_snapshot_db)
    assert flags == [("on", "repeatable read", "deepnull_migrate")]
    assert not snapshot.changed
    assert snapshot.actor == "postgres:deepnull_migrate"
    assert (snapshot.scope, snapshot.pointer_generation, snapshot.pointer_sha256) == (
        _SCOPE,
        seeded.generation,
        seeded.pointer,
    )
    assert snapshot.approved_head_sha256 == seeded.head
    assert snapshot.catalog.manifest.origin is DataOrigin.OBSERVED
    assert snapshot.catalog.manifest.sha256 == seeded.bundle
    assert snapshot.catalog.split_sha256 == snapshot.holdout.split_sha256
    assert (
        snapshot.catalog.manifest.preregistration_sha256 == snapshot.holdout.preregistration_sha256
    )
    assert snapshot.catalog.min_eligible_sessions == 30
    assert snapshot.catalog.min_nonoverlapping_matured == 200
    assert snapshot.holdout.result_status == "PASS"
    assert snapshot.holdout.comparison_sha256 == seeded.bundle
    assert snapshot.holdout_unlock_authorization_sha256
    assert [row.generation for row in snapshot.events] == [1, 2, 3, 4]
    assert [row.action for row in snapshot.events] == [
        Action.REGISTER,
        Action.VALIDATE,
        Action.ADMIT_SHADOW,
        Action.APPROVE,
    ]
    assert snapshot.events[-1].stage is Stage.APPROVED
    assert snapshot.events[-1].recorded_at <= snapshot.observed_at
    decision = snapshot.events[1].holdout
    approval = snapshot.events[-1].approval
    assert decision is not None and decision.access_id == snapshot.holdout.access_id
    assert decision.report_sha256 == snapshot.holdout.result_report_sha256
    assert approval is not None and approval.owner_receipt_sha256
    assert {
        "ORIGINAL_PREREGISTRATION_RECEIPT",
        "FROZEN_SPLIT_METADATA",
        "HOLDOUT_UNLOCK_AUTHORIZATION",
    } <= set(snapshot.required_sidecars)
    assert not hasattr(snapshot.catalog, "preregistration")
    assert _counts(auth_snapshot_db) == before


@pytest.mark.parametrize("variant", ["scope", "bundle", "generation", "pointer", "head"])
def test_wrong_scope_pointer_bundle_or_current_head_is_refused(
    auth_snapshot_db: Engine, seeded: _Seeded, variant: str
) -> None:
    with pytest.raises(RegistrySnapshotRefused, match=r"(historical pointer|lifecycle head)"):
        match variant:
            case "scope":
                seeded.read(auth_snapshot_db, scope=_OTHER_SCOPE)
            case "bundle":
                seeded.read(auth_snapshot_db, bundle=_UNKNOWN)
            case "generation":
                seeded.read(auth_snapshot_db, generation=seeded.generation + 1)
            case "pointer":
                seeded.read(auth_snapshot_db, pointer=_UNKNOWN)
            case "head":
                seeded.read(auth_snapshot_db, head=_UNKNOWN)


def test_truncated_lifecycle_read_is_refused_even_under_real_protected_role(
    auth_snapshot_db: Engine, seeded: _Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    truncated = text(str(registry_snapshot._LIFECYCLE).replace("LIMIT 5", "LIMIT 3"))
    monkeypatch.setattr(registry_snapshot, "_LIFECYCLE", truncated)
    with pytest.raises(RegistrySnapshotRefused, match="not a complete approved chain"):
        seeded.read(auth_snapshot_db)


def test_fixture_profile_is_physically_refused(fixture_snapshot_db: Engine) -> None:
    before = _counts(fixture_snapshot_db)
    with pytest.raises(RegistrySnapshotRefused, match="attested authentic migrator"):
        _Seeded(_UNKNOWN, _UNKNOWN, _UNKNOWN, 1).read(fixture_snapshot_db)
    assert _counts(fixture_snapshot_db) == before


def test_url_spoof_cannot_make_physically_authenticated_reader_an_operator(
    seeded: _Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = os.getenv("DEEPNULL_TEST_AUTH_API_DATABASE_URL")
    if not raw:
        pytest.skip("Set disposable authentic-scope reader URL")
    url = make_url(raw)
    if (
        url.get_backend_name() != "postgresql"
        or url.host not in ("127.0.0.1", "::1", "localhost", "db")
        or url.username != "deepnull_api"
        or not re.fullmatch(r"deepnull_collectcheck_[a-z0-9_]+", url.database or "")
    ):
        pytest.fail("Snapshot test requires a disposable local authentic-scope reader")
    engine = make_engine(url, dedicated=True)
    try:
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT session_user").scalar_one() == "deepnull_api"
        with pytest.raises(RegistrySnapshotRefused, match="dedicated authentic migrator"):
            seeded.read(engine)
        monkeypatch.setattr(engine, "url", engine.url.set(username="deepnull_migrate"))
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT session_user").scalar_one() == "deepnull_api"
        with pytest.raises(RegistrySnapshotRefused, match="attested authentic migrator"):
            seeded.read(engine)
    finally:
        engine.dispose()


@pytest.mark.parametrize("values", [(-1, _UNKNOWN), (True, _UNKNOWN), (1, "not-a-sha://untrusted")])
def test_invalid_expectations_do_not_reach_database(
    auth_snapshot_db: Engine, monkeypatch: pytest.MonkeyPatch, values: tuple[int, str]
) -> None:
    generation, bundle = values
    monkeypatch.setattr(
        auth_snapshot_db, "connect", lambda: pytest.fail("invalid intent hit database")
    )
    with pytest.raises(RegistrySnapshotRefused, match=r"(invalid|protected)"):
        _Seeded(bundle, _UNKNOWN, _UNKNOWN, generation).read(auth_snapshot_db)


def test_database_exception_is_sanitized_without_details_or_chaining(
    auth_snapshot_db: Engine, seeded: _Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_detail = "synthetic-private-exception-constant"
    monkeypatch.setattr(
        registry_snapshot,
        "_CATALOG",
        text(f"SELECT cast('{fake_detail}' AS integer)"),
    )
    with pytest.raises(RegistrySnapshotRefused, match="protected registry metadata") as error:
        seeded.read(auth_snapshot_db)
    assert fake_detail not in str(error.value)
    assert seeded.bundle not in str(error.value)
    assert error.value.__cause__ is None and error.value.__suppress_context__
