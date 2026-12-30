import copy,tempfile,unittest,math
from pathlib import Path
from app import Store,today
from allocation_recommendation import build,validate_profile

class RecommendationTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.s=Store(Path(self.tmp.name)/'a.db',seed=False)
  with self.s.db() as db:db.execute('INSERT INTO fx VALUES(?,?,?,?,?)',('CNY',1,today(),'fixture',''))
 def tearDown(self):self.tmp.cleanup()
 def add(self,name,amount,kind='cash',**kw):
  return self.s.save_position(dict(account='测试账户',name=name,currency='CNY',quantity=1,price=amount,asset_class=kind,strategy=kw.pop('strategy','other'),provider='manual',quote_date=today(),**kw))
 def profile(self,goal=10,dd=20,expense=10000,near=0,years=10):
  self.s.settings({'wealth_policy':{'annual_return_goal_percent':goal},'allocation_profile':dict(max_drawdown_percent=dd,monthly_expenses_cny=expense,near_term_need_cny=near,long_term_years=years)})
 def financial(self):
  with self.s.db() as db:return {t:[tuple(r) for r in db.execute('SELECT * FROM '+t)] for t in ('positions','ledger','monthly_archives','snapshots')}
 def test_new_user_has_no_shared_ten_percent_goal(self):
  state=self.s.overview();self.assertIsNone(state['steward']['policy']['annual_return_goal_percent']);self.assertIsNone(state['advice']['goal_percent']);self.assertFalse(state['allocation_recommendation']['available'])
 def test_unowned_dividend_gold_and_global_are_proposed(self):
  self.add('现金',1000000);self.profile();before=self.financial();r=self.s.overview()['allocation_recommendation']
  self.assertTrue(r['available']);self.assertGreater(r['targets']['dividend'],0);self.assertGreater(r['targets']['gold'],0);self.assertGreater(r['targets']['global_index'],0)
  self.assertEqual(r['buckets']['emergency'],60000);self.assertEqual(r['buckets']['daily_cash'],20000);self.assertEqual(r['buckets']['near_term'],0);self.assertLessEqual(r['stress_loss_percent'],20.02)
  self.assertAlmostEqual(sum(r['targets'].values()),100);self.assertIn('不能证明',r['goal_note']);self.assertEqual(before,self.financial())
 def test_restricted_assets_and_near_term_need_are_protected(self):
  self.add('现金',800000);self.add('公积金',200000,'restricted');self.profile(near=200000)
  r=self.s.overview()['allocation_recommendation'];self.assertEqual(r['targets']['restricted'],0);self.assertEqual(r['buckets']['restricted'],200000);self.assertEqual(r['buckets']['total'],800000);self.assertEqual(r['buckets']['near_term'],200000);self.assertEqual(r['buckets']['long_term'],540000);self.assertGreaterEqual(r['targets']['cash'],26)
 def test_known_needs_exceed_money_keeps_cash_not_risky_assets(self):
  self.add('现金',50000);self.profile(near=100000)
  r=self.s.overview()['allocation_recommendation'];self.assertEqual(r['targets']['cash'],100);self.assertEqual(r['targets']['dividend'],0);self.assertEqual(r['targets']['gold'],0);self.assertGreater(r['buckets']['unfunded'],0)
 def test_goal_never_overrides_risk_preference(self):
  self.add('现金',1000000);self.profile(goal=100,dd=5);r=self.s.overview()['allocation_recommendation'];self.assertLessEqual(r['stress_loss_percent'],5.02);self.assertLess(r['equity_percent'],30)
  self.profile(goal=4,dd=40);low=self.s.overview()['allocation_recommendation']['equity_percent'];self.profile(goal=8,dd=40);high=self.s.overview()['allocation_recommendation']['equity_percent'];self.assertGreater(high,low)
 def test_zero_loss_preference_does_not_create_false_safe_equity(self):
  self.add('现金',100000);self.profile(dd=0,expense=0);r=self.s.overview()['allocation_recommendation'];self.assertEqual(r['targets']['cash'],100);self.assertEqual(r['equity_percent'],0);self.assertIn('不是实际最大回撤',r['stress_note'])
 def test_adoption_only_updates_goals_and_monthly_plan_fills_missing_directions(self):
  self.add('现金',1000000);self.profile();before=self.financial();r=self.s.overview()['allocation_recommendation'];self.s.adopt_recommendation({'fingerprint':r['fingerprint']});self.assertEqual(before,self.financial())
  s=self.s.overview();self.assertTrue(s['settings']['exposure_targets_confirmed']);self.assertEqual(s['settings']['dividend_target_percent'],r['targets']['dividend']);self.assertEqual(s['steward']['policy']['cash_floor_cny'],20000)
  plan=self.s.plan(10000,'new','exposure');self.assertGreater(next(x['amount'] for x in plan['rows'] if x['category']=='dividend'),0);self.assertGreater(next(x['amount'] for x in plan['rows'] if x['category']=='gold'),0)
 def test_identical_profile_preserves_adoption_and_issuer_override_wins(self):
  self.add('现金',1000000);self.profile()
  for cap in (5,2.5):
   self.s.settings({'red_line_policy':{'single_issuer_pct':cap}})
   rec=self.s.overview()['allocation_recommendation']
   self.assertEqual(rec['single_issuer_pct'],cap)
   self.s.adopt_recommendation({'fingerprint':rec['fingerprint']})
   self.profile()
   state=self.s.overview()
   self.assertTrue(state['settings']['exposure_targets_confirmed'])
   self.assertEqual(state['steward']['red_lines']['policy']['single_issuer_pct'],cap)
   self.assertEqual(state['steward']['policy']['single_issuer_limit_percent'],cap)
  self.profile(dd=21)
  self.assertFalse(self.s.overview()['settings']['exposure_targets_confirmed'])
 def test_changed_goal_invalidates_adoption_and_stale_apply(self):
  self.add('现金',1000000);self.profile();r=self.s.overview()['allocation_recommendation'];self.s.adopt_recommendation({'fingerprint':r['fingerprint']});self.s.settings({'wealth_policy':{'annual_return_goal_percent':5}})
  self.assertFalse(self.s.overview()['settings']['exposure_targets_confirmed'])
  with self.assertRaises(ValueError):self.s.adopt_recommendation({'fingerprint':r['fingerprint']})
 def test_users_have_independent_goals_profiles_and_recommendations(self):
  self.profile(goal=10)
  other=Store(Path(self.tmp.name)/'other.db',seed=False);other.settings({'wealth_policy':{'annual_return_goal_percent':3},'allocation_profile':dict(max_drawdown_percent=5)})
  self.assertEqual(self.s.overview()['advice']['goal_percent'],10);self.assertEqual(other.overview()['advice']['goal_percent'],3)
 def test_red_equity_is_not_counted_as_bonds_or_double_counted(self):
  self.add('A股红利基金',100000,'equity',strategy='index',investment_style='dividend');s=self.s.overview();self.assertEqual(s['exposure_allocation']['values']['dividend'],100000);self.assertEqual(s['exposure_allocation']['total'],100000);self.assertEqual(s['allocation_views']['lenses'][0]['values']['high'],100000)
 def test_invalid_profile_rejected_and_missing_expenses_marked_provisional(self):
  for d in [dict(max_drawdown_percent=float('nan')),dict(monthly_expenses_cny=-1),dict(emergency_months=0),dict(long_term_years=True),dict(bad=1)]:
   with self.assertRaises(ValueError):validate_profile(d)
  self.add('现金',1000000);self.profile(expense=None,near=None);r=self.s.overview()['allocation_recommendation'];self.assertTrue(r['provisional']);self.assertTrue(any('未填' in x for x in r['notes']))
 def test_foreign_cash_does_not_replace_rmb_living_expense_reserve(self):
  with self.s.db() as db:db.execute('INSERT INTO fx VALUES(?,?,?,?,?)',('USD',7,today(),'fixture',''))
  self.s.save_position(dict(account='外币账户',name='美元现金',currency='USD',quantity=1,price=10000,asset_class='cash',strategy='other',provider='manual',quote_date=today()))
  self.s.settings({'wealth_policy':{'cash_floor_cny':20000,'confirmed':True}})
  state=self.s.overview();self.assertEqual(state['steward']['reserve_gap'],20000);self.assertEqual(state['steward']['cny_cash_deposits'],0)
 def test_liabilities_do_not_understate_drawdown_on_net_assets(self):
  self.add('现金',1000000);self.add('融资负债',500000,'liability');self.profile()
  r=self.s.overview()['allocation_recommendation'];self.assertLessEqual(r['stress_loss_percent'],20.02);self.assertIn('扣负债后的净额',r['stress_note'])
 def test_monthly_investment_cannot_spend_emergency_fund_even_if_target_is_lower(self):
  self.add('活期',20000);self.add('货币基金',10000,'money_market');self.add('全球股票指数',470000,'equity',strategy='index')
  self.profile();r=self.s.overview()['allocation_recommendation'];self.s.adopt_recommendation({'fingerprint':r['fingerprint']})
  self.s.settings({'exposure_targets':{'cash':1,'global_index':99},'exposure_targets_confirmed':True})
  plan=self.s.plan(10000,'new','exposure');self.assertEqual(plan['reserve_amount'],10000);self.assertEqual(next(x['amount'] for x in plan['rows'] if x['category']=='cash'),10000)
 def test_no_forecast_extrapolation_after_research_stales(self):
  self.add('现金',1000000);self.profile();state=self.s.overview();state['as_of']='2027-08-01T00:00:00+08:00';r=build(state);self.assertTrue(r['outlook_stale']);self.assertIn('暂不据旧区间',r['goal_note'])
