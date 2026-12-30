import copy,json,tempfile,unittest
from pathlib import Path
from product_identity import identity
from app import Store,today

class ProductIdentityTests(unittest.TestCase):
 def test_stock_symbol_is_authoritative_and_raw_data_unchanged(self):
  p=dict(name='星环虚构公司 · 美股ADS',symbol='ORBT',account='中银国际',asset_class='equity',strategy='direct',currency='USD',quantity=220,price=100,cost_basis=0)
  before=copy.deepcopy(p);i=identity(p)
  self.assertIsNone(i['brand']);self.assertIn('星环虚构公司',i['display_name']);self.assertTrue(i['logo'].startswith('/logos/'));self.assertEqual(before,p)
 def test_fund_manager_does_not_get_underlying_company_logo(self):
  for name,key in [('摩根标普500指数(QDII)A','jpmorgan'),('建信纳斯达克100指数(QDII)A','ccbfund'),('景顺长城纳斯达克科技市值加权ETF联接(QDII)A','invescogw'),('长城短债A（在途）','greatwall')]:
   p=dict(name=name,symbol='',account='支付宝',asset_class='equity',strategy='index')
   i=identity(p);self.assertIsNone(i['brand']);self.assertNotIn('在途',i['display_name'])
 def test_unknown_security_uses_type_icon_not_similar_company(self):
  i=identity(dict(name='示例概念基金',symbol='UNRELATED',account='独立账户',asset_class='equity',strategy='direct'))
  self.assertIsNone(i['brand']);self.assertEqual(i['logo'],'/logos/generic-stock.svg')
 def test_icons_exist_and_do_not_depend_on_third_party_requests(self):
  root=Path(__file__).resolve().parents[1]/'static/logos'
  self.assertEqual(len(list(root.iterdir())),6)
  for kind in ['cash','fund','stock','bank','restricted','liability']:self.assertTrue((root/f'generic-{kind}.svg').is_file())
 def test_enrichment_does_not_change_holdings_cost_or_history(self):
  with tempfile.TemporaryDirectory() as t:
   s=Store(Path(t)/'a.db',seed=False)
   with s.db() as db:db.execute('insert into fx values(?,?,?,?,?)',('CNY',1,today(),'fixture',''))
   ident=s.save_position(dict(account='测试账户',name='VOO',symbol='VOO',currency='CNY',quantity=2,price=100,cost_basis=190,asset_class='equity',strategy='index',provider='manual',quote_date=today()))
   with s.db() as db:before=[tuple(r) for r in db.execute('select * from positions')]
   p=s.overview()['positions'][0];self.assertIsNone(p['identity']['brand']);self.assertEqual(p['cost_basis'],190);self.assertEqual(p['cost_profit'],10)
   with s.db() as db:self.assertEqual(before,[tuple(r) for r in db.execute('select * from positions')])
