"""Direct provider requests must behave exactly like a plain httpx client.

Every scenario runs over real loopback sockets, once with ``httpx.Client`` and
once with the provider transport, and both must have the same outcome.
"""

from __future__ import annotations

import gzip
import hashlib
import socket
import ssl
import struct
import sys
import threading
import time
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from backend.core import provider_transport

HOST = "provider.example"
MIB = 1024 * 1024
OK = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nX-Test: a\r\nX-Test: b\r\n\r\nok"


def reply(body, *headers, status="200 OK"):
    lines = [f"HTTP/1.1 {status}", f"Content-Length: {len(body)}", *headers, "", ""]
    return "\r\n".join(lines).encode() + body


def chunk(data):
    return b"%x\r\n%s\r\n" % (len(data), data)


CHUNKED = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n"


class Server:
    """Answers each path from ``routes``: bytes, or a function of the connection."""

    def __init__(self, tls=None):
        self.tls = tls
        self.routes = {"/": OK}
        self.requests = []
        self.server_names = []
        self.connections = 0
        self.last = None
        self.release = threading.Event()
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        if tls:
            tls.sni_callback = lambda _sock, name, _context: self.server_names.append(name)
        self.threads = []
        self.acceptor = threading.Thread(target=self.accept, daemon=True)
        self.acceptor.start()

    def accept(self):
        while True:
            sock, address = self.listener.accept()
            if address == self.last:
                sock.close()
                return
            self.connections += 1
            thread = threading.Thread(target=self.serve, args=(sock,), daemon=True)
            thread.start()
            self.threads.append(thread)

    def serve(self, sock):
        with sock, suppress(OSError):
            if self.tls:
                sock = self.tls.wrap_socket(sock, server_side=True)
            with sock, sock.makefile("rb") as reader:
                while line := reader.readline():
                    head = [line]
                    while head[-1] not in (b"\r\n", b""):
                        head.append(reader.readline())
                    route = self.routes[line.split()[1].decode()]
                    if route is stall:
                        self.release.wait(30)
                        return
                    length = [h for h in head if h.lower().startswith(b"content-length:")]
                    body = reader.read(int(length[0].split(b":")[1])) if length else b""
                    self.requests.append((b"".join(head), hashlib.sha256(body).hexdigest()))
                    if isinstance(route, bytes):
                        sock.sendall(route)
                    else:
                        route(sock)
                        return

    def close(self):
        """Stop after every connection that the client made has been counted."""
        with socket.socket() as last:
            last.bind(("127.0.0.1", 0))
            self.last = last.getsockname()
            last.connect(self.listener.getsockname())
            self.acceptor.join(30)
        self.release.set()
        for thread in self.threads:
            thread.join(30)
        self.listener.close()


def stall(_sock):
    """Never reads the request's body and never answers."""


@pytest.fixture(autouse=True)
def no_proxy(monkeypatch):
    monkeypatch.setattr(provider_transport, "getproxies", dict)
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)


def refused_port():
    with socket.create_server(("127.0.0.1", 0)) as server:
        return server.getsockname()[1]


def outcome(action):
    try:
        return action()
    except Exception as exc:
        return type(exc), str(exc)


@pytest.fixture(params=["one address", "several addresses"])
def compare(request, monkeypatch):
    """Run a scenario with both clients and return the outcome that they share."""
    lookup = socket.getaddrinfo

    def run(scenario, routes=None, tls=None, context=None, ports=None, **client_options):
        context = context or httpx.create_ssl_context()
        results = []
        for staggered in (False, True):
            server = Server(tls)
            server.routes.update(routes or {})
            lookups = []
            addresses = ports or [server.port]
            if request.param == "several addresses" and not ports:
                addresses = [server.port, refused_port()]

            def resolve(host, port, *args, lookups=lookups, addresses=addresses, **kwargs):
                if host in ("127.0.0.1", "::1"):
                    port = addresses[0] if port in (80, 443, 8443) else port
                    return lookup(host, port, *args, **kwargs)
                lookups.append((host, port))
                if host.endswith("unknown.example"):
                    raise socket.gaierror(-2, "Name or service not known")
                host.encode("idna")  # as the real lookup does
                return [
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))
                    for port in addresses
                ]

            monkeypatch.setattr(socket, "getaddrinfo", resolve)
            args = {"verify": context}
            if staggered:
                args = provider_transport.direct_client_args(context)
                assert args["mounts"]
            client = httpx.Client(timeout=30.0, **args, **client_options)
            transport = client._transport_for_url(httpx.URL(f"http://{HOST}/"))
            state = SimpleNamespace(client=client, server=server, pool=transport._pool)
            try:
                result = outcome(lambda state=state: scenario(state))
            finally:
                client.close()
                server.close()
                monkeypatch.setattr(socket, "getaddrinfo", lookup)
            results.append(
                (result, server.connections, server.requests, server.server_names, lookups)
            )
        stock, ours = results
        assert ours == stock
        return SimpleNamespace(
            **dict(
                zip(("result", "connections", "requests", "names", "lookups"), ours, strict=True)
            )
        )

    return run


def summary(response):
    return (
        response.status_code,
        response.reason_phrase,
        response.http_version,
        response.headers.raw,
        response.content,
        [r.status_code for r in response.history],
    )


def get(path="/", scheme="http", host=HOST, **options):
    return lambda state: summary(state.client.get(f"{scheme}://{host}{path}", **options))


@pytest.mark.parametrize(
    ("response", "body"),
    [
        (OK, b"ok"),
        (CHUNKED + b"\r\n" + chunk(b"one ") + chunk(b"two") + chunk(b""), b"one two"),
        (reply(gzip.compress(b"text"), "Content-Encoding: gzip"), b"text"),
        (
            CHUNKED
            + b"Content-Encoding: gzip\r\n\r\n"
            + chunk(gzip.compress(b"text"))
            + chunk(b""),
            b"text",
        ),
        # Brotli needs a package that is not installed, so httpx does not ask for it.
        (reply(b"\x0b\x02\x80text\x03", "Content-Encoding: br"), None),
        (reply(b"not gzip", "Content-Encoding: gzip"), httpx.DecodingError),
        (reply(b"x" * 16 * MIB), b"x" * 16 * MIB),
        (reply(b"no", status="404 Not Found"), b"no"),
        (reply(b"busy", "Retry-After: 1", status="503 Service Unavailable"), b"busy"),
        (b"HTTP/1.1 100 Continue\r\n\r\n" + OK, b"ok"),
        (b"HTTP/1.1 204 No Content\r\n\r\n", b""),
    ],
    ids=[
        "plain",
        "chunked",
        "gzip",
        "chunked gzip",
        "brotli",
        "damaged gzip",
        "large",
        "not found",
        "unavailable",
        "continue",
        "no content",
    ],
)
def test_responses(compare, response, body):
    seen = compare(get(), {"/": response})
    if isinstance(body, bytes):
        assert seen.result[4] == body
    elif body:
        assert seen.result[0] is body


@pytest.mark.parametrize("follow", [False, True])
def test_redirects(compare, follow):
    moved = reply(b"", "Location: /", status="302 Found")
    seen = compare(get("/old"), {"/old": moved}, follow_redirects=follow)
    assert seen.result[0] == (200 if follow else 302)
    assert len(seen.requests) == (2 if follow else 1)


def test_a_large_request_body(compare):
    body = b"y" * 16 * MIB
    seen = compare(
        lambda state: summary(
            state.client.post(f"http://{HOST}/", content=body, headers={"A": "b"})
        )
    )
    assert seen.result[0] == 200
    assert seen.requests[0][1] == hashlib.sha256(body).hexdigest()


def test_chunks_arrive_as_they_are_sent(compare):
    def scenario(state):
        received = threading.Event()

        def send(sock):
            sock.sendall(CHUNKED + b"\r\n" + chunk(b"first"))
            assert received.wait(30)
            sock.sendall(chunk(b"second") + chunk(b""))

        state.server.routes["/"] = send
        parts = []
        with state.client.stream("GET", f"http://{HOST}/") as response:
            for part in response.iter_bytes():
                parts.append(part)
                received.set()
        return parts

    assert compare(scenario).result == [b"first", b"second"]


def test_leaving_a_stream_early_drops_the_connection(compare):
    def scenario(state):
        with state.client.stream("GET", f"http://{HOST}/part") as response:
            first = next(response.iter_raw())
        return first, state.client.get(f"http://{HOST}/").text

    def part(sock):
        sock.sendall(CHUNKED + b"\r\n" + chunk(b"first"))
        with suppress(OSError):
            sock.recv(1)

    seen = compare(scenario, {"/part": part})
    assert seen.result == (b"first", "ok")
    assert seen.connections == 2


@pytest.mark.parametrize("ending", ["reused", "expired", "closed by the server"])
def test_keep_alive(compare, ending):
    closing = reply(b"ok", "Connection: close")

    def scenario(state):
        assert state.pool._keepalive_expiry == 5.0
        if ending == "expired":
            state.pool._keepalive_expiry = 0.01
        texts = []
        for _ in range(3):
            texts.append(state.client.get(f"http://{HOST}/").text)
            if ending == "expired":
                time.sleep(0.1)
        return texts

    seen = compare(scenario, {"/": closing} if ending == "closed by the server" else None)
    assert seen.result == ["ok"] * 3
    assert seen.connections == (1 if ending == "reused" else 3)


def reset(sock):
    sock.sendall(CHUNKED + b"\r\n" + chunk(b"first"))
    linger = struct.pack("hh" if sys.platform == "win32" else "ii", 1, 0)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)


@pytest.mark.parametrize(
    ("route", "url", "error"),
    [
        (lambda _sock: None, "/", httpx.RemoteProtocolError),
        (b"nonsense\r\n\r\n", "/", httpx.RemoteProtocolError),
        (
            lambda sock: sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\nx"),
            "/",
            httpx.RemoteProtocolError,
        ),
        (reset, "/", httpx.ReadError),
    ],
    ids=["no answer", "not HTTP", "truncated", "reset"],
)
def test_broken_connections(compare, route, url, error):
    assert compare(get(url), {"/": route}).result[0] is error


def test_requests_that_cannot_be_sent(compare):
    url = "ftp://provider.example/"
    assert compare(lambda s: s.client.get(url)).result[0] is httpx.UnsupportedProtocol
    header = {"A": "b\nc"}
    assert compare(get(headers=header)).result[0] is httpx.LocalProtocolError


@pytest.mark.parametrize("addresses", [1, 2])
def test_refused_connections(compare, addresses):
    ports = [refused_port() for _ in range(addresses)]
    seen = compare(lambda state: outcome(lambda: get()(state))[0], ports=ports)
    assert seen.result is httpx.ConnectError


@pytest.fixture
def unanswered():
    """Ports whose connects stay without an answer for at least a second."""
    if sys.platform == "win32":
        # Windows repeats a refused connect for about 2 s before it reports it.
        yield [refused_port(), refused_port()]
        return
    if sys.platform == "darwin":
        pytest.skip("macOS accepts connects beyond a full queue, so none stays unanswered")
    # Others drop further connects while the queue of a listening socket is full.
    held = []
    ports = []
    for _ in range(2):
        listener = socket.create_server(("127.0.0.1", 0), backlog=0)
        held.append(listener)
        ports.append(listener.getsockname()[1])
        for _ in range(4):
            sock = socket.socket()
            sock.setblocking(False)
            with suppress(BlockingIOError):
                sock.connect(listener.getsockname())
            held.append(sock)
    time.sleep(0.1)
    yield ports
    for sock in held:
        sock.close()


@pytest.mark.parametrize("addresses", [1, 2])
def test_connect_timeouts(compare, unanswered, addresses):
    timeout = httpx.Timeout(30.0, connect=0.3)
    seen = compare(get(timeout=timeout), ports=unanswered[:addresses])
    assert seen.result == (httpx.ConnectTimeout, "timed out")


def test_a_timeout_in_the_tls_handshake(compare):
    timeout = httpx.Timeout(30.0, connect=0.3)
    with socket.create_server(("127.0.0.1", 0)) as silent:
        ports = [silent.getsockname()[1], refused_port()]
        seen = compare(get(scheme="https", timeout=timeout), ports=ports)
    assert seen.result[0] is httpx.ConnectTimeout


@pytest.mark.parametrize("sent", [b"", CHUNKED + b"\r\n" + chunk(b"first")])
def test_read_timeouts(compare, sent):
    def route(sock):
        sock.sendall(sent)
        sock.recv(1)

    timeout = httpx.Timeout(30.0, read=0.3)
    assert compare(get(timeout=timeout), {"/": route}).result[0] is httpx.ReadTimeout


def test_write_timeouts(compare):
    def scenario(state):
        body = (b"x" * 65536 for _ in range(4096))
        timeout = httpx.Timeout(30.0, write=0.3)
        return state.client.post(f"http://{HOST}/", content=body, timeout=timeout)

    assert compare(scenario, {"/": stall}).result[0] is httpx.WriteTimeout


def test_pool_timeouts(compare):
    def scenario(state):
        assert state.pool._max_connections == 100
        state.pool._max_connections = 1
        with state.client.stream("GET", f"http://{HOST}/"):
            timeout = httpx.Timeout(30.0, pool=0.1)
            return state.client.get(f"http://{HOST}/", timeout=timeout)

    assert compare(scenario).result[0] is httpx.PoolTimeout


@pytest.mark.parametrize("phase", ["connect", "headers", "body"])
def test_closing_the_client_from_another_thread(compare, request, phase):
    """This is how the Advisor stops a question."""

    def scenario(state):
        reached = threading.Event()

        def route(sock):
            if phase == "body":
                sock.sendall(CHUNKED + b"\r\n" + chunk(b"first"))
            else:
                reached.set()
            state.server.release.wait(30)

        state.server.routes["/"] = route
        if phase == "connect":
            reached.set()

        def close():
            assert reached.wait(30)
            time.sleep(0.2)
            state.client.close()

        closer = threading.Thread(target=close)
        closer.start()
        try:
            timeout = httpx.Timeout(30.0, connect=1.0, read=1.0)
            with state.client.stream("GET", f"http://{HOST}/", timeout=timeout) as response:
                for _ in response.iter_raw():
                    reached.set()
        except Exception as exc:
            return type(exc)
        finally:
            closer.join()

    ports = request.getfixturevalue("unanswered") if phase == "connect" else None
    seen = compare(scenario, ports=ports)
    assert issubclass(seen.result, httpx.TransportError)


@pytest.fixture(scope="module")
def certificate(tmp_path_factory):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "provider test")])
    now = datetime.now(timezone.utc)
    signed = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName(HOST), x509.DNSName("xn--bcher-kva.example")]
            ),
            False,
        )
        .sign(key, hashes.SHA256())
    )
    path = tmp_path_factory.mktemp("tls") / "server.pem"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        + signed.public_bytes(serialization.Encoding.PEM)
    )
    return path


@pytest.fixture
def tls(certificate):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate)
    return context


@pytest.mark.parametrize(
    ("host", "name"), [(HOST, HOST), ("bücher.example", "xn--bcher-kva.example")]
)
def test_tls_sends_and_verifies_the_host_name(compare, tls, certificate, host, name):
    trusted = ssl.create_default_context(cafile=certificate)
    seen = compare(get(scheme="https", host=host), tls=tls, context=trusted)
    assert seen.result[0] == 200
    assert seen.names == [name]
    assert seen.lookups == [(name, 443)]


@pytest.mark.parametrize(
    ("host", "trust", "reason"),
    [
        (HOST, False, "self-signed certificate"),
        ("other.example", True, "Hostname mismatch"),
        ("127.0.0.1", True, "IP address mismatch"),
    ],
)
def test_tls_rejects_a_wrong_certificate(compare, tls, certificate, host, trust, reason):
    context = ssl.create_default_context(cafile=certificate) if trust else None
    seen = compare(get(scheme="https", host=host), tls=tls, context=context)
    error, message = seen.result
    assert error is httpx.ConnectError
    assert "CERTIFICATE_VERIFY_FAILED" in message and reason in message
    assert seen.requests == []


@pytest.mark.parametrize(
    ("host", "lookup"),
    [
        (HOST, (HOST, 80)),
        (f"{HOST}:8443", (HOST, 8443)),
        ("BÜCHER.example", ("xn--bcher-kva.example", 80)),
        ("127.0.0.1", None),
        ("unknown.example", ("unknown.example", 80)),
        (f"{'a' * 64}.example", (f"{'a' * 64}.example", 80)),
        ("a..example", ("a..example", 80)),
    ],
)
def test_host_names(compare, host, lookup):
    seen = compare(get(host=host))
    assert seen.lookups == ([lookup] if lookup else [])
    if host == "unknown.example":
        assert seen.result == (httpx.ConnectError, "[Errno -2] Name or service not known")
    elif lookup and ("a" * 64 in host or ".." in host):
        assert issubclass(seen.result[0], UnicodeError)
    else:
        assert seen.result[0] == 200


def test_ipv6_literals(compare):
    try:
        listener = socket.create_server(("::1", 0), family=socket.AF_INET6)
    except OSError:
        pytest.skip("IPv6 is not available")

    def scenario(state):
        def accept():
            sock, _ = listener.accept()
            with sock:
                hosts.append(sock.recv(65536).split(b"\r\n")[1])
                sock.sendall(OK)

        hosts = []
        server = threading.Thread(target=accept, daemon=True)
        server.start()
        result = get(host=f"[::1]:{listener.getsockname()[1]}")(state)
        server.join(30)
        return result, hosts

    with listener:
        port = listener.getsockname()[1]
        response, hosts = compare(scenario).result
    assert response[0] == 200
    assert hosts == [f"Host: [::1]:{port}".encode()]
