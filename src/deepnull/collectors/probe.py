"""One bounded public data probe, independent of production ingest and authenticated APIs."""

import http.client
import json
import socket
import ssl
import subprocess
import sys
from datetime import UTC, datetime
from hashlib import sha256
from ipaddress import IPv4Address, IPv6Address, ip_address
from pathlib import Path
from time import monotonic
from typing import Final

from deepnull.collectors.registry import LoadedCatalog, RegistryError, load_catalog

_ID: Final = "standard-bullion"
_HOST: Final = "standardbullion.com"
_PATH: Final = "/api/v1/market/history?metal=XAU&range=24h"
_URL: Final = "https://" + _HOST + _PATH
_MAX_BYTES: Final = 512 * 1024
_TIMEOUT_SECONDS: Final = 10.0


def _global_unicast(address: str | int) -> bool:
    if not isinstance(address, str):
        return False
    ip: IPv4Address | IPv6Address = ip_address(address)
    if isinstance(ip, IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


class _PinnedHttps(http.client.HTTPSConnection):
    """Connect to a checked DNS answer and authenticate TLS against the original host."""

    def __init__(self) -> None:
        self.deadline = monotonic() + _TIMEOUT_SECONDS
        self.tls = ssl.create_default_context()
        self.connected_socket: ssl.SSLSocket | None = None
        super().__init__(_HOST, 443, timeout=_TIMEOUT_SECONDS, context=self.tls)

    def remaining(self) -> float:
        seconds = self.deadline - monotonic()
        if seconds <= 0:
            raise TimeoutError("probe deadline")
        return seconds

    def connect(self) -> None:
        answers = socket.getaddrinfo(_HOST, 443, type=socket.SOCK_STREAM)
        if not answers or len(answers) > 24 or any(not _global_unicast(x[4][0]) for x in answers):
            raise RegistryError("public source DNS returned an unapproved address")
        # No proxy, cookie, credential, redirect, or second resolution. The fixed public URL
        # is deliberately not configurable; production collectors need their own admission.
        family, kind, protocol, _name, target = answers[0]
        raw = socket.socket(family, kind, protocol)
        try:
            raw.settimeout(self.remaining())
            raw.connect(target)
            if raw.getpeername()[0] != target[0]:
                raise RegistryError("source peer did not match the selected public address")
            raw.settimeout(self.remaining())
            tls = self.tls.wrap_socket(raw, server_hostname=_HOST)
        except BaseException:
            raw.close()
            raise
        self.connected_socket = tls
        self.sock = tls


def _read_public_body() -> bytes:
    conn = _PinnedHttps()
    try:
        conn.request(
            "GET", _PATH, headers={"Accept": "application/json", "Accept-Encoding": "identity"}
        )
        with conn.getresponse() as r:
            if r.status != 200:  # no redirect following and no retry on this diagnostic path
                raise RegistryError(f"public source did not return HTTP 200 (status {r.status})")
            if (
                r.getheader("Content-Encoding", "identity").lower() != "identity"
                or r.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
                != "application/json"
            ):
                raise RegistryError("unexpected source response type")
            advertised = r.getheader("Content-Length")
            if advertised and (not advertised.isdecimal() or int(advertised) > _MAX_BYTES):
                raise RegistryError("public source response exceeds byte limit")
            raw = bytearray()
            while True:
                assert conn.connected_socket is not None
                conn.connected_socket.settimeout(conn.remaining())
                chunk = r.read1(min(4096, _MAX_BYTES + 1 - len(raw)))
                if not chunk:
                    break
                raw.extend(chunk)
                if len(raw) > _MAX_BYTES:
                    raise RegistryError("public source response exceeds byte limit")
            return bytes(raw)
    except (OSError, http.client.HTTPException):
        raise RegistryError("bounded public source probe could not connect or complete") from None
    finally:
        conn.close()


def _bounded_capture(registry_path: Path, expected_hash: str) -> bytes:
    # A process deadline covers DNS, HTTP headers, and body/chunk framing.
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "deepnull.collectors.probe",
                "--live-receipt",
                str(registry_path),
                expected_hash,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=_TIMEOUT_SECONDS + 1,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise RegistryError("public source exceeded the end-to-end probe deadline") from None
    except OSError:
        raise RegistryError("unable to start the bounded source diagnostic") from None
    if result.returncode != 0 or len(result.stdout) > 4096:
        raise RegistryError("bounded public source diagnostic did not return a valid receipt")
    return result.stdout


def _authorize(catalog: LoadedCatalog, source_id: str | None) -> None:
    record = next((s for s in catalog.content.sources if s.source_id == source_id), None)
    if (
        source_id != _ID
        or record is None
        or record.rights != "ATTRIBUTION"
        or not record.requires_attribution
        or _URL not in record.endpoints
    ):
        raise RegistryError("choose a source approved for a one-time public probe")


def _receipt(catalog: LoadedCatalog, raw: bytes) -> dict[str, object]:
    try:
        obj: object = json.loads(raw)
    except (UnicodeError, ValueError, RecursionError):
        raise RegistryError("public source returned malformed JSON") from None
    if (
        not isinstance(obj, dict)
        or obj.get("metal") != "XAU"
        or obj.get("unit") != "USD per troy ounce"
        or not isinstance(points := obj.get("points"), list)
        or not 1 <= len(points) <= 144
    ):
        raise RegistryError("public source response failed envelope verification")
    return {
        "schema_version": 1,
        "catalog_sha256": catalog.sha256,
        "source_id": _ID,
        "network_attempted": True,
        "response_status": 200,
        "received_at": datetime.now(UTC).isoformat(),
        "payload_sha256": sha256(raw).hexdigest(),
        "payload_bytes": len(raw),
        "rows_reported": len(points),
        "published_unit": "USD per troy ounce",
        "attribution": "Data by Standard Bullion: https://standardbullion.com",
        "admitted": False,
    }


def public_probe(
    catalog: LoadedCatalog, source_id: str | None, registry_path: Path
) -> dict[str, object]:
    _authorize(catalog, source_id)
    raw = _bounded_capture(registry_path, catalog.sha256)
    try:
        result: object = json.loads(raw)
    except (UnicodeError, ValueError, RecursionError):
        raise RegistryError("public source diagnostic returned a malformed receipt") from None
    if (
        not isinstance(result, dict)
        or result.get("catalog_sha256") != catalog.sha256
        or result.get("source_id") != _ID
        or result.get("admitted") is not False
        or result.get("network_attempted") is not True
    ):
        raise RegistryError("public source diagnostic failed receipt verification")
    return dict(result)


def _child_main(args: list[str]) -> int:
    if len(args) != 3 or args[0] != "--live-receipt":
        return 2
    try:
        catalog = load_catalog(Path(args[1]))
        if catalog.sha256 != args[2]:
            return 2
        _authorize(catalog, _ID)
        # Re-check policy in the child and expose only a bounded metadata receipt.
        print(json.dumps(_receipt(catalog, _read_public_body()), sort_keys=True))
    except RegistryError:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(_child_main(sys.argv[1:]))
