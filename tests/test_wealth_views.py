import json,tempfile,unittest
from pathlib import Path
from app import Store
from exposure import aggregate
from wealth_reports import period,xirr,archive,review


def snap(dt,value,ids=(),verified=True):
 return dict(date=dt,total=value,details=json.dumps(dict(cashflows_verified=verified,ledger_ids=list(ids),positions=[],fx={},categories={})))

def data(snaps,entries=()):return dict(state={'as_of':'2026-11-05T20:00:00+08:00','accounts':[]},snaps=snaps,baseline=snaps[0],entries=list(entries))

class WealthViews(unittest.TestCase):
 def test_month_income_is_not_return(self):
  d=data([snap('2024-12-31',1000),snap('2025-01-31',2100,['i'])],[dict(id='i',date='2025-01-16',kind='income',base_flow=1000)])
  p=period(d,'2025-01-01','2025-01-31')
  self.assertEqual(p['residual'],100);self.assertEqual(p['income'],1000)
  self.assertAlmostEqual(p['period_return'],100/(1000+1000*15/31));self.assertIsNone(p['twr']);self.assertIsNone(p['annualized_return'])
 def test_unverified_or_adjustment_blocks_return(self):
  d=data([snap('2024-12-31',1000),snap('2025-01-31',1100,verified=False)])
  self.assertIsNone(period(d,'2025-01-01','2025-01-31')['period_return'])
  d=data([snap('2024-12-31',1000),snap('2025-01-31',1100,['a'])],[dict(id='a',date='2025-01-16',kind='adjustment',base_flow=100)])
  p=period(d,'2025-01-01','2025-01-31');self.assertIsNone(p['period_return']);self.assertEqual(p['residual'],0)
 def test_missing_month_does_not_backfill(self):
  d=data([snap('2024-12-31',1000),snap('2025-01-31',1100)])
  self.assertFalse(period(d,'2025-02-01','2025-02-28')['available'])
 def test_partial_period_does_not_include_old_month_flows(self):
  d=data([snap('2024-12-15',1000),snap('2025-01-15',1100),snap('2025-01-31',1200)])
  p=period(d,'2025-01-01','2025-01-31');self.assertEqual(p['start_date'],'2025-01-15');self.assertTrue(p['incomplete_start'])
 def test_complete_year_and_xirr(self):
  d=data([snap('2024-12-31',1000),snap('2025-12-31',1100)])
  p=period(d,'2025-01-01','2025-12-31')
  self.assertAlmostEqual(p['period_return'],.1);self.assertAlmostEqual(p['annualized_return'],.1);self.assertAlmostEqual(p['xirr'],.1);self.assertAlmostEqual(p['twr'],.1)
 def test_one_day_and_future_have_no_invented_rate(self):
  d=data([snap('2025-01-01',1000)])
  self.assertIsNone(period(d,'2025-01-01','2025-01-31')['period_return'])
  self.assertFalse(period(d,'2027-01-01','2027-01-31')['available'])
 def test_xirr_rejects_multiple_roots(self):
  self.assertIsNone(xirr([('2023-01-01',-100),('2024-01-01',230),('2024-12-31',-132)]))
 def test_cross_account_indices_merge_without_double_counting(self):
  def p(i,name,symbol,account,value=100):return dict(id=i,name=name,symbol=symbol,account=account,base_value=value,asset_class='equity',strategy='index',include_allocation=True,currency='CNY',region='US')
  ps=[p('1','VOO','VOO','嘉信'),p('2','摩根标普500指数(QDII)A','','支付宝'),p('3','QQQM','QQQM','嘉信'),p('4','建信纳斯达克100指数(QDII)A','','支付宝'),p('5','纳斯达克科技市值加权','','支付宝'),p('6','2倍做多DRAM','RAM','富途')]
  a=aggregate(ps,{})
  self.assertEqual(a['total'],600);self.assertEqual(a['values']['sp500'],200);self.assertEqual(a['values']['nasdaq100'],300);self.assertEqual(a['values']['stocks'],100);self.assertIn('杠杆',ps[5]['exposure_detail'])
  ps[0]['asset_class']='restricted';ps[0]['include_allocation']=False;a=aggregate(ps,{});self.assertEqual(a['total'],600);self.assertEqual(a['values']['restricted'],100)
  ps.append(dict(ps[0],id='debt',asset_class='liability',base_value=-30));a=aggregate(ps,{});self.assertEqual(a['total'],600);self.assertEqual(a['excluded'][0]['value'],-30)
 def test_cash_and_bond_groups(self):
  def p(i,name,cls):return dict(id=i,name=name,symbol='',account='a',base_value=100,asset_class=cls,strategy='other',include_allocation=True)
  a=aggregate([p('a','存款','cash'),p('b','余额宝','money_market'),p('c','国债逆回购','other'),p('d','中短债','bond'),p('e','长债基金','bond'),p('f','普通债券','bond')],{})
  self.assertEqual(a['values']['cash'],300);self.assertEqual(a['values']['short_bond'],100);self.assertEqual(a['values']['long_bond'],100);self.assertEqual(a['values']['bond'],100)
 def test_override_changes_direction_not_amount(self):
  p=dict(id='x',name='未知基金',symbol='',account='a',base_value=123,asset_class='other',strategy='other',include_allocation=True)
  a=aggregate([p],{'exposure_overrides':{'x':'gold'}});self.assertEqual(a['values']['gold'],123);self.assertEqual(a['total'],123)
 def test_direction_targets_require_confirmation(self):
  with tempfile.TemporaryDirectory() as tmp:
   s=Store(Path(tmp)/'test.db')
   self.assertEqual(s.plan(100,allocation_basis='exposure')['rows'],[])
   s.settings({'exposure_targets':{'cash':50,'sp500':50},'exposure_targets_confirmed':True})
   p=s.plan(100,allocation_basis='exposure');self.assertAlmostEqual(sum(r['amount'] for r in p['rows']),100);self.assertEqual(p['allocation_basis'],'exposure')
 def test_review_archive_is_immutable_and_deduplicated(self):
  with tempfile.TemporaryDirectory() as tmp:
   s=Store(Path(tmp)/'test.db',seed=False)
   with s.db() as db:
    for a in [snap('2024-12-31',1000),snap('2025-12-31',1100)]:db.execute('INSERT INTO snapshots VALUES(?,?,?,?,?)',(a['date'],a['total'],a['total'],a['details'],a['date']))
   params={'mode':'year','year':'2025'};ident=archive(s,params);self.assertEqual(ident,archive(s,params))
   with s.db() as db:db.execute("UPDATE snapshots SET total=1200 WHERE date='2025-12-31'")
   new=archive(s,params);self.assertNotEqual(ident,new)
   with s.db() as db:old=json.loads(db.execute('SELECT payload FROM review_archives WHERE id=?',(ident,)).fetchone()[0])
   self.assertEqual(old['primary']['end_total'],1100)
