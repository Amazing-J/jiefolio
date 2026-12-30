"""Synthetic public sources and temporary caches; never open a private ledger."""
import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

import benchmark_data as b

AT = datetime(2026, 11, 15, 9, 0, tzinfo=b.TZ)


def stamp(day, zone='UTC'):
    from zoneinfo import ZoneInfo
    return int(datetime.fromisoformat(day + 'T12:00:00').replace(tzinfo=ZoneInfo(zone)).timestamp())


def chart(symbol, days=None, values=None, currency=None):
    days = days or ['2026-11-11', '2026-11-12', '2026-11-13']
    values = values or ([7.1, 7.2, 7.3] if symbol == 'CNY=X' else [100, 105, 110])
    zone = 'UTC' if symbol == 'CNY=X' else 'America/New_York'
    return {'chart': {'error': None, 'result': [{
        'meta': {'symbol': symbol, 'currency': currency or ('CNY' if symbol == 'CNY=X' else 'USD'),
                 'exchangeTimezoneName': zone},
        'timestamp': [stamp(day, zone) for day in days],
        'indicators': {'adjclose': [{'adjclose': values}],
                       'quote': [{'close': values if symbol == 'CNY=X' else [999] * len(days)}]},
    }]}}


def fund_documents(code='510300'):
    name = '沪深300ETF华泰柏瑞' if code == '510300' else '国债ETF国泰'
    rows = [dict(x=stamp(day) * 1000, y=nav, unitMoney=event)
            for day, nav, event in [('2026-11-11', 4, ''),
                                    ('2026-11-12', 3.9, '分红'),
                                    ('2026-11-13', 4, '')]]
    script = ('var fS_code=' + json.dumps(code) + ';var fS_name=' + json.dumps(name) + ';'
              'var Data_netWorthTrend=' + json.dumps(rows, ensure_ascii=False) + ';')
    profile = ('<table><tr><th>基金代码</th><td>' + code + '</td></tr>'
               '<tr><th>基金类型</th><td>指数型-股票</td></tr>'
               '<tr><th>基金管理人</th><td>公开测试</td></tr></table>')
    dividend = ('<table><tr><th>除息日</th><th>每10份分红</th></tr>'
                '<tr><td>2026-11-12</td><td>2.0000元</td></tr></table>')
    return {b.bond_fund_data.HISTORY_URL.format(code=code): script,
            b.bond_fund_data.PROFILE_URL.format(code=code): profile,
            b.bond_fund_data.DIVIDEND_URL.format(code=code): dividend}


class Sources:
    def __init__(self):
        self.calls = []
        self.documents = {**fund_documents(), **fund_documents('511010')}
        self.charts = {symbol: chart(symbol) for symbol in ('SPY', 'QQQ', 'CNY=X')}

    def __call__(self, url):
        self.calls.append(url)
        if url in self.documents:
            return self.documents[url]
        if 'query1.finance.yahoo.com' in url:
            return copy.deepcopy(self.charts[unquote(urlsplit(url).path.rsplit('/', 1)[-1])])
        # Optional fund risk metadata is unrelated to historical total returns.
        raise ValueError('unsupported synthetic public metadata')


class BenchmarkDataTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'public' / 'benchmark_history.json'
        self.sources = Sources()

    def tearDown(self):
        self.temp.cleanup()

    def refresh(self, keys=None, **kwargs):
        return b.refresh(keys, cache_path=self.path, fetcher=self.sources, at=kwargs.pop('at', AT), **kwargs)

    def test_catalog_and_get_are_read_only_and_return_no_synthetic_series(self):
        with patch.object(b, 'fetch_text', side_effect=AssertionError('GET must not network')):
            self.assertEqual({x['id']: x['currency'] for x in b.catalog()},
                             {'hs300': 'CNY', 'cgb': 'CNY', 'sp500': 'USD', 'nasdaq100': 'USD'})
            self.assertIsNone(b.get('unknown', cache_path=self.path))
            empty = b.get('sp500', cache_path=self.path)
            self.assertEqual(empty['points'], [])
            self.assertIsNone(empty['as_of'])
            self.assertEqual(empty['status'], 'unavailable')
            self.assertFalse(self.path.parent.exists())
        self.refresh(['sp500'])
        before = self.path.read_bytes(), self.path.stat().st_mtime_ns
        with patch.object(b, 'fetch_text', side_effect=AssertionError('GET must not network')):
            saved = b.get('sp500', cache_path=self.path)
            saved['points'][0]['value_cny'] = -1
            self.assertGreater(b.get('sp500', cache_path=self.path)['points'][0]['value_cny'], 0)
        self.assertEqual(before, (self.path.read_bytes(), self.path.stat().st_mtime_ns))

    def test_nav_cash_reinvests_and_unknown_bond_screen_class_is_allowed(self):
        result = self.refresh(['hs300', 'cgb'])
        self.assertEqual(result['updated'], ['hs300', 'cgb'])
        for key in result['updated']:
            saved = b.get(key, cache_path=self.path)
            points = saved['points']
            self.assertEqual(points[0]['value_cny'], 100)
            self.assertAlmostEqual(points[1]['value_cny'], 102.5)
            self.assertAlmostEqual(points[2]['value_cny'], 102.5 * 4 / 3.9)
            self.assertEqual(points[1]['cash_dividend'], .2)
            self.assertEqual(saved['price_basis'], 'unit_nav_dividend_reinvestment')
            self.assertFalse(saved['market_premium_discount_included'])
            self.assertIn('不含场内交易价', saved['basis'])
            self.assertEqual(saved['as_of'], '2026-11-13')

    def test_dividend_table_fills_missing_chart_marker_but_not_a_conflict(self):
        url = b.bond_fund_data.HISTORY_URL.format(code='510300')
        self.sources.documents[url] = self.sources.documents[url].replace('"unitMoney": "分红"', '"unitMoney": ""')
        self.assertTrue(self.refresh(['hs300'])['ok'])
        self.assertAlmostEqual(b.get('hs300', cache_path=self.path)['points'][1]['value_cny'], 102.5)
        self.sources.documents[url] = self.sources.documents[url].replace('"unitMoney": ""', '"unitMoney": "每份派现金0.3元"')
        failed = self.refresh(['hs300'], at=AT + timedelta(minutes=2))
        self.assertEqual(failed['failed'][0]['id'], 'hs300')
        self.assertIn('冲突', failed['failed'][0]['error'])

    def test_us_uses_adjclose_and_only_prior_seven_day_fx_with_provenance(self):
        self.sources.charts['CNY=X'] = chart('CNY=X', ['2026-11-10', '2026-11-12'], [7.1, 7.2])
        self.assertEqual(self.refresh(['sp500', 'nasdaq100'])['updated'], ['sp500', 'nasdaq100'])
        saved = b.get('sp500', cache_path=self.path)
        self.assertEqual(saved['currency'], 'USD')
        self.assertEqual(saved['value_currency'], 'CNY')
        self.assertEqual(saved['native_currency'], 'USD')
        self.assertEqual([p['native_value'] for p in saved['points']], [100, 105, 110])
        self.assertEqual([p['fx_date'] for p in saved['points']], ['2026-11-10', '2026-11-12', '2026-11-12'])
        self.assertAlmostEqual(saved['points'][0]['value_cny'], 710)
        self.assertAlmostEqual(saved['points'][2]['value_cny'], 792)
        self.assertIn('source_timestamp', saved['points'][0])
        self.assertIn('fx_source_timestamp', saved['points'][0])
        self.assertIn('CNY%3DX', saved['fx_source_url'])
        self.assertTrue(saved['market_premium_discount_included'])
        fx_calls = [url for url in self.sources.calls if 'CNY%3DX' in url]
        self.assertEqual(len(fx_calls), 1)

    def test_no_future_or_stale_fx_fill_and_missing_points_are_disclosed(self):
        self.sources.charts['SPY'] = chart('SPY', ['2026-11-01', '2026-11-02', '2026-11-11', '2026-11-12', '2026-11-13'], [90, 95, 100, 105, 110])
        self.sources.charts['CNY=X'] = chart('CNY=X', ['2026-10-20', '2026-11-12', '2026-11-13'], [7, 7.2, 7.3])
        self.assertTrue(self.refresh(['sp500'])['ok'])
        saved = b.get('sp500', cache_path=self.path)
        self.assertEqual([p['date'] for p in saved['points']], ['2026-11-12', '2026-11-13'])
        self.assertIn('3个含息观测', saved['issues'][0])
        for point in saved['points']:
            self.assertLessEqual(point['fx_date'], point['date'])

    def test_missing_adjusted_history_never_falls_back_to_raw_close(self):
        del self.sources.charts['SPY']['chart']['result'][0]['indicators']['adjclose']
        result = self.refresh(['sp500'])
        self.assertFalse(result['ok'])
        self.assertIn('adjclose', result['failed'][0]['error'])
        self.assertEqual(b.get('sp500', cache_path=self.path)['points'], [])

    def test_nonfinite_bad_duplicates_currency_and_future_dates_fail(self):
        variants = []
        duplicate = chart('SPY', ['2026-11-11', '2026-11-11', '2026-11-12'], [100, 101, 102])
        variants.append(duplicate)
        variants.append(chart('SPY', values=[100, float('nan'), 110]))
        variants.append(chart('SPY', values=[100, True, 110]))
        variants.append(chart('SPY', currency='HKD'))
        variants.append(chart('SPY', ['2026-11-11', '2026-11-12', '2026-11-16']))
        for index, variant in enumerate(variants):
            with self.subTest(index=index):
                self.sources.charts['SPY'] = variant
                result = self.refresh(['sp500'], at=AT + timedelta(minutes=index * 2))
                self.assertFalse(result['ok'])
                self.assertEqual(b.get('sp500', cache_path=self.path)['points'], [])

    def test_exact_duplicates_are_deduplicated_and_remote_script_is_not_executed(self):
        self.sources.charts['SPY'] = chart('SPY', ['2026-11-11', '2026-11-11', '2026-11-12'], [100, 100, 105])
        marker = Path(self.temp.name) / 'must-not-exist'
        url = b.bond_fund_data.HISTORY_URL.format(code='510300')
        self.sources.documents[url] += ';__import__("pathlib").Path(' + repr(str(marker)) + ').touch();'
        self.assertTrue(self.refresh(['hs300', 'sp500'])['ok'])
        self.assertFalse(marker.exists())
        self.assertEqual(len(b.get('sp500', cache_path=self.path)['points']), 2)

    def test_identity_mismatch_and_unsupported_cny_distribution_do_not_create_points(self):
        url = b.bond_fund_data.HISTORY_URL.format(code='510300')
        self.sources.documents[url] = self.sources.documents[url].replace('510300', '510301')
        self.assertFalse(self.refresh(['hs300'])['ok'])
        self.sources.documents = {**fund_documents(), **fund_documents('511010')}
        self.sources.documents[url] = self.sources.documents[url].replace('"unitMoney": "分红"', '"unitMoney": "份额折算2:1"')
        self.assertFalse(self.refresh(['hs300'], at=AT + timedelta(minutes=2))['ok'])
        self.assertEqual(b.get('hs300', cache_path=self.path)['points'], [])

    def test_cny_duplicate_conflicts_and_future_nav_are_rejected(self):
        url = b.bond_fund_data.HISTORY_URL.format(code='510300')
        original = self.sources.documents[url]
        for index, variant in enumerate(('duplicate', 'future', 'nonfinite')):
            self.sources.documents[url] = original
            history = b.bond_fund_data._assignment(original, 'Data_netWorthTrend')
            if variant == 'duplicate':
                history.append(dict(history[-1], y=99))
            elif variant == 'future':
                history[-1]['x'] = stamp('2026-11-16') * 1000
            else:
                history[-1]['y'] = float('inf')
            prefix = original[:original.index('var Data_netWorthTrend=')]
            self.sources.documents[url] = prefix + 'var Data_netWorthTrend=' + json.dumps(history, ensure_ascii=False) + ';'
            with self.subTest(variant=variant):
                self.assertFalse(self.refresh(['hs300'], at=AT + timedelta(minutes=2 * index))['ok'])
                self.assertEqual(b.get('hs300', cache_path=self.path)['points'], [])

    def test_failure_keeps_successful_dates_values_and_records_actual_attempt(self):
        self.refresh(['sp500'])
        old = b.get('sp500', cache_path=self.path)
        failed_at = AT + timedelta(days=1)
        with patch.object(b, 'fetch_text', side_effect=OSError('Yahoo unavailable')):
            result = b.refresh(['sp500'], cache_path=self.path, at=failed_at)
        self.assertFalse(result['ok'])
        saved = b.get('sp500', cache_path=self.path)
        for field in ('fetched_at', 'as_of', 'points', 'source_url'):
            self.assertEqual(saved[field], old[field])
        self.assertEqual(saved['status'], 'stale')
        self.assertEqual(saved['last_attempt_at'], failed_at.isoformat(timespec='seconds'))
        self.assertIn('unavailable', saved['error'])
        self.assertEqual(list(self.path.parent.glob('*.tmp')), [])

    def test_daily_beijing_slot_restart_retry_and_new_day(self):
        before = AT.replace(hour=8, minute=44)
        self.assertFalse(b.due(object(), at=before, cache_path=self.path))
        first = before + timedelta(minutes=1)
        self.assertTrue(b.due(object(), at=first.astimezone(timezone.utc), cache_path=self.path))
        self.assertFalse(self.path.parent.exists())
        self.assertTrue(self.refresh(at=first, force=False)['ok'])
        self.assertFalse(b.due(at=first + timedelta(hours=1), cache_path=self.path))
        # A fresh Python process has no inherited in-memory attempt flags.
        code = ('import benchmark_data as b;from datetime import datetime;'
                'assert not b.due(at=datetime.fromisoformat("2026-11-15T10:45:00+08:00"),cache_path=' + repr(str(self.path)) + ')')
        process = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True,
                                 cwd=b.ROOT, timeout=10)
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertTrue(b.due(at=first + timedelta(days=1), cache_path=self.path))
        fail = lambda url: (_ for _ in ()).throw(OSError('offline'))
        next_day = first + timedelta(days=1)
        b.refresh(cache_path=self.path, fetcher=fail, at=next_day, force=False)
        self.assertFalse(b.due(at=next_day + timedelta(minutes=59), cache_path=self.path))
        self.assertTrue(b.due(at=next_day + timedelta(minutes=60), cache_path=self.path))
        b.refresh(cache_path=self.path, fetcher=fail, at=next_day + timedelta(minutes=60), force=False)
        self.assertFalse(b.due(at=next_day + timedelta(hours=8), cache_path=self.path))
        self.assertEqual(b.get('sp500', cache_path=self.path)['last_attempt_count'], 2)

    def test_automatic_retry_only_fetches_failed_keys_and_manual_cooldown(self):
        original = self.sources.__call__
        def partial(url):
            if '/SPY?' in url:
                raise OSError('offline SPY')
            return original(url)
        result = b.refresh(cache_path=self.path, fetcher=partial, at=AT, force=False)
        self.assertEqual([x['id'] for x in result['failed']], ['sp500'])
        self.sources.calls.clear()
        result = self.refresh(at=AT + timedelta(hours=1), force=False)
        self.assertEqual(result['updated'], ['sp500'])
        self.assertTrue(all('/SPY?' in url or '/CNY%3DX?' in url for url in self.sources.calls))
        self.sources.calls.clear()
        self.refresh(['sp500'], at=AT + timedelta(hours=1, seconds=30), force=True)
        self.assertEqual(self.sources.calls, [])

    def test_cross_process_lock_prevents_duplicate_collection(self):
        self.path.parent.mkdir()
        lock_path = str(self.path.with_suffix('.json.lock'))
        code = ('import fcntl,sys;f=open(sys.argv[1],"a");'
                'fcntl.flock(f.fileno(),fcntl.LOCK_EX);print("locked",flush=True);sys.stdin.readline()')
        process = subprocess.Popen([sys.executable, '-c', code, lock_path], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(process.stdout.readline().strip(), 'locked')
            result = self.refresh(['sp500'])
            self.assertTrue(result['running'])
            self.assertEqual(self.sources.calls, [])
            self.assertFalse(self.path.exists())
        finally:
            process.communicate('\n', timeout=10)

    def test_concurrent_threads_merge_fixed_keys_without_duplicate_fetches(self):
        entered, release = threading.Event(), threading.Event()
        original = self.sources.__call__
        def blocked(url):
            if '/SPY?' in url:
                entered.set()
                if not release.wait(5):
                    raise AssertionError('test release timeout')
            return original(url)
        first = b.start_refresh(['sp500'], cache_path=self.path, fetcher=blocked, at=AT)
        self.assertTrue(first['started'])
        self.assertTrue(entered.wait(5))
        try:
            for _ in range(20):
                self.assertFalse(b.start_refresh(['sp500', 'cgb'], cache_path=self.path,
                                                fetcher=blocked, at=AT)['started'])
            identity = str(self.path.resolve())
            with b._workers_lock:
                worker = b._workers[identity]['thread']
                self.assertEqual(b._workers[identity]['pending'], {'cgb'})
            self.assertFalse(b.due(at=AT, cache_path=self.path))
        finally:
            release.set()
        worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertEqual(sum('/SPY?' in url for url in self.sources.calls), 1)
        self.assertEqual(sum('/pingzhongdata/511010.js' in url for url in self.sources.calls), 1)
        self.assertEqual(b.get('cgb', cache_path=self.path)['status'], 'ready')

    def test_allowlist_and_malformed_cache_are_read_only(self):
        for url in ('https://example.invalid/private',
                    'https://query1.finance.yahoo.com/v8/finance/chart/MYBALANCE?range=5y'):
            with self.assertRaises(ValueError):
                b.fetch_text(url)
        self.path.parent.mkdir()
        self.path.write_text('not json', encoding='utf-8')
        before = self.path.stat().st_mtime_ns
        saved = b.get('hs300', cache_path=self.path)
        self.assertEqual(saved['points'], [])
        self.assertIn('不可读', saved['issues'][0])
        self.assertEqual(before, self.path.stat().st_mtime_ns)


if __name__ == '__main__':
    unittest.main()
