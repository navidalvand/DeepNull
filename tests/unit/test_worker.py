import json
import signal
from collections.abc import Callable

import pytest

from deepnull import worker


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
