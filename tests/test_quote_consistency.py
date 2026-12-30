from tests import support
"""Offline quote ownership, account coverage and budget invariants."""
from datetime import date, datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import app
import connectors
import fund_updates
import wealth_steward


class QuoteConsistencyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/'tenant.db'
        self.store = support.ScheduledStore(self.path, seed=False)
        self.manager = self.store.integrations
        self.day = app.today()
        self.prior = (date.fromisoformat(self.day)-timedelta(days=1)).isoformat()
        self.rates = (self.day, {'USD':7, 'HKD':.9}, '合成汇率')
        with self.store.db() as db:
            for cur, rate in [('CNY', 1), ('USD', 7), ('HKD', .9)]:
                db.execute("INSERT INTO fx VALUES(?,?,?,'合成','')", (cur, rate, self.day))
            self.a = self.store.account(db, '甲', 'USD')
            self.b = self.store.account(db, '乙', 'USD')
        for stub in [patch('instrument_resolver.assert_unit_nav_fund', return_value={}),
                     patch('app.fetch_fx_rates', return_value=self.rates),
                     patch('app.market_radar.refresh', return_value=[]),
                     patch('portfolio_tools.PortfolioTools.refresh_market', return_value=[]),
                     patch('connectors.Integrations.prime_stock_quotes')]:
            stub.start()
            self.addCleanup(stub.stop)

    def add(self, fund=False):
        return self.store.save_position(dict(
            account_id=self.a, name='合成持仓', price=100, quantity=1, quote_date=self.prior,
            provider='fund_nav' if fund else 'yahoo', symbol='110011' if fund else 'TEST',
            currency='CNY' if fund else 'USD', asset_class='bond' if fund else 'equity'))

    def row(self, pid):
        with self.store.db() as db:
            return dict(db.execute('SELECT * FROM positions WHERE id=?', (pid,)).fetchone())

    def test_second_writer_changes_identity_value_or_error_during_public_request(self):
        other = support.ScheduledStore(self.path, seed=False)
        for field, value in [('account_id', self.b), ('currency', 'HKD'), ('price', 120),
                             ('quote_date', self.day), ('quote_source', '人工覆盖'), ('quantity', 2),
                             ('symbol', 'NEW'), ('quote_symbol', 'NEW'), ('active', 0), ('is_snapshot', 1),
                             ('provider', 'manual'), ('sync_error', '新错误')]:
            for failed in (False, True):
                with self.subTest(field=field, failed=failed):
                    pid = self.add()
                    saved = {}
                    def late(*args):
                        with other.db() as db:
                            db.execute('PRAGMA busy_timeout=100')
                            db.execute('BEGIN IMMEDIATE')
                            db.execute(f'UPDATE positions SET {field}=? WHERE id=?', (value, pid))
                        saved.update(self.row(pid))
                        if failed:
                            raise OSError('迟到的错误')
                        return 90, self.day, 'USD', '迟到的报价'
                    with patch.object(self.manager, 'quote', side_effect=late):
                        result = app.sync_quotes(self.store)[-1]
                    self.assertTrue(saved)
                    self.assertEqual(self.row(pid), saved)
                    self.assertEqual(result['outcome'], 'superseded')
                    self.assertIsNone(result['ok'])
                    self.assertNotIn('error', result)
                    self.assertNotIn('price', result)
                    with self.store.db() as db:
                        db.execute("UPDATE positions SET active=0 WHERE id=?", (pid,))

    def test_selected_feed_change_supersedes_both_paths(self):
        pid = self.add(fund=True)
        before = self.row(pid)
        for refresh, source in [(app.sync_quotes, 'tushare'), (fund_updates.refresh, 'eastmoney')]:
            def late(*args):
                with self.store.db() as db:
                    self.store.put_setting(db, 'fund_source', source)
                return 101, self.day, 'CNY', '旧来源'
            with patch.object(self.manager, 'quote', side_effect=late):
                result = refresh(self.store)[-1]
            self.assertEqual(result['outcome'], 'superseded')
            self.assertEqual(self.row(pid), before)

    def test_nav_edit_during_success_or_failure_preserves_new_price_and_date(self):
        pid = self.add(fund=True)
        for price, failed in [(120, False), (121, True)]:
            def edit(*args):
                with self.store.db() as db:
                    db.execute("UPDATE positions SET price=?,quote_date=? WHERE id=?", (price, self.day, pid))
                if failed:
                    raise OSError('迟到的错误')
                return 99, self.day, 'CNY', '迟到的净值'
            with patch.object(self.manager, 'quote', side_effect=edit), patch.object(self.store, 'capture') as capture:
                result = fund_updates.refresh(self.store)[0]
            capture.assert_not_called()
            self.assertEqual(result['outcome'], 'superseded')
            row = self.row(pid)
            self.assertEqual((row['price'],row['quote_date'],row['sync_error']), (price, self.day, ''))

    def test_ths_only_owns_linked_rows_and_can_take_over_in_flight(self):
        owned, independent = self.add(True), self.add(True)
        with self.store.db() as db:
            db.execute("INSERT INTO account_links VALUES('ths_ledger','demo',?,1,NULL)", (self.a,))
            db.execute("INSERT INTO position_links VALUES('ths_ledger','demo','one',?)", (owned,))
        with patch.object(self.manager, 'quote', return_value=(105,self.day,'CNY','正式净值')):
            self.assertEqual([r['id'] for r in fund_updates.refresh(self.store)], [independent])
        self.assertEqual(self.row(owned)['price'], 100)
        self.assertEqual(self.row(independent)['price'], 105)
        def takeover(*args):
            with self.store.db() as db:
                db.execute("INSERT INTO position_links VALUES('ths_ledger','demo','two',?)", (independent,))
            raise OSError('迟到的错误')
        with patch.object(self.manager, 'quote', side_effect=takeover):
            self.assertEqual(fund_updates.refresh(self.store)[0]['outcome'], 'superseded')
        self.assertEqual(self.row(independent)['sync_error'], '')
        with patch.object(self.manager, 'quote') as quote:
            self.assertEqual(fund_updates.refresh(self.store), [])
            app.sync_quotes(self.store)
            quote.assert_not_called()

    def test_new_fx_survives_late_success_and_failure(self):
        for rate, failed in [(8,False), (9,True)]:
            def replace(*args):
                with self.store.db() as db:
                    db.execute("UPDATE fx SET rate=?,source='新来源' WHERE currency='USD'", (rate,))
                if failed:
                    raise OSError('旧错误')
                return self.rates
            with patch('app.fetch_fx_rates', side_effect=replace):
                result = app.sync_quotes(self.store)[0]
            fx = self.store.overview()['fx']['USD']
            self.assertEqual((fx['rate'],fx['source'],fx['error']), (rate,'新来源',''))
            self.assertEqual(result['outcome'], 'superseded')

    def payload(self, external, price, day=None):
        return dict(external_id=external, label='合成账户', as_of=self.day, complete=True,
                    reported_total=price+10, report_currency='USD', positions=[
                        connectors.position('TEST',1,price,'USD',day or self.day,'合成股票'),
                        connectors.cash_position(10,'USD',day or self.day)])

    def link(self, provider, aid, external, price):
        ident = self.manager.stage(provider, self.payload(external, price, self.prior))
        self.manager.apply(ident, aid, confirmed=True, auto_apply=True)

    def test_takeover_during_quote_and_new_account_level_failure(self):
        pid = self.add()
        def takeover(*args):
            self.link('futu', self.a, 'A', 120)
            return 90, self.day, 'USD', '迟到的报价'
        with patch.object(self.manager, 'quote', side_effect=takeover):
            result = app.sync_quotes(self.store)[-1]
        self.assertEqual(result['outcome'], 'superseded')
        row = self.row(pid)
        self.assertEqual((row['price'],row['quote_date']), (120,self.prior))
        self.assertIn('富途', row['quote_source'])
        with patch.object(self.manager, 'fetch', return_value={'snapshots':[]}):
            self.assertEqual(self.manager.automatic()['results'][0]['outcome'], 'missing')
        with patch.object(self.manager, 'quote') as quote:
            app.sync_quotes(self.store)
            quote.assert_not_called()
        self.assertEqual(self.store.overview()['health']['errors'], 2)
        self.manager.unlink('futu','A')
        self.assertFalse(self.store.overview()['settings']['broker_account_updates'])
        self.assertEqual(self.store.overview()['health']['errors'], 0)

    def test_missing_link_keeps_true_dates_and_retries_exactly_once(self):
        self.manager.save('futu', {})
        self.link('futu', self.a, 'A', 100)
        self.link('futu', self.b, 'B', 200)
        before = self.store.overview()
        ids = [p['id'] for p in before['positions'] if p['account_id']==self.b]
        old = {pid:self.row(pid) for pid in ids}
        previous_success = before['settings']['broker_account_updates'][self.b]['last_success_at']
        at = datetime(2026,11,6,9,5,tzinfo=app.TZ)
        with patch.object(self.manager,'fetch_futu',return_value=[self.payload('A',120)]):
            self.assertTrue(app.daily_update(self.store, at))
        state = self.store.overview()
        self.assertEqual(state['settings']['daily_update_status']['outcome'], 'partial')
        self.assertEqual(state['sync']['account_sync_status'], 'partial')
        self.assertEqual(state['asset_update_summary']['status'], 'partial')
        self.assertEqual(old, {pid:self.row(pid) for pid in ids})
        self.assertEqual(state['health']['errors'], 2)
        summary = {s['account_id']:s for s in state['asset_update_summary']['sources'] if s['provider']=='futu'}
        self.assertEqual(summary[self.a]['status'], 'ready')
        self.assertEqual(summary[self.b]['status'], 'error')
        self.assertEqual(summary[self.b]['outcome'], 'missing')
        self.assertEqual(summary[self.b]['broker_snapshot_date_max'], self.prior)
        self.assertEqual(summary[self.b]['last_successful_sync_at'], previous_success)
        self.assertCountEqual(summary[self.b]['affected_position_ids'], ids)
        restarted = support.ScheduledStore(self.path, seed=False)
        self.assertEqual(restarted.overview()['asset_update_summary']['status'], 'partial')
        self.assertEqual(support.ScheduledStore(self.path.parent/'other.db', seed=False).overview()['asset_update_summary']['status'], 'empty')
        manager = restarted.integrations
        with patch.object(manager, 'fetch_futu', return_value=[self.payload('A',120), self.payload('B',210)]) as fetch:
            self.assertFalse(app.daily_update(restarted, at+timedelta(minutes=59)))
            self.assertTrue(app.daily_update(restarted, at+timedelta(minutes=60)))
            self.assertFalse(app.daily_update(restarted, at+timedelta(minutes=120)))
            fetch.assert_called_once()
        recovered = restarted.overview()
        self.assertEqual(recovered['settings']['daily_update_status']['outcome'], 'success')
        self.assertEqual(recovered['asset_update_summary']['status'], 'ready')
        self.assertEqual(recovered['health']['errors'], 0)

    def test_bad_or_duplicate_snapshot_does_not_stop_valid_sibling(self):
        self.manager.save('schwab', {})
        self.link('schwab', self.a, 'A', 100)
        self.link('schwab', self.b, 'B', 200)
        for bad in ([dict(self.payload('A',110), complete=False)],
                    [self.payload('A',111), self.payload('A',112)],
                    [dict(self.payload('A',115), positions=None)]):
            with self.subTest(count=len(bad)), patch.object(self.manager, 'fetch_schwab',
                    return_value=bad+[self.payload('B',210)]):
                group = self.manager.automatic()
                self.assertEqual(group['status'], 'partial')
                outcomes = {r['account_id']:r for r in group['results']}
                self.assertEqual(outcomes[self.a]['outcome'], 'unverified')
                self.assertTrue(outcomes[self.b]['ok'])
                states = self.store.overview()['positions']
                self.assertEqual({p['account']:p['price'] for p in states if p['symbol']}, {'甲':210, '乙':210})
                with self.store.db() as db:
                    saved_prices = {r['name']: r['price'] for r in db.execute(
                        "SELECT a.name,p.price FROM positions p JOIN accounts a ON a.id=p.account_id WHERE p.active=1 AND p.symbol!=''")}
                self.assertEqual(saved_prices, {'甲':100, '乙':210})

    def test_missing_empty_link_is_visible_and_a_preview_cannot_clear_the_error(self):
        self.manager.save('futu', {})
        self.link('futu', self.a, 'A', 100)
        with self.store.db() as db:
            db.execute("INSERT INTO account_links VALUES('futu','B',?,1,NULL)", (self.b,))
        with patch.object(self.manager, 'fetch_futu', return_value=[self.payload('A',120)]):
            batch = self.manager.automatic()
            self.manager.fetch('futu')  # successful read is not a verified apply
        self.assertEqual(batch['status'], 'partial')
        links = {l['account_id']:l['sync_status'] for l in self.manager.state()['links']}
        self.assertEqual(links[self.b]['outcome'], 'missing')
        self.assertIsNone(links[self.b]['last_success_at'])
        summary = self.store.overview()['asset_update_summary']
        self.assertEqual(summary['status'], 'partial')
        source = next(s for s in summary['sources'] if s['account_id']==self.b)
        self.assertEqual(source['position_count'], 0)
        self.assertEqual(source['affected_position_ids'], [])
        self.assertIsNone(source['broker_snapshot_date_max'])
        self.assertEqual(source['status'], 'error')

    def test_disconnected_account_is_not_restored_by_a_delayed_failure(self):
        self.manager.save('futu', {})
        self.link('futu', self.a, 'A', 100)
        def fail():
            self.manager.unlink('futu','A')
            raise connectors.ConnectorError('迟到的错误')
        with patch.object(self.manager, 'fetch_futu', side_effect=fail):
            result = self.manager.automatic()['results'][0]
        self.assertEqual(result['outcome'], 'superseded')
        state = self.store.overview()
        self.assertEqual(state['health']['errors'], 0)
        self.assertEqual(state['settings']['broker_account_updates'], {})
        self.assertFalse(any(s['provider']=='futu' for s in state['asset_update_summary']['sources']))
        self.assertFalse(next(p for p in self.manager.state()['providers'] if p['id']=='futu')['error'])

    def test_existing_budget_only_counts_allocatable_cny_deposits(self):
        for currency, amount, flags in [('USD',100,{}),('CNY',80,{'is_snapshot':True}),
                                        ('CNY',70,{'include_allocation':False}),('CNY',20,{})]:
            self.store.save_position(dict(account_id=self.a, name='合成现金', currency=currency,
                                          asset_class='cash', price=amount, **flags))
        s = self.store.overview()
        self.assertEqual(wealth_steward.available_cny_cash(s), 20)
        self.assertEqual(s['steward']['available_cny_cash'], 20)
        with self.assertRaisesRegex(ValueError, '人民币'):
            wealth_steward.allocate(s, 30, 'existing')
        s['settings'].update(exposure_targets={'cash':100}, exposure_targets_confirmed=True)
        result = wealth_steward.allocate(s, 20, 'existing')
        self.assertEqual((result['budget_currency'],result['available_cny_cash']), ('CNY',20))
        self.assertEqual(result['post_allocation_total'], s['exposure_allocation']['total'])
