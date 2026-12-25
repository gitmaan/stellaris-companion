"""Direct HTTP connections that do not wait for an unreachable first address."""

from __future__ import annotations

import contextlib
import logging
import math
import os
import selectors
import socket
import ssl
import time
from collections.abc import Iterable
from itertools import zip_longest
from typing import Any
from urllib.request import getproxies

import httpcore
import httpx

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT_SECONDS = 10.0
# RFC 8305 recommends 250 ms between connection attempts.
CONNECT_STAGGER_SECONDS = 0.25

# An address family and the address to connect to, as getaddrinfo returns them.
Address = tuple[int, Any]


class StaggeredBackend(httpcore.SyncBackend):
    """Try a host's next address when the previous one has not answered yet.

    Only hosts with several addresses connect differently from ``SyncBackend``.
    """

    def __init__(self) -> None:
        # Not public, so import it where direct_client_args handles a failure.
        from httpcore._backends.sync import SyncStream

        self._stream = SyncStream

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        if local_address is not None or socket_options:  # not used by our clients
            return super().connect_tcp(host, port, timeout, local_address, socket_options)
        try:
            infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
            addresses = list(dict.fromkeys((info[0], info[4]) for info in infos))
            if len(addresses) > 1:
                sock = _connect_first(addresses, timeout)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                return self._stream(sock)
            if addresses:
                # Saves a second lookup. getnameinfo keeps a link-local address's zone.
                flags = socket.NI_NUMERICHOST | socket.NI_NUMERICSERV
                host = socket.getnameinfo(addresses[0][1], flags)[0]
        except TimeoutError as exc:
            raise httpcore.ConnectTimeout(str(exc)) from exc
        except OSError as exc:
            raise httpcore.ConnectError(str(exc)) from exc
        return super().connect_tcp(host, port, timeout)


def _connect_first(addresses: list[Address], timeout: float | None) -> socket.socket:
    """Return a socket for the first address to connect and close all others.

    Every address gets the full timeout, so a slow one is never cut short.
    """
    limit = math.inf if timeout is None else timeout
    waiting = _alternate_families(addresses)
    attempts: dict[socket.socket, tuple[Address, float]] = {}  # with their deadlines
    errors: dict[Address, OSError] = {}

    with selectors.DefaultSelector() as selector:

        def fail(sock: socket.socket, error: OSError) -> None:
            errors[attempts.pop(sock)[0]] = error
            selector.unregister(sock)
            sock.close()

        try:
            while waiting or attempts:
                wake_at = math.inf
                if waiting:
                    address = waiting.pop(0)
                    started = time.monotonic()
                    try:
                        sock = _start_connect(address)
                    except OSError as exc:
                        errors[address] = exc
                        continue
                    attempts[sock] = (address, started + limit)
                    selector.register(sock, selectors.EVENT_WRITE)
                    if waiting:
                        wake_at = started + CONNECT_STAGGER_SECONDS

                wake_at = min(wake_at, *(deadline for _, deadline in attempts.values()))
                ready = selector.select(
                    None if wake_at == math.inf else max(0, wake_at - time.monotonic())
                )
                for sock in [key.fileobj for key, _ in ready]:
                    code = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                    if not code:
                        sock.settimeout(timeout)
                        del attempts[sock]
                        return sock
                    fail(sock, OSError(code, os.strerror(code)))
                now = time.monotonic()
                for sock in [s for s, (_, deadline) in attempts.items() if deadline <= now]:
                    fail(sock, TimeoutError("timed out"))
        finally:
            for sock in attempts:
                sock.close()
    # Like socket.create_connection, report the last resolved address.
    raise errors[addresses[-1]]


def _start_connect(address: Address) -> socket.socket:
    family, target = address
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.setblocking(False)
        with contextlib.suppress(BlockingIOError):
            sock.connect(target)
    except BaseException:
        sock.close()
        raise
    return sock


def _alternate_families(addresses: list[Address]) -> list[Address]:
    """Alternate IPv6 and IPv4, starting with the family the resolver prefers."""
    preferred = [address for address in addresses if address[0] == addresses[0][0]]
    other = [address for address in addresses if address[0] != addresses[0][0]]
    return [a for pair in zip_longest(preferred, other) for a in pair if a is not None]


def _staggered_transport(ssl_context: ssl.SSLContext) -> httpx.HTTPTransport:
    """Return httpx's own transport with only its network backend replaced.

    httpx has no option for the backend, hence the private attributes.
    """
    transport = httpx.HTTPTransport(verify=ssl_context)
    pool: Any = transport._pool
    if type(pool._network_backend) is not httpcore.SyncBackend:
        raise TypeError("httpx uses an unknown network backend")
    pool._network_backend = StaggeredBackend()
    return transport


def direct_client_args(ssl_context: ssl.SSLContext) -> dict[str, Any]:
    """Return ``httpx.Client`` arguments that stagger the connects of direct requests.

    With a proxy in the environment or system settings, httpx keeps full control.
    ``transport=`` would turn proxies off, hence the mount.
    """
    args: dict[str, Any] = {"verify": ssl_context}
    try:
        proxies = getproxies()
        if not any(proxies.get(scheme) for scheme in ("http", "https", "all")):
            args["mounts"] = {"all://": _staggered_transport(ssl_context)}
    except Exception:
        # For example after an httpx update: connect one address at a time.
        logger.warning("Staggered provider connects are not available", exc_info=True)
    return args


def cap_connect_timeout(request: httpx.Request) -> None:
    """Request hook for clients whose single timeout also covers connecting."""
    timeout = request.extensions.get("timeout")
    if timeout is not None:
        connect = timeout.get("connect")
        if connect is None or connect > CONNECT_TIMEOUT_SECONDS:
            request.extensions["timeout"] = {**timeout, "connect": CONNECT_TIMEOUT_SECONDS}
