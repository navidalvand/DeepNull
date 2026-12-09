"""Private archive tests use only synthetic records and an in-memory read port."""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from deepnull.api import main
from deepnull.api.cursor import CursorCodec
from deepnull.api.forecast_history import (
    ArchivedOutcome,
    ArchiveEvidence,
    ArchiveForecast,
    ArchiveInvalidation,
    ArchiveRead,
    ForecastCohort,
    ForecastProbabilities,
    ForecastReadRecord,
    VisibleCohort,
)
from deepnull.api.schemas import DataMode
from deepnull.clock import utc_iso
from deepnull.domain.forecast import Direction, ForecastStatus, Reason

READ = "read-test-credential-not-for-deployments"
OPS = "ops-test-credential-not-for-deployments"
HEADERS = {"Authorization": f"Bearer {READ}"}
NOW = datetime(2026, 12, 8, 20, 10, tzinfo=UTC)
AT = NOW - timedelta(days=2)
MIN = timedelta(minutes=1)
RANGE = {"from": utc_iso(AT - timedelta(days=1)), "to": utc_iso(NOW)}
BASE = "/v1/forecasts"
OFFSET = timezone(timedelta(hours=3, minutes=30))


def row(
    key: int = 42,
    *,
    cohort: ForecastCohort = "PUBLISHED",
    as_of: datetime = AT,
    with_outcome: bool = False,
    status: ForecastStatus = ForecastStatus.SIGNAL,
) -> ForecastReadRecord:
    local = as_of.astimezone(OFFSET)
    p = ForecastProbabilities(up=0.7, flat=0.2, down=0.1)
    forecast = ArchiveForecast(
        forecast_id=UUID(int=key),
        as_of=local,
        issued_at=local + timedelta(seconds=5),
        target_at=local + 60 * MIN,
        grid_minutes=30,
        status=status,
        reference_price_irr="100000000.0000000001",
        reference_quote_at=local - MIN,
        probabilities=p if status is not ForecastStatus.NO_SIGNAL else None,
        direction=Direction.UP if status is ForecastStatus.SIGNAL else None,
        confidence=0.7 if status is not ForecastStatus.NO_SIGNAL else None,
        model_bundle="bundle-v1",
        feature_version="features-v1",
        calibration_version="cal-v1",
        policy_version="policy-v1",
        reason_codes=(Reason.LOW_CONFIDENCE,) if status is ForecastStatus.NO_SIGNAL else (),
    )
    outcome = None
    if with_outcome:
        outcome = ArchivedOutcome(
            state="RESOLVED",
            revision=2,
            resolved_at=local + 67 * MIN,
            actual_direction=Direction.DOWN,
            actual_log_return=-0.10536051565782630,
            actual_base_quote_at=local - MIN,
            actual_target_quote_at=local + 62 * MIN,
            actual_base_price_irr="100000000.0000000001",
            actual_target_price_irr="90000000.0000000001",
            horizon_error_seconds=120,
        )
    evidence = (ArchiveEvidence(kind="OBSERVATION", evidence_id=UUID(int=91), available_at=local),)
    events = (ArchiveInvalidation(invalidated_at=local + 5 * MIN, reason="DATA_STALE"),)
    return ForecastReadRecord(
        cohort=cohort, forecast=forecast, outcome=outcome, evidence=evidence, invalidations=events
    )


@dataclass
class FakePort:
    rows: tuple[ForecastReadRecord, ...] = ()
    unfiltered: bool = False
    calls: list[ArchiveRead | UUID] = field(default_factory=list)
    detail_cutoffs: list[datetime] = field(default_factory=list)

    def list_forecasts(self, request: ArchiveRead, /) -> tuple[ForecastReadRecord, ...]:
        self.calls.append(request)
        if self.unfiltered:
            return self.rows
        f = request.filters
        boundary = request.after
        return tuple(
            candidate
            for candidate in self.rows
            if candidate.cohort in request.visible_cohorts
            and f.from_at <= candidate.forecast.as_of < f.to_at
            and (f.status is None or candidate.forecast.status is f.status)
            and (f.bundle is None or candidate.forecast.model_bundle == f.bundle)
            and (f.resolved_state is None or candidate.resolved_state == f.resolved_state)
            and (
                boundary is None
                or (candidate.forecast.as_of, candidate.forecast.forecast_id.int)
                < (boundary.at, boundary.entity_id.int)
            )
        )[: request.maximum_rows]

    def get_forecast(
        self,
        forecast_id: UUID,
        /,
        *,
        data_mode: DataMode,
        visible_cohorts: tuple[VisibleCohort, ...],
        cutoff: datetime,
    ) -> ForecastReadRecord | None:
        self.calls.append(forecast_id)
        self.detail_cutoffs.append(cutoff)
        return next(
            (
                r
                for r in self.rows
                if r.forecast.forecast_id == forecast_id
                and (self.unfiltered or r.cohort in visible_cohorts)
            ),
            None,
        )


def _client(
    port: FakePort | None = None,
    *,
    clock=None,
    fixture=False,
    ready=True,
    configured_codec=True,
    requests=60,
) -> TestClient:
    return TestClient(
        main.create_app(
            forecast_reader=port,
            clock=clock or (lambda: NOW),
            read_token=READ,
            ops_token=OPS,
            ready=lambda: ready,
            fixture_mode=fixture,
            fixture_reader=tuple if fixture else None,
            cursor_codec=CursorCodec(key=bytes(range(32))) if configured_codec else None,
            requests_per_minute=requests,
        )
    )


def test_empty_default_and_detail_not_found() -> None:
    with _client() as c:
        unauthorized = c.get(BASE)
        response = c.get(BASE, headers=HEADERS)
        missing = c.get(f"{BASE}/{UUID(int=1)}", headers=HEADERS)
    assert unauthorized.status_code == 401
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    assert response.json() == {
        "schema_version": 1,
        "data_mode": "AUTHENTIC",
        "mode": "COLLECT_ONLY",
        "generated_at": utc_iso(NOW),
        "items": [],
        "next_cursor": None,
        "filters": {
            "from": utc_iso(NOW - timedelta(days=30)),
            "to": utc_iso(NOW),
            "status": None,
            "bundle": None,
            "resolved_state": None,
            "limit": 50,
        },
    }
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "NOT_FOUND"


def test_replays_canonical_echoed_filters_in_descending_timestamp_and_uuid_order() -> None:
    port = FakePort((row(9), row(8), row(6, as_of=AT - MIN), row(2, as_of=AT - 2 * MIN)))
    now = [NOW]
    with _client(port, clock=lambda: now[0]) as c:
        first = c.get(BASE, params={"limit": 2}, headers=HEADERS)
        assert first.status_code == 200
        payload = first.json()
        assert [x["forecast_id"] for x in payload["items"]] == [str(UUID(int=9)), str(UUID(int=8))]
        token = payload["next_cursor"]
        assert isinstance(token, str) and "." in token
        assert payload["items"][0]["outcome_state"] == "PENDING"
        assert payload["items"][0]["as_of"] == utc_iso(AT)
        assert payload["items"][0]["reference_price_irr"] == "100000000.0000000001"
        assert isinstance(payload["items"][0]["probabilities"]["up"], float)
        now[0] += MIN
        echo = {k: v for k, v in payload["filters"].items() if v is not None}
        echo["to"] = echo["to"].replace("Z", "+00:00")
        second = c.get(BASE, params={**echo, "cursor": token}, headers=HEADERS)
        assert second.status_code == 200
        assert [x["forecast_id"] for x in second.json()["items"]] == [
            str(UUID(int=6)),
            str(UUID(int=2)),
        ]
        assert second.json()["next_cursor"] is None
        before = len(port.calls)
        for override in (
            {"limit": 3},
            {"status": "SIGNAL"},
            {"resolved_state": "PENDING"},
            {"bundle": "bundle-v1"},
            {"from": utc_iso(AT)},
        ):
            invalid = c.get(BASE, params={**echo, "cursor": token, **override}, headers=HEADERS)
            assert invalid.status_code == 400
            assert invalid.json()["error"]["code"] == "INVALID_CURSOR"
        assert c.get(BASE, params={"cursor": token}, headers=HEADERS).status_code == 400
        assert len(port.calls) == before
    first_read, second_read = port.calls
    assert first_read.maximum_rows == second_read.maximum_rows == 3
    assert second_read.after.entity_id == UUID(int=8)
    assert second_read.after.at == AT


def test_expired_cursor_is_rejected_before_backend_read() -> None:
    port = FakePort((row(9), row(8)))
    now = [NOW]
    with _client(port, clock=lambda: now[0]) as c:
        page = c.get(BASE, params={**RANGE, "limit": 1}, headers=HEADERS).json()
        now[0] += timedelta(minutes=10)
        expired = c.get(
            BASE, params={**RANGE, "limit": 1, "cursor": page["next_cursor"]}, headers=HEADERS
        )
    assert expired.status_code == 400 and expired.json()["error"]["code"] == "INVALID_CURSOR"
    assert len(port.calls) == 1


@pytest.mark.parametrize(
    ("query", "status", "code"),
    [
        ("?from=2025-01-01T00:00:00Z&to=2025-12-01T00:00:00Z", 400, "INVALID_RANGE"),
        ("?from=2026-12-08T19:00:00Z&to=2026-12-08T19:00:00Z", 400, "INVALID_RANGE"),
        ("?to=2026-12-08T21:00:00Z", 400, "INVALID_RANGE"),
        ("?to=0001-01-01T00:00:00Z", 400, "INVALID_RANGE"),
        ("?from=2026-12-01", 422, "INVALID_INPUT"),
        ("?from=2026-12-01T00:00:00%2B03:30", 422, "INVALID_INPUT"),
        ("?limit=201", 422, "INVALID_INPUT"),
        ("?limit=10&limit=2", 422, "INVALID_INPUT"),
        ("?cohort=SHADOW", 422, "INVALID_INPUT"),
        ("?bundle=https%3A%2F%2Fprivate.qa", 422, "INVALID_INPUT"),
        ("?status=ACTIVE", 422, "INVALID_INPUT"),
        ("?resolved_state=UP", 422, "INVALID_INPUT"),
    ],
)
def test_invalid_or_unrecognized_filters_fail_before_read(
    query: str, status: int, code: str
) -> None:
    port = FakePort()
    with _client(port) as c:
        assert c.get(BASE + query).status_code == 401
        result = c.get(BASE + query, headers=HEADERS)
    assert (result.status_code, result.json()["error"]["code"]) == (status, code)
    assert not port.calls and "private.qa" not in result.text


def test_approved_read_filters_include_separate_actual_outcomes() -> None:
    record = row(with_outcome=True)
    port = FakePort((record,))
    with _client(port) as c:
        page = c.get(
            BASE,
            params={
                **RANGE,
                "status": "SIGNAL",
                "bundle": "bundle-v1",
                "resolved_state": "RESOLVED",
            },
            headers=HEADERS,
        )
        detail = c.get(f"{BASE}/{record.forecast.forecast_id}", headers=HEADERS)
        other = c.get(BASE, params={**RANGE, "resolved_state": "PENDING"}, headers=HEADERS)
    assert page.status_code == detail.status_code == other.status_code == 200
    assert other.json()["items"] == []
    assert port.calls[0].visible_cohorts == ("PUBLISHED", "RESEARCH")
    assert port.detail_cutoffs == [NOW] and port.detail_cutoffs[0].tzinfo is UTC
    assert page.json()["items"][0] == detail.json()["forecast"]
    payload = detail.json()
    assert (
        payload["mode"] == "COLLECT_ONLY" and payload["forecast"]["archive_cohort"] == "PUBLISHED"
    )
    assert (
        payload["forecast"]["direction"] == "UP"
        and payload["forecast"]["outcome_state"] == "RESOLVED"
    )
    outcome = payload["outcome"]
    assert outcome["actual_direction"] == "DOWN" and outcome["revision"] == 2
    assert outcome["actual_base_quote_at"] == utc_iso(AT - MIN)
    assert outcome["actual_target_quote_at"] == utc_iso(AT + 62 * MIN)
    assert outcome["actual_target_price_irr"] == "90000000.0000000001"
    assert payload["evidence"][0]["available_at"] == utc_iso(AT)
    assert payload["invalidations"][0]["invalidated_at"] == utc_iso(AT + 5 * MIN)


def test_shadow_replay_fixture_never_appear_for_either_owner_role() -> None:
    hidden = (
        row(11, cohort="SHADOW"),
        row(10, cohort="REPLAY", status=ForecastStatus.RESEARCH_ONLY),
        row(9, cohort="FIXTURE", status=ForecastStatus.NO_SIGNAL),
    )
    visible = row(8, cohort="RESEARCH", status=ForecastStatus.RESEARCH_ONLY)
    port = FakePort((*hidden, visible), unfiltered=True)
    with _client(port) as c:
        for headers in (HEADERS, {"Authorization": f"Bearer {OPS}"}):
            result = c.get(BASE, headers=headers)
            assert result.status_code == 200
            assert [r["forecast_id"] for r in result.json()["items"]] == [
                str(visible.forecast.forecast_id)
            ]
            for private in hidden:
                assert (
                    c.get(f"{BASE}/{private.forecast.forecast_id}", headers=headers).status_code
                    == 404
                )
    with _client(port, fixture=True) as c:
        result = c.get(BASE, headers=HEADERS)
        assert result.status_code == 200
        assert result.json()["data_mode"] == "FIXTURE"
        assert [r["archive_cohort"] for r in result.json()["items"]] == ["FIXTURE"]
        assert c.get(f"{BASE}/{visible.forecast.forecast_id}", headers=HEADERS).status_code == 404


@pytest.mark.parametrize(
    "problem",
    ["oversized", "descending", "duplicate", "scope", "future", "invalid_money", "mixed_status"],
)
def test_backend_contract_violations_do_not_emit_partial_pages(problem: str) -> None:
    original = row(1)
    malformed = original.model_copy(
        update={
            "forecast": original.forecast.model_copy(
                update={
                    "reference_price_irr": "private-raw-price"
                    if problem == "invalid_money"
                    else original.forecast.reference_price_irr,
                    "direction": Direction.DOWN
                    if problem == "mixed_status"
                    else original.forecast.direction,
                }
            )
        }
    )
    choices = {
        "oversized": (original,) * 3,
        "descending": (original, row(2)),
        "duplicate": (original, original),
        "scope": (row(4, as_of=AT - timedelta(days=2)),),
        "future": (row(4, as_of=NOW + MIN),),
        "invalid_money": (malformed,),
        "mixed_status": (malformed,),
    }
    with _client(FakePort(choices[problem], unfiltered=True)) as c:
        result = c.get(BASE, params={**RANGE, "limit": 1}, headers=HEADERS)
    assert result.status_code == 503
    assert result.json()["error"]["request_id"] == result.headers["X-Request-ID"]
    assert "private-raw-price" not in result.text and "items" not in result.json()


def test_detail_does_not_read_when_not_ready_or_accept_hidden_scope_param() -> None:
    port = FakePort((row(),))
    with _client(port, ready=False) as c:
        assert c.get(f"{BASE}/{UUID(int=42)}", headers=HEADERS).status_code == 503
        assert c.get(BASE, headers=HEADERS).status_code == 503
    assert not port.calls
    with _client(port) as c:
        assert c.get(f"{BASE}/{UUID(int=42)}?scope=SHADOW", headers=HEADERS).status_code == 422
        assert c.get(f"{BASE}/not-a-uuid", headers=HEADERS).status_code == 422
    assert not port.calls


def test_openapi_documents_paging_and_preserves_private_auth() -> None:
    with _client() as c:
        schema = c.get("/openapi.json", headers=HEADERS).json()
    route = schema["paths"][BASE]["get"]
    assert route["security"] == [{"PrivateBearer": []}]
    assert {p["name"] for p in route["parameters"]} == {
        "from",
        "to",
        "status",
        "bundle",
        "resolved_state",
        "cursor",
        "limit",
    }
    assert schema["paths"][f"{BASE}/{{forecast_id}}"]["get"]["responses"]["404"]


def test_deployment_cursor_key_is_dedicated_and_invalid_config_stays_redacted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from deepnull import storage

    raw_token = "qa-read-role-token".ljust(32, "x")

    class StubEngine:
        def dispose(self) -> None:
            pass

    monkeypatch.setenv("DEEPNULL_PROFILE", "test")
    monkeypatch.setenv("DEEPNULL_FIXTURE_MODE", "false")
    monkeypatch.setenv("DEEPNULL_MODE", "COLLECT_ONLY")
    monkeypatch.setenv("DEEPNULL_READ_TOKEN", raw_token)
    monkeypatch.setenv("DEEPNULL_DATABASE_URL", "postgresql://test.invalid/deepnull_test")
    monkeypatch.delenv("DEEPNULL_OPS_TOKEN", raising=False)
    monkeypatch.delenv("DEEPNULL_SOURCE_REGISTRY", raising=False)
    monkeypatch.setattr(storage, "make_engine", lambda _: StubEngine())
    monkeypatch.setattr(storage, "is_api_ready", lambda *a, **k: True)
    for malformed in ("unverified-short-qa-credential", raw_token.encode().hex()):
        monkeypatch.setenv("DEEPNULL_CURSOR_KEY", malformed)
        with pytest.raises(ValueError, match="dedicated") as error:
            main.app_from_env()
        assert malformed not in str(error.value)
    monkeypatch.setenv("DEEPNULL_CURSOR_KEY", bytes(range(32)).hex())
    with TestClient(main.app_from_env()) as c:
        response = c.get(BASE, headers={"Authorization": f"Bearer {raw_token}"})
    assert response.status_code == 200 and response.json()["items"] == []


def test_archived_late_abstention_visible_with_reason_but_late_signal_is_not() -> None:
    abstention = row(15, status=ForecastStatus.NO_SIGNAL)
    late = abstention.model_copy(
        update={
            "forecast": abstention.forecast.model_copy(
                update={
                    "issued_at": abstention.forecast.target_at + MIN,
                    "reason_codes": (Reason.DEADLINE_EXCEEDED, Reason.MISSED_SLOT),
                }
            ),
            "invalidations": (),
        }
    )
    signal = row(16)
    late_signal = signal.model_copy(
        update={
            "forecast": signal.forecast.model_copy(update={"issued_at": signal.forecast.target_at}),
            "invalidations": (),
        }
    )
    with _client(FakePort((late_signal, late))) as client:
        abstained = client.get(f"{BASE}/{late.forecast.forecast_id}", headers=HEADERS)
        invalid = client.get(f"{BASE}/{late_signal.forecast.forecast_id}", headers=HEADERS)
    assert abstained.status_code == 200 and invalid.status_code == 503
    f = abstained.json()["forecast"]
    assert f["status"] == "NO_SIGNAL" and f["issued_at"] > f["target_at"]
    assert f["direction"] is None and f["reason_codes"] == ["DEADLINE_EXCEEDED", "MISSED_SLOT"]


@pytest.mark.parametrize(
    "codes",
    [
        (),
        (Reason.MISSED_SLOT, Reason.NO_APPROVED_MODEL),
        (Reason.LOW_CONFIDENCE, Reason.LOW_CONFIDENCE),
    ],
)
def test_archived_abstentions_require_unique_nonempty_canonical_reasons(
    codes: tuple[Reason, ...],
) -> None:
    abstention = row(17, status=ForecastStatus.NO_SIGNAL)
    altered = abstention.model_copy(
        update={"forecast": abstention.forecast.model_copy(update={"reason_codes": codes})}
    )
    with _client(FakePort((altered,))) as client:
        assert client.get(BASE, headers=HEADERS).status_code == 503
