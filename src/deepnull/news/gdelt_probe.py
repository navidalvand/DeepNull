"""One fixed GDELT v2 manifest diagnostic; no archive or publisher is fetched.

The archive timestamps are batch identifiers, not original publication or
historical availability times. The archive MD5s are unverified claims.
"""

import asyncio
import re
import socket
import ssl
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from ipaddress import IPv6Address
from typing import Final

from deepnull.clock import as_utc
from deepnull.news.safe_fetch import (
    FeedFetchError,
    FetchCode,
    _public_ip,
    _read_headers,
    _tls_context,
)

HOST: Final = "data.gdeltproject.org"
PATH: Final = "/gdeltv2/lastupdate.txt"
MANIFEST_URL: Final = "https://" + HOST + PATH
ATTRIBUTION: Final = "The GDELT Project (https://www.gdeltproject.org/)"
MAX_MANIFEST_BYTES: Final = 2048
_TIMEOUT_SECONDS: Final = 8.0
_KINDS: Final = {
    b"export.CSV.zip": "events",
    b"mentions.CSV.zip": "mentions",
    b"gkg.csv.zip": "gkg",
}
_ROW = re.compile(
    rb"([1-9][0-9]{0,9}) ([a-f0-9]{32}) "
    rb"https?://data\.gdeltproject\.org/gdeltv2/"
    rb"([0-9]{14})\.(export\.CSV\.zip|mentions\.CSV\.zip|gkg\.csv\.zip)"
)


class ManifestError(ValueError):
    """Fixed diagnostic. Never includes submitted text or archive URLs."""


@dataclass(frozen=True, slots=True)
class ArchiveClaim:
    kind: str
    published_bytes: int
    published_md5: str


@dataclass(frozen=True, slots=True)
class LatestManifest:
    batch_at: datetime
    received_at: datetime
    payload_sha256: str
    payload_bytes: int
    archives: tuple[ArchiveClaim, ...]

    def evidence(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "source": "gdelt-v2-latest",
            "manifest_url": MANIFEST_URL,
            "attribution": ATTRIBUTION,
            "batch_at": self.batch_at.isoformat(),
            "received_at": self.received_at.isoformat(),
            "batch_age_seconds": int((self.received_at - self.batch_at).total_seconds()),
            "payload_sha256": self.payload_sha256,
            "payload_bytes": self.payload_bytes,
            "archives": [
                {
                    "kind": a.kind,
                    "published_bytes": a.published_bytes,
                    "published_md5": a.published_md5,
                }
                for a in self.archives
            ],
            "archives_fetched": False,
            "archive_hashes_verified": False,
            "historical_availability_verified": False,
            "admitted": False,
        }


def parse_latest_manifest(payload: bytes, *, received_at: datetime) -> LatestManifest:
    """Parse only the canonical three-member v2 latest batch, never its raw links."""
    if type(payload) is not bytes or not 1 <= len(payload) <= MAX_MANIFEST_BYTES:
        raise ManifestError("MANIFEST_SIZE_LIMIT")
    try:
        receipt = as_utc(received_at)
    except (ValueError, OverflowError):
        raise ManifestError("INVALID_RECEIPT_TIME") from None
    rows = payload.split(b"\n")
    if rows[-1] == b"":
        rows.pop()
    if len(rows) != len(_KINDS):
        raise ManifestError("INVALID_MANIFEST")
    batch: datetime | None = None
    claims: dict[str, ArchiveClaim] = {}
    for raw in rows:
        row = _ROW.fullmatch(raw.removesuffix(b"\r"))
        if row is None:
            raise ManifestError("INVALID_MANIFEST")
        size, digest, stamp, extension = row.groups()
        try:
            row_batch = datetime.strptime(stamp.decode("ascii"), "%Y%m%d%H%M%S").replace(tzinfo=UTC)
        except ValueError:
            raise ManifestError("INVALID_BATCH_TIME") from None
        if (
            row_batch > receipt
            or row_batch.minute % 15
            or row_batch.second
            or row_batch.year < 2015
        ):
            raise ManifestError("INVALID_BATCH_TIME")
        if batch is not None and batch != row_batch:
            raise ManifestError("MIXED_BATCH")
        batch = row_batch
        kind = _KINDS[extension]
        if kind in claims:
            raise ManifestError("DUPLICATE_ARCHIVE")
        claims[kind] = ArchiveClaim(kind, int(size), digest.decode("ascii"))
    assert batch is not None
    return LatestManifest(
        batch,
        receipt,
        sha256(payload).hexdigest(),
        len(payload),
        tuple(claims[kind] for kind in _KINDS.values()),
    )


_REQUEST: Final = (
    f"GET {PATH} HTTP/1.1\r\n"
    f"Host: {HOST}\r\n"
    "Accept: text/plain\r\n"
    "Accept-Encoding: identity\r\n"
    "User-Agent: DeepNull-GDELT-Diagnostic/1\r\n"
    "Connection: close\r\n\r\n"
).encode("ascii")


async def _read_manifest(reader: asyncio.StreamReader) -> bytes:
    headers = await _read_headers(reader)
    media = headers.get(b"content-type", b"").lower().split(b";")
    if (
        media[0].strip() != b"text/plain"
        or len(media) > 2
        or (len(media) == 2 and media[1].strip() not in {b"charset=utf-8", b"charset=us-ascii"})
        or headers.get(b"content-encoding", b"identity").lower() != b"identity"
    ):
        raise FeedFetchError(FetchCode.INVALID_MEDIA_TYPE)
    length = headers.get(b"content-length", b"")
    if b"transfer-encoding" in headers or not 1 <= len(length) <= 4 or not length.isdigit():
        raise FeedFetchError(FetchCode.INVALID_FRAMING)
    count = int(length)
    if not 1 <= count <= MAX_MANIFEST_BYTES:
        raise FeedFetchError(FetchCode.BODY_LIMIT)
    return await reader.readexactly(count)


async def probe_latest_manifest(public_address: str) -> LatestManifest:
    """Explicit one-shot request to reviewed numeric IP; no proxy, redirects or retries.

    TLS still verifies the exact GDELT hostname against the system trust bundle.
    This diagnostic does not read any secrets, admit a source or write observations.
    """
    addr = _public_ip(public_address)
    target: tuple[str, int] | tuple[str, int, int, int]
    if isinstance(addr, IPv6Address):
        family, target = socket.AF_INET6, (str(addr), 443, 0, 0)
    else:
        family, target = socket.AF_INET, (str(addr), 443)
    writer: asyncio.StreamWriter | None = None
    raw: socket.socket | None = None
    try:
        ctx = _tls_context()
        async with asyncio.timeout(_TIMEOUT_SECONDS):
            raw = socket.socket(family, socket.SOCK_STREAM, socket.IPPROTO_TCP)
            raw.setblocking(False)
            await asyncio.get_running_loop().sock_connect(raw, target)
            peer = raw.getpeername()
            if peer[0] != str(addr) or peer[1] != 443:
                raise FeedFetchError(FetchCode.UNEXPECTED_PEER)
            reader, writer = await asyncio.open_connection(
                sock=raw, ssl=ctx, server_hostname=HOST, limit=16 * 1024, ssl_shutdown_timeout=1.0
            )
            raw = None  # writer owns the socket
            writer.write(_REQUEST)
            await writer.drain()
            payload = await _read_manifest(reader)
            return parse_latest_manifest(payload, received_at=datetime.now(UTC))
    except TimeoutError:
        raise FeedFetchError(FetchCode.TIMEOUT) from None
    except ssl.SSLError:
        raise FeedFetchError(FetchCode.TLS_FAILED) from None
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        raise FeedFetchError(FetchCode.INVALID_FRAMING) from None
    except OSError:
        raise FeedFetchError(FetchCode.NETWORK_FAILED) from None
    finally:
        if writer is not None:
            writer.transport.abort()
        if raw is not None:
            raw.close()
