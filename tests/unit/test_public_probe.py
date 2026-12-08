import json
import socket
import subprocess
from pathlib import Path

import pytest

from deepnull import cli
from deepnull.collectors import probe
from deepnull.collectors.registry import RegistryError, load_catalog

_PATH = Path("configs/sources.yaml")
_RAW = b'{"metal":"XAU","unit":"USD per troy ounce","points":[{"t":"fixture-payload","price":7}]}'


def test_probe_is_only_for_static_authorized_source(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(probe, "_bounded_capture", lambda *args: pytest.fail("unexpected network"))
    catalog = load_catalog(_PATH)
    for source in (None, "pricedb", "tgju", "nope"):
        with pytest.raises(RegistryError, match="approved for a one-time"):
            probe.public_probe(catalog, source, _PATH)


def test_child_checks_policy_and_emits_only_receipt(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    catalog = load_catalog(_PATH)
    monkeypatch.setattr(probe, "_read_public_body", lambda: pytest.fail("unexpected network"))
    assert probe._child_main([]) == 2
    assert probe._child_main(["--live-receipt", str(_PATH), "wrong-hash"]) == 2
    monkeypatch.setattr(probe, "_read_public_body", lambda: _RAW)
    assert probe._child_main(["--live-receipt", str(_PATH), catalog.sha256]) == 0
    printed = capsys.readouterr().out
    receipt = json.loads(printed)
    assert receipt["network_attempted"] is True
    assert receipt["response_status"] == 200 and receipt["rows_reported"] == 1
    assert receipt["admitted"] is False
    assert "fixture-payload" not in printed


def test_probe_rejects_malformed_provider_data(monkeypatch: pytest.MonkeyPatch) -> None:
    catalog = load_catalog(_PATH)
    for raw in (b"<html>", b"[]", b'{"metal":"XAU","unit":"USD per gram","points":[{}]}'):
        with pytest.raises(RegistryError):
            probe._receipt(catalog, raw)
    monkeypatch.setattr(probe, "_bounded_capture", lambda *args: b'{"bad":"receipt"}')
    with pytest.raises(RegistryError, match="verification"):
        probe.public_probe(catalog, "standard-bullion", _PATH)


@pytest.mark.parametrize(
    "address", ["::1", "::ffff:127.0.0.1", "127.0.0.1", "224.1.1.1", "192.168.3.8"]
)
def test_probe_disallows_nonpublic_dns_answers(
    address: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))],
    )
    monkeypatch.setattr(socket, "socket", lambda *a, **k: pytest.fail("unexpected socket"))
    with pytest.raises(RegistryError, match="unapproved address"):
        probe._read_public_body()


def test_probe_enforces_a_wall_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    def expired(command: list[str], **kwargs: object) -> None:
        assert command[1:4] == ["-m", "deepnull.collectors.probe", "--live-receipt"]
        assert kwargs["timeout"] == 11.0
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", expired)
    with pytest.raises(RegistryError, match="end-to-end probe deadline"):
        probe._bounded_capture(_PATH, "f" * 64)


def test_cli_live_flag_reaches_checked_receipt(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        probe,
        "_bounded_capture",
        lambda _path, digest: json.dumps(
            probe._receipt(load_catalog(_PATH), _RAW) | {"catalog_sha256": digest}
        ).encode(),
    )
    assert cli.main(["sources", "probe", "--source", "standard-bullion", "--live"]) == 0
    assert json.loads(capsys.readouterr().out)["network_attempted"] is True
