"""Connecting to providers whose first address does not answer."""

from __future__ import annotations

import socket
import ssl
import threading
from contextlib import closing

import httpcore
import httpx
import pytest

from backend.core import provider_transport
from backend.core.advisor_providers import (
    AdvisorProviderConfig,
    AdvisorProviderError,
    GeminiAdvisorGenerator,
    LazyGeminiClient,
    OpenAICompatibleAdvisorGenerator,
    stream_from_generator,
)

HOST = "provider.example"
V6, V6_OTHER, V4 = "2001:db8::1", "2001:db8::2", "192.0.2.1"
REPLY = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
PROXY_VARIABLES = ("http_proxy", "https_proxy", "all_proxy", "no_proxy")


class FakeStream(httpcore.NetworkStream):
    def __init__(self, *chunks: bytes | Exception):
        self.chunks = list(chunks)
        self.closed = threading.Event()
        self.tls = None

    def read(self, max_bytes, timeout=None):
        chunk = self.chunks.pop(0) if self.chunks else b""
        if isinstance(chunk, Exception):
            raise chunk
        return chunk

    def write(self, buffer, timeout=None):
        pass

    def close(self):
        self.closed.set()

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        self.tls = (ssl_context, server_hostname)
        return self


class Network:
    """Replaces the resolver and the connects; ``routes`` maps address to outcome."""

    def __init__(self, monkeypatch):
        self.addresses: list[str] | Exception = []
        self.routes = {}
        self.connects = []
        self.lookups = []
        monkeypatch.setattr(socket, "getaddrinfo", self.resolve)
        monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", self.connect)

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


def connect(timeout=10.0):
    return provider_transport.StaggeredBackend().connect_tcp(HOST, 443, timeout=timeout)


def test_an_unanswered_address_does_not_block_the_next_one(network, monkeypatch):
    monkeypatch.setattr(provider_transport, "CONNECT_STAGGER_SECONDS", 0.01)
    answer = threading.Event()
    late, good = FakeStream(), FakeStream()

    def slow():
        assert answer.wait(30)
        return late

    network.addresses = [V6, V4]
    network.routes = {V6: slow, V4: good}

    assert connect() is good
    assert network.connects == [(V6, 10.0), (V4, 10.0)]
    # The attempt that lost must not leave an open connection behind.
    answer.set()
    assert late.closed.wait(30)
    assert not good.closed.is_set()


def test_a_slow_address_is_not_cut_short(network, monkeypatch):
    monkeypatch.setattr(provider_transport, "CONNECT_STAGGER_SECONDS", 0.01)
    second_failed = threading.Event()
    good = FakeStream()

    def slow():
        assert second_failed.wait(30)
        return good

    def refused():
        second_failed.set()
        return httpcore.ConnectError("refused")

    network.addresses = [V6, V4]
    network.routes = {V6: slow, V4: refused}
    assert connect() is good


def test_a_refused_address_moves_on_without_waiting(network, monkeypatch):
    monkeypatch.setattr(provider_transport, "CONNECT_STAGGER_SECONDS", threading.TIMEOUT_MAX)
    good = FakeStream()
    network.addresses = [V6, V6_OTHER, V4]
    network.routes = {V6: httpcore.ConnectError("refused"), V4: good}
    assert connect() is good
    # Families alternate, so one broken family costs a single step.
    assert [address for address, _ in network.connects] == [V6, V4]


@pytest.mark.parametrize("last", [httpcore.ConnectTimeout("late"), httpcore.ConnectError("no")])
def test_when_all_fail_the_last_resolved_address_is_reported(network, last):
    network.addresses = [V6, V6_OTHER, V4, "192.0.2.2"]
    network.routes = {address: httpcore.ConnectError("other") for address in network.addresses}
    network.routes[network.addresses[-1]] = last
    with pytest.raises(type(last), match=str(last)):
        connect()
    assert len(network.connects) == 4


@pytest.mark.parametrize("address", [V4, V6])
def test_a_single_address_connects_directly_after_one_lookup(network, monkeypatch, address):
    monkeypatch.setattr(provider_transport.threading, "Thread", None)
    network.addresses = [address, address]
    network.routes = {address: FakeStream()}
    assert connect() is network.routes[address]
    assert network.lookups == [HOST]


def test_tls_still_verifies_the_host_name(network):
    stream = FakeStream(REPLY)
    network.addresses = [V6, V4]
    network.routes = {V6: httpcore.ConnectError("refused"), V4: stream}
    context = httpx.create_ssl_context()
    with httpx.Client(**provider_transport.direct_client_args(context)) as client:
        assert client.get(f"https://{HOST}/").text == "ok"
    assert stream.tls == (context, HOST)
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
    assert stream.closed.is_set()


@pytest.mark.parametrize(
    "name",
    [
        name
        for name in httpcore.__all__
        if isinstance(getattr(httpcore, name), type)
        and issubclass(getattr(httpcore, name), Exception)
        and name != "ConnectionNotAvailable"  # handled inside the pool
    ],
)
def test_every_connection_error_becomes_the_httpx_error(name):
    with pytest.raises(httpx.TransportError) as raised, provider_transport._httpx_errors():
        raise getattr(httpcore, name)("reason")
    assert type(raised.value) is getattr(httpx, name)
    assert str(raised.value) == "reason"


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
        (httpcore.ConnectError("refused"), "PROVIDER_UNAVAILABLE"),
        (httpcore.ConnectTimeout("timed out"), "PROVIDER_TIMEOUT"),
    ],
)
def test_connect_failures_keep_their_user_facing_error(network, monkeypatch, failure, code):
    monkeypatch.setattr("backend.core.advisor_providers._TRANSIENT_RETRY_DELAY_SECONDS", 0)
    network.addresses = failure if isinstance(failure, OSError) else [V6, V4]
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
