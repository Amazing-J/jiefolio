from tests import support
"""Broker-only regression fixtures. In-process adapters, loopback HTTP and disposable stores."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import hashlib
import http.client
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import app
import connectors as c
from desktop_observations import TOS_PRICE_SOURCE


class BrokerAmounts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/'synthetic.db'
        self.day = c.today()
        self.stamp = self.day+'T00:00:00+08:00'
        self.store = support.ScheduledStore(self.path, seed=False)
        self.manager = self.store.integrations
        self.manager.save('futu', {})
        with self.store.db() as db:
            db.executemany("INSERT INTO fx VALUES(?,?,?,'fixture','')",
                           [(k,r,self.day) for k,r in [('HKD',.9), ('USD',7), ('CNY',1)]])
            self.ids = {k:self.store.account(db,k,'USD') for k in ('A','B','C')}
        self.server = app.ThreadingHTTPServer(('127.0.0.1',0),app.Handler)
        self.server.auth=support.SignedIn()
        self.server.store = self.store
        thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval':.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join,2)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def api(self, path, body=None, status=200):
        conn = http.client.HTTPConnection('127.0.0.1',self.server.server_port,timeout=5)
        try:
            conn.request('GET' if body is None else 'POST','/api/'+path,
                         None if body is None else json.dumps(body), support.headers(self.server))
            response = conn.getresponse()
            result = json.loads(response.read())
            self.assertEqual(response.status,status)
            return result
        finally:
            conn.close()

    def payload(self, key, qty=2, cash=10, price=50):
        rows = [c.position('DEMO',qty,price,'USD',self.day)] if qty else []
        rows.append(c.cash_position(cash,'USD',self.day))
        return dict(external_id=key,label='fixture',as_of=self.stamp,positions=rows,
                    reported_total=qty*price+cash,report_currency='USD',complete=True)

    def bind(self, payload, provider='futu'):
        ident = self.manager.stage(provider,payload)
        self.manager.apply(ident,self.ids[payload['external_id']],confirmed=True,auto_apply=True)
        return ident

    def history(self):
        with self.store.db() as db:
            return {name:list(map(tuple,db.execute('SELECT * FROM '+name))) for name in
                    ('positions','ledger','snapshots','monthly_archives','account_links','position_links')}

    def shares(self):
        return {key:sum(p['quantity'] for p in self.store.overview()['positions']
                        if p['account_id']==aid and p['symbol']=='DEMO') for key,aid in self.ids.items()}

    def account(self, key):
        return next(a for a in self.api('collection')['accounts'] if a['id']==self.ids[key])

    def test_legacy_inflated_tos_preview_never_uses_original_total_as_booked_total(self):
        payload = self.payload('A')
        payload['positions'][0]['quote_source'] = TOS_PRICE_SOURCE
        payload['broker_valuation_total'] = 110
        for change in (dict(broker_valuation_total=10,reported_total=10),
                       dict(broker_valuation_total=109.94,reported_total=110),
                       dict(reported_total=110.51), dict(report_currency='HKD')):
            with self.subTest(change=change):
                ident = self.manager.stage('tos',dict(payload,**change))
                before = self.history()
                self.assertTrue(self.api('connections/preview',dict(snapshot_id=ident))['blocked'])
                self.api('connections/apply',dict(snapshot_id=ident,account_id=self.ids['A'],confirmed=True),400)
                self.assertEqual(before,self.history())
        for gap in (.1,.5):
            ident = self.manager.stage('tos',dict(payload,reported_total=110+gap))
            self.assertFalse(self.manager.preview(ident)['blocked'])
        for error in (.01,.011):
            ident = self.manager.stage('tos',dict(payload,broker_valuation_total=110-error))
            self.assertEqual(self.manager.preview(ident)['blocked'],error > .01)

    def test_restart_and_month_end_recheck_applied_amounts_without_editing_history(self):
        # Emulate old applied links without editing a stored payload or signature.
        for key,provider in zip(self.ids,('tos','schwab','futu')):
            payload = self.payload(key)
            if provider=='tos':
                payload['positions'][0]['quote_source'] = TOS_PRICE_SOURCE
                payload['broker_valuation_total'] = 110
            original = self.bind(payload,provider)
            with self.store.db() as db:
                if provider=='tos':
                    desktop = dict(enabled=True,account_id=self.ids[key],client_account_id=key,
                                   request_id='req',completed_request_id='req',last_snapshot=original,
                                   last_observed_at=self.stamp,last_success=self.stamp)
                    self.store.put_setting(db,'legacy_binding_tos',desktop)
            a = self.account(key)
            self.assertTrue(a['automatic_allowed'])
            self.api('collection',dict(action='account',method='automatic',confirmed=True,
                                       account_id=a['id'],signature=a['signature']))
            invalid = dict(payload,reported_total=10)
            if provider=='tos':
                invalid.update(broker_valuation_total=10)
            legacy = self.manager.stage(provider,invalid)
            with self.store.db() as db:
                db.execute('UPDATE account_links SET last_snapshot=? WHERE account_id=?',(legacy,self.ids[key]))
                if provider=='tos':
                    self.store.put_setting(db,'legacy_binding_tos',dict(desktop,last_snapshot=legacy))
        before = self.history()
        self.server.store = support.ScheduledStore(self.path,seed=False)
        for key in self.ids:
            with self.subTest(key=key):
                a = self.account(key)
                self.assertEqual(a['broker_status']['outcome'],'unverified')
                self.assertFalse(a['confirmed'] or a['automatic_allowed'])
                self.api('collection',dict(action='account',method='automatic',confirmed=True,
                                           account_id=a['id'],signature=a['signature']),400)
        self.assertEqual(before,self.history())

    def test_conflicting_market_currency_and_offsetting_cash_cannot_pass_by_total(self):
        payload = self.payload('A')
        payload['positions'][0]=c.position('0001.HK',2,50,'USD',self.day)
        for provider in ('futu','schwab'):
            with self.subTest(provider=provider):
                self.assertTrue(self.manager.preview(self.manager.stage(provider,payload))['blocked'])
        # US and HK cash changes cancel exactly at the broker conversion rate.
        rows = [c.cash_position(-1,'USD',self.day),c.cash_position(108,'HKD',self.day),
                c.cash_position(0,'CNY',self.day)]
        common = dict(hk_cash=100,us_cash=0,cn_cash=0,market_val=0)
        quotes = {'HKD':dict(common,currency='HKD',cash=100,total_assets=100),
                  'USD':dict(common,currency='USD',cash=12.5,total_assets=12.5)}
        payload.update(positions=rows,report_currency='HKD',reported_total=100,broker_fx_quotes=quotes)
        self.assertTrue(self.manager.preview(self.manager.stage('futu',payload))['blocked'])
        for view in quotes.values():
            view.update(hk_cash=108,us_cash=-1)
        self.bind(payload)
        self.assertTrue(self.account('A')['automatic_allowed'])
        self.assertAlmostEqual(self.store.overview()['total'],108*.9-7)

    def test_cash_only_has_no_stock_tick_allowance_but_keeps_five_cent_rounding(self):
        for provider in ('futu','schwab'):
            for gap in (.05,.051):
                with self.subTest(provider=provider,gap=gap):
                    cash = dict(self.payload('A',0),reported_total=10+gap)
                    ident = self.manager.stage(provider,cash)
                    self.assertEqual(self.manager.preview(ident)['blocked'],gap > .05)
                    stock = dict(self.payload('A'),reported_total=110+gap)
                    self.assertFalse(self.manager.preview(self.manager.stage(provider,stock))['blocked'])

    def test_schwab_explicit_foreign_currency_is_not_relabelled_usd(self):
        instrument = dict(assetType='EQUITY',symbol='DEMO')
        stock = dict(instrument=instrument,longQuantity=2,marketValue=100)
        account = dict(accountNumber='A',positions=[stock],currentBalances=dict(cashBalance=10,liquidationValue=110))
        valid = dict(deepcopy(account),accountNumber='B')
        for target in (account,account['currentBalances'],stock,instrument):
            target['currency']='HKD'
            raw = [dict(securitiesAccount=value) for value in (account,valid)]
            with patch.object(self.manager,'schwab_request',return_value=raw):
                bad,good = self.manager.fetch_schwab()
                self.assertTrue(self.manager.preview(self.manager.stage('schwab',bad))['blocked'])
                self.assertFalse(self.manager.preview(self.manager.stage('schwab',good))['blocked'])
            del target['currency']

    def test_futu_explicit_zero_market_value_and_wrong_currency_isolate_one_account(self):
        stock = dict(code='HK.00001',currency='HKD',qty=2,nominal_price=50,market_val=100)
        funds = dict(hk_cash=10,us_cash=0,cn_cash=0,market_val=100,total_assets=110,cash=10,currency='HKD')
        sdk = SimpleNamespace(Currency=SimpleNamespace(HKD='HKD'),TrdEnv=SimpleNamespace(REAL='REAL'))
        for change in (dict(market_val=0),dict(currency='USD')):
            ctx = SimpleNamespace(get_acc_list=lambda:[dict(acc_id=n,trd_env='REAL',acc_type='CASH') for n in (1,2)],
                    position_list_query=lambda acc_id,**kw:[dict(stock,**change) if acc_id==1 else stock],
                    accinfo_query=lambda **kw:[funds],close=lambda:None)
            with patch.object(self.manager,'futu_context',return_value=ctx), \
                 patch.object(self.manager,'futu',return_value=sdk), \
                 patch.object(self.manager,'futu_rows',side_effect=lambda x:x):
                result = self.api('connections/fetch',dict(provider='futu'))['snapshots']
                self.assertEqual([s['blocked'] for s in result],[True,False])

    def test_balanced_subset_and_superseded_manual_preview_cannot_drop_stock(self):
        original = self.payload('A')
        original['positions'].insert(0, c.position('ETFX',1.25,40,'USD',self.day))
        original['reported_total'] += 50
        self.bind(original)
        before = self.history()
        self.assertEqual(self.sync([self.payload('A')])[self.ids['A']],'unverified')
        self.assertEqual(before,self.history())
        sale = self.payload('A',cash=60)
        prior = self.manager.stage('futu',sale)
        fresh = self.manager.stage('futu',self.payload('A',cash=61))
        with self.assertRaises(c.ConnectorError):
            self.manager.apply(prior,self.ids['A'],confirmed=True,auto_apply=True)
        self.assertEqual(before,self.history())
        self.assertTrue(self.manager.apply(fresh,self.ids['A'],confirmed=True,auto_apply=True)['ok'])
        self.assertEqual(self.shares()['A'],2)

    def test_unverified_or_missing_sibling_is_not_a_sale_or_transfer_receipt(self):
        self.bind(self.payload('A',2))
        self.bind(self.payload('B',1))
        empty = self.payload('A',0)
        for siblings in ([],[dict(empty,complete=False)],[dict(empty,positions=None)],
                         [dict(empty,reported_total=999)],[empty,empty]):
            result = self.sync(siblings+[self.payload('B',self.shares()['B']+2)])
            self.assertEqual(result[self.ids['B']],'updated')
            self.assertEqual(self.shares()['A'],2)

    def transfer(self, reverse=False):
        prior = [self.payload('A',2),self.payload('B',1),self.payload('C',2)]
        for p in (prior[::-1] if reverse else prior):
            self.bind(p)
        batch = [self.payload('A',0),self.payload('B',3),self.payload('C',2,price=51)]
        return batch if reverse else batch[::-1]

    def sync(self, batch, manager=None):
        manager = manager or self.manager
        with patch.object(manager,'fetch_futu',return_value=deepcopy(batch)):
            result = manager.automatic()
        return {r['account_id']:r['outcome'] for r in result['results']}

    def check_transfer(self, reverse):
        batch = self.transfer(reverse)
        result = self.sync(batch)
        self.assertEqual(result,{self.ids['A']:'unverified',self.ids['B']:'unverified',self.ids['C']:'updated'})
        self.assertEqual(self.shares(),dict(A=2,B=1,C=2))
        self.assertFalse(self.account('B')['automatic_allowed'])
        self.assertTrue(self.account('C')['automatic_allowed'])
        self.server.store = support.ScheduledStore(self.path,seed=False)
        with patch.object(self.server.store.integrations,'fetch_futu',return_value=batch):
            snapshots = self.api('connections/fetch',{'provider':'futu'})['snapshots']
        previews = {s['external_id']:s for s in snapshots}
        self.assertTrue(previews['B']['blocked'])
        before = self.history()
        def confirm(key,status):
            return self.api('connections/apply',dict(snapshot_id=previews[key]['id'],confirmed=True,
                            auto_apply=True,account_id=self.ids[key]),status)
        confirm('B',400)
        self.assertEqual(before,self.history())
        confirm('A',200)
        confirm('B',400)  # A new fetch is required, even after manual source confirmation.
        self.assertEqual(self.sync(batch)[self.ids['B']],'updated')
        self.assertEqual(self.shares(),dict(A=0,B=3,C=2))
        self.assertTrue(self.account('B')['automatic_allowed'])

    def test_transfer_source_applies_first(self):
        self.check_transfer(False)

    def test_transfer_recipient_applies_first(self):
        self.check_transfer(True)

    def test_two_concurrent_batches_cannot_duplicate_the_same_retained_shares(self):
        batch = self.transfer()
        other = support.ScheduledStore(self.path,seed=False).integrations
        barrier = threading.Barrier(2,timeout=5)
        def run(manager,items):
            def fetch():
                barrier.wait()
                return deepcopy(items)
            with patch.object(manager,'fetch_futu',side_effect=fetch):
                return manager.automatic()['results']
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(run,self.manager,batch),pool.submit(run,other,batch[::-1])]
            for job in jobs:
                outcomes = {r['account_id']:r['outcome'] for r in job.result(timeout=10)}
                self.assertEqual(outcomes[self.ids['B']],'unverified')
        self.assertEqual(self.shares(),dict(A=2,B=1,C=2))

    def test_recheck_under_write_lock_if_empty_source_changed_after_staging(self):
        self.bind(self.payload('B',0))
        self.bind(self.payload('A',0))
        other = support.ScheduledStore(self.path,seed=False).integrations
        fetch = self.manager.fetch
        def interleave(*args,**kwargs):
            result = fetch(*args,**kwargs)
            self.assertFalse(any(s['blocked'] for s in result['snapshots']))
            changed = other.stage('futu',self.payload('A',2))
            other.apply(changed,self.ids['A'],confirmed=True,auto_apply=True)
            return result
        with patch.object(self.manager,'fetch',side_effect=interleave):
            result = self.sync([self.payload('B',2),self.payload('A',0)])
        self.assertEqual(result,{self.ids['B']:'unverified',self.ids['A']:'superseded'})
        self.assertEqual(self.shares(),dict(A=2,B=0,C=0))

    def test_same_symbol_without_matching_transfer_or_with_cash_trade_is_independent(self):
        self.bind(self.payload('A',2))
        self.bind(self.payload('B',1))
        # A and B can hold identical share counts. The new quantity differs from the delta.
        self.assertEqual(self.sync([self.payload('A',0),self.payload('B',2)])[self.ids['B']],'updated')
        for sold,bought in ((110,10),(10,-90)):
            current = self.shares()['B']
            batch = [self.payload('A',0,sold),self.payload('B',current+2,bought)]
            self.assertEqual(self.sync(batch)[self.ids['B']],'updated')
        self.assertEqual(self.shares(),dict(A=2,B=6,C=0))

    def test_empty_source_small_credit_is_not_payment_for_an_identical_unfunded_lot(self):
        self.bind(self.payload("A",2.5,-10,40))
        self.bind(self.payload("B",1.25,30,40))
        before = self.history()
        for cash in (0,-9):
            batch = [self.payload("A",0,cash,40),self.payload("B",3.75,30,40)]
            for order in (batch,batch[::-1]):
                self.assertEqual(set(self.sync(order).values()),{"unverified"})
                self.assertEqual(self.shares(),dict(A=2.5,B=1.25,C=0))
                self.assertEqual(before["snapshots"],self.history()["snapshots"])
        reopened = support.ScheduledStore(self.path,seed=False).integrations
        self.assertEqual(self.sync([batch[1]],reopened)[self.ids["B"]],"unverified")
        self.assertEqual(self.shares(),dict(A=2.5,B=1.25,C=0))
        # A paid purchase is independent. A lower contemporaneous mark
        # can also corroborate a sale for less than yesterday's value.
        paid = [self.payload("A",0,0,40),self.payload("B",3.75,-70,40)]
        self.assertEqual(self.sync(paid)[self.ids["B"]],"updated")
        sale = [self.payload("A",0,65,40),self.payload("B",6.25,-70,30)]
        self.assertEqual(self.sync(sale)[self.ids["B"]],"updated")

    def test_empty_source_and_recipient_fee_hold_through_restart_but_paid_third_trade_runs(self):
        self.bind(self.payload("A",2.5,-10,40))
        self.bind(self.payload("B",1.25,30,40))
        self.bind(self.payload("C",1.25,30,40))
        before = self.history()
        for payment in (.06,1,99):
            batch = [self.payload("A",0,0,40),self.payload("B",3.75,30-payment,40)]
            for order in (batch,batch[::-1]):
                result = self.sync(order + [self.payload("C",3.75,-70,40)])
                self.assertEqual(result[self.ids["A"]],"unverified")
                self.assertEqual(result[self.ids["B"]],"unverified")
                self.assertEqual(self.shares(),dict(A=2.5,B=1.25,C=3.75))
                self.assertEqual(before["snapshots"][0][1],self.history()["snapshots"][0][1])
                reopened = support.ScheduledStore(self.path,seed=False).integrations
                self.assertEqual(self.sync([batch[1]],reopened)[self.ids["B"]],"unverified")
        self.assertEqual(before["ledger"],self.history()["ledger"])

    def test_partial_source_alone_cannot_close_a_line_on_a_dividend(self):
        source, _ = self.move_whole_line()
        before = self.history()
        def credit(amount):
            changed = deepcopy(source)
            changed["positions"][-1] = c.cash_position(10+amount,"USD",self.day)
            changed["reported_total"] += amount
            return changed
        # The sibling is absent. Its purchase cannot be assumed, nor can
        # a small balance change authorize closing a whole security.
        self.assertEqual(self.sync([credit(1)])[self.ids["A"]],"unverified")
        self.assertEqual(before,self.history())
        # A separate, fully paid purchase cannot be used as the source's proceeds.
        paid = self.payload("B",3.75,-115)
        self.assertEqual(self.sync([credit(1),paid]),{self.ids["A"]:"unverified",self.ids["B"]:"updated"})
        self.assertEqual(self.shares(),dict(A=2.5,B=3.75,C=0))
        self.assertEqual(self.sync([credit(125)])[self.ids["A"]],"updated")
        self.assertEqual(self.shares(),dict(A=0,B=3.75,C=0))

    def test_carried_project_mark_cannot_turn_recipient_fee_into_a_purchase(self):
        def book(key,quantity,cash,carried=False):
            stock = c.position("0941.HK",quantity,.4 if carried else 40,"HKD",self.day)
            stock.update(source_market_value=quantity*40,carried_price=carried)
            rows = ([stock] if quantity else []) + [c.cash_position(v,k,self.day) for k,v in
                                                  (("HKD",cash),("USD",0),("CNY",0))]
            view = dict(currency="HKD",total_assets=quantity*40+cash,market_val=quantity*40,
                        cash=cash,hk_cash=cash,us_cash=0,cn_cash=0)
            return dict(external_id=key,label="fixture",as_of=self.stamp,positions=rows,complete=True,
                        reported_total=view["total_assets"],report_currency="HKD",broker_fx_quotes={"HKD":view})
        self.bind(book("A",2.5,10))
        self.bind(book("B",1.25,30))
        before = self.history()
        batch = [book("A",0,10),book("B",3.75,29,True)]
        self.assertEqual(set(self.sync(batch).values()),{"unverified"})
        self.assertEqual(before,self.history())
        batch[1] = book("B",3.75,-70,True)
        self.assertEqual(self.sync(batch)[self.ids["B"]],"updated")

    def test_same_payment_cannot_fund_two_matching_lots(self):
        def add_other(row):
            row["positions"].insert(0,c.position("OTHER",1,100,"USD",self.day))
            row["reported_total"] += 100
            return row
        self.bind(add_other(self.payload("A",2)))
        self.bind(self.payload("B",1))
        # Both transfers are worth 100. A single 100 debit cannot explain both.
        batch = [self.payload("A",0),add_other(self.payload("B",3,-90))]
        before = self.history()
        self.assertEqual(set(self.sync(batch).values()),{"unverified"})
        self.assertEqual(before,self.history())

    def test_small_cash_changes_do_not_split_transfer_even_after_one_sided_retry(self):
        batch = self.move_whole_line()
        initial = self.history()
        original = self.manager.apply
        def fail_source(ident,aid,**kwargs):
            result = original(ident,aid,**kwargs)
            if aid == self.ids["A"]:
                raise c.ConnectorError("interrupted")
            return result
        for credit, debit in ((1,0),(0,1),(1,1)):
            revised = deepcopy(batch)
            for item,change in zip(revised,(credit,-debit)):
                item["positions"][-1] = c.cash_position(10+change,"USD",self.day)
                item["reported_total"] += change
            for order in (revised,revised[::-1]):
                with patch.object(self.manager,"apply",side_effect=fail_source):
                    self.assertEqual(set(self.sync(order).values()),{"unverified"})
                self.assertEqual(initial,self.history())
                reopened = support.ScheduledStore(self.path,seed=False).integrations
                for item in order:
                    self.assertEqual(self.sync([item],reopened)[self.ids[item["external_id"]]],"unverified")
                    self.assertEqual(initial,self.history())
        self.assertEqual(set(self.sync(revised).values()),{"updated"})
        self.assertEqual(self.shares(),dict(A=0,B=3.75,C=0))
        self.assertEqual(initial["snapshots"][0][1],self.history()["snapshots"][0][1])
        self.assertEqual(initial["ledger"],self.history()["ledger"])

    def test_normal_partial_transfer_and_no_cross_ledger_inference(self):
        self.bind(self.payload('A',3))
        self.bind(self.payload('B',0))
        result = self.sync([self.payload('B',2),self.payload('A',1)])
        self.assertTrue(all(v=='updated' for v in result.values()))
        self.assertEqual(self.shares(),dict(A=1,B=2,C=0))
        other = support.ScheduledStore(self.path.parent/'other.db',seed=False)
        other.integrations.save('futu',{})
        with other.db() as db:
            db.execute("INSERT INTO fx VALUES('USD',7,?,'fixture','')",(self.day,))
            aid = other.account(db,'B','USD')
        initial = other.integrations.stage('futu',self.payload('B',0))
        other.integrations.apply(initial,aid,confirmed=True,auto_apply=True)
        batch = [self.payload('A',0),self.payload('B',1)]
        self.assertEqual(self.sync(batch,other.integrations),{aid:'updated'})
        self.assertEqual(self.shares(),dict(A=1,B=2,C=0))

    def move_whole_line(self, reverse=False):
        def source(qty):
            row = self.payload("A",qty)
            row["positions"].insert(0,c.position("KEEP",1,40,"USD",self.day))
            row["reported_total"] += 40
            return row
        prior = [source(2.5),self.payload("B",1.25)]
        for p in prior[::-1] if reverse else prior:
            self.bind(p)
        batch = [source(0),self.payload("B",3.75)]
        return batch[::-1] if reverse else batch

    def with_stock(self, item, symbol, quantity=1):
        item["positions"].insert(0, c.position(symbol, quantity, 50, "USD", self.day))
        item["reported_total"] += quantity*50
        return item

    def split(self, reverse=False, converge=False, empty=False):
        def source(q):
            p = self.payload("A", q)
            return p if empty else self.with_stock(p, "KEEP")
        first = [source(1.5 if converge else 2.5), self.payload("B", 1.25), self.payload("C", 2)]
        last = [source(0), self.payload("B", 3.75 if converge else 2.75),
                self.payload("C", 1 if converge else 3)]
        for item in first[::-1] if reverse else first:
            self.bind(item)
        return last[::-1] if reverse else last

    def check_group(self, reverse, converge):
        batch = self.split(reverse, converge)
        before = self.history()
        with patch.object(self.manager, "fetch_futu", return_value=batch):
            previews = self.api("connections/fetch", {"provider":"futu"})["snapshots"]
        for item in previews:
            self.assertTrue(item["blocked"])
            self.api("connections/apply", dict(snapshot_id=item["id"], confirmed=True,
                     account_id=item["account_id"], auto_apply=True), 400)
        self.assertEqual(before, self.history())
        self.assertEqual(set(self.sync(batch).values()), {"updated"})
        self.assertEqual(self.shares(), dict(A=0,B=3.75,C=1) if converge else dict(A=0,B=2.75,C=3))
        self.assertEqual(before["ledger"], self.history()["ledger"])
        self.assertEqual(before["snapshots"][0][1], self.history()["snapshots"][0][1])

    def test_split_transfer(self):
        self.check_group(False, False)

    def test_split_transfer_reversed(self):
        self.check_group(True, False)

    def test_converging_whole_and_partial_transfer(self):
        self.check_group(False, True)

    def test_converging_whole_and_partial_transfer_reversed(self):
        self.check_group(True, True)

    def test_split_empty_needs_confirmation_before_fresh_receipts(self):
        batch = self.split(empty=True)
        before = self.history()
        self.assertEqual(set(self.sync(batch).values()), {"unverified"})
        self.assertEqual(before, self.history())
        with patch.object(self.manager, "fetch_futu", return_value=batch):
            a,b,d = self.manager.fetch("futu")["snapshots"]
        self.assertTrue(b["blocked"] and d["blocked"])
        self.manager.apply(a["id"], self.ids["A"], confirmed=True, auto_apply=True)
        for item in (b,d):
            with self.assertRaises(c.ConnectorError):
                self.manager.apply(item["id"], item["account_id"], confirmed=True, auto_apply=True)
        self.assertEqual(self.sync(batch[1:]), {self.ids["A"]:"missing", self.ids["B"]:"updated",
                                               self.ids["C"]:"updated"})
        self.assertEqual(self.shares(), dict(A=0,B=2.75,C=3))

    def test_changed_recipient_cannot_release_empty_source_even_with_partial_payment(self):
        self.bind(self.payload("A",2.5))
        self.bind(self.payload("B",1.25,30))
        before = self.history()
        source = self.payload("A",0)
        self.assertEqual(set(self.sync([source,self.payload("B",3.75,30)]).values()), {"unverified"})
        for cash, peers in ((17.5,[]),(30,[source]),(16.5,[])):
            manager = support.ScheduledStore(self.path,seed=False).integrations
            result = self.sync([self.payload("B",4,cash),*peers],manager)
            self.assertEqual(result[self.ids["B"]],"unverified")
            self.assertEqual(before,self.history())
        self.assertEqual(self.sync([self.payload("B",4,-107.5)])[self.ids["B"]],"updated")

    def test_ambiguous_receipts_survive_restart_and_require_all_legs(self):
        source, dest = self.move_whole_line()
        self.bind(self.payload("C",1))
        third = self.payload("C",3.5)
        before = self.history()
        self.assertEqual(set(self.sync([source,dest,third]).values()),{"unverified"})
        for items in ([dest], [dest,source], [third]):
            result = self.sync(items,support.ScheduledStore(self.path,seed=False).integrations)
            self.assertTrue(all(result[self.ids[p["external_id"]]]=="unverified" for p in items))
            self.assertEqual(before,self.history())
        self.assertEqual(set(self.sync([dest,source,self.payload("C",3.5,-115)]).values()),{"updated"})

    def test_source_quote_change_or_unlink_does_not_confirm_a_pending_exit(self):
        self.bind(self.payload("A",2.5))
        self.bind(self.payload("B",1.25))
        dest = self.payload("B",3.75)
        self.assertEqual(set(self.sync([self.payload("A",0),dest]).values()),{"unverified"})
        # A newer accepted snapshot still contains the entire source lot.
        self.sync([self.payload("A",2.5,price=51)])
        self.assertEqual(self.sync([dest])[self.ids["B"]],"unverified")
        self.manager.unlink("futu","A")
        self.assertEqual(self.sync([dest])[self.ids["B"]],"unverified")
        self.assertEqual(self.shares(),dict(A=2.5,B=1.25,C=0))

    def test_changed_receiver_after_rollback_needs_the_source_even_after_manual_preview(self):
        batch = self.move_whole_line()
        before = self.history()
        original = self.manager.apply
        def interrupt(*args,**kwargs):
            original(*args,**kwargs)
            raise RuntimeError("interrupted")
        with patch.object(self.manager,"apply",side_effect=interrupt):
            self.assertEqual(set(self.sync(batch).values()),{"unverified"})
        manager = support.ScheduledStore(self.path,seed=False).integrations
        revised = self.payload("B",4,-2.5)
        with patch.object(manager,"fetch_futu",return_value=[revised]):
            preview, = manager.fetch("futu")["snapshots"]
        self.assertTrue(preview["blocked"])
        with self.assertRaises(c.ConnectorError):
            manager.apply(preview["id"],self.ids["B"],confirmed=True,auto_apply=True)
        for dest in (revised,self.payload("B",3.5,22.5),batch[1]):
            self.assertEqual(self.sync([dest],manager)[self.ids["B"]],"unverified")
            self.assertEqual(before,self.history())
        self.assertEqual(set(self.sync(batch,manager).values()),{"updated"})

    def test_split_recheck_requires_both_legs_and_full_consideration_for_extra_units(self):
        batch = self.split(converge=True)
        before = self.history()
        with patch.object(self.manager,"apply",side_effect=RuntimeError("interrupted")):
            self.assertEqual(set(self.sync(batch).values()),{"unverified"})
        manager = support.ScheduledStore(self.path,seed=False).integrations
        # A and C send 1.5 and 1. B separately buys another 0.25.
        paid = self.payload("B",4,-2.5)
        self.assertEqual(self.sync([paid],manager)[self.ids["B"]],"unverified")
        batch[1] = self.payload("B",4,-1.5)
        self.assertEqual(set(self.sync(batch,manager).values()),{"unverified"})
        self.assertEqual(before,self.history())
        batch[1] = paid
        self.assertEqual(set(self.sync(batch,manager).values()),{"updated"})
        self.assertEqual(self.shares(),dict(A=0,B=4,C=1))
        self.assertEqual(before["ledger"],self.history()["ledger"])
        self.assertEqual(before["snapshots"][0][1],self.history()["snapshots"][0][1])

    def test_whole_exit_can_combine_a_split_transfer_and_a_separately_paid_sale(self):
        batch = self.split()
        # A sends 1.25 and 1 to B and C, and sells 0.25 at USD 50.
        batch[1] = self.payload("B",2.5)
        before = self.history()
        for credit in (1,11.5,12.5):
            batch[0] = self.with_stock(self.payload("A",0,10+credit),"KEEP")
            expected = "updated" if credit == 12.5 else "unverified"
            self.assertEqual(set(self.sync(batch).values()),{expected})
            if expected == "unverified":
                self.assertEqual(before,self.history())
        self.assertEqual(self.shares(),dict(A=0,B=2.5,C=3))
        self.assertEqual(before["ledger"],self.history()["ledger"])
        self.assertEqual(before["snapshots"][0][1],self.history()["snapshots"][0][1])

    def test_legacy_pending_markers_still_restrict_changed_recipient(self):
        source, dest = self.move_whole_line()
        before = self.history()
        with self.store.db() as db:
            sid = db.execute("SELECT last_snapshot FROM account_links WHERE external_id='A'").fetchone()[0]
        for marker in (dict(futu_transfer_pending=True),dict(futu_pair="old"),
                       dict(futu_transfer_pending=[hashlib.sha256(sid.encode()).hexdigest()])):
            self.manager.stage("futu",dict(dest,**marker))
            manager = support.ScheduledStore(self.path,seed=False).integrations
            self.assertEqual(self.sync([self.payload("B",4,-2.5)],manager)[self.ids["B"]],"unverified")
            self.assertEqual(before,self.history())
        self.assertEqual(set(self.sync([source,dest]).values()),{"updated"})

    def test_legacy_empty_anchor_requires_confirmed_exit_not_just_new_price(self):
        ident = self.bind(self.payload("A",2.5))
        self.bind(self.payload("B",1.25))
        dest = self.payload("B",3.75)
        anchor = hashlib.sha256(ident.encode()).hexdigest()
        self.manager.stage("futu",dict(dest,futu_transfer_pending=[anchor]))
        self.bind(self.payload("A",2.5,price=51))
        self.assertEqual(self.sync([dest])[self.ids["B"]],"unverified")
        self.bind(self.payload("A",0))
        self.assertEqual(self.sync([dest])[self.ids["B"]],"updated")

    def deal(self, item, quantity, price=40, *, key="fill", when="00:01:00", sell=False, symbol="DEMO"):
        event = "deal:"+key
        item.setdefault("activity",[]).append(dict(event_key=event,date=self.day+" "+when,
                type="SELL" if sell else "BUY",symbol="US."+symbol,quantity=quantity,price=price))
        item.setdefault("futu_routed_deals",[]).append(event)
        return item

    def reopen_futu(self):
        self.server.store = self.store = support.ScheduledStore(self.path,seed=False)
        self.manager = self.store.integrations

    def after_fills(self):
        # Sync receipts and collection share one instant after the final fill.
        checked = self.day + "T00:05:00+08:00"
        for module in (app, c):
            self.enterContext(patch.object(module, "now", return_value=checked))

    def fill_and_exit(self, reverse):
        self.after_fills()
        self.bind(self.payload("A",20,10,40))
        self.bind(self.with_stock(self.payload("B",1,1000,40),"OTHER",.2))
        self.bind(self.payload("C",1,110,40))
        before = self.history()
        self.stamp = self.day+"T00:00:30+08:00"
        pending = [self.payload("A",0),self.with_stock(self.payload("B",21,1000,40),"OTHER",.2)]
        self.assertEqual(self.sync(pending)[self.ids["B"]],"unverified")
        self.reopen_futu()
        self.stamp = self.day+"T00:02:00+08:00"
        bought = self.deal(self.payload("B",21,200,40.5),20)
        batch = [self.payload("A",20,10,40.5),bought,self.payload("C",3.5,10,40)]
        out = self.sync(batch[::-1] if reverse else batch)
        self.assertEqual(out,{self.ids["A"]:"updated",self.ids["B"]:"unverified",self.ids["C"]:"updated"})
        self.assertEqual(self.shares(),dict(A=20,B=1,C=3.5))
        self.assertFalse(self.account("B")["automatic_allowed"])
        def confirm(ready):
            for row in self.api("collection")["accounts"]:
                ok = ready or row["id"] != self.ids["B"]
                self.assertEqual(row["automatic_allowed"],ok)
                self.api("collection",dict(action="account",account_id=row["id"],confirmed=True,
                         signature=row["signature"],method="automatic"),200 if ok else 400)
            self.api("collection",dict(action="flows",confirmed=True,signature=self.api("collection")["flow_signature"]))
            digest = self.api("monthly")["preview_digest"]
            return self.api("monthly/archive",dict(month=self.day[:7],confirmed=True,preview_digest=digest),
                            200 if ready else 400 if digest else 409)
        confirm(False)
        self.assertFalse(self.api("monthly/archives")["items"])
        self.reopen_futu()
        self.assertEqual(self.sync([bought])[self.ids["B"]],"unverified")
        self.stamp = self.day+"T00:03:00+08:00"
        # Supply the omitted line, or independently pay the full sale proceeds.
        corrected = self.deal(self.payload("B",21,210 if reverse else 200,40.5),20)
        if not reverse:
            self.with_stock(corrected,"OTHER",.2)
        self.assertEqual(self.sync([batch[0],corrected,batch[2]])[self.ids["B"]],"updated")
        self.assertEqual(self.shares(),dict(A=20,B=21,C=3.5))
        self.assertEqual(self.history()["ledger"],before["ledger"])
        self.assertEqual([r[1] for r in self.history()["snapshots"]],[self.store.overview()["total"]])

        node = confirm(True)
        saved = self.api("monthly?month="+self.day[:7]+"&archive_id="+node["id"])
        self.assertTrue(saved["confirmation"]["flow_checked"])
        self.assertEqual(saved["end_total"],self.store.overview()["total"])

    def test_paid_buyer_must_still_report_other_security(self):
        self.fill_and_exit(False)

    def test_paid_buyer_reversed_requires_sale_proceeds_for_omitted_security(self):
        self.fill_and_exit(True)

    def test_repricing_a_purchase_cannot_create_proceeds_without_a_peer(self):
        self.bind(self.with_stock(self.payload("B",1,1000,40),"OTHER",.2))
        self.stamp = self.day+"T00:02:00+08:00"
        before = self.history()
        for routed in (True,False):
            item = self.payload("B",21,200,40.5)
            if routed:
                self.deal(self.deal(item,6),14,key="split")
            with self.subTest(routed=routed):
                self.assertEqual(self.sync([item])[self.ids["B"]],"unverified")
                self.assertEqual(before,self.history())
        # The original independent replacement still works.
        self.assertEqual(self.sync([self.deal(self.payload("B",21,210,40.5),20)])[self.ids["B"]],"updated")

    def test_partial_sale_and_net_debit_do_not_authorize_transfer(self):
        self.bind(self.with_stock(self.payload("A",2.5,10,40),"KEEP"))
        self.bind(self.with_stock(self.payload("B",2.5,500,40),"OTHER",2.5))
        before = self.history()
        self.stamp = self.day+"T00:02:00+08:00"
        a = self.with_stock(self.payload("A",0),"KEEP")
        for sale,net in ((False,25),(True,40)):
            b = self.with_stock(self.payload("B",5,500-net,40),"OTHER")
            if sale:
                self.deal(b,1.5,key="sale",symbol="OTHER",sell=True)
            for batch in ([a,b],[b,a]):
                with self.subTest(sale=sale,reverse=batch[0] is b):
                    out = self.sync(batch)
                    self.assertEqual(out[self.ids["A"]],"unverified")
                    self.assertEqual(self.shares()["A"],2.5)
                    self.assertFalse(self.account("A")["automatic_allowed"])
        self.reopen_futu()
        self.assertEqual(self.sync([self.deal(b,2.5),a])[self.ids["A"]],"unverified")
        self.assertEqual(self.shares(),dict(A=2.5,B=5,C=0))
        self.assertEqual(before["ledger"],self.history()["ledger"])

    def roundtrip(self, item, symbol="DEMO", profit=.5):
        self.deal(item, 100, 40+profit, symbol=symbol, key=symbol+"-out", sell=True)
        self.deal(item, 60, symbol=symbol, key=symbol+"-in")
        return self.deal(item, 40, symbol=symbol, key=symbol+"-rest")

    def test_realised_proceeds_are_not_payment_for_another_exit(self):
        old = self.with_stock(self.with_stock(self.payload("B",100,1000,40),"OTHER",2),"THIRD")
        self.bind(old)
        self.stamp = self.day+"T00:02:00+08:00"
        before = self.history()
        # The USD 89 increase is entirely explained by a round trip and one sale.
        item = self.roundtrip(self.with_stock(self.payload("B",100,1089,40),"OTHER"))
        self.deal(item,1,39,symbol="OTHER",sell=True)
        for reverse in (False,True):
            if reverse:
                self.reopen_futu()
                item["activity"].reverse()
            self.assertEqual(self.sync([item])[self.ids["B"]],"unverified")
            self.assertEqual(before,self.history())
            self.assertFalse(self.account("B")["automatic_allowed"])
        self.assertEqual(self.sync([self.with_stock(item,"THIRD")])[self.ids["B"]],"updated")
        self.assertEqual(self.history()["ledger"],before["ledger"])

    def test_intraday_buyback_is_not_an_exit(self):
        self.bind(self.with_stock(self.payload("B",100,1000,40),"OTHER"))
        self.stamp = self.day+"T00:02:00+08:00"
        for paired in (False,True):
            item = self.roundtrip(self.payload("B",100,1050,40))
            if paired:
                self.deal(item,1,50,symbol="OTHER",sell=True,key="sold")
                self.deal(item,1,50,symbol="OTHER")
            self.assertEqual(self.sync([item])[self.ids["B"]],"unverified")
        self.assertEqual(self.sync([self.with_stock(item,"OTHER")])[self.ids["B"]],"updated")

    def test_intraday_top_up_then_full_sale_uses_net_quantity_and_credit(self):
        self.after_fills()
        self.bind(self.with_stock(self.payload("B",100,1000,40),"OTHER"))
        self.stamp = self.day+"T00:02:00+08:00"
        item = self.deal(self.payload("B",100,1038,40),1,40,symbol="OTHER")
        self.deal(item,2,39,symbol="OTHER",sell=True,key="sold")
        self.assertEqual(self.sync([item])[self.ids["B"]],"updated")
        self.assertTrue(self.account("B")["automatic_allowed"])

    def test_roundtrip_loss_cannot_substitute_for_missing_sale_evidence(self):
        self.bind(self.with_stock(self.payload("B",100,1000,40),"OTHER"))
        self.stamp = self.day+"T00:02:00+08:00"
        item = self.roundtrip(self.payload("B",100,1000,40),profit=-.5)
        self.assertEqual(self.sync([item])[self.ids["B"]],"unverified")
        self.deal(item,1,50,symbol="OTHER",sell=True)
        self.assertEqual(self.sync([item])[self.ids["B"]],"updated")

    def test_intraday_gain_may_fund_a_missing_buy_not_a_transfer(self):
        self.bind(self.with_stock(self.payload("A",2.5),"KEEP"))
        self.bind(self.with_stock(self.payload("B",2.5,500,40),"OTHER",100))
        self.bind(self.payload("C",1))
        self.stamp = self.day+"T00:02:00+08:00"
        a = self.with_stock(self.payload("A",0),"KEEP")
        b = self.roundtrip(self.with_stock(self.payload("B",5,460,40.04),"OTHER",100),"OTHER",.6)
        for batch in ([a,b],[b,a]):
            self.reopen_futu()
            result = self.sync([*batch,self.payload("C",2,-40)])
            self.assertEqual(result[self.ids["A"]],"unverified")
            self.assertEqual(result[self.ids["B"]],"unverified")
            self.assertIn(result[self.ids["C"]],("updated","unchanged"))
            self.assertEqual(self.shares(),dict(A=2.5,B=2.5,C=2))
        result = self.sync([a,self.deal(b,2.5)])
        self.assertEqual(result[self.ids["A"]],"unverified")
        self.assertEqual(result[self.ids["B"]],"updated")
        self.assertEqual(self.shares(),dict(A=2.5,B=5,C=2))

    def test_partial_roundtrip_cannot_pay_for_an_unrelated_omission(self):
        self.bind(self.with_stock(self.payload("B",100,1000,40),"OTHER"))
        self.bind(self.payload("C",1))
        self.stamp = self.day+"T00:02:00+08:00"
        for sale,buy,reported in ((100,0,100),(0,100,100),(100,90,100),(1,0,100),(1,0,101),(1,0,99.5)):
            for reverse in (False,True):
                with self.subTest(sale=sale,buy=buy,reported=reported,reverse=reverse):
                    self.reopen_futu()
                    item = self.payload("B",reported,1050,40)
                    if sale:
                        self.deal(item,sale,40.5,key="sale",sell=True)
                    if buy:
                        self.deal(item,buy,40,key="buy")
                    if reverse:
                        item["activity"].reverse()
                    batch = [item,self.payload("C",2,-40)]
                    result = self.sync(batch[::-1] if reverse else batch)
                    self.assertEqual(result[self.ids["B"]],"unverified")
                    self.assertIn(result[self.ids["C"]],("updated","unchanged"))
                    self.assertEqual(self.shares()["B"],100)
                    self.assertFalse(self.account("B")["automatic_allowed"])
        # Complete reporting of a separate sale, with the original round trip.
        item = self.roundtrip(self.payload("B",100,1100,40))
        self.deal(item,1,50,symbol="OTHER",sell=True)
        self.assertEqual(self.sync([item])[self.ids["B"]],"updated")

    def claimed(self, external):
        with self.store.db() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='futu_accepted_deals'").fetchone():
                return set()
            return {r[0] for r in db.execute("SELECT event_key FROM futu_accepted_deals WHERE external_id=?",(external,))}

    def test_conflicting_roundtrip_does_not_free_up_proceeds_for_missing_stock(self):
        self.bind(self.with_stock(self.payload("B",100,1000,40),"OTHER"))
        def report(cash):
            return self.deal(self.deal(self.payload("B",100,cash,40),100,40.5,key="sell",sell=True),
                             100,key="buy")
        # Old store: first preview matches, intervening activity contradicts
        # both numbers, then an accepted page with no executions.
        self.manager.stage("futu",report(1050))
        changed = report(1050)
        for event in changed["activity"]:
            event["price"] += .1
        self.manager.stage("futu",changed)
        self.stamp = self.day+"T00:00:30+08:00"
        self.bind(self.with_stock(self.payload("B",100,1000,40),"OTHER"))
        self.stamp = self.day+"T00:02:00+08:00"
        before = self.history()
        for reverse in (False,True):
            self.reopen_futu()
            item = report(1050)
            if reverse:
                item["activity"].reverse()
            self.assertEqual(self.sync([item])[self.ids["B"]],"unverified")
            self.assertEqual(self.history(),before)
            self.assertFalse(self.claimed("B"))
            self.assertFalse(self.account("B")["automatic_allowed"])
        sold = self.deal(report(1100),1,50,key="actual",symbol="OTHER",sell=True)
        self.assertEqual(self.sync([sold])[self.ids["B"]],"updated")
        self.assertEqual(self.claimed("B"),{"deal:actual"})
        self.stamp = self.day+"T00:03:00+08:00"
        self.assertEqual(self.sync([self.payload("B",100,1100,40)])[self.ids["B"]],"updated")
        self.assertEqual(self.claimed("B"),{"deal:actual"})

    def test_opend_row_routing_preserves_other_fills_and_only_claims_valid_terms(self):
        self.ids["2"] = self.ids.pop("B")
        self.bind(self.native(self.with_stock(self.payload("2",100,1000,40),"OTHER")))
        sale = dict(acc_id=2,code="US.DEMO",deal_id="out",create_time=self.day+" 00:01:00",
                    trd_side="SELL",qty=100,price=40.5)
        buy = dict(sale,deal_id="in",trd_side="BUY",price=40)
        old = dict(buy,deal_id="old",code="US.THIRD",create_time=self.day+" 00:00:00")
        wrong = dict(buy,acc_id=1,deal_id="foreign")
        ctx = SimpleNamespace(get_acc_list=lambda:[dict(acc_id=2,trd_env="REAL",acc_type="CASH")],
            position_list_query=lambda **kw:[dict(code="US.DEMO",currency="USD",qty=100,nominal_price=40,market_val=4000)],
            accinfo_query=lambda **kw:[dict(acc_id=2,currency="USD",hk_cash=0,us_cash=ctx.cash,cn_cash=0,
                                            cash=ctx.cash,total_assets=4000+ctx.cash)],
            history_deal_list_query=lambda **kw:ctx.events,close=lambda:None,cash=1050)
        sdk = SimpleNamespace(Currency=SimpleNamespace(HKD="HKD",USD="USD"),TrdEnv=SimpleNamespace(REAL="REAL"))
        with patch.object(self.manager,"futu_context",return_value=ctx), \
             patch.object(self.manager,"futu",return_value=sdk), \
             patch.object(self.manager,"futu_rows",side_effect=lambda x:x), \
             patch.object(c,"now",return_value=self.day+"T00:02:00+08:00"):
            before = self.history()
            conflict = [sale,buy,dict(sale,price=41),dict(buy,qty=20)]
            for rows in ([sale,buy,sale],[old,old,sale,buy],[sale,old,dict(old,price=2),buy],
                         [wrong,sale,buy,dict(old,deal_id=None)], [wrong], [dict(sale,deal_id=None)],
                         conflict, conflict[::-1]):
                with self.subTest(rows=rows):
                    ctx.events = rows
                    self.assertEqual(self.manager.automatic()["results"][0]["outcome"],"unverified")
                    self.assertEqual(self.history(),before)
                    self.assertFalse(self.claimed("2"))
            actual = dict(sale,deal_id="other",code="US.OTHER",qty=1,price=50)
            ctx.events = [old,old,sale,buy,sale,actual,actual,wrong,dict(old,deal_id=None)]
            ctx.cash = 1100
            self.assertEqual(self.manager.automatic()["results"][0]["outcome"],"updated")
            self.assertEqual(self.claimed("2"),{"deal:out","deal:in","deal:other"})

    def test_conflicting_fills_cannot_detach_a_pending_transfer(self):
        self.bind(self.payload("A",2.5))
        self.bind(self.with_stock(self.payload("B",2.5,500,40),"OTHER"))
        self.stamp = self.day+"T00:02:00+08:00"
        def buyer(cash):
            return self.with_stock(self.payload("B",5,cash,40),"OTHER")
        self.assertEqual(self.sync([self.payload("A",0),buyer(500)])[self.ids["B"]],"unverified")
        self.reopen_futu()
        item = self.deal(self.deal(buyer(400),1,key="dup",symbol="OTHER"),2,key="dup",symbol="OTHER")
        self.assertEqual(self.sync([item])[self.ids["B"]],"unverified")
        self.assertEqual(self.shares()["B"],2.5)
        self.assertFalse(self.claimed("B"))
        self.assertEqual(self.sync([buyer(400)])[self.ids["B"]],"updated")

    def test_unrelated_conflict_keeps_both_transfer_legs_until_exact_purchase(self):
        self.bind(self.with_stock(self.payload("A",2.5,10,40),"KEEP"))
        self.bind(self.with_stock(self.payload("B",2.5,500,40),"OTHER"))
        self.stamp = self.day+"T00:02:00+08:00"
        source = self.with_stock(self.payload("A",0,10),"KEEP")
        buyer = self.with_stock(self.payload("B",5,500,40.04),"OTHER")
        self.deal(buyer,1,key="dup",symbol="OTHER")
        self.deal(buyer,1,41,key="dup",symbol="OTHER")
        before = self.history()
        for batch in ([source,buyer],[buyer,source]):
            self.assertEqual(set(self.sync(batch).values()),{"unverified"})
            self.reopen_futu()
            self.assertEqual(before,self.history())
            self.assertFalse(self.claimed("B"))
        paid = self.with_stock(self.payload("B",5,400,40.04),"OTHER")
        paid.update(activity=buyer["activity"],futu_routed_deals=buyer["futu_routed_deals"])
        self.deal(paid,2.5,key="paid")
        self.deal(paid,2.5,key="paid")
        self.assertEqual(self.sync([paid])[self.ids["B"]],"updated")
        self.assertEqual(self.claimed("B"),{"deal:paid"})
        self.assertEqual(self.shares(),dict(A=2.5,B=5,C=0))

    def disputed_roundtrip(self, item, symbol, exit_stock, variant):
        # Every complete version nets zero shares. Only the small fill
        # has the same direction as the apparent change in the book.
        self.deal(item,100,39.60,key="large",symbol=symbol,sell=not exit_stock)
        self.deal(item,99,40,key="middle",symbol=symbol,sell=exit_stock)
        self.deal(item,1,40,key="small",symbol=symbol,sell=exit_stock)
        a,b,_ = item["activity"]
        if variant == "exact":
            item["activity"].extend([dict(a),dict(b)])
        elif variant != "plain":
            if variant != "middle":
                item["activity"].append(dict(a,price=39.61))
            if variant != "large":
                item["activity"].append(dict(b,price=40.01))
            if variant == "quantity":
                item["activity"][-1]["quantity"] = 98
            if variant == "side":
                item["activity"][-1]["type"] = a["type"]
            if variant == "reverse":
                item["activity"].reverse()
        return item

    def test_price_variants_never_turn_a_flat_trade_into_an_exit(self):
        self.bind(self.with_stock(self.payload("B",100,1000,40),"OTHER"))
        self.stamp = self.day+"T00:02:00+08:00"
        before = self.history()
        for variant in ("plain","exact","large","middle","both","reverse","quantity","side"):
            with self.subTest(variant=variant):
                item = self.disputed_roundtrip(self.payload("B",100,1040,40),"OTHER",True,variant)
                self.assertEqual(self.sync([item])[self.ids["B"]],"unverified")
                self.reopen_futu()
                self.assertEqual(before,self.history())
                self.assertFalse(self.account("B")["automatic_allowed"])
                self.assertFalse(self.claimed("B"))
        # Fully reported units and balances are authoritative even when
        # the execution prices cannot corroborate an exit.
        restored = self.with_stock(self.disputed_roundtrip(self.payload("B",100,1040,40),"OTHER",True,"both"),"OTHER")
        self.assertEqual(self.sync([restored])[self.ids["B"]],"updated")
        self.assertEqual(self.claimed("B"),{"deal:small"})
        self.assertEqual(self.history()["ledger"],before["ledger"])

    def test_price_variants_never_turn_a_flat_trade_into_an_independent_buy(self):
        self.bind(self.payload("A",1,10,40))
        self.bind(self.payload("B",100,1000,40))
        self.stamp = self.day+"T00:00:30+08:00"
        self.assertEqual(set(self.sync([self.payload("A",0),self.payload("B",101,1000,40)]).values()),{"unverified"})
        self.stamp = self.day+"T00:02:00+08:00"
        for variant in ("plain","exact","large","middle","both","reverse","quantity","side"):
            with self.subTest(variant=variant):
                self.reopen_futu()
                item = self.disputed_roundtrip(self.payload("B",101,960,40.10),"DEMO",False,variant)
                self.assertEqual(self.sync([item])[self.ids["B"]],"unverified")
                self.assertEqual(self.shares()["B"],100)
                self.assertFalse(self.claimed("B"))
        with patch.object(self.manager,"fetch_futu",return_value=[item]):
            preview = self.api("connections/fetch",dict(provider="futu"))["snapshots"][0]
        self.assertTrue(preview["blocked"])
        self.api("connections/apply",dict(snapshot_id=preview["id"],account_id=self.ids["B"],confirmed=True),400)
        self.assertFalse(self.claimed("B"))
        paid = self.deal(self.payload("B",101,960,40.10),1,40,key="independent")
        self.assertEqual(self.sync([paid])[self.ids["B"]],"updated")
        self.assertEqual(self.claimed("B"),{"deal:independent"})

    def test_deal_page_preserves_units_but_never_prices_a_surviving_subset(self):
        self.bind(self.with_stock(self.payload("B",100,1000,40),"OTHER"))
        self.stamp = self.day+"T00:02:00+08:00"
        raw = dict(acc_id="B",code="US.OTHER",deal_id="a",create_time=self.day+" 00:01:00",
                   trd_side="BUY",qty=100,price=39.60)
        middle = dict(raw,deal_id="b",trd_side="SELL",qty=99,price=40)
        small = dict(middle,deal_id="c",qty=1)
        key = ("OTHER","USD")
        def page(rows):
            item = dict(self.payload("B",100,1040,40),activity=[],warnings=[])
            c._futu_deal_page(item,rows,"B",lambda row:None)
            with self.store.db() as db:
                link = db.execute("SELECT * FROM account_links WHERE external_id='B'").fetchone()
                return item,c._futu_fills(db,link,item)
        _,exact = page([raw,middle,small,dict(middle),dict(raw)])
        self.assertEqual(exact.quantities[key],0)
        self.assertEqual(exact.settled,{"USD":40})
        self.assertEqual(exact.claims,{"deal:a","deal:b","deal:c"})
        for rows,net in (([dict(raw,price=None),middle,small],0),
                         ([dict(raw,deal_id=None),middle,small],None),
                         ([raw,middle,small,dict(middle,qty=98)],None),
                         ([raw,middle,small,dict(raw,create_time=self.day+" 00:00:00")],None),
                         # The net quantity matches the missing share, but
                         # the contested prices cannot prove its proceeds.
                         ([raw,dict(raw,price=40),dict(middle,qty=100),small],-1)):
            with self.subTest(net=net):
                item,proof = page(rows)
                self.assertEqual(proof.quantities[key],net)
                self.assertNotIn(key,proof.fills)
                self.assertFalse(proof.settled)
                self.assertEqual(self.sync([item])[self.ids["B"]],"unverified")
                self.assertFalse(self.claimed("B"))
        # A different listing's disputed prices do not erase a direct sale.
        third = dict(raw,code="US.THIRD",price=40)
        sale = dict(third,deal_id="b",trd_side="SELL")
        item,proof = page([third,dict(third,price=41),small,sale,dict(sale,price=41)])
        self.assertEqual(proof.fills,{key:(-1,-40)})
        self.assertEqual(self.sync([item])[self.ids["B"]],"updated")
        self.assertEqual(self.claimed("B"),{"deal:c"})

    def test_partial_roundtrip_cannot_resolve_pending_purchase(self):
        self.bind(self.with_stock(self.payload("A",2.5),"KEEP"))
        self.bind(self.with_stock(self.payload("B",2.5,500,40),"OTHER",100))
        self.stamp = self.day+"T00:02:00+08:00"
        a = self.with_stock(self.payload("A",0),"KEEP")
        b = self.with_stock(self.payload("B",5,500,40),"OTHER",100)
        # Initial empty source requires review, even after restarting with a debit.
        self.assertEqual(self.sync([self.payload("A",0),b])[self.ids["B"]],"unverified")
        self.reopen_futu()
        b = self.with_stock(self.payload("B",5,400,40),"OTHER",100)
        self.deal(b,1,40,key="out",sell=True,symbol="OTHER")
        self.assertEqual(self.sync([b])[self.ids["B"]],"unverified")
        self.assertEqual(self.shares()["B"],2.5)
        self.deal(b,1,40,key="back",symbol="OTHER")
        self.assertEqual(self.sync([b,a])[self.ids["B"]],"updated")

    def test_loss_on_net_sale_is_not_proceeds_for_another_exit(self):
        self.bind(self.with_stock(self.with_stock(self.payload("B",1,1000,40),"OTHER"),"KEEP"))
        self.stamp = self.day+"T00:02:00+08:00"
        def sold(cash):
            item = self.with_stock(self.payload("B",0,cash),"KEEP")
            self.deal(item,100,39,key="buy")
            return self.deal(item,101,38,key="sell",sell=True)
        for cash in (938,988):
            self.assertEqual(self.sync([sold(cash)])[self.ids["B"]],"unverified")
        self.assertEqual(self.sync([self.with_stock(sold(938),"OTHER")])[self.ids["B"]],"updated")

    def test_retimed_unpriced_sale_cannot_close_the_remaining_lot(self):
        for key,width in zip("ABC",(6,4,3)):
            with self.subTest(width=width):
                self.stamp = self.day+"T00:00:00+08:00"
                self.bind(self.with_stock(self.payload(key,100,1000,40),"OTHER",2))
                self.stamp = self.day+"T00:02:00+08:00"
                partial = self.with_stock(self.payload(key,100,1040,40),"OTHER")
                gap = [self.day+" 00:01:00","USD","deal:old","OTHER","SELL",1]
                partial["futu_deal_gaps"] = [gap[:width]]
                self.assertEqual(self.sync([partial])[self.ids[key]],"updated")
                self.assertFalse(self.claimed(key))
                if width != 6:
                    self.stamp = self.day+"T00:03:00+08:00"
                    held = self.with_stock(self.payload(key,100,1040,40),"OTHER")
                    self.assertEqual(self.sync([held])[self.ids[key]],"updated")
                self.reopen_futu()
                self.stamp = self.day+"T00:04:00+08:00"
                book = self.history()
                def sale(number):
                    return self.deal(self.payload(key,100,1080,40),1,key=number,sell=True,
                                     symbol="OTHER",when="00:03:30")
                self.assertEqual(self.sync([sale("old")])[self.ids[key]],"unverified")
                self.assertEqual(self.history(),book)
                self.assertFalse(self.claimed(key))
                self.assertFalse(self.account(key)["automatic_allowed"])
                self.assertEqual(self.sync([sale("new")])[self.ids[key]],"updated")
                self.assertEqual(self.claimed(key),{"deal:new"})

    def test_gap_can_restrict_but_not_consume_a_later_complete_fill(self):
        self.bind(self.with_stock(self.payload("B",100,1040,40),"OTHER"))
        self.stamp = self.day+"T00:01:00+08:00"
        def sale(key):
            return self.deal(self.payload("B",100,1080,40),1,key=key,sell=True,
                             symbol="OTHER",when="00:03:00")
        # The first preview matches the eventual report. Only the intervening
        # unpriced record distinguishes the contradictory versions.
        self.manager.stage("futu",sale("units"))
        preview = self.with_stock(self.payload("B",100,1040,40),"OTHER")
        preview["futu_deal_gaps"] = [
            [self.day+" 00:03:00","USD","deal:units","OTHER","SELL",2],
            [self.day+" 00:03:00","USD","deal:side","OTHER","BUY",1],
            [self.day+" 00:03:00","USD","deal:stock","DEMO"],
            [self.day+" 00:03:00","HKD","deal:currency"],
            [self.day+" 00:03:00","USD","deal:complete","OTHER","SELL",1]]
        self.manager.stage("futu",preview)
        self.stamp = self.day+"T00:02:00+08:00"
        self.bind(self.with_stock(self.payload("B",100,1040,40),"OTHER"))
        self.reopen_futu()
        self.stamp = self.day+"T00:04:00+08:00"
        book = self.history()
        for key in ("units","side","stock","currency"):
            with self.subTest(key=key):
                ident = self.manager.stage("futu",sale(key))
                with self.assertRaisesRegex(c.ConnectorError,"富途成交归属存疑"):
                    self.manager.apply(ident,self.ids["B"],automatic=True,auto_apply=True)
                self.assertEqual(self.history(),book)
                self.assertFalse(self.claimed("B"))
        self.assertEqual(self.sync([sale("complete")])[self.ids["B"]],"updated")
        self.assertEqual(self.claimed("B"),{"deal:complete"})

    def test_unpriced_mainline_activity_can_be_completed_only_on_matching_terms(self):
        self.stamp = self.day+"T00:01:00+08:00"
        old = self.with_stock(self.payload("B",100,1040,40),"OTHER")
        self.deal(old,1,None,key="old",when="00:03:00",sell=True,symbol="OTHER")
        old.pop("futu_routed_deals")  # mainline stored only activity
        self.manager.stage("futu",old)
        self.stamp = self.day+"T00:02:00+08:00"
        self.bind(self.with_stock(self.payload("B",100,1040,40),"OTHER"))
        self.reopen_futu()
        self.stamp = self.day+"T00:04:00+08:00"
        for when,expected in (("00:03:30","unverified"),("00:03:00","updated")):
            sale = self.deal(self.payload("B",100,1080,40),1,key="old",when=when,sell=True,symbol="OTHER")
            self.assertEqual(self.sync([sale])[self.ids["B"]],expected)
            self.assertEqual(self.claimed("B"),set() if expected=="unverified" else {"deal:old"})

    def test_retimed_unpriced_purchase_cannot_release_a_held_preview(self):
        self.bind(self.payload("A",2.5,10,40))
        self.bind(self.payload("B",2.5,600,40))
        self.stamp = self.day+"T00:02:00+08:00"
        prior = self.payload("B",5,500,40.04)
        prior["futu_deal_gaps"] = [[self.day+" 00:01:00","USD","deal:buy","DEMO","BUY",2.5]]
        self.bind(prior)
        self.stamp = self.day+"T00:03:00+08:00"
        batch = [self.payload("A",0),self.payload("B",7.5,500,40.04)]
        self.assertEqual(set(self.sync(batch).values()),{"unverified"})
        self.stamp = self.day+"T00:04:00+08:00"
        def paid(key):
            return self.deal(self.payload("B",7.5,400,40.04),2.5,key=key,when="00:03:30")
        ident = self.manager.stage("futu",paid("buy"))
        book = self.history()
        self.reopen_futu()
        self.api("connections/apply",dict(snapshot_id=ident,account_id=self.ids["B"],confirmed=True),400)
        self.assertEqual(self.history(),book)
        self.assertFalse(self.claimed("B"))
        self.assertEqual(self.sync([paid("new")])[self.ids["B"]],"updated")
        self.assertEqual(self.claimed("B"),{"deal:new"})

    def test_first_seen_preview_does_not_hide_intervening_legacy_deal(self):
        self.bind(self.payload("A",2.5,10,40))
        self.bind(self.payload("B",2.5,600,40))
        def purchase(size,cash,key="fill",when="00:05:00"):
            return self.deal(self.payload("B",size,cash,40.04),2.5,key=key,when=when)
        with patch.object(c,"_futu_accept_deals"):
            self.stamp = self.day+"T00:01:00+08:00"
            self.manager.stage("futu",purchase(5,500))
            self.stamp = self.day+"T00:02:00+08:00"
            self.bind(purchase(5,500,when="00:01:30"))
            self.stamp = self.day+"T00:03:00+08:00"
            self.bind(self.payload("B",5,500,40.04))
        self.stamp = self.day+"T00:04:00+08:00"
        self.assertEqual(self.sync([self.payload("A",0),self.payload("B",7.5,500,40.04)])[self.ids["B"]],"unverified")
        self.reopen_futu()
        self.stamp = self.day+"T00:06:00+08:00"
        self.assertEqual(self.sync([purchase(7.5,400)])[self.ids["B"]],"unverified")
        self.assertEqual(self.shares()["B"],5)
        self.assertEqual(self.sync([purchase(7.5,400,key="new")])[self.ids["B"]],"updated")

    def test_pre_upgrade_history_gap_cannot_retime_an_old_deal(self):
        self.bind(self.payload("A",2.5,10,40))
        self.bind(self.payload("B",2.5,600,40))
        self.stamp = self.day+"T00:02:00+08:00"
        # Old stores had snapshots and first-seen activity, but no claim table.
        with patch.object(c,"_futu_accept_deals"):
            self.bind(self.deal(self.payload("B",5,500,40.04),2.5))
            self.stamp = self.day+"T00:03:00+08:00"
            self.bind(self.payload("B",5,500,40.04))
        self.stamp = self.day+"T00:04:00+08:00"
        self.assertEqual(set(self.sync([self.payload("A",0),self.payload("B",7.5,500,40.04)]).values()),{"unverified"})
        self.reopen_futu()
        self.stamp = self.day+"T00:06:00+08:00"
        a = self.payload("A",2.5,10,40)
        def item(key):
            return self.deal(self.payload("B",7.5,400,40.04),2.5,key=key,when="00:05:00")
        self.assertEqual(self.sync([a,item("fill")])[self.ids["B"]],"unverified")
        self.assertEqual(self.shares()["B"],5)
        self.reopen_futu()
        self.assertEqual(self.sync([item("fill")])[self.ids["B"]],"unverified")
        self.assertEqual(self.sync([item("new"),a])[self.ids["B"]],"updated")
        self.assertEqual(self.shares()["B"],7.5)

    def test_legacy_conflicting_terms_are_not_new_payment_evidence(self):
        # A future-dated leg on an old page did not prove payment and was
        # never claimed. Its number cannot now identify a different trade.
        with patch.object(c,"_futu_accept_deals"):
            self.bind(self.deal(self.payload("B",2.5,500),2,when="00:03:00"))
            self.stamp = self.day+"T00:01:00+08:00"
            self.bind(self.payload("B",2.5,500))
        self.bind(self.payload("A",2.5))
        self.stamp = self.day+"T00:02:00+08:00"
        self.sync([self.payload("A",0),self.payload("B",5,500)])
        self.reopen_futu()
        self.stamp = self.day+"T00:04:00+08:00"
        for key,expected in (("fill","unverified"),("independent","updated")):
            b = self.deal(self.payload("B",5,400,40.04),2.5,key=key,when="00:03:00")
            self.assertEqual(self.sync([b])[self.ids["B"]],expected)

    def test_deal_cannot_be_reused_after_a_history_gap(self):
        self.bind(self.payload("A",2.5,10,40))
        self.bind(self.payload("B",2.5,600,40))
        self.stamp = self.day+"T00:02:00+08:00"
        paid = self.deal(self.payload("B",5,500,40.04),2.5)
        self.assertEqual(self.sync([paid])[self.ids["B"]],"updated")
        self.stamp = self.day+"T00:03:00+08:00"
        self.assertEqual(self.sync([self.payload("B",5,500,40.04)])[self.ids["B"]],"updated")
        self.stamp = self.day+"T00:04:00+08:00"
        self.assertEqual(set(self.sync([self.payload("A",0),self.payload("B",7.5,500,40.04)]).values()),{"unverified"})
        before = self.history()
        self.reopen_futu()
        self.stamp = self.day+"T00:06:00+08:00"
        def item(key):
            return self.deal(self.payload("B",7.5,400,40.04),2.5,key=key,when="00:05:00")
        self.assertEqual(self.sync([item("fill")])[self.ids["B"]],"unverified")
        self.assertEqual(before,self.history())
        self.assertEqual(self.sync([item("new")])[self.ids["B"]],"updated")
        self.assertEqual(self.shares()["B"],7.5)

    def test_staged_rolled_back_and_other_accounts_deals_are_not_consumed(self):
        self.bind(self.payload("A",2.5,10,40))
        for key in "BC":
            self.bind(self.payload(key,2.5,600,40))
        self.stamp = self.day+"T00:02:00+08:00"
        def item(key):
            return self.deal(self.payload(key,5,500,40.04),2.5)
        self.assertEqual(self.sync([item("C")])[self.ids["C"]],"updated")
        self.manager.stage("futu",item("B"))
        self.sync([self.payload("A",0),self.payload("B",5,600,40.04)])
        self.stamp = self.day+"T00:03:00+08:00"
        original = self.manager.apply
        def interrupt(*a,**kw):
            original(*a,**kw)
            raise RuntimeError("synthetic rollback")
        with patch.object(self.manager,"apply",side_effect=interrupt):
            self.assertEqual(self.sync([item("B")])[self.ids["B"]],"unverified")
        self.reopen_futu()
        self.assertEqual(self.sync([item("B")])[self.ids["B"]],"updated")

    def legacy_owners(self, reverse, same_time):
        with patch.object(c,"now",return_value=self.stamp):
            for key,qty in zip("ABC",(2.5,1.25,2.5)):
                self.bind(self.payload(key,qty))
        self.stamp = self.day+"T00:02:02+08:00"
        reads = [self.payload("A",0),dict(self.payload("B",3.75),futu_transfer_pending=True),
                 self.payload("C",0,135)]
        if not same_time:
            reads[0]["as_of"] = self.day+"T00:02:00+08:00"
        with patch.object(c,"now",return_value=self.stamp):
            for row in (reads[::-1] if reverse else reads):
                self.manager.stage("futu",row)
        self.reopen_futu()
        def confirm(key,cash):
            self.stamp = self.day+("T00:03:00" if key=="C" else "T00:05:00")+"+08:00"
            self.bind(self.payload(key,0,cash))
            self.reopen_futu()
        confirm("C",135)
        self.stamp = self.day+"T00:04:00+08:00"
        self.assertEqual(self.sync([self.payload("B",3.75)])[self.ids["B"]],"unverified")
        self.assertEqual(self.shares(),dict(A=2.5,B=1.25,C=0))
        confirm("A",10)
        self.stamp = self.day+"T00:06:00+08:00"
        self.assertEqual(self.sync([self.payload("B",3.75)])[self.ids["B"]],"updated")
        self.assertEqual(self.shares(),dict(A=0,B=3.75,C=0))

    def test_legacy_empty_source_uses_group_cash_evidence_across_seconds(self):
        self.legacy_owners(False,False)

    def test_legacy_empty_source_reversed_order(self):
        self.legacy_owners(True,False)

    def test_legacy_same_second_paid_third_account_is_not_a_peer(self):
        self.legacy_owners(True,True)

    def test_legacy_ambiguous_sources_need_both_exits_not_a_preview(self):
        with patch.object(c,"now",return_value=self.stamp):
            for key,qty in zip("ABC",(2.5,1.25,2.5)):
                self.bind(self.payload(key,qty))
        self.stamp = self.day+"T00:01:00+08:00"
        with patch.object(c,"now",return_value=self.stamp):
            self.manager.stage("futu",self.payload("A",0))
        self.stamp = self.day+"T00:02:02+08:00"
        with patch.object(c,"now",return_value=self.stamp):
            self.manager.stage("futu",dict(self.payload("A",0),as_of=self.day+"T00:02:00+08:00"))
            self.manager.stage("futu",dict(self.payload("B",3.75),futu_transfer_pending=True))
            self.manager.stage("futu",self.payload("C",0))
        for i,key in enumerate("CA"):
            self.stamp = self.day+f"T00:0{3+i}:00+08:00"
            self.bind(self.payload(key,0))
            self.reopen_futu()
            result = self.sync([self.payload("B",3.75)])[self.ids["B"]]
            self.assertEqual(result,"unverified" if key == "C" else "updated")

    def test_upgrade_honors_an_applied_reverse_pair(self):
        self.bind(self.payload("A",2.5))
        self.bind(self.payload("B",1.25))
        # Model the pre-cursor writer. Keep both signed pairs and links.
        with patch.object(c,"_futu_outstanding",return_value={}):
            for i,(a,b) in enumerate(((.5,3.25),(2.5,1.25)),1):
                self.stamp = self.day+f"T00:0{i}:00+08:00"
                self.assertEqual(set(self.sync([self.payload("A",a),self.payload("B",b)]).values()),{"updated"})
        self.reopen_futu()
        self.stamp = self.day+"T00:03:00+08:00"
        self.assertEqual(self.sync([self.payload("B",3.25)])[self.ids["B"]],"updated")

    def test_partial_execution_can_only_cover_the_unpaired_quantity(self):
        source,_ = self.move_whole_line()
        self.stamp = self.day+"T00:02:00+08:00"
        for size in (.5,.25):
            buyer = self.deal(self.payload("B",4,0),size)
            self.assertEqual(set(self.sync([buyer,source]).values()),{"unverified" if size==.5 else "updated"})
        self.assertEqual(self.shares(),dict(A=0,B=4,C=0))

    def test_a_different_debit_cannot_reuse_a_discounted_execution(self):
        self.bind(self.with_stock(self.payload("A",2.5),"KEEP"))
        self.bind(self.payload("B",1,500))
        self.stamp = self.day+"T00:02:00+08:00"
        source = self.with_stock(self.payload("A",0),"KEEP")
        buyer = self.deal(self.payload("B",3.5,390),2.5)
        self.assertEqual(set(self.sync([buyer,source]).values()),{"unverified"})
        self.assertEqual(self.shares(),dict(A=2.5,B=1,C=0))

    def test_unmatched_extra_units_with_only_a_fee_are_not_a_paid_residual(self):
        source, _ = self.move_whole_line()
        self.bind(self.payload("B",1.25,60))
        before = self.history()
        for cash in (59.95,59.96,59.94):
            result = self.sync([source,self.payload("B",4,cash)])
            self.assertEqual(set(result.values()),{"unverified"})
            self.assertEqual(before,self.history())

    def test_pending_groups_on_same_listing_remain_independent_across_restart(self):
        with self.store.db() as db:
            self.ids["D"] = self.store.account(db,"D","USD")
        for key,q in zip("ABCD",(5,1,8,3)):
            self.bind(self.payload(key,q))
        ab = [self.payload("A",3),self.payload("B",3)]
        cd = [self.payload("C",6),self.payload("D",5)]
        for pair in (ab,cd):
            with patch.object(self.manager,"fetch_futu",return_value=deepcopy(pair)):
                self.assertTrue(all(p["blocked"] for p in self.manager.fetch("futu")["snapshots"]))
        manager = support.ScheduledStore(self.path,seed=False).integrations
        self.assertEqual(self.sync(cd,manager)[self.ids["C"]],"updated")
        self.assertEqual(self.sync(ab[1:],manager)[self.ids["B"]],"unverified")
        self.assertEqual(self.shares(),dict(A=5,B=1,C=6,D=5))
        self.assertEqual(self.sync(ab,manager)[self.ids["B"]],"updated")
        self.assertEqual(self.shares(),dict(A=3,B=3,C=6,D=5))

    def test_upgraded_unmarked_receiver_preview_is_rechecked_before_write(self):
        self.bind(self.payload("A",2.5))
        self.bind(self.payload("B",1.25))
        self.sync([self.payload("A",0),self.payload("B",3.75)])
        # A pre-upgrade preview created after the original hold was shadowed.
        self.stamp = self.day+"T00:01:00+08:00"
        old = self.manager.stage("futu",self.payload("B",3.75))
        before = self.history()
        self.server.store = support.ScheduledStore(self.path,seed=False)
        self.api("connections/apply",dict(snapshot_id=old,account_id=self.ids["B"],confirmed=True),400)
        self.assertEqual(before,self.history())

    def test_settled_transfer_does_not_reappear_after_return_to_original_units(self):
        self.bind(self.payload("A",4))
        self.bind(self.payload("B",1))
        for minute,values in ((1,(2,3)),(2,(4,1))):
            self.stamp = self.day+f"T00:0{minute}:00+08:00"
            result = self.sync([self.payload(k,q) for k,q in zip("AB",values)])
            self.assertEqual(set(result.values()),{"updated"})
        self.stamp = self.day+"T00:03:00+08:00"
        manager = support.ScheduledStore(self.path,seed=False).integrations
        self.assertEqual(self.sync([self.payload("B",3)],manager)[self.ids["B"]],"updated")

    def test_raw_futu_deal_requires_matching_account_and_currency_before_it_can_detach_a_buy(self):
        self.ids["1"], self.ids["2"] = self.ids.pop("A"), self.ids.pop("B")
        self.bind(self.native(self.with_stock(self.payload("1",2.5,price=40),"OTHER")))
        self.bind(self.native(self.payload("2",2.5,500,40)))
        # Test numeric external IDs with the actual OpenD response parser.
        class Context:
            def get_acc_list(self):
                return [dict(acc_id=k,trd_env="REAL",acc_type="CASH") for k in (1,2)]
            def position_list_query(self,acc_id,**kw):
                return [dict(code="US.OTHER",currency="USD",qty=1,nominal_price=50,market_val=50)] if acc_id==1 else [
                    dict(code="US.DEMO",currency="USD",qty=5,nominal_price=40.04,market_val=200.20)]
            def accinfo_query(self,acc_id,**kw):
                usd = 10 if acc_id==1 else 400
                return [dict(acc_id=acc_id,currency="USD",hk_cash=0,us_cash=usd,cn_cash=0,cash=usd,
                             total_assets=60 if acc_id==1 else 600.20)]
            def history_deal_list_query(self,acc_id,**kw):
                return [self.deal] if acc_id==2 else []
            def close(self):
                pass
        ctx = Context()
        sdk = SimpleNamespace(Currency=SimpleNamespace(HKD="HKD",USD="USD"),TrdEnv=SimpleNamespace(REAL="REAL"))
        event = dict(acc_id=2,deal_id="fixture",code="US.DEMO",create_time=self.day+" 00:01:00",trd_side="BUY",qty=2.5,price=40)
        with patch.object(self.manager,"futu_context",return_value=ctx), \
             patch.object(self.manager,"futu",return_value=sdk), \
             patch.object(self.manager,"futu_rows",side_effect=lambda x:x), \
             patch.object(c,"now",return_value=self.day+"T00:02:00+08:00"):
            for deal in (dict(event,acc_id=1),dict(event,currency="HKD"),dict(event,acc_id=None),event):
                ctx.deal = deal
                outcomes = {r["account_id"]:r["outcome"] for r in self.manager.automatic()["results"]}
                self.assertEqual(outcomes[self.ids["1"]],"unverified")
                self.assertEqual(outcomes[self.ids["2"]],"updated" if deal==event else "unverified")
        self.assertEqual(self.shares(),{"1":2.5,"2":5,"C":0})

    def test_independent_opend_fill_cannot_cover_an_unpaid_missing_line(self):
        self.after_fills()
        self.bind(self.with_stock(self.payload("A",2.5,price=40),"OTHER"))
        self.bind(self.payload("B",2.5,500,40))
        source = self.with_stock(self.payload("A",0),"OTHER")
        self.stamp = self.day+"T00:02:00+08:00"
        buyer = self.payload("B",5,400,40.04)
        before = self.history()
        # Without a reliable fill the large debit admits two explanations.
        self.assertEqual(set(self.sync([buyer,source]).values()),{"unverified"})
        self.assertEqual(before,self.history())
        with patch.object(self.manager,"fetch_futu",return_value=[source,buyer]):
            previews = self.api("connections/fetch",dict(provider="futu"))["snapshots"]
        for p in previews:
            self.assertTrue(p["blocked"])
            self.api("connections/apply",dict(snapshot_id=p["id"],account_id=p["account_id"],confirmed=True),400)
        deal = dict(event_key="deal:buy",symbol="US.DEMO",type="BUY",quantity=2.5,price=40,
                    date=self.day+" 00:01:00")
        for event in (dict(deal,type="SELL"),dict(deal,date=self.day+" 00:00:00"),
                      dict(deal,date=self.day+" 00:03:00"),dict(deal,symbol="US.OTHER")):
            item = dict(buyer,activity=[event],futu_routed_deals=["deal:buy"])
            self.assertEqual(set(self.sync([item,source]).values()),{"unverified"})
            self.assertEqual(before,self.history())
        paid = dict(buyer,activity=[deal],futu_routed_deals=["deal:buy"])
        self.assertEqual(self.sync([paid,source]),{self.ids["A"]:"unverified",self.ids["B"]:"updated"})
        self.assertEqual(self.shares(),dict(A=2.5,B=5,C=0))
        self.assertFalse(self.account("A")["automatic_allowed"])
        self.assertTrue(self.account("B")["automatic_allowed"])
        self.assertEqual(before["ledger"],self.history()["ledger"])
        self.assertEqual(len(self.history()["snapshots"]),1)
        self.assertEqual(self.history()["snapshots"][0][1],self.store.overview()["total"])
        # Repeating the same rolling history is not a new trade.
        self.stamp = self.day+"T00:04:00+08:00"
        item = dict(self.payload("B",7.5,300,40.04),activity=[deal],futu_routed_deals=["deal:buy"])
        self.assertEqual(set(self.sync([source,item]).values()),{"unverified"})
        self.assertEqual(self.shares(),dict(A=2.5,B=5,C=0))

    def test_native_payment_at_inclusive_boundary_protects_missing_security(self):
        source, _ = self.move_whole_line()
        self.bind(self.payload("B",1.25,500,40))
        self.stamp = self.day+"T00:01:00+08:00"
        for pay,price in ((99.95,40),(100,40.02)):
            with self.subTest(pay=pay):
                current = self.shares()["B"]
                buyer = self.payload("B",current+2.5,round(500-pay,2),price)
                result = self.sync([source,buyer])
                self.assertEqual(result,{self.ids["A"]:"unverified",self.ids["B"]:"updated"})
                self.assertEqual(self.shares()["A"],2.5)
                self.stamp = self.day+"T00:02:00+08:00"
                self.bind(self.payload("B",current+2.5,500,price))

    def test_exact_five_cent_debit_never_releases_fractional_hold_on_restart(self):
        for key,cash in (("B",30),("C",60)):
            self.bind(self.payload(key,.005,cash,40))
        self.bind(self.payload("A",.005,price=40))
        old = self.history()
        initial = [self.payload("A",0),self.payload("B",.0075,30,40),self.payload("C",.0075,60,40)]
        self.assertEqual(set(self.sync(initial).values()),{"unverified"})
        for paid in (.049,.05):
            manager = support.ScheduledStore(self.path,seed=False).integrations
            for key,cash in (("B",30),("C",60)):
                item = self.payload(key,.0075,round(cash-paid,3),40)
                self.assertEqual(self.sync([item],manager)[self.ids[key]],"unverified")
                self.assertEqual(old,self.history())
        for key,cash in (("B",30),("C",60)):
            buyer = self.payload(key,.0075,round(cash-.10,2),40)
            self.assertEqual(self.sync([buyer])[self.ids[key]],"updated")
        self.assertEqual(old["ledger"],self.history()["ledger"])

    def test_residual_buy_uses_exact_inclusive_native_boundary(self):
        # Both sides of the inclusive bound must survive the quantity ratio.
        self.bind(self.with_stock(self.payload("A",2.5,price=40),"KEEP"))
        self.bind(self.payload("B",1.25,30,40))
        source = self.with_stock(self.payload("A",0),"KEEP")
        for payment in (9.94,10.06,9.95):
            buyer = self.payload("B",4,round(30-payment,2),40)
            expected = "updated" if payment==9.95 else "unverified"
            self.assertEqual(set(self.sync([buyer,source]).values()),{expected})
        self.assertEqual(self.shares(),dict(A=0,B=4,C=0))
        self.stamp = self.day+"T00:01:00+08:00"
        self.bind(self.with_stock(self.payload("A",2.5,price=40),"KEEP"))
        self.bind(self.payload("B",1.25,60,40))
        self.stamp = self.day+"T00:02:00+08:00"
        source = self.with_stock(self.payload("A",0),"KEEP")
        self.assertEqual(set(self.sync([source,self.payload("B",4,49.95,40)]).values()),{"updated"})
        self.assertEqual(self.shares(),dict(A=0,B=4,C=0))

    def test_both_price_only_reads_preserve_pending_exit_and_confirmed_recovery(self):
        self.bind(self.payload("A",2.5))
        self.bind(self.payload("B",1.25))
        empty, dest = self.payload("A",0), self.payload("B",3.75)
        before = self.history()
        self.assertEqual(set(self.sync([empty,dest]).values()),{"unverified"})
        for key, qty in (("B",1.25),("A",2.5)):
            self.assertEqual(self.sync([self.payload(key,qty,price=51)])[self.ids[key]],"updated")
            with self.store.db() as db:
                self.assertTrue(self.manager._account_updates(db)[self.ids[key]]["valuation_only"])
        self.server.store = store = support.ScheduledStore(self.path,seed=False)
        manager = store.integrations
        held = self.history()
        self.assertEqual(self.sync([dest],manager),{self.ids["A"]:"missing",self.ids["B"]:"unverified"})
        self.assertEqual(held,self.history())
        self.assertFalse(self.account("B")["automatic_allowed"])
        with patch.object(manager,"fetch_futu",return_value=[dest,empty]):
            b,a = self.api("connections/fetch",dict(provider="futu"))["snapshots"]
        self.assertTrue(b["blocked"])
        # An identical timestamp deduplicates to the old, superseded preview.
        self.api("connections/apply",dict(snapshot_id=a["id"],account_id=self.ids["A"],confirmed=True),400)
        self.stamp = self.day+"T00:01:00+08:00"
        with patch.object(manager,"fetch_futu",return_value=[self.payload("A",0),self.payload("B",3.75)]):
            a,b = self.api("connections/fetch",dict(provider="futu"))["snapshots"]
        self.api("connections/apply",dict(snapshot_id=a["id"],account_id=self.ids["A"],confirmed=True,auto_apply=True))
        self.api("connections/apply",dict(snapshot_id=b["id"],account_id=self.ids["B"],confirmed=True),400)
        self.assertEqual(self.sync([dest],manager)[self.ids["B"]],"updated")
        self.assertEqual(self.shares(),dict(A=0,B=3.75,C=0))
        self.assertEqual(before["ledger"],self.history()["ledger"])

    def test_legacy_price_read_and_paid_extra_shares_do_not_consume_the_unpaid_lot(self):
        source, dest = self.move_whole_line()
        self.manager.stage("futu",dict(dest,futu_transfer_pending=True))
        for qty,cash in ((1.25,10),(1.5,-2.5)):
            row = self.payload("B",qty,cash,price=51 if qty==1.25 else 50)
            self.assertEqual(self.sync([row])[self.ids["B"]],"updated")
        before = self.history()
        manager = support.ScheduledStore(self.path,seed=False).integrations
        increased = self.payload("B",4,-2.5)
        self.assertEqual(self.sync([increased],manager)[self.ids["B"]],"unverified")
        self.assertEqual(before,self.history())
        self.assertEqual(set(self.sync([increased,source],manager).values()),{"updated"})
        self.assertEqual(self.shares(),dict(A=0,B=4,C=0))

    def test_old_anchor_not_obscured_by_receiver_repricing_before_scheduled_retry(self):
        anchor = self.bind(self.payload("A",2.5))
        self.bind(self.payload("B",1.25))
        marker = [hashlib.sha256(anchor.encode()).hexdigest()]
        self.manager.stage("futu",dict(self.payload("B",3.75),futu_transfer_pending=marker))
        start = c.datetime.fromisoformat(self.stamp)
        def scheduled(hour, batch):
            self.server.store = s = support.ScheduledStore(self.path,seed=False)
            with patch.object(s.integrations,"fetch_futu",return_value=batch), \
                 patch.object(s.integrations,"prime_stock_quotes"),patch.object(s.tools,"refresh_market",return_value=[]), \
                 patch.object(app.market_radar,"refresh",return_value=[]), \
                 patch.object(app,"fetch_fx_rates",return_value=(self.day,{"USD":7,"HKD":.9},"fixture")):
                self.assertTrue(app.daily_update(s,start.replace(hour=hour,minute=5)))
            return self.api("state")["settings"]["daily_update_status"]["account_checks"]
        price = self.payload("B",1.25,price=51)
        first = scheduled(9,[price])
        self.assertEqual({r["outcome"] for r in first},{"missing","updated"})
        retry = scheduled(10,[price])
        self.assertEqual(retry[:-1],first)
        self.assertEqual(retry[-1]["account_id"],self.ids["A"])
        old = self.history()
        late = scheduled(18,[self.payload("B",4,-2.5)])
        self.assertEqual({r["outcome"] for r in late},{"missing","unverified"})
        self.assertTrue(all(not r["ok"] for r in late))
        self.assertEqual(self.shares(),dict(A=2.5,B=1.25,C=0))
        self.assertEqual(old["ledger"],self.history()["ledger"])
        self.assertEqual(old["snapshots"][0][1],self.history()["snapshots"][0][1])
        self.assertEqual(len(self.history()["snapshots"]),1)
        digest = self.api("monthly")["preview_digest"]
        self.api("monthly/archive",dict(month=self.day[:7],confirmed=True,preview_digest=digest),400 if digest else 409)
        self.assertFalse(self.api("monthly/archives")["items"])

    def test_other_pending_preview_cannot_mask_either_security(self):
        source, dest = self.move_whole_line()
        other = [self.with_stock(self.payload("B",1.25),"KEEP"), self.payload("A",2.5)]
        other[0]["positions"][0]["price"] = 40
        other[0]["reported_total"] -= 10
        before = self.history()
        for batch in ([source,dest],other):
            with patch.object(self.manager,"fetch_futu",return_value=batch):
                snapshots = self.api("connections/fetch",dict(provider="futu"))["snapshots"]
            self.assertTrue(all(p["blocked"] for p in snapshots))
        self.assertEqual(before,self.history())
        for item in [dest,other[0],source,other[1],self.payload("B",4,-2.5)]:
            manager = support.ScheduledStore(self.path,seed=False).integrations
            self.assertEqual(self.sync([item],manager)[self.ids[item["external_id"]]],"unverified")
            self.assertEqual(before,self.history())
        # Settling DEMO cannot free KEEP.
        self.assertEqual(set(self.sync([dest,source]).values()),{"updated"})
        old = self.history()
        moved = self.with_stock(self.payload("B",3.75),"KEEP")
        moved["positions"][0]["price"] = 40
        moved["reported_total"] -= 10
        self.assertEqual(self.sync([moved])[self.ids["B"]],"unverified")
        self.assertEqual(old,self.history())
        self.assertEqual(self.sync([self.payload("B",4,-2.5)])[self.ids["B"]],"updated")
        self.assertEqual(before["ledger"],self.history()["ledger"])

    def test_partial_seller_is_still_bound_after_both_prices_advance(self):
        self.bind(self.payload("A",5))
        self.bind(self.payload("B",1.25))
        batch = [self.payload("B",3.75),self.payload("A",2.5)]
        with patch.object(self.manager,"fetch_futu",return_value=deepcopy(batch)):
            self.assertTrue(all(p["blocked"] for p in self.manager.fetch("futu")["snapshots"]))
        for key,qty in (("A",5),("B",1.25)):
            self.assertEqual(self.sync([self.payload(key,qty,price=51)])[self.ids[key]],"updated")
        old = self.history()
        manager = support.ScheduledStore(self.path,seed=False).integrations
        self.assertEqual(self.sync(batch[1:],manager)[self.ids["A"]],"unverified")
        self.assertEqual(old,self.history())
        original = manager.apply
        def interrupt(*args,**kw):
            original(*args,**kw)
            raise RuntimeError("interrupted")
        with patch.object(manager,"apply",side_effect=interrupt):
            self.assertEqual(set(self.sync(batch,manager).values()),{"unverified"})
        self.assertEqual(old,self.history())
        reopened = support.ScheduledStore(self.path,seed=False).integrations
        self.assertEqual(self.sync(batch[:1],reopened)[self.ids["B"]],"unverified")
        self.assertEqual(set(self.sync(batch,reopened).values()),{"updated"})
        self.assertEqual(self.shares(),dict(A=2.5,B=3.75,C=0))
        self.assertEqual(old["ledger"],self.history()["ledger"])

    def test_transfers_sharing_an_account_rollback_together_across_symbols(self):
        self.bind(self.with_stock(self.payload("A",2.5),"KEEP"))
        self.bind(self.with_stock(self.payload("B",1.25),"OTHER"))
        self.bind(self.payload("C",1))
        batch = [self.with_stock(self.payload("A",0),"KEEP"),self.payload("B",3.75),
                 self.with_stock(self.payload("C",1),"OTHER")]
        before = self.history()
        original = self.manager.apply
        writes = []
        def fail_last(*args,**kwargs):
            result = original(*args,**kwargs)
            writes.append(args[1])
            if len(writes) == 3:
                raise RuntimeError("interrupted")
            return result
        with patch.object(self.manager,"apply",side_effect=fail_last):
            self.assertEqual(set(self.sync(batch).values()),{"unverified"})
        self.assertEqual(set(writes),set(self.ids.values()))
        self.assertEqual(before,self.history())
        self.assertEqual(set(self.sync(batch[::-1]).values()),{"updated"})
        self.assertEqual(before["ledger"],self.history()["ledger"])
        other = [p for p in self.store.overview()["positions"] if p["symbol"] == "OTHER"]
        self.assertEqual([(p["account_id"],p["quantity"]) for p in other],[(self.ids["C"],1)])

    def test_split_group_rechecks_all_links_under_the_write_lock(self):
        batch = self.split()
        original = self.manager.fetch
        other = support.ScheduledStore(self.path,seed=False).integrations
        def pause_last(*args,**kwargs):
            result = original(*args,**kwargs)
            with self.store.db() as db:
                anchor = db.execute("SELECT last_snapshot FROM account_links WHERE external_id='C'").fetchone()[0]
            other.apply(anchor,self.ids["C"],confirmed=True,auto_apply=False)
            return result
        before = self.history()
        with patch.object(self.manager,"fetch",side_effect=pause_last):
            self.assertEqual(self.sync(batch),{self.ids["A"]:"unverified",self.ids["B"]:"unverified",
                                               self.ids["C"]:"superseded"})
        self.assertEqual(before["positions"],self.history()["positions"])
        self.assertEqual(before["snapshots"],self.history()["snapshots"])
        self.assertEqual(before["ledger"],self.history()["ledger"])

    def test_split_with_unverified_cash_cannot_authorize_the_other_legs(self):
        batch = self.split()
        before = self.history()
        broken = deepcopy(batch)
        broken[0]["positions"].pop()  # the retained security is present, cash is missing
        self.assertEqual(set(self.sync(broken).values()),{"unverified"})
        self.assertEqual(before,self.history())
        self.assertEqual(set(self.sync(batch[::-1]).values()),{"updated"})

    def test_transfer_in_cannot_pay_for_an_unrelated_exit(self):
        self.bind(self.with_stock(self.payload("A",2.5),"KEEP"))
        self.bind(self.with_stock(self.payload("B",1.25),"OTHER"))
        self.bind(self.payload("C",1))
        source = self.with_stock(self.payload("A",0),"KEEP")
        before = self.history()
        for cash in (10,11,59):
            dest = self.payload("B",3.75,cash)
            for order in ([source,dest],[dest,source]):
                self.assertEqual(self.sync(order),{self.ids["A"]:"unverified",
                                 self.ids["B"]:"unverified",self.ids["C"]:"missing"})
                self.assertEqual(before,self.history())
        self.assertEqual(self.sync([self.payload("B",3.75,60),source]),
                         {self.ids["A"]:"updated",self.ids["B"]:"updated",self.ids["C"]:"missing"})
        self.assertEqual(self.shares(),dict(A=0,B=3.75,C=1))
        self.assertEqual(before["ledger"],self.history()["ledger"])
        self.assertEqual(before["snapshots"][0][1],self.history()["snapshots"][0][1])

    def test_transfer_in_with_actual_independent_replacement(self):
        self.bind(self.with_stock(self.payload("A",2.5),"KEEP"))
        self.bind(self.with_stock(self.payload("B",1.25),"OTHER"))
        before = self.history()
        batch = [self.with_stock(self.payload("B",3.75),"REPLACED"),
                 self.with_stock(self.payload("A",0),"KEEP")]
        self.assertEqual(set(self.sync(batch).values()),{"updated"})
        self.assertEqual(before["snapshots"][0][1],self.history()["snapshots"][0][1])

    def native(self, item, *, aggregate=True):
        """Synthetic OpenD USD view. Totals are independent of optional row marks."""
        cash = c.signed_value(item['positions'][-1])
        view = dict(currency='USD',cash=cash,hk_cash=0,us_cash=cash,cn_cash=0,
                    total_assets=item['reported_total'])
        if aggregate:
            view['market_val'] = item['reported_total'] - cash
        item['positions'].extend(c.cash_position(0,curr,self.day) for curr in ('HKD','CNY'))
        return dict(item,broker_fx_quotes={'USD':view})

    def check_native_split(self, reverse):
        batch = self.split(reverse)
        with self.store.db() as db:
            self.ids['D'] = self.store.account(db,'D','USD')
        self.bind(self.payload('D',1,200))
        batch[1] = self.payload('B',2.75,9)
        batch[1]['positions'][0]['source_market_value'] = 1.5
        batch.append(self.payload('D',3.5,75))
        before = self.history()
        checks = self.sync(batch)
        self.assertEqual(checks,{v:'updated' if k=='D' else 'unverified' for k,v in self.ids.items()})
        self.assertEqual(self.shares(),dict(A=2.5,B=1.25,C=2,D=3.5))
        manager = support.ScheduledStore(self.path,seed=False).integrations
        self.assertEqual(self.sync([batch[2]],manager)[self.ids['A' if reverse else 'C']], 'unverified')
        del batch[1]['positions'][0]['source_market_value']
        result = self.sync(batch[:3],manager)
        self.assertTrue(all(result[self.ids[k]]=='updated' for k in 'ABC'))
        self.assertEqual(self.shares(),dict(A=0,B=2.75,C=3,D=3.5))
        self.assertEqual(len(self.history()['snapshots']),1)
        self.assertEqual(self.history()['ledger'],before['ledger'])

    def test_conflicting_fallback_cannot_split_an_ordered_transfer(self):
        self.check_native_split(False)

    def test_conflicting_fallback_cannot_split_a_reversed_transfer(self):
        self.check_native_split(True)

    def test_native_conflict_never_releases_empty_source_on_retry(self):
        self.bind(self.native(self.payload('A',2.5)))
        self.bind(self.native(self.payload('B',1.25,30)))
        before = self.history()
        dest = self.native(self.payload('B',3.75,29),aggregate=False)
        batch = [self.native(self.payload('A',0)),dest]
        self.assertEqual(set(self.sync(batch).values()),{'unverified'})
        dest['positions'][0]['source_market_value'] = 1.5
        manager = support.ScheduledStore(self.path,seed=False).integrations
        self.assertEqual(self.sync([dest],manager),{self.ids['A']:'missing',self.ids['B']:'unverified'})
        self.assertEqual(before,self.history())
        preview = manager.stage('futu',dest)
        with self.assertRaises(c.ConnectorError):
            manager.apply(preview,self.ids['B'],confirmed=True,auto_apply=True)
        paid = self.native(self.payload('B',3.75,-95),aggregate=False)
        paid['positions'][0]['source_market_value'] = 187.5
        self.assertEqual(self.sync([paid],manager)[self.ids['B']],'updated')

    def test_native_residual_requires_the_reconciled_lot(self):
        source, _ = self.move_whole_line()
        before = self.history()
        dest = self.payload('B',4,9)
        for value in (16,200,None):
            if value is not None:
                dest['positions'][0]['source_market_value'] = value
            else:
                dest['positions'][0].pop('source_market_value')
            for batch in ([source,dest],[dest,source]):
                self.assertEqual(set(self.sync(batch).values()),{'unverified'})
                self.assertEqual(before,self.history())
        self.assertEqual(set(self.sync([source,self.payload('B',4,-2.5)]).values()),{'updated'})
        self.assertEqual(self.shares(),dict(A=0,B=4,C=0))
        self.assertEqual(before['ledger'],self.history()['ledger'])

    def test_previously_signed_but_conflicting_amount_cannot_pay_for_missing_row(self):
        old = self.with_stock(self.payload('A',2.5),'KEEP')
        self.bind(old)
        # Simulate an earlier build which admitted a signed, uncorroborated mark.
        old['positions'][1]['source_market_value'] = 1
        sid = self.manager.stage('futu',old)
        with self.store.db() as db:
            db.execute("UPDATE account_links SET last_snapshot=? WHERE account_id=?",(sid,self.ids['A']))
            original = tuple(db.execute("SELECT * FROM external_snapshots WHERE id=?",(sid,)).fetchone())
        before = self.history()
        self.server.store = reopened = support.ScheduledStore(self.path,seed=False)
        self.assertFalse(self.account('A')['automatic_allowed'])
        sale = self.with_stock(self.payload('A',0,11),'KEEP')
        self.assertEqual(self.sync([sale],reopened.integrations)[self.ids['A']],'unverified')
        self.assertEqual(before,self.history())
        # A fresh, consistent observation can establish the basis for a subsequent sale.
        old['positions'][1]['source_market_value'] = 125
        self.assertEqual(self.sync([old],reopened.integrations)[self.ids['A']],'updated')
        paid = self.with_stock(self.payload('A',0,135),'KEEP')
        self.assertEqual(self.sync([paid],reopened.integrations)[self.ids['A']],'updated')
        self.assertEqual(self.history()['ledger'],before['ledger'])
        with self.store.db() as db:
            self.assertEqual(original,tuple(db.execute("SELECT * FROM external_snapshots WHERE id=?",(sid,)).fetchone()))

    def test_partial_native_marks_cannot_hide_receiver_omission_or_freeze_it(self):
        def view(item):
            return self.native(self.with_stock(item,'KEEP'))
        independent = view(self.payload('C',1))
        self.bind(independent)
        self.bind(view(self.payload('A',2.5)))
        self.bind(view(self.with_stock(self.payload('B',1.25),'OTHER')))
        before = self.history()
        source = view(self.payload('A',0))
        def receiver(increase):
            dest = self.native(self.with_stock(self.payload('B',3.75),'KEEP',1+increase))
            row = dest['positions'][0]
            row['source_market_value'] = row['quantity'] * 50
            return dest
        bad = receiver(.75)
        bad['positions'][0]['source_market_value'] = 126
        def run_batch(batch):
            with patch.object(self.manager,'fetch_futu',return_value=batch), \
                 patch.object(app.market_radar,'refresh',return_value=[]), \
                 patch.object(app,'fetch_fx_rates',return_value=(self.day,{'USD':7,'HKD':.9},'fixture')), \
                 patch.object(self.manager,'prime_stock_quotes'), patch.object(self.store.tools,'refresh_market',return_value=[]):
                return app.daily_update(self.store,at)
        def confirm(allowed):
            for account in self.api('collection')['accounts']:
                ok = allowed or account['id'] == self.ids['C']
                self.assertEqual(account['automatic_allowed'],ok)
                self.api('collection',dict(action='account',account_id=account['id'],confirmed=True,
                         signature=account['signature'],method='automatic'),200 if ok else 400)
            self.api('collection',dict(action='flows',confirmed=True,signature=self.api('collection')['flow_signature']))
            digest = self.api('monthly')['preview_digest']
            return self.api('monthly/archive',dict(month=self.day[:7],confirmed=True,preview_digest=digest),
                            200 if allowed else 400 if digest else 409)
        at = c.datetime.fromisoformat(self.stamp).replace(hour=18)
        self.assertTrue(run_batch([source,bad,independent]))
        first = self.api('state')['settings']['daily_update_status']['account_checks']
        self.assertEqual({r['account_id']:r['outcome'] for r in first},
                         {aid:'unchanged' if k=='C' else 'unverified' for k,aid in self.ids.items()})
        self.assertEqual(self.history()['positions'],before['positions'])
        self.assertEqual(self.history()['snapshots'][0][1],before['snapshots'][0][1])
        confirm(False)
        self.assertFalse(self.api('monthly/archives')['items'])
        self.server.store = self.store = support.ScheduledStore(self.path,seed=False)
        self.manager = self.store.integrations
        at = at.replace(hour=19)
        self.assertTrue(run_batch([receiver(1),source]))
        checks = self.api('state')['settings']['daily_update_status']['account_checks']
        self.assertEqual(checks[:3],first)
        self.assertEqual([r['outcome'] for r in checks[3:]],['updated']*2)
        self.assertFalse(any(p['symbol']=='OTHER' for p in self.api('state')['positions']))
        self.assertEqual(len(self.history()['snapshots']),1)
        self.assertEqual(self.history()['ledger'],before['ledger'])
        node = confirm(True)
        saved = self.api('monthly?month='+self.day[:7]+'&archive_id='+node['id'])
        self.assertTrue(saved['confirmation']['flow_checked'])
        self.assertEqual(saved['end_total'],before['snapshots'][0][1])

    def test_native_fallback_uses_nominal_amount_and_verified_same_unit_witness(self):
        source, _ = self.move_whole_line()
        self.bind(self.with_stock(self.payload('B',1.25),'ETF'))
        # ETF has the same units as the last accepted native tick. Its lag
        # must be explained before planning as well as in the locked check.
        dest = self.with_stock(self.payload('B',3.75),'ETF')
        dest['positions'][0].update(price=60,source_market_value=50)
        dest['reported_total'] += 10
        dest['positions'][1]['source_market_value'] = 187.49
        self.assertEqual(set(self.sync([source,dest]).values()),{'updated'})
        self.assertEqual(self.shares(),dict(A=0,B=3.75,C=0))
        # A carried quote cannot witness a later purported native mark.
        prior = self.native(self.payload('C',2,price=15))
        prior['positions'][0].update(carried_price=True,source_market_value=100)
        prior['reported_total'] = 110
        prior['broker_fx_quotes']['USD'].update(total_assets=110,market_val=100)
        self.bind(prior)
        next_read = self.payload('C')
        next_read['positions'][0]['source_market_value'] = 30
        self.assertTrue(self.manager.preview(self.manager.stage('futu',next_read))['blocked'])

    def test_missing_account_market_value_validates_each_returned_opend_mark(self):
        sdk = SimpleNamespace(Currency=SimpleNamespace(HKD='HKD'),TrdEnv=SimpleNamespace(REAL='REAL'))
        stock = dict(code='HK.00941',currency='HKD',qty=2.5,nominal_price=40)
        funds = dict(hk_cash=10,us_cash=0,cn_cash=0,total_assets=110,cash=10)
        class Context:
            def get_acc_list(self):
                return [dict(acc_id=i,trd_env='REAL',acc_type='CASH') for i in (1,2,3,4)]
            def position_list_query(self,acc_id,**kw):
                return [dict(stock,market_val=1 if acc_id<3 else 100.01) if acc_id!=4 else stock]
            def accinfo_query(self,acc_id,**kw):
                return [dict(funds,currency='HKD') if acc_id%2 else funds]
            def close(self):
                pass
        with patch.object(self.manager,'futu_context',return_value=Context()), \
             patch.object(self.manager,'futu',return_value=sdk), \
             patch.object(self.manager,'futu_rows',side_effect=lambda x:x):
            result = self.api('connections/fetch',dict(provider='futu'))['snapshots']
        self.assertEqual([p['blocked'] for p in result],[True,True,False,False])

    def test_account_tick_tolerance_cannot_fund_a_small_lot_after_restart(self):
        def book(key, qty, cash):
            return self.native(self.payload(key,qty,cash,price=.12))
        self.bind(book('A',2.5,10))
        self.bind(book('B',1.25,30))
        dest = book('B',3.75,29.9)
        before = self.history()
        self.assertEqual(set(self.sync([book('A',0,10),dest]).values()),{'unverified'})
        # The USD .30 gap fits the account's .50 tick allowance. It must
        # not turn a .10 debit into proof of a .30 purchase.
        dest['positions'][0]['source_market_value'] = .15
        manager = support.ScheduledStore(self.path,seed=False).integrations
        self.assertEqual(self.sync([dest],manager)[self.ids['B']],'unverified')
        self.assertEqual(before,self.history())
        paid = book('B',3.75,29.7)
        paid['positions'][0]['source_market_value'] = .45
        self.assertEqual(self.sync([paid],manager)[self.ids['B']],'updated')

    def test_split_rollback_daily_retry_and_independent_paid_account(self):
        batch = self.split(reverse=True)
        with self.store.db() as db:
            self.ids["D"] = self.store.account(db,"D","USD")
        self.bind(self.payload("D",1,200))
        before = self.history()
        original = self.manager.apply
        def fail(ident, aid, **kwargs):
            result = original(ident,aid,**kwargs)
            if aid == self.ids["A"]:
                raise RuntimeError("interrupted")
            return result
        at = c.datetime.fromisoformat(self.stamp).replace(hour=18)
        with patch.object(c.Integrations,"fetch_futu",return_value=batch+[self.payload("D",3.5,75)]), \
             patch.object(self.manager,"apply",side_effect=fail), \
             patch.object(app.market_radar,"refresh",return_value=[]), \
             patch.object(app,"fetch_fx_rates",return_value=(self.day,{"USD":7,"HKD":.9},"fixture")), \
             patch.object(self.manager,"prime_stock_quotes"), patch.object(self.store.tools,"refresh_market",return_value=[]):
            self.assertTrue(app.daily_update(self.store,at))
        first = self.store.overview()["settings"]["daily_update_status"]["account_checks"]
        self.assertEqual({r["account_id"]:r["ok"] for r in first},
                         {aid:key=="D" for key,aid in self.ids.items()})
        self.assertEqual(self.shares(),dict(A=2.5,B=1.25,C=2,D=3.5))
        store = support.ScheduledStore(self.path,seed=False)
        with patch.object(store.integrations,"fetch_futu",return_value=batch):
            self.assertFalse(app.daily_update(store,at.replace(minute=59)))
            self.assertTrue(app.daily_update(store,at.replace(hour=19)))
            self.assertFalse(app.daily_update(store,at.replace(hour=20)))
        status = store.overview()["settings"]["daily_update_status"]
        self.assertEqual(status["outcome"],"success")
        self.assertEqual(first,status["account_checks"][:4])
        self.assertEqual({r["account_id"] for r in status["account_checks"][4:]},
                         {self.ids[k] for k in "ABC"})
        self.assertNotIn("futu_transfer",json.dumps(status))
        self.assertEqual(self.shares(),dict(A=0,B=2.75,C=3,D=3.5))
        self.assertEqual(before["ledger"],self.history()["ledger"])
        self.assertEqual(len(self.history()["snapshots"]),1)
        self.assertEqual(before["snapshots"][0][1],self.history()["snapshots"][0][1])

    def check_move(self, reverse):
        batch = self.move_whole_line(reverse)
        before = self.history()
        with patch.object(self.manager,"fetch_futu",return_value=batch):
            previews = self.api("connections/fetch",dict(provider="futu"))["snapshots"]
        for p in previews:
            self.assertTrue(p["blocked"])
            self.api("connections/apply",dict(snapshot_id=p["id"],confirmed=True,
                     auto_apply=True,account_id=p["account_id"]),400)
        self.assertEqual(before,self.history())
        self.assertEqual(set(self.sync(batch).values()),{"updated"})
        self.assertEqual(self.shares(),dict(A=0,B=3.75,C=0))
        self.assertEqual(before["ledger"],self.history()["ledger"])
        self.assertEqual(before["snapshots"][0][1],self.history()["snapshots"][0][1])

    def test_whole_line_transfer_in_both_preview_and_automatic(self):
        self.check_move(False)

    def test_whole_line_transfer_reversed(self):
        self.check_move(True)

    def test_whole_line_failure_rolls_back_pair_then_retries_after_restart(self):
        batch = self.move_whole_line(True)
        self.bind(self.payload("C"))
        before = self.history()
        original = self.manager.apply
        def fail_second(ident,aid,**kwargs):
            result = original(ident,aid,**kwargs)
            if aid == self.ids["A"]:
                raise c.ConnectorError("synthetic failure after write")
            return result
        with patch.object(self.manager,"fetch_futu",return_value=batch+[self.payload("C",3,-40)]), \
             patch.object(self.manager,"apply",side_effect=fail_second):
            results = self.manager.automatic()["results"]
        retry = {r["account_id"]:r["retry_key"] for r in results if not r["ok"]}
        self.assertEqual(set(retry),{self.ids["A"],self.ids["B"]})
        self.assertEqual(self.shares(),dict(A=2.5,B=1.25,C=3))
        manager = support.ScheduledStore(self.path,seed=False).integrations
        with patch.object(manager,"fetch_futu",return_value=batch):
            retry_result = manager.automatic(retry_providers={"futu":retry})
        self.assertEqual(retry_result["status"],"success")
        self.assertEqual(self.shares(),dict(A=0,B=3.75,C=3))
        self.assertEqual(before["snapshots"][0][1],self.history()["snapshots"][0][1])
        self.assertEqual(before["ledger"],self.history()["ledger"])

    def test_paused_source_cannot_authorize_one_sided_whole_line_transfer(self):
        batch = self.move_whole_line()
        with self.store.db() as db:
            anchor = db.execute("SELECT last_snapshot FROM account_links WHERE account_id=?",(self.ids["A"],)).fetchone()[0]
        self.manager.apply(anchor,self.ids["A"],confirmed=True,auto_apply=False)
        self.assertEqual(self.sync(batch),{self.ids["B"]:"unverified"})
        with patch.object(self.manager,"fetch_futu",return_value=batch):
            previews = self.api("connections/fetch",dict(provider="futu"))["snapshots"]
        self.assertTrue(all(p["blocked"] for p in previews))
        self.assertEqual(self.shares(),dict(A=2.5,B=1.25,C=0))
        self.manager.apply(anchor,self.ids["A"],confirmed=True,auto_apply=True)
        self.assertEqual(set(self.sync(batch).values()),{"updated"})
        self.assertEqual(self.shares(),dict(A=0,B=3.75,C=0))

    def test_failed_transfer_cannot_be_retried_from_just_one_side(self):
        batch = self.move_whole_line()
        bad = dict(batch[0],reported_total=999)
        self.assertEqual(set(self.sync([bad,batch[1]]).values()),{"unverified"})
        self.assertEqual(self.shares(),dict(A=2.5,B=1.25,C=0))
        manager = support.ScheduledStore(self.path,seed=False).integrations
        self.assertEqual(self.sync([batch[1]],manager)[self.ids["B"]],"unverified")
        self.assertEqual(self.shares(),dict(A=2.5,B=1.25,C=0))
        self.assertEqual(set(self.sync(batch,manager).values()),{"updated"})
        self.assertEqual(self.shares(),dict(A=0,B=3.75,C=0))

    def test_concurrent_whole_line_transfer_never_commits_an_unpaired_lot(self):
        batch = self.move_whole_line()
        barrier = threading.Barrier(2,timeout=5)
        def run(manager,items):
            def fetch():
                barrier.wait()
                return deepcopy(items)
            with patch.object(manager,"fetch_futu",side_effect=fetch):
                manager.automatic()
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(run,self.manager,batch)
            second = pool.submit(run,support.ScheduledStore(self.path,seed=False).integrations,batch[::-1])
            first.result(timeout=10)
            second.result(timeout=10)
        self.assertIn(self.shares(),[dict(A=2.5,B=1.25,C=0),dict(A=0,B=3.75,C=0)])

    def test_late_same_second_fetch_cannot_replace_another_writers_success(self):
        self.bind(self.payload('A',2))
        other = support.ScheduledStore(self.path,seed=False).integrations
        def delayed():
            fresh = other.stage('futu',self.payload('A',4))
            other.apply(fresh,self.ids['A'],auto_apply=True,automatic=True)
            return [self.payload('A',3)]
        with patch.object(self.manager,'fetch_futu',side_effect=delayed):
            self.assertEqual(self.manager.automatic()['results'][0]['outcome'],'superseded')
        self.assertEqual(self.shares()['A'],4)
        self.assertTrue(self.account('A')['automatic_allowed'])

def setUpModule():
    import unittest
    from unittest.mock import patch
    import runtime_policy
    adapters=patch.object(runtime_policy,'_enabled',runtime_policy.LOCAL | runtime_policy.EXTERNAL)
    adapters.start()
    unittest.addModuleCleanup(adapters.stop)
