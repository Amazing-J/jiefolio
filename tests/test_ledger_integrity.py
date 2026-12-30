from tests import support
"""Offline regression tests for writes, recovery and reviewed month-end data."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import app
import collection_workflow as collection
import connectors
import wealth_steward
from multiuser_auth import TenantRegistry
from wealth_reports import cashflow_result, review


class LedgerIntegrity(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = app.Store(Path(tmp.name)/'test.db', seed=False)
        self.day = app.today()
        self.month = self.day[:7]
        with self.store.db() as db:
            db.executemany("INSERT INTO fx VALUES(?,?,?,'合成','')", [('CNY',1,self.day), ('USD',7,self.day)])
            self.a = self.store.account(db, '甲', 'CNY')
            self.b = self.store.account(db, '乙', 'CNY')
        self.server = app.ThreadingHTTPServer(('127.0.0.1',0),app.Handler)
        self.server.auth=support.SignedIn()
        self.server.store = self.store
        thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval':.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def api(self, path, body=None, status=200):
        client = http.client.HTTPConnection('127.0.0.1', self.server.server_port,timeout=10)
        try:
            client.request('GET' if body is None else 'POST','/api/'+path,
                           None if body is None else json.dumps(body), support.headers(self.server))
            response = client.getresponse()
            result = json.loads(response.read())
            self.assertEqual(response.status,status,result)
            return result
        finally:
            client.close()

    def position(self, value=100, **kwargs):
        return dict(dict(account_id=self.a,name='合成余额',price=value,currency='CNY',asset_class='cash'),**kwargs)

    def flow(self, **kwargs):
        return dict(dict(account_id=self.a,kind='income',date=self.day,currency='CNY',amount=10),**kwargs)

    def confirm(self):
        state = self.api('collection')
        for account in state['accounts']:
            self.api('collection',dict(action='account',confirmed=True,method='updated',
                                       account_id=account['id'],signature=account['signature']))
        state = self.api('collection',dict(action='flows',confirmed=True,signature=state['flow_signature']))
        self.assertTrue(state['ready'])
        return dict(month=self.month,action='freeze',confirmed=True,preview_digest=state['preview_digest'])

    def test_exchange_rates_are_validated_before_money_moves(self):
        for rate in (7,True,'0.99'):
            for only in (False,True):
                self.api('ledger',self.flow(fx_rate=rate,record_only=only),400)
        with self.store.db() as db:
            db.execute("DELETE FROM fx WHERE currency='USD'")
        for only in (False,True):
            error=self.api('ledger',self.flow(fx_rate=6.8,currency='USD',record_only=only),400)
            self.assertIn('USD',error['error'])
        state=self.api('state')
        self.assertEqual((state['positions'],state['ledger']),([],[]))
        for rate in (None,1,'1.00'):
            self.api('ledger',self.flow(fx_rate=rate))
        self.assertEqual(self.api('state')['total'],30)
        with self.store.db() as db:
            db.execute("UPDATE fx SET rate=7 WHERE currency='CNY'")
        self.api('ledger',self.flow(fx_rate=1),400)
        self.assertEqual(len(self.api('state')['ledger']),3)

    def test_foreign_booking_preserves_reference_and_native_cash(self):
        self.api('ledger',self.flow(currency='USD',fx_rate=6.8))
        state=self.api('state')
        self.assertEqual((state['total'],state['positions'][0]['native_value'],state['ledger'][0]['base_flow']),(70,10,68))
        self.assertEqual(state['fx']['USD']['rate'],7)

    def test_future_or_invalid_fx_reference_does_not_create_rows(self):
        for rate,stamp in ((7,'2999-01-01'),(0,self.day),(-2,self.day),(7,'invalid')):
            with self.store.db() as db:
                db.execute("UPDATE fx SET rate=?,as_of=? WHERE currency='USD'",(rate,stamp))
            self.api('ledger',self.flow(currency='USD',fx_rate=6.8),400)
            self.api('positions',self.position(currency='USD'),400)
        state=self.api('state')
        self.assertEqual((state['positions'],state['ledger']),([],[]))

    def test_unpriced_legacy_balance_stays_visible_until_reference_is_restored(self):
        self.api('positions',self.position(currency='USD'))
        with self.store.db() as db:
            db.execute("DELETE FROM fx WHERE currency='USD'")
        state=self.api('state')
        self.assertEqual(state['missing_fx'],['USD'])
        self.assertIsNone(state['total'])
        self.assertEqual(state['positions'][0]['native_value'],100)
        self.assertIsNone(state['positions'][0]['base_value'])
        self.assertIsNone(state['performance']['estimated_profit'])
        self.assertFalse(self.api('collection')['ready'])
        self.assertFalse(review(self.store, {})['primary']['available'])
        self.api('snapshot',{},400)
        self.assertEqual(self.store.snapshots()[0]['total'],700)
        with self.store.db() as db:
            db.execute("INSERT INTO fx VALUES('USD',8,?,'合成','')",(self.day,))
        self.api('snapshot',{})
        self.assertEqual(self.api('state')['total'],800)

    def test_capture_failure_retry_and_conflict_after_reopen(self):
        for endpoint,request in [('positions',self.position(request_id='add')),('ledger',self.flow(request_id='pay'))]:
            with patch.object(self.server.store,'capture',side_effect=RuntimeError('private detail')):
                original=self.api(endpoint,request)
            self.assertTrue(original['committed'])
            self.assertTrue(original['warning'])
            self.assertNotIn('private detail',str(original))
            self.assertEqual(original['snapshot_status'],'pending')
            self.server.store=app.Store(self.store.path,seed=False)
            with patch('app.identified_position_input',side_effect=AssertionError('No lookup on retry')):
                again=self.api(endpoint,dict(reversed(list(request.items()))))
            self.assertEqual((again['id'],again['snapshot_status'],again['warning']),(original['id'],'ok',''))
            err=self.api(endpoint,dict(request,note='修改内容'),409)
            self.assertEqual(err['code'],'request_conflict')
        self.assertEqual(self.api('state')['total'],110)
        self.assertEqual(len(self.api('state')['positions']),1)
        self.assertEqual(len(self.api('state')['ledger']),2)
        self.assertEqual(self.api('positions',self.position(request_id='pay'),409)['code'],'request_conflict')

    def test_parallel_retries_share_transaction_and_rollback_on_receipt_error(self):
        second = app.Store(self.store.path,seed=False)
        with self.store.db() as db:
            db.execute("CREATE TRIGGER stop BEFORE INSERT ON write_receipts BEGIN SELECT RAISE(ABORT,'fault'); END")
        self.api('ledger',self.flow(request_id='same'),400)
        self.assertEqual(self.api('state')['positions'],[])
        with self.store.db() as db:
            db.execute('DROP TRIGGER stop')
        def submit(store):
            pid=store.save_position(self.position(request_id='cash'))
            return pid,store.transaction(self.flow(request_id='same'))
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(len(set(pool.map(submit,[second,self.store]*4))),1)
        self.assertEqual(self.api('state')['total'],110)
        with self.store.db() as db:
            db.execute('DELETE FROM write_receipts')
        self.assertEqual(self.api('ledger',self.flow(request_id='same'),409)['code'],'request_conflict')
        self.assertEqual(self.api('state')['total'],110)

    def test_two_cash_rows_on_each_side_require_explicit_matching_choices(self):
        ids=[self.store.save_position(self.position(v,account_id=a))
             for a,v in [(self.a,20),(self.a,100),(self.b,80),(self.b,50)]]
        transfer=self.flow(kind='transfer',target_account_id=self.b,amount=35,request_id='move')
        for extras in ({},dict(cash_position_id=ids[1]),dict(cash_position_id=ids[1],to_cash_position_id=ids[0]),
                       dict(cash_position_id=ids[2],to_cash_position_id=ids[3])):
            self.api('ledger',dict(transfer,**extras),400)
        self.assertEqual([p['native_value'] for p in self.api('state')['positions']],[20,100,80,50])
        self.api('ledger',dict(transfer,cash_position_id=ids[1],to_cash_position_id=ids[3]))
        state=self.api('state')
        self.assertEqual([p['native_value'] for p in state['positions']],[20,65,80,85])
        entry=next(l for l in state['ledger'] if l['kind']=='transfer')
        self.assertEqual((entry['cash_position_id'],entry['to_cash_position_id'],entry['base_flow']),(ids[1],ids[3],0))
        self.assertEqual(state['total'],250)

    def test_existing_budget_and_manual_flows_exclude_unusable_cash(self):
        p=self.store.save_position(self.position(15))
        summary=self.store.save_position(self.position(100,is_snapshot=True))
        self.store.save_position(self.position(100,currency='USD'))
        self.store.save_position(self.position(100,asset_class='restricted'))
        other=self.store.save_position(self.position(100,account_id=self.b))
        with self.store.db() as db:
            db.execute("INSERT INTO account_links VALUES('futu','demo',?,1,NULL)",(self.b,))
        self.assertEqual(self.api('state')['available_cash_cny'],15)
        for basis in ('exposure',None):
            self.store.plan(15,'existing',basis)
            with self.assertRaises(ValueError):self.store.plan(16,'existing',basis)
        for aid,pid in ((self.a,summary),(self.b,other)):
            self.api('ledger',self.flow(kind='expense',account_id=aid,cash_position_id=pid),400)
        self.api('ledger',self.flow(account_id=self.b,record_only=True))
        self.api('ledger',self.flow(kind='expense',cash_position_id=p))
        self.assertEqual(self.api('state')['available_cash_cny'],5)

    def test_two_plan_routes_use_the_same_spendable_cash_and_keep_full_valuation(self):
        self.store.settings(dict(targets=dict(cash=10,bond=40,equity=50),targets_confirmed=True))
        first=self.store.save_position(self.position(.10))
        self.store.save_position(self.position(.20,account_id=self.b))
        self.store.save_position(self.position(100,currency='USD'))
        self.store.save_position(self.position(40,is_snapshot=True))
        self.store.save_position(self.position(50,include_allocation=False))
        self.store.save_position(self.position(60,asset_class='restricted'))
        with self.store.db() as db:
            other=self.store.account(db,'第三户','CNY')
            db.execute("INSERT INTO account_links VALUES('futu','synthetic',?,1,NULL)",(other,))
        self.store.save_position(self.position(80,account_id=other))
        self.store.save_position(self.position(30,provider='yahoo',symbol='TEST'))
        self.store.settings(dict(exposure_targets={'stocks':100},exposure_targets_confirmed=True,
            wealth_policy=dict(confirmed=True,cash_management_floor_cny=20)))
        state=self.api('state')
        self.assertAlmostEqual(state['total'],960.30)
        self.assertAlmostEqual(state['allocation_total'],850.30)
        self.assertEqual(state['exposure_allocation']['restricted_total'],60)
        self.assertAlmostEqual(state['available_cash_cny'],.30)
        self.assertEqual(state['available_cash_cny'],state['steward']['available_cny_cash'])
        self.assertEqual(state['available_cash_cny'],wealth_steward.available_cny_cash(state))
        for basis in (None,'exposure'):
            payload=dict(funding_mode='existing',allocation_basis=basis)
            for budget in (.30,.299):
                plan=self.api('plan',dict(payload,budget=budget))
                self.assertAlmostEqual(plan['post_allocation_total'],850.30)
                self.assertAlmostEqual(plan['available_cny_cash'],.30)
                self.assertEqual(plan['budget_currency'],'CNY')
                self.assertAlmostEqual(sum(row['amount'] for row in plan['rows']),budget)
                if basis:self.assertEqual(plan['reserve_amount'],0)
            self.api('plan',dict(payload,budget=.300002),400)
            new=self.api('plan',dict(payload,funding_mode='new',budget=500))
            self.assertAlmostEqual(new['post_allocation_total'],1350.30)
        with self.assertRaises(ValueError):wealth_steward.allocate(state,.301,'existing')
        self.api('ledger',self.flow(kind='expense',amount=.100002,cash_position_id=first),400)
        self.api('ledger',self.flow(kind='expense',amount=.1,cash_position_id=first))
        self.api('ledger',self.flow(kind='expense',amount=.000001,cash_position_id=first),400)
        self.assertAlmostEqual(self.api('state')['available_cash_cny'],.20)

    def test_missing_fx_blocks_partial_totals_and_recommendations_until_real_refresh(self):
        self.store.settings(dict(wealth_policy=dict(annual_return_goal_percent=6),
                                 allocation_profile=dict(max_drawdown_percent=25)))
        self.store.save_position(self.position(90))
        self.store.save_position(self.position(10,currency='USD',asset_class='equity',symbol='TEST'))
        self.store.capture()
        before=self.confirm()
        self.assertTrue(self.api('state')['allocation_recommendation']['available'])
        with self.store.db() as db:
            db.execute("DELETE FROM fx WHERE currency='USD'")
        self.server.store=app.Store(self.store.path,seed=False)
        state=self.api('state')
        self.assertEqual(state['known_total'],90)
        for name in ('exposure_allocation','whole_wealth_exposure','allocation_views'):
            self.assertIsNone(state[name]['total'])
        self.assertIsNone(state['dividend_sleeve']['gap'])
        self.assertIsNone(state['portfolio_risk']['equity_total'])
        recommendation=state['allocation_recommendation']
        self.assertFalse(recommendation['available'])
        self.assertFalse(recommendation.get('opportunities'))
        self.assertNotIn('fingerprint',recommendation)
        self.api('allocation/recommendation/apply',{},400)
        self.api('plan',dict(budget=50),400)
        with self.assertRaises(ValueError):wealth_steward.allocate(state,50,'new')
        self.assertIsNone(self.api('collection')['allocation']['total'])
        for route in ('monthly/archive','collection'):
            self.assertEqual(self.api(route,before,409)['code'],'preview_stale')
        self.api('review/archive',{},400)
        self.assertEqual(self.store.tools.archive_list(),[])
        with patch.object(self.store.tools,'refresh_market',return_value=[]), \
             patch.object(self.store.integrations,'prime_stock_quotes'):
            with patch('app.fetch_fx_rates',side_effect=ValueError('合成失败')):
                result=app.sync_quotes(self.store)
                self.assertTrue(any(r['ok'] is False for r in result))
            self.assertEqual(self.store.snapshots()[-1]['total'],160)
            with self.store.db() as db:
                db.execute("INSERT INTO fx VALUES('USD',8,'2999-01-01','合成','')")
            self.assertIsNone(self.api('state')['total'])
            with patch('app.fetch_fx_rates',return_value=(self.day,{'USD':7.5,'HKD':.9},'合成更新')):
                app.sync_quotes(self.store)
        after=self.api('state')
        self.assertEqual(after['total'],165)
        self.assertTrue(after['allocation_recommendation']['available'])
        self.assertEqual(after['fx']['USD']['as_of'],self.day)

    def test_missing_empty_broker_account_is_material_but_unchanged_checks_are_not(self):
        self.store.save_position(self.position(40))
        m=self.store.integrations
        m.save('futu',{})
        with self.store.db() as db:
            db.execute("INSERT INTO account_links VALUES('futu','synthetic',?,1,NULL)",(self.b,))
        old=self.confirm()
        with patch.object(m,'fetch_futu',return_value=[]):
            m.automatic()
        for route in ('monthly/archive','collection'):
            self.assertEqual(self.api(route,old,409)['code'],'preview_stale')
        account=next(a for a in self.api('collection')['accounts'] if a['id']==self.b)
        self.assertEqual(account['broker_status']['outcome'],'missing')
        self.api('collection',dict(action='account',confirmed=True,method='automatic',
            account_id=self.b,signature=account['signature']),400)
        current=self.confirm()
        self.assertEqual(self.api('monthly')['broker_status'][self.b],account['broker_status'])
        with patch.object(m,'fetch_futu',return_value=[]), patch('connectors.now',return_value=self.day+'T00:01:00+08:00'):
            m.automatic()
        self.assertEqual(self.api('collection')['preview_digest'],current['preview_digest'])
        saved=self.api('monthly/archive',current)['id']
        self.assertEqual(self.api('collection',current)['saves'][-1]['id'],saved)

    def test_broker_commit_survives_missing_fx_in_an_unrelated_account(self):
        m=self.store.integrations
        self.store.save_position(self.position(100,account_id=self.b,currency='USD'))
        self.store.capture()
        initial=len(self.api('state')['ledger'])
        with self.store.db() as db:
            original=tuple(db.execute("SELECT * FROM snapshots").fetchone())
            db.execute("DELETE FROM fx WHERE currency='USD'")

        def snapshot(amount):
            return m.stage('futu',dict(external_id='A',label='合成',as_of=self.day,complete=True,
                reported_total=amount,report_currency='CNY',positions=[connectors.cash_position(amount,'CNY',self.day)]))

        first=snapshot(1000)
        request=dict(snapshot_id=first,account_id=self.a,confirmed=True,auto_apply=True)
        result=self.api('connections/apply',request)
        self.assertTrue(result['ok'] and result['committed'])
        self.assertEqual(result['snapshot_status'],'pending')
        self.assertIn('汇率',result['warning'])
        self.assertTrue(self.api('connections/apply',request)['unchanged'])
        self.assertEqual(len(self.api('state')['ledger']),initial+1)

        # Native balance changes do not constitute independently verified flows.
        second=snapshot(1200)
        with patch.object(m,'fetch',return_value={'snapshots':[m.preview(second)]}):
            updated=m.automatic()['results'][0]
            self.assertEqual(m.automatic()['results'][0]['outcome'],'unchanged')
        self.assertEqual((updated['ok'],updated['outcome'],updated['provider'],updated['as_of']),
                         (True,'updated','futu',self.day))
        self.assertEqual(updated['snapshot_status'],'pending')
        state=self.api('state')
        self.assertIsNone(state['total'])
        self.assertEqual(state['missing_fx'],['USD'])
        self.assertEqual(len(state['ledger']),initial+1)
        self.assertEqual([p['native_value'] for p in state['positions'] if p['account_id']==self.a],[1200])
        with self.store.db() as db:
            self.assertEqual(tuple(db.execute("SELECT * FROM snapshots").fetchone()),original)
            self.assertEqual(db.execute("SELECT last_snapshot FROM account_links").fetchone()[0],second)

        third=snapshot(1300)
        with patch.object(m,'fetch',return_value={'snapshots':[m.preview(third)]}), \
             patch('app.fetch_fx_rates',return_value=(self.day,{'USD':7},'合成')), \
             patch.object(m,'prime_stock_quotes'),patch.object(self.store.tools,'refresh_market',return_value=[]):
            recovered=app.sync_quotes(self.store,refresh_accounts=True)
        account=next(r for r in recovered if r.get('account_id')==self.a)
        self.assertEqual((account['outcome'],account['snapshot_status'],account['warning']),('updated','ok',''))
        self.assertEqual(self.store.snapshots(),[dict(date=self.day,total=2000)])
        self.assertEqual(len(self.api('state')['ledger']),initial+1)

    def test_broker_precommit_and_unrelated_capture_errors_are_not_pending(self):
        m=self.store.integrations
        ident=m.stage('futu',dict(external_id='A',label='合成',as_of=self.day,complete=True,
            reported_total=100,report_currency='USD',positions=[connectors.cash_position(100,'USD',self.day)]))
        with self.store.db() as db:
            db.execute("DELETE FROM fx WHERE currency='USD'")
        request=dict(snapshot_id=ident,account_id=self.a,confirmed=True)
        preview=m.preview(ident,self.a)
        self.assertFalse(preview['blocked'])
        self.assertTrue(preview['valuation_pending'])
        # A missing project FX quote can no longer fail a verified native
        # balance. An actual precommit validation error must still roll back.
        with patch.object(m,'_save_account_update',side_effect=connectors.ConnectorError('核验失败')):
            self.api('connections/apply',request,400)
        with self.store.db() as db:
            for table in ('positions','account_links','ledger'):
                self.assertIsNone(db.execute('SELECT 1 FROM '+table).fetchone())
            db.execute("INSERT INTO fx VALUES('USD',7,?,'合成','')",(self.day,))
        with patch.object(self.store,'capture',side_effect=RuntimeError('private detail')):
            error=self.api('connections/apply',request,500)
        self.assertNotIn('private detail',error['error'])
        self.assertNotIn('snapshot_status',error)

    def test_partial_broker_refresh_uses_last_quote_date_and_stable_review_digest(self):
        prior=(date.fromisoformat(self.day)-timedelta(days=1)).isoformat()
        m=self.store.integrations
        m.save('futu',{})
        def snapshot(external,amount,day):
            return dict(external_id=external,label='合成',as_of=self.day,complete=True,
                        reported_total=amount,report_currency='CNY',
                        positions=[connectors.cash_position(amount,'CNY',day)])
        for aid,external in ((self.a,'A'),(self.b,'B')):
            ident=m.stage('futu',snapshot(external,10,prior))
            m.apply(ident,aid,confirmed=True,auto_apply=True)
        old=self.confirm()
        with patch.object(m,'fetch_futu',return_value=[snapshot('A',20,self.day)]):
            self.assertEqual(m.automatic()['status'],'partial')
        state=self.api('state')
        self.assertEqual(state['total'],30)
        self.assertEqual(state['available_cash_cny'],0)
        self.assertEqual(state['asset_update_summary']['status'],'partial')
        self.store.settings(dict(targets_confirmed=True,exposure_targets={'stocks':100},exposure_targets_confirmed=True))
        for basis in (None,'exposure'):
            self.assertTrue(self.api('plan',dict(budget=100,allocation_basis=basis))['provisional'])
        row=next(p for p in state['positions'] if p['account_id']==self.b)
        self.assertEqual((row['price'],row['quote_date']),(10,prior))
        self.assertTrue(row['sync_error'])
        self.api('collection',old,409)
        current=self.confirm()
        with patch.object(m,'fetch_futu',return_value=[snapshot('A',20,self.day)]), \
             patch('connectors.now',return_value=self.day+'T00:02:00+08:00'):
            m.automatic()
        self.assertEqual(self.api('monthly')['preview_digest'],current['preview_digest'])
        self.api('monthly/archive',current)

    def test_new_tenant_does_not_inherit_errors_or_receipts(self):
        auth=Mock()
        auth.primary_id.return_value='0'*32
        principal={'id':'1'*32}
        self.store.transaction(self.flow(request_id='common'))
        with self.store.db() as db:
            db.execute("UPDATE fx SET error='上游错误' WHERE currency='USD'")
        with patch.object(TenantRegistry,'_active',return_value=True):
            other=TenantRegistry(auth,self.store).for_user(principal)
            self.assertNotIn('USD',other.overview()['fx'])
            with other.db() as db:
                aid=other.account(db,'合成','CNY')
                db.execute("INSERT INTO fx VALUES('USD',7,'2026-01-01','合成','本户错误')")
            other.transaction(self.flow(account_id=aid,request_id='common',amount=5))
            reopened=TenantRegistry(auth,self.store).for_user(principal).overview()
        self.assertEqual((reopened['total'],reopened['fx']['USD']['error']),(5,'本户错误'))
        self.assertEqual(self.api('state')['fx']['USD']['error'],'上游错误')

    def test_both_freeze_routes_validate_preview_and_share_one_version(self):
        self.store.save_position(self.position(currency='USD'))
        old=self.confirm()
        self.assertEqual(self.api('monthly')['preview_digest'],old['preview_digest'])
        with self.store.db() as db:
            db.execute("UPDATE fx SET rate=8 WHERE currency='USD'")
        for endpoint in ('monthly/archive','collection'):
            for payload in (old,dict(action='freeze',confirmed=True)):
                self.assertEqual(self.api(endpoint,payload,409)['code'],'preview_stale')
        self.assertEqual(self.store.tools.archive_list(),[])
        updated=dict(old,preview_digest=self.api('monthly')['preview_digest'])
        ident=self.api('monthly/archive',updated)['id']
        self.server.store=app.Store(self.store.path,seed=False)
        self.assertEqual(self.api('collection',updated)['saves'][-1]['id'],ident)
        self.assertEqual(len(self.store.tools.archive_list()),1)
        self.assertEqual(self.store.tools.monthly_report(self.month,ident)['end_total'],800)

    def test_preview_tracks_source_price_failure_payroll_notes_and_attachment(self):
        self.store.save_position(self.position(currency='USD',provider='yahoo',asset_class='equity',symbol='TEST'))
        old=self.confirm()
        with self.store.db() as db:
            db.execute("UPDATE positions SET updated_at='2020-01-01T12:00:00+08:00'")
        self.assertEqual(self.api('collection')['preview_digest'],old['preview_digest'])
        for change in ("UPDATE positions SET price=105","UPDATE positions SET quote_source='账户新来源'",
                       "UPDATE positions SET quote_date=date(quote_date,'-1 day')",
                       "UPDATE fx SET error='沿用旧值' WHERE currency='USD'",
                       "UPDATE positions SET sync_error='未能更新'"):
            with self.store.db() as db:db.execute(change)
            self.assertEqual(self.api('collection',old,409)['code'],'preview_stale')
            old=self.confirm()
        for body in (dict(action='notes',notes='已核对'),dict(action='payroll',payroll=dict(net_salary=40))):
            self.api('collection',body)
            self.assertEqual(self.api('monthly/archive',old,409)['code'],'preview_stale')
            old=self.confirm()
        self.api('collection/upload',dict(account_id=self.a,image='data:image/png;base64,iVBORw0KGgo='))
        self.assertEqual(self.api('collection',old,409)['code'],'preview_stale')

    def test_draft_failure_rolls_back_snapshot_archive_and_reference_together(self):
        self.store.save_position(self.position())
        payload=self.confirm()
        with self.store.db() as db:
            db.execute("CREATE TRIGGER stop BEFORE INSERT ON collection_drafts BEGIN SELECT RAISE(ABORT,'fault'); END")
        self.api('monthly/archive',payload,400)
        self.server.store=app.Store(self.store.path,seed=False)
        self.assertEqual(self.api('collection')['saves'],[])
        self.assertEqual(self.store.snapshots(),[])
        self.assertEqual(self.store.tools.archive_list(),[])
        with self.store.db() as db:db.execute('DROP TRIGGER stop')
        self.api('collection',payload)
        self.assertEqual(len(self.store.tools.archive_list()),1)

    def test_blocking_items_expose_evidence_without_notes(self):
        start=(date.fromisoformat(self.day)-timedelta(days=1)).isoformat()
        entries=[dict(id='bad',kind='income',date=self.day,amount=10,currency='CNY',base_flow=70,
                      account_id=self.a,note='不应出现在诊断中'),
                 dict(id='gap',kind='adjustment',date=self.day,base_flow=12),
                 dict(id='late',kind='income',date=self.day,base_flow=5)]
        result=cashflow_result(entries,start,self.day,100,110,dict(ledger_ids=[]),
                               dict(ledger_ids=['bad','gap','missing'],cashflows_verified=True))
        self.assertIsNone(result['period_return'])
        self.assertIsNone(result['residual'])
        items={i['ledger_id']:i for i in result['blocking_items']}
        self.assertEqual(items['bad']['account_id'],self.a)
        self.assertNotIn('note',items['bad'])
        self.assertEqual(items['missing'],{'code':'missing_entry','ledger_id':'missing'})
        self.assertEqual(items['gap']['amount_cny'],12)
        self.assertEqual(items['late']['code'],'unlinked_entry')
