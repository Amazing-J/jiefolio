import json,tempfile,unittest
from pathlib import Path
from datetime import date,timedelta
from app import Store,today
from notification_center import plan,transition
class NearNotifications(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.s=Store(Path(self.tmp.name)/'a.db',seed=False)
  self.wid=self.s.tools.save_watch(dict(name='测试A股',symbol='600001.SS',currency='CNY',provider='yahoo',asset_class='equity',strategy='direct',investment_style='dividend',target_prices=[dict(price=100,confirmed=True),dict(price=90,confirmed=True),dict(price=120,confirmed=False)]))
  self.cfg=dict(enabled=True,stock_enabled=True,recipient='self@example.invalid',near_target_percent=5)
  with self.s.db() as db:self.s.put_setting(db,'email_notifications',self.cfg)
 def tearDown(self):self.tmp.cleanup()
 def quote(self,px,dt=None):
  with self.s.db() as db:db.execute('INSERT OR REPLACE INTO market_profiles VALUES(?,?,?,?,?,?)',('yahoo','600001.SS','CNY',json.dumps(dict(price=px,quote_date=dt or today(),currency='CNY',source='Yahoo Finance · synthetic',ttm_dividend=5,ttm_as_of=dt or today(),history_complete=True)),today(),''))
 def send(self,events):
  ids=[e['id'] for e in events];transition(self.s,'claim',ids);transition(self.s,'ack',ids,message_id='real-test-id')
 def test_near_then_reached_independent_and_no_repeat(self):
  self.quote(104);e=plan(self.s,'stock')['events'];self.assertEqual([(x['payload']['stage'],x['payload']['target_price']) for x in e],[('near',100)])
  self.send(e);self.assertEqual(plan(self.s,'stock')['events'],[])
  self.quote(99);e=plan(self.s,'stock')['events'];self.assertEqual(e[0]['payload']['stage'],'reached');self.send(e);self.assertEqual(plan(self.s,'stock')['events'],[])
 def test_each_confirmed_tier_has_own_events(self):
  self.quote(94);e=plan(self.s,'stock')['events'];self.assertEqual({(x['payload']['stage'],x['payload']['target_price']) for x in e},{('reached',100),('near',90)});self.send(e)
  self.quote(89);e=plan(self.s,'stock')['events'];self.assertEqual([(x['payload']['stage'],x['payload']['target_price']) for x in e],[('reached',90)])
 def test_near_boundary_and_rearm_buffer(self):
  self.quote(105.01);self.assertEqual(plan(self.s,'stock')['events'],[])
  self.quote(105);e=plan(self.s,'stock')['events'];self.assertEqual(len(e),1);self.send(e)
  self.quote(106);plan(self.s,'stock');self.quote(104);self.assertEqual(plan(self.s,'stock')['events'],[])
  self.quote(108);plan(self.s,'stock');self.quote(104);self.assertEqual(len(plan(self.s,'stock')['events']),1)
 def test_stale_and_archived_cannot_send(self):
  self.quote(104,(date.fromisoformat(today())-timedelta(days=1)).isoformat());self.assertEqual(plan(self.s,'stock')['events'],[])
  self.quote(104);plan(self.s,'stock')
  with self.s.db() as db:db.execute('UPDATE watchlist SET active=0 WHERE id=?',(self.wid,))
  self.assertEqual(plan(self.s,'stock')['events'],[])
 def test_enabling_near_does_not_repeat_old_reached_event(self):
  with self.s.db() as db:self.s.put_setting(db,'email_notifications',{**self.cfg,'near_target_percent':0})
  self.quote(94);e=plan(self.s,'stock')['events'];self.assertEqual(len(e),1);self.send(e)
  with self.s.db() as db:self.s.put_setting(db,'email_notifications',self.cfg)
  e=plan(self.s,'stock')['events'];self.assertEqual(len(e),1);self.assertEqual(e[0]['payload']['stage'],'near')
 def test_approach_does_not_claim_yield_condition_satisfied(self):
  with self.s.db() as db:db.execute('UPDATE watchlist SET target_yield=6 WHERE id=?',(self.wid,))
  self.quote(104);e=plan(self.s,'stock')['events'];self.assertEqual(e[0]['payload']['stage'],'near');self.assertIn('不表示已满足全部条件',e[0]['payload']['note'])
