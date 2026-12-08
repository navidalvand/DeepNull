"""The offline pause port rejects malformed input before doing I/O."""

from hashlib import sha256

import pytest
from sqlalchemy import create_engine, event

from deepnull.models.registry_policy import Scope, Track
from deepnull.operations.registry_ops import RegistryPauseError, pause_registry_pointer

_SCOPE = Scope(grid_minutes=5, track=Track.MARKET_ONLY)
_REASON = sha256(b"synthetic QA reason").hexdigest()


@pytest.mark.parametrize(
    ("driver", "role", "generation", "reason"),
    [
        ("postgresql+psycopg", "deepnull_api", 0, _REASON),
        ("postgresql+psycopg", "deepnull_worker", 0, _REASON),
        ("postgresql+psycopg", "root", 0, _REASON),
        ("postgresql+psycopg", "deepnull_migrate", True, _REASON),
        ("postgresql+psycopg", "deepnull_migrate", -1, _REASON),
        ("postgresql+psycopg", "deepnull_migrate", 2**63, _REASON),
        ("postgresql+psycopg", "deepnull_migrate", 0, "unknown-reason-not-a-sha"),
        ("postgresql+psycopg", "deepnull_migrate", 0, _REASON.upper()),
    ],
)
def test_invalid_intent_or_nonmigrator_does_not_open_database(
    driver, role, generation, reason
) -> None:
    engine = create_engine(f"{driver}://{role}@127.0.0.1/deepnull_collectcheck_qa")

    def no_connect(*args, **kwargs):
        pytest.fail("A refused pause must not reach the database")

    event.listen(engine, "do_connect", no_connect)
    try:
        with pytest.raises(RegistryPauseError) as error:
            pause_registry_pointer(
                engine, scope=_SCOPE, expected_generation=generation, reason_sha256=reason
            )
        assert reason not in str(error.value)
    finally:
        engine.dispose()
