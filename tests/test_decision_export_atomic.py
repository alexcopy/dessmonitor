"""Decision export is atomic: no truncated JSON advertised as a successful download.

atomic-export bounded-spool size-cap time-bound database-failure-before-and-during
"""

import json
import unittest
from unittest.mock import patch

from app import web_queries, web_routes


def _entry(i):
    return {'entry': json.dumps({'evaluation_id': str(i), 'decision': 'HOLD', 'hardware_write_attempted': False,
                                 'reason_codes': ['SYNTHETIC'], 'configuration_secret': 'never-export'})}


class DecisionExportAtomicTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        routes = {r.path: r.endpoint for r in web_routes.create_auth_router(None, None).routes}
        self.export = routes['/api/controls/decisions/export']
        for patcher in (patch.object(web_routes, '_check_auth', return_value=(True, 'u')),
                        patch.dict('os.environ', {'DATABASE_URL': 'synthetic'})):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def run_export(self, stream, **kwargs):
        with patch.object(web_queries, 'stream_decisions', side_effect=stream):
            response = await self.export(object(), **kwargs)
            body = (b''.join([c async for c in response.body_iterator])
                    if hasattr(response, 'body_iterator') else response.body)
        return response, body

    async def test_success_is_complete_json_with_matching_content_length(self):
        async def stream(_url, _days):
            for i in range(250):
                yield _entry(i)
        response, body = await self.run_export(stream, days=2)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(int(response.headers['content-length']), len(body))
        self.assertIn('attachment', response.headers['content-disposition'])
        payload = json.loads(body)
        self.assertEqual(len(payload['decisions']), 250)
        self.assertNotIn(b'never-export', body)

    async def test_empty_journal_is_a_valid_empty_export(self):
        async def stream(_url, _days):
            return
            yield  # pragma: no cover
        response, body = await self.run_export(stream)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(body), {'decisions': []})

    async def test_database_failure_before_export_returns_503_without_download(self):
        async def stream(_url, _days):
            raise ConnectionError('database unavailable')
            yield  # pragma: no cover
        response, body = await self.run_export(stream)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn('content-disposition', response.headers)
        self.assertIn('no export was produced', json.loads(body)['detail'])

    async def test_database_failure_during_iteration_returns_503_and_closes_iterator(self):
        closed = []

        async def stream(_url, _days):
            try:
                for i in range(40):
                    yield _entry(i)
                raise ConnectionError('connection lost mid-export')
            finally:
                closed.append(True)
        response, body = await self.run_export(stream, days=7)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn('content-disposition', response.headers)
        self.assertNotIn(b'"decisions"', body)
        self.assertEqual(closed, [True])

    async def test_corrupt_journal_entry_fails_the_whole_export(self):
        async def stream(_url, _days):
            yield _entry(1)
            yield {'entry': '{not json'}
        response, _body = await self.run_export(stream)
        self.assertEqual(response.status_code, 503)

    async def test_size_cap_returns_413_and_never_a_partial_document(self):
        async def stream(_url, _days):
            for i in range(10_000):
                yield _entry(i)
        with patch.object(web_routes, 'DECISION_EXPORT_MAX_BYTES', 4096):
            response, _body = await self.run_export(stream)
        self.assertEqual(response.status_code, 413)
        self.assertNotIn('content-disposition', response.headers)

    async def test_large_export_spills_to_disk_within_the_memory_bound(self):
        async def stream(_url, _days):
            for i in range(3000):
                yield _entry(i)
        with patch.object(web_routes, 'DECISION_EXPORT_MEMORY_BYTES', 1024):
            response, body = await self.run_export(stream)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(json.loads(body)['decisions']), 3000)

    async def test_unauthenticated_and_invalid_range_are_unchanged(self):
        with patch.object(web_routes, '_check_auth', return_value=(False, None)):
            self.assertEqual((await self.export(object())).status_code, 401)
        self.assertEqual((await self.export(object(), days=3)).status_code, 422)


if __name__ == '__main__':
    unittest.main()
