"""Injectable read sources for the authenticated web routes.

injectable-web-data-sources production-defaults-unchanged lazy-resolution
writes-enabled-by-default no-hardware-calls no-network-at-import

``app.web_routes`` historically read its data directly from module globals:
``app.web_queries`` (PostgreSQL/SQLite), ``os.environ["DATABASE_URL"]``,
``DeviceInitializer`` (``devices.yaml`` / charging policy file) and
``shared_state``. ``WebDataSources`` bundles those dependencies so a caller
such as the local development host (``scripts/dev_web.py``) can inject
deterministic fixture providers without monkeypatching production code.

Production behaviour is unchanged: ``create_auth_router`` builds the
production sources when none are injected, and every production default is
resolved at call time from the same module globals and environment variables
as before (so existing tests that patch ``app.web_routes.web_queries`` or
``os.environ`` keep working).

``writes_enabled`` gates the state-changing routes (device control, device
configuration save, charging-policy save). It defaults to ``True`` in
production; the development host sets it to ``False`` as a second,
route-level layer behind its request-method guard.
"""

from __future__ import annotations

from collections.abc import Callable, MutableMapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class WebDataSources:
    """Read dependencies of the web routes.

    Attributes:
        queries: Object exposing the async query functions of
            ``app.web_queries`` (same names and signatures).
        database_url: Returns the database URL, or ``None`` when no database
            is configured (routes then answer with their existing 503 path).
        device_manager: Returns an object with ``get_devices()``.
        state: Returns the shared runtime state mapping.
        devices_config: Returns the configured device list (``/api/devices``).
        charge_policy: Returns the charging policy mapping.
        overload_log_path: Returns the path of the important/overload log.
        adaptive_worker_enabled: Whether the adaptive output worker is enabled.
        writes_enabled: When ``False`` every state-changing route answers 403
            before reading its body or touching any device or file.
    """

    queries: Any
    database_url: Callable[[], str | None]
    device_manager: Callable[[], Any]
    state: Callable[[], MutableMapping[str, Any]]
    devices_config: Callable[[], Any]
    charge_policy: Callable[[], Any]
    overload_log_path: Callable[[], str]
    adaptive_worker_enabled: Callable[[], bool]
    writes_enabled: bool = True


__all__ = ["WebDataSources"]


def is_load_device(device_type: str) -> bool:
    """Apply the existing device projection without importing devices in routes."""
    from app.devices.relay_channel_device import classify_projection_kind, DeviceProjectionKind
    return classify_projection_kind(device_type) == DeviceProjectionKind.LOAD
