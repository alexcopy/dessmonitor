"""Task 0087 fake-only sequence and restart checks; no live DESS access."""

import asyncio
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from app.control.easun_live_output_transport import CatalogueRead, ChargerSettingRead, SettingRead
from app.control.easun_utility_hold import SeasonalUtilityExecutor, UtilityHoldAuthorization
from app.control.runtime_utility_hold import RuntimeUtilityHold
from app.device_initializer import DeviceInitializer
from app.service.battery_charge_controller import BatteryChargeController


CATALOGUE = {"id": "los_output_source_priority", "item": [
    {"key": "0", "val": "Utility"}, {"key": "1", "val": "Solar"}, {"key": "2", "val": "SBU"},
]}
NOW = datetime(2026, 12, 10, 3, tzinfo=timezone.utc)


class Journal:
    def __init__(self, row=None):
        self.row = row
        self.rows = {}
        self.events = []
        self.locked = False

    async def acquire(self):
        if self.locked:
            return False
        self.locked = True
        return True

    async def release(self):
        self.locked = False

    async def available(self):
        return None

    async def unresolved(self):
        return any(item["status"] != "VERIFIED" for item in self.rows.values())

    async def find_by_command_key(self, key):
        return next((item for item in self.rows.values() if item["command_key"] == key), None)

    async def intent(self, ident, field, old, new, key):
        self.rows[ident] = {"id": ident, "field": field, "old_value": old,
                            "new_value": new, "command_key": key, "status": "INTENT"}

    async def record_observation(self, event_id, command_id, kind, value):
        self.events.append((event_id, command_id, kind, value))

    async def finish(self, ident, status):
        self.rows[ident]["status"] = status

    async def load_recovery_session(self, digest):
        return self.row

    async def save_recovery_session(self, digest, session_id, phase, payload):
        self.row = {"state_version": 1, "session_id": session_id, "phase": phase, "payload": payload}


class FakeTransport:
    def __init__(self, api_or_events, *, enabled=None):
        self.events = api_or_events if isinstance(api_or_events, list) else []
        self.priority = "SBU"
        self.charger_mode = "Solar and mains"
        self.catalogue_at = NOW

    async def read_catalogue(self):
        return CatalogueRead(CATALOGUE, NOW)

    async def read_setting(self):
        self.events.append("read_output:" + self.priority)
        return SettingRead(self.priority, NOW)

    async def write_output_priority(self, key):
        self.events.append("write_output:" + key)
        self.priority = "Utility"

    async def read_charger_setting(self):
        self.events.append("read_charger:" + self.charger_mode)
        return ChargerSettingRead(self.charger_mode, NOW)


def utility_auth():
    return UtilityHoldAuthorization(True, 24, True, True, True, True, True, "device-digest")


class Task0087CycleTests(unittest.TestCase):
    def test_runtime_persists_utility_verified_session_and_deduplicates(self):
        events = []
        journal = Journal()
        api = SimpleNamespace(pn="pn", dev_code="code", dev_addr=1, sn="sn", _do_api_request=None)
        with patch("app.control.runtime_utility_hold.LiveDessTransport", FakeTransport), \
             patch("app.control.runtime_utility_hold.SeasonalUtilityExecutor",
                   side_effect=lambda journal, transport, auth: SeasonalUtilityExecutor(
                       journal, transport, auth, clock=lambda: NOW)):
            runtime = RuntimeUtilityHold(api, journal, utility_auth())
            first = asyncio.run(runtime.prepare_seasonal_charge(
                session_id="synthetic-seasonal-session", seasonal_request=True))
            second = asyncio.run(runtime.prepare_seasonal_charge(
                session_id="synthetic-seasonal-session", seasonal_request=True))
        self.assertTrue(first, getattr(runtime, "_seasonal_status", None))
        self.assertTrue(second)
        self.assertEqual(journal.row["phase"], "UTILITY_VERIFIED")
        self.assertEqual(runtime.transport.priority, "Utility")
        self.assertEqual(sum(event.startswith("write_output:") for event in runtime.transport.events), 1)

    def test_utility_readback_precedes_discretionary_charger_request(self):
        events = []
        transport = FakeTransport(events)
        journal = Journal()
        executor = SeasonalUtilityExecutor(journal, transport, utility_auth(), clock=lambda: NOW)

        async def authorize():
            result = await executor.establish_utility(session_id="synthetic-seasonal-session", seasonal_request=True)
            events.append("utility:" + result.status)
            return result.status == "VERIFIED"

        controller = BatteryChargeController(SimpleNamespace(), seasonal_utility_authorizer=authorize)
        controller._load_policy = lambda: None
        controller.policy = DeviceInitializer.normalize_charge_policy({})
        controller.state = "idle"
        controller._reconciled = True

        async def request_mode(desired, observed, actual, voltage, event):
            events.append("charger:" + desired)
            return desired

        controller._request_mode = request_mode
        state = {"battery_voltage": 25.0, "pv_total_power": 0, "charger_priority": "Solar only",
                 "sunrise_hour": 8, "sunset_hour": 16, "working_mode": "Line Mode"}
        with patch("app.service.battery_charge_controller.shared_state", state), \
             patch("app.service.battery_charge_controller.datetime") as dt:
            dt.now.return_value = datetime(2026, 12, 10, 3, 0)
            asyncio.run(controller.tick())

        self.assertLess(events.index("utility:VERIFIED"), events.index("charger:solar_and_mains"))
        self.assertEqual(transport.priority, "Utility")

    def test_repeat_charge_authorization_rechecks_utility_and_does_not_rewrite(self):
        api = SimpleNamespace(pn="pn", dev_code="code", dev_addr=1, sn="sn", _do_api_request=None)
        with patch("app.control.runtime_utility_hold.LiveDessTransport", FakeTransport), \
             patch("app.control.runtime_utility_hold.SeasonalUtilityExecutor",
                   side_effect=lambda journal, transport, auth: SeasonalUtilityExecutor(
                       journal, transport, auth, clock=lambda: NOW)):
            runtime = RuntimeUtilityHold(api, Journal(), utility_auth())
            self.assertTrue(asyncio.run(runtime.prepare_seasonal_charge(session_id="session")))
            self.assertTrue(asyncio.run(runtime.prepare_seasonal_charge(session_id="session")))
            runtime.transport.priority = "SBU"
            self.assertFalse(asyncio.run(runtime.prepare_seasonal_charge(session_id="session")))
            self.assertEqual(runtime._seasonal_status, "IDEMPOTENCY_OR_UNRESOLVED_INTENT")
            self.assertEqual(sum(event.startswith("write_output:") for event in runtime.transport.events), 1)

    def test_persisted_trial_lockout_is_never_overwritten_on_charge_request(self):
        api = SimpleNamespace(pn="pn", dev_code="code", dev_addr=1, sn="sn", _do_api_request=None)
        with patch("app.control.runtime_utility_hold.LiveDessTransport", FakeTransport), \
             patch("app.control.runtime_utility_hold.SeasonalUtilityExecutor",
                   side_effect=lambda journal, transport, auth: SeasonalUtilityExecutor(
                       journal, transport, auth, clock=lambda: NOW)):
            journal = Journal()
            runtime = RuntimeUtilityHold(api, journal, utility_auth())
            self.assertTrue(asyncio.run(runtime.prepare_seasonal_charge(session_id="session")))
            journal.row["phase"] = "FAILED_TRIAL_LOCKOUT"
            self.assertFalse(asyncio.run(runtime.prepare_seasonal_charge(session_id="session")))
            self.assertEqual(journal.row["phase"], "FAILED_TRIAL_LOCKOUT")
            restarted = RuntimeUtilityHold(api, journal, utility_auth())
            self.assertFalse(asyncio.run(restarted.prepare_seasonal_charge(session_id="session")))
            self.assertEqual(journal.row["phase"], "FAILED_TRIAL_LOCKOUT")
            self.assertFalse(any(event.startswith("write_output:") for event in restarted.transport.events))

    def test_latched_session_continues_after_0700_but_new_entry_does_not(self):
        events = []
        controller = BatteryChargeController(SimpleNamespace(), seasonal_utility_authorizer=lambda: events.append("authorized") or True)
        controller._load_policy = lambda: None
        controller.policy = DeviceInitializer.normalize_charge_policy({})
        controller.state = "long_night_topup"
        controller._reconciled = True

        async def request_mode(desired, observed, actual, voltage, event):
            events.append("charger:" + desired)
            return desired

        controller._request_mode = request_mode
        state = {"battery_voltage": 25.0, "pv_total_power": 0, "charger_priority": "Solar only",
                 "sunrise_hour": 8, "sunset_hour": 16, "working_mode": "Line Mode"}
        with patch("app.service.battery_charge_controller.shared_state", state), \
             patch("app.service.battery_charge_controller.datetime") as dt:
            dt.now.return_value = datetime(2026, 12, 10, 7, 30)
            asyncio.run(controller.tick())
        self.assertIn("charger:solar_and_mains", events)
        self.assertTrue(controller.policy["seasonal_topup"]["enabled"])

        events.clear()
        controller.state = "idle"
        with patch("app.service.battery_charge_controller.shared_state", state), \
             patch("app.service.battery_charge_controller.datetime") as dt:
            dt.now.return_value = datetime(2026, 12, 10, 7, 30)
            asyncio.run(controller.tick())
        self.assertNotIn("authorized", events)
        self.assertNotIn("charger:solar_and_mains", events)

    def test_emergency_charging_bypasses_discretionary_utility_gate(self):
        events = []
        def should_not_authorize():
            events.append("utility_gate_called")
            return False
        controller = BatteryChargeController(SimpleNamespace(), seasonal_utility_authorizer=should_not_authorize)
        controller._load_policy = lambda: None
        controller.policy = DeviceInitializer.normalize_charge_policy({})
        controller._reconciled = True

        async def request_mode(desired, observed, actual, voltage, event):
            events.append("charger:" + desired)
            return desired

        controller._request_mode = request_mode
        state = {"battery_voltage": 23.5, "pv_total_power": 0, "charger_priority": "Solar only",
                 "sunrise_hour": 8, "sunset_hour": 16, "working_mode": "Invert Mode"}
        with patch("app.service.battery_charge_controller.shared_state", state):
            asyncio.run(controller.tick())
        self.assertIn("charger:solar_and_mains", events)
        self.assertNotIn("utility_gate_called", events)

    def test_restart_reconciles_only_persisted_nonterminal_session(self):
        api = SimpleNamespace(pn="pn", dev_code="code", dev_addr=1, sn="sn", _do_api_request=None)
        row = {"state_version": 1, "session_id": "seasonal-test", "phase": "CHARGING", "payload": {}}
        runtime = RuntimeUtilityHold(api, Journal(row), utility_auth())
        session, status = asyncio.run(runtime.reconcile_seasonal_session())
        self.assertEqual(session, "seasonal-test")
        self.assertEqual(status, "RESTART_RECONCILED_CHARGING")

        blocked = RuntimeUtilityHold(api, Journal({"state_version": 1, "session_id": "x", "phase": "UNKNOWN", "payload": {}}), utility_auth())
        session, status = asyncio.run(blocked.reconcile_seasonal_session())
        self.assertIsNone(session)
        self.assertEqual(status, "RECOVERY_SESSION_UNKNOWN")

    def test_lifecycle_advances_only_on_charger_readback_and_idle_completion(self):
        class Diagnostics:
            def observe_coordination(self, *args, **kwargs):
                pass
            def update_coordination_status(self, **fields):
                self.status = fields
            async def execute_utility_hold(self, executor):
                return None

        api = SimpleNamespace(pn="pn", dev_code="code", dev_addr=1, sn="sn", _do_api_request=None)
        journal = Journal({"state_version": 1, "session_id": "session", "phase": "CHARGER_PENDING", "payload": {}})
        with patch("app.control.runtime_utility_hold.LiveDessTransport", FakeTransport), \
             patch("app.control.runtime_utility_hold.SeasonalUtilityExecutor",
                   side_effect=lambda journal, transport, auth: SeasonalUtilityExecutor(
                       journal, transport, auth, clock=lambda: NOW)):
            runtime = RuntimeUtilityHold(api, journal, utility_auth())
            runtime.transport.priority = "Utility"
            runtime._seasonal_session_id = "session"
            runtime._seasonal_status = "CHARGER_PENDING"
            diagnostics = Diagnostics()
            data = SimpleNamespace(charger_priority="Solar and mains", output_priority="Utility",
                                   working_state="Line Mode")
            asyncio.run(runtime.tick(diagnostics, data, received_at=NOW, evaluated_at=NOW,
                                     fingerprint="fp", policy_status={"state": "long_night_topup"}))
            self.assertEqual(journal.row["phase"], "CHARGING")
            self.assertEqual(runtime._seasonal_status, "CHARGER_READBACK_VERIFIED")
            runtime.transport.charger_mode = "Solar only"
            data.charger_priority = "Solar only"
            asyncio.run(runtime.tick(diagnostics, data, received_at=NOW, evaluated_at=NOW,
                                     fingerprint="fp2", policy_status={"state": "idle"}))
        self.assertEqual(journal.row["phase"], "COMPLETE")
        self.assertEqual(runtime._seasonal_status, "RECOVERY_COMPLETE")


if __name__ == "__main__":
    unittest.main()
