"""Fictional provider-shaped bytes for the metadata audit; no market dataset."""

import json
import os
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest

from deepnull.cli import main
from deepnull.collectors.navasan_audit import NavasanAuditError, audit_navasan_days

DAY = "1404-01-02"
ORIGIN = datetime(2025, 3, 22, 8, tzinfo=UTC)
CHECK = datetime(2025, 3, 24, tzinfo=UTC)
NAME = f"{DAY}.18ayar.json"


def encoded(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False).encode()


def row(offset: int, value: object = "35792", *, day: str = DAY) -> dict[str, object]:
    return {
        "date": day,
        "timestamp": int((ORIGIN + timedelta(seconds=offset)).timestamp()),
        "value": value,
        "change": "",
    }


def setup(directory: Path, gold: bytes, fx: bytes, *, day: str = DAY) -> str:
    (directory / f"{day}.18ayar.json").write_bytes(gold)
    (directory / f"{day}.usd_sell.json").write_bytes(fx)
    manifest = [
        {"date": day, "gold_sha256": sha256(gold).hexdigest(), "usd_sha256": sha256(fx).hexdigest()}
    ]
    content = encoded(manifest)
    (directory / "manifest.json").write_bytes(content)
    return sha256(content).hexdigest()


def test_event_time_support_is_not_admission_or_a_label(tmp_path: Path) -> None:
    gold = encoded(
        [
            row(0, "۳۵۷۹۲"),
            row(3600),
            row(0, 35792),
            row(7200),
            row(180),
            row(180, 35788),
            row(10800),
        ]
    )
    fx = encoded([row(-900, 19), row(3601, 21), row(6300, "22"), row(7201, "23")])
    digest = setup(tmp_path, gold, fx)
    report = audit_navasan_days(tmp_path, manifest_sha256=digest, checked_at=CHECK)
    assert report["provider_update_time_coverage"] == {
        "gold_update_time_hour_pairs": 3,
        "pairs_with_prior_or_equal_fx_update": 2,
        "nonoverlapping_pairs_with_prior_or_equal_fx_update": 2,
    }
    assert report["admission"] == "RESEARCH_ONLY"
    assert report["historical_availability"] == "UNKNOWN"
    assert report["session_calendar"] == "UNVERIFIED"
    assert report["forecast_eligible"] is report["writes_to_database"] is False
    assert report["days"][0]["18ayar"] == {  # type: ignore[index]
        "input_rows": 7,
        "unambiguous_update_times": 4,
        "duplicate_price_time_rows": 1,
        "conflicting_update_times": 1,
        "rows_at_conflicting_update_times": 2,
        "first_update_at": "2025-03-22T08:00:00Z",
        "last_update_at": "2025-03-22T11:00:00Z",
        "spacing_p50_seconds": 3600,
        "spacing_p95_seconds": 3600,
        "gaps_over_hour": 0,
        "reported_unit": "UNVERIFIED",
        "sha256": sha256(gold).hexdigest(),
    }
    assert "35792" not in json.dumps(report)


def test_tolerance_edge_and_touching_windows_are_conservative(tmp_path: Path) -> None:
    gold = encoded([row(0), row(3600), row(7500), row(11701)])
    fx = encoded([row(0, 10), row(3600, 10), row(7500, 10)])
    report = audit_navasan_days(
        tmp_path, manifest_sha256=setup(tmp_path, gold, fx), checked_at=CHECK
    )
    assert report["provider_update_time_coverage"] == {
        "gold_update_time_hour_pairs": 2,
        "pairs_with_prior_or_equal_fx_update": 2,
        "nonoverlapping_pairs_with_prior_or_equal_fx_update": 1,
    }


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        (b'{"rows":[]}', "response shape"),
        (b'[{"date":"image","date":"evil"}]', "duplicate JSON key"),
        (b'[{"date":', "invalid JSON"),
        (b"\xff", "invalid JSON"),
        (b"NaN", "invalid numeric"),
        (b"1e50000", "invalid numeric"),
        (encoded([row(0, True)]), "indicative value"),
        (encoded([row(0, -1)]), "indicative value"),
        (encoded([row(0, "1,000")]), "numeric field"),
        (encoded([{**row(0), "timestamp": "1"}]), "invalid Unix"),
        (encoded([{**row(0), "timestamp": 1.0}]), "invalid Unix"),
        (encoded([{**row(0), "timestamp": 9999999999999}]), "invalid Unix"),
        (encoded([{**row(0), "change": False}]), "invalid change"),
        (encoded([{**row(0), "change": "n/a"}]), "numeric field"),
        (encoded([{**row(0), "symbol": "other"}]), "row schema"),
        (encoded([row(0, day="1404-01-03")]), "differs from requested"),
        (encoded([row(0, day="1404-12-32")]), "Jalali day"),
        (encoded([row(3600 * 24)]), "does not match historical"),
        (b"[" + b"{}," * 4096 + b"{}]", "response shape or size"),
    ],
)
def test_invalid_responses_are_rejected(tmp_path: Path, payload: bytes, reason: str) -> None:
    digest = setup(tmp_path, payload, b"[]")
    with pytest.raises(NavasanAuditError, match=reason):
        audit_navasan_days(tmp_path, manifest_sha256=digest, checked_at=CHECK)


def test_missing_or_changed_bytes_never_partially_pass(tmp_path: Path) -> None:
    digest = setup(tmp_path, b"[]", b"[]")
    with pytest.raises(NavasanAuditError, match="expected lowercase"):
        audit_navasan_days(tmp_path, manifest_sha256=digest.upper(), checked_at=CHECK)
    with pytest.raises(NavasanAuditError, match="audit clock"):
        audit_navasan_days(tmp_path, manifest_sha256=digest, checked_at=CHECK.replace(tzinfo=None))
    (tmp_path / NAME).write_bytes(b"[ ]")
    with pytest.raises(NavasanAuditError, match="digest mismatch"):
        audit_navasan_days(tmp_path, manifest_sha256=digest, checked_at=CHECK)
    (tmp_path / NAME).unlink()
    with pytest.raises(NavasanAuditError, match="unable to open"):
        audit_navasan_days(tmp_path, manifest_sha256=digest, checked_at=CHECK)


def test_duplicate_current_and_unrecognized_manifest_rows_are_not_accepted(tmp_path: Path) -> None:
    digest = setup(tmp_path, b"[]", b"[]")
    with pytest.raises(NavasanAuditError, match="current, or future"):
        audit_navasan_days(tmp_path, manifest_sha256=digest, checked_at=ORIGIN)
    path = tmp_path / "manifest.json"
    initial = json.loads(path.read_bytes())
    for rows, reason in [
        (initial * 2, "duplicate"),
        ([{**initial[0], "extra": False}], "manifest entry"),
        (initial * 61, "one to sixty"),
        ([], "one to sixty"),
        ([{**initial[0], "date": "0123-../."}], "Jalali day"),
    ]:
        raw = encoded(rows)
        path.write_bytes(raw)
        with pytest.raises(NavasanAuditError, match=reason):
            audit_navasan_days(tmp_path, manifest_sha256=sha256(raw).hexdigest(), checked_at=CHECK)


def test_nonregular_input_never_blocks_or_follows_symlinks(tmp_path: Path) -> None:
    digest = setup(tmp_path, b"[]", b"[]")
    body = tmp_path / NAME
    body.unlink()
    os.mkfifo(body)
    with pytest.raises(NavasanAuditError, match="regular file"):
        audit_navasan_days(tmp_path, manifest_sha256=digest, checked_at=CHECK)
    body.unlink()
    body.symlink_to(tmp_path / f"{DAY}.usd_sell.json")
    with pytest.raises(NavasanAuditError, match="unable to open"):
        audit_navasan_days(tmp_path, manifest_sha256=digest, checked_at=CHECK)


def test_refuse_exact_same_nonempty_payload(tmp_path: Path) -> None:
    raw = encoded([row(0)])
    digest = setup(tmp_path, raw, raw)
    with pytest.raises(NavasanAuditError, match="same response"):
        audit_navasan_days(tmp_path, manifest_sha256=digest, checked_at=CHECK)


def test_entry_point_metadata_only(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    digest = setup(tmp_path, b"[ ]", b"[ ]")
    args = ["data", "audit-navasan", "--directory", str(tmp_path), "--manifest-sha256"]
    assert main([*args, digest]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert (
        json.loads(captured.out)["provider_update_time_coverage"]["gold_update_time_hour_pairs"]
        == 0
    )
    assert main([*args, "not-a-digest"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "not-a-digest" not in captured.err
    assert "SHA-256" in captured.err
