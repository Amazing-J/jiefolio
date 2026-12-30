import tempfile,unittest,time
from pathlib import Path
from unittest.mock import patch
from app import Store,today
from connectors import ConnectorError,futu_code
class Frame:
 def __init__(self,rows):self.rows=rows
 def to_dict(self,orient):return self.rows
class Context:
 def __init__(self):self.calls=[];self.closed=False
 def get_market_snapshot(self,codes):
  self.calls.append(codes)
  return 0,Frame([dict(code=c,last_price=100,update_time=today()+' 10:00:00',equity_valid=False) for c in codes])
 def close(self):self.closed=True
class FutuQuoteCacheTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.s=Store(Path(self.tmp.name)/'a.db',seed=False);self.m=self.s.integrations;self.m.save('futu',{});self.m.sources({'stock_source':'futu'})
 def tearDown(self):self.tmp.cleanup()
 def test_batch_is_reused_for_quotes_and_profile_snapshots(self):
  ctx=Context()
  with patch.object(self.m,'futu_context',return_value=ctx):
   result=self.m.prime_stock_quotes(['ORBT','VOO','9990.HK','9990.HK']);self.assertEqual(result['cached'],3);self.assertEqual(len(ctx.calls),2)
   self.assertEqual(self.m.quote('stock','VOO',lambda _:self.fail('Yahoo must not be used'))[0],100)
   self.m.profile('9990.HK',lambda _:self.fail('Yahoo must not be used'))
  self.assertEqual(len(ctx.calls),2);self.assertTrue(ctx.closed)
 def test_hk_batches_never_exceed_twenty_and_markets_are_separate(self):
  ctx=Context();symbols=[str(n)+'.HK' for n in range(1,44)]+['VOO']
  with patch.object(self.m,'futu_context',return_value=ctx):self.m.prime_stock_quotes(symbols)
  self.assertTrue(all(len(c)<=20 and len({x.split('.')[0] for x in c})==1 for c in ctx.calls));self.assertEqual(len(ctx.calls),4)
 def test_invalid_or_foreign_quote_is_not_cached(self):
  with self.assertRaises(ConnectorError):self.m._cache_futu_snapshot('VOO',dict(code='US.ORBT',last_price=100,update_time=today()))
  with self.assertRaises(ValueError):self.m._cache_futu_snapshot('VOO',dict(code='US.VOO',last_price=0,update_time=today()))
  with self.assertRaises(ValueError):self.m._cache_futu_snapshot('VOO',dict(code='US.VOO',last_price=100,update_time='2999-01-01'))
  self.assertNotIn(('futu_snapshot','VOO'),self.m.cache)
 def test_expired_snapshot_requires_new_read(self):
  self.m.cache[('futu_snapshot','VOO')]=(time.time()-61,dict(code='US.VOO',last_price=99,update_time=today()))
  ctx=Context()
  with patch.object(self.m,'futu_context',return_value=ctx):self.assertEqual(self.m.quote('stock','VOO',lambda _:None)[0],100)
  self.assertEqual(len(ctx.calls),1)
 def test_default_provider_is_not_silently_changed(self):
  with self.s.db() as db:self.s.put_setting(db,'stock_source','yahoo')
  with patch.object(self.m,'futu_context',side_effect=AssertionError('no access')):
   self.assertEqual(self.m.prime_stock_quotes(['VOO'])['cached'],0);self.assertEqual(self.m.quote('stock','VOO',lambda _:('Yahoo',)),('Yahoo',))
