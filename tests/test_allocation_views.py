import tempfile,unittest,copy
from pathlib import Path
from app import Store,today
from allocation_views import build,hierarchy,validate_assumptions
from exposure import LABELS
from product_identity import clean_name
class AllocationViewsTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.s=Store(Path(self.tmp.name)/'a.db',seed=False)
  with self.s.db() as db:db.execute('INSERT INTO fx VALUES(?,?,?,?,?)',('CNY',1,today(),'fixture',''))
 def tearDown(self):self.tmp.cleanup()
 def add(self,name,kind='equity',**kw):
  return self.s.save_position(dict(account='测试账户',name=name,currency='CNY',quantity=1,price=100,asset_class=kind,strategy=kw.pop('strategy','index'),provider='manual',quote_date=today(),**kw))
 def test_lenses_exclude_cpf_but_whole_wealth_keeps_it(self):
  self.add('现金','cash');self.add('公积金','restricted');self.add('标普500');self.add('负债','liability');self.add('排除产品','equity',include_allocation=False)
  state=self.s.overview();before=copy.deepcopy(state);views=build(state)
  self.assertEqual(views['total'],200)
  self.assertEqual(state['whole_wealth_exposure']['values']['restricted'],100)
  for lens in views['lenses']:
   self.assertEqual(sum(lens['values'].values()),200);self.assertEqual(lens['total'],200)
  self.assertEqual(before,state);self.assertEqual(state['total'],300)
 def test_bank_risk_unknown_until_explicit_saved_source(self):
  ident=self.add('银行产品','wealth');state=self.s.overview();self.assertEqual(state['allocation_views']['lenses'][0]['values']['unknown'],100)
  with self.s.db() as db:self.s.put_setting(db,'allocation_risk_overrides',{ident:dict(band='low',basis='用户已说明为R1/R2')})
  self.assertEqual(self.s.overview()['allocation_views']['lenses'][0]['values']['low'],100)
 def test_holding_period_not_equated_to_immediate_cash(self):
  self.add('90天持有短债','short_bond');self.add('标普500ETF联接（在途）');state=self.s.overview();v=state['allocation_views'];liquid=v['lenses'][1]['values'];self.assertEqual(liquid['holding'],100);self.assertEqual(liquid['fund'],100)
  names=[p['name'] for g in v['lenses'][1]['groups'] for p in g['positions']];self.assertTrue(all('在途' not in n for n in names))
 def test_explicit_index_name_and_one_other_bucket(self):
  self.add('恒生科技ETF');state=self.s.overview();self.assertEqual(state['exposure_allocation']['labels']['other_index'],'恒生科技指数');self.assertEqual([v for v in state['exposure_allocation']['labels'].values() if '其他' in v],['其他'])
 def test_assumptions_validate_missing_negative_and_nonfinite(self):
  self.assertEqual(validate_assumptions({'cash':'','stocks':-10},LABELS),{'cash':None,'stocks':-10})
  for item in [{'cash':float('nan')},{'cash':float('inf')},{'cash':True},{'cash':101},{'bad':1}]:
   with self.assertRaises(ValueError):validate_assumptions(item,LABELS)
 def test_assumption_settings_do_not_change_asset_data(self):
  self.add('现金','cash')
  with self.s.db() as db:before=[tuple(r) for r in db.execute('SELECT * FROM positions')]
  self.s.settings({'allocation_return_assumptions':{'cash':1.5}})
  with self.s.db() as db:self.assertEqual(before,[tuple(r) for r in db.execute('SELECT * FROM positions')])
 def test_product_names_remove_only_status_words(self):
  self.assertEqual(clean_name('平安理财（在途） · 待穿透'),'平安理财')
  self.assertEqual(clean_name('标普500(QDII)A（待确认份额）'),'标普500(QDII)A')
 def test_hierarchy_broad_then_existing_exposure_then_each_holding_once(self):
  for name,kind in [('短债基金','short_bond'),('长期纯债基金','bond'),('普通债券基金','bond'),('标普500','equity'),('全球股票指数','equity'),('黄金基金','other')]:self.add(name,kind)
  state=self.s.overview();before=copy.deepcopy(state);h=hierarchy(state)
  self.assertEqual([g['key'] for g in h['groups']][:3],['bonds','equities','gold'])
  self.assertEqual(h['values']['bonds'],300);self.assertEqual(h['values']['equities'],200);self.assertEqual(h['values']['gold'],100)
  self.assertEqual(sum(h['values'].values()),state['exposure_allocation']['total'])
  holdings=[p for g in h['groups'] for c in g['children'] for p in c['holdings']]
  self.assertEqual(len(holdings),6);self.assertEqual(len({p['id'] for p in holdings}),6)
  for g in h['groups']:
   self.assertEqual(sum(c['value'] for c in g['children']),g['value'])
   self.assertAlmostEqual(g['weight'],g['value']/h['total'])
   for c in g['children']:
    self.assertEqual(sum(p['value'] for p in c['holdings']),c['value'])
    self.assertAlmostEqual(c['within_parent_weight'],c['value']/g['value'] if g['value'] else 0)
  bonds=next(g for g in h['groups'] if g['key']=='bonds')
  self.assertEqual([c['key'] for c in bonds['children']],['short_bond','long_bond','bond','bank_wealth'])
  self.assertEqual(next(c for c in bonds['children'] if c['key']=='bond')['label'],'其他债券（久期未核）')
  self.assertEqual(state,before)
 def test_bank_wealth_shares_broad_group_but_keeps_own_exposure_and_multiasset_separate(self):
  self.add('短期限银行理财','wealth');self.add('债券增强投顾组合','multi_asset');self.add('未知产品','other')
  state=self.s.overview();h=state['allocation_views']['hierarchy']
  self.assertEqual(h['values']['bonds'],100);self.assertNotIn('bank_wealth',h['values'])
  self.assertEqual(h['labels']['bonds'],'债券与银行理财')
  self.assertEqual(state['exposure_allocation']['values']['bank_wealth'],100)
  self.assertEqual(state['exposure_allocation']['values']['bond'],0)
  self.assertEqual(state['allocation_views']['lenses'][0]['values']['unknown'],300)
  self.assertEqual(h['values']['multi_asset'],100);self.assertEqual(h['values']['other'],100)
 def test_merged_bank_and_bond_totals_and_targets_preserve_product_risk_and_assumptions(self):
  wealth=self.add('银行理财产品','wealth');self.add('短债基金','short_bond')
  self.add('长期纯债基金','bond');self.add('普通债券基金','bond')
  targets={'bank_wealth':20,'short_bond':10,'long_bond':15,'bond':5}
  assumptions={'bank_wealth':1.25,'short_bond':2.5}
  with self.s.db() as db:
   self.s.put_setting(db,'exposure_targets',targets);self.s.put_setting(db,'exposure_targets_confirmed',True)
   self.s.put_setting(db,'allocation_return_assumptions',assumptions)
   self.s.put_setting(db,'allocation_risk_overrides',{wealth:dict(band='low',basis='用户核对的产品说明')})
  state=self.s.overview();before=copy.deepcopy(state);h=hierarchy(state)
  parent=next(g for g in h['groups'] if g['key']=='bonds')
  self.assertEqual(parent['value'],400);self.assertEqual(parent['weight'],1)
  self.assertEqual(parent['target_percent'],50)
  bank=next(c for c in parent['children'] if c['key']=='bank_wealth')
  self.assertEqual(bank['target_percent'],20);self.assertEqual(bank['within_parent_weight'],.25)
  self.assertEqual(bank['holdings'][0]['id'],wealth)
  self.assertEqual(sum(c['value'] for c in parent['children']),400)
  self.assertEqual(sum(c['target_percent'] for c in parent['children']),50)
  self.assertEqual(state['settings']['exposure_targets'],targets)
  self.assertEqual(state['settings']['allocation_return_assumptions'],assumptions)
  self.assertEqual(state['allocation_views']['lenses'][0]['values']['low'],200)
  self.assertEqual(state['allocation_views']['lenses'][1]['values']['wealth'],100)
  self.assertEqual(state,before)
 def test_cash_detail_leaves_do_not_duplicate_a_single_cash_target(self):
  self.add('活期存款','cash');self.add('货币基金','money_market');self.add('国债逆回购','other')
  with self.s.db() as db:
   self.s.put_setting(db,'exposure_targets',{'cash':25});self.s.put_setting(db,'exposure_targets_confirmed',True)
  state=self.s.overview();cash=next(g for g in state['allocation_views']['hierarchy']['groups'] if g['key']=='cash')
  self.assertEqual(cash['target_percent'],25);self.assertEqual(cash['value'],300)
  self.assertEqual({c['key'] for c in cash['children']},{'cash:cash','cash:cash_management','cash:reverse_repo'})
  self.assertTrue(all(c['exposure_key']=='cash' and c['target_percent'] is None for c in cash['children']))
  self.assertEqual(state['settings']['exposure_targets'],{'cash':25})
 def test_targets_are_read_only_unique_existing_keys_and_unconfirmed_stay_unknown(self):
  self.add('短债基金','short_bond');self.add('标普500','equity')
  with self.s.db() as db:
   self.s.put_setting(db,'exposure_targets',{'short_bond':10,'long_bond':15,'bond':5,'sp500':20,'stocks':10})
   self.s.put_setting(db,'exposure_targets_confirmed',False)
  state=self.s.overview();h=hierarchy(state)
  self.assertTrue(all(g['target_percent'] is None for g in h['groups']))
  self.assertTrue(all(c['target_percent'] is None for g in h['groups'] for c in g['children']))
  with self.s.db() as db:self.s.put_setting(db,'exposure_targets_confirmed',True)
  state=self.s.overview();before=copy.deepcopy(state);h=hierarchy(state)
  self.assertEqual(next(g for g in h['groups'] if g['key']=='bonds')['target_percent'],30)
  self.assertEqual(next(g for g in h['groups'] if g['key']=='equities')['target_percent'],30)
  self.assertEqual(state,before)
  with self.s.db() as db:self.assertEqual(self.s.get_settings(db)['exposure_targets'],before['settings']['exposure_targets'])
 def test_hierarchy_uses_existing_override_and_exclusion_membership(self):
  overridden=self.add('未知产品','other');self.add('公积金','restricted',include_allocation=False)
  self.add('负债','liability');self.add('手工排除','bond',include_allocation=False)
  with self.s.db() as db:self.s.put_setting(db,'exposure_overrides',{overridden:'gold'})
  state=self.s.overview();h=hierarchy(state)
  self.assertEqual(h['total'],100);self.assertEqual(sum(h['values'].values()),100)
  self.assertEqual(h['values']['gold'],100);self.assertEqual(h['values']['restricted'],0)
  self.assertEqual(h['values']['bonds'],0)
  ids={p['id'] for g in h['groups'] for c in g['children'] for p in c['holdings']}
  self.assertEqual(ids,{p['id'] for g in state['exposure_allocation']['groups'] for p in g['positions']})
  self.assertEqual(len(state['exposure_allocation']['excluded']),2)
 def test_hierarchy_tenant_scoped_empty_graceful_and_no_private_fields(self):
  self.add('本人产品','cash')
  other=Store(Path(self.tmp.name)/'other.db',seed=False)
  h=self.s.overview()['allocation_views']['hierarchy'];empty=other.overview()['allocation_views']['hierarchy']
  self.assertEqual(h['total'],100);self.assertEqual(empty['total'],0)
  self.assertEqual(sum(empty['values'].values()),0)
  holding=next(p for g in h['groups'] for c in g['children'] for p in c['holdings'])
  self.assertEqual(set(holding),{'id','name','symbol','account','currency','value','weight','within_parent_weight','detail','quote_date','updated_at'})
  self.assertNotIn('quantity',holding);self.assertNotIn('cost_basis',holding)
 def test_every_existing_target_key_is_owned_once_and_future_exposure_keeps_target(self):
  self.add('未来方向','other');state=self.s.overview()
  h=hierarchy(state);keys=[key for g in h['groups'] for key in g['target_keys']]
  self.assertEqual(set(keys),set(LABELS));self.assertEqual(len(keys),len(set(keys)))
  other=next(g for g in state['exposure_allocation']['groups'] if g['key']=='other')
  other['key']='future_exposure';other['label']='新增既有方向'
  state['settings']['exposure_targets']={'other':5,'future_exposure':10}
  state['settings']['exposure_targets_confirmed']=True;before=copy.deepcopy(state)
  h=hierarchy(state);parent=next(g for g in h['groups'] if g['key']=='other')
  self.assertIn('future_exposure',parent['target_keys']);self.assertEqual(parent['target_percent'],15)
  self.assertEqual(next(c for c in parent['children'] if c['key']=='future_exposure')['target_percent'],10)
  self.assertEqual(parent['value'],100);self.assertEqual(state,before)
