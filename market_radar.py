"""Long-term trend context from consistent adjusted, completed daily ETF bars."""
import json,math,threading,urllib.parse
from datetime import datetime,timedelta,timezone
from zoneinfo import ZoneInfo
from portfolio_tools import now,today

INSTRUMENTS=[
 dict(key='sp500',name='标普500',symbol='VOO',code='US.VOO',currency='USD',window=200,core=True,lower=[-10,-12],upper=[12],group='sp500'),
 dict(key='nasdaq',name='纳斯达克100',symbol='QQQ',code='US.QQQ',currency='USD',window=200,core=True,lower=[-10,-12],upper=[15],group='nasdaq100'),
 dict(key='hsi',name='恒生指数',symbol='2800.HK',code='HK.02800',currency='HKD',window=250,core=True,lower=[],upper=[],group=None),
 dict(key='hstech',name='恒生科技',symbol='3033.HK',code='HK.03033',currency='HKD',window=250,core=True,lower=[],upper=[],group=None),
 dict(key='csi300',name='沪深300',symbol='510300.SS',code='SH.510300',currency='CNY',window=250,core=True,lower=[-10,-15,-20],upper=[8],group=None),
 dict(key='dividend',name='中证红利',symbol='515080.SS',code='SH.515080',currency='CNY',window=250,core=True,lower=[-10,-12],upper=[10],group=None),
 dict(key='csi500',name='中证500',symbol='510500.SS',code='SH.510500',currency='CNY',window=250,core=False,lower=[-15,-20],upper=[15],group=None),
 dict(key='csi1000',name='中证1000',symbol='512100.SS',code='SH.512100',currency='CNY',window=250,core=False,lower=[-15,-20],upper=[18],group=None),
 dict(key='csi2000',name='中证2000',symbol='159531.SZ',code='SZ.159531',currency='CNY',window=250,core=False,lower=[-10,-12,-15],upper=[15],group=None),
 dict(key='chinext',name='创业板',symbol='159915.SZ',code='SZ.159915',currency='CNY',window=250,core=False,lower=[-20,-25,-30],upper=[30,40],group=None)]


def init_schema(db):
 db.execute('CREATE TABLE IF NOT EXISTS market_radar_cache(key TEXT PRIMARY KEY,data TEXT NOT NULL,updated_at TEXT NOT NULL,error TEXT NOT NULL DEFAULT "")')


def complete_cutoff(currency,at=None):
 at=at or datetime.now(timezone.utc)
 if at.tzinfo is None:raise ValueError('计算时刻必须含时区')
 local=at.astimezone(ZoneInfo('America/New_York') if currency=='USD' else ZoneInfo('Asia/Shanghai'))
 # Conservative close cutoffs also avoid including an unfinished bar on early-close days.
 close=(16,15) if currency in ('USD','HKD') else (15,10)
 return local.date().isoformat() if (local.hour,local.minute)>=close else (local.date()-timedelta(days=1)).isoformat()


def calculate(spec,bars,source,adjustment,at=None):
 cutoff=complete_cutoff(spec['currency'],at);valid={}
 for bar in bars:
  dt=str(bar.get('date') or bar.get('time') or bar.get('time_key') or '')[:10]
  try:datetime.strptime(dt,'%Y-%m-%d')
  except ValueError:continue
  if dt>cutoff:continue
  try:price=float(bar['close'])
  except (TypeError,ValueError,KeyError):continue
  if not math.isfinite(price) or price<=0:continue
  if dt in valid and abs(valid[dt]-price)>1e-9:raise ValueError('同一交易日有冲突收盘价，未计算')
  valid[dt]=price
 points=sorted(valid.items());n=spec['window']
 if len(points)<n:raise ValueError(f'只有{len(points)}个有效已收盘交易日，需要至少{n}个；未填充缺失数据')
 tail=points[-n:];px=tail[-1][1];ma=sum(x[1] for x in tail)/n;dev=math.log(px/ma)*100
 previous=math.log(points[-2][1]/(sum(v for d,v in points[-n-1:-1])/n))*100 if len(points)>n else None
 below=[x for x in spec['lower'] if x<dev];above=[x for x in spec['upper'] if x>dev]
 nxt=max(below) if dev<0 and below else min(above) if dev>=0 and above else None
 zone='明显低于均线' if dev<=-20 else '低于均线' if dev< -5 else '接近均线' if dev<=5 else '高于均线' if dev<10 else '明显高于均线'
 return dict(price=px,ma=ma,deviation=dev,linear_deviation=(px/ma-1)*100,previous_deviation=previous,change_1d=None if previous is None else dev-previous,quote_date=tail[-1][0],sample_start=tail[0][0],sample_count=n,available_bars=len(points),source=source,adjustment=adjustment,zone=zone,next_reference=nxt,distance_pp=None if nxt is None else abs(dev-nxt),fetched_at=now())


def save(store,spec,bars,source,adjustment):
 result=calculate(spec,bars,source,adjustment)
 with store.db() as db:
  old=db.execute('SELECT data FROM market_radar_cache WHERE key=?',(spec['key'],)).fetchone()
  if old and json.loads(old[0]).get('quote_date','')>result['quote_date']:raise ValueError('新数据日期更旧，保留较新结果')
  db.execute('INSERT OR REPLACE INTO market_radar_cache VALUES(?,?,?,?)',(spec['key'],json.dumps(result,ensure_ascii=False),now(),''))
 return result


def summary(store,state=None):
 state=store.overview() if state is None else state
 with store.db() as db:cached={r['key']:dict(r) for r in db.execute('SELECT * FROM market_radar_cache')}
 result=[]
 for spec in INSTRUMENTS:
  raw=cached.get(spec['key']);data=json.loads(raw['data']) if raw else {};date_=data.get('quote_date');age=(datetime.fromisoformat(today()).date()-datetime.fromisoformat(date_).date()).days if date_ else None
  value=state['exposure_allocation']['values'].get(spec['group'],0) if spec['group'] else sum(p['base_value'] for p in state['positions'] if (p.get('quote_symbol') or p.get('symbol'))==spec['symbol'] or (spec['key']=='hstech' and '恒生科技' in p['name'] and p['strategy']=='index'))
  result.append({**spec,**data,'available':bool(data),'error':raw['error'] if raw else '', 'stale':age is None or age>5,'age_days':age,'related_value':value,'related_weight':value/state['exposure_allocation']['total'] if state['exposure_allocation']['total'] else 0})
 with store.db() as db:
  status=store.get_settings(db).get('market_radar_status',{})
 status=status if isinstance(status,dict) else {}
 return dict(items=result,running=getattr(store,'radar_running',False),formula='100 × ln(前复权日收盘价 / 最近N个已收盘交易日的简单均线)',method='ETF代理，非指数点位；各标的使用各自市场收盘日期，不混用盘中报价。',reference_note='观察线源自用户截图，不是经验证的买卖策略；港股未擅自补设观察线。',updated_at=max((r['updated_at'] for r in cached.values() if r['updated_at'] and json.loads(r['data'])),default=None),last_attempt_at=status.get('last_attempt_at'),outcome=status.get('outcome'))


def yahoo_history(spec,fetcher):
 errors=[]
 for host in ('query1.finance.yahoo.com','query2.finance.yahoo.com'):
  try:
   data=fetcher(f'https://{host}/v8/finance/chart/{urllib.parse.quote(spec["symbol"],safe="")}?range=2y&interval=1d&events=div%2Csplits')['chart']['result'][0]
   if data['meta']['currency']!=spec['currency']:raise ValueError('行情币种与标的不同')
   values=data['indicators']['adjclose'][0]['adjclose'];stamps=data['timestamp'];offset=timezone(timedelta(seconds=data['meta'].get('gmtoffset',0)))
   return [dict(date=datetime.fromtimestamp(ts,timezone.utc).astimezone(offset).date().isoformat(),close=v) for ts,v in zip(stamps,values)]
  except Exception as exc:errors.append(str(exc)[:150])
 raise ValueError('Yahoo历史暂不可用：'+errors[-1])


def refresh(store,fetcher,force=False):
 lock=getattr(store,'radar_lock',None)
 if lock is None:store.radar_lock=threading.Lock();lock=store.radar_lock
 if not lock.acquire(blocking=False):return
 store.radar_running=True;ctx=None;results=[]
 try:
  with store.db() as db:
   current={r['key']:dict(r) for r in db.execute('SELECT * FROM market_radar_cache')}
  due=[]
  for spec in INSTRUMENTS:
   old=current.get(spec['key']);payload=json.loads(old['data']) if old else {}
   recent=old and not old['error'] and old['updated_at'] and (datetime.fromisoformat(now())-datetime.fromisoformat(old['updated_at'])).total_seconds()<3600
   if not force and recent:continue
   # One fetch after each market's completed day is sufficient; no repeated history requests intraday.
   if not force and payload.get('quote_date')==complete_cutoff(spec['currency']):continue
   due.append(spec)
  if not due:return []
  used=[];remaining=0;sdk=None
  try:
   sdk=store.integrations.futu();ctx=store.integrations.futu_context()
   ret,quota=ctx.get_history_kl_quota(get_detail=True)
   if ret!=0 or len(quota)<2:raise ValueError('无法确认富途历史额度')
   remaining=int(quota[1]);used=[r.get('code') for r in quota[2]] if len(quota)>2 and isinstance(quota[2],list) else []
  except Exception:
   if ctx:ctx.close();ctx=None
  for spec in due:
   errors=[]
   if ctx is not None and (spec['code'] in used or remaining>0):
    try:
     ret,frame,page=ctx.request_history_kline(spec['code'],start=(datetime.fromisoformat(today()).date()-timedelta(days=730)).isoformat(),end=today(),ktype=sdk.KLType.K_DAY,autype=sdk.AuType.QFQ,max_count=600)
     if ret!=0:raise ValueError(str(frame)[:180])
     if spec['code'] not in used:remaining-=1;used.append(spec['code'])
     save(store,spec,frame.to_dict('records'),'富途 OpenAPI · 历史日K','前复权QFQ');results.append(dict(key=spec['key'],ok=True));continue
    except Exception as exc:errors.append('富途：'+str(exc)[:150])
   try:
    save(store,spec,yahoo_history(spec,fetcher),'Yahoo Finance · 历史日线（非官方接入）','同源调整收盘价adjclose');results.append(dict(key=spec['key'],ok=True));continue
   except Exception as exc:errors.append(str(exc)[:200])
   with store.db() as db:
    old=db.execute('SELECT data,updated_at FROM market_radar_cache WHERE key=?',(spec['key'],)).fetchone()
    # Failed transport is an attempt, never a new successful-data timestamp.
    db.execute('INSERT OR REPLACE INTO market_radar_cache VALUES(?,?,?,?)',(spec['key'],old['data'] if old else '{}',old['updated_at'] if old else '','；'.join(errors)[:500]))
   results.append(dict(key=spec['key'],ok=False))
  return results
 finally:
  try:
   if ctx:ctx.close()
  finally:
   store.radar_results=results;store.radar_running=False;lock.release()
   if results:
    with store.db() as db:
     previous=store.get_settings(db).get('market_radar_status',{})
     previous=previous if isinstance(previous,dict) else {}
     failed=any(row.get('ok') is False for row in results)
     status=dict(last_attempt_at=now(),last_success_at=previous.get('last_success_at'),
                 outcome='partial' if failed and any(row.get('ok') is True for row in results) else 'failed' if failed else 'success',results=results)
     if not failed:status['last_success_at']=status['last_attempt_at']
     store.put_setting(db,'market_radar_status',status)
