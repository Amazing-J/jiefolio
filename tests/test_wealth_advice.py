import json,tempfile,unittest
from datetime import date,timedelta
from pathlib import Path
from app import Store,today

class AdviceTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.store=Store(Path(self.tmp.name)/'fixture.db',seed=False)
  with self.store.db() as db:db.execute('INSERT INTO fx VALUES(?,?,?,?,?)',('CNY',1,today(),'fixture',''))
  for account,name,cls,strategy,amount,symbol in [('银行','银行理财','wealth','other',400,'物'),('银行','公积金','restricted','other',200,''),('蚂蚁','标普500基金','equity','index',100,''),('券商','纳斯达克100基金','equity','index',100,''),('激励','示例美股','equity','direct',100,'ORBT'),('券商','示例港股','equity','direct',100,'9990.HK')]:
   self.store.save_position(dict(account=account,name=name,issuer=('Orbit' if symbol in ('ORBT','9990.HK') else ''),asset_class=cls,strategy=strategy,quantity=1,price=amount,currency='CNY',symbol=symbol,provider='manual',quote_date=today()))
  self.store.settings({'wealth_policy':{'annual_return_goal_percent':10}})
  self.store.capture()
 def tearDown(self):self.tmp.cleanup()
 def market(self,dt=None,error=''):
  dt=dt or today();data=dict(quote_date=dt,source='模拟收盘',price=100,ma=110,deviation=-9.531)
  with self.store.db() as db:db.execute('INSERT OR REPLACE INTO market_radar_cache VALUES(?,?,?,?)',('sp500',json.dumps(data),today(),error))
 def test_goal_does_not_imply_returns_or_trade(self):
  with self.store.db() as db:before={t:[tuple(r) for r in db.execute('SELECT * FROM '+t)] for t in ('positions','ledger','snapshots')}
  s=self.store.overview();a=s['advice'];self.assertEqual(a['goal_percent'],10);self.assertIsNone(a['year']['period_return'])
  self.assertEqual(a['markets'],[]);self.assertIn('暂不判断',a['market_status'])
  mix=a['cards'][0]['fact']
  self.assertIn('可配置资产中',mix);self.assertIn('权益方向占50.0%',mix);self.assertIn('现金、理财与债券合计50.0%',mix);self.assertIn('公积金单列',mix)
  issuer=next(c for c in a['cards'] if c['key']=='issuer');self.assertIn('200.00',issuer['fact']);self.assertIn('占可配置资产25.0%',issuer['fact'])
  self.assertTrue(any(c['key']=='index' for c in a['cards']))
  with self.store.db() as db:after={t:[tuple(r) for r in db.execute('SELECT * FROM '+t)] for t in before}
  self.assertEqual(before,after)
 def test_only_fresh_error_free_relevant_market_is_used(self):
  self.market();a=self.store.overview()['advice'];self.assertEqual(len(a['markets']),1);self.assertEqual(a['markets'][0]['date'],today());self.assertEqual(a['markets'][0]['weight'],.125)
  self.market(error='行情失败');self.assertEqual(self.store.overview()['advice']['markets'],[])
  self.market((date.fromisoformat(today())-timedelta(days=8)).isoformat());self.assertEqual(self.store.overview()['advice']['markets'],[])
  self.market((date.fromisoformat(today())+timedelta(days=1)).isoformat());self.assertEqual(self.store.overview()['advice']['markets'],[])
 def test_etf_classifications_exclude_cash_equivalents_and_leveraged_etfs_from_stock_issuers(self):
  self.store.save_position(dict(account='券商',name='BOXX',asset_class='equity',strategy='direct',quantity=10,price=120,currency='CNY',symbol='BOXX',provider='manual',quote_date=today()))
  self.store.save_position(dict(account='券商',name='2倍做多DRAM ETF-T-REX',asset_class='equity',strategy='direct',quantity=10,price=5,currency='CNY',symbol='RAM',provider='manual',quote_date=today()))
  s=self.store.overview()
  boxx=next(p for p in s['positions'] if p['symbol']=='BOXX')
  self.assertEqual(boxx['exposure_group'],'short_bond')
  issuer_names={i['name'] for i in s['steward']['issuers']}
  self.assertNotIn('BOXX',issuer_names)
  self.assertNotIn('RAM',issuer_names)
  self.assertNotIn('2倍做多DRAM ETF-T-REX',issuer_names)
  risk_symbols={sym for row in s['portfolio_risk']['concentration']['issuers'] for sym in row['symbols']}
  self.assertNotIn('BOXX',risk_symbols)
  self.assertNotIn('RAM',risk_symbols)
  self.assertEqual(s['portfolio_risk']['equity_total'],450.0)
 def test_advice_uses_confirmed_targets_for_market_action(self):
  self.market()
  with self.store.db() as db:
   self.store.put_setting(db,'exposure_targets',{'sp500':20})
   self.store.put_setting(db,'exposure_targets_confirmed',True)
  a=self.store.overview()['advice'];self.assertIn('低于你确认的目标',a['markets'][0]['action'])
 def test_month_change_keeps_actual_reference_date(self):
  with self.store.db() as db:
   row=db.execute('SELECT * FROM snapshots LIMIT 1').fetchone();dt=(date.fromisoformat(today()[:7]+'-01')-timedelta(days=3)).isoformat()
   db.execute('INSERT INTO snapshots VALUES(?,?,?,?,?)',(dt,800,row['allocation_total'],row['details'],row['created_at']))
  a=self.store.overview()['advice'];self.assertEqual(a['month_baseline'],dt);self.assertEqual(a['month_change'],200);self.assertTrue(a['month_incomplete'])
