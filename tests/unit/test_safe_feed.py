"""Defensive wire-contract fixtures only: no sockets to any provider."""

import asyncio
import socket
import ssl
from dataclasses import replace
from datetime import UTC
from time import monotonic
from typing import cast

import pytest

from deepnull.news import safe_fetch
from deepnull.news.feed import MAX_FEED_BYTES, FeedFormat, FeedSource
from deepnull.news.safe_fetch import FeedFetchError, PinnedFeed, fetch_feed

_PIN = PinnedFeed(
    source=FeedSource(
        source_id="synthetic-local-contract",
        publisher_group="synthetic-publisher",
        format=FeedFormat.RSS,
        article_hosts=frozenset({"news.example"}),
        approved=True,
    ),
    public_address="93.184.215.14",  # input shape only; tests use injected fake connection
    hostname="news.example",
    path="/news/current.xml",
    registry_sha256="1" * 64,
    allow_network=True,
)
_BODY = b'<rss version="2.0"><channel/></rss>'
_XML = b"Content-Type: application/rss+xml; charset=utf-8\r\n"


class _FakeWriter:
    def __init__(self) -> None:
        self.sent: list[bytes] = []
        self.closed = False
        self.transport = self

    def write(self, data: bytes) -> None:
        self.sent.append(data)

    async def drain(self) -> None:
        return None

    def abort(self) -> None:
        self.closed = True


def _reader(data: bytes, *, eof: bool = True) -> asyncio.StreamReader:
    result = asyncio.StreamReader(limit=safe_fetch._MAX_HEADERS)
    result.feed_data(data)
    if eof:
        result.feed_eof()
    return result


def _response(headers: bytes, body: bytes = _BODY, *, status: bytes = b"200 OK") -> bytes:
    return b"HTTP/1.1 " + status + b"\r\n" + headers + b"\r\n" + body


def _install_fake(
    monkeypatch: pytest.MonkeyPatch, data: bytes, *, eof: bool = True
) -> list[_FakeWriter]:
    writes: list[_FakeWriter] = []

    async def connect(
        endpoint: PinnedFeed, deadline: float
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        assert endpoint.hostname == _PIN.hostname
        assert deadline > monotonic()
        writer = _FakeWriter()
        writes.append(writer)
        return _reader(data, eof=eof), cast(asyncio.StreamWriter, writer)

    monkeypatch.setattr(safe_fetch, "_open_pinned", connect)
    return writes


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("hostname", "https://news.example"),
        ("hostname", "NEWS.EXAMPLE"),
        ("hostname", "127.0.0.1"),
        ("path", "https://news.example/"),
        ("path", "//foreign.example/feed"),
        ("path", "/../admin"),
        ("path", "/a/./b"),
        ("path", "/feed?access_key=hidden"),
        ("path", "/feed%20xml"),
        ("path", "/feed\r\n"),
        ("registry_sha256", "unpinned"),
        ("allow_network", "yes"),
    ],
)
def test_only_canonical_exact_registered_endpoint_contracts(field: str, value: object) -> None:
    with pytest.raises(FeedFetchError, match="INVALID_ENDPOINT"):
        replace(_PIN, **{field: value})


@pytest.mark.parametrize(
    "address",
    [
        "invalid",
        "127.0.0.1",
        "10.0.0.1",
        "169.254.169.254",
        "192.0.2.1",
        "100.64.0.12",
        "224.1.1.1",
        "244.1.1.1",
        "0.0.0.0",
        "::1",
        "::",
        "fc00::1",
        "fe80::a",
        "ff02::1",
        "::ffff:7f00:1",
        "::ffff:5db8:d70e",
        "2002:0101:0101::1",
        "64:ff9b::a9fe:a9fe",
    ],
)
def test_nonpublic_multicast_metadata_and_transition_addresses_refused(address: str) -> None:
    with pytest.raises(FeedFetchError, match="INVALID_ENDPOINT"):
        replace(_PIN, public_address=address)


def test_admission_defaults_to_no_network_and_never_uses_fixture_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def do_not_connect(*_args: object) -> None:
        pytest.fail("disabled feed attempted to connect")

    monkeypatch.setattr(safe_fetch, "_open_pinned", do_not_connect)
    for endpoint in (
        replace(_PIN, allow_network=False),
        replace(_PIN, source=replace(_PIN.source, approved=False)),
        replace(_PIN, source=replace(_PIN.source, source_id="Fixture:local")),
        cast(PinnedFeed, "https://news.example/arbitrary"),
    ):
        with pytest.raises(FeedFetchError, match="NOT_ADMITTED"):
            asyncio.run(fetch_feed(endpoint))


def test_fixed_get_credentials_and_proxy_env_are_not_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://example.invalid:8000")
    monkeypatch.setenv("NETRC", "unread local credential file")
    monkeypatch.setenv("SSLKEYLOGFILE", "should not open")
    monkeypatch.setenv("SSL_CERT_FILE", "/should-not-load.pem")
    writes = _install_fake(
        monkeypatch, _response(_XML + f"Content-Length: {len(_BODY)}\r\n".encode())
    )
    result = asyncio.run(fetch_feed(_PIN))
    assert result.received_at.tzinfo is UTC
    assert result.body == _BODY and result.media_type == "application/rss+xml"
    assert (
        result.source_id == _PIN.source.source_id and result.registry_sha256 == _PIN.registry_sha256
    )
    assert "rss version" not in repr(result)
    (writer,) = writes
    assert writer.closed
    assert writer.sent == [
        b"GET /news/current.xml HTTP/1.1\r\n"
        b"Host: news.example\r\n"
        b"Accept: application/rss+xml, application/xml, text/xml\r\n"
        b"Accept-Encoding: identity\r\n"
        b"User-Agent: DeepNull-Feed/1\r\nConnection: close\r\n\r\n"
    ]
    tls = safe_fetch._tls_context()
    assert tls.check_hostname and tls.verify_mode == ssl.CERT_REQUIRED
    assert not tls.hostname_checks_common_name
    assert tls.minimum_version is ssl.TLSVersion.TLSv1_2
    assert tls.keylog_filename is None


@pytest.mark.parametrize("address", [_PIN.public_address, "2600:1f18::2"])
def test_connector_uses_exact_numeric_peer_original_sni_and_verified_tls(
    monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    raw_calls = []
    destination = []

    class Raw:
        def setblocking(self, flag: bool) -> None:
            assert flag is False

        def getpeername(self) -> tuple[str, int]:
            return address, 443

        def close(self) -> None:
            raw_calls.append("closed")

    raw = Raw()

    def make_socket(family: int, kind: int, proto: int) -> Raw:
        assert family in (socket.AF_INET, socket.AF_INET6)
        assert kind == socket.SOCK_STREAM and proto == socket.IPPROTO_TCP
        return raw

    async def open_(
        *, sock: object, ssl: ssl.SSLContext, server_hostname: str, **kwargs: object
    ) -> tuple:
        assert sock is raw and server_hostname == _PIN.hostname
        assert ssl.check_hostname and kwargs["limit"] == safe_fetch._MAX_HEADERS
        return _reader(b""), _FakeWriter()

    async def exercise() -> None:
        loop = asyncio.get_running_loop()

        async def sock_connect(sock: object, target: tuple) -> None:
            assert sock is raw
            destination.append(target)

        def no_dns(*_args: object, **_kwargs: object) -> None:
            pytest.fail("pinned feed attempted DNS resolution")

        with monkeypatch.context() as guarded:
            guarded.setattr(socket, "socket", make_socket)
            guarded.setattr(loop, "sock_connect", sock_connect)
            guarded.setattr(socket, "getaddrinfo", no_dns)
            guarded.setattr(asyncio, "open_connection", open_)
            await safe_fetch._open_pinned(replace(_PIN, public_address=address), monotonic() + 2)

    asyncio.run(exercise())
    assert destination == [(address, 443, 0, 0) if ":" in address else (address, 443)]
    assert raw_calls == []  # ownership transferred to TLS stream


def test_nonmatching_peer_closes_before_tls(monkeypatch: pytest.MonkeyPatch) -> None:
    closed = []

    class WrongPeer:
        def setblocking(self, _: bool) -> None:
            pass

        def getpeername(self) -> tuple[str, int]:
            return "127.0.0.1", 443

        def close(self) -> None:
            closed.append(True)

    async def exercise() -> None:
        loop = asyncio.get_running_loop()

        async def fake_connect(*_args: object) -> None:
            return None

        async def no_handshake(*_args: object, **_kwargs: object) -> None:
            pytest.fail("unexpected TCP peer reached TLS handshake")

        with monkeypatch.context() as guarded:
            guarded.setattr(socket, "socket", lambda *_args: WrongPeer())
            guarded.setattr(loop, "sock_connect", fake_connect)
            guarded.setattr(asyncio, "open_connection", no_handshake)
            with pytest.raises(FeedFetchError, match="UNEXPECTED_PEER"):
                await safe_fetch._open_pinned(_PIN, monotonic() + 2)

    asyncio.run(exercise())
    assert closed == [True]


@pytest.mark.parametrize(
    ("status", "code", "actual"),
    [
        (b"301 Redirect", "REDIRECT_REFUSED", 301),
        (b"304 No cache", "HTTP_ERROR", 304),
        (b"429 Limit", "HTTP_ERROR", 429),
        (b"503 Unavailable", "HTTP_ERROR", 503),
        (b"198 Intermediate", "HTTP_ERROR", 198),
        (b"HTTP/2 wrong", "INVALID_FRAMING", None),
    ],
)
def test_http_errors_and_redirects_do_not_traverse(
    monkeypatch: pytest.MonkeyPatch, status: bytes, code: str, actual: int | None
) -> None:
    writes = _install_fake(
        monkeypatch, _response(b"Location: https://example.invalid/not-opened\r\n", status=status)
    )
    with pytest.raises(FeedFetchError, match=code) as failure:
        asyncio.run(fetch_feed(_PIN))
    assert len(writes) == len(writes[0].sent) == 1
    assert writes[0].closed and failure.value.status == actual
    assert "example.invalid" not in str(failure.value)


@pytest.mark.parametrize(
    ("headers", "body", "code"),
    [
        (b"Content-Type: text/html\r\n", b"<html>not an RSS feed</html>", "INVALID_MEDIA_TYPE"),
        (b"Content-Type: application/atom+xml\r\n", _BODY, "INVALID_MEDIA_TYPE"),
        (b"Content-Type: application/rss+xml; charset=gb2312\r\n", _BODY, "INVALID_MEDIA_TYPE"),
        (_XML + b"Content-Encoding: gzip\r\n", _BODY, "INVALID_MEDIA_TYPE"),
        (_XML + b"Content-Length: 1\r\nContent-Length: 2\r\n", b"x", "INVALID_FRAMING"),
        (_XML + b"Transfer-Encoding: chunked\r\nContent-Length: 3\r\n", b"xx", "INVALID_FRAMING"),
        (_XML + b"Transfer-Encoding: unsupported\r\n", _BODY, "INVALID_FRAMING"),
        (_XML + b" X-Fold: continuing\r\n", _BODY, "INVALID_FRAMING"),
        (_XML + b"X-No: A\x01B\r\n", _BODY, "INVALID_FRAMING"),
        (_XML + b"Content-Length: 524289\r\n", _BODY, "BODY_LIMIT"),
        (_XML + b"Content-Length: -1\r\n", _BODY, "BODY_LIMIT"),
        (_XML + b"Content-Length: 9\r\n", b"short", "INVALID_FRAMING"),
        (_XML + b"Content-Length: 0\r\n", b"", "INVALID_FRAMING"),
        (_XML, b"x" * (MAX_FEED_BYTES + 1), "BODY_LIMIT"),
        (_XML + b"X-Oversized: " + b"a" * 17000 + b"\r\n", _BODY, "INVALID_FRAMING"),
        (
            _XML + b"Transfer-Encoding: chunked\r\n",
            b"1;unused=extension\r\nx\r\n",
            "INVALID_FRAMING",
        ),
        (_XML + b"Transfer-Encoding: chunked\r\n", b"1\r\nx??", "INVALID_FRAMING"),
        (_XML + b"Transfer-Encoding: chunked\r\n", b"0\r\nignored\r\n", "INVALID_FRAMING"),
        (_XML + b"Transfer-Encoding: chunked\r\n", b"80001\r\n", "BODY_LIMIT"),
        (_XML + b"Transfer-Encoding: chunked\r\n", b"1\r\na\r\n" * 1025, "BODY_LIMIT"),
    ],
)
def test_bounded_headers_media_content_and_wire_framing(
    monkeypatch: pytest.MonkeyPatch, headers: bytes, body: bytes, code: str
) -> None:
    writes = _install_fake(monkeypatch, _response(headers, body))
    with pytest.raises(FeedFetchError, match=code):
        asyncio.run(fetch_feed(_PIN))
    assert writes[0].closed


def test_bounded_chunked_close_delimited_and_atom_media_do_not_leak_cookies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    headers = _XML + b"Transfer-Encoding: chunked\r\nSet-Cookie: fixture=not-retained\r\n"
    wire = b"%x\r\n" % len(_BODY) + _BODY + b"\r\n0\r\n\r\n"
    writes = _install_fake(monkeypatch, _response(headers, wire))
    result = asyncio.run(fetch_feed(_PIN))
    assert result.body == _BODY
    assert "cookie" not in repr(result).lower() and b"Cookie" not in writes[0].sent[0]
    atom_pin = replace(_PIN, source=replace(_PIN.source, format=FeedFormat.ATOM))
    _install_fake(monkeypatch, _response(b"Content-Type: application/atom+xml\r\n"))
    assert asyncio.run(fetch_feed(atom_pin)).media_type == "application/atom+xml"


@pytest.mark.parametrize("read_point", ["CONNECT", "HEADERS", "BODY"])
def test_deadline_covers_connection_stalled_headers_and_stalled_body(
    monkeypatch: pytest.MonkeyPatch, read_point: str
) -> None:
    monkeypatch.setattr(safe_fetch, "_TIMEOUT_SECONDS", 0.02)
    if read_point == "CONNECT":

        async def delayed(*_args: object) -> None:
            await asyncio.sleep(10)

        monkeypatch.setattr(safe_fetch, "_open_pinned", delayed)
    else:
        body = b"HTTP/1.1 200 OK\r\n" if read_point == "HEADERS" else _response(_XML, b"x")
        writes = _install_fake(monkeypatch, body, eof=False)
    with pytest.raises(FeedFetchError, match="TIMEOUT"):
        asyncio.run(fetch_feed(_PIN))
    if read_point != "CONNECT":
        assert writes[0].closed


def test_concurrency_is_nonblocking_bounded_and_recovers_after_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def exercise() -> None:
        started, allow = asyncio.Event(), asyncio.Event()
        n = 0

        async def connect(_endpoint: PinnedFeed, _deadline: float) -> tuple:
            nonlocal n
            n += 1
            if n == 2:
                started.set()
            await allow.wait()
            return _reader(_response(_XML)), _FakeWriter()

        monkeypatch.setattr(safe_fetch, "_open_pinned", connect)
        first = asyncio.create_task(fetch_feed(_PIN))
        second = asyncio.create_task(fetch_feed(_PIN))
        await asyncio.wait_for(started.wait(), 1)
        with pytest.raises(FeedFetchError, match="BUSY"):
            await fetch_feed(_PIN)
        assert n == 2
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        allow.set()
        await second
        assert (await fetch_feed(_PIN)).body == _BODY

    asyncio.run(exercise())
