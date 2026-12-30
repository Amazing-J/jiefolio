import unittest,copy,json,tempfile
from pathlib import Path
from exposure import aggregate
from wealth_steward import summary,allocate,validate_policy,asset_update_summary
from wealth_reports import period
from app import Store


def position(ident,value,cls,provider='manual',dt='2026-11-05',**kwargs):
 return dict(id=ident,name=ident,account='账户'+ident,asset_class=cls,provider=provider,quote_date=dt,base_value=value,include_allocation=cls!='restricted',symbol='',strategy='other',currency='CNY',region='CN',**kwargs)


def state(ps):
 s=dict(positions=ps,as_of='2026-11-06T00:30:00+08:00',total=sum(p['base_value'] for p in ps),settings=dict(cashflows_verified=False))
 s['exposure_allocation']=aggregate(ps,s['settings']);return s

class StewardTests(unittest.TestCase):
 def test_pending_subscription_uses_product_category(self):
  p=position('bond',50000,'other');p['name']='建信中短债（在途）'
  s=state([p]);self.assertEqual(s['positions'][0]['exposure_group'],'short_bond')
  self.assertNotIn('pending',s['exposure_allocation']['labels'])
  self.assertEqual(sum(g['value'] for g in s['exposure_allocation']['groups']),50000)
  x=aggregate([p],{'exposure_overrides':{'bond':'pending'}})
  self.assertEqual(p['exposure_group'],'short_bond');self.assertEqual(x['values']['short_bond'],50000)
 def test_pending_index_subscription_merges_same_index(self):
  p=position('nasdaq',10000,'equity');p.update(name='纳斯达克100基金在途',strategy='index')
  s=state([p]);self.assertEqual(s['positions'][0]['exposure_group'],'nasdaq100')
 def test_whole_assets_reconcile_restricted_and_liabilities(self):
  s=state([position('cash',100,'cash'),position('cpf',200,'restricted'),position('wealth',300,'wealth'),position('debt',-20,'liability')]);b=summary(s)
  self.assertEqual(b['gross_assets'],600);self.assertEqual(b['liabilities'],20);self.assertEqual(b['net_assets'],580);self.assertEqual(sum(b['buckets'].values()),600);self.assertEqual(b['restricted'],200)
 def test_manual_and_automatic_valuation_freshness(self):
  s=state([position('old manual',100,'wealth',dt='2026-09-01'),position('recent manual',200,'wealth'),position('old auto',300,'equity',provider='yahoo',dt='2026-10-01')]);b=summary(s)
  self.assertEqual(len(b['attention']),2);self.assertEqual(b['manual_amount'],300);self.assertEqual(b['automatic_amount'],300);self.assertEqual(len(b['priorities']),3)
 def test_sessions_match_steward_and_source_status(self):
  for cls in ('equity','bond'):
   p=position('hk',100,cls,provider='yahoo',dt='2026-04-02')
   p.update(symbol='0700.HK',currency='HKD')
   s=state([p])
   for stamp,stale in [('2026-04-08T08:00:00+08:00',0),('2026-04-10T10:00:00+08:00',1)]:
    with self.subTest(asset_class=cls,as_of=stamp):
     s['as_of']=stamp
     self.assertEqual(len(summary(s)['attention']),stale)
     self.assertEqual(asset_update_summary(s)['coverage']['stale'],stale)
 def test_same_issuer_shares_sum_across_currency_and_grant(self):
  a=position('ORBT',100,'equity');a.update(issuer='Orbit',symbol='ORBT',strategy='direct',employer_grant=True)
  b=position('9990',200,'equity');b.update(issuer='Orbit',symbol='9990.HK',strategy='direct')
  s=state([a,b,position('other',700,'cash')]);s['settings']['wealth_policy']=validate_policy(dict(confirmed=True,single_issuer_limit_percent=20))
  s['settings']['red_line_policy']={'employer_cap_pct':20};r=summary(s)['issuers'][0];self.assertEqual(r['value'],300);self.assertTrue(r['employer_grant']);self.assertTrue(r['over_limit'])
 def test_verified_etf_tickers_classify_into_bond_gold_dividend_and_override_stays_authoritative(self):
  boxx=position('boxx',400,'equity');boxx.update(symbol='BOXX',strategy='direct',currency='USD')
  sgov=position('sgov',200,'equity');sgov.update(symbol='SGOV',strategy='direct',currency='USD')
  tlt=position('tlt',150,'equity');tlt.update(symbol='TLT',strategy='direct',currency='USD')
  gld=position('gld',100,'equity');gld.update(symbol='GLD',strategy='direct',currency='USD')
  schd=position('schd',250,'equity');schd.update(symbol='SCHD',strategy='direct',currency='USD')
  s=state([boxx,sgov,tlt,gld,schd])
  groups={p['id']:p['exposure_group'] for p in s['positions']}
  self.assertEqual(groups,{'boxx':'short_bond','sgov':'short_bond','tlt':'long_bond','gld':'gold','schd':'dividend'})
  b=summary(s)
  self.assertEqual(b['buckets']['steady'],750)
  self.assertEqual(b['buckets']['mixed'],100)
  self.assertEqual(b['buckets']['growth'],250)
  self.assertEqual(b['issuers'],[])
  overridden=aggregate([boxx],{'exposure_overrides':{'boxx':'cash'}})
  self.assertEqual(overridden['values']['cash'],400)
 def portfolio(self):
  p=position('stock',800,'equity');p.update(strategy='index',symbol='VOO')
  s=state([position('cash',200,'cash'),p,position('cpf',100,'restricted')]);s['settings'].update(exposure_targets={'cash':20,'sp500':70,'restricted':10},exposure_targets_confirmed=True);return s
 def test_new_payroll_preserves_reserve_and_total(self):
  s=self.portfolio();s['settings']['wealth_policy']=validate_policy(dict(confirmed=True,cash_floor_cny=500))
  r=allocate(s,1000,'new');self.assertEqual(r['reserve_amount'],300);self.assertEqual(sum(x['amount'] for x in r['rows']),1000);self.assertEqual(sum(x['after_value'] for x in r['rows']),2000);self.assertEqual(next(x for x in r['rows'] if x['category']=='restricted')['amount'],0)
  self.assertGreaterEqual(next(x for x in r['rows'] if x['category']=='cash')['after_value'],500)
 def test_existing_cash_does_not_add_assets_or_spend_floor(self):
  s=self.portfolio();s['settings']['wealth_policy']=validate_policy(dict(confirmed=True,cash_floor_cny=150))
  r=allocate(s,200,'existing');self.assertEqual(r['post_allocation_total'],1000);self.assertGreaterEqual(next(x for x in r['rows'] if x['category']=='cash')['after_value'],150);self.assertEqual(sum(x['amount'] for x in r['rows']),200)
 def test_unconfirmed_policy_never_applied(self):
  s=self.portfolio();s['settings']['wealth_policy']=validate_policy(dict(confirmed=False,cash_floor_cny=100000))
  r=allocate(s,100,'new');self.assertEqual(r['reserve_amount'],0);self.assertIsNone(summary(s)['reserve_gap'])
 def test_no_eligible_target_keeps_budget_cash(self):
  s=self.portfolio();s['settings']['exposure_targets']={'restricted':100}
  r=allocate(s,100,'new');self.assertEqual(next(x for x in r['rows'] if x['category']=='cash')['amount'],100)
 def test_policy_validation_and_no_fabricated_targets(self):
  for value in [float('nan'),float('inf'),-1,True]:
   with self.assertRaises(ValueError):validate_policy({'drift_band_pp':value})
  s=self.portfolio();s['settings']['exposure_targets_confirmed']=False;b=summary(s);self.assertTrue(all(r['drift_pp'] is None for r in b['drift']));self.assertEqual(allocate(s,100,'new')['rows'],[])
 def test_year_uses_earlier_actual_balance_not_late_launch_baseline(self):
  def snap(dt,total):return dict(date=dt,total=total,details=json.dumps(dict(positions=[],fx={},cashflows_verified=False,ledger_ids=[])))
  feb,nov,end=snap('2026-02-01',1000),snap('2026-11-01',1200),snap('2026-11-06',1300)
  d=dict(state=dict(as_of='2026-11-06T00:00:00+08:00',accounts=[]),snaps=[feb,nov,end],baseline=nov,entries=[])
  r=period(d,'2026-01-01','2026-12-31');self.assertEqual(r['start_date'],'2026-02-01');self.assertEqual(r['change'],300);self.assertIsNone(r['period_return'])
 def test_policy_settings_change_neither_positions_nor_history(self):
  with tempfile.TemporaryDirectory() as tmp:
   s=Store(Path(tmp)/'a.db');before=s.overview()
   with s.db() as db:snaps=[tuple(r) for r in db.execute('select * from snapshots')]
   s.settings(dict(wealth_policy=dict(confirmed=True,cash_floor_cny=30000)))
   after=s.overview();self.assertEqual(before['total'],after['total']);self.assertEqual(before['positions'],after['positions'])
   with s.db() as db:self.assertEqual(snaps,[tuple(r) for r in db.execute('select * from snapshots')])
