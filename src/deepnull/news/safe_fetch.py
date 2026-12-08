"""One bounded HTTPS read from a reviewed, numerically pinned public feed endpoint.

No live registry entries, network startup, retries, or API request-path wiring.
"""

import asyncio
import re
import socket
import ssl
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from ipaddress import IPv4Address, IPv6Address, IPv6Network, ip_address
from threading import BoundedSemaphore
from time import monotonic
from typing import Final

from deepnull.news.feed import MAX_FEED_BYTES, FeedFormat, FeedSource, _looks_like_dns

_MAX_HEADERS: Final = 16 * 1024
_MAX_HEADER_FIELDS: Final = 48
_MAX_HEADER_LINE: Final = 2048
_MAX_CHUNKS: Final = 1024
_TIMEOUT_SECONDS: Final = 8.0
_CA_FILE: Final = "/etc/ssl/certs/ca-certificates.crt"
_PATH = re.compile(r"/(?:[A-Za-z0-9._~-]+/)*[A-Za-z0-9._~-]*")
_SHA = re.compile(r"[a-f0-9]{64}")
_STATUS = re.compile(rb"HTTP/1\.[01] ([1-5][0-9]{2})(?: [ -~]*)?")
_HEADER = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_CHUNK_SIZE = re.compile(rb"[0-9a-fA-F]{1,6}\r\n")
_IPV6_GLOBAL = IPv6Network("2000::/3")
_SLOTS = BoundedSemaphore(2)


class FetchCode(StrEnum):
    NOT_ADMITTED = "NOT_ADMITTED"
    INVALID_ENDPOINT = "INVALID_ENDPOINT"
    BUSY = "BUSY"
    TLS_FAILED = "TLS_FAILED"
    UNEXPECTED_PEER = "UNEXPECTED_PEER"
    NETWORK_FAILED = "NETWORK_FAILED"
    TIMEOUT = "TIMEOUT"
    INVALID_FRAMING = "INVALID_FRAMING"
    BODY_LIMIT = "BODY_LIMIT"
    INVALID_MEDIA_TYPE = "INVALID_MEDIA_TYPE"
    REDIRECT_REFUSED = "REDIRECT_REFUSED"
    HTTP_ERROR = "HTTP_ERROR"


class FeedFetchError(ValueError):
    """Fixed diagnostic. Never includes a remote header, endpoint or body."""

    def __init__(self, code: FetchCode, status: int | None = None) -> None:
        self.code = code
        self.status = status
        super().__init__(code.value)


def _public_ip(value: str) -> IPv4Address | IPv6Address:
    if not isinstance(value, str) or "%" in value or len(value) > 39:
        raise FeedFetchError(FetchCode.INVALID_ENDPOINT)
    try:
        addr = ip_address(value)
    except ValueError:
        raise FeedFetchError(FetchCode.INVALID_ENDPOINT) from None
    if (
        str(addr) != value
        or not addr.is_global
        or addr.is_reserved
        or addr.is_multicast
        or addr.is_link_local
        or addr.is_loopback
        or addr.is_unspecified
        or (
            isinstance(addr, IPv6Address)
            and (
                addr not in _IPV6_GLOBAL
                or addr.ipv4_mapped is not None
                or addr.sixtofour is not None
                or addr.teredo is not None
            )
        )
    ):
        raise FeedFetchError(FetchCode.INVALID_ENDPOINT)
    return addr


@dataclass(frozen=True, slots=True, kw_only=True)
class PinnedFeed:
    """Trusted registry decision input; metadata alone does not establish rights."""

    source: FeedSource
    hostname: str
    path: str
    public_address: str
    registry_sha256: str
    allow_network: bool = False

    def __post_init__(self) -> None:
        if (
            not isinstance(self.source, FeedSource)
            or not isinstance(self.registry_sha256, str)
            or not _SHA.fullmatch(self.registry_sha256)
            or not isinstance(self.hostname, str)
            or not _looks_like_dns(self.hostname)
            or not isinstance(self.path, str)
            or len(self.path) > 512
            or not _PATH.fullmatch(self.path)
            or any(segment in {".", ".."} for segment in self.path.split("/"))
            or type(self.allow_network) is not bool
        ):
            raise FeedFetchError(FetchCode.INVALID_ENDPOINT)
        _public_ip(self.public_address)


@dataclass(frozen=True, slots=True, kw_only=True)
class FeedPayload:
    source_id: str
    registry_sha256: str
    media_type: str
    received_at: datetime
    body: bytes = field(repr=False)


def _tls_context() -> ssl.SSLContext:
    # Not create_default_context(): that can honor SSLKEYLOGFILE. The fixed
    # Debian/Ubuntu bundle also keeps SSL_CERT_FILE/DIR out of trust decisions.
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.hostname_checks_common_name = False
    ctx.set_alpn_protocols(["http/1.1"])
    ctx.load_verify_locations(cafile=_CA_FILE)
    return ctx


async def _open_pinned(
    endpoint: PinnedFeed, deadline: float
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    ip = _public_ip(endpoint.public_address)
    if isinstance(ip, IPv6Address):
        family = socket.AF_INET6
        target: tuple[str, int] | tuple[str, int, int, int] = (str(ip), 443, 0, 0)
    else:
        family, target = socket.AF_INET, (str(ip), 443)
    ctx = _tls_context()
    if monotonic() >= deadline:
        raise FeedFetchError(FetchCode.TIMEOUT)
    raw = socket.socket(family, socket.SOCK_STREAM, socket.IPPROTO_TCP)
    transferred = False
    try:
        raw.setblocking(False)
        # Numeric endpoint only. No DNS, fallback address, transparent proxy
        # configuration or custom connection hook comes from publisher bytes.
        await asyncio.get_running_loop().sock_connect(raw, target)
        peer = raw.getpeername()
        if peer[0] != str(ip) or peer[1] != 443:
            raise FeedFetchError(FetchCode.UNEXPECTED_PEER)
        reader, writer = await asyncio.open_connection(
            sock=raw,
            ssl=ctx,
            server_hostname=endpoint.hostname,
            limit=_MAX_HEADERS,
            ssl_shutdown_timeout=1.0,
        )
        transferred = True
        return reader, writer
    finally:
        if not transferred:
            raw.close()


def _get_request(endpoint: PinnedFeed) -> bytes:
    family = (
        "application/rss+xml"
        if endpoint.source.format is FeedFormat.RSS
        else "application/atom+xml"
    )
    return (
        f"GET {endpoint.path} HTTP/1.1\r\n"
        f"Host: {endpoint.hostname}\r\n"
        f"Accept: {family}, application/xml, text/xml\r\n"
        "Accept-Encoding: identity\r\n"
        "User-Agent: DeepNull-Feed/1\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii")


async def _read_headers(reader: asyncio.StreamReader) -> dict[bytes, bytes]:
    raw = await reader.readuntil(b"\r\n\r\n")
    lines = raw[:-4].split(b"\r\n")
    if len(raw) > _MAX_HEADERS or len(lines) > _MAX_HEADER_FIELDS + 1:
        raise FeedFetchError(FetchCode.INVALID_FRAMING)
    status_line = _STATUS.fullmatch(lines[0])
    if status_line is None or len(lines[0]) > _MAX_HEADER_LINE:
        raise FeedFetchError(FetchCode.INVALID_FRAMING)
    status = int(status_line[1])
    if status != 200:
        code = (
            FetchCode.REDIRECT_REFUSED
            if 300 <= status < 400 and status != 304
            else FetchCode.HTTP_ERROR
        )
        raise FeedFetchError(code, status)
    headers: dict[bytes, bytes] = {}
    for line in lines[1:]:
        key, separator, value = line.partition(b":")
        lowered = key.lower()
        if (
            not separator
            or not _HEADER.fullmatch(key)
            or lowered in headers
            or len(line) > _MAX_HEADER_LINE
            or any((c < 32 and c != 9) or c > 126 for c in value)
        ):
            raise FeedFetchError(FetchCode.INVALID_FRAMING)
        headers[lowered] = value.strip(b" \t")
    return headers


def _media_type(headers: dict[bytes, bytes], format_: FeedFormat) -> str:
    pieces = headers.get(b"content-type", b"").lower().split(b";")
    xml = {b"application/xml", b"text/xml"}
    xml.add(b"application/rss+xml" if format_ is FeedFormat.RSS else b"application/atom+xml")
    if (
        pieces[0].strip() not in xml
        or len(pieces) > 2
        or (len(pieces) == 2 and pieces[1].strip() not in {b"charset=utf-8", b'charset="utf-8"'})
        or headers.get(b"content-encoding", b"identity").lower() != b"identity"
    ):
        raise FeedFetchError(FetchCode.INVALID_MEDIA_TYPE)
    return pieces[0].strip().decode("ascii")


async def _chunks(reader: asyncio.StreamReader) -> bytes:
    body = bytearray()
    for index in range(_MAX_CHUNKS + 1):
        header = await reader.readuntil(b"\r\n")
        if not _CHUNK_SIZE.fullmatch(header):
            raise FeedFetchError(FetchCode.INVALID_FRAMING)
        size = int(header, 16)
        if not size:
            if await reader.readexactly(2) != b"\r\n":  # no extension or trailer metadata
                raise FeedFetchError(FetchCode.INVALID_FRAMING)
            return bytes(body)
        if index == _MAX_CHUNKS or size > MAX_FEED_BYTES - len(body):
            raise FeedFetchError(FetchCode.BODY_LIMIT)
        body.extend(await reader.readexactly(size))
        if await reader.readexactly(2) != b"\r\n":
            raise FeedFetchError(FetchCode.INVALID_FRAMING)
    raise FeedFetchError(FetchCode.BODY_LIMIT)


async def _body(reader: asyncio.StreamReader, headers: dict[bytes, bytes]) -> bytes:
    length = headers.get(b"content-length")
    transfer = headers.get(b"transfer-encoding")
    if transfer is not None:
        if length is not None or transfer.lower() != b"chunked":
            raise FeedFetchError(FetchCode.INVALID_FRAMING)
        return await _chunks(reader)
    if length is not None:
        if not 1 <= len(length) <= 6 or not length.isdigit() or int(length) > MAX_FEED_BYTES:
            raise FeedFetchError(FetchCode.BODY_LIMIT)
        return await reader.readexactly(int(length))
    # Close-delimited body: never read unboundedly and never reuse this connection.
    body = bytearray()
    while chunk := await reader.read(min(4096, MAX_FEED_BYTES + 1 - len(body))):
        body.extend(chunk)
        if len(body) > MAX_FEED_BYTES:
            raise FeedFetchError(FetchCode.BODY_LIMIT)
    return bytes(body)


async def fetch_feed(endpoint: PinnedFeed) -> FeedPayload:
    """Return bounded response bytes from one trusted endpoint; parse separately.

    No opt-in through input URLs. The single worker can use this only after a
    separate, audited registry admission; no such entries ship with this module.
    """
    if (
        not isinstance(endpoint, PinnedFeed)
        or not endpoint.allow_network
        or not endpoint.source.approved
        or endpoint.source.source_id.casefold().startswith("fixture:")
    ):
        raise FeedFetchError(FetchCode.NOT_ADMITTED)
    if not _SLOTS.acquire(blocking=False):
        raise FeedFetchError(FetchCode.BUSY)
    writer: asyncio.StreamWriter | None = None
    try:
        deadline = monotonic() + _TIMEOUT_SECONDS
        async with asyncio.timeout(_TIMEOUT_SECONDS):
            reader, writer = await _open_pinned(endpoint, deadline)
            writer.write(_get_request(endpoint))
            await writer.drain()
            headers = await _read_headers(reader)
            media = _media_type(headers, endpoint.source.format)
            body = await _body(reader, headers)
            if not body:
                raise FeedFetchError(FetchCode.INVALID_FRAMING)
            if monotonic() >= deadline:
                raise FeedFetchError(FetchCode.TIMEOUT)
            return FeedPayload(
                source_id=endpoint.source.source_id,
                registry_sha256=endpoint.registry_sha256,
                media_type=media,
                received_at=datetime.now(UTC),
                body=body,
            )
    except TimeoutError:
        raise FeedFetchError(FetchCode.TIMEOUT) from None
    except ssl.SSLError:
        raise FeedFetchError(FetchCode.TLS_FAILED) from None
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        raise FeedFetchError(FetchCode.INVALID_FRAMING) from None
    except OSError:
        raise FeedFetchError(FetchCode.NETWORK_FAILED) from None
    finally:
        try:
            if writer is not None:
                # One request per connection. Do not wait on attacker-controlled
                # TLS shutdown or leave a reusable pooled connection behind.
                writer.transport.abort()
        finally:
            _SLOTS.release()
