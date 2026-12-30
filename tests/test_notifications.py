import json,tempfile,unittest
from pathlib import Path
from datetime import date,timedelta
from app import Store,today
from dividend_discovery import _watch_context
from notification_center import plan,pending,transition,status

class NotificationTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.s=Store(Path(self.tmp.name)/'test.db',seed=False)
  self.wid=self.s.tools.save_watch(dict(name='测试观察',symbol='600001.SS',currency='CNY',provider='yahoo',asset_class='equity',strategy='direct',investment_style='dividend',target_price=100))
  with self.s.db() as db:self.s.put_setting(db,'email_notifications',dict(enabled=True,recipient='me@example.invalid',stock_enabled=True,monthly_enabled=True))
  self.profile(90)
 def tearDown(self):self.tmp.cleanup()
 def profile(self,price,dt=None,**changes):
  p=dict(price=price,quote_date=dt or today(),currency='CNY',source='Yahoo Finance · 派息',quote_source='Yahoo Finance · 行情',
         ttm_dividend=5,ttm_as_of=dt or today(),history_complete=True)
  p.update(changes)
  with self.s.db() as db:db.execute('INSERT OR REPLACE INTO market_profiles VALUES(?,?,?,?,?,?)',('yahoo','600001.SS','CNY',json.dumps(p),today(),''))
 def test_missing_or_mismatched_dividends_never_satisfy_a_joint_condition(self):
  with self.s.db() as db:db.execute('UPDATE watchlist SET target_yield=5 WHERE id=?',(self.wid,))
  for changes in (dict(history_complete=False),dict(ttm_as_of='2020-01-01'),dict(ttm_as_of='2999-01-01'),
                  dict(split_warning=True),dict(history_error='unavailable'),dict(quote_source='富途 OpenAPI')):
   with self.subTest(changes=changes):
    self.profile(90,**changes)
    watch=self.s.tools.watches()[0]
    row=dict(symbol=watch['symbol'],currency=watch['currency'],quote={})
    _watch_context(row,watch)
    self.assertEqual(watch['condition'],'unknown')
    self.assertEqual(row['target_status']['condition'],'unknown')
    self.assertIsNone(row['target_status']['entry_price'])
    self.assertEqual(plan(self.s,'stock')['events'],[])
  self.profile(90)
  events=plan(self.s,'stock')['events']
  self.assertEqual(len(events),1)
  self.assertAlmostEqual(events[0]['payload']['ttm_yield'],5/90)
  self.profile(90,history_complete=False)
  self.assertEqual(plan(self.s,'stock')['events'],[])
 def test_price_only_still_works_without_dividend_history_but_requires_a_valid_quote(self):
  for changes in (dict(currency='USD'),dict(symbol='600002.SS'),dict(price_basis='QFQ'),
                  dict(price_basis='前复权'),dict(source=None,quote_source=None)):
   with self.subTest(changes=changes):
    self.profile(90,**changes)
    self.assertEqual(plan(self.s,'stock')['events'],[])
  self.profile(90,ttm_dividend=None,history_complete=False)
  event,=plan(self.s,'stock')['events']
  self.assertEqual(event['payload']['price'],90)
  self.assertIsNone(event['payload']['ttm_yield'])
  self.assertIsNone(event['payload']['ttm_as_of'])
 def test_cny_fund_net_asset_value_uses_fund_identity(self):
  fund=self.s.tools.save_watch(dict(name='测试基金',symbol='110011',currency='CNY',provider='fund_nav',
                                   asset_class='bond',strategy='active',target_price=1.1))
  with self.s.db() as db:
   profile=dict(symbol='110011',price=1.03,quote_date=today(),currency='CNY',quote_source='基金净值合成样例')
   db.execute('INSERT INTO market_profiles VALUES(?,?,?,?,?,?)',('fund_nav','110011','CNY',json.dumps(profile),today(),''))
  event=next(e for e in plan(self.s,'stock')['events'] if e['payload']['watch_id']==fund)
  self.assertEqual(event['payload']['price'],1.03)
 def test_continuously_reached_is_sent_only_once(self):
  first=plan(self.s,'stock')['events'];self.assertEqual(len(first),1);ids=[first[0]['id']]
  transition(self.s,'claim',ids);transition(self.s,'ack',ids,message_id='gmail-1');self.assertEqual(plan(self.s,'stock')['events'],[])
  self.assertEqual(status(self.s)['events'][0]['status'],'sent')
 def test_queued_plan_refreshes_quote_and_drops_unverified_dividend_evidence(self):
  first,=plan(self.s,'stock')['events']
  self.assertIsNotNone(first['payload']['ttm_yield'])
  self.profile(85,history_complete=False)
  latest,=plan(self.s,'stock')['events']
  self.assertEqual(latest['id'],first['id'])
  self.assertEqual(latest['payload']['price'],85)
  self.assertIsNone(latest['payload']['ttm_yield'])
  self.assertIsNone(latest['payload']['ttm_as_of'])
 def test_price_buffer_and_reentry(self):
  e=plan(self.s,'stock')['events'][0];transition(self.s,'claim',[e['id']]);transition(self.s,'ack',[e['id']],message_id='gmail-1')
  self.profile(101);plan(self.s,'stock');self.profile(90);self.assertEqual(plan(self.s,'stock')['events'],[])
  self.profile(103);plan(self.s,'stock');self.profile(90);self.assertEqual(len(plan(self.s,'stock')['events']),1)
 def test_stale_data_neither_sends_nor_rearms(self):
  dt=(date.fromisoformat(today())-timedelta(days=1)).isoformat();self.profile(90,dt);self.assertEqual(plan(self.s,'stock')['events'],[])
  self.profile(90);plan(self.s,'stock');self.profile(90,dt);self.assertEqual(plan(self.s,'stock')['events'],[])
 def test_recovered_condition_cancels_unsent_email(self):
  plan(self.s,'stock');self.profile(110);self.assertEqual(plan(self.s,'stock')['events'],[]);self.assertEqual(status(self.s)['events'][0]['status'],'cancelled')
 def test_changed_target_cancels_old_queue(self):
  old=plan(self.s,'stock')['events'][0]
  with self.s.db() as db:db.execute('UPDATE watchlist SET target_price=95 WHERE id=?',(self.wid,))
  new=plan(self.s,'stock')['events'];self.assertEqual(len(new),1);self.assertNotEqual(old['id'],new[0]['id'])
 def test_duplicate_claim_and_uncertain_result_never_resend(self):
  e=plan(self.s,'stock')['events'][0];ids=[e['id']];transition(self.s,'claim',ids)
  with self.assertRaises(ValueError):transition(self.s,'claim',ids)
  transition(self.s,'uncertain',ids,error='timeout');self.assertEqual(plan(self.s,'stock')['events'],[])
 def test_ack_requires_actual_delivery_id(self):
  e=plan(self.s,'stock')['events'][0];ids=[e['id']];transition(self.s,'claim',ids)
  with self.assertRaises(ValueError):transition(self.s,'ack',ids)
  transition(self.s,'ack',ids,message_id='one');transition(self.s,'ack',ids,message_id='one')
  with self.assertRaises(ValueError):transition(self.s,'ack',ids,message_id='other')
 def test_monthly_requires_calendar_and_deduplicates(self):
  with self.assertRaises(ValueError):plan(self.s,'monthly')
  e=plan(self.s,'monthly',True)['events'];self.assertEqual(len(e),1);ids=[e[0]['id']];transition(self.s,'claim',ids);transition(self.s,'ack',ids,message_id='month')
  self.assertEqual(plan(self.s,'monthly',True)['events'],[])
 def test_pause_no_new_sends(self):
  with self.s.db() as db:self.s.put_setting(db,'email_notifications',dict(enabled=False,recipient='me@example.invalid',stock_enabled=True,monthly_enabled=True))
  self.assertFalse(plan(self.s,'stock')['enabled']);self.assertEqual(pending(self.s),[])
 def test_notifications_do_not_change_financial_data(self):
  before=self.s.overview();plan(self.s,'stock');plan(self.s,'monthly',True);after=self.s.overview()
  self.assertEqual(before['positions'],after['positions']);self.assertEqual(before['ledger'],after['ledger']);self.assertEqual(before['total'],after['total'])
