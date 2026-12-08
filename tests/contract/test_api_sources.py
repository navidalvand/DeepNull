"""Private source summaries never contact providers or infer health from catalog evidence."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from deepnull.api import main
from deepnull.api.sources import SourceReadRecord, SourceTelemetry, catalog_source_port
from deepnull.collectors.registry import load_catalog
from deepnull.domain.assets import Asset

READ = "read-test-credential-not-for-deployments"
OPS = "ops-test-credential-not-for-deployments"
HEADERS = {"Authorization": f"Bearer {READ}"}
NOW = datetime(2026, 12, 8, 20, 10, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
GOLD = Asset.GOLD_18K_IRR_PER_GRAM
USD = Asset.USD_IRR_FREE
XAU = Asset.XAUUSD_USD_PER_TROY_OZ
REGISTRY = Path("configs/sources.yaml")


def monitored(
    *,
    expiry: datetime = NOW + MINUTE,
    health: str = "HEALTHY",
    checked: datetime = NOW,
) -> SourceReadRecord:
    tehran = timezone(timedelta(hours=3, minutes=30))
    return SourceReadRecord(
        source_id="qa-observed-shape",
        assets=(USD, GOLD),
        rights="APPROVED_INTERNAL",
        admission="ADMITTED",
        telemetry=SourceTelemetry(
            health=health,
            checked_at=checked,
            valid_until=expiry,
            last_success_at=(NOW - MINUTE).astimezone(tehran),
            observed_at=(NOW - 2 * MINUTE).astimezone(tehran),
            quota_status="AVAILABLE" if health == "HEALTHY" else "EXHAUSTED",
            error_category=None if health == "HEALTHY" else "RATE_LIMITED",
        ),
    )


def test_auth_transport_bounds_and_validation_happen_before_status_port() -> None:
    calls: list[int] = []

    def source_reader() -> tuple[SourceReadRecord, ...]:
        calls.append(1)
        return ()

    with TestClient(
        main.create_app(
            ready=lambda: True,
            source_reader=source_reader,
            read_token=READ,
            ops_token=OPS,
            requests_per_minute=5,
            clock=lambda: NOW,
        )
    ) as client:
        for query in ("", "?asset=unrecognized"):
            assert client.get("/v1/sources" + query).status_code == 401
        for query in (
            "?asset=unrecognized",
            f"?assets={GOLD}",
            f"?asset={GOLD}&asset={USD}",
        ):
            result = client.get("/v1/sources" + query, headers=HEADERS)
            assert result.status_code == 422 and result.json()["error"]["code"] == "INVALID_INPUT"
        assert not calls
        assert client.get("/v1/sources", headers=HEADERS).status_code == 200
        assert client.get("/v1/sources", headers=HEADERS).status_code == 200
        result = client.get("/v1/sources", headers=HEADERS)
        assert result.status_code == 429
        assert int(result.headers["Retry-After"]) > 0 and len(calls) == 2
        assert (
            client.get("/v1/sources", headers={"Authorization": f"Bearer {OPS}"}).status_code == 200
        )
        assert client.post("/v1/sources", headers=HEADERS).status_code == 405


def test_default_absence_is_a_real_200_without_manufactured_health() -> None:
    with TestClient(
        main.create_app(ready=lambda: True, read_token=READ, clock=lambda: NOW)
    ) as client:
        response = client.get("/v1/sources", headers=HEADERS)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert UUID(response.headers["X-Request-ID"]).version == 4
    assert response.json() == {
        "schema_version": 1,
        "server_time": "2026-12-08T20:10:00Z",
        "data_mode": "AUTHENTIC",
        "mode": "COLLECT_ONLY",
        "asset": None,
        "status": "NO_ADMITTED_SOURCE",
        "items": [],
    }


def test_bounded_real_offline_catalog_is_redacted_sorted_and_filterable() -> None:
    catalog = load_catalog(REGISTRY)
    with TestClient(
        main.create_app(
            ready=lambda: True,
            read_token=READ,
            source_reader=catalog_source_port(catalog),
        )
    ) as client:
        full = client.get("/v1/sources", headers=HEADERS)
        subset = client.get("/v1/sources", params={"asset": XAU.value}, headers=HEADERS)
    assert full.status_code == subset.status_code == 200
    listed = full.json()["items"]
    assert full.json()["status"] == "NO_ADMITTED_SOURCE"
    assert len(listed) == len(catalog.content.sources) > 0
    assert [item["source_id"] for item in listed] == sorted(item["source_id"] for item in listed)
    assert subset.json()["asset"] == XAU.value
    assert subset.json()["items"] == [item for item in listed if XAU.value in item["assets"]]
    for row in listed:
        assert row["admission"] == "NOT_ADMITTED"
        assert row["health"] == "UNKNOWN" and row["degradation"] == ["NOT_ADMITTED"]
        assert all(
            row[field] is None
            for field in (
                "checked_at",
                "last_success_at",
                "observed_at",
                "lag_seconds",
                "error_category",
                "quota_status",
            )
        )
        assert row["rights"] in {s.rights for s in catalog.content.sources}
    assert "https://" not in full.text
    for private_key in (
        "approval_ref",
        "payload_sha256",
        "median_spacing_minutes",
        "symbol",
        "endpoint",
        "allowed_hosts",
        "documentation",
        "terms",
    ):
        assert not any(private_key in record for record in listed)


@pytest.mark.parametrize(
    ("health", "expected_quota", "expected_error", "degradation"),
    [
        ("HEALTHY", "AVAILABLE", None, []),
        ("DEGRADED", "EXHAUSTED", "RATE_LIMITED", ["SOURCE_DEGRADED"]),
        ("UNAVAILABLE", "EXHAUSTED", "RATE_LIMITED", ["SOURCE_UNAVAILABLE"]),
    ],
)
def test_admitted_telemetry_converted_to_utc_and_lag_not_guessed(
    health: str, expected_quota: str, expected_error: str | None, degradation: list[str]
) -> None:
    with TestClient(
        main.create_app(
            ready=lambda: True,
            read_token=READ,
            clock=lambda: NOW,
            source_reader=lambda: (monitored(health=health),),
        )
    ) as client:
        response = client.get("/v1/sources", params={"asset": GOLD.value}, headers=HEADERS)
        none = client.get("/v1/sources", params={"asset": XAU.value}, headers=HEADERS)
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "SOURCE_HEALTH_RECORDED"
    row = payload["items"][0]
    assert row == {
        "source_id": "qa-observed-shape",
        "assets": [GOLD.value, USD.value],
        "admission": "ADMITTED",
        "rights": "APPROVED_INTERNAL",
        "health": health,
        "checked_at": "2026-12-08T20:10:00Z",
        "last_success_at": "2026-12-08T20:09:00Z",
        "observed_at": "2026-12-08T20:08:00Z",
        "lag_seconds": 120,
        "quota_status": expected_quota,
        "error_category": expected_error,
        "degradation": degradation,
    }
    assert none.json()["items"] == [] and none.json()["status"] == "NO_ADMITTED_SOURCE"


def test_expired_health_does_not_replay_quota_or_current_success() -> None:
    record = monitored(expiry=NOW, checked=NOW - MINUTE)
    with TestClient(
        main.create_app(
            ready=lambda: True,
            read_token=READ,
            clock=lambda: NOW,
            source_reader=lambda: (record,),
        )
    ) as client:
        response = client.get("/v1/sources", headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["status"] == "SOURCE_HEALTH_UNAVAILABLE"
    row = response.json()["items"][0]
    assert row["health"] == "UNKNOWN" and row["degradation"] == ["TELEMETRY_EXPIRED"]
    assert row["lag_seconds"] == 120 and row["last_success_at"] == "2026-12-08T20:09:00Z"
    assert row["quota_status"] is row["error_category"] is None


def test_configured_only_and_admitted_without_evidence_do_not_infer_health() -> None:
    catalog = load_catalog(REGISTRY)
    safe = catalog.content.sources[0].model_copy(update={"enabled": True})
    projection = catalog.model_copy(
        update={"content": catalog.content.model_copy(update={"sources": (safe,)})}
    )
    cfg = catalog_source_port(projection)()
    assert cfg[0].admission == "CONFIGURED_ONLY"
    reported = SourceReadRecord.model_validate(
        {
            "source_id": "qa-record-admitted",
            "assets": (USD,),
            "admission": "ADMITTED",
            "rights": "APPROVED_INTERNAL",
        }
    )
    with TestClient(
        main.create_app(
            ready=lambda: True,
            read_token=READ,
            source_reader=lambda: (*cfg, reported),
        )
    ) as client:
        response = client.get("/v1/sources", headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["status"] == "SOURCE_HEALTH_UNAVAILABLE"
    assert {row["health"] for row in response.json()["items"]} == {"UNKNOWN"}
    assert {tuple(row["degradation"]) for row in response.json()["items"]} == {
        ("CONFIG_ONLY",),
        ("NOT_MONITORED",),
    }


def test_fixture_sources_are_isolated_and_never_healthy() -> None:
    fixture = SourceReadRecord(
        source_id="fixture:p01", assets=(GOLD,), admission="FIXTURE_ONLY", rights="FIXTURE"
    )
    with TestClient(
        main.create_app(
            ready=lambda: True,
            read_token=READ,
            fixture_mode=True,
            fixture_reader=tuple,
            source_reader=lambda: (fixture,),
        )
    ) as client:
        response = client.get("/v1/sources", headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["status"] == response.json()["items"][0]["admission"] == "FIXTURE_ONLY"
    assert response.json()["items"][0]["health"] == "UNKNOWN"
    assert response.json()["data_mode"] == "FIXTURE"
    with TestClient(
        main.create_app(
            ready=lambda: True,
            read_token=READ,
            source_reader=lambda: (fixture,),
        )
    ) as client:
        assert client.get("/v1/sources", headers=HEADERS).status_code == 503


@pytest.mark.parametrize(
    "kind", ["oversized", "duplicate", "future", "wrong_scope", "unsafe_id", "raw_error"]
)
def test_invalid_projection_fails_closed_without_echoing_details(kind: str) -> None:
    record = monitored()
    if kind == "oversized":
        rows = (record,) * 61
    elif kind == "duplicate":
        rows = (record, record)
    elif kind == "future":
        rows = (monitored(checked=NOW + MINUTE / 2),)
    elif kind == "wrong_scope":
        rows = (record.model_copy(update={"rights": "RESTRICTED"}),)
    elif kind == "unsafe_id":
        rows = (record.model_copy(update={"source_id": "https://qa.example/private"}),)
    else:
        unsafe = record.telemetry.model_copy(update={"error_category": "DB internal credential"})
        rows = (record.model_copy(update={"telemetry": unsafe}),)
    with TestClient(
        main.create_app(
            ready=lambda: True,
            read_token=READ,
            source_reader=lambda: rows,
            clock=lambda: NOW,
        )
    ) as client:
        response = client.get("/v1/sources", headers=HEADERS)
    assert response.status_code == 503
    assert response.json() == {
        "error": {
            "code": "UNAVAILABLE",
            "message": "Read service unavailable",
            "details": [],
            "request_id": response.headers["X-Request-ID"],
        }
    }


def test_port_errors_and_unready_storage_are_sanitized() -> None:
    calls: list[int] = []

    def failure():
        calls.append(1)
        raise RuntimeError("qa-db-error-private-token")

    for ready in (False, True):
        with TestClient(
            main.create_app(
                ready=lambda available=ready: available,
                read_token=READ,
                source_reader=failure,
            )
        ) as client:
            response = client.get("/v1/sources", headers=HEADERS)
        assert response.status_code == 503
        assert "qa-db-error-private-token" not in response.text
    assert len(calls) == 1


def test_asgi_factory_loads_optional_registry_once_and_never_in_fixture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from deepnull import storage

    @dataclass
    class StubEngine:
        def dispose(self) -> None:
            pass

    calls: list[Path] = []
    monkeypatch.setenv("DEEPNULL_SOURCE_REGISTRY", str(REGISTRY))
    monkeypatch.setenv("DEEPNULL_PROFILE", "test")
    monkeypatch.setenv("DEEPNULL_MODE", "COLLECT_ONLY")
    monkeypatch.setenv("DEEPNULL_READ_TOKEN", READ)
    monkeypatch.delenv("DEEPNULL_OPS_TOKEN", raising=False)
    monkeypatch.setenv("DEEPNULL_DATABASE_URL", "postgresql://test.invalid/deepnull_test")
    monkeypatch.setattr(storage, "make_engine", lambda _: StubEngine())
    monkeypatch.setattr(storage, "is_api_ready", lambda *a, **k: True)
    startup_reader = main.load_source_port

    def counted(path: Path):
        calls.append(path)
        return startup_reader(path)

    monkeypatch.setattr(main, "load_source_port", counted)
    monkeypatch.setattr(
        "deepnull.api.sources.read_source_health", lambda _engine, *, fixture_mode: ()
    )
    monkeypatch.setenv("DEEPNULL_FIXTURE_MODE", "false")
    with TestClient(main.app_from_env()) as client:
        assert client.get("/v1/sources", headers=HEADERS).json()["items"]
        assert client.get("/v1/sources", headers=HEADERS).json()["items"]
    assert calls == [REGISTRY]
    monkeypatch.setenv("DEEPNULL_FIXTURE_MODE", "true")
    with TestClient(main.app_from_env()) as client:
        assert client.get("/v1/sources", headers=HEADERS).json()["items"] == []
    assert calls == [REGISTRY]


def test_openapi_declares_singular_asset_and_existing_bearer_auth() -> None:
    with TestClient(main.create_app(ready=lambda: True, read_token=READ)) as client:
        route = client.get("/openapi.json", headers=HEADERS).json()["paths"]["/v1/sources"]["get"]
    assert route["security"] == [{"PrivateBearer": []}]
    assert [param["name"] for param in route["parameters"]] == ["asset"]
    assert route["parameters"][0]["required"] is False
    assert (
        route["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
        == "#/components/schemas/Sources"
    )
