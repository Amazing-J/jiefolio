"""Synthetic, offline Tonghuashun book transitions with CNY and Southbound holdings."""
import json
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app import Store
from connectors import ConnectorError, TZ, position, today


A = dict(stockCode='600000', holdQuantity=100, currentPrice=10, costPrice=9, marketValue=1000)
HK = dict(stockCode='00941', stockName='测试港股', holdQuantity=100, currentPrice=12.5,
          costPrice=10, holdRate=.25, marketValue=1000)


class BookTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name)/'test.sqlite3', seed=False)
        self.manager = self.store.integrations
        with self.store.db() as db:
            for curr, rate in [('CNY', 1), ('HKD', .85), ('USD', 7)]:
                db.execute('INSERT INTO fx VALUES(?,?,?,?,?)', (curr, rate, today(), 'test', ''))
            self.aid = self.store.account(db, '模拟海通', 'CNY')
            self.other = self.store.account(db, '另一账户', 'CNY')
        self.manager.save('ths_ledger', {})
        self.book = dict(id='demo', name='模拟账本')
        self.clock = datetime.fromisoformat(today()+'T16:00:00+08:00')
        for mock in (patch('connectors.now', side_effect=lambda: self.clock.isoformat()),
                     patch.object(self.manager, 'ths_mcp_call', side_effect=lambda load: load(self.tool))):
            mock.start()
            self.addCleanup(mock.stop)

    def tool(self, name, args):
        if name == 'promptAccountSelection':
            return {'fund_key': [self.book]}
        self.assertEqual(name, 'queryStockPosition')
        self.assertEqual(args['fundKey'], self.book['id'])
        return self.response

    def stage(self, rows, cash, hour=10, **overrides):
        self.book['lastSyncTime'] = self.clock.date().isoformat()+f' {hour:02}:00:00' if isinstance(hour, int) else hour
        mv = sum(row['marketValue'] for row in rows)
        self.response = dict(currency='CNY', holdings=rows, availableFunds=cash,
                             totalAsset=mv+cash, totalMarketValue=mv, totalLiability=0)
        self.response.update(overrides)
        return self.manager.fetch('ths_ledger')['snapshots'][0]

    def apply(self, snapshot, first=False):
        return self.manager.apply(snapshot['id'], self.aid, confirmed=first, auto_apply=True, automatic=not first)

    def manual(self, symbol='0941.HK', account=None, **changes):
        data = position(symbol, 100, 12.5, 'HKD', self.clock.date().isoformat(), '测试港股', cost=888)
        data.update(symbol=symbol, account_id=account or self.aid, issuer='我的标签', investment_style='growth')
        data.update(changes)
        with self.store.db() as db:
            return self.store.insert_position(db, data)

    def digest(self):
        with self.store.db() as db:
            return {name: list(map(tuple, db.execute('SELECT * FROM '+name))) for name in
                    ('positions', 'account_links', 'position_links', 'ledger', 'snapshots', 'portfolio_baseline')}

    def test_last_hk_sale_keeps_history_and_reuses_tagged_row_on_repurchase(self):
        self.clock -= timedelta(days=1)
        yesterday = self.clock.date().isoformat()
        with patch('connectors.today', return_value=yesterday), patch('app.today', return_value=yesterday):
            pid = self.manual()
            first = self.stage([A, HK], 500)
            self.apply(first, True)
        self.clock += timedelta(days=1)
        self.assertEqual(self.store.overview()['total'], 2562.5)
        history = self.store.snapshots()
        sold = self.stage([A], 1500, 11)
        self.apply(sold)
        self.assertEqual(self.store.overview()['total'], 2500)
        self.assertEqual(sold['preserved_non_cny_count'], 0)
        self.assertEqual(self.store.snapshots()[:len(history)], history)
        with self.store.db() as db:
            self.assertEqual(tuple(db.execute('SELECT active,issuer,cost_basis FROM positions WHERE id=?',
                                              (pid,)).fetchone()), (0, '我的标签', 1000))
            past = db.execute('SELECT payload FROM external_snapshots WHERE id=?', (first['id'],)).fetchone()
            self.assertEqual(json.loads(past[0])['positions'][1]['quantity'], 100)
        after = self.digest()
        self.assertTrue(self.apply(sold)['unchanged'])
        self.clock += timedelta(seconds=10)
        self.apply(self.stage([A], 1500, 11))
        self.assertEqual(self.digest()['ledger'], after['ledger'])
        with self.assertRaises(ConnectorError):
            self.apply(first)
        self.apply(self.stage([A, dict(HK, costPrice=8, holdRate=.5625)], 500, 12))
        ov = self.store.overview()
        self.assertEqual(ov['total'], 2562.5)
        self.assertEqual([(p['id'], p['issuer'], p['cost_basis']) for p in ov['positions']
                          if p['currency']=='HKD'], [(pid, '我的标签', 800)])
        self.assertAlmostEqual(ov['performance']['estimated_profit'], 0)

    def test_mid_apply_failure_rolls_back_sale_and_cash_together(self):
        self.apply(self.stage([A, HK], 500), True)
        before = self.digest()
        sale = self.stage([A], 1500, 11)
        # A settlement/valuation gap must not emit an adjustment. Interrupt the
        # actual receipt write after positions and cash have both been updated.
        with patch.object(self.manager, '_save_account_update', side_effect=RuntimeError('synthetic rollback')):
            with self.assertRaises(RuntimeError):
                self.apply(sale)
        self.assertEqual(self.digest(), before)
        self.apply(sale)
        self.assertEqual(self.store.overview()['total'], 2500)

    def test_missing_historical_link_blocks_sale_instead_of_only_updating_cash(self):
        self.apply(self.stage([A, HK], 500), True)
        with self.store.db() as db:
            db.execute("DELETE FROM position_links WHERE instrument_key='0941.HK:HKD'")
        before = self.digest()
        with self.assertRaises(ConnectorError):
            self.apply(self.stage([A], 1500, 11))
        self.assertEqual(self.digest(), before)

    def test_partial_sale_then_cash_only_preserves_unmanaged_rows(self):
        self.apply(self.stage([A, HK, dict(HK, stockCode='00700')], 500), True)
        spare = self.manual('0888.HK')
        local = self.manual('600001.SS', currency='CNY')
        with self.store.db() as db:
            db.execute("INSERT INTO position_links VALUES('futu','other','0888.HK:HKD',?)", (spare,))
        half = dict(HK, holdQuantity=50, marketValue=500)
        partial = self.stage([A, half], 2000, 11)
        self.assertEqual((partial['preserved_count'], partial['preserved_non_cny_count']), (2, 1))
        self.apply(partial)
        self.assertEqual(self.store.overview()['total'], 3000+625*.85+1250*.85+1250)
        self.apply(self.stage([], 3500, 12))
        ov = self.store.overview()
        self.assertEqual(ov['total'], 3500+1250*.85+1250)
        self.assertEqual([(p['id'], p['account_sync_provider']) for p in ov['positions']
                          if p['symbol']], [(spare, None), (local, None)])

    def test_later_duplicate_cannot_be_mistaken_for_a_sale(self):
        self.apply(self.stage([A, HK], 500), True)
        self.manual('941')
        before = self.digest()
        with self.assertRaises(ConnectorError):
            self.apply(self.stage([A], 1500, 11))
        self.assertEqual(self.digest(), before)

    def test_same_upload_sale_needs_matching_reread_before_confirmation(self):
        self.apply(self.stage([A, HK], 500), True)
        before = self.digest()
        initial = self.response
        reads = []

        def disagree(name, args):
            if name == 'queryStockPosition':
                reads.append(args)
                if len(reads) == 2:
                    return initial
            return self.tool(name, args)

        with patch.object(self.manager, 'ths_mcp_call', side_effect=lambda load: load(disagree)):
            with self.assertRaisesRegex(ConnectorError, '不一致'):
                self.stage([A], 1500, hour=10)
        self.assertEqual(len(reads), 2)
        self.assertEqual(reads[0], reads[1])
        verified = self.stage([A], 1500, hour=10)
        self.assertFalse(verified['blocked'])
        self.assertEqual(self.digest(), before)
        self.assertTrue(self.manager.apply(verified['id'], self.aid, confirmed=True, auto_apply=True)['committed'])
        self.assertNotEqual(self.digest()['positions'], before['positions'])

    def test_unproven_sale_never_credits_cash_or_changes_book(self):
        self.apply(self.stage([A, HK], 500), True)
        before = self.digest()
        for changes in [dict(hour=9), dict(hour=10, truncated=True), dict(hour=17), dict(hour=''), dict(hour='invalid'),
                        dict(hour=str(datetime.now(TZ).date()-timedelta(days=1))+' 12:00:00'),
                        dict(totalMarketValue=None), dict(totalMarketValue=1001), dict(totalLiability=None),
                        dict(totalAsset=2501), dict(complete=False), dict(hasMore=True), dict(totalCount=2),
                        dict(isComplete=False), dict(truncated=True), dict(totalLiability=False),
                        dict(fundKey='different'), dict(holdings=[dict(A, currentPrice=99)]),
                        dict(holdings=[], totalMarketValue=0, availableFunds=0, totalAsset=0),
                        dict(holdings=[], totalMarketValue=1, availableFunds=2500, totalAsset=2500)]:
            with self.subTest(changes=changes):
                with self.assertRaises(ConnectorError):
                    snap = self.stage([A], 1500, **{'hour':11, **changes})
                    self.assertTrue(snap['blocked'], changes)
                    self.apply(snap)
                self.assertEqual(self.digest(), before)
        self.book['id'] = 'wrong-book'
        self.stage([A], 1500, 11)
        self.manager.automatic()
        self.assertEqual(self.digest(), before)
        self.assertGreater(self.store.overview()['health']['errors'], 0)

    def test_hkd_cost_needs_independent_evidence(self):
        self.manual()
        unverified = {k:v for k,v in HK.items() if k!='holdRate'}
        for hour, changes in enumerate([{}, dict(holdRate='nan'), dict(holdRate=.25, costCurrency='CNY')], 10):
            row = dict(unverified, **changes)
            snap = self.stage([A, row, dict(row, stockCode='00700')], 500, hour)
            self.apply(snap, hour==10)
            self.assertEqual({p['symbol']:p['cost_basis'] for p in self.store.overview()['positions']
                              if p['currency']=='HKD'}, {'0941.HK':888, '0700.HK':None})
            self.assertIn('成本', ''.join(snap['warnings']))
        self.apply(self.stage([A, HK, dict(HK, stockCode='00700')], 500, 13))
        self.assertEqual([p['cost_basis'] for p in self.store.overview()['positions']
                          if p['currency']=='HKD'], [1000, 1000])

    def test_legacy_unapplied_preview_cannot_restore_unchecked_cost(self):
        self.manual()
        self.stage([A, HK], 500)
        old = self.manager.fetch_ths_ledger()[0]
        del old['verified_book']
        snap_id = self.manager.stage('ths_ledger', old)
        self.assertTrue(self.manager.preview(snap_id)['blocked'])
        with self.assertRaises(ConnectorError):
            self.manager.apply(snap_id, self.aid, confirmed=True)
        self.assertEqual(self.store.overview()['positions'][0]['cost_basis'], 888)

    def test_new_hk_coverage_adopts_unique_manual_row_only(self):
        pid = self.manual(provider='manual', symbol='00941.HK')
        other_id = self.manual(account=self.other)
        spare = self.manual('0888.HK')
        self.apply(self.stage([A], 500), True)
        snap = self.stage([A, dict(HK, holdRate=None, currentPrice=13)], 500, 11)
        self.apply(snap)
        ov = self.store.overview()
        # Same HK security across accounts shares unified current price 13,
        # while THS adoption/ownership and DB rows of the other account remain untouched.
        self.assertEqual(ov['total'], 1500+(1300+1300+1250)*.85)
        hk = {p['id']:p for p in ov['positions'] if p['currency']=='HKD'}
        self.assertEqual(set(hk), {pid, other_id, spare})
        self.assertEqual(tuple(hk[pid][k] for k in ('issuer','investment_style','cost_basis','price')),
                         ('我的标签', 'growth', 888, 13))
        self.assertEqual(hk[pid]['account_sync_provider'], 'ths_ledger')
        self.assertIsNone(hk[spare]['account_sync_provider'])
        self.assertEqual(hk[spare]['price'], 12.5)
        self.assertIsNone(hk[other_id]['account_sync_provider'])
        self.assertEqual(hk[other_id]['price'], 13)
        with self.store.db() as db:
            self.assertEqual(db.execute('SELECT price FROM positions WHERE id=?', (other_id,)).fetchone()[0], 12.5)

    def test_conflicting_ownership_or_ambiguous_manual_rows_block_whole_snapshot(self):
        self.apply(self.stage([A], 500), True)
        pid = self.manual()
        with self.store.db() as db:
            db.execute("INSERT INTO position_links VALUES('futu','elsewhere','0941.HK:HKD',?)", (pid,))
        for hour in (11, 12):
            if hour == 12:
                with self.store.db() as db:
                    db.execute("DELETE FROM position_links WHERE provider='futu'")
                self.manual()
            before = self.digest()
            with self.assertRaises(ConnectorError):
                self.apply(self.stage([A, HK], 600, hour))
            self.assertEqual(self.digest(), before)

    def test_name_without_security_identifier_is_not_ownership(self):
        self.apply(self.stage([A], 500), True)
        pid = self.manual()
        with self.store.db() as db:
            db.execute("UPDATE positions SET symbol='',quote_symbol='' WHERE id=?", (pid,))
        before = self.digest()
        with self.assertRaises(ConnectorError):
            self.apply(self.stage([A, HK], 500, 11))
        self.assertEqual(self.digest(), before)

    def test_retired_link_allows_confirmed_replacement_and_keeps_history(self):
        with self.store.db() as db:
            db.execute("INSERT INTO account_links VALUES('richeasy','legacy',?,1,'historic')", (self.aid,))
            db.execute("INSERT INTO position_links VALUES('richeasy','legacy','old','historic-pid')")
        snap = self.stage([A, HK], 500)
        before = self.digest()
        with self.assertRaises(ConnectorError):
            self.apply(snap)
        self.assertEqual(self.digest(), before)
        self.apply(snap, True)
        self.assertTrue(self.apply(snap)['unchanged'])
        with self.store.db() as db:
            history = self.store.get_settings(db)['legacy_binding_richeasy']['archived_links']
            self.assertEqual([l['last_snapshot'] for l in history], ['historic'])
            self.assertEqual(db.execute("SELECT position_id FROM position_links WHERE provider='richeasy'").fetchone()[0],
                             'historic-pid')
            self.assertEqual(list(map(tuple, db.execute('SELECT provider,account_id FROM account_links'))),
                             [('ths_ledger', self.aid)])
        self.book['id'] = 'other'
        with self.assertRaises(ConnectorError):
            self.apply(self.stage([A], 1500, 12), True)
        self.assertEqual(self.store.overview()['total'], 2562.5)
