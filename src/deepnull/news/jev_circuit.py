"""Local advisory Jev circuit and backpressure. No transport or admission.

The independently approved transport owner must still check authorization,
sharing, quota and spend guards, and enforce the real transport timeout. A
reservation only consumes one local slot. Owners must acknowledge the end of
the underlying operation, including cancellation, before that slot can be
reused. This module does not send, schedule, retry or cancel any request.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from threading import Lock
from time import monotonic_ns
from typing import Final, Literal

_SECOND: Final = 1_000_000_000
_MAX_COOLDOWN_SECONDS: Final = 300
# Preserve a signed-64-bit interval for any computed local deadline.
_MAX_CLOCK_NS: Final = (1 << 63) - 1 - _MAX_COOLDOWN_SECONDS * _SECOND


class JevCircuitPhase(StrEnum):
    INACTIVE = "INACTIVE"
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


class JevCircuitAvailability(StrEnum):
    INACTIVE = "INACTIVE"
    CLOCK_INVALID = "CLOCK_INVALID"
    READY = "READY"
    SATURATED = "SATURATED"
    COOLDOWN = "COOLDOWN"
    DRAINING = "DRAINING"
    PROBE_READY = "PROBE_READY"
    PROBE_IN_FLIGHT = "PROBE_IN_FLIGHT"


class JevCircuitOutcome(StrEnum):
    SUCCESS = "SUCCESS"
    OUTAGE = "OUTAGE"
    TIMEOUT = "TIMEOUT"
    CANCELLED = "CANCELLED"


type JevCircuitFailure = Literal[JevCircuitOutcome.OUTAGE, JevCircuitOutcome.TIMEOUT]


class JevCircuitCompletion(StrEnum):
    ACCEPTED = "ACCEPTED"
    STALE_RELEASED = "STALE_RELEASED"
    UNRECOGNIZED = "UNRECOGNIZED"


@dataclass(frozen=True, slots=True, eq=False)
class JevCircuitLease:
    """Identity-based local reservation, not transferable to another instance."""

    probe: bool
    deadline_ns: int
    _epoch: object = field(repr=False)


@dataclass(frozen=True, slots=True)
class JevCircuitSnapshot:
    """Local capacity only, not a provider health or permission claim."""

    phase: JevCircuitPhase
    availability: JevCircuitAvailability
    in_flight: int
    limit: int
    last_failure: JevCircuitFailure | None
    retry_after_ns: int | None


class JevCircuit:
    """Bounded, thread-safe reservations. Default inactive; no reactivation method.

    The injected monotonic clock must be fast, nonblocking and non-reentrant.
    State advances only when observed or used. A deadline expires the circuit
    generation, but never silently pretends the underlying operations stopped.
    """

    def __init__(
        self,
        *,
        active: bool = False,
        limit: int = 1,
        cooldown_seconds: int = 30,
        attempt_timeout_seconds: int = 10,
        clock_ns: Callable[[], int] = monotonic_ns,
    ) -> None:
        if (
            type(active) is not bool
            or type(limit) is not int
            or not 1 <= limit <= 4
            or type(cooldown_seconds) is not int
            or not 1 <= cooldown_seconds <= _MAX_COOLDOWN_SECONDS
            or type(attempt_timeout_seconds) is not int
            or not 1 <= attempt_timeout_seconds <= 30
            or not callable(clock_ns)
        ):
            raise ValueError("Invalid local Jev circuit bounds or clock")
        self._lock = Lock()
        self._phase = JevCircuitPhase.CLOSED if active else JevCircuitPhase.INACTIVE
        self._limit = limit
        self._cooldown_ns = cooldown_seconds * _SECOND
        self._attempt_ns = attempt_timeout_seconds * _SECOND
        self._clock = clock_ns
        self._clock_invalid = False
        self._last_ns: int | None = None
        self._retry_at: int | None = None
        self._last_failure: JevCircuitFailure | None = None
        self._epoch = object()
        self._leases: set[JevCircuitLease] = set()

    def _disable(self) -> None:
        self._phase = JevCircuitPhase.INACTIVE
        self._retry_at = None
        self._epoch = object()

    def deactivate(self) -> None:
        """Permanently stop new reservations and fence outstanding results."""
        with self._lock:
            self._disable()

    def _open(self, now: int, failure: JevCircuitFailure | None = None) -> None:
        self._phase = JevCircuitPhase.OPEN
        self._retry_at = now + self._cooldown_ns
        if failure is not None:
            self._last_failure = failure
        self._epoch = object()

    def _refresh(self) -> int | None:
        if self._phase is JevCircuitPhase.INACTIVE:
            return None
        try:
            now = self._clock()
        except Exception:
            # No raw clock/provider exception can enter the state or caller result.
            self._clock_invalid = True
            self._disable()
            return None
        if (
            type(now) is not int
            or not 0 <= now <= _MAX_CLOCK_NS
            or (self._last_ns is not None and now < self._last_ns)
        ):
            self._clock_invalid = True
            self._disable()
            return None
        self._last_ns = now
        if any(lease._epoch is self._epoch and now >= lease.deadline_ns for lease in self._leases):
            self._open(now, JevCircuitOutcome.TIMEOUT)
        if self._retry_at is not None and now >= self._retry_at:
            self._phase = JevCircuitPhase.HALF_OPEN
            self._retry_at = None
        return now

    def _availability(self) -> JevCircuitAvailability:
        if self._phase is JevCircuitPhase.INACTIVE:
            return (
                JevCircuitAvailability.CLOCK_INVALID
                if self._clock_invalid
                else JevCircuitAvailability.INACTIVE
            )
        if self._phase is JevCircuitPhase.OPEN:
            return JevCircuitAvailability.COOLDOWN
        if self._phase is JevCircuitPhase.HALF_OPEN:
            if not self._leases:
                return JevCircuitAvailability.PROBE_READY
            if any(lease._epoch is self._epoch for lease in self._leases):
                return JevCircuitAvailability.PROBE_IN_FLIGHT
            return JevCircuitAvailability.DRAINING
        return (
            JevCircuitAvailability.SATURATED
            if len(self._leases) >= self._limit
            else JevCircuitAvailability.READY
        )

    def snapshot(self) -> JevCircuitSnapshot:
        """Report advisory state without consuming a slot or checking the vendor."""
        with self._lock:
            now = self._refresh()
            return JevCircuitSnapshot(
                self._phase,
                self._availability(),
                len(self._leases),
                self._limit,
                self._last_failure,
                self._retry_at - now if self._retry_at is not None and now is not None else None,
            )

    def try_acquire(self) -> JevCircuitLease | None:
        """Reserve one slot without blocking for capacity, or return no lease."""
        with self._lock:
            now = self._refresh()
            availability = self._availability()
            if now is None or availability not in (
                JevCircuitAvailability.READY,
                JevCircuitAvailability.PROBE_READY,
            ):
                return None
            lease = JevCircuitLease(
                availability is JevCircuitAvailability.PROBE_READY,
                now + self._attempt_ns,
                self._epoch,
            )
            self._leases.add(lease)
            return lease

    def complete(self, lease: JevCircuitLease, outcome: JevCircuitOutcome) -> JevCircuitCompletion:
        """Release only this reservation when its real operation has ended.

        An expired or previous-generation result may release its own slot but
        cannot clear the circuit, replace its failure, or shorten a cooldown.
        Cancellation of a probe is not evidence that the provider recovered.
        """
        if not isinstance(outcome, JevCircuitOutcome):
            raise ValueError("Invalid local Jev circuit outcome")
        with self._lock:
            if type(lease) is not JevCircuitLease or lease not in self._leases:
                return JevCircuitCompletion.UNRECOGNIZED
            now = self._refresh()
            self._leases.remove(lease)
            if now is None or lease._epoch is not self._epoch:
                return JevCircuitCompletion.STALE_RELEASED
            if outcome is JevCircuitOutcome.OUTAGE or outcome is JevCircuitOutcome.TIMEOUT:
                self._open(now, outcome)
            elif lease.probe:
                if outcome is JevCircuitOutcome.SUCCESS:
                    self._phase = JevCircuitPhase.CLOSED
                    self._last_failure = None
                    self._epoch = object()
                else:
                    self._open(now)
            return JevCircuitCompletion.ACCEPTED
