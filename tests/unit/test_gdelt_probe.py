import asyncio
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest

from deepnull.news import gdelt_probe as probe
from deepnull.news.safe_fetch import FeedFetchError, FetchCode

_BATCH = b"20251004121500"
_URL = b"http://data.gdeltproject.org/gdeltv2/"
_AT = datetime(2025, 10, 4, 12, 22, 3, tzinfo=UTC)
_DIGEST = b"1" * 32
_SUFFIXES = (b"export.CSV.zip", b"mentions.CSV.zip", b"gkg.csv.zip")
_ROWS = tuple(b"123 " + _DIGEST + b" " + _URL + _BATCH + b"." + suffix for suffix in _SUFFIXES)
_PAYLOAD = b"\n".join(_ROWS) + b"\n"


def _reader(payload: bytes) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    reader.feed_data(payload)
    reader.feed_eof()
    return reader


def test_manifest_produces_only_fixed_metadata_and_body_commitment() -> None:
    raw = b"\r\n".join(reversed(_ROWS)) + b"\r\n"
    result = probe.parse_latest_manifest(raw, received_at=_AT)
    evidence = result.evidence()
    assert [a.kind for a in result.archives] == ["events", "mentions", "gkg"]
    assert evidence["batch_at"] == "2025-10-04T12:15:00+00:00"
    assert evidence["received_at"] == _AT.isoformat()
    assert evidence["batch_age_seconds"] == 423
    assert evidence["payload_sha256"] == sha256(raw).hexdigest()
    assert evidence["payload_bytes"] == len(raw)
    assert evidence["archives_fetched"] is False
    assert evidence["archive_hashes_verified"] is False
    assert evidence["historical_availability_verified"] is False
    assert evidence["admitted"] is False
    assert ".zip" not in repr(evidence)


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        (b"", "MANIFEST_SIZE_LIMIT"),
        (b" " * (probe.MAX_MANIFEST_BYTES + 1), "MANIFEST_SIZE_LIMIT"),
        (_PAYLOAD + b"\n", "INVALID_MANIFEST"),
        (_PAYLOAD.replace(b"http://", b"http://attacker@"), "INVALID_MANIFEST"),
        (_PAYLOAD.replace(b".zip", b".zip?extra"), "INVALID_MANIFEST"),
        (_PAYLOAD.replace(_DIGEST, b"z" * 32), "INVALID_MANIFEST"),
        (_PAYLOAD.replace(b"123 ", b"0 "), "INVALID_MANIFEST"),
        (_PAYLOAD.replace(_BATCH, b"20251304121500"), "INVALID_BATCH_TIME"),
        (_PAYLOAD.replace(_BATCH, b"20251004121400"), "INVALID_BATCH_TIME"),
        (_PAYLOAD.replace(_BATCH, b"20251004123000"), "INVALID_BATCH_TIME"),
        (_PAYLOAD.replace(_BATCH, b"20141004121500"), "INVALID_BATCH_TIME"),
        (
            b"\n".join([_ROWS[0], _ROWS[1], _ROWS[2].replace(_BATCH, b"20251004120000")]),
            "MIXED_BATCH",
        ),
        (b"\n".join([_ROWS[0], _ROWS[1], _ROWS[0]]), "DUPLICATE_ARCHIVE"),
    ],
)
def test_manifest_rejects_bad_metadata(payload: bytes, code: str) -> None:
    with pytest.raises(probe.ManifestError, match=f"^{code}$"):
        probe.parse_latest_manifest(payload, received_at=_AT)


def test_manifest_rejects_naive_receipt() -> None:
    with pytest.raises(probe.ManifestError, match="INVALID_RECEIPT_TIME"):
        probe.parse_latest_manifest(_PAYLOAD, received_at=_AT.replace(tzinfo=None))


def test_manifest_does_not_infer_freshness_or_coverage_from_a_valid_older_batch() -> None:
    result = probe.parse_latest_manifest(_PAYLOAD, received_at=_AT + timedelta(days=1))
    assert result.evidence()["batch_age_seconds"] == 86_823
    assert result.evidence()["admitted"] is False


def test_response_reader_accepts_only_bounded_plain_text() -> None:
    async def run() -> bytes:
        headers = (
            b"HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: "
            + str(len(_PAYLOAD)).encode()
            + b"\r\n\r\n"
        )
        return await probe._read_manifest(_reader(headers + _PAYLOAD))

    assert asyncio.run(run()) == _PAYLOAD


@pytest.mark.parametrize(
    ("headers", "code"),
    [
        (b"302 Found\r\nLocation: https://example.com", FetchCode.REDIRECT_REFUSED),
        (b"429 Too Many Requests\r\nRetry-After: 30", FetchCode.HTTP_ERROR),
        (b"200 OK\r\nContent-Length: 1", FetchCode.INVALID_MEDIA_TYPE),
        (
            b"200 OK\r\nContent-Type: text/plain\r\nContent-Encoding: gzip\r\nContent-Length: 1",
            FetchCode.INVALID_MEDIA_TYPE,
        ),
        (
            b"200 OK\r\nContent-Type: text/plain\r\nTransfer-Encoding: chunked",
            FetchCode.INVALID_FRAMING,
        ),
        (b"200 OK\r\nContent-Type: text/plain\r\nContent-Length: 9999", FetchCode.BODY_LIMIT),
    ],
)
def test_response_reader_fails_closed(headers: bytes, code: FetchCode) -> None:
    async def run() -> None:
        await probe._read_manifest(_reader(b"HTTP/1.1 " + headers + b"\r\n\r\nX"))

    with pytest.raises(FeedFetchError) as error:
        asyncio.run(run())
    assert error.value.code is code


@pytest.mark.parametrize("address", ["localhost", "127.0.0.1", "::ffff:8.8.8.8", "192.168.1.1"])
def test_probe_disallows_nonpublic_or_unpinned_addresses(address: str) -> None:
    with pytest.raises(FeedFetchError) as error:
        asyncio.run(probe.probe_latest_manifest(address))
    assert error.value.code is FetchCode.INVALID_ENDPOINT


def test_one_shot_transport_uses_fixed_tls_host_and_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[object] = []

    class Raw:
        def setblocking(self, flag: bool) -> None:
            seen.append(flag)

        def getpeername(self) -> tuple[str, int]:
            return ("8.8.8.8", 443)

        def close(self) -> None:
            seen.append("raw closed")

    class Transport:
        def abort(self) -> None:
            seen.append("transport aborted")

    class Writer:
        transport = Transport()

        def write(self, data: bytes) -> None:
            seen.append(data)

        async def drain(self) -> None:
            seen.append("drained")

    class Loop:
        async def sock_connect(self, raw: Raw, target: tuple[str, int]) -> None:
            assert raw is sock
            seen.append(target)

    sock = Raw()
    context = object()
    writer = Writer()
    loop = Loop()

    async def open_fixed(**kwargs: object) -> tuple[asyncio.StreamReader, Writer]:
        assert kwargs["server_hostname"] == "data.gdeltproject.org"
        assert kwargs["ssl"] is context
        assert kwargs["sock"] is sock
        response = (
            b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: "
            + str(len(_PAYLOAD)).encode()
            + b"\r\n\r\n"
            + _PAYLOAD
        )
        return _reader(response), writer

    async def run() -> probe.LatestManifest:
        with monkeypatch.context() as mp:
            mp.setattr(probe.socket, "socket", lambda *_args: sock)
            mp.setattr(probe.asyncio, "get_running_loop", lambda: loop)
            mp.setattr(probe.asyncio, "open_connection", open_fixed)
            mp.setattr(probe, "_tls_context", lambda: context)
            # asyncio.timeout needs the real loop object, not the tiny dial stub.
            mp.setattr(probe.asyncio, "timeout", lambda _seconds: _NoopDeadline())
            return await probe.probe_latest_manifest("8.8.8.8")

    class _NoopDeadline:
        async def __aenter__(self) -> None:
            pass

        async def __aexit__(self, *_args: object) -> None:
            pass

    result = asyncio.run(run())
    assert result.payload_sha256 == sha256(_PAYLOAD).hexdigest()
    assert seen == [
        False,
        ("8.8.8.8", 443),
        (
            b"GET /gdeltv2/lastupdate.txt HTTP/1.1\r\nHost: data.gdeltproject.org\r\n"
            b"Accept: text/plain\r\nAccept-Encoding: identity\r\n"
            b"User-Agent: DeepNull-GDELT-Diagnostic/1\r\nConnection: close\r\n\r\n"
        ),
        "drained",
        "transport aborted",
    ]
