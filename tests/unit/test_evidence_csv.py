import csv
import io
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from deepnull.api import evidence_csv
from deepnull.api.evidence_csv import (
    EvidenceJSONReport,
    ExportGrant,
    ExportRefused,
    ExportRow,
    csv_text,
    render_evidence_csv,
    render_evidence_json,
)
from deepnull.api.forecast_history import (
    ArchivedOutcome,
    ArchiveEvidence,
    ArchiveForecast,
    ArchiveInvalidation,
    ForecastReadRecord,
)
from deepnull.api.main import create_app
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


_CSV_PATH = "/v1/exports/forecasts.csv"
_JSON_PATH = "/v1/exports/forecasts.json"
_QUERY = {"from": "2026-10-04T09:00:00Z", "to": "2026-10-04T11:00:00Z"}
_TEST_READ = "r" * 32
_TEST_OPS = "o" * 32
_OPERATOR = {"Authorization": f"Bearer {_TEST_OPS}"}
_READ_ONLY = {"Authorization": f"Bearer {_TEST_READ}"}


def _sample_evidence() -> tuple[ExportRow, ...]:
    f = _record().forecast
    pending = ForecastReadRecord(
        cohort="FIXTURE",
        forecast=f.model_copy(update={"forecast_id": UUID(int=3)}),
    )
    unresolved = ForecastReadRecord(
        cohort="FIXTURE",
        forecast=f.model_copy(update={"forecast_id": UUID(int=2)}),
        outcome=ArchivedOutcome(
            state="UNRESOLVED",
            revision=1,
            resolved_at=_T + _H,
            reason_codes=("TARGET_UNAVAILABLE",),
        ),
    )
    resolved = ForecastReadRecord(
        cohort="FIXTURE",
        forecast=f,
        outcome=ArchivedOutcome(
            state="RESOLVED",
            revision=2,
            resolved_at=_T + _H + timedelta(minutes=5),
            actual_direction=Direction.DOWN,
            actual_log_return=-0.0100503358545,
            actual_base_quote_at=_T,
            actual_target_quote_at=_T + _H,
            actual_base_price_irr=f.reference_price_irr,
            actual_target_price_irr="99.0000000001",
            horizon_error_seconds=0.0,
        ),
        evidence=(ArchiveEvidence(kind="NEWS_EVENT", evidence_id=UUID(int=99), available_at=_T),),
        invalidations=(ArchiveInvalidation(invalidated_at=_T, reason="MODEL_REVOKED"),),
    )
    return tuple(
        ExportRow(
            r,
            replace(
                _grant(outcome_revision=r.outcome.revision if r.outcome is not None else None),
                forecast_id=r.forecast.forecast_id,
            ),
        )
        for r in (pending, unresolved, resolved)
    )


def test_json_attachment_has_exact_visible_values_and_csv_cohort_parity():
    rows = _sample_evidence()
    with TestClient(
        create_app(
            ready=lambda: True,
            fixture_mode=True,
            fixture_reader=lambda: (),
            export_reader=lambda *_: rows,
            read_token=_TEST_READ,
            ops_token=_TEST_OPS,
            clock=lambda: _T + 2 * _H,
        )
    ) as client:
        for path in (_JSON_PATH, _CSV_PATH):
            assert client.get(path, params=_QUERY).status_code == 401
            assert client.get(path, params=_QUERY, headers=_READ_ONLY).status_code == 403
            assert (
                client.get(
                    path,
                    params=_QUERY,
                    headers={
                        "Authorization": "Bearer " + "x" * 32,
                    },
                ).status_code
                == 401
            )
        r = client.get(_JSON_PATH, params=_QUERY, headers=_OPERATOR)
        assert r.status_code == 200 and r.headers["content-type"] == "application/json"
        assert (
            r.headers["content-disposition"]
            == 'attachment; filename="deepnull-forecast-evidence.json"'
        )
        assert r.headers["cache-control"] == "no-store"
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.content == client.get(_JSON_PATH, params=_QUERY, headers=_OPERATOR).content
        assert int(r.headers["content-length"]) == len(r.content)
        payload = r.json()
        assert set(payload) == {"schema_version", "server_time", "data_mode", "items"}
        assert payload["schema_version"] == 1 and payload["data_mode"] == "FIXTURE"
        assert payload["server_time"] == "2026-10-04T12:00:00Z"
        report = EvidenceJSONReport.model_validate(payload)
        assert len(report.items) == 3
        assert [x.outcome_state for x in report.items] == ["PENDING", "UNRESOLVED", "RESOLVED"]
        p, u, f = payload["items"]
        assert p["outcome"] is None
        assert u["outcome"] == {
            "revision": 1,
            "resolved_at": "2026-10-04T11:00:00Z",
            "actual_target_price_irr": None,
            "actual_log_return": None,
            "actual_direction": None,
        }
        assert f["outcome"] == {
            "revision": 2,
            "resolved_at": "2026-10-04T11:05:00Z",
            "actual_target_price_irr": "99.0000000001",
            "actual_direction": "DOWN",
            "actual_log_return": -0.0100503358545,
        }
        assert f["forecast"] == {
            "forecast_id": str(_ID),
            "asset_id": "GOLD_18K_IRR_PER_GRAM",
            "price_unit": "IRR_PER_GRAM",
            "as_of": "2026-10-04T10:00:00Z",
            "issued_at": "2026-10-04T10:00:00Z",
            "target_at": "2026-10-04T11:00:00Z",
            "status": "NO_SIGNAL",
            "direction": None,
            "reason_codes": ["LOW_CONFIDENCE"],
            "reference_price_irr": "100.0000000001",
            "model_bundle": None,
            "feature_version": None,
            "calibration_version": None,
            "policy_version": "qa.policy-v1",
        }
        assert set(f) == {"cohort", "forecast", "outcome_state", "outcome", "source_rights_sha256"}
        assert f["source_rights_sha256"] == _RIGHTS
        assert str(UUID(int=99)) not in r.text and "MODEL_REVOKED" not in r.text
        c = client.get(_CSV_PATH, params=_QUERY, headers=_OPERATOR)
        assert c.status_code == 200 and c.content == _render(rows)
        by_csv = list(csv.DictReader(io.StringIO(c.text)))
        assert [row["forecast_id"] for row in by_csv] == [
            str(item.forecast.forecast_id) for item in report.items
        ]
        assert [row["outcome_state"] for row in by_csv] == [
            item.outcome_state for item in report.items
        ]


def test_json_empty_is_deterministic_and_unavailable_port_stays_denied():
    with TestClient(
        create_app(
            ready=lambda: True,
            ops_token=_TEST_OPS,
            clock=lambda: _T + 2 * _H,
        )
    ) as off:
        refused = off.get(_JSON_PATH, params=_QUERY, headers=_OPERATOR)
        assert refused.status_code == 403
        assert set(refused.json()) == {"error"} and "content-disposition" not in refused.headers
    with TestClient(
        create_app(
            ready=lambda: True,
            fixture_mode=True,
            fixture_reader=lambda: (),
            export_reader=lambda *_: (),
            ops_token=_TEST_OPS,
            clock=lambda: _T + 2 * _H,
            requests_per_minute=2,
        )
    ) as client:
        first = client.get(_JSON_PATH, params=_QUERY, headers=_OPERATOR)
        again = client.get(_JSON_PATH, params=_QUERY, headers=_OPERATOR)
        assert first.status_code == again.status_code == 200 and first.content == again.content
        assert first.json() == {
            "schema_version": 1,
            "data_mode": "FIXTURE",
            "items": [],
            "server_time": "2026-10-04T12:00:00Z",
        }
        assert client.get(_CSV_PATH, params=_QUERY, headers=_OPERATOR).status_code == 429


def test_json_and_csv_apply_same_limits_and_refuse_denied_rows_without_body_leak():
    rows = _sample_evidence()
    with TestClient(
        create_app(
            ready=lambda: True,
            fixture_mode=True,
            fixture_reader=lambda: (),
            export_reader=lambda *_: (
                rows[0],
                ExportRow(rows[1].record, replace(rows[1].grant, authorized=False)),
            ),
            ops_token=_TEST_OPS,
            clock=lambda: _T + 2 * _H,
        )
    ) as client:
        for path in (_CSV_PATH, _JSON_PATH):
            for params, status in (
                (_QUERY, 403),
                ({**_QUERY, "limit": 1}, 403),
                ({**_QUERY, "model": "other"}, 403),
                ({**_QUERY, "status": "SIGNAL"}, 403),
                ({**_QUERY, "from": "2026-07-01T10:00:00Z"}, 400),
                ({**_QUERY, "to": "2026-10-04T13:00:00Z"}, 400),
                ({**_QUERY, "from": "2026-10-04T09:00:00"}, 422),
                ({**_QUERY, "limit": 10001}, 422),
                ({**_QUERY, "other": 5}, 422),
                ([*_QUERY.items(), ("from", _QUERY["from"])], 422),
            ):
                res = client.get(path, params=params, headers=_OPERATOR)
                assert res.status_code == status
                assert res.headers["cache-control"] == "no-store"
                assert set(res.json()) == {"error"}
                assert str(rows[0].grant.forecast_id) not in res.text
                assert _RIGHTS not in res.text
                assert "content-disposition" not in res.headers


def test_json_enforces_exact_byte_bound_before_any_more_rows(monkeypatch: pytest.MonkeyPatch):
    rows = _sample_evidence()
    window = dict(data_mode="FIXTURE", from_at=_T - _H, to_at=_T + _H, server_time=_T + 2 * _H)
    first_payload = render_evidence_json(rows[:1], **window)
    assert len(json.loads(first_payload)["items"]) == 1
    monkeypatch.setattr(evidence_csv, "_MAX_BYTES", len(first_payload))
    assert render_evidence_json(rows[:1], **window) == first_payload
    consumed = []

    def too_large():
        for row in rows:
            consumed.append(row.grant.forecast_id)
            yield row

    with pytest.raises(ExportRefused, match="byte bound"):
        render_evidence_json(too_large(), **window)
    assert consumed == [rows[0].grant.forecast_id, rows[1].grant.forecast_id]
    monkeypatch.setattr(evidence_csv, "_MAX_BYTES", len(first_payload) - 1)
    with pytest.raises(ExportRefused, match="byte bound"):
        render_evidence_json(rows[:1], **window)


def test_json_does_not_expose_authentic_shadow_or_unattested_cohorts():
    row = _sample_evidence()[0]
    window = dict(data_mode="AUTHENTIC", from_at=_T - _H, to_at=_T + _H, server_time=_T + 2 * _H)
    for cohort in ("SHADOW", "REPLAY", "FIXTURE"):
        record = ForecastReadRecord(cohort=cohort, forecast=row.record.forecast)
        with pytest.raises(ExportRefused, match="lawful"):
            render_evidence_json([ExportRow(record, row.grant)], **window)


def test_json_revision_outside_postgresql_range_is_refused():
    row = _sample_evidence()[-1]
    assert row.record.outcome is not None
    outcome = row.record.outcome.model_copy(update={"revision": 1 << 31})
    record = ForecastReadRecord(cohort="FIXTURE", forecast=row.record.forecast, outcome=outcome)
    with pytest.raises(ExportRefused, match="invalid evidence export record"):
        render_evidence_json(
            [ExportRow(record, replace(row.grant, outcome_revision=outcome.revision))],
            data_mode="FIXTURE",
            from_at=_T - _H,
            to_at=_T + _H,
            server_time=_T + 2 * _H,
        )
