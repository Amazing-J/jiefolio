from tests import support
"""Public cache integrity and scheduling; only temporary synthetic ledgers."""
import copy
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app import Store, today
import fund_holdings_cache as cache
import official_fund_holdings as source


def payload(symbol='QQQM', day='2026-11-11'):
    return dict(cusip=source.FUNDS[symbol]['cusip'], effectiveBusinessDate=day,
        effectiveDate=day, totalNumberOfHoldings=1,
        holdings=[dict(ticker='TEST', issuerName='Synthetic Company', cusip='012345100',
            currency='USD', localCurrencyName='US Dollar', securityTypeName='Common Stock',
            percentageOfTotalNetAssets=100)])


class FundHoldingsCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)/'public'
        self.env = patch.dict(os.environ, {'JIEFOLIO_FUND_HOLDINGS_ROOT': str(self.root)})
        self.env.start()
        self.instant = datetime.now(cache.TZ).replace(hour=23, minute=59, second=59, microsecond=0)
        self.clock = patch.object(cache, '_now', return_value=self.instant)
        self.clock.start()
        cache._memory.clear(); cache._running = False
        self.store = support.ScheduledStore(Path(self.tmp.name)/'one.sqlite3', seed=False)
        with self.store.db() as db:
            for currency, rate in (('CNY', 1), ('USD', 7)):
                db.execute('INSERT INTO fx VALUES(?,?,?,?,?)', (currency, rate, today(), 'synthetic', ''))
            self.account = self.store.account(db, 'Synthetic only', 'USD')
        self.add_position('QQQM')

    def tearDown(self):
        cache._memory.clear(); cache._running = False
        self.clock.stop(); self.env.stop(); self.tmp.cleanup()

    def add_position(self, symbol, **changes):
        values = dict(account_id=self.account, symbol=symbol, quote_symbol=symbol,
            name='Synthetic '+symbol, currency='USD', asset_class='equity',
            strategy='index', provider='manual', quantity=1, price=100,
            quote_date=today(), include_allocation=True)
        values.update(changes)
        return self.store.save_position(values)

    def digest(self, store=None):
        with (store or self.store).db() as db:
            return list(db.iterdump())

    def envelope(self, symbol='QQQM', raw=None, **changes):
        raw = payload(symbol) if raw is None else copy.deepcopy(raw)
        value = dict(symbol=symbol, url=source.FUNDS[symbol]['url'], payload=raw,
            fetched_at=self.instant.isoformat(), sha256=hashlib.sha256(json.dumps(raw,
                ensure_ascii=False, sort_keys=True, allow_nan=False).encode()).hexdigest())
        value.update(changes)
        return value

    def write(self, name, value):
        self.root.mkdir(exist_ok=True)
        path = self.root/name
        path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
        cache._memory.clear()
        return path

    def test_load_and_overview_never_fetch_start_jobs_or_write_ledgers(self):
        self.write('QQQM.json', self.envelope())
        before = self.digest()
        with patch.object(source, '_fetch', side_effect=AssertionError('network on read')) as network, \
             patch.object(cache, 'start_refresh', side_effect=AssertionError('queue on read')) as queued, \
             patch('urllib.request.urlopen', side_effect=AssertionError('network on overview')):
            loaded = cache.load_all()
            overview = self.store.overview()
        self.assertIn('QQQM', loaded)
        self.assertIn('portfolio_risk', overview)
        network.assert_not_called(); queued.assert_not_called()
        self.assertEqual(self.digest(), before)

    def test_checked_raw_hash_fund_identity_and_original_fetch_time_are_retained(self):
        envelope = self.envelope()
        self.write('QQQM.json', envelope)
        value = cache.load_all()['QQQM']
        self.assertEqual(value['symbol'], 'QQQM')
        self.assertEqual(value['as_of'], '2026-11-11')
        self.assertEqual(value['fetched_at'], envelope['fetched_at'])
        self.assertEqual(value['raw_sha256'], envelope['sha256'])
        self.assertEqual(value['via'], 'official_public_cache')
        self.assertEqual(value['source_url'], source.FUNDS['QQQM']['url'])

    def test_tampered_hash_outer_symbol_or_source_and_inner_fund_identity_are_rejected(self):
        for edits in ({'sha256': 'bad'}, {'symbol': 'QQQ'}, {'url': source.FUNDS['QQQ']['url']}):
            with self.subTest(edits=edits):
                self.write('QQQM.json', self.envelope(**edits))
                self.assertNotIn('QQQM', cache.load_all())
        raw = payload(); raw['cusip'] = source.FUNDS['QQQ']['cusip']
        self.write('QQQM.json', self.envelope(raw=raw))
        self.assertNotIn('QQQM', cache.load_all())

    def test_future_naive_and_pre_disclosure_fetch_clocks_do_not_certify_snapshot(self):
        stamps = [(self.instant+timedelta(days=1)).isoformat(),
                  self.instant.replace(tzinfo=None).isoformat(), '2026-11-01T12:00:00+08:00', None]
        for stamp in stamps:
            with self.subTest(stamp=stamp):
                self.write('QQQM.json', self.envelope(fetched_at=stamp))
                self.assertNotIn('QQQM', cache.load_all())

    def test_corrupt_json_and_wrong_root_shapes_are_ignored_on_page_reads(self):
        for value in ([], 17, 'text', None):
            with self.subTest(value=value):
                self.write('QQQM.json', value)
                self.write('state.json', value)
                self.assertEqual(cache.load_all(), {})
                self.assertIn('schedule', cache.status())
                self.assertIn('fund_holdings_status', self.store.overview())
        path = self.write('QQQM.json', {})
        path.write_text('{broken json')
        self.assertEqual(cache.load_all(), {})

    def test_public_file_symlinks_are_not_followed(self):
        outside = Path(self.tmp.name)/'other.json'
        outside.write_text(json.dumps(self.envelope()))
        self.root.mkdir(exist_ok=True)
        (self.root/'QQQM.json').symlink_to(outside)
        self.assertNotIn('QQQM', cache.load_all())

    def test_memory_results_are_detached_from_caller_mutation(self):
        self.write('QQQM.json', self.envelope())
        first = cache.load_all(); first['QQQM']['holdings'][0]['weight'] = .01
        self.assertEqual(cache.load_all()['QQQM']['holdings'][0]['weight'], 1)

    def test_failed_manual_refresh_keeps_original_payload_asof_and_fetch_time(self):
        envelope = self.envelope()
        path = self.write('QQQM.json', envelope)
        original = path.read_bytes()
        before = self.digest()
        def failed(url): raise OSError('synthetic unavailable')
        cache.start_refresh(self.store, background=False, root=self.root, fetcher=failed)
        self.assertEqual(path.read_bytes(), original)
        current = cache.load_all()['QQQM']
        self.assertEqual(current['as_of'], envelope['payload']['effectiveBusinessDate'])
        self.assertEqual(current['fetched_at'], envelope['fetched_at'])
        self.assertEqual(cache.status()['sources']['QQQM']['status'], 'failed')
        self.assertEqual(self.digest(), before)

    def test_source_date_regression_preserves_newer_original_without_redating(self):
        self.write('QQQM.json', self.envelope())
        before = (self.root/'QQQM.json').read_bytes()
        state = cache.refresh(['QQQM'], root=self.root, fetcher=lambda u: payload(day='2026-11-10'))
        self.assertEqual((self.root/'QQQM.json').read_bytes(), before)
        self.assertEqual(state['sources']['QQQM']['status'], 'failed')
        self.assertTrue(any('倒退' in e for e in state['sources']['QQQM']['errors']))

    def test_successful_manual_refresh_is_public_only_and_has_no_ledger_side_effects(self):
        before = self.digest()
        cache.start_refresh(self.store, background=False, fetcher=lambda u: payload())
        self.assertEqual(self.digest(), before)
        self.assertIn('QQQM', cache.load_all())
        state = cache.status()
        self.assertEqual(state['last_attempt_status'], 'success')
        self.assertEqual(state['sources']['QQQM']['as_of'], '2026-11-11')
        self.assertFalse(cache._running)

    def test_due_obeys_auto_sync_daily_attempts_and_only_due_fund(self):
        self.add_position('QQQ')
        with self.store.db() as db: self.store.put_setting(db, 'auto_sync', False)
        with patch.object(cache, 'start_refresh') as started:
            self.assertFalse(cache.due(self.store, at=self.instant))
            started.assert_not_called()
        with self.store.db() as db: self.store.put_setting(db, 'auto_sync', True)
        self.write('state.json', {'sources': {
            'QQQ': {'last_attempt_at': self.instant.isoformat()},
            'QQQM': {'last_attempt_at': (self.instant-timedelta(days=1)).isoformat()}}})
        with patch.object(cache, 'start_refresh') as started:
            self.assertTrue(cache.due(self.store, at=self.instant))
            self.assertEqual(started.call_args.kwargs['only_symbols'], ['QQQM'])
        self.write('state.json', {'sources': {s: {'last_attempt_at': self.instant.isoformat()}
            for s in ('QQQ', 'QQQM')}})
        with patch.object(cache, 'start_refresh') as started:
            self.assertFalse(cache.due(self.store, at=self.instant))
            started.assert_not_called()

    def test_existing_fund_waits_until_nine_and_new_fund_can_bootstrap(self):
        earlier = self.instant.replace(hour=8)
        self.write('state.json', {'sources': {'QQQM': {
            'last_attempt_at': (self.instant-timedelta(days=1)).isoformat()}}})
        with patch.object(cache, 'start_refresh') as started:
            self.assertFalse(cache.due(self.store, at=earlier)); started.assert_not_called()
        self.write('state.json', {'sources': {}})
        with patch.object(cache, 'start_refresh') as started:
            self.assertTrue(cache.due(self.store, at=earlier))
            self.assertEqual(started.call_args.kwargs['only_symbols'], ['QQQM'])

    def test_manual_selection_intersects_actual_active_current_fund_positions(self):
        self.add_position('QQQ')
        self.add_position('AAPL')
        self.add_position('VOO', asset_class='cash')
        calls = []
        cache.start_refresh(self.store, background=False, only_symbols=['QQQ', 'VOO', 'AAPL'],
            fetcher=lambda u: calls.append(u) or payload('QQQ'))
        self.assertEqual(calls, [source.FUNDS['QQQ']['url']])

    def test_thread_failure_is_recorded_and_releases_global_running_flag(self):
        with patch.object(cache, 'refresh', side_effect=RuntimeError('synthetic storage failure')):
            cache.start_refresh(self.store, background=False)
        self.assertFalse(cache._running)
        self.assertEqual(cache.status()['last_attempt_status'], 'failed')
        self.assertIn('synthetic storage failure', cache.status()['error'])

    def test_write_original_preserves_actual_collection_clock_and_computes_payload_hash(self):
        collected = self.instant.replace(hour=7, minute=5, second=0).isoformat()
        original = payload()
        with patch.object(source, '_fetch', side_effect=AssertionError('network during import')):
            value = cache.write_original('QQQM', original, collected, root=self.root)
            loaded = cache.load_all(self.root)['QQQM']
        self.assertEqual(value['fetched_at'], collected)
        self.assertEqual(loaded['fetched_at'], collected)
        self.assertEqual(loaded['as_of'], '2026-11-11')
        expected = hashlib.sha256(json.dumps(original, ensure_ascii=False,
            sort_keys=True, allow_nan=False).encode()).hexdigest()
        self.assertEqual(value['raw_sha256'], expected)
        self.assertEqual(json.loads((self.root/'QQQM.json').read_text())['sha256'], expected)

    def test_write_original_rejects_future_preasof_naive_and_mismatched_originals(self):
        bad_times = [(self.instant+timedelta(days=1)).isoformat(),
            '2026-11-01T07:05:00+08:00', self.instant.replace(tzinfo=None).isoformat()]
        for collected in bad_times:
            with self.subTest(collected=collected), self.assertRaises(ValueError):
                cache.write_original('QQQM', payload(), collected, root=self.root)
        bad = payload(); bad['cusip'] = source.FUNDS['QQQ']['cusip']
        with self.assertRaises(ValueError):
            cache.write_original('QQQM', bad, self.instant.isoformat(), root=self.root)
        self.assertFalse((self.root/'QQQM.json').exists())

    def test_import_originals_verifies_envelopes_and_preserves_clock_without_network_or_ledger_writes(self):
        incoming = Path(self.tmp.name)/'incoming'
        collected = self.instant.replace(hour=7, minute=5, second=0).isoformat()
        cache.write_original('QQQM', payload(), collected, root=incoming)
        before = self.digest()
        with patch.object(source, '_fetch', side_effect=AssertionError('network during import')):
            result = cache.import_originals(incoming, root=self.root)
            loaded = cache.load_all(self.root)['QQQM']
        self.assertEqual(result, {'QQQM': '2026-11-11'})
        self.assertEqual(loaded['fetched_at'], collected)
        self.assertEqual(self.digest(), before)

    def test_import_rejects_broken_hash_and_source_identity_envelopes(self):
        incoming = Path(self.tmp.name)/'incoming'
        incoming.mkdir()
        for edits in ({'sha256': 'invalid'}, {'symbol': 'QQQ'},
                      {'url': source.FUNDS['QQQ']['url']}):
            with self.subTest(edits=edits):
                bad = self.envelope(**edits)
                (incoming/'QQQM.json').write_text(json.dumps(bad))
                cache._memory.clear()
                with patch.object(source, '_fetch', side_effect=AssertionError('network during invalid import')):
                    self.assertEqual(cache.import_originals(incoming, root=self.root), {})
                self.assertFalse((self.root/'QQQM.json').exists())

    def test_older_asof_import_preserves_current_newer_payload_and_collection_clock(self):
        incoming = Path(self.tmp.name)/'incoming'
        cache.write_original('QQQM', payload(day='2026-11-12'), self.instant.isoformat(), root=self.root)
        current = (self.root/'QQQM.json').read_bytes()
        cache.write_original('QQQM', payload(day='2026-11-11'),
            self.instant.replace(hour=7, minute=5).isoformat(), root=incoming)
        result = cache.import_originals(incoming, root=self.root)
        self.assertEqual(result['QQQM'], 'retained_newer_or_invalid')
        self.assertEqual((self.root/'QQQM.json').read_bytes(), current)
        self.assertEqual(cache.load_all()['QQQM']['as_of'], '2026-11-12')

    def test_same_asof_older_collection_cannot_overwrite_more_recent_original(self):
        cache.write_original('QQQM', payload(), self.instant.isoformat(), root=self.root)
        current = (self.root/'QQQM.json').read_bytes()
        older = self.instant.replace(hour=7, minute=5).isoformat()
        with self.assertRaises(ValueError):
            cache.write_original('QQQM', payload(), older, root=self.root)
        self.assertEqual((self.root/'QQQM.json').read_bytes(), current)

    def test_import_revalidates_payload_if_envelope_changes_after_initial_verification(self):
        incoming = Path(self.tmp.name)/'incoming'
        cache.write_original('QQQM', payload(), self.instant.isoformat(), root=incoming)
        real_load = cache.load_all
        def verified_then_replaced(root=None):
            verified = real_load(root)
            if root is not None and Path(root) == incoming:
                path = incoming/'QQQM.json'
                envelope = json.loads(path.read_text())
                envelope['payload']['holdings'][0]['percentageOfTotalNetAssets'] = 50
                # Keep the old digest: this replacement is not a checked original.
                path.write_text(json.dumps(envelope))
            return verified
        with patch.object(cache, 'load_all', side_effect=verified_then_replaced):
            result = cache.import_originals(incoming, root=self.root)
        self.assertFalse((self.root/'QQQM.json').exists(),
            'a second unverified read must not be rehashed into a trusted original')
        self.assertNotEqual(result.get('QQQM'), '2026-11-11')


if __name__ == '__main__': unittest.main()
