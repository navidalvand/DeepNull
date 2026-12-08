"""Imports and executes the same composition entrypoint used by Docker/uvicorn."""

import pytest
from fastapi.testclient import TestClient

from deepnull.api.main import app_from_env
from deepnull.config import ConfigError


def test_production_entrypoint_can_be_live_but_unready_without_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = "only-for-private-api-test-token-value"
    monkeypatch.setenv("DEEPNULL_PROFILE", "production")
    monkeypatch.setenv("DEEPNULL_READ_TOKEN", token)
    for name in ("MODE", "DATABASE_URL", "FIXTURE_MODE", "OPS_TOKEN"):
        monkeypatch.delenv(f"DEEPNULL_{name}", raising=False)
    with TestClient(app_from_env()) as client:
        assert client.get("/health/live").status_code == 200
        assert client.get("/health/ready").status_code == 503
        assert client.get("/v1/market/latest").status_code == 401
        assert (
            client.get(
                "/v1/forecast/latest", headers={"Authorization": "Bearer " + token}
            ).status_code
            == 503
        )


def test_factory_forbids_production_fixtures(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPNULL_PROFILE", "production")
    monkeypatch.setenv("DEEPNULL_FIXTURE_MODE", "true")
    monkeypatch.setenv("DEEPNULL_MODE", "COLLECT_ONLY")
    with pytest.raises(ConfigError):
        app_from_env()


@pytest.mark.parametrize("fixture_mode", [False, True])
def test_unattested_database_role_or_mode_never_claims_a_ready_market(
    monkeypatch: pytest.MonkeyPatch, fixture_mode: bool
) -> None:
    """Tests the app/factory boundary. PostgreSQL attestation SQL has separate real-DB tests."""
    from deepnull import storage

    token = "private-api-composition-test-credential"
    monkeypatch.setenv("DEEPNULL_MODE", "COLLECT_ONLY")
    monkeypatch.setenv("DEEPNULL_PROFILE", "test")
    monkeypatch.setenv("DEEPNULL_READ_TOKEN", token)
    monkeypatch.delenv("DEEPNULL_OPS_TOKEN", raising=False)
    monkeypatch.setenv("DEEPNULL_FIXTURE_MODE", str(fixture_mode).lower())
    monkeypatch.setenv("DEEPNULL_DATABASE_URL", "postgresql://test.invalid/deepnull_test")
    checks: list[bool] = []

    class StubEngine:
        def dispose(self) -> None:
            pass

    engine = StubEngine()
    monkeypatch.setattr(storage, "make_engine", lambda _: engine)

    def rejected(candidate: object, *, fixture_mode: bool) -> bool:
        assert candidate is engine
        checks.append(fixture_mode)
        return False

    def unexpected_reader(_: object) -> None:
        pytest.fail("unattested connection must not read any fixture data")

    monkeypatch.setattr(storage, "is_api_ready", rejected)
    monkeypatch.setattr(storage, "read_fixture_latest", unexpected_reader)
    with TestClient(app_from_env()) as c:
        assert c.get("/health/live").status_code == 200 and not checks
        assert c.get("/v1/status").status_code == 401 and not checks
        for path in ("/health/ready", "/v1/status", "/v1/forecast/latest", "/v1/market/latest"):
            result = c.get(path, headers={"Authorization": "Bearer " + token})
            assert result.status_code == 503
            assert set(result.json()) == {"error"}
            assert result.json()["error"]["code"] == "UNAVAILABLE"
        assert checks == [fixture_mode] * 4


def test_environment_rate_limit_stays_enforced_per_authorized_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi.testclient import TestClient

    from deepnull.api.main import app_from_env

    token = "private-rate-test-token-with-32-chars"
    monkeypatch.delenv("DEEPNULL_DATABASE_URL", raising=False)
    monkeypatch.setenv("DEEPNULL_READ_TOKEN", token)
    monkeypatch.setenv("DEEPNULL_API_REQUESTS_PER_MINUTE", "1")
    with TestClient(app_from_env()) as client:
        headers = {"Authorization": "Bearer " + token}
        assert client.get("/openapi.json", headers=headers).status_code == 200
        limited = client.get("/openapi.json", headers=headers)
        assert limited.status_code == 429
        assert int(limited.headers["Retry-After"]) > 0


def test_optional_fixture_evidence_is_never_opened_before_full_ready_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from deepnull.api.main import _load_fixture_evaluation

    for key in (
        "DEEPNULL_FIXTURE_EVALUATION_REPORT",
        "DEEPNULL_FIXTURE_EVALUATION_SHA256",
        "DEEPNULL_FIXTURE_EVALUATION_COMPLETED_AT",
    ):
        monkeypatch.delenv(key, raising=False)
    assert _load_fixture_evaluation(lambda: False) is None
    monkeypatch.setenv("DEEPNULL_FIXTURE_EVALUATION_REPORT", "/unread-path")
    with pytest.raises(ValueError, match="complete pinned"):
        _load_fixture_evaluation(lambda: True)
    monkeypatch.setenv("DEEPNULL_FIXTURE_EVALUATION_SHA256", "0" * 64)
    monkeypatch.setenv("DEEPNULL_FIXTURE_EVALUATION_COMPLETED_AT", "2026-12-08T22:27:00Z")
    with pytest.raises(ValueError, match="migrated fixture reader"):
        _load_fixture_evaluation(lambda: False)
    with pytest.raises(ValueError, match="Unable to verify") as error:
        _load_fixture_evaluation(lambda: True)
    assert "/unread-path" not in str(error.value)
