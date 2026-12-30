from tests import support
"""Discovery HTTP contract on isolated synthetic ledgers, with no provider I/O."""
from datetime import date, timedelta
import http.client
import json
import math
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from app import Handler, Store, ThreadingHTTPServer, today
from personal_auth import PersonalAuth


def synthetic_fund(code, growth):
    end = date.fromisoformat(today())
    nav, history = 1.0, []
    for offset in range(400, -1, -1):
        day = end - timedelta(days=offset)
        if day.weekday() >= 5:
            continue
        nav *= 1 + growth + .00002 * math.sin(len(history))
        history.append(dict(date=day.isoformat(), nav=nav, cash_dividend=0))
    return dict(code=code, name='合成债券产品' + code + 'A', currency='CNY',
                category='short_bond', classification_verified=True,
                adjustment_verified=True, nav_history=history,
                source_url='https://fundf10.eastmoney.com/jbgk_' + code + '.html',
                fees={}, disclosures=['HTTP测试合成数据'])


class FundDiscoveryHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / 'assets.sqlite3', seed=False)
        with self.store.db() as db:
            db.execute('INSERT INTO fx VALUES(?,?,?,?,?)', ('CNY', 1, today(), 'synthetic', ''))
            for i in range(1, 4):
                fund = synthetic_fund('99000' + str(i), .0001 * i)
                db.execute('INSERT INTO fund_discovery_cache VALUES(?,?,?,?)',
                           (fund['code'], json.dumps(fund, ensure_ascii=False), today(), ''))
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.store = self.store
        # This is an explicitly marked local fixture, never the production server.
        self.server.auth=support.SignedIn()
        self.origin = 'http://127.0.0.1:' + str(self.server.server_port)
        self.thread = threading.Thread(target=lambda: self.server.serve_forever(poll_interval=.02), daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmp.cleanup()

    def request(self, path, data=None, headers=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=10)
        request_headers = {'Host': self.origin.split('://', 1)[1]}
        if data is not None:
            request_headers.update({'Origin': self.origin, 'Content-Type': 'application/json', 'X-JieFolio-App': '1'})
        request_headers.update(headers or {})
        connection.request('GET' if data is None else 'POST', path,
                           None if data is None else json.dumps(data).encode(), request_headers)
        response = connection.getresponse()
        status, response_headers, raw = response.status, dict(response.getheaders()), response.read()
        connection.close()
        body = json.loads(raw) if response_headers.get('Content-Type', '').startswith('application/json') else raw
        return status, response_headers, body

    def digest(self):
        with self.store.db() as db:
            return {table: [tuple(r) for r in db.execute('SELECT * FROM ' + table + ' ORDER BY rowid')]
                    for table in ('accounts', 'positions', 'ledger', 'snapshots', 'monthly_archives', 'settings')}

    def test_get_ranking_contract_is_read_only_and_omits_raw_history(self):
        before = self.digest()
        status, headers, body = self.request('/api/fund-discovery?category=short_bond')
        self.assertEqual(status, 200, body)
        self.assertEqual(headers['Cache-Control'], 'no-store')
        for key in ('items', 'unranked', 'coverage', 'market', 'method', 'updated_at', 'running', 'error', 'fit'):
            self.assertIn(key, body)
        self.assertEqual(len(body['items']), 3)
        self.assertEqual(body['coverage']['ranked'], 3)
        self.assertFalse(body['running'])
        for fund in body['items']:
            self.assertNotIn('nav_history', fund)
            self.assertEqual(fund['peer_count'], 3)
            self.assertIsInstance(fund['rank'], int)
            self.assertIsInstance(fund['score'], (int, float))
            self.assertEqual(len(fund['score_components']), 5)
            self.assertAlmostEqual(sum(part['weight'] for part in fund['score_components']), 100)
            self.assertIsInstance(fund['gaps'], list)
            self.assertFalse(fund['watched'])
        self.assertEqual(before, self.digest())
        self.assertEqual(self.request('/api/fund-discovery?category=equity')[0], 400)

    def test_window_query_keeps_insufficient_long_history_empty(self):
        for years in (3,5):
            status, _, body = self.request('/api/fund-discovery?window='+str(years))
            self.assertEqual(status, 200, body)
            self.assertEqual(body['window_years'], years)
            self.assertEqual(body['items'], [])
            self.assertEqual(len(body['unranked']), 3)
            self.assertTrue(all(f['metrics']['window_return'] is None for f in body['unranked']))
            self.assertTrue(all(f['metrics']['return_1y'] is not None for f in body['unranked']))
        self.assertEqual(self.request('/api/fund-discovery?category=fixed_plus')[0], 200)
        self.assertEqual(self.request('/api/fund-discovery?category=bond_index')[0], 200)
        self.assertEqual(self.request('/api/fund-discovery?window=2')[0], 400)

    def test_discovery_static_assets_are_served_with_correct_types(self):
        for path, mime in (('/fund-discovery.js', 'text/javascript'), ('/fund-discovery.css', 'text/css')):
            status, headers, raw = self.request(path)
            self.assertEqual(status, 200, raw)
            self.assertTrue(headers['Content-Type'].startswith(mime))
            self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
            self.assertGreater(len(raw), 20)
        status, _, page = self.request('/')
        self.assertEqual(status, 200)
        self.assertIn(b'/fund-discovery.js', page)
        self.assertIn(b'/fund-discovery.css', page)

    def test_post_watch_only_saves_watch_and_screening_snapshot(self):
        before = self.digest()
        status, _, result = self.request('/api/fund-discovery/watch', {'code': '990001'})
        self.assertEqual(status, 200, result)
        self.assertFalse(result['already_exists'])
        status, _, duplicate = self.request('/api/fund-discovery/watch', {'code': '990001'})
        self.assertEqual(status, 200, duplicate)
        self.assertEqual(duplicate['id'], result['id'])
        self.assertTrue(duplicate['already_exists'])
        status, _, watches = self.request('/api/watchlist')
        self.assertEqual(status, 200, watches)
        self.assertEqual(len(watches['items']), 1)
        watch = watches['items'][0]
        self.assertEqual(watch['symbol'], '990001')
        self.assertIsNone(watch['target_price'])
        self.assertIsNone(watch['target_yield'])
        self.assertEqual(watch['screening_snapshot']['code'], '990001')
        self.assertEqual(watch['fund_discovery']['peer_count'], 3)
        with self.store.db() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM fund_discovery_selections').fetchone()[0], 1)
        self.assertEqual(before, self.digest())

    def test_refresh_route_schedules_only_the_current_store_without_network(self):
        before = self.digest()
        payload = {'category': 'short_bond', 'code': '990001'}
        with patch('fund_discovery.start_refresh', return_value={'ok': True, 'running': True}) as start:
            status, _, result = self.request('/api/fund-discovery/refresh', payload)
        self.assertEqual(status, 202, result)
        self.assertTrue(result['running'])
        start.assert_called_once_with(self.store, payload)
        self.assertEqual(before, self.digest())

    def test_anonymous_requests_cannot_read_ranks_or_start_mutations(self):
        before = self.digest()
        self.server.auth = PersonalAuth(self.root / 'auth.sqlite3')
        with patch('fund_discovery.start_refresh') as refresh:
            for path in ('/api/fund-discovery', '/fund-discovery.js', '/fund-discovery.css'):
                status, _, result = self.request(path)
                self.assertEqual(status, 401, (path, result))
                self.assertTrue(result['login_required'])
            for path in ('/api/fund-discovery/watch', '/api/fund-discovery/refresh'):
                self.assertEqual(self.request(path, {'code': '990001'})[0], 401)
            refresh.assert_not_called()
        self.assertEqual(self.store.tools.watches(), [])
        self.assertEqual(before, self.digest())

    def test_invalid_code_and_cross_origin_watch_requests_do_not_write(self):
        before = self.digest()
        for code in ('../private', '12345', '990009'):
            self.assertEqual(self.request('/api/fund-discovery/watch', {'code': code})[0], 400)
        self.assertEqual(self.request('/api/fund-discovery/watch', {'code': '990001'},
                                     headers={'Origin': 'https://invalid.example.invalid'})[0], 403)
        self.assertEqual(self.store.tools.watches(), [])
        self.assertEqual(before, self.digest())


if __name__ == '__main__':
    unittest.main()

def setUpModule():
    import unittest
    from unittest.mock import patch
    import runtime_policy
    adapters=patch.object(runtime_policy,'_enabled',runtime_policy.LOCAL | runtime_policy.EXTERNAL)
    adapters.start()
    unittest.addModuleCleanup(adapters.stop)
