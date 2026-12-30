from tests import support
"""Actual scheduler, worker and HTTP dispatch. All users and provider data are synthetic."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timedelta
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import app
import fund_discovery as fund
import multiuser_auth

AT = datetime(2026, 12, 27, 9, 5, tzinfo=app.TZ)


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return AT.astimezone(tz) if tz else AT.replace(tzinfo=None)


class FundScreenAdmissionTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.entered, self.release = threading.Event(), threading.Event()
        self.workers = []
        self.owner = self.store('owner')
        self.other = self.store('other')
        self.third = self.store('third')
        stack.enter_context(patch.object(fund, '_lane', fund._ScreenLane()))
        stack.enter_context(patch.object(fund, 'datetime', Clock))
        stack.enter_context(patch('bond_fund_data.fetch_text', return_value=''))
        stack.enter_context(patch('market_sources.refresh', return_value={}))
        stack.enter_context(patch('fund_risk.public_profiles', return_value={}))
        stack.enter_context(patch('bond_fund_data.discover', return_value=[
            dict(code='990001', category='short_bond', name='合成短债A')]))
        self.fetch = stack.enter_context(patch('bond_fund_data.fetch_fund', side_effect=self.delay))
        start = threading.Thread.start

        def track(worker):
            start(worker)
            if worker.name == 'fund-screen':
                self.workers.append(worker)
        stack.enter_context(patch.object(threading.Thread, 'start', track))
        self.addCleanup(self.finish)

    def store(self, name):
        store = support.ScheduledStore(self.root / (name + '.db'), seed=False)
        with store.db() as db:
            db.execute("INSERT INTO fx VALUES ('CNY',1,?,'synthetic','')", (app.today(),))
        return store

    def delay(self, code, *args, **kwargs):
        self.entered.set()
        if not self.release.wait(10):
            raise RuntimeError('synthetic source deadline')
        return dict(code=code, category='short_bond', name='合成短债A', currency='CNY', nav_history=[])

    def finish(self):
        self.release.set()
        for worker in self.workers:
            worker.join(3)
            self.assertFalse(worker.is_alive())

    def assert_idle(self, store):
        self.assertFalse(store.fund_discovery_running)
        self.assertFalse(store.fund_discovery_lock.locked())
        self.assertFalse(fund._lane.active)

    def tick(self, store):
        stop = Mock()
        stop.wait.side_effect = [False, True]
        with patch('app.stock_analysis.due'), patch('app.dividend_discovery.due'), \
                patch('fund_updates.due'), patch('app.fund_holdings_cache.due'), \
                patch('app.prepare_benchmarks'), patch('app.datetime', Clock), \
                patch('app.sync_quotes', return_value=[]) as quotes, \
                patch('app.market_radar.refresh', return_value=[]):
            app.background(store, stop)
            for worker in store.background_jobs.values():
                worker.join(3)
                self.assertFalse(worker.is_alive())
            claim = quotes.call_args.kwargs['daily_claim']
            self.assertEqual(claim['outcome'], 'running')
            quotes.assert_called_once_with(store, refresh_accounts=True, include_funds=False, daily_claim=claim)
            self.assertTrue(store.snapshots())
            with store.db() as db:
                settings = store.get_settings(db)
                self.assertEqual(settings['daily_update_status']['outcome'], 'success')
                jobs = settings['background_job_status']
                self.assertTrue({'snapshot', 'quotes'} <= jobs.keys())
                self.assertTrue(all(job['outcome'] == 'ok' for job in jobs.values()), jobs)
                self.assertNotIn('red_line_breach', jobs)  # No notification consent.

    def test_real_tenants_http_quotes_ledger_and_daily_snapshot_during_slow_screen(self):
        auth = multiuser_auth.MultiUserAuth(self.root / 'auth.db')
        auth.provision_primary('test-owner', 'owner-synthetic-password')
        support.open_registration(auth)
        ident = auth.register('test-user', 'user-synthetic-password')
        registry = multiuser_auth.TenantRegistry(auth, self.owner)
        user = registry.for_user({'id': ident})
        user.settings(dict(auto_sync=True))
        server = app.ThreadingHTTPServer(('127.0.0.1', 0), app.Handler)
        server.store, server.auth, server.tenants = self.owner, auth, registry
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def post(path, body, cookie=''):
            connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
            try:
                connection.request('POST', '/api/' + path, json.dumps(body), {
                    'Origin': 'http://127.0.0.1:' + str(server.server_port),
                    'Content-Type': 'application/json', 'X-JieFolio-App': '1', 'Cookie': cookie})
                response = connection.getresponse()
                return response.status, json.loads(response.read()), response.getheader('Set-Cookie')
            finally:
                connection.close()

        def login(name, password):
            status, _, cookie = post('auth/login', dict(username=name, password=password))
            self.assertEqual(status, 200)
            return cookie.split(';')[0]

        self.tick(self.owner)
        self.assertTrue(self.entered.wait(3))
        self.tick(user)
        self.assertEqual(len(self.workers), 1)
        self.assertTrue(self.workers[0].is_alive())
        self.assertFalse(self.owner.background_jobs['fund_screen'].is_alive())
        owner_cookie = login('test-owner', 'owner-synthetic-password')
        user_cookie = login('test-user', 'user-synthetic-password')
        route = 'fund-discovery/refresh'
        status, own, _ = post(route, {}, owner_cookie)
        self.assertEqual(status, 202)
        self.assertTrue(own['running'])
        self.assertEqual(post(route, {'code': 'bad'}, user_cookie)[0], 400)
        for body in ({}, {'category': 'short_bond'}, {'code': '990002'}):
            status, result, _ = post(route, body, user_cookie)
            self.assertEqual(status, 409)
            self.assertEqual(result, {'error': '债基筛选繁忙，请稍后重试'})
        self.assertEqual(fund._read_state(user), {})
        self.assertFalse(user.fund_discovery_running)
        self.assertEqual(self.fetch.call_count, 1)
        status, result, _ = post('accounts', dict(name='合成账户', currency='CNY'), owner_cookie)
        self.assertEqual(status, 200)
        status, _, _ = post('ledger', dict(kind='income', account_id=result['id'],
                                           date=app.today(), amount=1, currency='CNY'), owner_cookie)
        self.assertEqual(status, 200)
        self.assertEqual(post('snapshot', {}, owner_cookie)[0], 200)
        self.assertEqual(len(self.owner.overview()['ledger']), 1)
        self.assertEqual(user.overview()['ledger'], [])
        self.assertTrue(self.workers[0].is_alive())
        self.finish()
        self.assertEqual([row['code'] for row in fund._cached(self.owner)], ['990001'])
        self.assertEqual(fund._cached(user), [])
        self.assertFalse(fund.due(self.owner, AT))
        self.assertTrue(fund.due(user, AT + timedelta(minutes=1)))
        self.finish()
        self.assertEqual(fund._read_state(user)['attempt'], '2026-12-27/daily')
        self.assertEqual(len(self.workers), 2)

    def test_simultaneous_tenants_recheck_until_each_had_one_turn(self):
        stores = [self.store(str(i)) for i in range(8)]
        barrier = threading.Barrier(len(stores))
        def race(store):
            barrier.wait(5)
            return fund.due(store, AT)
        with ThreadPoolExecutor(max_workers=len(stores)) as pool:
            self.assertEqual(sum(pool.map(race, stores)), 1)
        self.assertTrue(self.entered.wait(3))
        self.assertEqual(sum('attempt' in fund._read_state(s) for s in stores), 1)
        self.assertEqual(self.fetch.call_count, 1)
        self.finish()
        for tick in range(1, len(stores)+1):
            for s in stores:
                if fund.due(s, AT + timedelta(minutes=tick)):
                    self.finish()
        self.assertEqual(len(self.workers), len(stores))
        self.assertEqual(self.fetch.call_count, len(stores))
        for store in stores:
            self.assertFalse(fund.due(store, AT + timedelta(hours=8)))
            self.assertEqual(fund._read_state(store)['attempt'], '2026-12-27/daily')
            self.assert_idle(store)

    def test_manual_first_busy_never_claims_or_steals_next_turn(self):
        self.assertTrue(fund.start_refresh(self.owner, {'code': '990003'})['running'])
        self.assertTrue(self.entered.wait(3))
        for _ in range(20):
            self.assertFalse(fund.due(self.other, AT))
            self.assertFalse(fund.start_refresh(self.third, {})['ok'])
        self.assertEqual(len(self.workers), 1)
        self.assertEqual(fund._read_state(self.other), {})
        self.assertEqual(fund._read_state(self.third), {})
        self.finish()
        self.assertFalse(fund.start_refresh(self.owner, {})['ok'])
        self.assertFalse(fund.start_refresh(self.other, {})['ok'])
        self.assertTrue(fund.due(self.other, AT + timedelta(minutes=1)))
        self.finish()
        self.assertTrue(fund.due(self.third, AT + timedelta(minutes=2)))
        self.finish()
        self.assertEqual(len(self.workers), 3)

    def test_same_tenant_race_and_last_work_after_provider_completes(self):
        self.release.set()
        entered, release = threading.Event(), threading.Event()
        freeze = fund._freeze_runs
        def late(store):
            entered.set()
            if not release.wait(10):
                raise AssertionError('synthetic freeze deadline')
            freeze(store)
        with patch.object(fund, '_freeze_runs', side_effect=late):
            try:
                with ThreadPoolExecutor(max_workers=4) as pool:
                    results = list(pool.map(lambda _: fund.due(self.owner, AT), range(4)))
                self.assertEqual(sum(results), 1)
                self.assertTrue(entered.wait(3))
                self.assertEqual(len(self.workers), 1)
                self.assertFalse(fund.due(self.other, AT))
                self.assertEqual(fund._read_state(self.other), {})
                self.assertFalse(fund.start_refresh(self.third, {})['ok'])
            finally:
                release.set()
                self.finish()
        self.assertTrue(fund.due(self.other, AT + timedelta(minutes=1)))
        self.finish()
        self.assertEqual(self.fetch.call_count, 2)

    def test_failed_start_after_thread_creation_cannot_run_or_consume_the_slot(self):
        start = threading.Thread.start
        def partial(worker):
            start(worker)
            raise RuntimeError('synthetic failed startup')
        with patch.object(threading.Thread, 'start', partial):
            with self.assertRaises(RuntimeError):
                fund.due(self.owner, AT)
        self.finish()
        self.assert_idle(self.owner)
        self.assertEqual(fund._read_state(self.owner), {})
        self.fetch.assert_not_called()
        self.assertTrue(fund.due(self.owner, AT))
        self.finish()
        self.fetch.assert_called_once()

    def test_expired_priority_after_disabled_tenant_does_not_block_others(self):
        with patch('fund_discovery.time.monotonic', return_value=10) as clock:
            self.assertTrue(fund.due(self.owner, AT))
            self.assertTrue(self.entered.wait(3))
            self.assertFalse(fund.due(self.other, AT))
            self.finish()
            with self.other.db() as db:
                self.other.put_setting(db, 'auto_sync', False)
            self.assertFalse(fund.due(self.other, AT))
            clock.return_value += 121
            self.assertTrue(fund.due(self.third, AT + timedelta(minutes=3)))
            self.finish()
            self.assertEqual(fund._read_state(self.other), {})

    def test_busy_across_midnight_only_claims_current_day_and_survives_restart(self):
        self.assertTrue(fund.due(self.owner, AT))
        self.assertTrue(self.entered.wait(3))
        self.assertFalse(fund.due(self.other, AT.replace(hour=23)))
        self.finish()
        next_day = AT.replace(minute=0) + timedelta(days=1)  # Fund screening still starts at 09:00.
        self.assertFalse(fund.due(self.other, next_day - timedelta(minutes=1)))
        self.assertTrue(fund.due(self.other, next_day))
        self.finish()
        self.assertEqual(fund._read_state(self.other)['attempt'], '2026-12-28/daily')
        self.assertFalse(fund.due(app.Store(self.other.path, seed=False), next_day))
        self.assertTrue(fund.due(self.owner, next_day))
        self.finish()

    def test_start_or_claim_failure_preserves_previous_slot_and_releases_both_locks(self):
        fund._state(self.owner, attempt='2026-12-26/daily', enabled=True,
                    cadence_version='prior', updated_at='prior')
        before = fund._read_state(self.owner)
        for target in ('threading.Thread.start', 'fund_discovery._state'):
            for call in (lambda: fund.due(self.owner, AT), lambda: fund.start_refresh(self.owner, {})):
                with self.subTest(target=target), patch(target, side_effect=RuntimeError('synthetic')):
                    with self.assertRaises(RuntimeError):
                        call()
                self.finish()
                self.assert_idle(self.owner)
                self.assertEqual(fund._read_state(self.owner), before)
                self.fetch.assert_not_called()
        self.assertTrue(fund.due(self.owner, AT))
        self.finish()
        self.fetch.assert_called_once()
        self.assert_idle(self.owner)

    def test_worker_exception_and_provider_failure_do_not_stick_or_replay(self):
        with patch.object(fund, '_run', side_effect=RuntimeError('synthetic worker')):
            with self.assertRaises(RuntimeError):
                fund.start_refresh(self.owner, {}, background=False)
        self.assert_idle(self.owner)
        with patch('bond_fund_data.discover', side_effect=ValueError('synthetic catalog')):
            self.assertTrue(fund.due(self.other, AT))
            self.finish()
        state = fund._read_state(self.other)
        self.assertNotIn('updated_at', state)
        self.assertIn('synthetic catalog', state['error'])
        self.assertFalse(fund.due(self.other, AT + timedelta(minutes=1)))
        self.assert_idle(self.other)
        self.assertTrue(fund.due(self.third, AT))
        self.finish()
        self.assert_idle(self.third)

def setUpModule():
    import unittest
    from unittest.mock import patch
    import runtime_policy
    adapters=patch.object(runtime_policy,'_enabled',runtime_policy.LOCAL | runtime_policy.EXTERNAL)
    adapters.start()
    unittest.addModuleCleanup(adapters.stop)
