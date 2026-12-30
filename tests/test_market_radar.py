import copy,json,math,tempfile,unittest
from datetime import datetime,timedelta,timezone
from pathlib import Path
from unittest.mock import patch
from app import Store
import market_radar as m

AT=datetime(2026,11,6,10,tzinfo=timezone.utc)

def spec(n=200):return {**m.INSTRUMENTS[0],'window':n}
def bars(n,end='2026-11-05',value=100):
 dt=datetime.fromisoformat(end)
 return [dict(date=(dt-timedelta(days=n-i-1)).date().isoformat(),close=value) for i in range(n)]

class MarketRadarTests(unittest.TestCase):
 def test_true_log_formula_and_previous_day(self):
  rows=bars(201);rows[-1]['close']=90;r=m.calculate(spec(),rows,'test','consistent',AT)
  self.assertAlmostEqual(r['ma'],99.95);self.assertAlmostEqual(r['deviation'],math.log(90/99.95)*100);self.assertAlmostEqual(r['linear_deviation'],(90/99.95-1)*100);self.assertEqual(r['previous_deviation'],0);self.assertEqual(r['sample_count'],200)
 def test_incomplete_mainland_session_and_future_excluded(self):
  s={**spec(),'currency':'CNY'};rows=bars(200)+[dict(date='2026-11-06',close=10000),dict(date='2026-11-07',close=100000)]
  r=m.calculate(s,rows,'test','qfq',datetime(2026,11,6,6,tzinfo=timezone.utc));self.assertEqual(r['quote_date'],'2026-11-05');self.assertEqual(r['ma'],100)
 def test_new_york_close_different_from_shanghai_date(self):
  self.assertEqual(m.complete_cutoff('USD',datetime(2026,11,5,20,tzinfo=timezone.utc)),'2026-11-04')
  self.assertEqual(m.complete_cutoff('USD',datetime(2026,11,5,22,tzinfo=timezone.utc)),'2026-11-05')
  self.assertEqual(m.complete_cutoff('HKD',datetime(2026,11,6,8,10,tzinfo=timezone.utc)),'2026-11-05')
 def test_insufficient_or_invalid_history_not_filled(self):
  for rows in [bars(199),bars(199)+[dict(date='2026-11-05',close=float('nan'))],bars(199)+[dict(date='2026-11-05',close=0)]]:
   with self.assertRaises(ValueError):m.calculate(spec(),rows,'test','qfq',AT)
 def test_conflicting_duplicate_is_rejected(self):
  rows=bars(200);rows.append(dict(rows[-1],close=101))
  with self.assertRaises(ValueError):m.calculate(spec(),rows,'test','qfq',AT)
 def test_reference_distance_is_percentage_points(self):
  s={**spec(2),'lower':[-10,-15,-20],'upper':[8]};last=math.exp(-.135);r=m.calculate(s,[dict(date='2026-11-04',close=2-last),dict(date='2026-11-05',close=last)],'test','qfq',AT)
  self.assertAlmostEqual(r['deviation'],-13.5);self.assertEqual(r['next_reference'],-15);self.assertAlmostEqual(r['distance_pp'],1.5)
 def test_cache_does_not_modify_assets_and_old_data_cannot_replace(self):
  with tempfile.TemporaryDirectory() as tmp:
   store=Store(Path(tmp)/'a.db');before=store.overview();s=spec(2);m.save(store,s,bars(3),'test','qfq')
   with self.assertRaises(ValueError):m.save(store,s,bars(3,end='2026-10-01'),'old','qfq')
   after=store.overview();self.assertEqual(before['positions'],after['positions']);self.assertEqual(before['ledger'],after['ledger']);self.assertEqual(before['total'],after['total'])
 def test_provider_failure_keeps_prior_result(self):
  with tempfile.TemporaryDirectory() as tmp:
   store=Store(Path(tmp)/'a.db');s=spec(2);m.save(store,s,bars(3),'existing','qfq')
   store.integrations.futu=lambda:(_ for _ in ()).throw(ValueError('unavailable'))
   def fail(url):raise ValueError('unavailable')
   m.refresh(store,fail,force=True);result=m.summary(store)['items'][0];self.assertTrue(result['available']);self.assertEqual(result['price'],100);self.assertTrue(result['error']);self.assertFalse(store.radar_running)
 def test_failed_attempt_does_not_advance_successful_summary_timestamp(self):
  with tempfile.TemporaryDirectory() as tmp:
   store=Store(Path(tmp)/'synthetic.db',seed=False);s=spec(2)
   original='2026-11-06T18:00:00+08:00';failed='2026-11-07T08:00:00+08:00'
   with patch.object(m,'now',return_value=original):m.save(store,s,bars(3),'synthetic existing','qfq')
   with patch.object(m,'INSTRUMENTS',[s]),patch.object(m,'now',return_value=failed),\
       patch.object(store.integrations,'futu',side_effect=ValueError('synthetic unavailable')):
    result=m.refresh(store,lambda url:(_ for _ in ()).throw(ValueError('synthetic offline')),force=True)
   self.assertEqual(result,[dict(key=s['key'],ok=False)])
   summary=m.summary(store)
   self.assertEqual(summary['updated_at'],original);self.assertEqual(summary['last_attempt_at'],failed)
   self.assertEqual(summary['outcome'],'failed');self.assertEqual(summary['items'][0]['quote_date'],'2026-11-05')
   with store.db() as db:
    status=store.get_settings(db)['market_radar_status']
    self.assertIsNone(status['last_success_at'])
 def test_first_failed_attempt_has_no_successful_updated_time(self):
  with tempfile.TemporaryDirectory() as tmp:
   store=Store(Path(tmp)/'synthetic.db',seed=False);s=spec(2)
   with patch.object(m,'INSTRUMENTS',[s]),patch.object(store.integrations,'futu',side_effect=ValueError('synthetic unavailable')):
    m.refresh(store,lambda url:(_ for _ in ()).throw(ValueError('synthetic offline')),force=True)
   summary=m.summary(store)
   self.assertIsNone(summary['updated_at']);self.assertFalse(summary['items'][0]['available'])
 def test_fixed_morning_window_is_after_us_core_close_in_summer_and_winter(self):
  shanghai=timezone(timedelta(hours=8))
  self.assertEqual(m.complete_cutoff('USD',datetime(2026,7,7,8,tzinfo=shanghai)),'2026-07-06')
  self.assertEqual(m.complete_cutoff('USD',datetime(2026,11,10,8,tzinfo=shanghai)),'2026-11-09')
  # A night-time Beijing fetch still excludes the unfinished US session.
  self.assertEqual(m.complete_cutoff('USD',datetime(2026,7,7,22,30,tzinfo=shanghai)),'2026-07-06')
  self.assertEqual(m.complete_cutoff('USD',datetime(2026,11,10,22,30,tzinfo=shanghai)),'2026-11-09')
