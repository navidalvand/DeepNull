"""Small, synchronous PostgreSQL entry points; fixture access is opt-in and DB-scoped."""

from .postgres import (
    FixtureBoundaryError,
    FixtureLoadResult,
    FixtureQuote,
    is_api_ready,
    is_ready,
    load_fixture,
    make_engine,
    read_fixture_latest,
)

__all__ = [
    "FixtureBoundaryError",
    "FixtureLoadResult",
    "FixtureQuote",
    "is_api_ready",
    "is_ready",
    "load_fixture",
    "make_engine",
    "read_fixture_latest",
]
