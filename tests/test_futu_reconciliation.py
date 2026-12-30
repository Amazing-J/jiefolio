import copy,tempfile,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from app import Store
from connectors import position,cash_position,futu_reconciliation_rates,ConnectorError,today,now
class Frame:
 def __init__(self,rows):self.rows=rows
 def to_dict(self,_):return self.rows

def evidence():
 common={'hk_cash':-100.,'us_cash':-100.,'cn_cash':0.}
 return {'HKD':{**common,'currency':'HKD','cash':-880.,'total_assets':6920.,'market_val':7800.},'USD':{**common,'currency':'USD','cash':-880./7.8,'total_assets':6920./7.8,'market_val':1000.}}

class FutuReconciliationTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.store=Store(Path(self.tmp.name)/'assets.db',seed=False)
  with self.store.db() as db:
   for c,v in [('CNY',1),('USD',6.68),('HKD',.85)]:db.execute('INSERT INTO fx VALUES(?,?,?,?,?)',(c,v,today(),'fixture',''))
  self.manager=self.store.integrations
 def tearDown(self):self.tmp.cleanup()
 def payload(self):return {'external_id':'broker-test','label':'测试券商','as_of':now(),'positions':[position('VOO',10,100,'USD',today()),cash_position(-100,'USD',today()),cash_position(-100,'HKD',today()),cash_position(0,'CNY',today())],'complete':True,'reported_total':6920.,'report_currency':'HKD','activity':[],'broker_fx_quotes':evidence()}
 def test_native_reconciliation_does_not_depend_on_project_fx(self):
  for rate in (.85,.95,None):
   with self.store.db() as db:
    db.execute("DELETE FROM fx WHERE currency='HKD'")
    if rate:db.execute("INSERT INTO fx VALUES('HKD',?,?,'fixture','')",(rate,today()))
   stock=position('0941.HK',2.5,40,'HKD',today(),cost=75)
   stock['source_market_value']=100
   for gap in (0,5.60):
    funds=dict(currency='HKD',cash=10,hk_cash=10,us_cash=0,cn_cash=0,total_assets=110+gap,market_val=100)
    item=dict(self.payload(),positions=[stock,cash_position(10,'HKD',today()),
              cash_position(0,'USD',today()),cash_position(0,'CNY',today())],
              reported_total=110+gap,broker_fx_quotes={'HKD':funds})
    self.assertEqual(self.manager.preview(self.manager.stage('futu',item))['blocked'],bool(gap))

 def test_unpriced_units_require_matching_native_line_and_both_totals(self):
  p=self.payload()
  p['positions'][0].update(price=None,quote_date=None,source_market_value=1000,cost_basis=900)
  with self.store.db() as db:aid=self.store.account(db,'fixture','USD')
  for change in (dict(source_market_value=900),dict(source_market_value=0)):
   bad=copy.deepcopy(p)
   bad['positions'][0].update(change)
   self.assertTrue(self.manager.preview(self.manager.stage('futu',bad))['blocked'])
  receipt=self.manager.apply(self.manager.stage('futu',p),aid,confirmed=True,auto_apply=True)
  self.assertEqual(receipt['snapshot_status'],'pending')
  state=self.store.overview()
  self.assertIsNone(state['total'])
  self.assertEqual({r['currency']:r['price'] for r in state['positions'] if r['asset_class']=='liability'},
                   {'HKD':100,'USD':100})
  stock=next(r for r in state['positions'] if r['symbol'])
  self.assertEqual((stock['price'],stock['quote_date'],stock['quantity'],stock['cost_basis']),(None,None,10,900))

 def test_independent_mark_does_not_override_native_cash_or_broker_rows(self):
  p=self.payload()
  p['positions'][0].update(price=100,source_market_value=1000,cost_basis=900)
  with self.store.db() as db:
   db.execute("DELETE FROM fx WHERE currency='USD'")
   aid=self.store.account(db,'测试','USD')
  ident=self.manager.stage('futu',p)
  preview=self.manager.preview(ident)
  self.assertFalse(preview['blocked'])
  self.assertTrue(preview['valuation_pending'])
  self.assertEqual(preview['reconciliation_difference_native'],0)
  self.assertTrue(self.manager.apply(ident,aid,confirmed=True,auto_apply=True)['ok'])
  before=self.store.overview()
  self.assertIsNone(before['total'])
  with self.store.db() as db:
   db.execute("INSERT INTO fx VALUES('USD',7,?,'fixture','')",(today(),))
  p['positions'][0].update(price=102,cost_basis=None)
  result=self.manager.apply(self.manager.stage('futu',p),aid,confirmed=True,auto_apply=True)
  self.assertTrue(result['valuation_only'])
  state=self.store.overview()
  self.assertEqual(state['ledger'],before['ledger'])
  self.assertEqual(next(r['cost_basis'] for r in state['positions'] if r['symbol']),900)
  self.assertEqual({r['currency']:r['price'] for r in state['positions'] if r['asset_class']=='liability'},
                   {'HKD':100,'USD':100})
  wrong=copy.deepcopy(p)
  wrong['positions'][0].update(quantity=9,prior_mark=dict(quantity=9,price=1000/9))
  self.assertTrue(self.manager.preview(self.manager.stage('futu',wrong))['blocked'])
  p['positions'][0]['source_market_value']=800
  self.assertTrue(self.manager.preview(self.manager.stage('futu',p))['blocked'])

 def test_bad_scope_or_missing_balance_only_blocks_that_account(self):
  sdk=SimpleNamespace(TrdEnv=SimpleNamespace(REAL='REAL'),Currency=SimpleNamespace(HKD='HKD'))
  stock=dict(code='HK.00941',qty=2.5,nominal_price=40,currency='HKD',average_cost=35,market_val=100)
  funds=dict(currency='HKD',total_assets=90,market_val=100,cash=-10,hk_cash=-10,us_cash=0,cn_cash=0)
  for row_change,money_change in ((dict(acc_id=2),{}),(dict(qty=True),{}),(dict(qty='1e-500'),{}),
                                 (dict(truncated=True),{}),({},dict(acc_id=2)),({},dict(cn_cash=None))):
   class Context:
    def get_acc_list(self):return 0,Frame([dict(acc_id=n,trd_env="REAL",acc_type="MARGIN") for n in (1,2)])
    def position_list_query(self,acc_id,**kw):
     return 0,Frame([{**stock,"acc_id":acc_id,**(row_change if acc_id==1 else {})}])
    def accinfo_query(self,acc_id,**kw):
     return 0,Frame([{**funds,"acc_id":acc_id,**(money_change if acc_id==1 else {})}])
    def close(self):pass
   with patch.object(self.manager,'futu',return_value=sdk), patch.object(self.manager,'futu_context',return_value=Context()):
    bad,good=self.manager.fetch_futu()
   self.assertTrue(bad['blocked'])
   checked=self.manager.preview(self.manager.stage("futu",good))
   self.assertFalse(checked['blocked'])
   self.assertEqual(checked['positions'][0]['quantity'],2.5)
   self.assertEqual(checked['positions'][0]['cost_basis'],87.5)
   self.assertAlmostEqual(checked['total_cny'],90*.85)

 def test_fx_difference_does_not_block_complete_snapshot_or_change_global_rates(self):
  p=self.payload();ident=self.manager.stage('futu',p);preview=self.manager.preview(ident)
  self.assertFalse(preview['blocked']);self.assertAlmostEqual(preview['reconciliation_difference_native'],0)
  self.assertGreater(abs(preview['valuation_difference_cny']),5);self.assertAlmostEqual(preview['total_cny'],900*6.68-100*.85)
  with self.store.db() as db:self.assertEqual(db.execute('SELECT rate FROM fx WHERE currency="USD"').fetchone()[0],6.68)
 def test_omitted_stock_or_wrong_cash_still_blocks(self):
  for changed in ('stock','cash'):
   p=self.payload()
   if changed=='stock':p['positions'][0]['quantity']=9
   else:p['positions'][1]=cash_position(0,'USD',today())
   self.assertTrue(self.manager.preview(self.manager.stage('futu',p))['blocked'])
 def test_old_snapshot_without_broker_evidence_keeps_original_strict_check(self):
  p=self.payload();p.pop('broker_fx_quotes');self.assertTrue(self.manager.preview(self.manager.stage('futu',p))['blocked'])
 def test_missing_wrong_currency_or_inconsistent_evidence_is_rejected(self):
  for change in ('missing','currency','cash-change','nav-ratio','nav-total'):
   p=self.payload();q=p['broker_fx_quotes']
   if change=='missing':del q['USD']
   elif change=='currency':q['USD']['currency']='HKD'
   elif change=='cash-change':q['USD']['us_cash']=-101
   elif change=='nav-ratio':q['USD']['total_assets']*=2
   else:p['reported_total']+=10
   self.assertTrue(self.manager.preview(self.manager.stage('futu',p))['blocked'],change)
 def test_zero_aggregate_cash_requires_agreeing_nav_and_market_value(self):
  q=evidence()
  for c in ('USD','HKD'):
   q[c].update(cash=0,hk_cash=0,us_cash=0,cn_cash=0)
  q['USD'].update(total_assets=1000,market_val=1000);q['HKD'].update(total_assets=7800,market_val=7800)
  self.assertAlmostEqual(futu_reconciliation_rates(q,'HKD',{'USD','HKD'})['USD'],7.8)
  q['USD']['market_val']=900
  with self.assertRaises(ConnectorError):futu_reconciliation_rates(q,'HKD',{'USD','HKD'})
 def test_incomplete_account_never_passes_with_valid_exchange_evidence(self):
  p=self.payload();p['complete']=False;self.assertTrue(self.manager.preview(self.manager.stage('futu',p))['blocked'])
 def test_fetch_uses_broker_currency_views_and_preserves_negative_cash(self):
  calls=[];q=evidence();refresh=[]
  class Context:
   def get_acc_list(self):return 0,Frame([{'acc_id':1,'trd_env':'REAL','acc_type':'MARGIN'}])
   def position_list_query(self,**kwargs):calls.append('positions');return 0,Frame([{'code':'US.VOO','qty':10,'nominal_price':100,'currency':'USD','average_cost':90,'position_side':'LONG'}])
   def accinfo_query(self,**kwargs):
    curr=kwargs['currency'];calls.append(curr);refresh.append(kwargs['refresh_cache']);return 0,Frame([dict(q[curr],usd_assets=9999,fund_assets=0,bond_assets=0,short_mv=0,pending_asset=0)])
   def close(self):calls.append('closed')
  sdk=SimpleNamespace(TrdEnv=SimpleNamespace(REAL='REAL'),Currency=SimpleNamespace(HKD='HKD',USD='USD'))
  with patch.object(self.manager,'futu',return_value=sdk),patch.object(self.manager,'futu_context',return_value=Context()):result=self.manager.fetch_futu()
  self.assertEqual(calls,['positions','HKD','USD','closed'])
  self.assertEqual(refresh,[True,True])
  self.assertEqual(sum(p['asset_class']=='liability' for p in result[0]['positions']),2)
  self.assertFalse(self.manager.preview(self.manager.stage('futu',result[0]))['blocked'])

  for failures in (1,2):
   calls.clear(); refresh.clear()
   errors=[ConnectorError('mid-tick')] * failures
   with patch.object(self.manager,'futu',return_value=sdk), patch.object(self.manager,'futu_context',return_value=Context()), \
        patch('connectors.futu_reconciliation_rates',side_effect=errors+[{}]), patch('connectors.time.sleep') as sleep:
    if failures == 2:
     with self.assertRaises(ConnectorError):self.manager.fetch_futu()
    else:
     self.assertEqual(len(self.manager.fetch_futu()[0]['positions']),4)
   self.assertEqual(calls,['positions','HKD','USD','HKD','USD','closed'])
   self.assertEqual(refresh,[True]*4)
   sleep.assert_called_once_with(.5)

 def test_margin_tick_still_requires_cash_and_position_evidence(self):
  p=self.payload(); q=p['broker_fx_quotes']
  for field in ('market_val','total_assets'):q['USD'][field]-=1.2
  self.assertAlmostEqual(futu_reconciliation_rates(q,'HKD',{'USD','HKD'})['USD'],7.8)
  self.assertFalse(self.manager.preview(self.manager.stage('futu',p))['blocked'])
  p['positions'][0]['quantity']=9
  self.assertTrue(self.manager.preview(self.manager.stage('futu',p))['blocked'])
  # Missing market evidence, a changed balance, an oversized tick and a gross NAV gap.
  for change in ({'market_val':None},{'hk_cash':-101},{'total_assets':870},{'total_assets':1600}):
   with self.subTest(change=change), self.assertRaises(ConnectorError):
    futu_reconciliation_rates(dict(q,USD={**q['USD'],**change}),'HKD',{'USD','HKD'})
  # If market value omits a component, a single foreign cash balance can corroborate FX.
  q['USD']['market_val']-=10
  self.assertAlmostEqual(futu_reconciliation_rates(q,'HKD',{'USD','HKD'})['USD'],7.8)
  for row in q.values():row['cn_cash']=1
  with self.assertRaises(ConnectorError):futu_reconciliation_rates(q,'HKD',{'USD','HKD'})
