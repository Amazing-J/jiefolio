from tests import support
"""Only synthetic, pre-existing positions and original market responses."""
from contextlib import ExitStack
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlsplit

import app
import connectors
import dividend_public_cache as public
import portfolio_tools
import stock_research_data
from tests.test_quote_collector_flow import Clock
from tests.test_public_quote_recovery import chart
from tests.test_futu_quote_cache import Frame


def denied(url):
    error = HTTPError(url, 403, 'Denied', {}, None)
    error.close()
    raise error


class BatchRecoveryTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.at = datetime(2026, 11, 10, 9, 5, tzinfo=app.TZ)
        stack.enter_context(patch.object(Clock, 'at', self.at))
        for module in (app, public, connectors, stock_research_data, portfolio_tools):
            stack.enter_context(patch.object(module, 'datetime', Clock))
        stack.enter_context(patch.object(public, 'DEFAULT_ROOT', self.root/'public'))
        self.queue = stack.enter_context(patch.object(public, '_enqueue'))
        self.addCleanup(self.queue.assert_not_called)
        self.fetch = stack.enter_context(patch.object(app, 'fetch_json', side_effect=denied))
        stack.enter_context(patch.object(app, 'YAHOO_DIRECT_ENABLED', True))
        self.auto = stack.enter_context(patch.object(connectors.Integrations, 'automatic',
            return_value={'status':'success', 'results':[dict(ok=True, provider='futu', account_id='managed')]}))
        stack.enter_context(patch.object(app, 'fetch_fx_rates',
            return_value=(app.today(), {'USD':7, 'HKD':.9}, '合成')))
        stack.enter_context(patch.object(app.market_radar, 'refresh', return_value=[]))
        self.store = self.tenant('a')

    def tenant(self, name):
        store = support.ScheduledStore(self.root/(name+'.db'), seed=False)
        with store.db() as db:
            db.executemany("INSERT INTO fx VALUES(?,?,?,'合成','')",
                           [(c, r, app.today()) for c, r in [('CNY', 1), ('USD', 7), ('HKD', .9)]])
        return store

    def old_row(self, ident, symbol='SYNQ', store=None, **changes):
        store = store or self.store
        currency = 'HKD' if symbol.endswith('.HK') else 'USD'
        with store.db() as db:
            account = store.account(db, ident, currency)
            return store.insert_position(db, dict(dict(id=ident, name='合成股票', account_id=account,
                currency=currency, symbol=symbol, quote_symbol=symbol, quantity=2, cost_basis=80,
                price=99, asset_class='equity', strategy='direct', region='OTHER', provider='yahoo',
                quote_date='2026-11-02', quote_source='已存估值', sync_error='原有异常'), **changes))

    def row(self, ident, store=None):
        with (store or self.store).db() as db:
            return dict(db.execute('SELECT * FROM positions WHERE id=?', (ident,)).fetchone())

    def publish(self, symbol='SYNQ', **meta):
        payload = chart(symbol, age=1, price=110)
        payload['chart']['result'][0]['meta'].update(meta)
        url = (f'https://query1.finance.yahoo.com/v8/finance/chart/{symbol}'
               '?interval=1d&events=div,splits&period1=1600000000&period2=1800000000')
        public.write_payload(url, payload)

    def assert_preserved(self, before, store=None):
        after = self.row(before['id'], store)
        self.assertTrue(after['sync_error'])
        self.assertEqual(dict(after, sync_error=before['sync_error']), before)

    def test_bare_legacy_and_canonical_hk_share_one_verified_original_after_restart(self):
        self.old_row('old', '1234.HK', quote_symbol='01234')
        self.old_row('canonical', '1234.HK')
        self.old_row('broker', '1234.HK', price=110.01, sync_error='', quote_date='2026-11-09')
        with self.store.db() as db:
            db.execute("UPDATE positions SET symbol='HK.01234' WHERE id='old'")
            db.execute("INSERT INTO account_links SELECT 'futu','demo',account_id,1,NULL FROM positions WHERE id='broker'")
        managed = self.row('broker')
        self.auto.return_value['results'][0]['account_id'] = managed['account_id']
        self.assertTrue(app.daily_update(self.store, self.at))
        self.assertIn('403', self.row('old')['sync_error'])
        self.publish('1234.HK')
        self.store = support.ScheduledStore(self.store.path, seed=False)
        with patch.object(public, 'read_chart', wraps=public.read_chart) as read:
            self.assertFalse(app.daily_update(self.store, self.at+timedelta(minutes=59)))
            self.assertTrue(app.daily_update(self.store, self.at+timedelta(minutes=60)))
            self.assertFalse(app.daily_update(self.store, self.at+timedelta(minutes=61)))
        for ident in ('old', 'canonical'):
            row = self.row(ident)
            self.assertEqual((row['price'], row['quote_date'], row['sync_error']), (110, '2026-11-09', ''))
        self.assertEqual(self.row('old')['quote_symbol'], '01234')
        self.assertEqual(self.row('broker'), managed)
        self.assertEqual(self.store.overview()['asset_update_summary']['quote_notice'], 'cached_profile_pending')
        read.assert_called_once_with('1234.HK')
        self.auto.assert_called_once()

    def test_stale_direct_response_cannot_hide_a_newer_original(self):
        for symbol in ('SYNQ', '1234.HK'):
            self.old_row(symbol, symbol)
            self.publish(symbol)
        def delayed(url):
            return chart(urlsplit(url).path.split('/')[-1], age=7)
        self.fetch.side_effect = delayed
        app.sync_quotes(self.store)
        for ident in ('SYNQ', '1234.HK'):
            row = self.row(ident)
            self.assertEqual((row['price'], row['quote_date'], row['sync_error']), (110, '2026-11-09', ''))
            self.assertIn('公开缓存', row['quote_source'])

    def test_same_batch_chart_preserves_real_time_even_when_dividend_parsing_fails(self):
        for ident in ('one', 'two'):
            self.old_row(ident)
        self.old_row('managed', price=121.02, sync_error='', quote_date='2026-11-09')
        with self.store.db() as db:
            db.execute("INSERT INTO account_links SELECT 'tos','demo',account_id,1,NULL FROM positions WHERE id='managed'")
        managed = self.row('managed')
        self.store.capture('2026-11-02')
        before = self.store.snapshots()
        def transport(url):
            if 'range=5d' in url:
                denied(url)
            data = chart(age=1, price=121)
            data['chart']['result'][0]['events'] = {'dividends':{'x':{}}}
            return data
        self.fetch.side_effect = transport
        app.sync_quotes(self.store)
        for ident in ('one', 'two'):
            row = self.row(ident)
            self.assertEqual((row['price'], row['quote_date'], row['sync_error']), (121, '2026-11-09', ''))
            self.assertEqual((row['cost_basis'], row['quantity']), (80, 2))
        self.assertEqual(self.row('managed'), managed)
        self.assertEqual(before, self.store.snapshots()[:1])
        self.assertEqual(sum('range=5d' in a.args[0] for a in self.fetch.call_args_list), 2)

    def test_only_profile_failure_does_not_repull_quotes_or_accounts(self):
        self.old_row('one')
        def transport(url):
            if 'range=2y' in url:
                raise OSError('missing product details')
            return chart(age=1, price=121)
        self.fetch.side_effect = transport
        self.assertTrue(app.daily_update(self.store, self.at))
        self.assertEqual(self.row('one')['price'], 121)
        self.assertTrue(any(x.get('error') for x in self.store.sync_state['results']))
        restarted = support.ScheduledStore(self.store.path, seed=False)
        self.assertFalse(app.daily_update(restarted, self.at + timedelta(hours=1)))
        self.auto.assert_called_once()
        self.assertEqual(sum('range=5d' in a.args[0] for a in self.fetch.call_args_list), 1)

    def test_quote_failure_does_not_repull_healthy_accounts_on_retry(self):
        self.old_row('one')
        self.assertTrue(app.daily_update(self.store, self.at))
        restarted = support.ScheduledStore(self.store.path, seed=False)
        self.assertTrue(app.daily_update(restarted, self.at+timedelta(hours=1)))
        self.auto.assert_called_once()
        self.assertIn('403', self.row('one')['sync_error'])
        self.assertEqual(self.row('one')['price'], 99)

    def test_selected_market_snapshot_recovers_failed_rows_once_without_switching_sources(self):
        for ident in ('one', 'two', 'three'):
            self.old_row(ident)
        self.publish()
        with self.store.db() as db:
            self.store.put_setting(db, 'stock_source', 'futu')
        with patch.object(self.store.integrations, 'futu_context') as context:
            snapshot = context.return_value.get_market_snapshot
            snapshot.side_effect = [(1, 'batch failed'), (1, 'first lookup failed'),
                (0, Frame([dict(code='US.SYNQ', last_price=123, update_time='2026-11-09 16:00:00')]))]
            app.sync_quotes(self.store)
        for ident in ('one', 'two', 'three'):
            row = self.row(ident)
            self.assertEqual((row['price'], row['quote_date'], row['sync_error']), (123, '2026-11-09', ''))
            self.assertIn('富途', row['quote_source'])
        self.assertEqual(snapshot.call_count, 3)
        self.fetch.assert_not_called()

    def test_two_tenants_with_identical_ids_cannot_share_a_batch_or_account_values(self):
        other = self.tenant('b')
        self.old_row('same')
        self.old_row('same', store=other, price=43)
        self.old_row('managed', store=other, price=543, quote_date='2026-11-09')
        with other.db() as db:
            db.execute("INSERT INTO account_links SELECT 'futu','demo',account_id,1,NULL FROM positions WHERE id='managed'")
        before = self.row('same', other)
        self.fetch.side_effect = lambda url: denied(url) if 'range=5d' in url else chart(age=1, price=125)
        app.sync_quotes(self.store)
        self.fetch.side_effect = denied
        app.sync_quotes(other)
        self.assert_preserved(before, other)
        self.assertEqual(self.row('same')['price'], 125)
        self.assertEqual(self.row('managed', other)['price'], 543)
        self.assertFalse(public.DEFAULT_ROOT.exists())

    def test_recovery_uses_market_clock_and_rejects_missing_or_conflicting_evidence(self):
        self.old_row('one')
        before = self.row('one')
        for changes in (dict(symbol='OTHER'), dict(currency='HKD'), dict(exchangeTimezoneName='Asia/Hong_Kong'),
                        dict(exchangeName='HKG'), dict(instrumentType='FUTURE'), dict(regularMarketTime=None),
                        dict(regularMarketPrice=None), dict(regularMarketTime=self.at.timestamp()+1),
                        dict(regularMarketTime=(self.at-timedelta(days=1)).timestamp()),  # New York Sunday
                        dict(firstTradeDate=(self.at-timedelta(days=3)).timestamp())):
            data = chart(age=1, price=115)
            data['chart']['result'][0]['meta'].update(changes)
            self.fetch.side_effect = lambda url: denied(url) if 'range=5d' in url else data
            with self.subTest(changes=changes):
                app.sync_quotes(self.store, force_profiles=True)
                self.assert_preserved(before)

    def test_disagreeing_raw_charts_cannot_replace_the_prior_price(self):
        self.old_row('one')
        before = self.row('one')
        self.publish(exchangeName='NMS')
        for changes in (dict(regularMarketPrice=111), dict(exchangeName='NYQ'), dict(instrumentType='ETF')):
            data = chart(age=1, price=110)
            data['chart']['result'][0]['meta'].update(changes)
            self.fetch.side_effect = lambda url: denied(url) if 'range=5d' in url else data
            with self.subTest(changes=changes):
                app.sync_quotes(self.store, force_profiles=True)
                self.assert_preserved(before)

    def test_same_day_older_split_and_wrong_share_class_are_checked_per_holding(self):
        self.old_row('valid', quote_date='2026-11-06')
        self.old_row('split')
        self.old_row('same', quote_date='2026-11-09')
        self.old_row('newer', quote_date='2026-11-10')
        self.old_row('class', 'SYNQ-A', quote_symbol='SYNQ')
        self.old_row('wrong', currency='HKD')
        protected = [self.row(i) for i in ('split', 'same', 'newer', 'class', 'wrong')]
        data = chart(age=1, price=115)
        data['chart']['result'][0]['events'] = dict(splits={'x':dict(date=(self.at-timedelta(days=5)).timestamp())})
        self.fetch.side_effect = lambda url: denied(url) if 'range=5d' in url else data
        app.sync_quotes(self.store)
        self.assertEqual(self.row('valid')['price'], 115)
        for before in protected:
            self.assert_preserved(before)

    def test_profile_exception_does_not_cancel_a_valid_automatic_observation(self):
        self.old_row('one')
        self.publish()
        with patch.object(self.store.tools, 'refresh_market', side_effect=ValueError('bad profile')):
            results = app.sync_quotes(self.store)
        self.assertEqual(self.row('one')['price'], 110)
        self.assertTrue(any(r.get('scope') == 'profile' and r['error'] for r in results))

    def test_direct_same_day_fetch_clears_a_prior_error_and_accepts_a_new_price(self):
        self.old_row('one', quote_date='2026-11-09')
        for price in (99, 120):
            with self.store.db() as db:
                db.execute("UPDATE positions SET sync_error='断线' WHERE id='one'")
            self.fetch.side_effect = lambda url: chart(age=1, price=price)
            app.sync_quotes(self.store)
            row = self.row("one")
            self.assertEqual((row["price"], row["quote_date"], row["sync_error"]), (price, "2026-11-09", ""))
