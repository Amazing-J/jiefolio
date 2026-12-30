"""Public-cache tests use isolated paths and mocked transport, never a ledger."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import dividend_public_cache as cache
from tests.test_dividend_stock_data import chart, annual


NOW = datetime(2026, 11, 9, 10, tzinfo=timezone.utc)
CHART = 'https://query1.finance.yahoo.com/v8/finance/chart/KO?period1=1600000000&period2=1800000000&interval=1d&events=div%2Csplits'
ANNUAL = ('https://query1.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/KO?'
          'symbol=KO&type=annualNetIncome%2CannualTotalRevenue%2CannualOperatingCashFlow%2CannualCapitalExpenditure'
          '&period1=1600000000&period2=1800000000')


class PublicCacheTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)/'public'
        self.clock = patch.object(cache, '_now', return_value=NOW)
        self.now = self.clock.start()
        self.transport = patch.object(cache.research, 'fetch_json', side_effect=OSError('network must be mocked'))
        self.upstream = self.transport.start()

    def tearDown(self):
        self.transport.stop()
        self.clock.stop()
        self.directory.cleanup()

    def envelope(self, url=CHART):
        return self.root/(cache.cache_key(url)+'.json')

    def test_key_ignores_only_host_periods_and_query_order(self):
        second = CHART.replace('query1.', 'query2.').replace('1600000000', '1600010000').replace('1800000000', '1800010000')
        reordered = 'https://query2.finance.yahoo.com/v8/finance/chart/KO?events=div,splits&interval=1d&period2=1800000000&period1=1600000000'
        self.assertEqual(cache.cache_key(CHART), cache.cache_key(second))
        self.assertEqual(cache.cache_key(CHART), cache.cache_key(reordered))
        self.assertNotEqual(cache.cache_key(CHART), cache.cache_key(CHART.replace('/KO?', '/PG?')))
        self.assertNotEqual(cache.cache_key(CHART), cache.cache_key(ANNUAL))

    def test_unapproved_urls_and_parameters_are_rejected_before_any_io(self):
        invalid = [CHART.replace('https:', 'http:'), CHART.replace('query1.finance.yahoo.com', 'example.invalid'),
                   CHART.replace('query1.finance.yahoo.com', 'query1.finance.yahoo.com:443'),
                   CHART.replace('query1.finance.yahoo.com', 'u'+chr(64)+'query1.finance.yahoo.com'),
                   'file:///etc/passwd', CHART+'#fragment', CHART+'&crumb=secret', CHART+'&interval=1d',
                   CHART.replace('interval=1d', 'interval=1h'), CHART.replace('div%2Csplits', 'div'),
                   CHART.replace('/KO?', '/../../secret?'), CHART.replace('/KO?', '/%2e%2e?'),
                   CHART.replace('1600000000', '-1'), CHART.replace('1800000000', '1'),
                   ANNUAL.replace('symbol=KO', 'symbol=PG'), ANNUAL+'&modules=price',
                   ANNUAL.replace('annualNetIncome', 'quarterlyNetIncome')]
        for url in invalid:
            with self.subTest(url=url), self.assertRaises(cache.PublicCacheError):
                cache.cached_fetch_json(url, self.root)
        self.assertFalse(self.root.exists())
        self.upstream.assert_not_called()

    def test_atomic_write_hash_and_fresh_read_provenance(self):
        at = NOW-timedelta(hours=2)
        path = cache.write_payload(CHART, chart(), self.root, at)
        self.assertEqual(path, self.envelope())
        envelope = json.loads(path.read_text())
        expected = hashlib.sha256(json.dumps(chart(), ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()
        self.assertEqual(envelope['sha256'], expected)
        self.assertNotIn('_public_cache', envelope['payload'])
        hit = cache.cached_fetch_json(CHART.replace('query1.', 'query2.'), self.root)
        self.assertEqual(hit['_public_cache'], dict(fetched_at=at.isoformat(), original_url=CHART))
        self.assertEqual(hit['chart'], chart()['chart'])
        self.assertEqual(cache.pending_urls(self.root), [])
        self.assertEqual(list(self.root.glob('*.tmp')), [])
        self.upstream.assert_not_called()

    def test_upstream_success_persists_both_modules_and_clears_pending(self):
        self.upstream.side_effect = lambda url: chart() if '/chart/' in url else annual()
        for url in (CHART, ANNUAL):
            result = cache.cached_fetch_json(url, self.root, request_upstream=True)
            self.assertEqual(result['_public_cache']['original_url'], url)
            self.assertTrue(self.envelope(url).exists())
        self.assertEqual(cache.pending_urls(self.root), [])
        self.assertEqual(self.upstream.call_count, 2)

    def test_missing_cache_offline_queues_without_transport(self):
        with self.assertRaisesRegex(cache.PublicCacheError, '已登记待采集'):
            cache.cached_fetch_json(CHART, self.root, request_upstream=False)
        self.assertEqual(cache.pending_urls(self.root), [CHART])
        self.upstream.assert_not_called()

    def test_upstream_failure_keeps_request_and_explicit_error(self):
        with self.assertRaisesRegex(cache.PublicCacheError, '上游公开采集失败'):
            cache.cached_fetch_json(CHART, self.root, request_upstream=True)
        self.assertEqual(cache.pending_urls(self.root), [CHART])
        self.assertFalse(self.envelope().exists())

    def test_expired_cache_is_not_returned_or_freshened_on_failure(self):
        cache.write_payload(CHART, chart(), self.root, NOW-timedelta(hours=49))
        original = self.envelope().read_bytes()
        with self.assertRaisesRegex(cache.PublicCacheError, '48小时'):
            cache.cached_fetch_json(CHART, self.root, request_upstream=True)
        self.assertEqual(original, self.envelope().read_bytes())
        self.assertEqual(cache.pending_urls(self.root), [CHART])

    def test_48h_boundary_is_fresh_and_reader_mutations_do_not_modify_disk(self):
        cache.write_payload(CHART, chart(), self.root, NOW-timedelta(hours=48))
        hit=cache.cached_fetch_json(CHART, self.root, False)
        hit['chart']['result'][0]['meta']['symbol']='ALTERED'
        again=cache.cached_fetch_json(CHART, self.root, False)
        self.assertEqual(again['chart']['result'][0]['meta']['symbol'], 'KO')
        self.upstream.assert_not_called()

    def test_default_missing_reader_queues_without_network_and_does_not_renew(self):
        with self.assertRaisesRegex(cache.PublicCacheError, '已登记待采集'):
            cache.cached_fetch_json(CHART, self.root)
        queued = self.root/'queue'/(cache.cache_key(CHART)+'.json')
        original = queued.read_bytes()
        self.now.return_value = NOW+timedelta(hours=6)
        with self.assertRaises(cache.PublicCacheError):
            cache.cached_fetch_json(CHART.replace('query1.', 'query2.'), self.root)
        self.assertEqual(queued.read_bytes(), original)
        self.upstream.assert_not_called()

    def test_annual_cache_keeps_original_clock_for_fourteen_days(self):
        self.assertEqual(cache.max_age(CHART), timedelta(hours=48))
        self.assertEqual(cache.max_age(ANNUAL), timedelta(days=14))
        at = NOW-timedelta(days=14)
        cache.write_payload(ANNUAL, annual(), self.root, at)
        result = cache.cached_fetch_json(ANNUAL, self.root)
        self.assertEqual(result['_public_cache']['fetched_at'], at.isoformat())
        self.assertEqual(cache.pending_urls(self.root), [])
        original = self.envelope(ANNUAL).read_bytes()
        self.now.return_value = NOW+timedelta(seconds=1)
        with self.assertRaisesRegex(cache.PublicCacheError, '14天'):
            cache.cached_fetch_json(ANNUAL, self.root)
        self.assertEqual(original, self.envelope(ANNUAL).read_bytes())
        self.assertEqual(cache.pending_urls(self.root), [ANNUAL])
        self.upstream.assert_not_called()

    def test_future_naive_or_reserved_provenance_cannot_be_written(self):
        for timestamp in (NOW+timedelta(seconds=1), NOW.replace(tzinfo=None), 'not-a-date'):
            with self.assertRaises(cache.PublicCacheError):
                cache.write_payload(CHART, chart(), self.root, timestamp)
        payload = chart();payload['_public_cache'] = {'fetched_at': 'old'}
        with self.assertRaises(cache.PublicCacheError):
            cache.write_payload(CHART, payload, self.root)
        self.assertFalse(self.root.exists())

    def test_corrupt_hash_source_version_and_future_envelopes_fail_closed(self):
        for change in ({'sha256':'0'*64}, {'url':CHART.replace('/KO?', '/PG?')}, {'version':True},
                       {'fetched_at':(NOW+timedelta(hours=1)).isoformat()}):
            with self.subTest(change=change):
                cache.write_payload(CHART, chart(), self.root)
                value=json.loads(self.envelope().read_text());value.update(change)
                self.envelope().write_text(json.dumps(value))
                with self.assertRaises(cache.PublicCacheError):
                    cache.cached_fetch_json(CHART, self.root, request_upstream=False)
        self.upstream.assert_not_called()

    def test_wrong_identity_currency_and_error_payloads_never_overwrite_original(self):
        cache.write_payload(CHART, chart(), self.root)
        original = self.envelope().read_bytes()
        invalid = [chart('PG'), chart(currency='HKD'), {'chart':{'error':{'code':'Forbidden'},'result':None}},
                   {'chart':{'result':[]}}, {'evil':'__import__("os").system("false")'}]
        payload = chart();payload['unrelated']=float('nan');invalid.append(payload)
        for payload in invalid:
            with self.subTest(payload_type=list(payload)), self.assertRaises(cache.PublicCacheError):
                cache.write_payload(CHART, payload, self.root)
        self.assertEqual(original, self.envelope().read_bytes())
        with self.assertRaises(cache.PublicCacheError):
            cache.write_payload(ANNUAL, annual('PG'), self.root)

    def test_queue_ignores_stale_future_mismatched_and_arbitrary_files(self):
        with self.assertRaises(cache.PublicCacheError):cache.cached_fetch_json(CHART, self.root, False)
        queued = self.root/'queue'/(cache.cache_key(CHART)+'.json')
        value = json.loads(queued.read_text())
        for change in ({'requested_at':(NOW-timedelta(days=8)).isoformat()},
                       {'requested_at':(NOW+timedelta(seconds=1)).isoformat()}, {'url':'file:///etc/passwd'},
                       {'url':CHART.replace('/KO?', '/PG?')}, {'version':False}):
            queued.write_text(json.dumps({**value, **change}))
            self.assertEqual(cache.pending_urls(self.root), [])
        queued.write_text(json.dumps(value))
        (queued.parent/'arbitrary.json').write_text(json.dumps(value))
        self.assertEqual(cache.pending_urls(self.root), [CHART])
        cache.write_payload(CHART, chart(), self.root)
        self.assertFalse(queued.exists())

    def test_symlink_cache_or_queue_never_reads_external_file(self):
        self.root.mkdir()
        other=Path(self.directory.name)/'external.json';other.write_text('{}')
        self.envelope().symlink_to(other)
        with self.assertRaises(cache.PublicCacheError):
            cache.cached_fetch_json(CHART, self.root, False)
        self.assertEqual(other.read_text(), '{}')
        linked=Path(self.directory.name)/'linked';linked.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(cache.PublicCacheError):cache.pending_urls(linked)

    def test_symlink_queue_and_oversized_payload_are_rejected(self):
        self.root.mkdir()
        other=Path(self.directory.name)/'elsewhere';other.mkdir()
        (self.root/'queue').symlink_to(other, target_is_directory=True)
        with self.assertRaises(cache.PublicCacheError):cache.write_payload(CHART, chart(), self.root)
        self.assertFalse(self.envelope().exists())
        self.assertEqual(list(other.iterdir()), [])
        payload=chart();payload['excess']='x'*cache.MAX_PAYLOAD_BYTES
        with self.assertRaisesRegex(cache.PublicCacheError, '5MB'):
            cache.write_payload(CHART, payload, self.root)

    def test_failed_atomic_replace_keeps_previous_complete_json(self):
        cache.write_payload(CHART, chart(), self.root)
        original=self.envelope().read_bytes()
        with patch.object(cache.os, 'replace', side_effect=OSError('disk unavailable')):
            with self.assertRaises(OSError):cache.write_payload(CHART, chart(), self.root)
        self.assertEqual(self.envelope().read_bytes(), original)
        self.assertEqual(list(self.root.glob('*.tmp')), [])


if __name__ == '__main__':
    unittest.main()
