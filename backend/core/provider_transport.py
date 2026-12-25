"""Direct HTTP connections that do not wait for an unreachable first address."""

from __future__ import annotations

import contextlib
import queue
import socket
import ssl
import threading
from collections.abc import Iterable, Iterator
from itertools import zip_longest
from typing import Any
from urllib.request import getproxies

import httpcore
import httpx

CONNECT_TIMEOUT_SECONDS = 10.0
# RFC 8305 recommends 250 ms between connection attempts.
CONNECT_STAGGER_SECONDS = 0.25


class StaggeredBackend(httpcore.SyncBackend):
    """Try a host's next address when the previous one has not answered yet.

    Each attempt is an ordinary ``SyncBackend`` connect with the full timeout, so
    a slow address is never cut short: the first one to connect is used.
    """

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        try:
            addresses = _resolve(host, port)
        except OSError as exc:
            raise httpcore.ConnectError(str(exc)) from exc

        connect = super().connect_tcp
        options = list(socket_options or ())
        if len(addresses) < 2:
            target = addresses[0] if addresses else host
            return connect(target, port, timeout, local_address, options)

        results: queue.SimpleQueue[tuple[str, httpcore.NetworkStream | Exception]] = (
            queue.SimpleQueue()
        )
        lock = threading.Lock()
        finished = False

        def attempt(address: str) -> None:
            result: httpcore.NetworkStream | Exception
            try:
                result = connect(address, port, timeout, local_address, options)
            except Exception as exc:
                result = exc
            with lock:
                if not finished:
                    results.put((address, result))
                    return
            if not isinstance(result, Exception):
                result.close()

        waiting = _alternate_families(addresses)
        errors: dict[str, Exception] = {}
        try:
            while len(errors) < len(addresses):
                if waiting:
                    threading.Thread(
                        target=attempt, args=(waiting.pop(0),), name="provider-connect", daemon=True
                    ).start()
                try:
                    address, result = results.get(
                        timeout=CONNECT_STAGGER_SECONDS if waiting else None
                    )
                except queue.Empty:
                    continue
                if not isinstance(result, Exception):
                    return result
                errors[address] = result
            # Like socket.create_connection, report the last resolved address.
            raise errors[addresses[-1]]
        finally:
            with lock:
                finished = True
            # Close any other attempt that connected; later ones close themselves.
            with contextlib.suppress(queue.Empty):
                while True:
                    _, unused = results.get_nowait()
                    if not isinstance(unused, Exception):
                        unused.close()


def _resolve(host: str, port: int) -> list[str]:
    """Return the host's numeric addresses in resolver order, without duplicates."""
    flags = socket.NI_NUMERICHOST | socket.NI_NUMERICSERV
    infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    # getnameinfo keeps the zone of a link-local IPv6 address.
    return list(dict.fromkeys(socket.getnameinfo(info[4], flags)[0] for info in infos))


def _alternate_families(addresses: list[str]) -> list[str]:
    """Alternate IPv6 and IPv4, starting with the family the resolver prefers."""
    first_is_ipv6 = ":" in addresses[0]
    preferred = [address for address in addresses if (":" in address) == first_is_ipv6]
    other = [address for address in addresses if (":" in address) != first_is_ipv6]
    return [a for pair in zip_longest(preferred, other) for a in pair if a is not None]


@contextlib.contextmanager
def _httpx_errors() -> Iterator[None]:
    """Raise httpcore's errors as the httpx errors of the same name."""
    try:
        yield
    except (
        httpcore.TimeoutException,
        httpcore.NetworkError,
        httpcore.ProtocolError,
        httpcore.ProxyError,
        httpcore.UnsupportedProtocol,
    ) as exc:
        raise getattr(httpx, type(exc).__name__)(str(exc)) from exc


class _ResponseStream(httpx.SyncByteStream):
    def __init__(self, stream: Any) -> None:
        self._stream = stream

    def __iter__(self) -> Iterator[bytes]:
        with _httpx_errors():
            yield from self._stream

    def close(self) -> None:
        self._stream.close()


class StaggeredTransport(httpx.BaseTransport):
    """``httpx.HTTPTransport`` for direct connections, using ``StaggeredBackend``.

    httpx has no option for the network backend, so this uses httpcore's pool with
    the limits that ``httpx.Client`` has by default.
    """

    def __init__(self, ssl_context: ssl.SSLContext) -> None:
        self._connections = httpcore.ConnectionPool(
            ssl_context=ssl_context,
            max_connections=100,
            max_keepalive_connections=20,
            keepalive_expiry=5.0,
            network_backend=StaggeredBackend(),
        )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        with _httpx_errors():
            response = self._connections.handle_request(
                httpcore.Request(
                    method=request.method,
                    url=httpcore.URL(
                        scheme=url.raw_scheme, host=url.raw_host, port=url.port, target=url.raw_path
                    ),
                    headers=request.headers.raw,
                    content=request.stream,
                    extensions=request.extensions,
                )
            )
        return httpx.Response(
            status_code=response.status,
            headers=response.headers,
            stream=_ResponseStream(response.stream),
            extensions=response.extensions,
        )

    def close(self) -> None:
        self._connections.close()


def direct_client_args(ssl_context: ssl.SSLContext) -> dict[str, Any]:
    """Return ``httpx.Client`` arguments that stagger the connects of direct requests.

    With a proxy in the environment or system settings, httpx keeps full control.
    ``transport=`` would turn proxies off, hence the mount.
    """
    args: dict[str, Any] = {"verify": ssl_context}
    proxies = getproxies()
    if not any(proxies.get(scheme) for scheme in ("http", "https", "all")):
        args["mounts"] = {"all://": StaggeredTransport(ssl_context)}
    return args


def cap_connect_timeout(request: httpx.Request) -> None:
    """Request hook for clients whose single timeout also covers connecting."""
    timeout = request.extensions.get("timeout")
    if timeout is not None:
        connect = timeout.get("connect")
        if connect is None or connect > CONNECT_TIMEOUT_SECONDS:
            request.extensions["timeout"] = {**timeout, "connect": CONNECT_TIMEOUT_SECONDS}
