from datetime import UTC, datetime, timedelta, timezone
from uuid import UUID

import pytest

from deepnull.api.cursor import CursorCodec, CursorError, PageBoundary, PageScope, filter_digest

_NOW = datetime(2026, 12, 8, 21, 0, 0, 100000, tzinfo=UTC)
_BOUNDARY = PageBoundary(
    at=(_NOW - timedelta(seconds=1, microseconds=6)).astimezone(timezone(timedelta(hours=3))),
    entity_id=UUID(int=42),
)
_FILTER = filter_digest(b'{"data_mode":"FIXTURE","visibility":"read"}')
_SCOPE = PageScope.FORECASTS
_CODEC = CursorCodec(key=bytes(range(32)))


def _token() -> str:
    return _CODEC.seal(_BOUNDARY, scope=_SCOPE, filters_sha256=_FILTER, now=_NOW)


def test_cursor_keeps_utc_microsecond_key_and_pinned_id() -> None:
    token = _token()
    assert _token() == token
    opened = _CODEC.open(token, scope=_SCOPE, filters_sha256=_FILTER, now=_NOW)
    assert opened == _BOUNDARY
    assert opened.at.tzinfo is UTC
    assert opened.at.microsecond == 99994
    assert opened.entity_id.int == 42


@pytest.mark.parametrize(
    ("scope", "digest", "elapsed"),
    [
        (PageScope.NEWS, _FILTER, timedelta(0)),
        (_SCOPE, filter_digest(b'{"data_mode":"AUTHENTIC","visibility":"read"}'), timedelta(0)),
        (_SCOPE, filter_digest(b'{"data_mode":"FIXTURE","visibility":"operator"}'), timedelta(0)),
        (_SCOPE, _FILTER, timedelta(minutes=10)),
        (_SCOPE, _FILTER, -timedelta(microseconds=1)),
    ],
)
def test_wrong_scope_cohort_role_or_stale_token_fails(
    scope: PageScope, digest: str, elapsed: timedelta
) -> None:
    with pytest.raises(CursorError, match=r"^invalid cursor$"):
        _CODEC.open(_token(), scope=scope, filters_sha256=digest, now=_NOW + elapsed)


def test_expiry_boundary_is_exclusive() -> None:
    now = _NOW + timedelta(minutes=10) - timedelta(microseconds=1)
    assert _CODEC.open(_token(), scope=_SCOPE, filters_sha256=_FILTER, now=now) == _BOUNDARY


@pytest.mark.parametrize("damage", ["", "a" * 800, "____.x=", "a.b.c", "?.", "a.a"])
def test_malformed_rejected_without_detail(damage: str) -> None:
    with pytest.raises(CursorError, match=r"^invalid cursor$"):
        _CODEC.open(damage, scope=_SCOPE, filters_sha256=_FILTER, now=_NOW)


def test_tampering_and_key_rotation_reject_existing_token() -> None:
    token = _token()
    with pytest.raises(CursorError, match=r"^invalid cursor$"):
        _CODEC.open("C" + token[1:], scope=_SCOPE, filters_sha256=_FILTER, now=_NOW)
    with pytest.raises(CursorError, match=r"^invalid cursor$"):
        CursorCodec(key=b"a" * 32).open(token, scope=_SCOPE, filters_sha256=_FILTER, now=_NOW)


def test_configuration_rejects_bad_key_lifetime_and_future_key() -> None:
    with pytest.raises(CursorError, match="dedicated"):
        CursorCodec(key=b"ad-hoc")
    with pytest.raises(CursorError, match="lifetime"):
        CursorCodec(key=b"a" * 32, lifetime=timedelta(hours=1))
    with pytest.raises(CursorError, match="position"):
        _CODEC.seal(_BOUNDARY, scope=_SCOPE, filters_sha256=_FILTER, now=_NOW - timedelta(days=1))
    with pytest.raises(CursorError, match="filters"):
        filter_digest(b"x" * 4097)
