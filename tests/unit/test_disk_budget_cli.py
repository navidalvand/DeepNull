import json
from pathlib import Path

import pytest

from deepnull import cli
from deepnull.operations import disk_budget


@pytest.mark.parametrize(
    ("available", "pressure", "exit_code"),
    [(31, "NORMAL", 0), (30, "WARNING", 1), (15, "CRITICAL", 1), (-1, "UNKNOWN", 2)],
)
def test_cli_reads_one_volume_without_printing_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    available: int,
    pressure: str,
    exit_code: int,
) -> None:
    seen: list[Path] = []

    def sample(root: Path) -> disk_budget.DiskBudget:
        seen.append(root)
        return disk_budget.classify_disk_capacity(
            total_blocks=100, free_blocks=50, available_blocks=available, fragment_bytes=4096
        )

    monkeypatch.setattr(disk_budget, "probe_artifact_volume", sample)
    assert cli.main(["ops", "disk-budget", "--artifact-root", str(tmp_path)]) == exit_code
    output = capsys.readouterr()
    assert seen == [tmp_path]
    assert str(tmp_path) not in output.out + output.err
    assert output.err == ""
    result = json.loads(output.out)
    assert result["scope"] == "LOCAL_ARTIFACT_VOLUME_ONLY"
    assert result["pressure"] == pressure
    assert result["ledger"].startswith("PRESERVE_LEDGER")


def test_cli_fails_closed_for_an_unresolved_local_volume(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "nonexistent-volume"
    assert cli.main(["ops", "disk-budget", "--artifact-root", str(missing)]) == 2
    output = capsys.readouterr()
    assert str(missing) not in output.out + output.err
    assert not missing.exists()
    result = json.loads(output.out)
    assert result["pressure"] == "UNKNOWN"
    assert result["optional_work"] == "SUSPEND_OPTIONAL_WORK"
    assert result["total_bytes"] is None
