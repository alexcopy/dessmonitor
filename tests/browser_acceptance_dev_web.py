"""Playwright browser acceptance tests against the local fixture web host.

local-development-only synthetic-fixtures real-routes real-templates
no-hardware no-database screenshots-under-artifacts

Not collected by ``python -m unittest discover`` (file name does not match
``test_*.py``) because it needs Playwright and a browser. Run it with::

    scripts/dev_browser_acceptance.sh
    # or: .venv-devweb/bin/python -m unittest tests.browser_acceptance_dev_web -v

Browser selection: ``DEV_BROWSER_CHANNEL`` (default ``chrome`` when Google
Chrome is installed, else Playwright's bundled Chromium).
Screenshots: ``artifacts/browser-acceptance/`` (override with
``BROWSER_ACCEPTANCE_DIR``).

These tests validate the web UI against SIMULATED data only. They do not
validate real DESS, Tuya, database or inverter hardware integration.
"""

from __future__ import annotations

import os
import re
import shutil
import unittest
from pathlib import Path
from typing import Any, ClassVar

REPO_ROOT = Path(__file__).resolve().parent.parent
ARTIFACT_DIR = Path(os.environ.get("BROWSER_ACCEPTANCE_DIR", REPO_ROOT / "artifacts" / "browser-acceptance"))

try:
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import expect, sync_playwright
    _PLAYWRIGHT = True
except ImportError:  # pragma: no cover
    _PLAYWRIGHT = False

from scripts.dev_web import DEV_PASSWORD, DEV_USERNAME

VIEWPORTS = {
    "desktop-1440": {"width": 1440, "height": 900},
    "tablet-768": {"width": 768, "height": 1024},
    "mobile-390": {"width": 390, "height": 844},
}

PAGES = {
    "dashboard": ("/", "Dashboard"),
    "controls": ("/controls", "Controls"),
    "log": ("/controls/decisions", "Log"),
    "analytics": ("/analytics", "Analytics"),
}

#: Console noise that is not an application defect.
_IGNORED_CONSOLE = (re.compile(r"favicon"),)


def _browser_channel() -> str | None:
    channel = os.environ.get("DEV_BROWSER_CHANNEL")
    if channel is not None:
        return channel or None
    chrome = Path("/Applications/Google Chrome.app")
    return "chrome" if chrome.exists() or shutil.which("google-chrome") else None


@unittest.skipUnless(_PLAYWRIGHT, "playwright not installed (use scripts/dev_browser_acceptance.sh)")
class BrowserAcceptanceBase(unittest.TestCase):
    scenario = "normal"

    @classmethod
    def setUpClass(cls) -> None:
        from tests.dev_web_support import DevServer

        cls._cwd = os.getcwd()
        os.chdir(REPO_ROOT)
        ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
        cls.server = DevServer(cls.scenario).start()
        cls.pw = sync_playwright().start()
        try:
            cls.browser = cls.pw.chromium.launch(channel=_browser_channel())
        except PlaywrightError:
            cls.browser = cls.pw.chromium.launch()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.browser.close()
        cls.pw.stop()
        cls.server.stop()
        os.chdir(cls._cwd)

    # -- helpers ------------------------------------------------------------

    def new_page(self, viewport: str = "desktop-1440") -> Any:
        context = self.browser.new_context(viewport=VIEWPORTS[viewport])
        self.addCleanup(context.close)
        page = context.new_page()
        page.set_default_timeout(15000)
        page.problems = []  # type: ignore[attr-defined]
        external: list[str] = []
        page.external_requests = external  # type: ignore[attr-defined]

        def on_console(msg: Any) -> None:
            if msg.type == "error" and not any(p.search(msg.text) for p in _IGNORED_CONSOLE):
                page.problems.append(f"console: {msg.text}")

        page.on("console", on_console)
        page.on("pageerror", lambda exc: page.problems.append(f"pageerror: {exc}"))

        def route(route_: Any) -> None:
            url = route_.request.url
            if url.startswith((self.server.base_url, "data:", "blob:")):
                route_.continue_()
            else:
                external.append(url)
                route_.abort()

        context.route("**/*", route)
        self.login(page)
        return page

    def login(self, page: Any) -> None:
        page.goto(self.server.base_url + "/login")
        page.fill("input[name=username]", DEV_USERNAME)
        page.fill("input[name=password]", DEV_PASSWORD)
        page.click("button[type=submit]")
        page.wait_for_load_state("networkidle")
        self.assertFalse(page.url.endswith("/login"), "synthetic login failed")

    def open(self, page: Any, name: str) -> None:
        path, _label = PAGES[name]
        page.goto(self.server.base_url + path)
        page.wait_for_load_state("load")
        try:
            page.wait_for_load_state("networkidle", timeout=5000)
        except PlaywrightError:
            pass  # pages poll periodically; data has been requested by now
        page.wait_for_timeout(600)  # charts animate after data arrives

    def shot(self, page: Any, name: str) -> Path:
        path = ARTIFACT_DIR / f"{name}.png"
        page.screenshot(path=str(path), full_page=True)
        return path

    def text(self, page: Any) -> str:
        return " ".join(page.inner_text("body").split())

    def assert_no_horizontal_overflow(self, page: Any, label: str) -> None:
        scroll, client = page.evaluate(
            "[document.documentElement.scrollWidth, document.documentElement.clientWidth]")
        self.assertLessEqual(scroll, client + 1, f"{label}: horizontal page overflow {scroll}px > {client}px")

    def assert_clean(self, page: Any, label: str) -> None:
        self.assertEqual(page.problems, [], f"{label}: browser errors")
        self.assertEqual(page.external_requests, [], f"{label}: non-local requests")


class NormalScenarioAcceptance(BrowserAcceptanceBase):
    scenario = "normal"

    def test_strict_csp_and_log_stylesheet(self) -> None:
        page = self.new_page()
        response = page.goto(self.server.base_url + "/controls/decisions")
        self.assertEqual(response.status, 200)
        csp = response.headers.get("content-security-policy", "")
        self.assertIn("style-src 'self'", csp)
        self.assertNotIn("unsafe-inline", csp)
        css = page.request.get(self.server.base_url + "/static/adaptive_decisions.css")
        self.assertEqual(css.status, 200)
        self.assertGreater(len(css.text()), 1000)
        page.wait_for_timeout(1000)
        self.assert_clean(page, "Log CSP and stylesheet")

    def test_navigation_health_on_all_pages(self) -> None:
        for viewport in ("mobile-390", "desktop-1440"):
            for name in PAGES:
                for scenario, expected in (("normal", "API OK"), ("stale", "Inverter telemetry stale"),
                                           ("offline", "Device communication degraded"),
                                           ("blocked", "Safety blocked"), ("unavailable", "API unavailable")):
                    with self.subTest(viewport=viewport, page=name, scenario=scenario):
                        page = self.new_page(viewport)
                        calls = []
                        def intercept(route: Any) -> None:
                            calls.append(route.request.url)
                            if scenario == "unavailable":
                                route.fulfill(status=503, body="unavailable")
                                return
                            response = route.fetch()
                            data = response.json()
                            snapshot = data["snapshot"]
                            if scenario == "stale":
                                snapshot["inverter"][0]["received_at"] = "2000-01-01T00:00:00Z"
                                snapshot["inverter"][0]["observed_at"] = None
                            elif scenario == "offline":
                                snapshot["loads"][0]["communication_status"] = "offline"
                            elif scenario == "blocked":
                                snapshot["warnings"].append("safety-gate-blocked")
                            route.fulfill(response=response, json=data)
                        page.route("**/control/state", intercept)
                        page.goto(self.server.base_url + PAGES[name][0], wait_until="load")
                        expect(page.locator("#nav-status-badge")).to_have_text(expected)
                        if scenario == "normal":
                            self.assertIn("not attached", page.locator("#nav-status-badge").get_attribute("title"))
                        if name == "dashboard":
                            self.assertEqual(len(calls), 1, "Dashboard must use its existing poll")
                        self.assertFalse(any("Content Security Policy" in error for error in page.problems), page.problems)
                        page.context.close()

    def test_every_page_at_every_viewport(self) -> None:
        for viewport in VIEWPORTS:
            page = self.new_page(viewport)
            for name in PAGES:
                with self.subTest(page=name, viewport=viewport):
                    self.open(page, name)
                    self.assertIn("dessmonitor", page.title())
                    self.assert_no_horizontal_overflow(page, f"{name}@{viewport}")
                    self.shot(page, f"normal_{name}_{viewport}")
            self.assert_clean(page, viewport)

    def test_dashboard_mode_visibility_and_freshness(self) -> None:
        page = self.new_page()
        self.open(page, "dashboard")
        body = self.text(page)
        for expected in ("Mains", "Utility", "Solar only", "26.0 V", "receipt fresh",
                         "Verified setting readback", "SBU trials OFF"):
            self.assertIn(expected, body)
        # Loads and sensor come from the fake Tuya provider through the real read model.
        for expected in ("Boiler", "Pond pump", "Garden lights", "7.4"):
            self.assertIn(expected, body)
        self.assert_clean(page, "dashboard")

    def test_controls_graphs_and_transitions(self) -> None:
        page = self.new_page()
        self.open(page, "controls")
        body = self.text(page)
        self.assertIn("Solar only", body)
        self.assertIn("Line Mode", body)
        self.assertRegex(body, r"Invert Mode → Line Mode|Invert Mode -> Line Mode")
        self.assertGreaterEqual(page.locator("canvas").count(), 2, "controls charts not rendered")
        for range_label in ("48h", "7d"):
            page.get_by_role("button", name=range_label).first.click()
            page.wait_for_load_state("networkidle")
        self.assert_clean(page, "controls")

    def test_log_operational_events(self) -> None:
        page = self.new_page()
        self.open(page, "log")
        body = self.text(page)
        self.assertIn("Operational Log", body)
        self.assertIn("Observed inverter mode change", body)
        page.get_by_text("Battery Learning").first.click()
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(300)
        self.shot(page, "normal_log_battery-learning-expanded_desktop-1440")
        self.assert_clean(page, "log")

    def test_analytics_graphs(self) -> None:
        page = self.new_page()
        self.open(page, "analytics")
        self.assertGreaterEqual(page.locator("canvas").count(), 5, "analytics charts not rendered")
        body = self.text(page)
        self.assertIn("Water heater (synthetic)", body)   # thresholds table from the fake Tuya devices
        self.assertIn("TOTAL 30d", body)                  # energy-meter and daily-balance tables
        self.assert_clean(page, "analytics")

    def test_navigation_desktop_and_mobile(self) -> None:
        page = self.new_page("desktop-1440")
        self.open(page, "dashboard")
        for name, (path, label) in PAGES.items():
            page.locator(f"#navLinks a[href='{path}']").click()
            page.wait_for_load_state("load")
            self.assertEqual(page.url, self.server.base_url + path, name)
            expect(page.locator(f"#navLinks a[href='{path}']")).to_contain_text(label)
        mobile = self.new_page("mobile-390")
        self.open(mobile, "dashboard")
        self.assertTrue(mobile.is_visible("#navHamburger"))
        self.assertFalse(mobile.is_visible("#navLinks a[href='/controls']"))
        mobile.click("#navHamburger")
        expect(mobile.locator("#navLinks a[href='/controls']")).to_be_visible()
        self.shot(mobile, "normal_nav-menu-open_mobile-390")
        mobile.locator("#navLinks a[href='/controls']").click()
        mobile.wait_for_load_state("load")
        self.assertTrue(mobile.url.endswith("/controls"))

    # -- defect regressions (operator UI defect pass) --------------------------

    def test_defect2_health_labels_replace_raw_degraded_code(self) -> None:
        page = self.new_page()
        self.open(page, "dashboard")
        body = self.text(page)
        self.assertNotIn("control-state-snapshot-degraded", body)
        self.assertNotIn("missing-policy-decision", body)
        expect(page.locator("#nav-status-badge")).to_have_text("API OK")
        lines = page.locator("#warnings-body .dm-health-line")
        expect(lines).to_have_count(3)
        expect(lines.nth(0)).to_contain_text("Inverter telemetry: current")
        expect(lines.nth(1)).to_contain_text("Device communication: all 4 devices reporting")
        expect(lines.nth(2)).to_contain_text("Control pipeline: not attached")
        self.assert_clean(page, "dashboard health")

    def test_defect5_water_temperature_summary_matches_panel(self) -> None:
        for viewport in VIEWPORTS:
            page = self.new_page(viewport)
            self.open(page, "dashboard")
            summary = page.locator("#mini-watertemp").inner_text().strip()
            marked = page.locator('#sensors-panel [data-summary-source="water-temperature"]')
            expect(marked).to_have_count(1)
            panel_value = " ".join(marked.locator(".dm-sensor-val").inner_text().split()).replace(" ", "")
            self.assertEqual(summary, "7.4°C", viewport)
            self.assertEqual(panel_value, summary, viewport)
            expect(marked).to_contain_text("Pond water")      # fresh valid probe wins over the cached tank probe

    def test_defect3_soc_chart_plots_reported_soc(self) -> None:
        page = self.new_page()
        self.open(page, "analytics")
        expect(page.locator("text=Battery SOC (%)")).to_have_count(1)
        chart = page.evaluate("""() => { const c = window._charts && window._charts.battSocChart;
            return c ? {label: c.data.datasets[0].label, data: c.data.datasets[0].data,
                        min: c.options.scales.y.min, max: c.options.scales.y.max} : null; }""")
        self.assertIsNotNone(chart, "SOC chart not rendered")
        api = page.evaluate("async () => (await (await fetch('/api/charts/inverter?hours=24')).json()).data")
        self.assertEqual(chart["label"], "Battery SOC (%)")
        self.assertEqual(chart["data"], [p["battery_soc"] for p in api])
        self.assertNotEqual(chart["data"], [p["battery_voltage"] for p in api])
        self.assertEqual((chart["min"], chart["max"]), (0, 100))
        self.assert_clean(page, "analytics soc")

    def test_defect4_export_is_complete_json_with_matching_length(self) -> None:
        page = self.new_page()
        self.open(page, "log")
        result = page.evaluate("""async () => { const r = await fetch('/api/controls/decisions/export?days=1');
            const text = await r.text();
            return {status: r.status, length: r.headers.get('content-length'), size: new Blob([text]).size,
                    disposition: r.headers.get('content-disposition'),
                    count: JSON.parse(text).decisions.length}; }""")
        self.assertEqual(result["status"], 200)
        self.assertEqual(int(result["length"]), result["size"])
        self.assertIn("attachment", result["disposition"])
        self.assertGreater(result["count"], 0)

    def test_device_control_is_denied_in_dev_mode(self) -> None:
        page = self.new_page()
        self.open(page, "dashboard")
        status = page.evaluate("""async () => (await fetch('/api/device/dev-load-boiler/control', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({action: 'on', mode: 'once'})})).status""")
        self.assertEqual(status, 403)
        page.problems.clear()


class _FailureScenario(BrowserAcceptanceBase):
    expected: ClassVar[dict[str, tuple[str, ...]]] = {}
    pages: tuple[str, ...] = ("dashboard",)
    #: Patterns expected inside the expanded Controls "advanced coordination diagnostics" panel.
    coordination_expected: tuple[str, ...] = ()

    def test_coordination_diagnostics_panel(self) -> None:
        if not self.coordination_expected:
            self.skipTest("no coordination expectations for this scenario")
        page = self.new_page()
        self.open(page, "controls")
        page.get_by_text("Advanced inverter coordination diagnostics").first.click()
        page.wait_for_timeout(400)
        panel = " ".join(page.locator("details").first.inner_text().split())
        for pattern in self.coordination_expected:
            self.assertRegex(panel, pattern, f"{self.scenario}: coordination panel")
        self.assertRegex(panel, r"SHADOW ONLY|Shadow-only")
        self.shot(page, f"{self.scenario}_controls-coordination-expanded_desktop-1440")

    def test_failure_state_is_visible(self) -> None:
        for viewport in VIEWPORTS:
            page = self.new_page(viewport)
            for name in self.pages:
                with self.subTest(page=name, viewport=viewport):
                    self.open(page, name)
                    self.assert_no_horizontal_overflow(page, f"{self.scenario}/{name}@{viewport}")
                    self.shot(page, f"{self.scenario}_{name}_{viewport}")
                    if viewport == "desktop-1440":
                        body = self.text(page)
                        for pattern in self.expected.get(name, ()):
                            self.assertRegex(body, pattern, f"{self.scenario}/{name}")
            self.assertEqual(page.external_requests, [])
            self.assertEqual([p for p in page.problems if p.startswith("pageerror")], [],
                             f"{self.scenario}@{viewport}: uncaught page errors")


class StaleScenario(_FailureScenario):
    scenario = "stale"
    pages = ("dashboard", "controls")
    expected: ClassVar[dict[str, tuple[str, ...]]] = {"dashboard": (r"\(stale\)|STALE",)}


class DisconnectedScenario(_FailureScenario):
    scenario = "disconnected"
    pages = ("dashboard", "controls", "log")
    expected: ClassVar[dict[str, tuple[str, ...]]] = {"dashboard": (r"N/A", r"No reported value")}

    def test_defect2_missing_inverter_data_is_not_softened(self) -> None:
        page = self.new_page()
        self.open(page, "dashboard")
        expect(page.locator("#nav-status-badge")).to_have_text("Inverter telemetry stale")
        expect(page.locator('#warnings-body [data-health="inverter"]')).to_contain_text("unavailable")


class UncertainScenario(_FailureScenario):
    scenario = "uncertain"
    coordination_expected = (r"UNKNOWN_PENDING", r"UNVERIFIED", r"unverified")
    expected: ClassVar[dict[str, tuple[str, ...]]] = {"dashboard": (r"not a verified readback",)}


class CoordinationDisabledScenario(_FailureScenario):
    scenario = "coordination-disabled"
    coordination_expected = (r"UNCOMMISSIONED", r"SBU trial DISABLED")
    pages = ("dashboard", "controls")
    expected: ClassVar[dict[str, tuple[str, ...]]] = {"dashboard": (r"(?i)automatic sbu",)}


class TrialFailedScenario(_FailureScenario):
    scenario = "trial-failed"
    coordination_expected = (r"LOCKOUT", r"SBU_TRIAL_FAILED_VOLTAGE_SAG",
                             r"LOOP LOCKOUT ACTIVE until", r"failures 1")
    pages = ("dashboard", "controls", "log")
    expected: ClassVar[dict[str, tuple[str, ...]]] = {"controls": (r"Invert Mode → Line Mode",),
                "log": (r"Observed inverter mode change",)}


class DatabaseUnavailableScenario(_FailureScenario):
    scenario = "database-unavailable"
    pages = ("dashboard", "controls", "log", "analytics")
    expected: ClassVar[dict[str, tuple[str, ...]]] = {"dashboard": (r"Mains", r"Utility"),
                                                      "analytics": (r"SOC history unavailable",)}

    def test_defect4_export_fails_cleanly_without_a_download(self) -> None:
        page = self.new_page()
        self.open(page, "log")
        result = page.evaluate("""async () => { const r = await fetch('/api/controls/decisions/export?days=7');
            return {status: r.status, disposition: r.headers.get('content-disposition'),
                    body: await r.json()}; }""")
        self.assertEqual(result["status"], 503)
        self.assertIsNone(result["disposition"])
        self.assertIn("no export was produced", result["body"]["detail"])


class TuyaOfflineScenario(_FailureScenario):
    scenario = "tuya-offline"
    expected: ClassVar[dict[str, tuple[str, ...]]] = {"dashboard": (r"OFFLINE", r"last known ON")}

    def test_defect1_offline_loads_are_not_shown_as_on(self) -> None:
        for viewport in VIEWPORTS:
            page = self.new_page(viewport)
            self.open(page, "dashboard")
            body = page.locator("#loads-table-body")
            expect(body.locator(".dm-state-on")).to_have_count(0)
            # Offline loads stay visible in the default active-only view.
            expect(body.locator("tr:visible .dm-state-unknown")).to_have_count(4)
            expect(body.locator(".dm-last-known").first).to_contain_text("last known ON")
            expect(page.locator("#loads-on-badge")).to_have_text("0 ON")
            expect(page.locator("#loads-unknown-badge")).to_have_text("4 UNK")
            expect(page.locator("#mini-loads")).to_have_text("0 / 4")
            expect(page.locator("#total-load-watts")).to_have_text("0 W")
            expect(page.locator("#nav-status-badge")).to_have_text("Device communication degraded")
            expect(page.locator('#warnings-body [data-health="devices"]')).to_contain_text("4 offline")
            self.shot(page, f"tuya-offline_dashboard-loads_{viewport}")


if __name__ == "__main__":
    unittest.main()
