from tests import support
"""Real HTTP handlers, synthetic ledgers and cached public bundles only."""
from contextlib import ExitStack
from copy import deepcopy
from datetime import date, timedelta
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from app import Handler, Store, ThreadingHTTPServer, today


PARAMS = {'mode': 'custom', 'start': '2025-01-03', 'end': '2025-01-10', 'benchmark': 'hs300'}
REVIEW = '/api/review?mode=custom&start=2025-01-03&end=2025-01-10&benchmark='


def public_bundle(last_value=110, fetched_at='2025-01-11T09:00:00+08:00'):
    points, day = [], date(2025, 1, 3)
    while day <= date(2025, 1, 10):
        if day.weekday() < 5:
            value = last_value if day == date(2025, 1, 10) else 100
            points.append(dict(date=day.isoformat(), value_cny=value))
        day += timedelta(days=1)
    return dict(id='hs300', name='合成公开基准', currency='CNY', native_currency='CNY',
                value_currency='CNY', asset_class='equity', source='隔离HTTP测试资料',
                source_url='https://example.invalid/public-total-return', basis='合成现金分红再投资历史',
                as_of='2025-01-10', fetched_at=fetched_at, points=points, issues=[],
                status='ready', error=None, last_attempt_at=fetched_at)


def historical_snapshot(day, value):
    position = dict(id='synthetic-cash', name='测试账户现金', account_id='synthetic-trade',
                    currency='CNY', asset_class='cash', quantity=1, price=value, base_value=value)
    details = dict(cashflows_verified=True, ledger_ids=[], positions=[position], fx={}, categories={})
    return day, value, value, json.dumps(details, ensure_ascii=False), day + 'T20:00:00+08:00'


class BenchmarkHTTPTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.temp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.root = Path(self.temp)
        # Deny provider I/O throughout setup, all requests and teardown. The
        # HTTP client below connects only to this test's own localhost server.
        self.network = self.stack.enter_context(patch('urllib.request.urlopen', side_effect=AssertionError('provider network forbidden')))
        self.public_fetch = self.stack.enter_context(patch('benchmark_data.fetch_text', side_effect=AssertionError('public fetch forbidden')))
        self.fund_fetch = self.stack.enter_context(patch('bond_fund_data.fetch_text', side_effect=AssertionError('fund fetch forbidden')))
        self.app_fetch = self.stack.enter_context(patch('app.fetch_json', side_effect=AssertionError('app fetch forbidden')))
        self.refresh = self.stack.enter_context(patch('benchmark_data.refresh', side_effect=AssertionError('refresh forbidden during cache read')))
        self.start = self.stack.enter_context(patch('benchmark_data.start_refresh', side_effect=AssertionError('background refresh forbidden during cache read')))
        self.store = Store(self.root / 'synthetic.sqlite3', seed=False)
        with self.store.db() as db:
            db.execute('INSERT INTO fx VALUES(?,?,?,?,?)', ('CNY', 1, today(), 'synthetic', ''))
            db.execute('INSERT INTO accounts VALUES(?,?,?)', ('synthetic-trade', '合成测试账户', 'CNY'))
            self.store.put_setting(db, 'cashflows_verified', True)
            for day, value in (('2025-01-03', 1000), ('2025-01-10', 1100)):
                db.execute('INSERT INTO snapshots VALUES(?,?,?,?,?)', historical_snapshot(day, value))
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.store = self.store
        self.server.auth=support.SignedIn()
        self.origin = 'http://127.0.0.1:' + str(self.server.server_port)
        self.thread = threading.Thread(target=lambda: self.server.serve_forever(poll_interval=.02), daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def request(self, path, data=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=10)
        headers = {'Host': self.origin.split('://', 1)[1]}
        if data is not None:
            headers.update({'Origin': self.origin, 'Content-Type': 'application/json', 'X-JieFolio-App': '1'})
        try:
            connection.request('GET' if data is None else 'POST', path,
                               None if data is None else json.dumps(data).encode(), headers)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), json.loads(response.read())
        finally:
            connection.close()

    def digest(self):
        with self.store.db() as db:
            return {table: [tuple(row) for row in db.execute('SELECT * FROM ' + table + ' ORDER BY rowid')]
                    for table in ('settings', 'accounts', 'positions', 'fx', 'ledger', 'snapshots',
                                  'portfolio_baseline', 'monthly_archives', 'review_archives')}

    def assert_no_provider_actions(self):
        for action in (self.network, self.public_fetch, self.fund_fetch, self.app_fetch, self.refresh, self.start):
            action.assert_not_called()

    def test_get_none_is_read_only_and_does_not_read_a_benchmark(self):
        before = self.digest()
        with patch('benchmark_data.get', side_effect=AssertionError('none must not read a proxy')) as get:
            status, headers, result = self.request(REVIEW + 'none')
        self.assertEqual(status, 200, result)
        self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertEqual(result['benchmark_id'], 'none')
        self.assertEqual(result['benchmark']['status'], 'unavailable')
        self.assertIsNone(result['benchmark']['benchmark_end'])
        self.assertEqual(result['benchmark']['series'], [])
        get.assert_not_called()
        self.assertEqual(before, self.digest())
        self.assert_no_provider_actions()

    def test_get_hs300_reads_cached_bundle_and_does_not_write_or_refresh(self):
        before = self.digest()
        with patch('benchmark_data.get', return_value=public_bundle()) as get:
            status, headers, result = self.request(REVIEW + 'hs300')
        self.assertEqual(status, 200, result)
        self.assertEqual(headers['Cache-Control'], 'no-store')
        get.assert_called_once_with('hs300')
        self.assertEqual(result['benchmark_id'], 'hs300')
        benchmark = result['benchmark']
        self.assertEqual(benchmark['status'], 'available', benchmark['reason'])
        self.assertAlmostEqual(benchmark['benchmark_end'], 1100)
        self.assertAlmostEqual(benchmark['actual_end'], 1100)
        self.assertAlmostEqual(benchmark['difference'], 0)
        self.assertEqual(benchmark['data_status'], 'ready')
        self.assertEqual(benchmark['source']['as_of'], '2025-01-10')
        self.assertEqual({item['id'] for item in result['benchmark_options']}, {'hs300', 'cgb', 'sp500', 'nasdaq100'})
        self.assertEqual(before, self.digest())
        self.assert_no_provider_actions()

    def test_get_missing_history_returns_gap_without_fetching_or_synthetic_return(self):
        before = self.digest()
        empty = public_bundle()
        empty.update(points=[], as_of=None, fetched_at=None, status='unavailable', error='测试公开源尚未接通')
        for cached in (None, empty):
            with self.subTest(cache_available=cached is not None):
                with patch('benchmark_data.get', return_value=deepcopy(cached)) as get:
                    status, _, result = self.request(REVIEW + 'hs300')
                self.assertEqual(status, 200, result)
                get.assert_called_once_with('hs300')
                benchmark = result['benchmark']
                self.assertIn(benchmark['status'], ('unavailable', 'blocked'))
                self.assertIsNone(benchmark['benchmark_end'])
                self.assertIsNone(benchmark['benchmark_return'])
                self.assertIsNone(benchmark['difference'])
                self.assertTrue(benchmark['reason'])
                self.assertEqual(benchmark['series'], [])
        self.assertEqual(before, self.digest())
        self.assert_no_provider_actions()

    def test_unknown_get_benchmark_is_400_before_cache_access(self):
        before = self.digest()
        with patch('benchmark_data.get', side_effect=AssertionError('invalid ID must not read cache')) as get:
            for key in ('SPY', 'unknown', '..%2Fprivate', 'hs300%27'):
                with self.subTest(key=key):
                    status, _, result = self.request(REVIEW + key)
                    self.assertEqual(status, 400, result)
                    self.assertIn('error', result)
        get.assert_not_called()
        self.assertEqual(before, self.digest())
        self.assert_no_provider_actions()

    def test_refresh_post_only_passes_fixed_public_key_and_force(self):
        before = self.digest()
        for key in ('hs300', 'cgb', 'sp500', 'nasdaq100'):
            # Deliberately irrelevant synthetic fields must never reach the
            # public collector, regardless of what a caller submits.
            payload = dict(benchmark=key, positions=[{'quantity': 987, 'symbol': 'SYNTHETIC'}],
                           balance=123456, store='synthetic-ledger', keys=['OTHER'], force=False)
            with self.subTest(key=key):
                with patch('benchmark_data.start_refresh', return_value={'ok': True, 'running': True}) as start:
                    status, _, result = self.request('/api/benchmarks/refresh', payload)
                self.assertEqual(status, 202, result)
                self.assertTrue(result['running'])
                start.assert_called_once_with(keys=[key], force=True)
        self.assertEqual(before, self.digest())
        self.assert_no_provider_actions()

    def test_refresh_post_rejects_unknown_none_and_nonstring_ids(self):
        before = self.digest()
        for key in ('unknown', 'none', 'SPY', '../private', None, ['hs300'], {'id': 'hs300'}):
            with self.subTest(key=key):
                status, _, result = self.request('/api/benchmarks/refresh', {'benchmark': key})
                self.assertEqual(status, 400, result)
                self.assertIn('error', result)
        self.assertEqual(before, self.digest())
        self.assert_no_provider_actions()

    def test_frozen_archive_keeps_selected_benchmark_and_original_result(self):
        old = public_bundle()
        with patch('benchmark_data.get', return_value=old) as get:
            status, _, result = self.request('/api/review/archive', PARAMS)
        self.assertEqual(status, 200, result)
        ident = result['id']
        get.assert_called_once_with('hs300')
        with self.store.db() as db:
            old_payload = db.execute('SELECT payload FROM review_archives WHERE id=?', (ident,)).fetchone()[0]
        frozen = json.loads(old_payload)
        self.assertEqual(frozen['benchmark_id'], 'hs300')
        self.assertEqual(frozen['benchmark']['status'], 'available', frozen['benchmark']['reason'])
        self.assertAlmostEqual(frozen['benchmark']['benchmark_end'], 1100)
        # A new live cache changes a fresh review, proving that the archive
        # check below is meaningful rather than comparing two failed results.
        with patch('benchmark_data.get', return_value=public_bundle(last_value=200, fetched_at='2025-01-12T09:00:00+08:00')):
            status, _, live = self.request(REVIEW + 'hs300')
        self.assertEqual(status, 200, live)
        self.assertAlmostEqual(live['benchmark']['benchmark_end'], 2000)
        before = self.digest()
        with patch('benchmark_data.get', side_effect=AssertionError('frozen archive must not read new cache')) as get:
            status, _, archived = self.request('/api/review?archive_id=' + ident + '&benchmark=none')
        self.assertEqual(status, 200, archived)
        get.assert_not_called()
        self.assertEqual(archived['benchmark_id'], 'hs300')
        self.assertEqual(archived['benchmark'], frozen['benchmark'])
        self.assertEqual(archived['primary'], frozen['primary'])
        self.assertEqual(archived['benchmark']['source']['fetched_at'], old['fetched_at'])
        self.assertIn('archived_at', archived)
        self.assertEqual(before, self.digest())
        with self.store.db() as db:
            self.assertEqual(db.execute('SELECT payload FROM review_archives WHERE id=?', (ident,)).fetchone()[0], old_payload)
        self.assert_no_provider_actions()


if __name__ == '__main__':
    unittest.main()

def setUpModule():
    import unittest
    from unittest.mock import patch
    import runtime_policy
    adapters=patch.object(runtime_policy,'_enabled',runtime_policy.LOCAL | runtime_policy.EXTERNAL)
    adapters.start()
    unittest.addModuleCleanup(adapters.stop)
