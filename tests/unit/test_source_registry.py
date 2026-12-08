import json
from pathlib import Path

import pytest

from deepnull.cli import main
from deepnull.collectors.registry import (
    RegistryError,
    load_catalog,
    readiness_report,
    source_report,
)

_REGISTRY = Path("configs/sources.yaml")


def test_registry_closes_admission_and_preserves_lineage() -> None:
    c = load_catalog(_REGISTRY)
    s = {x.source_id: x for x in c.content.sources}
    assert s["pricedb"].group == s["hesabdari"].group == s["rial-rates"].group == "tgju"
    assert s["talasanj"].products[0].semantics == "DERIVED_PROXY"
    assert s["nobitex"].products[0].unit is None
    assert not any(x.enabled or x.retained_raw or x.export_raw for x in s.values())
    assert readiness_report(c)["status"] == "BLOCKED_FOR_1H_VALIDATION"
    assert source_report(c, "standard-bullion")["network_attempted"] is False
    with pytest.raises(RegistryError, match="unknown source ID"):
        source_report(c, "missing")


@pytest.mark.parametrize(
    ("target", "replacement"),
    [
        ("rights: PERSONAL_ONLY", "rights: PERSONAL_ONLY\n    enabled: true"),
        ("rights: PERSONAL_ONLY", "rights: PERSONAL_ONLY\n    retained_raw: true"),
        ("rights: PERSONAL_ONLY", "rights: PERSONAL_ONLY\n    export_raw: true"),
        ("allowed_hosts: [api.priceto.day]", "allowed_hosts: [other.example]"),
        ("unit: IRR_PER_GRAM", "unit: IRR_PER_USDT"),
        ("status: HTTP_200", "status: DOCUMENTATION_ONLY"),
    ],
)
def test_invalid_or_unlicensed_settings_fail_closed(
    tmp_path: Path, target: str, replacement: str
) -> None:
    config = tmp_path / "source.yaml"
    config.write_text(_REGISTRY.read_text().replace(target, replacement, 1))
    with pytest.raises(RegistryError, match="invalid source registry"):
        load_catalog(config)


def test_p02_cli_reports_state_without_network(capsys: pytest.CaptureFixture[str]) -> None:
    assert (
        main(["sources", "probe", "--source", "pricedb", "--config", "configs/defaults.yaml"]) == 0
    )
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["network_attempted"] is False
    assert receipt["sources"][0]["evidence"][0]["rows"] == 7415
    assert main(["data", "audit"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "BLOCKED_FOR_1H_VALIDATION"


def test_duplicate_registry_keys_not_silently_overridden(tmp_path: Path) -> None:
    config = tmp_path / "source.yaml"
    config.write_text(_REGISTRY.read_text().replace("version: 1", "version: 2\nversion: 1", 1))
    with pytest.raises(RegistryError, match="duplicate key"):
        load_catalog(config)
