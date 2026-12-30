import copy,json,tempfile,unittest
from pathlib import Path
from app import Store,today
from exposure import investment_settings

class InvestmentBasisTests(unittest.TestCase):
 def test_bond_classification_changes_only_the_position_override(self):
  with tempfile.TemporaryDirectory() as folder:
   store=Store(Path(folder)/'synthetic.sqlite3',seed=False)
   with store.db() as db:db.execute('INSERT INTO fx VALUES(?,?,?,?,?)',('CNY',1,today(),'fixture',''))
   p=dict(name='模拟债券',asset_class='bond',currency='CNY',quantity=1,price=15000,provider='manual',quote_date=today(),is_snapshot=True)
   ident=store.save_position(dict(p,account='账户一'))
   other=store.save_position(dict(p,account='账户二',exposure_group='short_bond'))
   wealth=store.save_position(dict(p,account='银行账户',asset_class='wealth',name='模拟银行理财'))
   store.settings({'exposure_targets':{'bond':40,'short_bond':30,'long_bond':30},'exposure_targets_confirmed':True,'cashflows_verified':True})
   store.capture()
   def records():
    with store.db() as db:
     return {table:[tuple(row) for row in db.execute('SELECT * FROM '+table)] for table in ('positions','ledger','snapshots')}
   saved=records()
   self.assertEqual(store.save_bond_classification(ident,'long_bond'),'long_bond')
   state=store.overview()
   self.assertEqual(state['settings']['exposure_overrides'],{other:'short_bond',ident:'long_bond'})
   self.assertTrue(state['settings']['cashflows_verified'])
   groups=state['allocation_views']['hierarchy']['groups']
   bonds=next(group for group in groups if group['key']=='bonds')
   long=next(child for child in bonds['children'] if child['key']=='long_bond')
   self.assertEqual([holding['id'] for holding in long['holdings']],[ident])
   self.assertEqual(bonds['value'],45000)
   self.assertEqual(long['value'],15000)
   self.assertEqual(store.save_bond_classification(ident,''),'bond')
   with self.assertRaises(ValueError):store.save_bond_classification(wealth,'short_bond')
   with self.assertRaises(ValueError):store.save_bond_classification(ident,'cash')
   with self.assertRaises(ValueError):store.save_bond_classification('missing','short_bond')
   self.assertEqual(store.overview()['settings']['exposure_overrides'],{other:'short_bond'})
   self.assertEqual(records(),saved)

 def test_cpf_growth_never_changes_investment_weights_or_saved_records(self):
  with tempfile.TemporaryDirectory() as folder:
   store=Store(Path(folder)/'synthetic.sqlite3',seed=False)
   with store.db() as db:db.execute('INSERT INTO fx VALUES(?,?,?,?,?)',('CNY',1,today(),'fixture',''))
   for name,kind,amount in [('现金','cash',100000),('标普500','equity',100000),('住房公积金','restricted',200000)]:
    store.save_position(dict(account=name,name=name,asset_class=kind,currency='CNY',quantity=1,price=amount,provider='manual',strategy='index',quote_date=today()))
   store.settings({'exposure_targets':{'cash':25,'sp500':25,'restricted':50},'exposure_targets_confirmed':True})
   with store.db() as db:before={t:[tuple(x) for x in db.execute('SELECT * FROM '+t)] for t in ('positions','ledger','snapshots','settings')}
   s=store.overview()
   self.assertEqual(s['total'],400000)
   self.assertEqual(s['whole_wealth_exposure']['total'],400000)
   self.assertEqual(s['exposure_allocation']['total'],200000)
   self.assertEqual(s['exposure_allocation']['values']['restricted'],0)
   self.assertEqual(s['settings']['exposure_targets']['cash'],50)
   self.assertEqual(s['settings']['exposure_targets']['sp500'],50)
   self.assertEqual(s['allocation_views']['provident_interest']['balance_cny'],200000)
   for lens in s['allocation_views']['lenses']:self.assertEqual(sum(lens['values'].values()),200000)
   plan=store.plan(10000,'new','exposure')
   self.assertEqual(next(x for x in plan['rows'] if x['category']=='restricted')['amount'],0)
   with store.db() as db:after={t:[tuple(x) for x in db.execute('SELECT * FROM '+t)] for t in before}
   self.assertEqual(before,after)
   # New history retains whole-wealth breakdown rather than the investment projection.
   store.capture()
   with store.db() as db:record=db.execute('SELECT total,details FROM snapshots ORDER BY created_at DESC LIMIT 1').fetchone()
   self.assertEqual(record['total'],400000)
   self.assertEqual(json.loads(record['details'])['exposure_allocation']['values']['restricted'],200000)
 def test_legacy_target_projection_does_not_change_input_or_invent_a_portfolio(self):
  raw={'exposure_targets':{'restricted':100},'exposure_targets_confirmed':True};before=copy.deepcopy(raw)
  result=investment_settings(raw)
  self.assertFalse(result['exposure_targets_confirmed'])
  self.assertEqual(raw,before)
 def test_only_cpf_is_in_whole_wealth_with_empty_allocation(self):
  with tempfile.TemporaryDirectory() as folder:
   store=Store(Path(folder)/'synthetic.sqlite3',seed=False)
   with store.db() as db:db.execute('INSERT INTO fx VALUES(?,?,?,?,?)',('CNY',1,today(),'fixture',''))
   store.save_position(dict(account='公积金',name='住房公积金',asset_class='restricted',currency='CNY',quantity=1,price=90000,provider='manual',quote_date=today()))
   s=store.overview();self.assertEqual(s['total'],90000);self.assertEqual(s['exposure_allocation']['total'],0)
   self.assertTrue(all(x['weight']==0 for x in s['exposure_allocation']['groups']))
   self.assertEqual(s['allocation_views']['provident_interest']['balance_cny'],90000)
