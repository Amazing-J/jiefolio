import json,tempfile,unittest
from pathlib import Path
from app import Store,today
from portfolio_tools import migrate_watch_references
from notification_center import plan

class WatchTargetsTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.s=Store(Path(self.tmp.name)/'a.db',seed=False)
  self.data=dict(name='目标测试',symbol='600001.SS',currency='CNY',provider='yahoo',asset_class='equity',strategy='direct',investment_style='dividend')
 def tearDown(self):self.tmp.cleanup()
 def test_confirmed_levels_drive_condition_without_unconfirmed_higher_price(self):
  ident=self.s.tools.save_watch({**self.data,'target_prices':[dict(price=100,confirmed=False),dict(price=80,confirmed=True),dict(price=70,confirmed=True)]})
  with self.s.db() as db:
   db.execute('INSERT INTO market_profiles VALUES(?,?,?,?,?,?)',('yahoo','600001.SS','CNY',json.dumps(dict(price=90,quote_date=today(),currency='CNY',source='Yahoo Finance · synthetic')),today(),''))
   self.s.put_setting(db,'email_notifications',dict(enabled=True,stock_enabled=True,recipient='test@example.invalid'))
  w=self.s.tools.watches()[0];self.assertEqual(w['target_price'],80);self.assertEqual(w['condition'],'waiting');self.assertEqual(len(w['target_prices']),3)
  self.assertEqual(plan(self.s,'stock')['events'],[])
  self.s.tools.save_watch({**self.data,'target_prices':[dict(price=100,confirmed=True),dict(price=80,confirmed=True)]},ident)
  self.assertEqual(len(plan(self.s,'stock')['events']),1)
 def test_migration_preserves_existing_target_all_prices_and_personal_note(self):
  ident=self.s.tools.save_watch({**self.data,'target_price':26,'note':'个人记录。 他人原图参考档位：25/22/20；原图未标市场/币种，未启用为个人买入条件。'})
  with self.s.db() as db:
   self.s.put_setting(db,'watch_reference_data',{ident:dict(sector='电力',sources=['someone'],unverified_screenshot_metrics={'yield_percent':9},price_reference=dict(levels=[25,22,20],source='someone',market_confirmed=False))})
   migrate_watch_references(db)
  w=self.s.tools.watches()[0];self.assertEqual([x['price'] for x in w['target_prices']],[26,25,22,20]);self.assertEqual([x['confirmed'] for x in w['target_prices']],[True,False,False,False]);self.assertEqual(w['target_price'],26);self.assertEqual(w['note'],'个人记录。');self.assertEqual(w['reference_data'],dict(sector='电力'))
  with self.s.db() as db:migrate_watch_references(db)
  self.assertEqual(self.s.tools.watches()[0]['target_prices'],w['target_prices'])
 def test_empty_levels_clear_price_and_invalid_input_is_atomic(self):
  ident=self.s.tools.save_watch({**self.data,'target_price':100})
  for levels in [[dict(price=-1,confirmed=True)],[dict(price=1,confirmed='false')],[dict(price=1,confirmed=True)]*2]:
   with self.assertRaises(ValueError):self.s.tools.save_watch({**self.data,'target_prices':levels},ident)
  self.assertEqual(self.s.tools.watches()[0]['target_price'],100)
  self.s.tools.save_watch({**self.data,'target_prices':[]},ident);w=self.s.tools.watches()[0];self.assertIsNone(w['target_price']);self.assertEqual(w['target_prices'],[])
