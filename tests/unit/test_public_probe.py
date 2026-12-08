import json
import socket
import subprocess
from pathlib import Path

import pytest

from deepnull.collectors import probe
from deepnull.collectors.registry import RegistryError, load_catalog


def test_probe_is_only_for_static_authorized_source(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(probe, "_bounded_capture", lambda: pytest.fail("unexpected network"))
    catalog = load_catalog(Path("configs/sources.yaml"))
    for source in (None, "pricedb", "tgju", "nope"):
        with pytest.raises(RegistryError, match="approved for a one-time"):
            probe.public_probe(catalog, source)


def test_probe_returns_verified_envelope_metadata_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        probe,
        "_bounded_capture",
        lambda: json.dumps(
            {
                "metal": "XAU",
                "unit": "USD per troy ounce",
                "points": [{"t": "fixture-payload", "price": 7}],
            }
        ).encode(),
    )
    receipt = probe.public_probe(load_catalog(Path("configs/sources.yaml")), "standard-bullion")
    assert receipt["network_attempted"] is True
    assert receipt["response_status"] == 200 and receipt["rows_reported"] == 1
    assert receipt["admitted"] is False
    assert "fixture-payload" not in repr(receipt)


def test_probe_rejects_malformed_provider_data(monkeypatch: pytest.MonkeyPatch) -> None:
    catalog = load_catalog(Path("configs/sources.yaml"))
    for raw in (b"<html>", b"[]", b'{"metal":"XAU","unit":"USD per gram","points":[{}]}'):
        monkeypatch.setattr(probe, "_bounded_capture", lambda raw=raw: raw)
        with pytest.raises(RegistryError):
            probe.public_probe(catalog, "standard-bullion")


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
        assert command[1:] == ["-m", "deepnull.collectors.probe"]
        assert kwargs["timeout"] == 11.0
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", expired)
    with pytest.raises(RegistryError, match="end-to-end probe deadline"):
        probe._bounded_capture()
