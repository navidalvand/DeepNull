"""Signed, expiring read-only keyset cursors. No storage or authorization side effects."""

import base64
import binascii
import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from uuid import UUID

from deepnull.clock import as_utc

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)
_MAC_DOMAIN = b"deepnull.http.page.v1\0"
_HASH = re.compile(r"[a-f0-9]{64}")
_SEGMENT = re.compile(r"[a-zA-Z0-9_-]+")
_MAX_TOKEN = 768
_MAX_LIFETIME = timedelta(minutes=30)


class CursorError(ValueError):
    """Respond with an undifferentiated invalid cursor error."""


class PageScope(StrEnum):
    FORECASTS = "forecasts"
    NEWS = "news"
    MODELS = "models"


@dataclass(frozen=True, slots=True, kw_only=True)
class PageBoundary:
    """The last immutable sort key in a page; replay uses two descending keys."""

    at: datetime
    entity_id: UUID

    def __post_init__(self) -> None:
        if not isinstance(self.entity_id, UUID):
            raise CursorError("invalid cursor key")
        object.__setattr__(self, "at", as_utc(self.at))


def filter_digest(canonical_filter: bytes) -> str:
    """Hash normalized filters, visibility/cohort, and active order at the endpoint."""
    if type(canonical_filter) is not bytes or not 1 <= len(canonical_filter) <= 4096:
        raise CursorError("invalid cursor filters")
    return hashlib.sha256(canonical_filter).hexdigest()


def _utc_us(value: datetime) -> int:
    return (as_utc(value) - _EPOCH) // _MICROSECOND


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(segment: str) -> bytes:
    if not _SEGMENT.fullmatch(segment):
        raise CursorError("invalid cursor")
    try:
        packed = base64.b64decode(segment + "=" * (-len(segment) % 4), b"-_", validate=True)
    except binascii.Error:
        raise CursorError("invalid cursor") from None
    if _b64(packed) != segment:
        raise CursorError("invalid cursor")
    return packed


class CursorCodec:
    """Use a dedicated local 256-bit key, never the reader/operator access token.

    Tokens contain an integrity-protected position, not credentials or confidential
    filters. The caller must enforce authorization every request.
    """

    __slots__ = ("_key", "_lifetime")

    def __init__(self, *, key: bytes, lifetime: timedelta = timedelta(minutes=10)) -> None:
        if type(key) is not bytes or len(key) != 32:
            raise CursorError("a dedicated 32-byte cursor key is required")
        if not isinstance(lifetime, timedelta) or not timedelta(0) < lifetime <= _MAX_LIFETIME:
            raise CursorError("invalid cursor lifetime")
        self._key = key
        self._lifetime = lifetime

    def _mac(self, body: bytes) -> bytes:
        return hmac.digest(self._key, _MAC_DOMAIN + body, "sha256")

    def seal(
        self, boundary: PageBoundary, *, scope: PageScope, filters_sha256: str, now: datetime
    ) -> str:
        current = _utc_us(now)
        position = _utc_us(boundary.at)
        if (
            not isinstance(scope, PageScope)
            or not isinstance(filters_sha256, str)
            or not _HASH.fullmatch(filters_sha256)
            or position > current
        ):
            raise CursorError("invalid cursor scope, filters or position")
        payload = [
            1,
            scope.value,
            filters_sha256,
            position,
            boundary.entity_id.hex,
            current,
            current + self._lifetime // _MICROSECOND,
        ]
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("ascii")
        return _b64(body) + "." + _b64(self._mac(body))

    def open(
        self, token: str, *, scope: PageScope, filters_sha256: str, now: datetime
    ) -> PageBoundary:
        current = _utc_us(now)
        if (
            type(token) is not str
            or not 1 <= len(token) <= _MAX_TOKEN
            or token.count(".") != 1
            or not isinstance(scope, PageScope)
            or not isinstance(filters_sha256, str)
            or not _HASH.fullmatch(filters_sha256)
        ):
            raise CursorError("invalid cursor")
        left, right = token.split(".", 1)
        body, mac = _unb64(left), _unb64(right)
        if not hmac.compare_digest(self._mac(body), mac):
            raise CursorError("invalid cursor")
        try:
            version, label, digest, position, entity_id, issued, expiry = json.loads(body)
            if (
                type(version) is not int
                or version != 1
                or type(label) is not str
                or label != scope.value
                or type(digest) is not str
                or not _HASH.fullmatch(digest)
                or not hmac.compare_digest(digest, filters_sha256)
                or not all(type(v) is int for v in (position, issued, expiry))
                or not position <= issued <= current < expiry
                or expiry - issued != self._lifetime // _MICROSECOND
                or type(entity_id) is not str
            ):
                raise ValueError
            key = UUID(hex=entity_id)
            if key.hex != entity_id:
                raise ValueError
            return PageBoundary(at=_EPOCH + _MICROSECOND * position, entity_id=key)
        except (ValueError, TypeError, OverflowError, RecursionError):
            raise CursorError("invalid cursor") from None
