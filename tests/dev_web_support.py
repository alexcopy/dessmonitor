"""Helpers for the local development web host tests (not a test module).

Runs the real app (``scripts.dev_web.build_dev_app``) under uvicorn on an
ephemeral loopback port in a background thread, and provides a socket guard
that records and blocks every non-loopback connection attempt.
"""

from __future__ import annotations

import contextlib
import http.cookiejar
import ipaddress
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from typing import Any, Self

LOOPBACK_HOST = "127.0.0.1"


class ExternalConnectionBlocked(OSError):
    """Raised by the network guard instead of opening a non-loopback connection."""


def _is_loopback_address(address: Any) -> bool:
    if isinstance(address, (str, bytes)):  # AF_UNIX path
        return True
    host = address[0] if isinstance(address, tuple) and address else address
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(str(host).split("%")[0]).is_loopback
    except ValueError:
        return False


@contextlib.contextmanager
def network_guard() -> Iterator[list[Any]]:
    """Block (and record) every outbound connection/DNS lookup to a non-loopback host."""
    attempts: list[Any] = []
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex
    original_getaddrinfo = socket.getaddrinfo
    original_create_connection = socket.create_connection

    def guarded_connect(sock: socket.socket, address: Any) -> Any:
        if not _is_loopback_address(address):
            attempts.append(("connect", address))
            raise ExternalConnectionBlocked(f"external connection blocked: {address!r}")
        return original_connect(sock, address)

    def guarded_connect_ex(sock: socket.socket, address: Any) -> Any:
        if not _is_loopback_address(address):
            attempts.append(("connect_ex", address))
            raise ExternalConnectionBlocked(f"external connection blocked: {address!r}")
        return original_connect_ex(sock, address)

    def guarded_getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        if host is not None and not _is_loopback_address((host.decode() if isinstance(host, bytes) else host,)):
            attempts.append(("getaddrinfo", host))
            raise ExternalConnectionBlocked(f"external DNS lookup blocked: {host!r}")
        return original_getaddrinfo(host, *args, **kwargs)

    def guarded_create_connection(address: Any, *args: Any, **kwargs: Any) -> Any:
        if not _is_loopback_address(address):
            attempts.append(("create_connection", address))
            raise ExternalConnectionBlocked(f"external connection blocked: {address!r}")
        return original_create_connection(address, *args, **kwargs)

    socket.socket.connect = guarded_connect  # type: ignore[method-assign]
    socket.socket.connect_ex = guarded_connect_ex  # type: ignore[method-assign]
    socket.getaddrinfo = guarded_getaddrinfo  # type: ignore[assignment]
    socket.create_connection = guarded_create_connection  # type: ignore[assignment]
    try:
        yield attempts
    finally:
        socket.socket.connect = original_connect  # type: ignore[method-assign]
        socket.socket.connect_ex = original_connect_ex  # type: ignore[method-assign]
        socket.getaddrinfo = original_getaddrinfo  # type: ignore[assignment]
        socket.create_connection = original_create_connection  # type: ignore[assignment]


def free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((LOOPBACK_HOST, 0))
        return sock.getsockname()[1]


class DevServer:
    """The development app served by uvicorn on 127.0.0.1 in a daemon thread."""

    def __init__(self, scenario: str = "normal", clock: Any = None, port: int | None = None) -> None:
        import uvicorn

        from scripts.dev_web import build_dev_app

        self.scenario = scenario
        self.port = port or free_loopback_port()
        self.app = build_dev_app(scenario, clock=clock)
        config = uvicorn.Config(self.app, host=LOOPBACK_HOST, port=self.port, log_level="error",
                                access_log=False, ws="none", lifespan="on")
        self.server = uvicorn.Server(config)
        self.server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        self._thread = threading.Thread(target=self.server.run, name=f"dev-web-{scenario}", daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://{LOOPBACK_HOST}:{self.port}"

    def start(self) -> Self:
        self._thread.start()
        deadline = time.monotonic() + 15
        while not self.server.started:
            if time.monotonic() > deadline or not self._thread.is_alive():
                raise RuntimeError("development web host did not start")
            time.sleep(0.05)
        return self

    def stop(self) -> None:
        self.server.should_exit = True
        self._thread.join(timeout=10)

    def __enter__(self) -> Self:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()


class Session:
    """Minimal cookie-keeping HTTP client (stdlib only)."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url
        self.cookies = http.cookiejar.CookieJar()

        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args: Any, **kwargs: Any) -> None:
                return None

        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cookies), _NoRedirect)

    def request(self, method: str, path: str, data: bytes | None = None,
                headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
        req = urllib.request.Request(self.base_url + path, data=data, method=method, headers=headers or {})
        try:
            with self.opener.open(req, timeout=10) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as err:
            return err.code, dict(err.headers), err.read()

    def get(self, path: str) -> tuple[int, dict[str, str], bytes]:
        return self.request("GET", path)

    def login(self, username: str, password: str) -> int:
        status, _, body = self.get("/login")
        match = re.search(rb'name="csrf_token" value="([^"]+)"', body)
        if status != 200 or not match:
            raise AssertionError(f"login page unavailable: {status}")
        form = urllib.parse.urlencode({"username": username, "password": password,
                                       "csrf_token": match.group(1).decode()}).encode()
        status, _, _ = self.request("POST", "/login", form,
                                    {"Content-Type": "application/x-www-form-urlencoded"})
        return status
