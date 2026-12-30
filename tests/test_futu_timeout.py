from tests import support
"""Real short-lived interpreters and synthetic OpenD responses. No client or network."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch
import os
import subprocess
import tempfile
import time
import unittest

import app
import connectors as c
import fund_updates
import portfolio_tools
from tests.test_ths_replay import PHONE, book


# Insert the stand-in only in the test child. Exercise the actual IPC, SDK
# allowlist, deadlines, shutdown and process reaping even without futu-api.
STUB = """
import os, runpy, sys, time
from types import SimpleNamespace
case = sys.argv.pop(1)
sys.argv.pop(0)
assert 'TEST_PRIVATE' not in os.environ
class Frame:
    def __init__(self, rows):
        self.rows = rows
    def to_dict(self, orient):
        assert orient == 'records'
        return self.rows

class Context:
    def __init__(self, host, port, **options):
        assert host == '127.0.0.1' and port == 19222
        if case == 'construct': time.sleep(8)
        if case == 'exit': os._exit(7)
    def get_acc_list(self):
        if case == 'call': time.sleep(8)
        if case == 'slow': time.sleep(.15)
        return 0, Frame([dict(acc_id=101, trd_env='REAL', acc_type='CASH')])
    def position_list_query(self, **kwargs):
        assert kwargs == dict(acc_id=101, trd_env='REAL', refresh_cache=True)
        if case == 'missing': return 0, None
        return 0, Frame([] if case == 'empty' else [
            dict(code='HK.00941', qty=2, average_cost=45, nominal_price=50, currency='HKD')])
    def accinfo_query(self, **kwargs):
        return 0, Frame([dict(hk_cash=10, us_cash=0, cn_cash=0, total_assets=10 if case == 'empty' else 110)])
    def history_deal_list_query(self, **kwargs):
        if case == 'optional': time.sleep(8)
        return 0, Frame([])
    def get_market_snapshot(self, symbols):
        if case == 'call': time.sleep(8)
        return 0, Frame([dict(code=s, last_price=50, payload='a'*80000) for s in symbols])
    def get_history_kl_quota(self, **kwargs):
        return 0, (0, 8, [])
    def request_history_kline(self, *args):
        return 0, Frame([dict(close=50)]), b'page'
    def non_query(self):
        raise AssertionError()
    def close(self):
        if case == 'close': time.sleep(8)
sdk = SimpleNamespace(OpenSecTradeContext=Context, OpenQuoteContext=Context,
    SecurityFirm=SimpleNamespace(FUTUSECURITIES='test'), TrdMarket=SimpleNamespace(NONE='NONE'),
    set_futu_debug_model=lambda value: None)
sys.modules['futu'] = sdk
runpy.run_path(sys.argv[0], run_name='__main__')
"""


class FutuDeadlineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'synthetic.db'
        self.case = 'healthy'
        self.children = []
        self.started = Event()
        self.release = Event()
        self.release.set()
        self.at = datetime.fromisoformat('2026-12-18T18:00:00+08:00')

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return self.at.astimezone(tz)

        def stub(*args, **kwargs):
            p = patch.object(*args, **kwargs)
            self.addCleanup(p.stop)
            return p.start()

        popen = subprocess.Popen
        def launch(command, **options):
            self.assertEqual(command[1:4], ['-IB', str(Path(c.__file__).resolve()), '--futu-reader'])
            self.assertEqual(set(options['env']), {'HOME', 'TMPDIR', 'LANG'})
            self.assertEqual(options['cwd'], options['env']['HOME'])
            self.assertEqual(options['pass_fds'], (int(command[4]),))
            self.assertEqual(len(command), 5)
            self.assertNotIn(str(self.path), str(options))
            proc = popen([*command[:2], '-c', STUB, self.case, *command[2:]], **options)
            self.children.append((proc, Path(options['cwd'])))
            self.started.set()
            self.release.wait(3)
            return proc

        for module in (app, c, portfolio_tools, fund_updates):
            stub(module, 'datetime', Clock)
        stub(c, '_FUTU_SECONDS', 1)
        stub(subprocess, 'Popen', side_effect=launch)
        self.probe = stub(c.socket, 'create_connection')
        stub(c.Integrations, 'futu', return_value=SimpleNamespace(
            TrdEnv=SimpleNamespace(REAL='REAL'), Currency=SimpleNamespace(HKD='HKD'),
            SecurityFirm=SimpleNamespace(FUTUSECURITIES='test')))
        self.fx = stub(app, 'fetch_fx_rates', side_effect=lambda _: (app.today(), {'USD':7,'HKD':.9}, 'fixture'))
        self.radar = stub(app.market_radar,'refresh',return_value=[])
        stub(portfolio_tools.PortfolioTools,'refresh_market',return_value=[])
        self.store = support.ScheduledStore(self.path, seed=False)
        self.manager = self.store.integrations
        self.manager.save('futu', dict(port=19222))
        with self.store.db() as db:
            db.executemany("INSERT INTO fx VALUES(?,?,?,'fixture','')",
                           [(c, r, app.today()) for c, r in [('USD', 7), ('CNY', 1), ('HKD', .9)]])
            self.aid = self.store.account(db, 'synthetic', 'HKD')
        old = dict(external_id='101', label='synthetic', as_of=app.now(), complete=True,
                   reported_total=90, report_currency='HKD', positions=[
                       c.position('0941.HK', 2, 40, 'HKD', app.today(), cost=75),
                       c.cash_position(10, 'HKD', app.today())])
        self.manager.apply(self.manager.stage('futu', old), self.aid, confirmed=True, auto_apply=True)
        self.at += timedelta(hours=15, minutes=5)

    def tearDown(self):
        for proc, home in self.children:
            self.assertIsNotNone(proc.returncode, 'child not reaped')
            self.assertFalse(home.exists(), 'SDK temporary directory retained')

    def assets(self):
        with self.store.db() as db:
            rows = list(db.execute('SELECT * FROM positions WHERE account_id=? ORDER BY id', (self.aid,)))
            update = self.manager._account_updates(db)[self.aid]
            link = db.execute("SELECT last_snapshot FROM account_links WHERE account_id=?", (self.aid,)).fetchone()
            return [tuple(row) for row in rows], update['last_success_at'], update['as_of'], link[0]

    def test_hard_deadline_includes_construct_query_optional_query_close_and_abrupt_exit(self):
        before = self.assets()
        for self.case in ('construct','call','optional','close','exit','missing','empty'):
            with self.subTest(case=self.case), patch.dict(os.environ, TEST_PRIVATE='synthetic'):
                self.manager = support.ScheduledStore(self.path, seed=False).integrations
                start = time.monotonic()
                result = self.manager.automatic()['results'][0]
                self.assertFalse(result['ok'])
                self.assertLess(time.monotonic()-start, 4)
                self.assertEqual(self.assets(), before)
                self.assertIsNotNone(self.children[-1][0].returncode)
                if self.case in ('construct','call','optional','close'):
                    self.assertIn('超时', result['error'])
                    self.assertLess(self.children[-1][0].returncode, 0)
                    with self.assertRaisesRegex(c.ConnectorError, '暂缓'):
                        self.manager.futu_context()
        self.assertEqual(len(self.children), 7)

    def test_concurrent_cap_quotes_release_and_tenant_denial(self):
        other = support.ScheduledStore(self.path.with_name('other.db'), seed=False)
        other.allow_local_broker = False
        with self.assertRaises(c.ConnectorError):
            other.integrations.futu_context(True)
        self.probe.assert_not_called()
        a = self.manager.futu_context()
        try:
            b = self.manager.futu_context(True)
            try:
                with self.assertRaisesRegex(c.ConnectorError, '正在读取'):
                    self.manager.futu_context()
                self.assertEqual(len(self.children), 2)
                for ctx in (a,b):
                    self.assertFalse(hasattr(ctx, 'non_query'))
                self.assertFalse(hasattr(a, 'get_acc_list'))
                self.assertFalse(hasattr(b, 'get_market_snapshot'))
                self.assertEqual(a.get_history_kl_quota(get_detail=True)[1][1], 8)
                self.assertEqual(a.request_history_kline('HK.00941')[1].to_dict('records'), [dict(close=50)])
                self.assertEqual(len(c.Integrations.futu_rows(a.get_market_snapshot(['HK.00941']))[0]['payload']), 80000)
            finally:
                b.close()
                b.close()
        finally:
            a.close()
        self.case = 'slow'
        self.assertTrue(self.manager.automatic()['results'][0]['ok'])
        self.assertEqual(len(self.children), 3)
        with self.store.db() as db:
            self.assertEqual(tuple(db.execute("SELECT price,quantity,cost_basis FROM positions WHERE symbol='0941.HK' AND active=1").fetchone()), (50,2,90))

    def test_budget_is_shared_only_within_the_current_sync(self):
        self.store.sync_state = {'running':True}
        self.case = 'slow'
        self.manager.fetch_futu()
        before = time.monotonic()
        ctx = self.manager.futu_context()
        try:
            self.assertLess(ctx._deadline, before + .9)
        finally:
            ctx.close()
        self.store.sync_state = {'running':True}
        before = time.monotonic()
        ctx = self.manager.futu_context()
        try:
            self.assertGreaterEqual(ctx._deadline, before + 1)
        finally:
            ctx.close()

    def test_quote_timeout_reaps_before_fallback_and_never_writes_cache(self):
        self.case = 'call'
        ctx = self.manager.futu_context()
        try:
            with self.assertRaisesRegex(c.ConnectorError, '超时'):
                self.manager.futu_snapshot('0941.HK', ctx)
            self.assertIsNotNone(self.children[0][0].returncode)
            self.assertFalse(self.children[0][1].exists())
            self.assertNotIn(('futu_snapshot','0941.HK'), self.manager.cache)
        finally:
            ctx.close()

    def test_no_child_on_refusal_and_startup_failure_releases_slots(self):
        self.probe.side_effect = ConnectionRefusedError()
        with self.assertRaisesRegex(c.ConnectorError,'端口不可达'):
            self.manager.fetch_futu()
        self.assertFalse(self.children)
        self.probe.side_effect = None
        with patch.object(subprocess, 'Popen', side_effect=OSError('synthetic')):
            for _ in range(3):
                with self.assertRaisesRegex(c.ConnectorError,'无法启动'):
                    support.ScheduledStore(self.path, seed=False).integrations.fetch_futu()
        self.assertEqual(len(self.manager.fetch_futu()),1)

    def test_unlink_during_read_wins_over_late_success(self):
        self.assert_unlink_wins()

    def test_unlink_during_read_wins_over_timeout(self):
        self.case = 'construct'
        self.assert_unlink_wins()

    def assert_unlink_wins(self):
        self.release.clear()
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.manager.automatic)
            try:
                self.assertTrue(self.started.wait(2))
                self.manager.unlink('futu', '101')
            finally:
                self.release.set()
            result = future.result(timeout=4)
        self.assertEqual(result['results'][0]['outcome'], 'superseded')
        with self.store.db() as db:
            self.assertNotIn(self.aid, self.manager._account_updates(db))
            self.assertFalse(db.execute("SELECT * FROM account_links").fetchall())
            if self.case == 'construct':
                self.assertEqual(db.execute("SELECT COUNT(*) FROM external_snapshots").fetchone()[0], 1)
            self.assertEqual(tuple(db.execute("SELECT price,quantity,cost_basis FROM positions WHERE symbol='0941.HK' AND active=1").fetchone()), (40,2,75))

    def test_slow_open_leaves_ths_fx_nav_and_the_single_persisted_retry_available(self):
        self.case = 'construct'
        def phone(name, args):
            if name == 'promptAccountSelection':
                return {'fund_key':[dict(id='one',name='synthetic',lastSyncTime=PHONE)]}
            return book()
        with self.store.db() as db:
            acct = self.store.account(db, '手机', 'CNY')
            fund = self.store.account(db, '基金', 'CNY')
            self.store.insert_position(db,dict(account_id=fund,name='fixture',symbol='990001',quote_symbol='990001',
                provider='fund_nav',currency='CNY',asset_class='bond',strategy='index',region='CN',
                quantity=2,price=1,cost_basis=2,quote_date='2026-12-18',quote_source='fixture'))
        self.manager.save('ths_ledger', {})
        with patch.object(c.Integrations, 'ths_mcp_call', side_effect=lambda load:load(phone)) as ths:
            ident = self.manager.fetch('ths_ledger')['snapshots'][0]['id']
            self.manager.apply(ident,acct,confirmed=True,auto_apply=True)
            ths.reset_mock()
            before = self.assets()
            self.assertTrue(app.daily_update(self.store, self.at))
            self.assertEqual(before, self.assets())
            with self.store.db() as db:
                settings = self.store.get_settings(db)
                self.assertEqual(settings['daily_update_status']['outcome'],'partial')
                self.assertEqual(settings['broker_account_updates'][acct]['outcome'],'unchanged')
                self.assertEqual(settings['broker_account_updates'][self.aid]['outcome'],'failed')
                self.assertEqual(db.execute("SELECT COUNT(*) FROM external_snapshots WHERE provider='futu'").fetchone()[0],1)
            self.assertFalse(self.store.sync_lock.locked())
            self.assertEqual((ths.call_count,self.fx.call_count,self.radar.call_count), (1,1,1))
            restarted = support.ScheduledStore(self.path, seed=False)
            self.at += timedelta(minutes=30)
            with patch('instrument_resolver.assert_unit_nav_fund'), patch.object(app,'fund_quote',return_value=(1.5,app.today(),'CNY','fixture')) as nav:
                self.assertTrue(fund_updates.due(restarted,self.at))
                self.assertEqual(nav.call_count,1)
            self.assertFalse(app.daily_update(restarted,self.at))
            self.at += timedelta(minutes=30)
            self.case = 'healthy'
            self.assertTrue(app.daily_update(restarted,self.at))
            self.assertEqual(len(self.children), 2)
            self.assertEqual((ths.call_count,self.fx.call_count,self.radar.call_count), (1,1,1))
            self.at += timedelta(hours=1)
            self.assertFalse(app.daily_update(support.ScheduledStore(self.path,seed=False),self.at))
            with restarted.db() as db:
                st = restarted.get_settings(db)
                self.assertEqual(st['daily_update_status']['outcome'],'success')
                self.assertEqual(st['daily_update_status']['attempt_count'],2)
                self.assertEqual(st['fund_nav_status']['outcome'],'updated')
                self.assertEqual(st['broker_account_updates'][self.aid]['outcome'],'updated')
