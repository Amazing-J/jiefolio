"""Generate synthetic browser-test data without loading or updating the user's ledger."""
import json,sys,tempfile
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app import Store,today
import collection_workflow
with tempfile.TemporaryDirectory() as tmp:
 store=Store(Path(tmp)/'fixture.db',seed=False)
 with store.db() as db:
  db.execute('insert into fx values(?,?,?,?,?)',('CNY',1,today(),'fixture',''))
  db.execute('insert into fx values(?,?,?,?,?)',('USD',7,today(),'fixture',''))
 for i in range(55):
  store.save_position(dict(account='模拟账户',name=f'模拟指数{i}',symbol=f'TEST{i}',currency='CNY',quantity=100,price=10+i,cost_basis=100*((12+i) if i%2==0 else (8+i)),provider='yahoo',asset_class='equity',strategy='index',quote_date=today()))
 for i in range(35):
  store.tools.save_watch(dict(name=f'模拟自选{i}',symbol=f'WATCH{i}',provider='yahoo',currency='CNY',asset_class='equity',strategy='direct',region='CN',investment_style='dividend'))
 for symbol,name,price,cost in [('ORBT','星环虚构公司',100,220),('TSLA','特斯拉',250,200),('VOO','VOO',600,620),('QQQM','QQQM',240,220),('GOOG','GOOG',300,290)]:
  store.save_position(dict(account='模拟账户',name=name,symbol=symbol,currency='USD',quantity=2,price=price,cost_basis=cost*2,provider='manual',asset_class='equity',strategy='direct' if symbol in ('ORBT','TSLA') else 'index',region='US',quote_date=today()))
 for name,cls,strategy,value in [('银行理财','wealth','other',400000),('现金','cash','other',60000),('短债','short_bond','other',60000),('长债基金','bond','other',20000),('综合债券','bond','other',15000),('标普500基金','equity','index',80000),('纳斯达克100基金','equity','index',70000),('模拟个股','equity','direct',160000),('主动权益','equity','active',10000),('投顾组合','multi_asset','other',50000),('黄金基金','other','other',5000),('公积金','restricted','other',130000)]:
  store.save_position(dict(account='模拟账户',name=name,currency='CNY',quantity=1,price=value,provider='manual',asset_class=cls,strategy=strategy,region='CN',quote_date=today()))
 from datetime import date,timedelta
 for day in range(84,0,-7):
  dt=(date.fromisoformat(today())-timedelta(days=day)).isoformat();store.capture(dt)
  with store.db() as db:db.execute('UPDATE snapshots SET total=total-? WHERE date=?',(day*720,dt))
 with store.db() as db:
  for key,dev in [('sp500',-8),('nasdaq100',2)]:
   db.execute('INSERT INTO market_radar_cache VALUES(?,?,?,?)',(key,json.dumps(dict(quote_date=today(),source='模拟行情',price=100,ma=110,deviation=dev)),today(),''))
 store.settings({'wealth_policy':{'annual_return_goal_percent':10},'allocation_profile':{'max_drawdown_percent':20,'monthly_expenses_cny':1000,'near_term_need_cny':0}})
 store.capture();state=store.overview();state['collection_status']['onboarding']=False
 Path(sys.argv[1] if len(sys.argv)>1 else 'refresh-fixture.json').write_text(json.dumps(dict(state=state,watchlist={'items':store.tools.watches()},collection=collection_workflow.load(store)),ensure_ascii=False))
