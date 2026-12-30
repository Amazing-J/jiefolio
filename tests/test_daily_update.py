from tests import support
"""Preparation windows use synthetic stores and mocked source I/O only."""
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import app
from app import Store, TZ, daily_update, sync_quotes, today


class DailyUpdateTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/'synthetic.db';self.store=support.ScheduledStore(self.path,seed=False)

    def settings(self,store=None):
        store=store or self.store
        with store.db() as db:return store.get_settings(db)

    def test_two_collection_windows_and_restart_deduplication(self):
        at=datetime(2026,11,6,9,5,tzinfo=TZ)
        with patch('app.sync_quotes',return_value=[]) as sync,patch('app.market_radar.refresh',return_value=[]) as radar:
            self.assertFalse(daily_update(self.store,at-timedelta(minutes=1)))
            self.assertTrue(daily_update(self.store,at))
            self.assertFalse(daily_update(support.ScheduledStore(self.path,seed=False),at+timedelta(hours=1)))
            self.assertTrue(daily_update(self.store,at.replace(hour=16, minute=30)))
            self.assertFalse(daily_update(self.store,at.replace(hour=23)))
            # A scheduled opportunity does not claim that Saturday is a trading day.
            self.assertTrue(daily_update(self.store,at+timedelta(days=1)))
            self.assertEqual(sync.call_count,3);self.assertEqual(radar.call_count,3)
            claim = sync.call_args.kwargs['daily_claim']
            self.assertEqual(claim['outcome'], 'running')
            sync.assert_called_with(self.store,refresh_accounts=True,include_funds=False,daily_claim=claim)
        status=self.settings()['daily_update_status']
        self.assertEqual(status['outcome'],'success');self.assertTrue(status['last_success_at'])

    def test_full_manual_success_recovers_only_the_observed_same_day_failure(self):
        at = datetime.now(TZ).replace(hour=9, minute=5)
        profiles = [dict(name='合成产品', ok=False, error='合成失败')]
        with patch.object(self.store.tools, 'refresh_market', return_value=profiles), \
                patch('app.market_radar.refresh', return_value=[]), \
                patch('app.fetch_fx_rates', return_value=(today(), {'USD': 7, 'HKD': .9}, '合成')):
            self.assertTrue(daily_update(self.store, at))
            failed = self.settings()['daily_update_status']
            self.assertTrue(failed['profile_error'])
            sync_quotes(self.store, True, True)
            self.assertEqual(self.settings()['daily_update_status'], failed)
            profiles[:] = [dict(name='合成产品', ok=True, quote_updated=True)]
            sync_quotes(self.store, True, False)
            self.assertEqual(self.settings()['daily_update_status'], failed)
            for other in (dict(failed, outcome='running'), dict(failed, slot='2000-01-01/morning')):
                with self.store.db() as db:
                    self.store.put_setting(db, 'daily_update_status', other)
                sync_quotes(self.store, True, True)
                self.assertEqual(self.settings()['daily_update_status'], other)
            with self.store.db() as db:
                self.store.put_setting(db, 'daily_update_status', failed)
            sync_quotes(self.store, True, True)
        recovered = self.settings()['daily_update_status']
        self.assertEqual((recovered['outcome'], recovered['errors']), ('success', []))
        self.assertFalse(recovered.get('profile_error'))
        self.assertFalse(recovered['retry_needed'])
        self.assertTrue(recovered['manual_recovered_at'])
        for key in ('slot', 'attempt_count', 'attempted_at', 'finished_at', 'market_checks'):
            self.assertEqual(recovered[key], failed[key])

    def test_recovery_checks_both_refresh_evidence_and_active_product_errors(self):
        slot = today() + '/morning'
        failed = dict(slot=slot, outcome='partial', profile_error=True, errors=['合成失败'])
        self.store.tools.save_watch(dict(name='合成自选', symbol='600900.SS', currency='CNY',
                                         provider='yahoo', asset_class='equity', strategy='direct'))
        with self.store.db() as db:
            self.store.put_setting(db, 'daily_update_attempt', slot)
            self.store.put_setting(db, 'daily_update_status', failed)
            db.execute("INSERT INTO market_profiles VALUES('yahoo','600900.SS','CNY','{}',?,'行情不可用')", (app.now(),))
        results = [dict(name='汇率', ok=True), dict(scope='profile', ok=True, quote_updated=True)]
        app._recover_daily_update(self.store, failed, results)
        self.assertEqual(self.settings()['daily_update_status'], failed)
        with self.store.db() as db:
            db.execute("UPDATE market_profiles SET error=''")
        results.append(dict(scope='profile', ok=True, outcome='reused', quote_updated=False))
        app._recover_daily_update(self.store, failed, results)
        self.assertEqual(self.settings()['daily_update_status'], failed)

    def test_fx_only_failure_cannot_recover_on_stale_quote_reuse(self):
        slot = today() + '/morning'
        failed = dict(slot=slot, outcome='partial', errors=['汇率更新失败'], profile_error=False)
        with self.store.db() as db:
            self.store.put_setting(db, 'daily_update_attempt', slot)
            self.store.put_setting(db, 'daily_update_status', failed)
        reused = dict(name='合成产品', ok=True, outcome='reused', quote_updated=False, is_current=False)
        with patch.object(self.store.tools, 'refresh_market', return_value=[reused]), \
                patch('app.fetch_fx_rates', return_value=(today(), {'USD': 7, 'HKD': .9}, '合成')):
            sync_quotes(self.store, True, True)
        self.assertEqual(self.settings()['daily_update_status'], failed)

    def test_manual_success_cannot_replace_newer_batch_or_clear_radar_failure(self):
        at = datetime.now(TZ).replace(hour=9, minute=5)
        with patch('app.market_radar.refresh', return_value=[dict(ok=False)]), \
                patch('app.fetch_fx_rates', return_value=(today(), {'USD': 7, 'HKD': .9}, '合成')):
            self.assertTrue(daily_update(self.store, at))
            radar = self.settings()['daily_update_status']
            sync_quotes(self.store, True, True)
            self.assertEqual(self.settings()['daily_update_status'], radar)
            mixed = dict(radar, errors=[*radar['errors'], '合成失败'], retry_market=True)
            with self.store.db() as db:
                self.store.put_setting(db, 'daily_update_status', mixed)
            sync_quotes(self.store, True, True)
            partial = self.settings()['daily_update_status']
            self.assertEqual((partial['errors'], partial['outcome']), (radar['errors'], 'partial'))
            self.assertTrue(partial['retry_needed'] and partial['retry_radar'])
            self.assertFalse(partial['retry_market'])
            with self.store.db() as db:
                self.store.put_setting(db, 'daily_update_status', mixed)
            newer = dict(mixed, errors=['合成失败'], attempt_count=2, retry_radar=False, retry_needed=False)
            def replace(*args, **kwargs):
                with self.store.db() as db:
                    self.store.put_setting(db, 'daily_update_status', newer)
                return []
            with patch.object(self.store.tools, 'refresh_market', side_effect=replace):
                sync_quotes(self.store, True, True)
            self.assertEqual(self.settings()['daily_update_status'], newer)

    def test_disabled_and_busy_do_not_consume_attempt(self):
        at=datetime(2026,11,6,9,5,tzinfo=TZ)
        with self.store.db() as db:self.store.put_setting(db,'auto_sync',False)
        with patch('app.sync_quotes',return_value=[]) as sync,patch('app.market_radar.refresh',return_value=[]):
            self.assertFalse(daily_update(self.store,at))
            with self.store.db() as db:self.store.put_setting(db,'auto_sync',True)
            self.store.sync_lock.acquire()
            try:self.assertFalse(daily_update(self.store,at))
            finally:self.store.sync_lock.release()
            self.assertNotIn('daily_update_attempt',self.settings())
            self.assertTrue(daily_update(self.store,at));sync.assert_called_once()

    def test_busy_return_does_not_borrow_previous_success_after_lock_release(self):
        at=datetime(2026,11,6,9,5,tzinfo=TZ)
        self.store.sync_state['results']=[dict(name='older run',ok=True)]
        self.store.radar_results=[dict(key='older radar',ok=True)]
        for quotes,radar in ((None,[]),([],None)):
            with self.subTest(quotes=quotes,radar=radar):
                with self.store.db() as db:
                    self.store.put_setting(db,'daily_update_attempt',None)
                    self.store.put_setting(db,'daily_update_status',{})
                with patch('app.sync_quotes',return_value=quotes),patch('app.market_radar.refresh',return_value=radar):
                    self.assertTrue(daily_update(self.store,at))
                status=self.settings()['daily_update_status']
                self.assertEqual(status['outcome'],'failed')
                self.assertIsNone(status['last_success_at'])
                self.assertFalse(self.store.sync_lock.locked())

    def test_partial_source_results_allow_one_persisted_retry_after_sixty_minutes(self):
        at=datetime(2026,11,6,9,5,tzinfo=TZ)
        def quote_result(store,**kwargs):
            store.sync_state['results']=[dict(name='synthetic source',ok=False)]
            return store.sync_state['results']
        with patch('app.sync_quotes',side_effect=quote_result) as sync,patch('app.market_radar.refresh',return_value=[]):
            self.assertTrue(daily_update(self.store,at))
            first=self.settings()['daily_update_status']
            self.assertEqual(first['outcome'],'failed');self.assertIsNone(first['last_success_at'])
            self.assertFalse(daily_update(self.store,at+timedelta(minutes=59)))
            restarted=support.ScheduledStore(self.path,seed=False)
            self.assertTrue(daily_update(restarted,at+timedelta(minutes=60)))
            self.assertFalse(daily_update(support.ScheduledStore(self.path,seed=False),at+timedelta(minutes=61)))
            self.assertFalse(daily_update(self.store,at+timedelta(hours=3)))
            self.assertEqual(sync.call_count,2)
        status=self.settings()['daily_update_status']
        self.assertEqual(status['attempt_count'],2);self.assertTrue(status['retry_attempted_at'])

    def test_afternoon_supersedes_missed_morning_retry_and_owns_one_retry(self):
        morning = datetime(2026, 12, 30, 9, 5, tzinfo=TZ)
        afternoon = morning.replace(hour=16, minute=30)
        with patch('app.sync_quotes', side_effect=OSError('offline')), patch('app.market_radar.refresh', return_value=[]):
            for at, slot in ((morning, 'morning'), (afternoon, 'asia')):
                self.assertTrue(daily_update(self.store, at))
                status = self.settings()['daily_update_status']
                self.assertEqual((status['slot'], status['attempt_count']), ('2026-12-30/'+slot, 1))
                self.assertEqual(status['retry_at'], (at+timedelta(hours=1)).isoformat())
                self.assertFalse(daily_update(self.store, at+timedelta(minutes=59)))
            self.assertTrue(daily_update(support.ScheduledStore(self.path, seed=False), afternoon+timedelta(hours=1)))
            self.assertEqual(self.settings()['daily_update_status']['attempt_count'], 2)
            self.assertFalse(daily_update(self.store, afternoon.replace(hour=18, minute=0)))

    def test_sync_exception_does_not_block_radar_or_repeat_every_minute(self):
        at=datetime(2026,11,6,9,5,tzinfo=TZ)
        with patch('app.sync_quotes',side_effect=OSError('synthetic offline')) as sync,\
                patch('app.market_radar.refresh',return_value=[dict(key='synthetic',ok=True)]) as radar:
            self.assertTrue(daily_update(self.store,at))
            self.assertEqual(self.settings()['daily_update_status']['outcome'],'partial')
            self.assertFalse(daily_update(self.store,at+timedelta(minutes=1)))
            self.assertTrue(daily_update(self.store,at+timedelta(hours=1)))
            self.assertFalse(daily_update(self.store,at+timedelta(hours=2)))
            self.assertEqual(sync.call_count,2);self.assertEqual(radar.call_count,2)

    def test_late_first_attempt_waits_sixty_minutes_for_its_retry(self):
        at=datetime(2026,11,6,20,tzinfo=TZ)
        with patch('app.sync_quotes',return_value=[dict(ok=False)]),patch('app.market_radar.refresh',return_value=[]):
            self.assertTrue(daily_update(self.store,at))
            self.assertEqual(self.settings()['daily_update_attempt'],'2026-11-06/asia')
            self.assertFalse(daily_update(self.store,at+timedelta(minutes=1)))
            self.assertTrue(daily_update(self.store,at+timedelta(hours=1)))

    def test_interrupted_running_batch_can_only_use_its_one_retry(self):
        at=datetime(2026,11,6,9,5,tzinfo=TZ)
        with self.store.db() as db:
            self.store.put_setting(db,'daily_update_attempt','2026-11-06/morning')
            self.store.put_setting(db,'daily_update_status',dict(slot='2026-11-06/morning',outcome='running',
                attempt_count=1,retry_at=(at+timedelta(hours=1)).isoformat()))
        with patch('app.sync_quotes',return_value=[]),patch('app.market_radar.refresh',return_value=[]):
            self.assertFalse(daily_update(self.store,at+timedelta(minutes=30)))
            self.assertTrue(daily_update(support.ScheduledStore(self.path,seed=False),at+timedelta(hours=1)))
            self.assertFalse(daily_update(support.ScheduledStore(self.path,seed=False),at+timedelta(hours=2)))

    def test_two_stores_cannot_claim_the_same_window(self):
        from concurrent.futures import ThreadPoolExecutor
        at = datetime(2026, 12, 26, 9, 5, tzinfo=TZ)
        other = support.ScheduledStore(self.path, seed=False)
        original = Store.get_settings
        both_read = threading.Barrier(2, timeout=.5)

        def simultaneous(db):
            settings = original(db)
            if 'daily_update_attempt' not in settings:
                # Without a writer lock both transactions see the empty slot.
                try:
                    both_read.wait()
                except threading.BrokenBarrierError:
                    pass
            return settings

        with patch.object(Store, 'get_settings', side_effect=simultaneous), \
                patch('app.sync_quotes', return_value=[]) as sync, patch('app.market_radar.refresh', return_value=[]), \
                ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda s: daily_update(s, at), (self.store, other)))
        self.assertCountEqual(results, [True, False])
        sync.assert_called_once()

    def test_late_first_completion_cannot_reopen_a_finished_retry_or_an_older_slot(self):
        at = datetime(2026, 12, 26, 9, 5, tzinfo=TZ)
        other = support.ScheduledStore(self.path, seed=False)
        def nested(store, **kwargs):
            if store is self.store:
                daily_update(other, at+timedelta(hours=1))
                return [dict(ok=False)]
            return [dict(ok=True)]
        with patch('app.sync_quotes', side_effect=nested) as sync, patch('app.market_radar.refresh', return_value=[]):
            self.assertTrue(daily_update(self.store, at))
            status = self.settings()['daily_update_status']
            self.assertEqual((status['outcome'], status['attempt_count']), ('success', 2))
            self.assertFalse(daily_update(other, at+timedelta(hours=2)))
            self.assertTrue(daily_update(other, at.replace(hour=16, minute=30)))
            self.assertFalse(daily_update(self.store, at.replace(hour=16, minute=29)))
            self.assertEqual(sync.call_count, 3)

    def test_automatic_quotes_skip_fund_positions_and_profiles_manual_keeps_them(self):
        with self.store.db() as db:
            self.store.put_setting(db,'fund_source','eastmoney')
            db.execute('INSERT INTO fx VALUES(?,?,?,?,?)',('CNY',1,today(),'synthetic',''))
        pid=self.store.save_position(dict(account='Synthetic fund account',name='Synthetic fund',symbol='990001',
            quote_symbol='990001',currency='CNY',provider='fund_nav',quantity=10,price=1,quote_date=today(),
            asset_class='equity',strategy='index'))
        fx=dict(rates={'CNY':7,'HKD':7.8},date=today())
        with patch('app.fetch_json',return_value=fx),patch.object(self.store.integrations,'prime_stock_quotes'),\
                patch.object(self.store.integrations,'quote',return_value=(1.5,today(),'CNY','synthetic NAV')) as quote,\
                patch('instrument_resolver.assert_unit_nav_fund',return_value={}):
            sync_quotes(self.store,include_funds=False);quote.assert_not_called()
            with self.store.db() as db:
                self.assertEqual(db.execute('SELECT price FROM positions WHERE id=?',(pid,)).fetchone()[0],1)
                self.assertFalse(db.execute("SELECT 1 FROM market_profiles WHERE provider='fund_nav'").fetchone())
            sync_quotes(self.store)
            self.assertGreaterEqual(quote.call_count,1)
            with self.store.db() as db:
                self.assertEqual(db.execute('SELECT price FROM positions WHERE id=?',(pid,)).fetchone()[0],1.5)

    def test_slow_quotes_do_not_block_other_jobs_or_duplicate_their_worker(self):
        release=threading.Event();started=threading.Event();nav=threading.Event();screen=threading.Event()
        def slow(store):started.set();release.wait(5)
        stop=Mock();stop.wait.side_effect=[False,True]
        with patch.object(self.store,'capture'),patch('app.daily_update',side_effect=slow),\
                patch('app.stock_analysis.due'),patch('fund_updates.due',side_effect=lambda store:nav.set()),\
                patch('app.fund_discovery.due',side_effect=lambda store:screen.set()),patch('app.dividend_discovery.due'),\
                patch('app.fund_holdings_cache.due'),patch('app.benchmark_data.due',return_value=True),\
                patch('app.benchmark_data.start_refresh') as refresh:
            try:
                app.background(self.store,stop)
                self.assertTrue(started.wait(1));self.assertTrue(nav.wait(1));self.assertTrue(screen.wait(1))
                self.assertFalse(app._start_background_job(self.store,'quotes',slow))
            finally:
                release.set()
                for worker in self.store.background_jobs.values():worker.join(2)
            refresh.assert_called_once_with()

    def test_job_exception_and_snapshot_exception_do_not_kill_other_jobs(self):
        stop=Mock();stop.wait.side_effect=[False,True]
        with patch.object(self.store,'capture',side_effect=ValueError('synthetic snapshot')),\
                patch('app.daily_update') as quotes,patch('app.stock_analysis.due'),\
                patch('fund_updates.due',side_effect=OSError('synthetic private details')),\
                patch('app.fund_discovery.due'),patch('app.dividend_discovery.due'),\
                patch('app.fund_holdings_cache.due'),patch('app.benchmark_data.due',return_value=True),\
                patch('app.benchmark_data.start_refresh') as refresh:
            app.background(self.store,stop)
            for worker in self.store.background_jobs.values():worker.join(2)
            quotes.assert_called_once_with(self.store)
            refresh.assert_called_once_with()
        status=self.settings()['background_job_status']
        self.assertEqual(status['snapshot']['error_type'],'ValueError')
        self.assertEqual(status['nav']['error_type'],'OSError')
        self.assertNotIn('synthetic private',str(status))

    def test_inactive_tenant_starts_no_jobs_or_capture(self):
        self.store.background_allowed=lambda:False
        stop=Mock();stop.wait.side_effect=[False,True]
        with patch.object(self.store,'capture') as capture,patch('app.daily_update') as quotes:
            app.background(self.store,stop)
            capture.assert_not_called();quotes.assert_not_called()
        self.assertEqual(self.store.background_jobs,{})

class FxRatesTests(unittest.TestCase):
    def fx(self, day):
        return {'rates': {'CNY': 7, 'HKD': 8}, 'date': day}

    def parity(self, day):
        return {'data': {'lastDate': day+' 9:15'}, 'records': [
            {'vrtEName': 'HKD/CNY', 'price': '0.86'}, {'vrtEName': 'USD/CNY', 'price': '6.72'}]}

    def test_timeout_retry_then_frankfurter(self):
        with patch('app.fetch_json', side_effect=[TimeoutError(), self.fx(today())]) as fetch, patch('app.time.sleep') as sleep:
            self.assertEqual(app.fetch_fx_rates(), (today(), {'USD': 7, 'HKD': .875}, 'Frankfurter·日参考汇率'))
            self.assertEqual(fetch.call_args_list[0], fetch.call_args_list[1])
            sleep.assert_called_once_with(1)

    def test_timeout_or_stale_frankfurter_uses_parity(self):
        for first in ([TimeoutError(), TimeoutError()], [self.fx('2000-01-01')]):
            with patch('app.fetch_json', side_effect=first+[self.parity(today())]) as fetch, patch('app.time.sleep') as sleep:
                self.assertEqual(app.fetch_fx_rates(today()), (today(), {'USD': 6.72, 'HKD': .86}, '中国外汇交易中心·人民币汇率中间价'))
                self.assertTrue(fetch.call_args.args[0].endswith('/ccpr.json'))
                self.assertEqual(sleep.call_count, len(first)-1)

    def test_both_sources_out_of_range(self):
        for day in ('2000-01-01', '2099-01-01'):
            with patch('app.fetch_json', side_effect=[self.fx(day), self.parity(day)]), self.assertRaises(ValueError):
                app.fetch_fx_rates(today())

    def test_sync_keeps_both_old_rates_on_failure_and_clears_errors_on_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = support.ScheduledStore(Path(tmp)/'fx.db', seed=False)
            def saved():
                with store.db() as db:
                    return [tuple(row) for row in db.execute("SELECT * FROM fx ORDER BY currency")]
            with store.db() as db:
                db.executemany("INSERT INTO fx VALUES(?,?,?,?,?)",
                               [(c,r,today(),'fixture','') for c,r in [('HKD',.8),('USD',6.5)]])
            old = saved()
            with patch.object(store.tools, 'refresh_market', return_value=[]), \
                    patch('app.fetch_json', side_effect=[self.fx('2000-01-01'), self.parity('2000-01-01'),
                                                         self.fx('2000-01-01'), self.parity(today())]):
                self.assertFalse(sync_quotes(store)[0]['ok'])
                for row, before in zip(saved(), old):
                    self.assertEqual(row[:-1], before[:-1])
                    self.assertTrue(row[-1])
                self.assertTrue(sync_quotes(store)[0]['ok'])
                self.assertEqual(saved(), [(c,r,today(),'中国外汇交易中心·人民币汇率中间价','')
                                           for c,r in [('HKD',.86),('USD',6.72)]])
