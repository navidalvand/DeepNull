"""Private fixture invalidation projection; the production storage port is mocked."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import cast
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from deepnull.api import fixture_forecast_port as fixture
from deepnull.api.main import create_app
from deepnull.clock import utc_iso
from deepnull.storage import forecast_invalidations as storage
from deepnull.storage.forecast_ledger import (
    FixtureForecastRow,
    FixtureLedgerError,
    FixtureOutcomeReason,
)

_READ = "private-fixture-detail-test-reader-token"
_HEADERS = {"Authorization": f"Bearer {_READ}"}
_ID = UUID(int=431)
_PATH = f"/v1/forecasts/{_ID}"
_AS_OF = datetime(2026, 12, 9, 8, tzinfo=UTC)
_ISSUED = _AS_OF + timedelta(seconds=3)
_CUT = _AS_OF + timedelta(hours=2, microseconds=19)
_TGT = _AS_OF + timedelta(hours=1)
_OFFSET = timezone(timedelta(hours=3, minutes=30))
_REASON = storage.FixtureInvalidationReason


def _forecast() -> FixtureForecastRow:
    return FixtureForecastRow(
        slot_id=UUID(int=432),
        asset_id="GOLD_18K_IRR_PER_GRAM",
        as_of=_AS_OF,
        target_at=_TGT,
        grid_minutes=30,
        slot_state="FINAL",
        forecast_id=_ID,
        issued_at=_ISSUED,
        forecast_status="NO_SIGNAL",
        reasons=("NO_APPROVED_MODEL",),
        outcome_status="PENDING",
        outcome_revision=None,
        resolved_at=None,
        actual_return=None,
        label=None,
        horizon_error_us=None,
        outcome_reason=None,
        reference_price_irr=Decimal("100.0000000001"),
        reference_quote_at=_AS_OF,
        actual_base_price_irr=None,
        actual_base_quote_at=None,
        actual_target_price_irr=None,
        actual_target_quote_at=None,
    )


def _event(
    instant: datetime = _CUT, reason: storage.FixtureInvalidationReason = _REASON.DATA_STALE
) -> storage.FixtureInvalidationRow:
    return storage.FixtureInvalidationRow(instant, reason)


def _connection() -> Engine:
    # No actual Engine/connections are constructed for this process-only test.
    return cast(Engine, object())


def _client(reader: fixture.FixtureForecastReader, *, fixture_mode=True, ready=True) -> TestClient:
    return TestClient(
        create_app(
            forecast_reader=reader,
            read_token=_READ,
            clock=lambda: _CUT.astimezone(_OFFSET),
            ready=lambda: ready,
            fixture_mode=fixture_mode,
            fixture_reader=tuple if fixture_mode else None,
        )
    )


def test_exact_fixture_cutoff_and_detail_only_invalidation_fields(monkeypatch: pytest.MonkeyPatch):
    engine = _connection()
    pending = _forecast()
    same = (_CUT - timedelta(minutes=5)).astimezone(_OFFSET)
    events = (
        _event(same),
        _event(same, _REASON.MODEL_REVOKED),
        _event(_CUT, _REASON.SOURCE_CONFLICT),
    )
    details: list[datetime] = []
    summaries: list[dict[str, object]] = []

    def read(candidate: Engine, *, forecast_id: UUID, cutoff: datetime):
        assert candidate is engine and forecast_id == _ID
        assert cutoff == _CUT and cutoff.tzinfo is UTC
        details.append(cutoff)
        return storage.FixtureForecastDetail(forecast=pending, invalidations=events)

    def history(candidate: Engine, **kwargs: object):
        assert candidate is engine
        summaries.append(kwargs)
        return (pending,)

    monkeypatch.setattr(storage, "read_fixture_forecast_detail", read)
    monkeypatch.setattr(fixture, "read_fixture_forecast_ledger", history)
    with _client(fixture.FixtureForecastReader(engine)) as client:
        assert client.get(_PATH).status_code == 401 and not details
        assert (
            client.get(_PATH, params={"cutoff": "2026-12-09"}, headers=_HEADERS).status_code == 422
        )
        assert not details
        detail = client.get(_PATH, headers=_HEADERS)
        page = client.get("/v1/forecasts", headers=_HEADERS)
    assert detail.status_code == page.status_code == 200 and details == [_CUT]
    report = detail.json()
    assert report["data_mode"] == "FIXTURE" and report["mode"] == "COLLECT_ONLY"
    f = report["forecast"]
    assert f == page.json()["items"][0]
    assert f["status"] == "NO_SIGNAL" and f["direction"] is None and f["probabilities"] is None
    assert f["outcome_state"] == "PENDING" and report["outcome"] is None
    assert f["reference_price_irr"] == "100.0000000001"
    assert report["evidence"] == []
    assert report["invalidations"] == [
        {"invalidated_at": utc_iso(e.invalidated_at), "reason": e.reason.value} for e in events
    ]
    assert summaries == [
        {
            "start_at": _CUT - timedelta(days=30),
            "end_at": _CUT,
            "limit": 51,
            "finalized_only": True,
            "outcome_state": None,
            "after": None,
        }
    ]


def test_empty_invalidation_old_detail_and_missing_fixture_keep_old_contract(monkeypatch):
    engine = _connection()
    archived = replace(
        _forecast(),
        outcome_status="UNRESOLVED",
        outcome_revision=1,
        resolved_at=_TGT + timedelta(minutes=5),
        outcome_reason=FixtureOutcomeReason.TARGET_UNAVAILABLE,
    )
    monkeypatch.setattr(
        storage,
        "read_fixture_forecast_detail",
        lambda *_a, forecast_id, **_kw: (
            storage.FixtureForecastDetail(archived, ()) if forecast_id == _ID else None
        ),
    )
    with _client(fixture.FixtureForecastReader(engine)) as c:
        yes = c.get(_PATH, headers=_HEADERS)
        missing = c.get("/v1/forecasts/" + str(UUID(int=999)), headers=_HEADERS)
    assert yes.status_code == 200 and yes.json()["invalidations"] == []
    assert yes.json()["outcome"]["state"] == "UNRESOLVED"
    assert yes.json()["outcome"]["revision"] == 1
    assert yes.json()["outcome"]["reason_codes"] == ["TARGET_UNAVAILABLE"]
    assert missing.status_code == 404


def test_no_fixture_port_read_for_authentic_wrong_scope_or_unready(monkeypatch):
    def forbidden(*_args, **_kwargs):
        pytest.fail("unattested or authentic scope read synthetic fixture detail")

    monkeypatch.setattr(storage, "read_fixture_forecast_detail", forbidden)
    reader = fixture.FixtureForecastReader(_connection())
    assert (
        reader.get_forecast(_ID, cutoff=_CUT, data_mode="FIXTURE", visible_cohorts=("PUBLISHED",))
        is None
    )
    with _client(reader, fixture_mode=False) as c:
        assert c.get(_PATH, headers=_HEADERS).status_code == 404
    with _client(reader, ready=False) as c:
        assert c.get(_PATH, headers=_HEADERS).status_code == 503


@pytest.mark.parametrize(
    ("changed_fields", "events"),
    [
        ({"forecast_id": UUID(int=999)}, ()),
        ({"data_mode": "AUTHENTIC"}, ()),
        ({"asset_id": "USD_IRR_FREE"}, ()),
        ({"slot_state": "MISSED"}, ()),
        ({"outcome_status": "UNKNOWN"}, ()),
        ({"outcome_revision": 2}, ()),
        ({"issued_at": _CUT + timedelta(microseconds=1)}, ()),
        (
            {
                "outcome_status": "UNRESOLVED",
                "outcome_revision": 1,
                "resolved_at": _CUT + timedelta(microseconds=1),
                "outcome_reason": FixtureOutcomeReason.TARGET_UNAVAILABLE,
            },
            (),
        ),
        ({}, (_event(_ISSUED),)),
        ({}, (_event(_ISSUED - timedelta(seconds=1)),)),
        ({}, (_event(_CUT + timedelta(microseconds=1)),)),
        ({}, (_event(_CUT.replace(tzinfo=None)),)),
        ({}, (_event(_CUT - timedelta(seconds=1)), _event(_CUT))),
        ({}, (_event(_CUT, _REASON.MODEL_REVOKED), _event(_CUT, _REASON.DATA_STALE))),
        ({}, (_event(_CUT),) * 5),
        ({}, (_event(_CUT, cast(storage.FixtureInvalidationReason, "PRIVATE_REASON")),)),
    ],
)
def test_foreign_malformed_or_future_detail_is_refused_without_partial_evidence(
    monkeypatch, changed_fields, events
):
    monkeypatch.setattr(
        storage,
        "read_fixture_forecast_detail",
        lambda *_a, **_kw: storage.FixtureForecastDetail(
            replace(_forecast(), **changed_fields), events
        ),
    )
    with _client(fixture.FixtureForecastReader(_connection())) as c:
        rejected = c.get(_PATH, headers=_HEADERS)
    assert rejected.status_code == 503
    assert set(rejected.json()) == {"error"} and "PRIVATE_REASON" not in rejected.text


def test_storage_failure_is_sanitized_without_fallback(monkeypatch):
    def unusable(*_a, **_kw):
        raise FixtureLedgerError("synthetic private raw error")

    monkeypatch.setattr(storage, "read_fixture_forecast_detail", unusable)
    with _client(fixture.FixtureForecastReader(_connection())) as c:
        rejected = c.get(_PATH, headers=_HEADERS)
    assert rejected.status_code == 503
    assert "synthetic private raw error" not in rejected.text
