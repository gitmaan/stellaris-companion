"""Connecting to providers whose first address does not answer."""

from __future__ import annotations

import select
import socket
import ssl
import statistics
import sys
import threading
import time
from contextlib import closing, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpcore
import httpx
import pytest

from backend.core import advisor_providers, provider_transport
from backend.core.advisor_providers import (
    AdvisorProviderConfig,
    AdvisorProviderError,
    GeminiAdvisorGenerator,
    LazyGeminiClient,
    OpenAICompatibleAdvisorGenerator,
    _compatible_client,
    stream_from_generator,
)

HOST = "provider.example"
V6, V6_OTHER, V4 = "2001:db8::1", "2001:db8::2", "192.0.2.1"
REPLY = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
PROXY_VARIABLES = ("http_proxy", "https_proxy", "all_proxy", "no_proxy")


class FakeStream(httpcore.NetworkStream):
    def __init__(self, *chunks: bytes | Exception):
        self.chunks = list(chunks)

    def read(self, max_bytes, timeout=None):
        chunk = self.chunks.pop(0) if self.chunks else b""
        if isinstance(chunk, Exception):
            raise chunk
        return chunk

    def write(self, buffer, timeout=None):
        pass

    def close(self):
        pass


def tcp_pair(buffer_bytes=None):
    with socket.create_server(("127.0.0.1", 0)) as server:
        sock = socket.socket()
        if buffer_bytes is not None:
            # A fixed size also stops the system from growing the buffer later.
            server.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, buffer_bytes)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, buffer_bytes)
        sock.connect(server.getsockname())
        return sock, server.accept()[0]


def silent_socket():
    """A socket that looks like an unanswered connect until its peer is drained."""
    sock, peer = tcp_pair(buffer_bytes=65536)
    sock.setblocking(False)
    while select.select([], [sock], [], 0.05)[1]:
        with suppress(BlockingIOError):
            sock.send(bytes(65536))
    return sock, peer


def drain(peer):
    peer.setblocking(False)
    while select.select([peer], [], [], 0.05)[0]:
        peer.recv(1 << 20)


class Network:
    """Replaces the resolver and the connects; ``routes`` maps address to outcome.

    The outcome of a host's only address is a stream, as from httpcore's own
    connect. Otherwise it is a socket. An exception fails the connect.
    """

    def __init__(self, monkeypatch):
        self.addresses: list[str] | Exception = []
        self.routes = {}
        self.connects = []
        self.lookups = []
        monkeypatch.setattr(socket, "getaddrinfo", self.resolve)
        monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", self.connect)
        monkeypatch.setattr(provider_transport, "_start_connect", self.start_connect)

    def resolve(self, host, port, *_args, **_kwargs):
        self.lookups.append(host)
        if isinstance(self.addresses, Exception):
            raise self.addresses
        return [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, port, 0, 0))
            if ":" in address
            else (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))
            for address in self.addresses
        ]

    def connect(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.connects.append((host, timeout))
        return self.outcome(host)

    def start_connect(self, address):
        self.connects.append((address[1][0], None))
        return self.outcome(address[1][0])

    def outcome(self, host):
        outcome = self.routes[host]
        if callable(outcome):
            outcome = outcome()
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture
def network(monkeypatch):
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setattr(provider_transport, "getproxies", dict)
    return Network(monkeypatch)


@pytest.fixture
def pair():
    """A connected socket and its peer."""
    sock, peer = tcp_pair()
    with sock, peer:
        yield sock, peer


@pytest.fixture
def silent():
    sock, peer = silent_socket()
    with sock, peer:
        yield sock, peer


def connect(timeout=10.0):
    return provider_transport.StaggeredBackend().connect_tcp(HOST, 443, timeout=timeout)


def connected_socket(stream):
    return stream.get_extra_info("socket")


def test_an_unanswered_address_does_not_block_the_next_one(network, monkeypatch, silent, pair):
    monkeypatch.setattr(provider_transport, "CONNECT_STAGGER_SECONDS", 0.01)
    network.addresses = [V6, V4]
    network.routes = {V6: silent[0], V4: pair[0]}

    stream = connect(timeout=30.0)
    assert connected_socket(stream) is pair[0]
    assert pair[0].gettimeout() == 30.0
    assert [address for address, _ in network.connects] == [V6, V4]
    # The attempt that lost is closed before the connect returns.
    assert silent[0].fileno() == -1


def test_a_slow_address_is_not_cut_short(network, monkeypatch, silent):
    monkeypatch.setattr(provider_transport, "CONNECT_STAGGER_SECONDS", 0.01)

    def refused():
        drain(silent[1])
        return ConnectionRefusedError("refused")

    network.addresses = [V6, V4]
    network.routes = {V6: silent[0], V4: refused}
    assert connected_socket(connect()) is silent[0]


def test_a_refused_address_moves_on_without_waiting(network, monkeypatch, pair):
    monkeypatch.setattr(provider_transport, "CONNECT_STAGGER_SECONDS", threading.TIMEOUT_MAX)
    network.addresses = [V6, V6_OTHER, V4]
    network.routes = {V6: ConnectionRefusedError("refused"), V4: pair[0]}
    assert connected_socket(connect()) is pair[0]
    # Families alternate, so one broken family costs a single step.
    assert [address for address, _ in network.connects] == [V6, V4]


@pytest.mark.parametrize(
    ("last", "error"),
    [(TimeoutError("late"), httpcore.ConnectTimeout), (OSError("no"), httpcore.ConnectError)],
)
def test_when_all_fail_the_last_resolved_address_is_reported(network, last, error):
    network.addresses = [V6, V6_OTHER, V4, "192.0.2.2"]
    network.routes = {address: OSError("other") for address in network.addresses}
    network.routes[network.addresses[-1]] = last
    with pytest.raises(error, match=str(last)):
        connect()
    assert len(network.connects) == 4


def test_every_address_gets_its_own_timeout(network, monkeypatch, silent):
    monkeypatch.setattr(provider_transport, "CONNECT_STAGGER_SECONDS", 0.2)
    other, other_peer = silent_socket()
    started = []

    def last():
        started.append(time.monotonic())
        return other

    network.addresses = [V6, V4]
    network.routes = {V6: silent[0], V4: last}
    with other_peer, pytest.raises(httpcore.ConnectTimeout, match="timed out"):
        connect(timeout=0.5)
    # Some clocks wake a little early.
    assert time.monotonic() - started[0] > 0.45
    assert silent[0].fileno() == other.fileno() == -1


def test_repeated_questions_leave_no_attempts_behind(network, monkeypatch):
    monkeypatch.setattr(provider_transport, "CONNECT_STAGGER_SECONDS", 0)
    unanswered, peers = [], []

    def hang():
        sock, peer = silent_socket()
        unanswered.append(sock)
        peers.append(peer)
        return sock

    def answer():
        sock, peer = tcp_pair()
        peers.append(peer)
        peer.sendall(REPLY)
        return sock

    network.addresses = [V6, V6_OTHER, V4]
    network.routes = {V6: hang, V6_OTHER: hang, V4: answer}
    threads = threading.active_count()
    for _ in range(10):
        with _compatible_client(180.0) as client:
            assert client.get(f"http://{HOST}/").text == "ok"
        assert threading.active_count() == threads
        assert all(sock.fileno() == -1 for sock in unanswered)
    assert len(unanswered) >= 10
    for peer in peers:
        peer.close()


@pytest.mark.parametrize("address", [V4, V6])
def test_a_single_address_connects_as_httpcore_does_after_one_lookup(network, monkeypatch, address):
    monkeypatch.setattr(provider_transport, "_connect_first", None)
    network.addresses = [address, address]
    network.routes = {address: FakeStream()}
    assert connect() is network.routes[address]
    assert network.connects == [(address, 10.0)]
    assert network.lookups == [HOST]


@pytest.fixture
def direct(monkeypatch):
    """Real sockets and lookups, without a proxy."""
    monkeypatch.setattr(provider_transport, "getproxies", dict)
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)


def loopback_server(host="127.0.0.1", port=0):
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    try:
        server = socket.socket(family, socket.SOCK_STREAM)
    except OSError:
        pytest.skip("IPv6 is not available")
    try:
        if family == socket.AF_INET6:
            server.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        server.bind((host, port))
    except OSError:
        server.close()
        pytest.skip(f"{host} is not available")
    server.listen(16)
    return server


@pytest.mark.parametrize("host", ["127.0.0.1", "::1"])
def test_a_server_at_an_address_literal_connects_as_httpcore_does(direct, monkeypatch, host):
    monkeypatch.setattr(provider_transport, "_connect_first", None)
    with loopback_server(host) as server:
        port = server.getsockname()[1]
        stream = provider_transport.StaggeredBackend().connect_tcp(host, port, timeout=10.0)
        assert stream.get_extra_info("server_addr")[:2] == (host, port)
        stream.close()


def test_a_healthy_localhost_server_gets_one_connection(direct, monkeypatch):
    attempts = []
    start_connect = provider_transport._start_connect
    monkeypatch.setattr(
        provider_transport,
        "_start_connect",
        lambda address: attempts.append(address) or start_connect(address),
    )
    with loopback_server() as first, loopback_server() as second:
        infos = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", server.getsockname())
            for server in (first, second)
        ]
        monkeypatch.setattr(socket, "getaddrinfo", lambda *_args: infos)
        counts = []
        for _ in range(9):
            attempts.clear()
            provider_transport.StaggeredBackend().connect_tcp("localhost", 1, 10.0).close()
            counts.append(len(attempts))
    # The median, because a stalled test machine can exceed the real 250 ms.
    assert statistics.median(counts) == 1


def test_localhost_reaches_a_server_that_listens_on_ipv4_only(direct):
    with loopback_server() as server:
        port = server.getsockname()[1]
        started = time.monotonic()
        stream = provider_transport.StaggeredBackend().connect_tcp("localhost", port, 10.0)
        elapsed = time.monotonic() - started
        assert stream.get_extra_info("server_addr") == ("127.0.0.1", port)
        stream.close()
    if sys.platform == "win32":
        # Windows takes about 2 s to report the refusal at ::1.
        assert elapsed < 1.5


def test_the_transport_is_httpx_own_apart_from_the_backend(direct):
    """In particular the pool limits, which must follow httpx's defaults."""
    context = httpx.create_ssl_context()
    ours = provider_transport.direct_client_args(context)["mounts"]["all://"]
    with ours, httpx.Client(verify=context) as client:
        stock = client._transport
        assert type(ours) is type(stock) is httpx.HTTPTransport
        assert type(ours._pool) is type(stock._pool)
        settings, expected = vars(ours._pool).copy(), vars(stock._pool).copy()
        assert type(settings.pop("_network_backend")) is provider_transport.StaggeredBackend
        assert type(expected.pop("_network_backend")) is httpcore.SyncBackend
        for state in (settings, expected):
            state.pop("_optional_thread_lock")
        assert settings == expected
        assert settings["_ssl_context"] is context


@pytest.mark.parametrize("missing", ["pool", "backend", "stream"])
def test_an_unexpected_httpx_connects_as_before(direct, monkeypatch, missing):
    if missing == "stream":
        monkeypatch.setitem(sys.modules, "httpcore._backends.sync", None)
    else:

        class Transport(httpx.HTTPTransport):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                if missing == "pool":
                    del self._pool
                else:
                    del self._pool._network_backend

        monkeypatch.setattr(httpx, "HTTPTransport", Transport)
    context = httpx.create_ssl_context()
    args = provider_transport.direct_client_args(context)
    assert args == {"verify": context}
    monkeypatch.undo()
    with httpx.Client(**args) as client:
        assert type(client._transport) is httpx.HTTPTransport


@pytest.mark.parametrize("variables", [(), ("FILE",), ("DIR",), ("FILE", "DIR"), ("MISSING",)])
def test_certificate_settings_are_read_as_before(direct, monkeypatch, tmp_path, variables):
    import certifi
    from google import genai

    for name in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
        monkeypatch.delenv(name, raising=False)
    if "FILE" in variables:
        monkeypatch.setenv("SSL_CERT_FILE", certifi.where())
    if "DIR" in variables:
        monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))
    if "MISSING" in variables:
        monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "missing.pem"))
    create = ssl.create_default_context
    used = []

    def recorded(*args, **kwargs):
        used.append((args, tuple(sorted(kwargs.items()))))
        return create(*args, **kwargs)

    monkeypatch.setattr(ssl, "create_default_context", recorded)

    def settings(create_client, http_client):
        used.clear()
        try:
            client = http_client(create_client())
        except Exception as exc:
            return type(exc), str(exc), set(used)
        contexts = {id(client._transport._pool._ssl_context): client._transport._pool._ssl_context}
        for transport in client._mounts.values():
            contexts[id(transport._pool._ssl_context)] = transport._pool._ssl_context
        client.close()
        (context,) = contexts.values()
        return (
            set(used),
            context.verify_mode,
            context.check_hostname,
            context.verify_flags,
            context.options,
            context.minimum_version,
            context.cert_store_stats(),
        )

    def sdk_client(client):
        return client._api_client._httpx_client

    compatible = settings(lambda: _compatible_client(180.0), lambda client: client)
    assert compatible == settings(httpx.Client, lambda client: client)
    gemini = settings(lambda: LazyGeminiClient("key", 180.0).preload(), sdk_client)
    assert gemini == settings(lambda: genai.Client(api_key="key"), sdk_client)


def compatible_error():
    generator = OpenAICompatibleAdvisorGenerator(
        config=AdvisorProviderConfig("custom", "model", f"http://{HOST}/v1", "key")
    )
    with closing(generator), pytest.raises(AdvisorProviderError) as raised:
        list(
            stream_from_generator(
                generator,
                cancel_event=threading.Event(),
                system_prompt="system",
                user_prompt="user",
            )
        )
    return raised.value


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (socket.gaierror(-2, "Name or service not known"), "PROVIDER_UNAVAILABLE"),
        (ConnectionRefusedError("refused"), "PROVIDER_UNAVAILABLE"),
        (TimeoutError("timed out"), "PROVIDER_TIMEOUT"),
    ],
)
def test_connect_failures_keep_their_user_facing_error(network, monkeypatch, failure, code):
    monkeypatch.setattr("backend.core.advisor_providers._TRANSIENT_RETRY_DELAY_SECONDS", 0)
    network.addresses = failure if isinstance(failure, socket.gaierror) else [V6, V4]
    network.routes = {V6: failure, V4: failure}
    error = compatible_error()
    assert error.code == code
    assert "Could not connect to" in str(error)


def test_a_connection_dropped_mid_stream_is_reported_and_not_replayed(network):
    network.addresses = [V4]
    network.routes = {
        V4: FakeStream(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
            b"Transfer-Encoding: chunked\r\n\r\n",
            httpcore.ReadError("reset"),
        )
    }
    assert compatible_error().code == "PROVIDER_UNAVAILABLE"
    assert len(network.connects) == 1


@pytest.mark.parametrize("scheme", ["http", "https", "all"])
def test_a_configured_proxy_leaves_httpx_in_charge(network, monkeypatch, scheme):
    proxies = {scheme: "http://proxy.example:3128"}
    monkeypatch.setattr(provider_transport, "getproxies", lambda: proxies)
    assert set(provider_transport.direct_client_args(httpx.create_ssl_context())) == {"verify"}


def test_compatible_requests_still_go_through_the_environment_proxy(network, monkeypatch):
    monkeypatch.undo()
    monkeypatch.setenv("http_proxy", "http://proxy.example:3128")
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    proxied = Network(monkeypatch)
    proxied.routes = {"proxy.example": FakeStream(REPLY)}
    generator = OpenAICompatibleAdvisorGenerator(
        config=AdvisorProviderConfig("custom", "model", f"http://{HOST}/v1", "key")
    )
    with closing(generator):
        assert generator.client.get(f"http://{HOST}/v1/models").text == "ok"
    assert [host for host, _ in proxied.connects] == ["proxy.example"]


@pytest.mark.parametrize("proxied", [False, True])
def test_gemini_connects_are_capped_separately_from_generation(network, monkeypatch, proxied):
    if proxied:
        monkeypatch.undo()
        monkeypatch.setenv("https_proxy", "http://proxy.example:3128")
        for name in ("no_proxy", "NO_PROXY"):
            monkeypatch.delenv(name, raising=False)
        network = Network(monkeypatch)
    target = "proxy.example" if proxied else V4
    network.addresses = [V4]
    network.routes = {target: httpcore.ConnectTimeout("timed out")}
    config = AdvisorProviderConfig("gemini", "gemini-flash", "", "key", timeout_seconds=180.0)
    client = LazyGeminiClient("key", 180.0)
    seen = []
    with closing(GeminiAdvisorGenerator(config=config, client=client)) as generator:
        # Runs after the cap, on the request that the SDK really sends.
        client.preload()._api_client._httpx_client.event_hooks["request"].append(
            lambda request: seen.append(dict(request.extensions["timeout"]))
        )
        with pytest.raises(AdvisorProviderError) as raised:
            generator.generate(system_prompt="system", user_prompt="user", model="gemini-3-flash")
    assert raised.value.code == "PROVIDER_TIMEOUT"
    assert network.connects == [(target, 10.0)]
    assert [(timeout["connect"], timeout["read"]) for timeout in seen] == [(10.0, 180.0)]


@pytest.mark.parametrize("status", [302, 307])
@pytest.mark.parametrize("stream", [False, True])
def test_a_gemini_key_never_follows_a_redirect(monkeypatch, status, stream):
    reached = []

    class Trap(BaseHTTPRequestHandler):
        def do_POST(self):
            reached.append(self.headers.get("x-goog-api-key"))
            self.send_error(500)

        do_GET = do_POST

        def log_message(self, *args):
            pass

    trap = ThreadingHTTPServer(("127.0.0.1", 0), Trap)

    class Redirect(Trap):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("content-length") or 0))
            self.send_response(status)
            self.send_header("Location", f"http://127.0.0.1:{trap.server_port}/")
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_POST

    front = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
    for server in (trap, front):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(
        advisor_providers, "GEMINI_BASE_URL", f"http://127.0.0.1:{front.server_port}"
    )
    generator = GeminiAdvisorGenerator(
        client=LazyGeminiClient("fixture-key", 5),
        config=AdvisorProviderConfig(
            provider="gemini", model=advisor_providers.GEMINI_FLASH_MODEL, api_key="fixture-key"
        ),
    )
    try:
        with pytest.raises(AdvisorProviderError):
            if stream:
                list(generator.generate_stream(system_prompt="Test", user_prompt="Ask"))
            else:
                generator.generate(system_prompt="Test", user_prompt="Ask")
    finally:
        for server in (trap, front):
            server.shutdown()
            server.server_close()
    assert reached == []
