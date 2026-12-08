"""Actual PostgreSQL pause transactions in expressly disposable synthetic schemas."""

import os
import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import Barrier

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, Engine, make_url, text
from test_model_registry_postgres import _OWNER, _intent, _qualified

from deepnull.models.registry_policy import Action, Scope, Track
from deepnull.operations import registry_ops
from deepnull.operations.registry_ops import (
    PauseGenerationMismatch,
    PauseResult,
    RegistryPauseError,
    pause_registry_pointer,
)
from deepnull.storage import make_engine
from deepnull.storage.registry import persist_pointer, prepare_scope, read_pointer

pytestmark = pytest.mark.integration
_ROOT = Path(__file__).resolve().parents[2]
_SCOPE = Scope(grid_minutes=5, track=Track.MARKET_ONLY)
_SCOPE_RACE = Scope(grid_minutes=15, track=Track.MARKET_ONLY)
_REASON = sha256(b"synthetic isolated pause QA only").hexdigest()


def engine_for(name: str, pattern: str) -> Iterator[Engine]:
    raw = os.getenv(name)
    if not raw:
        pytest.skip(f"Set {name} for isolated PostgreSQL pause tests")
    url = make_url(raw)
    if (
        url.get_backend_name() != "postgresql"
        or url.host not in ("127.0.0.1", "::1", "localhost", "db")
        or url.username != "deepnull_migrate"
        or not re.fullmatch(pattern, url.database or "")
    ):
        pytest.fail("Pause tests require an explicitly named local disposable migrator database")
    engine = make_engine(url, dedicated=True)
    try:
        with engine.begin() as conn:
            assert conn.execute(text("SELECT current_database()")).scalar_one() == url.database
            assert conn.execute(text("SELECT session_user")).scalar_one() == "deepnull_migrate"
            config = Config(str(_ROOT / "alembic.ini"))
            config.attributes["connection"] = conn
            command.upgrade(config, "head")
        yield engine
    finally:
        engine.dispose()


@pytest.fixture(scope="module")
def auth_pause_db() -> Iterator[Engine]:
    yield from engine_for(
        "DEEPNULL_TEST_AUTH_MIGRATE_DATABASE_URL", r"deepnull_collectcheck_[a-z0-9_]+"
    )


@pytest.fixture(scope="module")
def fixture_pause_db() -> Iterator[Engine]:
    yield from engine_for("DEEPNULL_TEST_DATABASE_URL", r"deepnull_test(?:_[a-z0-9_]+)?")


def _events(conn: Connection, scope: Scope) -> int:
    return conn.execute(
        text("""SELECT count(*) FROM deepnull_private.model_pointer_events
          WHERE asset_id=:asset AND grid_minutes=:grid AND track=:track AND action='PAUSE'"""),
        {"asset": scope.key[0], "grid": scope.grid_minutes, "track": scope.track.value},
    ).scalar_one()


def _unpaused_synthetic(engine: Engine, scope: Scope) -> int:
    # Existing registry integration scaffolding only creates synthetic receipts,
    # attestations and artifact hashes; it never trains or observes a real market.
    candidate = _qualified(engine, scope)
    with engine.begin() as conn:
        old = read_pointer(conn, scope)
        if old is None:
            pytest.fail("Missing synthetic pointer from existing QA setup")
        selected, proof = _intent(conn, old, candidate, Action.SELECT, _OWNER)
        persist_pointer(conn, selected, health=proof)
        resumed, proof = _intent(conn, selected.state, candidate, Action.RESUME, _OWNER)
        persist_pointer(conn, resumed, health=proof)
    return resumed.state.generation


def test_empty_absent_actual_pause_and_matching_generation_noop(auth_pause_db: Engine) -> None:
    absent = pause_registry_pointer(
        auth_pause_db,
        scope=_SCOPE,
        expected_generation=0,
        reason_sha256=_REASON,
    )
    assert absent.status == "NO_SCOPE" and absent.generation is None and not absent.changed
    with auth_pause_db.begin() as conn:
        assert read_pointer(conn, _SCOPE) is None
        empty = prepare_scope(conn, _SCOPE)
        assert empty.generation == 0
    noop = pause_registry_pointer(
        auth_pause_db,
        scope=_SCOPE,
        expected_generation=0,
        reason_sha256=_REASON,
    )
    assert noop.status == "EMPTY_POINTER" and noop.generation == 0 and not noop.changed
    generation = _unpaused_synthetic(auth_pause_db, _SCOPE)
    with auth_pause_db.begin() as conn:
        before = read_pointer(conn, _SCOPE)
        assert before is not None and not before.paused and _events(conn, _SCOPE) == 0
    result = pause_registry_pointer(
        auth_pause_db,
        scope=_SCOPE,
        expected_generation=generation,
        reason_sha256=_REASON,
    )
    assert result.changed and result.status == "PAUSED" and result.generation == generation + 1
    assert result.actor == "postgres:deepnull_migrate" and result.event_sha256
    with auth_pause_db.begin() as conn:
        after = read_pointer(conn, _SCOPE)
        assert after is not None and after.paused and after.generation == generation + 1
        assert after.active_sha256 == before.active_sha256
        assert after.previous_approved_sha256 == before.previous_approved_sha256
        audit = conn.execute(
            text("""SELECT actor, actor_role, recorded_by_db_role, reason_sha, action_at, recorded_at
               FROM deepnull_private.model_pointer_events WHERE event_sha=:sha"""),
            {"sha": result.event_sha256},
        ).one()
        assert (audit.actor, audit.actor_role, audit.recorded_by_db_role) == (
            "postgres:deepnull_migrate",
            "OPERATOR",
            "deepnull_migrate",
        )
        assert audit.reason_sha == _REASON
        assert audit.action_at == after.updated_at and audit.action_at <= audit.recorded_at
    no_repeat = pause_registry_pointer(
        auth_pause_db,
        scope=_SCOPE,
        expected_generation=generation + 1,
        reason_sha256=_REASON,
    )
    assert (
        no_repeat.status == "ALREADY_PAUSED"
        and not no_repeat.changed
        and no_repeat.event_sha256 is None
    )
    with pytest.raises(PauseGenerationMismatch, match="re-read"):
        pause_registry_pointer(
            auth_pause_db, scope=_SCOPE, expected_generation=generation, reason_sha256=_REASON
        )
    with auth_pause_db.begin() as conn:
        assert _events(conn, _SCOPE) == 1


def test_two_concurrent_same_generation_pauses_only_append_once(
    auth_pause_db: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    generation = _unpaused_synthetic(auth_pause_db, _SCOPE_RACE)
    both_read = Barrier(2)
    real_reader = registry_ops.read_pointer

    def synchronize(conn, scope):
        current = real_reader(conn, scope)
        both_read.wait(timeout=8)
        return current

    def request(_: int) -> PauseResult | str:
        try:
            return pause_registry_pointer(
                auth_pause_db,
                scope=_SCOPE_RACE,
                expected_generation=generation,
                reason_sha256=_REASON,
            )
        except PauseGenerationMismatch:
            return "STALE_GENERATION"

    monkeypatch.setattr(registry_ops, "read_pointer", synchronize)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(request, (0, 1)))
    assert results.count("STALE_GENERATION") == 1
    assert sum(isinstance(item, PauseResult) and item.changed for item in results) == 1
    with auth_pause_db.begin() as conn:
        assert _events(conn, _SCOPE_RACE) == 1


def test_fixture_migrator_is_denied_without_creating_state(fixture_pause_db: Engine) -> None:
    with pytest.raises(RegistryPauseError, match="authentic migrator login"):
        pause_registry_pointer(
            fixture_pause_db,
            scope=_SCOPE,
            expected_generation=0,
            reason_sha256=_REASON,
        )
    with fixture_pause_db.begin() as conn:
        assert _events(conn, _SCOPE) == 0
