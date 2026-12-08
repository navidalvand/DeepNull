import json
from hashlib import sha256
from pathlib import Path

import pytest

from deepnull.cli import main


def test_preview_preserves_hash_and_rejects_noncausal_promotion(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "synthetic-parser-case.json"
    payload = b'[{"ts":"2024-06-01 10:00:00","p":"100"},{"ts":"2024-06-01 00:00:00","p":"100"}]'
    path.write_bytes(payload)
    args = ["data", "backfill", "--source", "pricedb", "--input", str(path), "--from", "2024-06-01"]
    assert main([*args, "--expected-sha256", sha256(payload).hexdigest()]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "VALIDATED_DRY_RUN"
    assert report["payload_sha256"] == sha256(payload).hexdigest()
    assert report["first_event_at"] == "2024-06-01T06:30:00Z"
    assert report["valid_rows"] == 1 and report["excluded_calendar_rows"] == 1
    assert report["forecast_eligible"] is False
    assert report["writes_to_database"] is False
    assert report["network_attempted"] is False
    assert "price" not in report and report["availability_basis"] == "UNKNOWN"
    assert main([*args, "--expected-sha256", "0" * 64]) == 2
    assert "DIGEST_MISMATCH" in capsys.readouterr().err


def test_apply_fails_closed_before_opening_unadmitted_archive(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert (
        main(["data", "backfill", "--source", "pricedb", "--input", "does-not-exist", "--apply"])
        == 2
    )
    assert "not admitted" in capsys.readouterr().err
