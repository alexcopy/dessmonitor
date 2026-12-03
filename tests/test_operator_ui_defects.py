"""Server-side regressions for the operator UI defect pass.

offline-load-contract reported-soc-only analytics-table-scroll no-hardware
"""

import json
import os
import re
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app import web_queries, web_routes
from app.devices.device_observation import (
    DeviceObservationState,
    ObservationValue,
    make_observation_on,
)
from app.devices.relay_channel_device import RelayChannelDevice
from app.web_runtime_integration import build_runtime_read_model

ROOT = Path(__file__).resolve().parent.parent


def _device(**overrides):
    fields = {'id': 'dev-1', 'name': 'Boiler', 'desc': 'Water heater', 'tuya_device_id': 'synthetic-1',
                  'device_type': 'switch', 'available': True, 'min_volt': 25.0, 'max_volt': 26.0, 'priority': 1,
                  'control_key': 'switch_1', 'load_in_wt': 1500, 'communication_status': 'online'}
    fields.update(overrides)
    return RelayChannelDevice(**fields)


class OfflineLoadContractTests(unittest.TestCase):
    """The read model must expose what the dashboard needs to refuse a green ON."""

    def test_offline_device_with_cached_on_is_flagged_unavailable_and_offline(self):
        now = datetime.now(UTC)
        device = _device(available=False, communication_status='offline', observation=DeviceObservationState(
            observed_state=ObservationValue.ON, observed_at=now - timedelta(minutes=25), observation_source='tuya'))
        load = build_runtime_read_model([device])['loads'][0]
        self.assertTrue(load['currently_on'], 'last known state is preserved for the UI')
        self.assertEqual(load['observed_at'], device.observation.observed_at.isoformat())
        self.assertEqual(load['status'], 'unavailable')
        self.assertEqual(load['freshness'], 'unavailable')
        self.assertEqual(load['communication_status'], 'offline')

    def test_communicating_device_with_fresh_observation_stays_on(self):
        device = _device(observation=make_observation_on(source='tuya', observed_at=datetime.now(UTC)))
        load = build_runtime_read_model([device])['loads'][0]
        self.assertEqual((load['currently_on'], load['freshness'], load['communication_status']),
                         (True, 'fresh', 'online'))


class ReportedSocChartTests(unittest.IsolatedAsyncioTestCase):
    async def test_chart_api_returns_reported_soc_and_keeps_missing_soc_null(self):
        routes = {r.path: r.endpoint for r in web_routes.create_auth_router(None, None).routes}
        stamp = datetime(2026, 12, 3, 10, tzinfo=UTC)
        rows = [{'time': stamp, 'pv_power_w': 100, 'battery_voltage': 26.1, 'battery_soc': 74,
                 'output_power_w': 400, 'working_mode': 'Line Mode'},
                {'time': stamp + timedelta(minutes=5), 'pv_power_w': 90, 'battery_voltage': 25.9,
                 'battery_soc': None, 'output_power_w': 380, 'working_mode': 'Line Mode'}]
        with patch.object(web_routes, '_check_auth', return_value=(True, 'u')), \
                patch.dict(os.environ, {'DATABASE_URL': 'synthetic'}), \
                patch.object(web_queries, 'charts_inverter', new=AsyncMock(return_value=rows)):
            response = await routes['/api/charts/inverter'](object())
        data = json.loads(response.body)['data']
        self.assertEqual([p['battery_soc'] for p in data], [74, None], 'SOC never derived from voltage')

    def test_query_selects_reported_soc_column(self):
        source = (ROOT / 'app/web_queries.py').read_text()
        query = re.search(r'async def charts_inverter.*?"""(.*?)"""', source, re.DOTALL).group(1)
        self.assertIn('battery_soc', query)

    def test_soc_card_plots_soc_not_voltage(self):
        html = (ROOT / 'app/web/templates/analytics.html').read_text()
        js = (ROOT / 'app/web/static/analytics.js').read_text()
        self.assertIn('id="battSocChart"', html)
        self.assertNotIn('battVoltChart', html + js)
        soc_fn = re.search(r'function socSeries.*?\n    }\n', js, re.DOTALL).group(0)
        self.assertIn('battery_soc', soc_fn)
        self.assertNotIn('battery_voltage', soc_fn)


class AnalyticsTableOverflowTests(unittest.TestCase):
    def test_every_analytics_table_is_inside_a_horizontal_scroll_container(self):
        html = (ROOT / 'app/web/templates/analytics.html').read_text()
        tables = len(re.findall(r'<table\b', html))
        wrapped = len(re.findall(r'<div class="dm-table-scroll(?:-x)?"[^>]*>\s*<table\b', html))
        self.assertEqual(wrapped, tables)
        css = (ROOT / 'app/web/static/dashboard.css').read_text()
        self.assertRegex(css, r'\.dm-table-scroll-x \{[^}]*overflow-x: auto')


if __name__ == '__main__':
    unittest.main()
