import json
import socket
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Never

import pytest
from sqlalchemy.engine import Engine

from deepnull import cli
from deepnull.clock import utc_iso
from deepnull.features import fixture_dataset
from deepnull.storage.manifests import DataMode
from deepnull.storage.parquet import read_verified_dataset


def _forbidden(*args: object, **kwargs: object) -> Never:
    pytest.fail("offline fixture audit attempted an external or persistent action")


def test_fixture_coverage_is_deterministic_and_requires_only_core(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DEEPNULL_PROFILE", "inapplicable-to-offline-audit")
    monkeypatch.setattr(cli, "load_catalog", _forbidden)
    monkeypatch.setattr(cli, "load_config", _forbidden)
    monkeypatch.setattr(cli, "load_deployment", _forbidden)
    monkeypatch.setattr(socket.socket, "connect", _forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", _forbidden)
    monkeypatch.setattr(Engine, "connect", _forbidden)
    monkeypatch.setattr(fixture_dataset, "write_dataset", _forbidden)
    monkeypatch.setitem(sys.modules, "polars", None)

    assert cli.main(["data", "audit-fixture"]) == 0
    first = capsys.readouterr()
    report = json.loads(first.out)
    assert first.err == "" and len(first.out.splitlines()) == 1
    assert cli.main(["data", "audit-fixture"]) == 0
    assert capsys.readouterr() == first
    assert not list(tmp_path.iterdir())
    assert report["schema"] == "deepnull.fixture-coverage.v1"
    assert report["status"] == "FIXTURE_COVERAGE_EVALUATED"
    assert report["data_mode"] == "FIXTURE"
    assert report["authentic_data_validation_established"] is False
    assert report["statistical_independence_established"] is False
    assert "g2" not in first.out.lower() and "publication_mode" not in report
    assert report["evaluated_at"] == "2025-01-09T16:00:00Z"
    population = report["population"]
    assert population["declared_session_count"] == 8
    assert population["declared_cutoffs_per_session"] == 13
    assert population["grid_minutes"] == 30
    assert population["horizon_minutes"] == 60
    assert report["coverage"] == {
        "scheduled": 104,
        "open_slots": 104,
        "closed_slots": 0,
        "unknown_slots": 0,
        "open_missing_snapshots": 0,
        "open_available_by_asset": {
            "GOLD_18K_IRR_PER_GRAM": 104,
            "USD_IRR_FREE": 104,
            "XAUUSD_USD_PER_TROY_OZ": 104,
        },
        "open_all_required": 104,
        "open_co_coverage_fraction": 1.0,
        "open_co_coverage_formula": "open_all_required / open_slots",
    }
    assert report["labels"]["paired_classes"] == {"UP": 24, "FLAT": 40, "DOWN": 40}
    assert report["scheduled_nonoverlap"]["open_cutoff_count"] == 40
    assert report["scheduled_nonoverlap"]["paired_resolved"] == 40
    assert report["scheduled_nonoverlap"]["paired_classes"] == {"UP": 0, "FLAT": 16, "DOWN": 24}


def test_fixture_audit_matches_persisted_dataset_origins_and_label_classes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pytest.importorskip("polars")
    assert cli.main(["data", "audit-fixture"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert (
        cli.main(
            [
                "features",
                "build",
                "--grid",
                "verified",
                "--fixture",
                "--artifact-root",
                str(tmp_path),
                "--code-commit",
                "b" * 40,
            ]
        )
        == 0
    )
    receipt = json.loads(capsys.readouterr().out)
    _, rows = read_verified_dataset(
        tmp_path, mode=DataMode.FIXTURE, dataset_id=receipt["dataset_id"]
    )
    assert len(rows) == report["coverage"]["scheduled"]
    assert utc_iso(rows[0].origin_utc) == report["population"]["first_scheduled_cutoff"]
    assert utc_iso(rows[-1].origin_utc) == report["population"]["last_scheduled_cutoff"]
    assert all(row.mode is DataMode.FIXTURE for row in rows)

    selected = {datetime.fromisoformat(t) for t in report["scheduled_nonoverlap"]["open_cutoffs"]}
    assert selected <= {row.origin_utc for row in rows}
    labels: Counter[str] = Counter({"UP": 0, "FLAT": 0, "DOWN": 0})
    subset = labels.copy()
    for row in rows:
        assert row.label is not None
        assert row.label.label_available_at <= datetime.fromisoformat(report["evaluated_at"])
        assert all(
            row.features[key] is not None for key in ("gold_price", "usd_price", "xau_price")
        )
        labels[row.label.direction.value] += 1
        if row.origin_utc in selected:
            subset[row.label.direction.value] += 1
    assert labels == report["labels"]["paired_classes"]
    assert subset == report["scheduled_nonoverlap"]["paired_classes"]


def test_fixture_audit_is_explicit_and_never_replaces_authentic_readiness(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["data", "audit"]) == 0
    before = capsys.readouterr().out
    assert json.loads(before)["status"] == "BLOCKED_FOR_1H_VALIDATION"
    with pytest.raises(SystemExit) as options:
        cli.main(["data", "audit-fixture", "--registry", "unexpected.yaml"])
    assert options.value.code == 2
    capsys.readouterr()

    def malformed() -> Never:
        raise ValueError("unsafe fixture internals")

    monkeypatch.setattr(fixture_dataset, "audit_fixture_dataset", malformed)
    assert cli.main(["data", "audit-fixture"]) == 2
    refused = capsys.readouterr()
    assert refused.out == ""
    assert refused.err == "deepnull: synthetic fixture coverage audit refused\n"
    assert cli.main(["data", "audit"]) == 0
    assert capsys.readouterr().out == before
