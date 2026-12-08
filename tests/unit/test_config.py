from pathlib import Path

import pytest

from deepnull.config import ConfigError, load_config, load_deployment


def test_defaults_and_reference_yaml() -> None:
    assert load_config() == load_config(Path("configs/defaults.yaml"))
    assert load_config().horizon_minutes == 60
    assert load_config().news.approved_monthly_budget_usd == 0


def test_config_errors_do_not_quote_secret(tmp_path: Path) -> None:
    path = tmp_path / "unsafe.yaml"
    path.write_text("news:\n  approved_monthly_budget_usd: 100\n  api_key: unsafe-test-value\n")
    with pytest.raises(ConfigError) as raised:
        load_config(path)
    assert "unsafe-test-value" not in str(raised.value)
    assert "approved_monthly_budget_usd" in str(raised.value)


@pytest.mark.parametrize("profile", ["staging", "production"])
def test_fixture_not_allowed_in_delivery_profiles(profile: str) -> None:
    with pytest.raises(ConfigError):
        load_deployment({"DEEPNULL_PROFILE": profile, "DEEPNULL_FIXTURE_MODE": "true"})


def test_secrets_redacted_and_no_publication() -> None:
    deployment = load_deployment({"DEEPNULL_READ_TOKEN": "unsafe-test-value"})
    assert "unsafe-test-value" not in repr(deployment)
    with pytest.raises(ConfigError, match="COLLECT_ONLY"):
        load_deployment({"DEEPNULL_MODE": "PUBLISHED"})


@pytest.mark.parametrize("value", ["-1", "0", "601", "complex", ""])
def test_private_request_rate_limit_is_bounded(value: str) -> None:
    with pytest.raises(ConfigError, match="private API request limit"):
        load_deployment({"DEEPNULL_API_REQUESTS_PER_MINUTE": value})


def test_private_request_rate_limit_keeps_safe_default() -> None:
    assert load_deployment({}).requests_per_minute == 60
    assert load_deployment({"DEEPNULL_API_REQUESTS_PER_MINUTE": "360"}).requests_per_minute == 360
