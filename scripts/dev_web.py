"""Local development web host with simulated DESS, Tuya and storage.

local-development-only loopback-only synthetic-credentials read-only
no-run-py no-device-controllers no-dess no-tuya no-database no-mqtt

Usage (from the repository root)::

    python -m scripts.dev_web --host 127.0.0.1 --port 8084 --scenario normal

Serves the real FastAPI application (``app.web_host.create_app``) with its
real templates, CSS, JavaScript, authentication and read routes, fed by the
deterministic fixtures in ``scripts/dev_fixtures.py``.

Safety properties (enforced here and covered by ``tests/test_dev_web.py``):

* ``run.py`` is never imported; no device controller, DESS/Tuya client,
  MQTT client, database pool or background worker is created.
* Binding is restricted to loopback addresses; anything else is rejected.
* Production credentials are never loaded: the process environment is not
  passed to the app, and ``DATABASE_URL``/DESS/Tuya/MQTT/``WEB_AUTH_*``
  variables are removed from ``os.environ`` before the app is built.
  Authentication uses synthetic, per-process credentials.
* Every non-GET/HEAD request is answered 403 by ``DevReadOnlyGuard`` except
  ``POST /login`` and ``POST /logout``; state-changing GET routes are denied
  too. The routes additionally receive ``writes_enabled=False``.
"""

from __future__ import annotations

import argparse
import ipaddress
import os
import re
import secrets
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

DEV_USERNAME = "dev"
DEV_PASSWORD = "dev-local-only"  # synthetic; grants access only to this loopback fixture host

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8084

#: Environment variables removed before the app is built (prefix match).
SCRUBBED_ENV_PREFIXES = ("DATABASE_URL", "PG", "DESS", "TUYA", "MQTT", "WEB_AUTH_", "SHINEMONITOR",
                         "DEVICE_CONFIG_PATH", "CONFIG_PATH", "IMPORTANT_LOG_PATH", "AWS_")

#: Requests allowed despite not being GET/HEAD: the local login/logout flow.
_ALLOWED_WRITES = frozenset({("POST", "/login"), ("POST", "/logout")})
#: GET routes that can mutate state (override expiry deletes shared state).
_DENIED_GET_PATTERNS = (re.compile(r"^/api/device/[^/]+/override/?$"),)


class NonLoopbackBindError(ValueError):
    """Raised when the development host is asked to bind a non-loopback address."""


def ensure_loopback(host: str) -> str:
    """Return ``host`` if it is a loopback address, else raise ``NonLoopbackBindError``."""
    candidate = host.strip()
    if candidate == "localhost":
        return "127.0.0.1"
    try:
        address = ipaddress.ip_address(candidate.strip("[]"))
    except ValueError:
        raise NonLoopbackBindError(f"refusing to bind {host!r}: only loopback IP addresses are allowed") from None
    if not address.is_loopback:
        raise NonLoopbackBindError(f"refusing to bind {host!r}: development host is loopback-only")
    return str(address)


def scrub_environment(environ: Any = None) -> list[str]:
    """Remove credential/infrastructure variables; return the removed names (never values)."""
    env = os.environ if environ is None else environ
    removed = sorted(k for k in list(env) if k.upper().startswith(SCRUBBED_ENV_PREFIXES))
    for key in removed:
        del env[key]
    return removed


def synthetic_auth_environ() -> dict[str, str]:
    """Auth configuration for the fixture host only: synthetic user, fresh secret."""
    import argon2

    return {
        "WEB_AUTH_USERNAME": DEV_USERNAME,
        "WEB_AUTH_PASSWORD_HASH": argon2.PasswordHasher().hash(DEV_PASSWORD),
        "WEB_AUTH_SESSION_SECRET": secrets.token_urlsafe(64),
        # Session cookie without the Secure flag: the dev host serves plain HTTP on loopback.
        "WEB_AUTH_TEST_HTTP": "true",
    }


class DevReadOnlyGuard:
    """ASGI middleware: deny every state-changing request except local login/logout."""

    def __init__(self, app: Any) -> None:
        self.app = app

    @staticmethod
    def is_allowed(method: str, path: str) -> bool:
        method = method.upper()
        if (method, path.rstrip("/") or "/") in _ALLOWED_WRITES:
            return True
        if method not in ("GET", "HEAD"):
            return False
        return not any(p.match(path) for p in _DENIED_GET_PATTERNS)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and not self.is_allowed(scope.get("method", ""), scope.get("path", "")):
            body = b'{"detail":"Disabled in the local development environment (read-only fixtures)."}'
            await send({"type": "http.response.start", "status": 403,
                        "headers": [(b"content-type", b"application/json"),
                                    (b"cache-control", b"no-store"),
                                    (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        await self.app(scope, receive, send)


def build_dev_app(scenario: str = "normal", clock: Any = None, auth_environ: dict[str, str] | None = None) -> Any:
    """Build the real FastAPI app wired to fixtures, wrapped in ``DevReadOnlyGuard``."""
    from app.web_host import create_app
    from scripts.dev_fixtures import build_dev_environment, system_clock

    env = build_dev_environment(scenario, clock or system_clock)
    app = create_app(
        runtime_state_provider=env.runtime_state_provider,
        environ=auth_environ if auth_environ is not None else synthetic_auth_environ(),
        winter_diagnostics_provider=env.dess.winter_diagnostics,
        data_sources=env.data_sources(),
    )
    app.add_middleware(DevReadOnlyGuard)
    app.state.dev_environment = env
    return app


def main(argv: list[str] | None = None) -> int:
    from scripts.dev_fixtures import SCENARIOS

    parser = argparse.ArgumentParser(description="dessmonitor local fixture web host (no devices, no secrets).")
    parser.add_argument("--host", default=DEFAULT_HOST, help="loopback address only (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--scenario", default="normal", choices=sorted(SCENARIOS))
    parser.add_argument("--list-scenarios", action="store_true")
    args = parser.parse_args(argv)

    if args.list_scenarios:
        for name, scenario in SCENARIOS.items():
            print(f"{name:24s} {scenario.description}")
        return 0
    try:
        host = ensure_loopback(args.host)
    except NonLoopbackBindError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    os.chdir(REPO_ROOT)  # static files are mounted from a repo-relative path
    removed = scrub_environment()
    import uvicorn

    app = build_dev_app(args.scenario)
    sys.stdout.reconfigure(line_buffering=True)
    print("dessmonitor LOCAL DEVELOPMENT host - synthetic fixtures, no devices, no database, read-only.")
    print(f"  scenario : {args.scenario} - {SCENARIOS[args.scenario].description}")
    print(f"  url      : http://{host}:{args.port}/")
    print(f"  login    : {DEV_USERNAME} / {DEV_PASSWORD}   (synthetic, local only)")
    if removed:
        print(f"  ignored env vars: {', '.join(removed)}")
    uvicorn.run(app, host=host, port=args.port, log_level="warning", access_log=False,
                ws="none", lifespan="on")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
