"""Offline concurrency, state and clock tests; no Jev transport or budget."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest

from deepnull.news.jev_circuit import (
    JevCircuit,
    JevCircuitAvailability,
    JevCircuitCompletion,
    JevCircuitLease,
    JevCircuitOutcome,
    JevCircuitPhase,
)

_SECOND = 1_000_000_000


class Clock:
    def __init__(self) -> None:
        self.now = 0

    def __call__(self) -> int:
        return self.now


def _lease(circuit: JevCircuit) -> JevCircuitLease:
    lease = circuit.try_acquire()
    assert lease is not None
    return lease


def test_default_inactive_never_reads_clock() -> None:
    def unexpected_clock() -> int:
        pytest.fail("inactive circuit must not sample a clock")

    circuit = JevCircuit(clock_ns=unexpected_clock)
    state = circuit.snapshot()
    assert state.phase is JevCircuitPhase.INACTIVE
    assert state.availability is JevCircuitAvailability.INACTIVE
    assert state.limit == 1 and state.in_flight == 0
    assert state.last_failure is None and state.retry_after_ns is None
    assert circuit.try_acquire() is None
    circuit.deactivate()
    assert circuit.snapshot() == state


@pytest.mark.parametrize(
    "args",
    (
        {"active": 1},
        {"limit": False},
        {"limit": 0},
        {"limit": 5},
        {"cooldown_seconds": 1.0},
        {"cooldown_seconds": 0},
        {"cooldown_seconds": 301},
        {"attempt_timeout_seconds": True},
        {"attempt_timeout_seconds": 0},
        {"attempt_timeout_seconds": 31},
        {"clock_ns": None},
    ),
)
def test_injected_settings_have_strict_finite_bounds(args: dict[str, object]) -> None:
    with pytest.raises(ValueError, match=r"^Invalid local Jev circuit bounds or clock$"):
        JevCircuit(**args)  # type: ignore[arg-type]


def test_normal_reservations_release_only_their_own_slots() -> None:
    clock = Clock()
    circuit = JevCircuit(active=True, limit=2, clock_ns=clock)
    assert circuit.snapshot().availability is JevCircuitAvailability.READY
    one = _lease(circuit)
    assert not one.probe and one.deadline_ns == 10 * _SECOND
    assert circuit.snapshot().availability is JevCircuitAvailability.READY
    two = _lease(circuit)
    assert circuit.try_acquire() is None
    assert circuit.snapshot().availability is JevCircuitAvailability.SATURATED
    assert circuit.snapshot().in_flight == 2

    assert circuit.complete(one, JevCircuitOutcome.CANCELLED) is JevCircuitCompletion.ACCEPTED
    assert circuit.complete(one, JevCircuitOutcome.OUTAGE) is JevCircuitCompletion.UNRECOGNIZED
    assert circuit.snapshot().in_flight == 1
    assert circuit.complete(two, JevCircuitOutcome.SUCCESS) is JevCircuitCompletion.ACCEPTED
    assert circuit.snapshot().in_flight == 0
    assert circuit.snapshot().last_failure is None


def test_outage_and_previous_generation_success_never_close_local_breaker() -> None:
    clock = Clock()
    circuit = JevCircuit(active=True, cooldown_seconds=3, limit=2, clock_ns=clock)
    failed, previous = _lease(circuit), _lease(circuit)
    assert circuit.complete(failed, JevCircuitOutcome.OUTAGE) is JevCircuitCompletion.ACCEPTED
    after = circuit.snapshot()
    assert after.phase is JevCircuitPhase.OPEN and after.in_flight == 1
    assert after.availability is JevCircuitAvailability.COOLDOWN
    assert after.last_failure is JevCircuitOutcome.OUTAGE and after.retry_after_ns == 3 * _SECOND
    clock.now = 3 * _SECOND - 1
    assert circuit.try_acquire() is None
    assert circuit.snapshot().retry_after_ns == 1
    clock.now += 1
    state = circuit.snapshot()
    assert state.phase is JevCircuitPhase.HALF_OPEN
    assert state.availability is JevCircuitAvailability.DRAINING
    assert state.retry_after_ns is None and state.last_failure is JevCircuitOutcome.OUTAGE
    assert circuit.try_acquire() is None
    assert (
        circuit.complete(previous, JevCircuitOutcome.SUCCESS) is JevCircuitCompletion.STALE_RELEASED
    )
    assert circuit.snapshot().availability is JevCircuitAvailability.PROBE_READY
    probe = _lease(circuit)
    assert probe.probe
    assert circuit.snapshot().availability is JevCircuitAvailability.PROBE_IN_FLIGHT
    assert circuit.complete(probe, JevCircuitOutcome.SUCCESS) is JevCircuitCompletion.ACCEPTED
    assert circuit.snapshot().phase is JevCircuitPhase.CLOSED
    assert circuit.snapshot().last_failure is None


def test_exact_deadlines_trip_without_releasing_transport_slots() -> None:
    clock = Clock()
    circuit = JevCircuit(active=True, cooldown_seconds=2, attempt_timeout_seconds=1, clock_ns=clock)
    lease = _lease(circuit)
    clock.now = lease.deadline_ns - 1
    assert circuit.snapshot().availability is JevCircuitAvailability.SATURATED
    clock.now += 1
    assert circuit.snapshot().last_failure is JevCircuitOutcome.TIMEOUT
    assert circuit.snapshot().in_flight == 1
    clock.now += 2 * _SECOND
    assert circuit.snapshot().availability is JevCircuitAvailability.DRAINING
    assert circuit.try_acquire() is None
    assert (
        circuit.complete(lease, JevCircuitOutcome.CANCELLED) is JevCircuitCompletion.STALE_RELEASED
    )
    probe = _lease(circuit)
    assert probe.probe and probe.deadline_ns == 4 * _SECOND
    clock.now = probe.deadline_ns
    # A transport success delivered at an expired probe lease cannot close it.
    assert circuit.complete(probe, JevCircuitOutcome.SUCCESS) is JevCircuitCompletion.STALE_RELEASED
    after = circuit.snapshot()
    assert after.phase is JevCircuitPhase.OPEN and after.last_failure is JevCircuitOutcome.TIMEOUT
    assert after.retry_after_ns == 2 * _SECOND and after.in_flight == 0


@pytest.mark.parametrize(
    ("outcome", "last_failure"),
    [
        (JevCircuitOutcome.CANCELLED, JevCircuitOutcome.OUTAGE),
        (JevCircuitOutcome.OUTAGE, JevCircuitOutcome.OUTAGE),
        (JevCircuitOutcome.TIMEOUT, JevCircuitOutcome.TIMEOUT),
    ],
)
def test_failed_or_cancelled_probe_reopens_fresh_cooldown_without_claiming_recovery(
    outcome: JevCircuitOutcome, last_failure: JevCircuitOutcome
) -> None:
    clock = Clock()
    circuit = JevCircuit(active=True, cooldown_seconds=5, clock_ns=clock)
    assert (
        circuit.complete(_lease(circuit), JevCircuitOutcome.OUTAGE) is JevCircuitCompletion.ACCEPTED
    )
    clock.now = 5 * _SECOND
    probe = _lease(circuit)
    clock.now += _SECOND
    assert circuit.complete(probe, outcome) is JevCircuitCompletion.ACCEPTED
    assert circuit.snapshot().retry_after_ns == 5 * _SECOND
    assert circuit.snapshot().last_failure is last_failure
    assert circuit.snapshot().availability is JevCircuitAvailability.COOLDOWN
    assert circuit.try_acquire() is None


def test_foreign_copied_duplicate_or_invalid_completion_cannot_change_health() -> None:
    clock = Clock()
    circuit = JevCircuit(active=True, clock_ns=clock)
    other = JevCircuit(active=True, clock_ns=clock)
    original, foreign = _lease(circuit), _lease(other)
    for unowned in (foreign, replace(original), object()):
        assert (
            circuit.complete(
                unowned,
                JevCircuitOutcome.TIMEOUT,  # type: ignore[arg-type]
            )
            is JevCircuitCompletion.UNRECOGNIZED
        )
    with pytest.raises(ValueError, match=r"^Invalid local Jev circuit outcome$"):
        circuit.complete(original, "SUCCESS")  # type: ignore[arg-type]
    assert circuit.snapshot().in_flight == 1
    assert circuit.complete(original, JevCircuitOutcome.SUCCESS) is JevCircuitCompletion.ACCEPTED
    assert circuit.complete(original, JevCircuitOutcome.OUTAGE) is JevCircuitCompletion.UNRECOGNIZED
    assert circuit.snapshot().phase is JevCircuitPhase.CLOSED
    assert other.snapshot().in_flight == 1


def test_operator_disable_fences_even_an_inflight_probe() -> None:
    clock = Clock()
    circuit = JevCircuit(active=True, cooldown_seconds=1, clock_ns=clock)
    assert (
        circuit.complete(_lease(circuit), JevCircuitOutcome.OUTAGE) is JevCircuitCompletion.ACCEPTED
    )
    clock.now = _SECOND
    probe = _lease(circuit)
    circuit.deactivate()
    assert circuit.try_acquire() is None
    assert circuit.snapshot().in_flight == 1
    assert circuit.complete(probe, JevCircuitOutcome.SUCCESS) is JevCircuitCompletion.STALE_RELEASED
    circuit.deactivate()
    assert circuit.snapshot().availability is JevCircuitAvailability.INACTIVE
    assert circuit.snapshot().in_flight == 0
    assert circuit.snapshot().last_failure is JevCircuitOutcome.OUTAGE


@pytest.mark.parametrize("bad_clock_value", [True, -1, 0.1, 1 << 64])
def test_bad_clock_values_fail_closed(bad_clock_value: object) -> None:
    circuit = JevCircuit(active=True, clock_ns=lambda: bad_clock_value)  # type: ignore[arg-type,return-value]
    assert circuit.try_acquire() is None
    state = circuit.snapshot()
    assert state.phase is JevCircuitPhase.INACTIVE
    assert state.availability is JevCircuitAvailability.CLOCK_INVALID
    assert state.in_flight == 0


def test_clock_exception_is_redacted_and_backwards_ticks_cannot_reset_an_epoch() -> None:
    def bad_clock() -> int:
        raise RuntimeError("sensitive local diagnostic must not escape")

    refused = JevCircuit(active=True, clock_ns=bad_clock)
    assert refused.snapshot().availability is JevCircuitAvailability.CLOCK_INVALID
    assert "sensitive" not in repr(refused.snapshot())

    clock = Clock()
    clock.now = _SECOND
    circuit = JevCircuit(active=True, clock_ns=clock)
    lease = _lease(circuit)
    clock.now = 0
    assert circuit.snapshot().availability is JevCircuitAvailability.CLOCK_INVALID
    clock.now = 2 * _SECOND
    assert circuit.complete(lease, JevCircuitOutcome.SUCCESS) is JevCircuitCompletion.STALE_RELEASED
    assert circuit.try_acquire() is None and circuit.snapshot().in_flight == 0


def test_eight_simultaneous_half_open_callers_can_reserve_only_one_probe() -> None:
    clock = Clock()
    circuit = JevCircuit(active=True, cooldown_seconds=1, limit=4, clock_ns=clock)
    assert (
        circuit.complete(_lease(circuit), JevCircuitOutcome.OUTAGE) is JevCircuitCompletion.ACCEPTED
    )
    clock.now = _SECOND
    barrier = Barrier(8, timeout=5)

    def try_probe() -> JevCircuitLease | None:
        barrier.wait()
        return circuit.try_acquire()

    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = tuple(executor.submit(try_probe) for _ in range(8))
        results = [future.result(timeout=6) for future in futures]
    leases = [lease for lease in results if lease is not None]
    assert len(leases) == 1 and leases[0].probe
    assert circuit.snapshot().in_flight == 1
    assert circuit.try_acquire() is None
    assert circuit.complete(leases[0], JevCircuitOutcome.SUCCESS) is JevCircuitCompletion.ACCEPTED
    assert circuit.snapshot().availability is JevCircuitAvailability.READY
