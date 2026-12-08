"""Actual read-only PostgreSQL preflight with synthetic, disposable registry evidence."""

import os
import re
from collections.abc import Iterator
from hashlib import sha256

import pytest
from sqlalchemy import Connection, Engine, make_url, text
from test_model_registry_postgres import _OWNER, _intent, _qualified, _retire
from test_registry_pause_postgres import engine_for

from deepnull.models.registry_policy import Action, Scope, Track
from deepnull.operations import rollback_preflight
from deepnull.operations.rollback_preflight import (
    RollbackPreflight,
    RollbackPreflightError,
    inspect_registry_rollback,
)
from deepnull.storage import make_engine
from deepnull.storage.registry import persist_pointer, prepare_scope, read_pointer

pytestmark = pytest.mark.integration
_SCOPE = Scope(grid_minutes=30, track=Track.MARKET_ONLY)
_UNKNOWN = sha256(b"synthetic missing prior registry test ID").hexdigest()


@pytest.fixture(scope="module")
def auth_preflight_db() -> Iterator[Engine]:
    yield from engine_for(
        "DEEPNULL_TEST_AUTH_MIGRATE_DATABASE_URL", r"deepnull_collectcheck_[a-z0-9_]+"
    )


@pytest.fixture(scope="module")
def fixture_preflight_db() -> Iterator[Engine]:
    yield from engine_for("DEEPNULL_TEST_DATABASE_URL", r"deepnull_test(?:_[a-z0-9_]+)?")


def _events(conn: Connection) -> int:
    return conn.execute(
        text("""SELECT count(*) FROM deepnull_private.model_pointer_events
          WHERE asset_id=:asset AND grid_minutes=:grid AND track=:track"""),
        {"asset": _SCOPE.key[0], "grid": _SCOPE.grid_minutes, "track": _SCOPE.track.value},
    ).scalar_one()


def _inspect(engine: Engine, sha: str, generation: int) -> RollbackPreflight:
    return inspect_registry_rollback(
        engine,
        scope=_SCOPE,
        previous_bundle_sha256=sha,
        expected_generation=generation,
    )


def test_immutable_prior_preflight_never_writes_or_guesses_trust(
    auth_preflight_db: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed_transactions: list[tuple[str, str]] = []
    real_reader = rollback_preflight.read_pointer

    def observe_transaction(conn: Connection, scope: Scope):
        observed_transactions.append(
            (
                conn.exec_driver_sql("SHOW transaction_read_only").scalar_one(),
                conn.exec_driver_sql("SHOW transaction_isolation").scalar_one(),
            )
        )
        return real_reader(conn, scope)

    monkeypatch.setattr(rollback_preflight, "read_pointer", observe_transaction)

    absent = _inspect(auth_preflight_db, _UNKNOWN, 0)
    assert absent.status == "NO_SCOPE" and absent.generation is None and not absent.changed
    with auth_preflight_db.begin() as conn:
        assert _events(conn) == 0 and read_pointer(conn, _SCOPE) is None
        prepare_scope(conn, _SCOPE)
    empty = _inspect(auth_preflight_db, _UNKNOWN, 0)
    assert empty.status == "EMPTY_POINTER" and empty.generation == 0 and not empty.changed

    # Private registered approvals below are synthetic test receipts only;
    # neither dataset prices nor genuine model/owner evidence are supplied.
    a, b = (_qualified(auth_preflight_db, _SCOPE) for _ in range(2))
    with auth_preflight_db.begin() as conn:
        initial = read_pointer(conn, _SCOPE)
        picked, h = _intent(conn, initial, a, Action.SELECT, _OWNER)
        persist_pointer(conn, picked, health=h)
    no_previous = _inspect(auth_preflight_db, a[0], 1)
    assert no_previous.status == "NO_PREVIOUS_BUNDLE" and no_previous.approved_head_sha256 is None

    with auth_preflight_db.begin() as conn:
        resumed, h = _intent(conn, picked.state, a, Action.RESUME, _OWNER)
        persist_pointer(conn, resumed, health=h)
    assert _inspect(auth_preflight_db, a[0], 2).status == "POINTER_NOT_PAUSED"

    with auth_preflight_db.begin() as conn:
        first_paused, h = _intent(conn, resumed.state, a, Action.PAUSE, _OWNER)
        persist_pointer(conn, first_paused, health=h)
        picked_b, h = _intent(conn, first_paused.state, b, Action.SELECT, _OWNER)
        persist_pointer(conn, picked_b, health=h)
        before_events = _events(conn)
    assert _inspect(auth_preflight_db, a[0], 3).status == "GENERATION_MISMATCH"
    assert _inspect(auth_preflight_db, b[0], 4).status == "PREVIOUS_BUNDLE_MISMATCH"
    result = _inspect(auth_preflight_db, a[0], 4)
    assert result.status == "BLOCKED_EVIDENCE" and not result.changed
    assert (result.actor, result.generation, result.previous_bundle_sha256) == (
        "postgres:deepnull_migrate",
        4,
        a[0],
    )
    assert result.pointer_sha256 == picked_b.state.sha256
    assert result.approved_head_sha256 == a[1]
    assert result.approved_at is not None and result.approved_at <= result.observed_at
    assert set(result.blockers) == {
        "UNVERIFIED_WHOLE_BUNDLE_ARTIFACTS",
        "NO_AUTHENTICATED_APPROVAL_REHYDRATION",
        "NO_FRESH_VERIFIED_BUNDLE_HEALTH",
    }
    with auth_preflight_db.begin() as conn:
        assert _events(conn) == before_events
        assert read_pointer(conn, _SCOPE) == picked_b.state
        _retire(conn, a, picked_b.state)

    retired = _inspect(auth_preflight_db, a[0], 4)
    assert retired.status == "PRIOR_NOT_APPROVED"
    assert retired.approved_head_sha256 is None and not retired.changed
    with auth_preflight_db.begin() as conn:
        assert _events(conn) == before_events and read_pointer(conn, _SCOPE) == picked_b.state
    assert len(observed_transactions) == 8
    assert set(observed_transactions) == {("on", "repeatable read")}


def test_preflight_physically_rejects_migrated_fixture_db(fixture_preflight_db: Engine) -> None:
    with pytest.raises(RollbackPreflightError, match="authentic migrator"):
        _inspect(fixture_preflight_db, _UNKNOWN, 0)
    with fixture_preflight_db.begin() as conn:
        assert _events(conn) == 0


@pytest.mark.parametrize(
    ("generation", "candidate"), [(True, _UNKNOWN), (-1, _UNKNOWN), (0, "user-path-not-a-digest")]
)
def test_preflight_rejects_unscoped_intents_without_using_connection(
    auth_preflight_db: Engine,
    monkeypatch: pytest.MonkeyPatch,
    generation: int,
    candidate: str,
) -> None:
    monkeypatch.setattr(
        auth_preflight_db, "connect", lambda: pytest.fail("Invalid intent reached storage")
    )
    with pytest.raises(RollbackPreflightError, match="exact scope"):
        _inspect(auth_preflight_db, candidate, generation)


def test_preflight_physically_authenticated_reader_is_not_an_operator() -> None:
    raw = os.getenv("DEEPNULL_TEST_AUTH_API_DATABASE_URL")
    if not raw:
        pytest.skip("Set the disposable authentic-scope API role URL")
    url = make_url(raw)
    if (
        url.get_backend_name() != "postgresql"
        or url.host not in ("127.0.0.1", "::1", "localhost", "db")
        or url.username != "deepnull_api"
        or not re.fullmatch(r"deepnull_collectcheck_[a-z0-9_]+", url.database or "")
    ):
        pytest.fail("Reader test requires the disposable scoped API role")
    engine = make_engine(url, dedicated=True)
    try:
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT session_user").scalar_one() == "deepnull_api"
            assert conn.exec_driver_sql("SELECT current_database()").scalar_one() == url.database
        with pytest.raises(RollbackPreflightError, match="authentic migrator"):
            _inspect(engine, _UNKNOWN, 0)
    finally:
        engine.dispose()
