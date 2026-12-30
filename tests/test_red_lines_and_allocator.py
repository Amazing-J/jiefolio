"""Offline synthetic fixtures for the investable risk and month-end workflow."""
import copy
from datetime import date, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import annual_review
import app
import collection_workflow
import exposure
import notification_center
import wealth_steward as steward


class ProductTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = app.Store(Path(tmp.name) / 'synthetic.sqlite', seed=False)
        self.today = date.fromisoformat(app.today())
        self.put(red_line_policy=dict(debt_pct=0,leveraged_pct=0,employer_target_pct=3,employer_cap_pct=5,
            single_issuer_pct=1,direct_stocks_pct=5,china_pct=10,us_pct=20,cash_floor_pct=8,
            fx_min_pct=24,fx_max_pct=34,equity_drift_pp=3,bond_drift_pp=4,gold_drift_pp=1))
        with self.store.db() as db:
            db.execute("INSERT INTO fx VALUES('CNY',1,?,'合成','')", (app.today(),))

    def add(self, name, value, asset='cash', **attrs):
        p = dict(account='合成账户', name=name, quantity=1, currency='CNY', price=value,
                 asset_class=asset, strategy='other', provider='manual', quote_date=app.today())
        return self.store.save_position({**p, **attrs})

    def put(self, **values):
        with self.store.db() as db:
            for key, value in values.items():
                self.store.put_setting(db, key, value)

    def targets(self, **values):
        self.store.settings(dict(exposure_targets=values, exposure_targets_confirmed=True))

    def test_liquid_reserve_is_distinct_from_spendable_deposits(self):
        self.add('合成现金管理',400,'money_market')
        self.add('余额宝',600,'money_market')
        self.targets(cash=50,bond=50)
        state=self.store.overview()
        self.assertEqual(state['steward']['red_lines']['amounts']['cash'],1000)
        self.assertEqual(state['available_cash_cny'],0)
        self.assertEqual(steward.allocate(state,100,'new')['reserve_amount'],0)
        self.add('离岸',50,'money_market',region='HK')
        self.add('锁定',50,'money_market',maturity_date=app.today())
        self.add('国债逆回购',50,'money_market')
        self.add('受限存款',1000,exposure_group='restricted')
        self.add('可用',100)
        state=self.store.overview()
        self.assertEqual(state['steward']['red_lines']['amounts']['cash'],1100)
        self.assertEqual(state['available_cash_cny'],100)
        with self.assertRaises(ValueError):self.store.plan(101,'existing','exposure')
        state['exposure_allocation']['values']['cash']=80
        with self.assertRaises(ValueError):steward.allocate(state,90,'existing')
        row=next(r for r in steward.allocate(state,80,'existing')['rows'] if r['category']=='cash')
        self.assertEqual(row['actual'],0)

    def test_watch_alias_cannot_escape_employer_limit(self):
        self.add('现金',940)
        pid=self.add('雇主股',60,'equity',strategy='direct',symbol='DEMO',issuer='Employer',region='US')
        self.targets(cash=50,stocks=50)
        state=self.store.overview()
        stock=next(p for p in state['positions'] if p['id']==pid)
        stock.update(currency='USD',employer_grant=True)
        state['watchlist']=[dict(id='watch',name='别名',symbol='US.DEMO',issuer='',currency='USD',
                                 asset_class='equity',strategy='direct',region='US')]
        state['settings']['red_line_policy']={**state['settings']['red_line_policy'],'direct_stocks_pct':80}
        row=next(r for r in steward.allocate(state,100,'new')['rows'] if r['category']=='stocks')
        self.assertEqual(row['amount'],0)
        self.assertTrue(row['limited'])
        self.assertIn('雇主',row['limit_reason'])

    def test_watch_classification_cannot_override_held_issuer_caps(self):
        self.add('现金',940)
        pid=self.add('个股',60,'equity',strategy='direct',symbol='DEMO',issuer='Employer',region='US')
        self.targets(cash=50,dividend=50)
        state=self.store.overview()
        stock=next(p for p in state['positions'] if p['id']==pid)
        stock.update(currency='USD')
        state['settings']['red_line_policy']={**state['settings']['red_line_policy'],'direct_stocks_pct':80,'single_issuer_pct':5}
        for employer,symbol,issuer in ((True,'US.DEMO',''),(False,'US.DEMO','其他'),(True,'ALT',' employer ')):
            with self.subTest(employer=employer,symbol=symbol):
                stock['employer_grant']=employer
                state['watchlist']=[dict(id='watch',name='别名',symbol=symbol,issuer=issuer,currency='USD',
                    asset_class='equity',strategy='other',investment_style='dividend',region='US')]
                row=next(r for r in steward.allocate(state,100,'new')['rows'] if r['category']=='dividend')
                self.assertEqual(row['amount'],0)
                self.assertIn('雇主' if employer else '发行人',row['limit_reason'])

        # At 6% the new budget opens exactly 6 of room, shared across both buckets.
        stock['employer_grant']=True
        state['watchlist'][0].update(symbol='US.DEMO',issuer='')
        state['settings']['red_line_policy']['employer_cap_pct']=6
        state['settings']['exposure_targets']={'cash':50,'dividend':25,'stocks':25}
        rows={r['category']:r for r in steward.allocate(state,100,'new')['rows']}
        self.assertEqual(rows['dividend']['amount'],6)
        self.assertEqual(rows['stocks']['amount'],0)

    def test_international_funds_and_unresolved_direct_stock(self):
        with self.store.db() as db:
            db.execute("INSERT INTO fx VALUES('USD',1,?,'合成','')",(app.today(),))
        for symbol in ('VT','VYMI','SCHY'):
            self.add(symbol,60,'equity',strategy='index',symbol=symbol,currency='USD',region='US')
        self.add('境外权益 QDII',100,'equity',strategy='index',symbol='510000.SS',region='CN')
        self.add('未知地区',500,'equity',strategy='direct',symbol='DEMO',region='OTHER')
        self.add('活期',220)
        self.targets(cash=50,stocks=50)
        state=self.store.overview()
        self.assertEqual(state['exposure_allocation']['values']['stocks'],500)
        risk=state['steward']['red_lines']
        self.assertEqual([risk['amounts'][key] for key in ('china','us','fx')],[0,0,180])
        rows={r['id']:r for r in risk['rows']}
        self.assertEqual([rows[k]['status'] for k in ('china','us')],['yellow','yellow'])
        self.assertEqual(rows['equity_drift']['current_display'],'+28.00 个百分点')

    def test_saved_current_month_suppresses_collection_priority(self):
        self.add('活期',1000)
        self.targets(cash=100)
        self.put(cashflows_verified=True)
        state=self.store.overview()
        self.assertTrue(any(r['page']=='collection' for r in state['steward']['priorities']))
        state['collection_status']['saved']=True
        self.assertFalse(any(r['page']=='collection' for r in steward.summary(state)['priorities']))

    def test_investable_denominator_and_cross_account_employer(self):
        self.add('公积金', 5000, 'restricted')
        self.add('已排除', 5000, include_allocation=False)
        self.add('现金', 940)
        self.add('美股', 25, 'equity', strategy='direct', symbol='ORBT', issuer='Orbit',region='CN', account='激励')
        self.add('港股', 35, 'equity', strategy='direct', symbol='9990.HK', issuer='Orbit',region='HK')
        self.add('融资', 5, 'liability')
        self.put(employer_grant_accounts=[next(a['id'] for a in self.store.overview()['accounts'] if a['name']=='激励')])
        s = self.store.overview()
        lines = s['steward']['red_lines']
        self.assertEqual(lines['investable_total'], 1000)
        issuer, = s['steward']['issuers']
        self.assertEqual(issuer['weight'], .06)
        self.assertEqual(s['concentration'],[dict(name=issuer['name'],value=60,weight=.06)])
        self.assertTrue(issuer['employer_grant'])
        self.assertEqual(lines['amounts']['single_issuer'], 0)
        self.assertEqual(lines['amounts']['china'], 60)
        self.assertIn('6.0%', next(c['fact'] for c in s['advice']['cards'] if c['key']=='issuer'))
        color = {row['id']:row['status'] for row in lines['rows']}
        self.assertEqual([color[k] for k in ('employer','direct_stocks','debt')], ['red']*3)
        self.assertEqual(lines['summary']['total'], sum(lines['summary'][c] for c in ('green','yellow','red')))
        self.assertEqual(next(r['status'] for r in steward.red_lines(s, {'employer_cap_pct':7})['rows']
                              if r['id']=='employer'), 'yellow')
        self.assertFalse(steward.red_lines(dict(s,valuation_partial=True))['summary']['green'])

    def test_guardrails_and_bad_thresholds(self):
        self.add('现金', 70)
        self.add('理财', 665, 'wealth')
        self.add('杠杆 ETF', 15, 'equity', symbol='TQQQ', strategy='direct', region='US')
        self.add('美国个股', 250, 'equity', symbol='DEMO', strategy='direct', region='US')
        self.targets(cash=20, bank_wealth=65, stocks=15)
        s=self.store.overview()
        lines=steward.red_lines(s)
        self.assertEqual(lines['amounts']['direct_stocks'],250)
        red={r['id'] for r in lines['rows'] if r['status']=='red'}
        self.assertTrue({'cash','leveraged','single_issuer','direct_stocks','us','equity_drift'} <= red)
        for policy in ({'us_pct':True},{'china_pct':float('nan')},{'fx_min_pct':2,'fx_max_pct':1},{'employer_target_pct':3,'employer_cap_pct':2}):
            with self.assertRaises(ValueError):
                steward.validate_red_line_policy(policy)

    def test_both_indices_never_hide_drift_even_with_issuer_and_advice(self):
        self.add('标普500', 200, 'equity', symbol='VOO', strategy='index')
        self.add('纳斯达克100', 100, 'equity', symbol='QQQ', strategy='index')
        self.add('公司', 50, 'equity', symbol='DEMO', strategy='direct', region='CN')
        self.add('现金', 650)
        self.targets(cash=90,sp500=10)
        cards = self.store.overview()['advice']['cards']
        self.assertTrue({'index','issuer','drift'} <= {c['key'] for c in cards})
        self.assertIn('现金管理', next(c['fact'] for c in cards if c['key']=='drift'))

    def test_maturing_redeems_once_and_caps_across_index_products(self):
        self.add('活期',300)
        self.add('标普',150,'equity',symbol='VOO',strategy='index')
        self.add('纳指',40,'equity',symbol='QQQ',strategy='index')
        ident=self.add('到期款',510,'wealth')
        self.targets(cash=10,sp500=60,nasdaq100=30)
        s=self.store.overview()
        before=copy.deepcopy(s)
        plan=steward.allocate(s,1,'maturing',ident)
        rows={r['category']:r for r in plan['rows']}
        self.assertEqual(plan['budget'],510)
        self.assertEqual(rows['bank_wealth']['actual'],0)
        self.assertEqual(plan['post_allocation_total'],1000)
        self.assertEqual(sum(r['after_value'] for r in rows.values()),1000)
        self.assertEqual(rows['sp500']['amount']+rows['nasdaq100']['amount'],10)
        self.assertEqual(rows['sp500']['products'][0]['source'],'held')
        self.assertEqual(s,before)
        s['settings']['red_line_policy']['us_pct']=18
        plan=steward.allocate(s,1000,'new')
        self.assertFalse(any(r['amount'] for r in plan['rows'] if r['category'] in ('sp500','nasdaq100')))
        with self.assertRaises(ValueError):
            steward.allocate(s,1,'maturing','foreign-id')

    def test_unknown_equity_cannot_bypass_an_active_regional_breach(self):
        self.add('活期',700)
        self.add('标普',300,'equity',symbol='VOO',strategy='index')
        self.targets(cash=10,sp500=30,global_index=60)
        plan=steward.allocate(self.store.overview(),1000,'new')
        row=next(r for r in plan['rows'] if r['category']=='global_index')
        self.assertEqual(row['amount'],0)
        self.assertTrue(row['limited'])

    def test_excess_and_watchlist_fallback_respect_floor(self):
        self.add('活期',1000)
        self.targets(cash=10,short_bond=90)
        self.put(allocation_profile={'monthly_expenses_cny':50,'emergency_months':4})
        s=self.store.overview()
        s['watchlist']=[dict(id='w',name='短债基金',asset_class='short_bond',strategy='other',active=True)]
        plan=steward.allocate(s,999,'excess')
        self.assertEqual(plan['budget'],800)
        self.assertEqual(plan['post_allocation_total'],1000)
        row=next(r for r in plan['rows'] if r['category']=='short_bond')
        self.assertEqual(row['products'][0]['source'],'watch')
        self.assertEqual(row['amount'],800)

    def test_lookthrough_splits_hierarchy_without_changing_wrapper(self):
        weights=dict(equity_pct=40,bond_pct=40,cash_pct=15,gold_pct=5,regions=dict(cn=25,us=65,other=10),
                     as_of=(self.today-timedelta(days=121)).isoformat())
        self.add('投顾',1000,'multi_asset',lookthrough=weights)
        with self.assertRaises(ValueError):
            self.add('错误投顾',100,'multi_asset',lookthrough=dict(weights,cash_pct=30))
        self.targets(cash=15,bond=40,gold=5,active_equity=40)
        s=self.store.overview()
        p,=s['positions']
        self.assertTrue(p['lookthrough_stale'])
        self.assertEqual(p['exposure_group'],'multi_asset')
        self.assertIn('比例待更新',p['exposure_reason'])
        h=s['allocation_views']['hierarchy']
        self.assertEqual(h['values']['equities'],400)
        self.assertEqual(h['values']['bonds'],400)
        self.assertEqual(h['values']['cash'],150)
        self.assertEqual(sum(h['values'].values()),1000)
        risk, liquidity, currency=s['allocation_views']['lenses']
        self.assertEqual(risk['values'],dict(low=150,medium=0,high=450,unknown=400))
        self.assertEqual(liquidity['values']['fund'],1000)
        self.assertEqual(currency['values']['CNY'],1000)
        lines=s['steward']['red_lines']
        self.assertEqual(lines['amounts']['china'],100)
        self.assertEqual(lines['amounts']['us'],260)
        self.assertEqual(next(r['current_display'] for r in lines['rows'] if r['id']=='equity_drift'),'+0.00 个百分点')
        for bad in [dict(weights,cash_pct=30),dict(weights,regions={'cn':10}),dict(weights,bond_pct=False)]:
            with self.assertRaises(ValueError):
                exposure.validate_lookthrough(bad)

    def test_event_window_and_monthly_outbox(self):
        ident=self.add('银行理财',150,'wealth',maturity_date=app.today(),redeem_window='提前三天',expected_yield=2.3)
        schedule=[dict(date=(self.today+timedelta(days=days)).isoformat(),name='合成激励',amount_cny=200)
                  for days in [-1,30,31]]
        self.put(vesting_schedule=schedule,email_notifications=dict(enabled=True,monthly_enabled=True,recipient='test@example.invalid'))
        events=self.store.overview()['steward']['upcoming_events']
        self.assertEqual([e['amount'] for e in events],[150,200])
        self.assertEqual(events[0]['holding_id'],ident)
        payload=notification_center.plan(self.store,'monthly',True)['events'][0]['payload']
        self.assertEqual(payload['upcoming_events'],events)
        self.assertIn('合成激励归属',payload['note'])

    def test_store_plan_restricts_modes_and_loads_watchlist(self):
        self.add('活期',900)
        term=self.add('定期',100,'wealth')
        self.targets(cash=20,short_bond=80)
        self.store.tools.save_watch(dict(name='短债基金',symbol='990001',provider='fund_nav',
            asset_class='short_bond',strategy='other',currency='CNY'))
        for mode in ('maturing','excess'):
            with self.assertRaises(ValueError):
                self.store.plan(1,mode,maturing_holding_id=term)
            plan=self.store.plan(1,mode,'exposure',term)
            row=next(r for r in plan['rows'] if r['category']=='short_bond')
            self.assertEqual(row['products'][0]['source'],'watch')
            self.assertEqual(plan['post_allocation_total'],1000)

    def test_scheduled_breach_is_opt_in_and_deduplicated(self):
        self.add('活期',900)
        self.assertFalse(app.plan_red_line_alerts(self.store))
        self.put(email_notifications=dict(enabled=True,recipient='test@example.invalid'))
        self.assertTrue(app.plan_red_line_alerts(self.store))
        self.assertFalse(notification_center.pending(self.store))
        self.add('融资',20,'liability')
        for _ in range(2):
            app.plan_red_line_alerts(self.store)
        event,=notification_center.pending(self.store)
        self.assertEqual((event['kind'],event['payload']['rule']['id']),('red_line_breach','debt'))

    def test_mail_only_green_to_red_and_reentry(self):
        self.put(email_notifications=dict(enabled=True,recipient='test@example.invalid'))
        def events(color):
            rule=dict(id='test',status=color,label='合成',current_display='2%',threshold_display='1%',action_hint='核对')
            state=dict(as_of=app.today(),steward=dict(red_lines=dict(valuation_complete=True,investable_total=100,rows=[rule])))
            with patch.object(self.store,'overview',return_value=state):
                return notification_center.plan(self.store,'red_line_breach')['events']
        for color in ('red','yellow','red','green'):
            self.assertEqual(events(color),[])
        first,=events('red')
        self.assertEqual(events('red')[0]['id'],first['id'])
        notification_center.transition(self.store,'claim',[first['id']])
        notification_center.transition(self.store,'ack',[first['id']],message_id='fake')
        self.assertEqual(events('red'),[])
        self.assertEqual(events('green'),[])
        self.assertNotEqual(events('red')[0]['id'],first['id'])
        self.assertEqual(events('green'),[])

    def test_quick_entry_atomic_and_freeze_preview(self):
        ident=self.add('活期',1000)
        self.store.capture((self.today.replace(day=1)-timedelta(days=1)).isoformat())
        c=collection_workflow.load(self.store)
        a,=c['accounts']
        self.assertTrue(a['positions'][0]['quick_editable'])
        payload=dict(action='quick_amounts',amounts={ident:1200},signatures={a['id']:a['signature']})
        with self.assertRaises(ValueError):
            collection_workflow.update(self.store,dict(payload,amounts={ident:1200,'bad':55}))
        self.assertEqual(self.store.overview()['total'],1000)
        result=collection_workflow.update(self.store,payload)
        estimate=result['estimate']
        self.assertEqual(estimate['investable_delta'],200)
        self.assertAlmostEqual(estimate['net_savings'],200-estimate['total_investment_return'])
        self.assertIsNone(estimate['implied_expense'])
        with self.assertRaises(ValueError):
            collection_workflow.update(self.store,payload)

    def test_dividend_receipts_joined_once_net_only_stays_unknown(self):
        self.add('活期',500)
        aid=self.store.overview()['accounts'][0]['id']
        with self.store.db() as db:
            for i,cur in enumerate(['CNY','CNY','USD']):
                db.execute("INSERT INTO ledger(id,date,kind,amount,currency,account_id,created_at,note) VALUES(?,?,'dividend',7,?,?,?,'合成')",
                           (str(i),app.today(),cur,aid,app.today()))
            db.execute("INSERT INTO dividend_receipts VALUES('a','b','c','0',1,10,2,1,7,'CNY',1,?,?)",(app.today(),app.today()))
        rows=annual_review.panorama(self.store,{})['dividend_summary']
        self.assertEqual(len(rows),2)
        self.assertEqual([rows[0][k] for k in ('gross','tax','fees','net','missing')],[10,2,1,14,1])
        self.assertIsNone(rows[1]['tax'])
