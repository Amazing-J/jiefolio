from tests import support
"""Replay the actual public collector, manifest and daily quotes in isolated directories."""
from contextlib import ExitStack
from datetime import date, datetime
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import app
import connectors
import dividend_public_cache as public
import portfolio_tools
import stock_research_data
from tests.test_public_quote_recovery import chart


class Clock(datetime):
    at = datetime(2026, 11, 9, 7, 30, tzinfo=app.TZ)

    @classmethod
    def now(cls, tz=None):
        return cls.at.astimezone(tz)


class CollectorFlowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        stack = ExitStack()
        self.addCleanup(stack.close)
        for module in (app, connectors, public, portfolio_tools, stock_research_data):
            stack.enter_context(patch.object(module, 'datetime', Clock))
        stack.enter_context(patch.object(public, 'DEFAULT_ROOT', self.root/'cloud'))
        stack.enter_context(patch.object(app.market_radar, 'INSTRUMENTS', ()))
        self.calls = []
        stack.enter_context(patch.object(app, 'fetch_json', side_effect=self.transport))
        stack.enter_context(patch.object(app, 'YAHOO_DIRECT_ENABLED', True))

    def new_store(self, name='assets.db'):
        self.calls.clear()
        self.at(9, 7, 30)
        self.store = support.ScheduledStore(self.root/name, seed=False)
        with self.store.db() as db:
            db.executemany("INSERT INTO fx VALUES(?,?,?,'合成','')",
                           [(c, r, app.today()) for c, r in [('CNY', 1), ('USD', 7), ('HKD', .9)]])

    @staticmethod
    def at(day, hour, minute=0):
        Clock.at = datetime(2026, 11, day, hour, minute, tzinfo=app.TZ)
        return Clock.at

    def transport(self, url):
        if urlsplit(url).hostname == 'api.frankfurter.dev':
            return dict(date=app.today(), rates=dict(CNY=7, HKD=7.8))
        self.calls.append(url)
        error = HTTPError(url, 403, 'Forbidden', {}, None)
        error.close()
        raise error

    def add(self, symbol, account='公开'):
        return self.store.save_position(dict(account=account, name='合成股票', symbol=symbol, provider='yahoo',
            currency='HKD' if symbol.endswith('.HK') else 'USD', quantity=3, price=99, asset_class='equity',
            quote_date='2026-11-06', _resolved_quote_source='富途 OpenAPI · 权限内最新行情'))

    def publish(self, symbol, trade_day, price=121):
        # The real collector builds its own six-year query. Never supply a
        # precomputed chart URL, cache key or path to either side of this test.
        urls = []
        def source(url):
            if '/chart/' not in url:
                raise OSError('no synthetic financial reports')
            urls.append(url)
            age = (Clock.at.date()-date(2026, 11, trade_day)).days
            return chart(symbol, age=age, price=price)
        currency = 'HKD' if symbol.endswith('.HK') else 'USD'
        url=f'https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?period1=1514764800&period2=1794268800&interval=1d&events=div%2Csplits'
        public.write_payload(url, source(url),fetched_at=Clock.at)
        self.assertEqual(len(urls),1)
        self.assertEqual(public.read_chart(symbol)[1], Clock.at)

    def run_slot(self, day, hour):
        self.assertTrue(app.daily_update(self.store, self.at(day, hour, 5 if hour in (9, 10) else 0)))
        state = self.store.overview()
        status = state['settings']['daily_update_status']
        self.assertEqual(status['outcome'], 'partial')
        self.assertIsNone(status['last_success_at'])
        self.assertEqual(public.pending_urls(), [])
        return state

    def restart(self):
        self.store = support.ScheduledStore(self.store.path, seed=False)
        return self.store.overview()

    def test_same_session_403_then_next_trade_date_via_real_collector(self):
        for symbol, next_day, next_hour in [('87654.HK', 9, 18), ('SYNQ', 10, 9)]:
            with self.subTest(symbol=symbol):
                self.new_store(symbol+'.db')
                self.add(symbol)
                self.publish(symbol, 6, price=99 if next_day == 9 else 121)
                first = self.run_slot(9, 9)
                self.assertEqual(sum('range=5d' in u for u in self.calls), 2)
                self.assertEqual(sum('range=2y' in u for u in self.calls), 2)
                for state in (first, self.restart()):
                    row = state['positions'][0]
                    self.assertEqual((row['price'], row['quote_date']), (99, '2026-11-06'))
                    self.assertIn('富途', row['quote_source'])
                    self.assertIn('403', row['sync_error'])
                    self.assertEqual(state['asset_update_summary']['status'], 'error')
                self.assertFalse(app.daily_update(self.store, self.at(9, 10, 4)))
                self.assertIn('403', self.run_slot(9, 10)['positions'][0]['sync_error'])
                self.assertFalse(app.daily_update(self.store, self.at(9, 11)))
                if next_day == 10:
                    self.at(9, 17, 30)
                    self.publish(symbol, 6)
                    self.assertIn('403', self.run_slot(9, 18)['positions'][0]['sync_error'])
                self.at(next_day, next_hour-1, 30)
                self.publish(symbol, 9)
                fresh = self.run_slot(next_day, next_hour)
                row = fresh['positions'][0]
                self.assertEqual((row['price'], row['quote_date'], row['sync_error']), (121, '2026-11-09', ''))
                self.assertIn('公开缓存', row['quote_source'])
                self.assertEqual(fresh['health']['errors'], 0)
                reopened = self.restart()
                for state in (fresh, reopened):
                    summary = state['asset_update_summary']
                    self.assertNotIn('_cached_profile_misses', state['sync'])
                    self.assertEqual(summary['status'], 'partial')
                    self.assertEqual(summary['quote_notice'], 'cached_profile_pending')
                    self.assertEqual(summary['coverage']['errors'], 0)
                self.assertEqual(fresh['asset_update_summary']['sync_result_counts']['failed'], 1)
                self.assertEqual(reopened['asset_update_summary']['sync_result_counts']['failed'], 0)
                self.assertEqual(reopened['settings']['daily_update_status']['outcome'], 'partial')
                with self.store.db() as db:
                    self.assertIn('403', db.execute("SELECT error FROM market_profiles").fetchone()[0])
                retry = self.run_slot(next_day, next_hour+1)
                self.assertEqual(retry['settings']['daily_update_status']['attempt_count'], 2)
                cached = next(r for r in retry['sync']['results'] if r.get('outcome') == 'cached')
                self.assertIsNone(cached['ok'])
                self.assertIn('403', cached['warning'])
                for key in ('price', 'quote_date', 'quote_source', 'updated_at'):
                    self.assertEqual(retry['positions'][0][key], row[key])
                self.assertFalse(app.daily_update(self.store, self.at(next_day, next_hour+2)))

    def test_same_closed_market_price_recollected_at_a_later_time_is_not_a_new_quote(self):
        self.new_store()
        self.add('87654.HK')
        self.at(9, 17, 30)
        self.publish('87654.HK', 9)
        prior = self.run_slot(9, 18)['positions'][0]
        self.restart()
        self.at(10, 7, 30)
        self.publish('87654.HK', 9)
        checked = self.run_slot(10, 9)
        row = checked['positions'][0]
        for key in ('price', 'quote_date', 'quote_source', 'updated_at', 'sync_error'):
            self.assertEqual(row[key], prior[key])
        cached = next(r for r in checked['sync']['results'] if r.get('outcome') == 'cached')
        self.assertIsNone(cached['ok'])
        self.assertEqual(cached['source'], prior['quote_source'])
        self.assertIn('403', cached['warning'])
        self.assertEqual(checked['asset_update_summary']['quote_notice'], 'cached_profile_pending')
        self.at(10, 17, 30)
        self.publish('87654.HK', 9, price=135)
        conflict = self.run_slot(10, 18)['positions'][0]
        self.assertEqual(conflict['price'], 121)
        self.assertIn('403', conflict['sync_error'])
        self.assertEqual(conflict['quote_status'], 'error')
        self.assertNotIn('quote_notice', self.restart()['asset_update_summary'])
        self.at(11, 7, 30)
        self.publish('87654.HK', 9)
        self.assertIn('403', self.run_slot(11, 9)['positions'][0]['sync_error'])

    def test_delayed_original_is_used_on_the_one_retry_after_restart(self):
        self.new_store()
        self.add('87654.HK')
        self.assertIn('403', self.run_slot(9, 18)['positions'][0]['sync_error'])
        self.restart()
        self.at(9, 18, 20)
        self.publish('87654.HK', 9)
        self.assertFalse(app.daily_update(self.store, self.at(9, 18, 59)))
        self.assertEqual(self.store.overview()['positions'][0]['price'], 99)
        row = self.run_slot(9, 19)['positions'][0]
        self.assertEqual((row['price'], row['quote_date'], row['sync_error']), (121, '2026-11-09', ''))
        self.assertIn('18:20', row['quote_source'])
        self.assertFalse(app.daily_update(self.store, self.at(9, 20)))

    def test_actual_account_failure_stays_visible_with_a_recovered_quote(self):
        self.new_store()
        self.add('87654.HK')
        managed = self.add('87654.HK', account='托管')
        with self.store.db() as db:
            # Intentionally unconfigured, so automatic() fails before any SDK I/O.
            db.execute("INSERT INTO account_links SELECT 'futu','demo',account_id,1,NULL FROM positions WHERE id=?", (managed,))
        self.at(9, 17, 30)
        self.publish('87654.HK', 9)
        for state in (self.run_slot(9, 18), self.restart()):
            rows = {p['account']:p for p in state['positions']}
            self.assertEqual(rows['公开']['price'], 121)
            self.assertEqual(rows['公开']['sync_error'], '')
            self.assertEqual(rows['托管']['price'], 121)
            with self.store.db() as db:
                self.assertEqual(db.execute('SELECT price FROM positions WHERE id=?', (managed,)).fetchone()[0], 99)
            self.assertIn('配置', rows['托管']['sync_error'])
            self.assertEqual(state['asset_update_summary']['status'], 'error')
            self.assertEqual(state['asset_update_summary']['coverage']['errors'], 1)
            self.assertNotIn('quote_notice', state['asset_update_summary'])

    def test_manual_direct_recovery_overrides_old_batch_and_unrelated_radar_failure(self):
        self.new_store()
        self.add('87654.HK')
        self.at(9, 17, 30)
        self.publish('87654.HK', 9)
        self.run_slot(9, 18)
        self.at(10, 8)
        def direct(url):
            return self.transport(url) if 'frankfurter' in url else chart('87654.HK', age=1, price=121)
        with patch.object(app, 'fetch_json', side_effect=direct):
            app.sync_quotes(self.store)
            recovered = self.store.overview()
            self.assertEqual(recovered['settings']['daily_update_status']['outcome'], 'partial')
            with patch.object(app.market_radar, 'refresh', return_value=[dict(key='test', ok=False)]):
                radar = self.run_slot(10, 9)
        for state in (recovered, radar, self.restart()):
            self.assertNotIn('缓存', state['positions'][0]['quote_source'])
            self.assertEqual(state['asset_update_summary']['status'], 'ready')
            self.assertNotIn('quote_notice', state['asset_update_summary'])

    def test_no_product_claim_from_an_unrelated_missing_or_older_profile(self):
        self.new_store()
        self.add('87654.HK')
        self.at(9, 17, 30)
        self.publish('87654.HK', 9)
        self.run_slot(9, 18)
        with self.store.db() as db:
            db.execute('DROP TABLE market_profiles')
            db.execute("DELETE FROM settings WHERE key LIKE 'daily_update_%'")
        legacy = self.restart()
        self.assertEqual(legacy['asset_update_summary']['quote_notice'], 'cached')
        with self.store.db() as db:
            for symbol, currency in [('SYNQ', 'HKD'), ('87654.HK', 'USD')]:
                db.execute("INSERT INTO market_profiles VALUES('yahoo',?,?,'{}',?,'403')",
                           (symbol, currency, app.now()))
        for stamp in (None, '2026-11-08T18:00:00+08:00', 'bad', '2026-11-11T08:00:00+08:00'):
            if stamp:
                with self.store.db() as db:
                    db.execute("INSERT OR REPLACE INTO market_profiles VALUES('yahoo','87654.HK','HKD','{}',?,'403')", (stamp,))
            summary = self.restart()['asset_update_summary']
            self.assertEqual(summary['status'], 'partial')
            self.assertEqual(summary['quote_notice'], 'cached')
        self.at(15, 8)
        stale = self.restart()
        self.assertEqual(stale['positions'][0]['price'], 121)
        self.assertEqual(stale['positions'][0]['quote_status'], 'stale')
        self.assertEqual(stale['asset_update_summary']['coverage']['stale'], 1)
        self.assertNotIn('quote_notice', stale['asset_update_summary'])

    def test_stale_manual_record_does_not_turn_profile_failure_into_price_failure(self):
        self.new_store()
        self.add('87654.HK')
        self.store.save_position(dict(account='旧记录', name='现金', provider='manual', currency='CNY',
                                      asset_class='cash', quantity=1, price=50, quote_date='2026-08-01'))
        self.at(9, 17, 30)
        self.publish('87654.HK', 9)
        for state in (self.run_slot(9, 18), self.restart()):
            summary = state['asset_update_summary']
            self.assertEqual(summary['status'], 'partial')
            self.assertEqual(summary['quote_notice'], 'cached_profile_pending')
            self.assertEqual(summary['coverage']['stale'], 1)

    def test_newer_success_in_another_store_supersedes_only_the_matching_failure(self):
        self.new_store()
        self.add('87654.HK')
        self.at(9, 17, 30)
        self.publish('87654.HK', 9)
        self.run_slot(9, 18)
        other = support.ScheduledStore(self.store.path, seed=False)
        self.at(9, 18, 20)
        with other.db() as db:
            db.execute("INSERT INTO market_profiles VALUES('yahoo','SYNQ','USD','{}',?,'')", (app.now(),))
        self.assertEqual(self.store.overview()['asset_update_summary']['quote_notice'], 'cached_profile_pending')
        with patch.object(app, 'fetch_json', side_effect=lambda url:
                          self.transport(url) if 'frankfurter' in url else chart('87654.HK', age=0)):
            other.tools.refresh_market(app.fetch_json, app.yahoo_quote, app.fund_quote)
            summary = self.store.overview()['asset_update_summary']
            self.assertEqual(summary['quote_notice'], 'cached')
            self.assertEqual(summary['sync_result_counts']['failed'], 1)
            self.at(9, 18, 30)
            app.sync_quotes(other)
        for state in (self.store.overview(), self.restart()):
            self.assertEqual(state['asset_update_summary']['status'], 'ready')
            self.assertNotIn('quote_notice', state['asset_update_summary'])

    def test_other_quote_or_missing_fx_takes_priority_over_cache(self):
        self.new_store()
        self.add('87654.HK')
        other = self.add('SYNQ')
        self.at(9, 17, 30)
        self.publish('87654.HK', 9)
        for state in (self.run_slot(9, 18), self.restart()):
            self.assertEqual(state['health']['errors'], 1)
            self.assertEqual(state['asset_update_summary']['status'], 'error')
            self.assertNotIn('quote_notice', state['asset_update_summary'])
            self.assertIn('403', next(r for r in state['positions'] if r['id']==other)['sync_error'])
        with self.store.db() as db:
            db.execute('UPDATE positions SET active=0 WHERE id=?', (other,))
            db.execute("DELETE FROM fx WHERE currency='HKD'")
        missing = self.restart()
        self.assertEqual(missing['missing_fx'], ['HKD'])
        self.assertIsNone(missing['total'])
        self.assertEqual(missing['asset_update_summary']['status'], 'error')
        self.assertNotIn('quote_notice', missing['asset_update_summary'])
