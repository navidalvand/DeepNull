import json
import signal
from collections.abc import Callable
from contextlib import contextmanager
from threading import Event

import pytest

from deepnull import worker
from deepnull.storage.jobs import SchedulerLost


def test_collect_only_worker_has_no_fake_collection(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DEEPNULL_DATABASE_URL", "postgresql+psycopg://user:pw@db/deepnull")
    monkeypatch.setenv("DEEPNULL_FIXTURE_MODE", "false")

    def immediately_shut_down(
        signum: signal.Signals, handler: Callable[[int, object], None]
    ) -> None:
        handler(signum, None)

    monkeypatch.setattr(worker.signal, "signal", immediately_shut_down)
    assert worker.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result == {
        "component": "worker",
        "mode": "COLLECT_ONLY",
        "state": "IDLE",
        "reason": "NO_ADMITTED_PROVIDER",
    }


@pytest.mark.parametrize("fixture_mode", ["true", "invalid", "false"])
def test_worker_rejects_invalid_or_fixture_runtime(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], fixture_mode: str
) -> None:
    monkeypatch.delenv("DEEPNULL_DATABASE_URL", raising=False)
    monkeypatch.setenv("DEEPNULL_FIXTURE_MODE", fixture_mode)
    assert worker.main() == 2
    assert "deepnull worker:" in capsys.readouterr().err


def test_worker_recovers_on_a_new_scheduler_session_without_starting_jobs(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stop = Event()
    waits: list[float] = []
    sessions: list[str] = []

    def wait(seconds: float) -> bool:
        waits.append(seconds)
        return stop.is_set()

    class Scheduler:
        def reconcile(self, *, max_jobs: int) -> tuple[object, ...]:
            assert max_jobs == 100
            if len(sessions) == 1:
                raise SchedulerLost("private detail that must not be logged")
            stop.set()
            return (object(),)

    @contextmanager
    def connect(_engine):
        sessions.append("opened")
        try:
            yield None if len(sessions) == 3 else Scheduler()
        finally:
            sessions.append("closed")

    monkeypatch.setattr(stop, "wait", wait)
    monkeypatch.setattr(worker, "scheduler_connection", connect)
    engine = worker.make_engine("postgresql+psycopg://user:pw@db/deepnull")
    try:
        worker.supervise_scheduler(engine, stop)
    finally:
        engine.dispose()
    assert sessions == ["opened", "closed"] * 3 and waits == [15] * 4
    log = capsys.readouterr().out
    assert "private detail" not in log
    assert [json.loads(line)["reason"] for line in log.splitlines()] == [
        "SCHEDULER_LOCK_ACQUIRED",
        "SCHEDULER_DB_UNAVAILABLE",
        "SCHEDULER_LOCK_HELD",
        "SCHEDULER_LOCK_ACQUIRED",
        "STALE_JOBS_RECONCILED",
    ]
