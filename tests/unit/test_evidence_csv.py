import csv
import io
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from deepnull.api.evidence_csv import (
    ExportGrant,
    ExportRefused,
    ExportRow,
    csv_text,
    render_evidence_csv,
)
from deepnull.api.forecast_history import ArchivedOutcome, ArchiveForecast, ForecastReadRecord
from deepnull.domain.forecast import Direction, ForecastStatus, Reason

_T = datetime(2026, 10, 4, 10, tzinfo=UTC)
_H = timedelta(hours=1)
_ID = UUID(int=1)
_RIGHTS = "a" * 64


def _record() -> ForecastReadRecord:
    return ForecastReadRecord(
        cohort="FIXTURE",
        forecast=ArchiveForecast(
            forecast_id=_ID,
            as_of=_T,
            target_at=_T + _H,
            issued_at=_T,
            grid_minutes=30,
            status=ForecastStatus.NO_SIGNAL,
            policy_version="qa.policy-v1",
            reference_price_irr="100.0000000001",
            reference_quote_at=_T,
            reason_codes=(Reason.LOW_CONFIDENCE,),
        ),
    )


def _grant(*, authorized: bool = True, outcome_revision: int | None = None) -> ExportGrant:
    return ExportGrant(
        forecast_id=_ID,
        authorized=authorized,
        source_rights_sha256=_RIGHTS,
        outcome_revision=outcome_revision,
    )


def _render(rows, **kwargs) -> bytes:
    scope = dict(data_mode="FIXTURE", from_at=_T - _H, to_at=_T + _H, server_time=_T + 2 * _H)
    return render_evidence_csv(rows, **(scope | kwargs))


def test_fixture_pending_and_exact_decimals_survive() -> None:
    data = _render((ExportRow(_record(), _grant()),))
    actual = list(csv.DictReader(io.StringIO(data.decode())))
    assert len(actual) == 1
    assert actual[0]["data_mode"] == "FIXTURE"
    assert actual[0]["direction"] == ""
    assert actual[0]["actual_direction"] == ""
    assert actual[0]["outcome_state"] == "PENDING"
    assert actual[0]["reference_price_irr"] == "100.0000000001"
    assert actual[0]["as_of_utc"] == "2026-10-04T10:00:00Z"
    assert actual[0]["source_rights_sha256"] == _RIGHTS


def test_resolved_outcome_revision_and_numeric_negative_return() -> None:
    record = ForecastReadRecord(
        cohort="FIXTURE",
        forecast=_record().forecast,
        outcome=ArchivedOutcome(
            state="RESOLVED",
            revision=2,
            resolved_at=_T + _H + timedelta(minutes=5),
            actual_direction=Direction.DOWN,
            actual_log_return=-0.0100503358545,
            actual_base_quote_at=_T,
            actual_target_quote_at=_T + _H,
            actual_base_price_irr="100.0000000001",
            actual_target_price_irr="99.0000000001",
            horizon_error_seconds=0.0,
        ),
    )
    row = next(
        csv.DictReader(
            io.StringIO(_render([ExportRow(record, _grant(outcome_revision=2))]).decode())
        )
    )
    assert row["outcome_state"] == "RESOLVED"
    assert row["actual_direction"] == "DOWN" and row["direction"] == ""
    assert row["actual_log_return"] == "-0.0100503358545"
    assert row["outcome_revision"] == "2"
    with pytest.raises(ExportRefused, match="lawful"):
        _render([ExportRow(record, _grant(outcome_revision=1))])


@pytest.mark.parametrize(
    "value", ["=1+1", "  =1+1", "+1", "-1", "@test", "\ttitle", "\r", "\uff1dtext"]
)
def test_text_cell_only_receives_spreadsheet_protection(value: str) -> None:
    assert csv_text(value) == "'" + value


def test_source_rights_checked_per_export_without_partial_csv() -> None:
    valid = ExportRow(_record(), _grant())
    denied = ExportRow(_record(), _grant(authorized=False))
    with pytest.raises(ExportRefused, match="lawful"):
        _render((valid, denied))
    with pytest.raises(ExportRefused, match="lawful"):
        _render((valid,), data_mode="AUTHENTIC")
    with pytest.raises(ExportRefused, match="row bound"):
        _render((valid, valid), limit=1)
    with pytest.raises(ExportRefused, match="range"):
        _render((valid,), from_at=_T - timedelta(days=91))
    assert len(_render(()).decode().splitlines()) == 1


def test_shadow_and_replay_are_never_exposed_even_with_grant() -> None:
    for cohort in ("SHADOW", "REPLAY"):
        record = ForecastReadRecord(cohort=cohort, forecast=_record().forecast)
        with pytest.raises(ExportRefused, match="lawful"):
            _render((ExportRow(record, _grant()),), data_mode="AUTHENTIC")


def test_http_export_requires_operator_scope_and_a_private_rights_port() -> None:
    from fastapi.testclient import TestClient

    from deepnull.api.main import create_app

    opts = {
        "from": "2026-10-04T09:00:00Z",
        "to": "2026-10-04T11:00:00Z",
    }
    reader, operator = "a" * 32, "b" * 32
    calls: list[object] = []

    def port(query: object, mode: object, cutoff: object) -> tuple[ExportRow, ...]:
        calls.append((query, mode, cutoff))
        return (ExportRow(_record(), _grant()),)

    app = create_app(
        ready=lambda: True,
        fixture_mode=True,
        fixture_reader=lambda: (),
        read_token=reader,
        ops_token=operator,
        export_reader=port,
        clock=lambda: _T + 2 * _H,
        requests_per_minute=1,
    )
    path = "/v1/exports/forecasts.csv"
    with TestClient(app) as client:
        assert client.get(path, params=opts).status_code == 401
        r = client.get(path, params=opts, headers={"Authorization": "Bearer " + reader})
        assert r.status_code == 403
        assert calls == []
        r = client.get(path, params=opts, headers={"Authorization": "Bearer " + operator})
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
        assert r.headers["cache-control"] == "no-store"
        assert r.headers["content-disposition"].startswith("attachment;")
        assert "FIXTURE,FIXTURE" in r.text and len(calls) == 1
        assert (
            client.get(
                path, params=opts, headers={"Authorization": "Bearer " + operator}
            ).status_code
            == 429
        )
    with TestClient(create_app(ready=lambda: True, ops_token=operator)) as empty:
        assert (
            empty.get(
                path, params=opts, headers={"Authorization": "Bearer " + operator}
            ).status_code
            == 403
        )


def test_http_export_refuses_wrong_range_or_unproven_model_filter() -> None:
    from fastapi.testclient import TestClient

    from deepnull.api.main import create_app

    operator = "b" * 32
    app = create_app(
        ready=lambda: True,
        fixture_mode=True,
        fixture_reader=lambda: (),
        ops_token=operator,
        export_reader=lambda *_: (ExportRow(_record(), _grant()),),
        clock=lambda: _T + 2 * _H,
    )
    path = "/v1/exports/forecasts.csv"
    q = {"from": "2026-10-04T09:00:00Z", "to": "2026-10-04T11:00:00Z"}
    headers = {"Authorization": "Bearer " + operator}
    with TestClient(app) as client:
        assert client.get(path, params={**q, "model": "wrong"}, headers=headers).status_code == 403
        assert client.get(path, params={**q, "to": q["from"]}, headers=headers).status_code == 400
        assert client.get(path, params={**q, "limit": 10001}, headers=headers).status_code == 422
