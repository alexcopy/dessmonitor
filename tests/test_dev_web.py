"""Safety and fixture tests for the local development web host.

local-development-only no-network no-hardware-writes read-only-routes
loopback-only synthetic-credentials clock-relative-fixtures
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import textwrap
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent

try:  # the web stack is optional in some test environments
    import argon2  # noqa: F401
    import fastapi  # noqa: F401
    import uvicorn  # noqa: F401
    _WEB_STACK = True
except ImportError:  # pragma: no cover - depends on the environment
    _WEB_STACK = False

from scripts.dev_fixtures import (
    SCENARIOS,
    FixtureDatabaseUnavailable,
    build_dev_environment,
    fixed_clock,
)
from scripts.dev_web import (
    DEV_PASSWORD,
    DEV_USERNAME,
    DevReadOnlyGuard,
    NonLoopbackBindError,
    ensure_loopback,
    main,
    scrub_environment,
)

T0 = datetime(2026, 12, 3, 11, 0, tzinfo=UTC)

#: Every page and read route the UI uses.
READ_PATHS = (
    "/", "/controls", "/controls/decisions", "/analytics", "/alarms", "/settings", "/settings/devices",
    "/control/state",
    "/api/energy/daily", "/api/energy/devices/today", "/api/energy/daily/balance?days=30",
    "/api/energy/meter/daily", "/api/overload/alert", "/api/overload/events", "/api/thresholds",
    "/api/charge/history?days=1", "/api/controls/decisions", "/api/controls/battery-observations",
    "/api/inverter/events", "/api/inverter/events?operator_only=true", "/api/inverter/metrics",
    "/api/charts/inverter", "/api/charts/hourly-load", "/api/charts/weather",
    "/api/settings/charge-policy", "/api/devices", "/api/controls/decisions/export",
)

#: State-changing routes that must be denied (method, path, body).
WRITE_REQUESTS = (
    ("POST", "/api/device/dev-load-boiler/control", b'{"action":"on","mode":"once"}'),
    ("POST", "/api/devices", b'{"devices":[]}'),
    ("POST", "/api/settings/charge-policy", b'{"enabled":false}'),
    ("GET", "/api/device/dev-load-boiler/override", None),
    ("PUT", "/api/devices", b"{}"),
    ("PATCH", "/api/settings/charge-policy", b"{}"),
    ("DELETE", "/api/devices", None),
    ("POST", "/control/state", b"{}"),
)


class LoopbackBindingTests(unittest.TestCase):
    def test_loopback_hosts_are_accepted(self):
        self.assertEqual(ensure_loopback("127.0.0.1"), "127.0.0.1")
        self.assertEqual(ensure_loopback("localhost"), "127.0.0.1")
        self.assertEqual(ensure_loopback("::1"), "::1")
        self.assertEqual(ensure_loopback("127.0.0.2"), "127.0.0.2")

    def test_non_loopback_hosts_are_rejected(self):
        for host in ("0.0.0.0", "::", "192.168.1.10", "10.0.0.5", "8.8.8.8", "example.com", ""):
            with self.subTest(host=host), self.assertRaises(NonLoopbackBindError):
                ensure_loopback(host)

    def test_main_refuses_non_loopback_before_starting(self):
        with patch("uvicorn.run") as run:
            self.assertEqual(main(["--host", "0.0.0.0", "--port", "8084"]), 2)
        run.assert_not_called()

    def test_environment_scrub_removes_credentials(self):
        env = {"DATABASE_URL": "postgresql://real", "DESS_SECRET": "x", "TUYA_ACCESS_ID": "y",
               "MQTT_HOST": "z", "WEB_AUTH_PASSWORD_HASH": "h", "PGPASSWORD": "p", "HOME": "/home/x"}
        removed = scrub_environment(env)
        self.assertEqual(env, {"HOME": "/home/x"})
        self.assertIn("DATABASE_URL", removed)


class ReadOnlyGuardTests(unittest.TestCase):
    def test_only_login_and_logout_writes_are_allowed(self):
        self.assertTrue(DevReadOnlyGuard.is_allowed("POST", "/login"))
        self.assertTrue(DevReadOnlyGuard.is_allowed("POST", "/logout"))
        self.assertTrue(DevReadOnlyGuard.is_allowed("GET", "/api/thresholds"))
        self.assertTrue(DevReadOnlyGuard.is_allowed("HEAD", "/"))
        for method, path, _ in WRITE_REQUESTS:
            with self.subTest(method=method, path=path):
                self.assertFalse(DevReadOnlyGuard.is_allowed(method, path))


class FixtureTests(unittest.TestCase):
    def test_scenario_catalogue(self):
        self.assertEqual(set(SCENARIOS), {
            "normal", "inverter", "charging", "stale", "disconnected", "uncertain",
            "coordination-disabled", "trial-failed", "database-unavailable", "tuya-offline"})

    def test_normal_scenario_values(self):
        inverter = build_dev_environment("normal", fixed_clock(T0)).dess.inverter_snapshot()
        self.assertEqual(inverter["working_mode"], "Line Mode")
        self.assertEqual(inverter["mains_status"], "Mains")
        self.assertEqual(inverter["output_priority"], "Utility")
        self.assertEqual(inverter["charger_priority"], "Solar only")
        self.assertEqual(inverter["battery_voltage"], 26.0)
        self.assertEqual(inverter["battery_soc"], 75)

    def test_inverter_and_charging_scenarios(self):
        inv = build_dev_environment("inverter", fixed_clock(T0)).dess.inverter_snapshot()
        self.assertEqual((inv["working_mode"], inv["output_priority"]), ("Invert Mode", "SBU"))
        chg = build_dev_environment("charging", fixed_clock(T0)).dess.inverter_snapshot()
        self.assertEqual((chg["charger_priority"], chg["output_priority"]), ("Solar and utility", "Utility"))

    def test_timestamps_follow_the_clock(self):
        for instant in (T0, T0 + timedelta(days=400)):
            env = build_dev_environment("stale", fixed_clock(instant))
            received = datetime.fromisoformat(env.dess.inverter_snapshot()["received_at"])
            self.assertEqual(instant - received, timedelta(minutes=50))

    def test_disconnected_has_no_dess_data(self):
        env = build_dev_environment("disconnected", fixed_clock(T0))
        self.assertIsNone(env.dess.inverter_snapshot())
        self.assertEqual(env.dess.winter_diagnostics().status, "no_observation")

    def test_uncertain_settings_are_unverified(self):
        coord = build_dev_environment("uncertain", fixed_clock(T0)).dess.winter_diagnostics().coordination
        self.assertEqual(coord["output_priority_quality"], "unverified")
        self.assertEqual(coord["loop_output_readback"], "UNVERIFIED")

    def test_coordination_disabled(self):
        env = build_dev_environment("coordination-disabled", fixed_clock(T0))
        self.assertFalse(env.dess.inverter_snapshot()["coordination_attached"])
        self.assertEqual(env.dess.winter_diagnostics().coordination["loop_sbu_trial_authorization"], "DISABLED")

    def test_trial_failed_sag_return_and_cooldown(self):
        env = build_dev_environment("trial-failed", fixed_clock(T0))
        coord = env.dess.winter_diagnostics().coordination
        self.assertEqual(coord["loop_transition_reason"], "SBU_TRIAL_FAILED_VOLTAGE_SAG")
        self.assertTrue(coord["loop_lockout_active"])
        self.assertEqual(env.dess.inverter_snapshot()["working_mode"], "Line Mode")
        rows = asyncio.run(env.queries.charge_history(None, T0 - timedelta(hours=2), T0))
        trial = [r for r in rows if r["working_mode"] == "Invert Mode"]
        self.assertTrue(trial)
        self.assertLess(min(r["battery_voltage"] for r in trial), 24.6)
        events = asyncio.run(env.queries.operational_events(None))
        self.assertEqual([e["to_mode"] for e in events[:2]], ["Line Mode", "Invert Mode"])

    def test_history_is_bounded(self):
        env = build_dev_environment("normal", fixed_clock(T0))
        rows = asyncio.run(env.queries.charge_history(None, T0 - timedelta(days=365), T0))
        self.assertLessEqual(len(rows), 7 * 24 * 12 + 1)
        self.assertLessEqual(len(asyncio.run(env.queries.telemetry_events(None))), 100)

    def test_database_unavailable_raises(self):
        env = build_dev_environment("database-unavailable", fixed_clock(T0))
        with self.assertRaises(FixtureDatabaseUnavailable):
            asyncio.run(env.queries.charts_inverter(None, "24"))

    def test_tuya_offline_devices_unavailable(self):
        env = build_dev_environment("tuya-offline", fixed_clock(T0))
        self.assertTrue(all(not d.available for d in env.tuya.devices()))
        self.assertTrue(all(s["status"] == "unavailable" for s in env.tuya.sensors()))

    def test_fixture_sources_disable_writes_and_never_name_a_real_database(self):
        sources = build_dev_environment("normal", fixed_clock(T0)).data_sources()
        self.assertFalse(sources.writes_enabled)
        self.assertTrue(sources.database_url().startswith("fixture://"))


@unittest.skipUnless(_WEB_STACK, "fastapi/uvicorn/argon2 not installed")
class DevServerSafetyTests(unittest.TestCase):
    """Run the real app over HTTP for every scenario under a network guard."""

    def setUp(self):
        self._cwd = os.getcwd()
        os.chdir(REPO_ROOT)

    def tearDown(self):
        os.chdir(self._cwd)

    def test_all_scenarios_serve_reads_deny_writes_and_make_no_external_calls(self):
        from app.device_initializer import DeviceInitializer
        from tests.dev_web_support import DevServer, Session, network_guard

        def forbidden(*_a, **_k):
            raise AssertionError("configuration/hardware write attempted")

        with network_guard() as attempts, \
                patch.dict(os.environ, {"DATABASE_URL": "postgresql://must-not-be-used.invalid/db"}), \
                patch.object(DeviceInitializer, "write_charge_policy_config", side_effect=forbidden), \
                patch.object(DeviceInitializer, "_write_config_section", side_effect=forbidden, create=True), \
                patch.object(DeviceInitializer, "read_devices_config", side_effect=forbidden), \
                patch.object(DeviceInitializer, "read_charge_policy_config", side_effect=forbidden):
            for scenario in SCENARIOS:
                with self.subTest(scenario=scenario), DevServer(scenario) as server:
                    client = Session(server.base_url)
                    self.assertEqual(client.get("/api/thresholds")[0], 401)
                    self.assertEqual(client.login(DEV_USERNAME, DEV_PASSWORD), 303)
                    for path in READ_PATHS:
                        status, _, _ = client.get(path)
                        expected = (500, 503) if (scenario == "database-unavailable" and path.startswith("/api/")) else ()
                        self.assertTrue(status == 200 or status in expected,
                                        f"{scenario} {path} -> {status}")
                    state = json.loads(client.get("/control/state")[2])
                    self.assertIsInstance(state, dict)
                    for method, path, body in WRITE_REQUESTS:
                        status, _, _ = client.request(method, path, body, {"Content-Type": "application/json"})
                        self.assertEqual(status, 403, f"{scenario} {method} {path}")
                    env = server.app.state.dev_environment
                    self.assertNotIn("_tuya_ctrl", env.state)
                    self.assertFalse(any(k.startswith("device_override_") for k in env.state))
                    self.assertEqual(client.request("POST", "/logout", b"")[0] in (303, 200, 403), True)
        self.assertEqual(attempts, [], f"external network attempts: {attempts}")

    def test_wrong_password_is_rejected(self):
        from tests.dev_web_support import DevServer, Session

        with DevServer("normal") as server:
            client = Session(server.base_url)
            client.login(DEV_USERNAME, "wrong")
            self.assertEqual(client.get("/api/thresholds")[0], 401)


@unittest.skipUnless(_WEB_STACK, "fastapi/uvicorn/argon2 not installed")
class ProcessIsolationTests(unittest.TestCase):
    def test_fresh_process_never_imports_runtime_or_device_clients(self):
        code = textwrap.dedent("""
            import json, sys
            from scripts.dev_web import build_dev_app
            from tests.dev_web_support import DevServer, Session, network_guard
            with network_guard() as attempts:
                with DevServer("normal") as server:
                    client = Session(server.base_url)
                    client.login("dev", "dev-local-only")
                    for p in ("/", "/control/state", "/api/charge/history?days=1", "/api/inverter/events",
                              "/api/thresholds", "/api/controls/decisions"):
                        client.get(p)
            banned = sorted(m for m in sys.modules if m == "run" or m.split(".")[0] in (
                "tuya_connector", "tuya_iot", "tinytuya", "paho", "python_weather", "aiohttp")
                or m in ("app.tuya", "app.service", "app.dess_client", "app.inverter_controller"))
            print(json.dumps({"attempts": [repr(a) for a in attempts], "banned": banned}))
        """)
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "TMPDIR")}
        env["DATABASE_URL"] = "postgresql://must-not-be-used.invalid/db"
        result = subprocess.run([sys.executable, "-c", code], check=False, cwd=REPO_ROOT, env=env,
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertEqual(report["attempts"], [])
        self.assertEqual(report["banned"], [])


if __name__ == "__main__":
    unittest.main()
