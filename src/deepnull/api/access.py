"""Token verification and a bounded two-principal limiter for this private deployment."""

from collections import deque
from collections.abc import Callable
from hashlib import sha256
from hmac import compare_digest
from math import ceil
from threading import Lock
from time import monotonic
from typing import Literal

from fastapi import HTTPException


class Access:
    def __init__(
        self,
        read: str | None,
        ops: str | None,
        limit: int,
        timer: Callable[[], float] = monotonic,
    ) -> None:
        if not 1 <= limit <= 600:
            raise ValueError("invalid private read rate limit")
        self._digests: dict[Literal["read", "ops"], bytes] = {}
        for role, token in (("read", read), ("ops", ops)):
            if token is not None:
                if not 32 <= len(token) <= 512 or not all(33 <= ord(c) <= 126 for c in token):
                    raise ValueError(
                        "each configured token must be 32-512 printable ASCII characters without spaces"
                    )
                self._digests["read" if role == "read" else "ops"] = sha256(token.encode()).digest()
        if len(set(self._digests.values())) != len(self._digests):
            raise ValueError("operator and read credentials must be distinct")
        self._limit = limit
        self._timer = timer
        self._lock = Lock()
        self._seen: dict[str, deque[float]] = {role: deque() for role in self._digests}

    def authorize(self, supplied: str | None) -> Literal["read", "ops"]:
        role: Literal["read", "ops"] | None = None
        if supplied is not None and 32 <= len(supplied) <= 512 and supplied.isascii():
            actual = sha256(supplied.encode()).digest()
            for candidate, expected in self._digests.items():
                if compare_digest(actual, expected):
                    role = candidate
        if role is None:
            raise HTTPException(401, headers={"WWW-Authenticate": "Bearer"})
        with self._lock:
            now = self._timer()
            recent = self._seen[role]
            while recent and recent[0] <= now - 60:
                recent.popleft()
            if len(recent) >= self._limit:
                raise HTTPException(429, headers={"Retry-After": str(ceil(recent[0] + 60 - now))})
            recent.append(now)
        return role
