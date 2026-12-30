"""Month-end collection checklist; no screenshot implies confirmed data or a cash flow."""
import base64,hashlib,json,re,uuid,math
from datetime import date,datetime,timedelta
from portfolio_tools import today,now,month_id,TZ,valuation_gap


def can_close_position(position):
 asset_class=position.get('asset_class')
 if position.get('account_sync_provider') or position.get('legacy_summary') or asset_class in ('cash','restricted','liability'):
  return False
 # Older, individually tracked amount-only products still have the snapshot flag.
 if position.get('amount_only'):
  return True
 return not position.get('is_snapshot') and (asset_class in ('equity','money_market','short_bond','bond','multi_asset','wealth')
                                             or position.get('provider')=='fund_nav')


def init_schema(db):
 db.execute('CREATE TABLE IF NOT EXISTS collection_drafts(month TEXT PRIMARY KEY,payload TEXT NOT NULL,updated_at TEXT NOT NULL)')
 db.execute('CREATE TABLE IF NOT EXISTS collection_uploads(id TEXT PRIMARY KEY,month TEXT NOT NULL,account_id TEXT NOT NULL,mime TEXT NOT NULL,data TEXT NOT NULL,created_at TEXT NOT NULL)')


def digest(value):return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False).encode()).hexdigest()


class PreviewStale(ValueError):
 """A submitted final preview no longer describes the ledger."""


def _clock(value, *, local=False):
 """Only THS phone timestamps may omit the timezone. Never display raw responses."""
 if not isinstance(value,str) or not re.match(r'^\d{4}-\d\d-\d\d[T ]\d\d:\d\d',value):return None
 try:
  stamp=datetime.fromisoformat(value.replace('Z','+00:00'))
  if stamp.tzinfo is None:
   return stamp.replace(tzinfo=TZ) if local else None
  return stamp.astimezone(TZ)
 except (ValueError,OverflowError):return None


def _applied_snapshot(link,positions,owners,at,rate,*,daily_check=None):
 """Match the applied payload to the actual linked rows, never to the latest preview."""
 try:
  payload=json.loads(link['payload'])
  if hashlib.sha256(json.dumps(payload,sort_keys=True,allow_nan=False).encode()).hexdigest()!=link['fingerprint']:return {}
  if link['provider']=='snaptrade' and payload.get('managed_link')!=link['managed_link']:return {}
  if link['provider']=='snaptrade' and daily_check is not None:
   # Replay both books under the same tolerance used when applying them.
   from schwab_integration import reconcile
   if ('daily_recheck' not in payload
       or daily_check.get('reconciliation_difference_native')!=payload.get('reconciliation_difference_native')):return {}
   reconcile(payload,rate,daily=True)
   # Replay orders all source and request clocks through the second read.
   # Bind that endpoint to the persisted update and the current ledger clock.
   end=_clock(payload['daily_recheck'][1]['read_at'])
   if not end or not at or end>at or end!=_clock(daily_check.get('read_at')):return {}
  elif link['provider'] in ('tos','schwab','futu','snaptrade'):
   from connectors import broker_reconciliation
   broker_reconciliation(link['provider'],payload,rate)
  read=_clock(link['as_of'])
  if (not at or not read or read>at+timedelta(seconds=5 if link['provider']=='tos' else 0)
      or payload.get('external_id')!=link['external_id'] or payload.get('as_of')!=link['as_of']
      or payload.get('complete') is not True or not payload.get('positions')):return {}
  rows={p['id']:p for p in positions if p.get('account_sync_provider')==link['provider']}
  if len(rows)!=len(payload['positions']) or len(owners)!=len(rows):return {}
  for item in payload['positions']:
   p=rows.pop(owners[item['key']])
   if any(item[k]!=p[k] for k in ('symbol','currency','quantity','price','quote_date')):return {}
   if p.get('is_snapshot') or p['provider']!=item['provider']:return {}
   if not item['symbol'] and p['asset_class']!=item['asset_class']:return {}
   if link['provider'] in ('tos','schwab','futu','snaptrade') and item['symbol'] and p['asset_class'] in ('cash','liability'):return {}
   if link['provider']=='snaptrade':
    from schwab_integration import CASH_SOURCE
    if p.get('quote_source')!=(item.get('quote_source') if item['symbol'] else CASH_SOURCE):return {}
  evidence=dict(read_at=read.isoformat())
  if link['provider']=='snaptrade':
   evidence=dict(positions_as_of=payload['positions_as_of'],balances_as_of=payload['balances_as_of'])
  if link['provider']=='ths_ledger':
   upload=_clock(payload.get('uploaded_at'),local=True)
   if upload and upload<=read:evidence['uploaded_at']=upload.isoformat()
  return evidence
 except (KeyError,TypeError,ValueError,AttributeError,ArithmeticError):return {}


def _desktop_check(desktop,link,evidence,at):
 request=desktop.get('request_id')
 if link and (desktop.get('enabled') is not True or desktop.get('account_id')!=link['account_id'] or
               desktop.get('client_account_id')!=link['external_id']):
  return 'unverified','请核对嘉信客户端账户关联'
 if request and request==desktop.get('failed_request_id'):
  return 'failed','Mac 本次读取失败，已保留上次持仓'
 if request and request!=desktop.get('completed_request_id'):
  return 'requested','等待 Mac 返回本次持仓'
 success=_clock(desktop.get('last_success'))
 observed=_clock(desktop.get('last_observed_at'))
 # Initial legacy pairings had no issue time. Where known, require a matching
 # post-request observation even if a whole-second receipt lost its fraction.
 if 'requested_at' in desktop:
  requested=_clock(desktop['requested_at'])
  if (not requested or not success or not observed or requested>at or observed<requested
      or (success<requested and desktop['last_success']!=requested.replace(microsecond=0).isoformat())):
   return 'unverified','尚未核实嘉信持仓，请核对 Mac 回报'
 if (link and request and not desktop.get('last_error') and evidence and success and observed
     and success<=at and observed<=success+timedelta(seconds=5)
     and desktop.get('last_snapshot')==link['last_snapshot'] and observed==_clock(evidence['read_at'])):
  return 'verified',''
 return 'unverified','尚未核实嘉信持仓，请核对 Mac 回报'


def broker_status(store,live):
 """Use only active bindings in this ledger. Private binding data stays out of responses."""
 settings=live['settings']
 desktop=settings.get('legacy_binding_tos',{})
 at=_clock(live['as_of'])
 statuses,bindings={},{}
 with store.db() as db:
  links=db.execute("""SELECT l.*,s.as_of,s.payload,s.fingerprint,s.provider AS evidence_provider,s.external_id AS scope FROM account_links l
      JOIN accounts a ON a.id=l.account_id
      LEFT JOIN external_snapshots s ON s.id=l.last_snapshot
      AND ((s.provider=l.provider AND s.external_id=l.external_id)
           OR (l.provider='tos' AND s.provider='snaptrade'))
      WHERE l.auto_apply=1 AND l.provider IN ('ths_ledger','futu','schwab','tos')""").fetchall()
  for link in links:
   aid,provider=link['account_id'],link['provider']
   owners=dict(db.execute("""SELECT l.instrument_key,p.id FROM position_links l
       JOIN positions p ON p.id=l.position_id AND p.account_id=? AND p.active=1
       WHERE l.provider=? AND l.external_id=?""",(aid,provider,link['external_id'])))
   bindings[aid]=(provider,link['external_id'],owners)
   ps=[p for p in live['positions'] if p['account_id']==aid]
   sync_providers={p['id']:p.get('account_sync_provider') for p in ps}
   raw_ps=[{**dict(r),'account_sync_provider':sync_providers.get(r['id'])}
           for r in db.execute("SELECT * FROM positions WHERE account_id=? AND active=1",(aid,))]
   daily_check=None
   if link['evidence_provider']=='snaptrade':
    from schwab_integration import _account, _digest, active_receipt_binding
    account=_account(store,db)
    check=settings.get('broker_account_updates',{}).get(aid,{})
    provider='snaptrade'
    bindings[aid]+= (provider,link['scope'])
    if (not account or account['account_id']!=aid or account['tos']!=link['external_id']
        or account['snapshot']!=link['last_snapshot'] or account['device']!=desktop.get('device_id')
        or check.get('snapshot')!=link['last_snapshot'] or check.get('scope')!=link['scope']
        or desktop.get('applied_snaptrade')!=link['last_snapshot']
        or desktop.get('account_id')!=aid or desktop.get('client_account_id')!=link['external_id']
        or desktop.get('enabled') is not True or not active_receipt_binding(store,db,account,link['scope'])):
     statuses[aid]=dict(provider=provider,outcome='unverified',error='请核对嘉信只读账户关联')
     continue
    if not at or any(not (stamp:=_clock(check[key])) or stamp>at for key in
                     ('applied_at','verified_at','checked_read_at','last_attempt_at') if key in check):
     statuses[aid]=dict(provider=provider,outcome='unverified',error='嘉信读取时间异常，请重新同步核对')
     continue
    link=dict(link,provider=provider,external_id=link['scope'],managed_link=_digest([aid,account['tos']]))
    if check.get('daily_recheck'):
     positions,balances,received=(_clock(check.get(k)) for k in ('positions_as_of','balances_as_of','read_at'))
     if (check['daily_recheck'] is not True or check.get('outcome') not in ('updated','unchanged') or check.get('error')
         or not positions or not balances or not received or max(positions,balances)>received
         or positions.date()!=balances.date() or abs(positions-balances)>timedelta(seconds=300)):
      statuses[aid]=dict(provider=provider,outcome='unverified',error='嘉信复读记录未通过月结核验，请对照账单核对')
      continue
     daily_check=check
   evidence=_applied_snapshot(link,raw_ps,owners,at,lambda curr:store.rate(db,curr),daily_check=daily_check)
   if provider=='snaptrade' and evidence:
    received=_clock(check.get('read_at'))
    request=desktop.get('request_id')
    if (not received or received<_clock(link['as_of']) or received>at
        or check.get('positions_as_of')!=evidence['positions_as_of']
        or check.get('balances_as_of')!=evidence['balances_as_of']):
     evidence={}
    else:evidence.update(read_at=received.isoformat())
    if request and request!=desktop.get('completed_request_id'):
     failed=request==desktop.get('failed_request_id')
     statuses[aid]=dict(provider=provider,outcome='failed' if failed else 'requested',
                        error='Mac 本次读取失败，已保留上次持仓' if failed else '等待 Mac 核对嘉信持仓',**evidence)
     continue
   outcome='unverified'
   error='缺少与本账户持仓一致的已接管快照'
   if provider=='tos':
    outcome,error=_desktop_check(desktop,link,evidence,at)
    from schwab_integration import personal_error
    failed=personal_error(store,db,aid)
    if failed:outcome,error='unverified',failed
   else:
    check=settings.get('broker_account_updates',{}).get(aid,{})
    if check.get('provider')==provider and check.get('account_id')==aid:
     result=check.get('outcome')
     success=_clock(check.get('last_success_at'))
     if result in ('missing','failed','unverified'):
      outcome=result
      error={'missing':'本次未返回关联账户，余额待核对','failed':'账户读取失败，已保留上次记录',
             'unverified':'本次快照未通过核验'}[result]
     elif (result in ('updated','unchanged') and not check.get('error') and evidence and success and
           check.get('as_of')==link['as_of'] and success<=at and
           _clock(evidence['read_at'])<=success):
      if provider=='ths_ledger' and not evidence.get('uploaded_at'):
       error='手机账本上传时间缺失或异常，请核对上传记录'
      else:outcome,error='verified',''
   statuses[aid]=dict(provider=provider,outcome=outcome,error=error,**evidence)
 # A newly paired Mac can still be waiting for the first applied snapshot.
 aid=desktop.get('account_id')
 if desktop.get('enabled') and aid not in statuses and any(a['id']==aid for a in live['accounts']):
  outcome,error=_desktop_check(desktop,None,{},at)
  statuses[aid]=dict(provider='tos',outcome=outcome,error=error)
 return statuses,bindings


def _account_signature(month,account,positions,removed,status,binding):
 rows=[]
 for p in sorted(positions,key=lambda p:p['id']):
  row={k:p.get(k) for k in ('id','quantity','currency','cost_basis','asset_class','name','provider','quote_status','sync_error')}
  if status:
   row.update({k:p.get(k) for k in ('symbol','quote_symbol','account_sync_provider','employer_grant','is_snapshot','quote_source')})
  if p['provider']=='manual':
   row['price']=p['price']
   # Cash dates are generated locally on each broker read. Only a matched,
   # verified cash row may omit that label from the structural confirmation.
   if not (status and status['outcome']=='verified' and p.get('account_sync_provider')==status['provider']
           and p['asset_class']=='cash' and not p.get('symbol') and p.get('quote_status')=='broker'):
    row['date']=p['quote_date']
  rows.append(row)
 data=dict(currency=account['currency'],positions=rows,removed=[p['id'] for p in removed])
 if status:
  data.update(version=2,month=month,account_id=account['id'],binding=binding,
              provider=status['provider'],outcome=status['outcome'],error=status['error'])
 return digest(data)


def _collection_sync(sync):
 """Broker failures may contain external account identifiers in the upstream text."""
 if not sync:return sync
 results=[]
 for row in sync.get('results',[]):
  if row.get('provider') in ('ths_ledger','futu','schwab','tos','snaptrade') and row.get('error'):
   row=dict(row,error='账户同步异常，请核对关联账户')
  results.append(row)
 return dict(sync,results=results)


def _display_position(row):
 # Each historical row carries its own ownership, even after unlinking.
 if row.get('account_sync_provider') and row.get('sync_error') and not row.get('missing_fx') and not row.get('missing_price'):
  row=dict(row,sync_error='账户同步异常，请核对关联账户')
 if row.get('previous'):
  row=dict(row,previous=_display_position(row['previous']))
 return row


def _display_details(details):
 result=details.copy()
 for key in ('positions','removed'):
  if key in details:
   result[key]=[_display_position(p) for p in details[key]]
 return result


def final_preview(store,month,live,draft,uploads,closed,statuses):
 """Bind both HTTP previews to the same projected closing report.

 Omit request/render clocks and previously saved versions. Valuation dates,
 sources, errors, cash-flow evidence and explicit confirmations are material.
 """
 report=store.tools.monthly_report(month,live_state=live)
 financial={k:live[k] for k in ('accounts','positions','ledger','total','exposure_allocation','fx')}
 financial['payroll']=draft.get('payroll',{})
 if statuses:
  report['broker_status']=financial['broker_status']=statuses
 stable={k:v for k,v in report.items() if k not in ('generated_at','version','end_details')}
 rows=[{k:v for k,v in p.items() if k!='updated_at'} for p in live['positions']]
 checks={k:{f:v.get(f) for f in ('signature','method')} for k,v in draft.get('accounts',{}).items()}
 fingerprint=digest(dict(report=stable,state={**financial,'positions':rows},
     verified=live['settings']['cashflows_verified'],categories=live['categories'],
     accounts=checks,flows=(draft.get('flows') or {}).get('signature'),
     notes=draft.get('notes',''),closed_positions=closed,uploads=sorted(u['id'] for u in uploads)))
 return dict(live=live,report=report,financial=financial,preview_digest=fingerprint)


def monthly_preview(store,month,archive_id=None):
 if archive_id or month!=today()[:7]:
  report=store.tools.monthly_report(month,archive_id)
 else:
  prepared={}
  state=_load(store,month,prepared=prepared)
  if not prepared:
   gap=valuation_gap([p for account in state['accounts'] for p in account['positions']])
   if not gap and state['validation']:gap=state['validation'][0]
   if gap:
    # Let readers select prior archives, without issuing a live report or
    # a digest that could be used to confirm a partial month.
    return dict(month=month,available=False,verified=False,valuation_complete=False,
                reason=gap,end_total=None,residual=None,period_return=None,preview_digest=None)
   raise ValueError('估值资料不完整，请核对本月持仓')
  report=dict(prepared['report'],preview_digest=state['preview_digest'])
 if 'end_details' in report:
  report=dict(report,end_details=_display_details(report['end_details']))
 return report


def legacy_state(store,report,month):
 """Normalize imported account-only rows without inventing a product-level baseline."""
 detail=report.get('end_details',{});positions=[]
 with store.db() as db:names={r['id']:dict(r) for r in db.execute('SELECT id,name,currency FROM accounts')}
 for raw in detail.get('positions',[]):
  p=raw.copy();summary=str(p.get('id','')).startswith('xlsx-') or 'source_cell' in p
  p.setdefault('quantity',1);p.setdefault('price',0)
  for k,v in dict(provider='manual',quote_date=report.get('snapshot_date',month+'-01'),quote_source='历史导入',quote_status='amount' if summary else 'manual',sync_error='',cost_basis=None,exposure_label='历史账户汇总' if summary else '',is_snapshot=summary,amount_only=summary,native_value=p['quantity']*p['price'],account=names.get(p['account_id'],{}).get('name','历史账户')).items():p.setdefault(k,v)
  p['legacy_summary']=summary;positions.append(p)
 ids={p['account_id'] for p in positions}
 return dict(accounts=[names[i] for i in ids if i in names],positions=positions,ledger=report.get('cashflows',[]),total=report.get('end_total'),exposure_allocation=detail.get('exposure_allocation',{}))


def template(store,month):
 """The latest confirmed node wins; legacy archives remain explicitly unconfirmed references."""
 with store.db() as db:
  rows=db.execute('SELECT month,payload FROM collection_drafts WHERE month<? ORDER BY month DESC',(month,)).fetchall()
  for row in rows:
   saves=json.loads(row['payload']).get('saves',[])
   node=next((x for x in reversed(saves) if x.get('state')),None)
   if node:return dict(month=row['month'],date=node['snapshot_date'],source='已确认月度节点',**node['state'])
  row=db.execute('SELECT month,snapshot_date,payload FROM monthly_archives WHERE month<? ORDER BY month DESC,version DESC LIMIT 1',(month,)).fetchone()
 if row:
  report=json.loads(row['payload'])
  return dict(month=row['month'],date=row['snapshot_date'],source='历史估值参考（未经本流程确认）',**legacy_state(store,report,row['month']))
 return dict(month=None,date=None,source='首次建账',positions=[],accounts=[],total=None)


def status(store):
 with store.db() as db:
  rows=db.execute('SELECT month,payload FROM collection_drafts ORDER BY month DESC').fetchall()
 last=next((r['month'] for r in rows if json.loads(r['payload']).get('saves')),None)
 with store.db() as db:legacy=db.execute('SELECT COUNT(*) FROM monthly_archives').fetchone()[0]
 current=next((json.loads(r['payload']) for r in rows if r['month']==today()[:7]),{})
 return dict(onboarding=not last and not legacy,last_confirmed_month=last,month=today()[:7],saved=bool(current.get('saves')),started=bool(current.get('template')))


def payroll_input(value,month):
 if not isinstance(value,dict):raise ValueError('收入明细格式无效')
 def amount(key,row=value):
  raw=row.get(key)
  if raw is None or raw=='':return None
  if isinstance(raw,bool):raise ValueError('金额不能是布尔值')
  try:n=float(raw)
  except (TypeError,ValueError):raise ValueError('请输入有效的收入金额或股数')
  if not math.isfinite(n) or n<0 or n>1e14:raise ValueError('收入金额或股数必须是有限的非负数')
  return n
 def day(raw):
  if not raw:return ''
  try:d=date.fromisoformat(str(raw)).isoformat()
  except ValueError:raise ValueError('请输入有效的发放日期')
  if not d.startswith(month) or d>today():raise ValueError('发放日期应在本月且不能晚于今天')
  return d
 scope=value.get('net_scope','combined')
 if scope not in ('combined','salary_only'):raise ValueError('请选择到手金额是否包含长期现金')
 basis=value.get('long_cash_basis','unknown')
 if basis not in ('gross','net','unknown'):raise ValueError('请选择长期现金的税前／税后口径')
 result=dict(currency='CNY',gross_salary=amount('gross_salary'),net_salary=amount('net_salary'),long_cash=amount('long_cash'),net_scope=scope,long_cash_basis=basis,payment_date=day(value.get('payment_date')),stock_grants=[])
 if scope=='combined' and basis=='net' and result['net_salary'] is not None and result['long_cash'] is not None and result['long_cash']>result['net_salary']:raise ValueError('税后长期现金不能大于包含它的总到账金额')
 grants=value.get('stock_grants',[])
 if not isinstance(grants,list) or len(grants)>30:raise ValueError('股票归属明细最多30项')
 for row in grants:
  if not isinstance(row,dict):raise ValueError('股票归属明细格式无效')
  symbol=str(row.get('symbol','')).strip().upper()
  qty=amount('quantity',row);vested=day(row.get('date'));curr=row.get('currency','HKD')
  if not symbol or len(symbol)>40 or not re.fullmatch(r'[A-Z0-9.^_/-]+',symbol):raise ValueError('请填写有效的归属股票代码（如ORBT、9990.HK）')
  if not qty or not vested:raise ValueError('股票归属需填写正数股数和本月发放日期')
  if curr not in ('CNY','HKD','USD'):raise ValueError('股票归属估值币种无效')
  result['stock_grants'].append(dict(symbol=symbol,quantity=qty,date=vested,currency=curr,vested_value=amount('vested_value',row)))
 return result


def payroll_summary(payroll):
 net=payroll.get('net_salary');cash=payroll.get('long_cash');scope=payroll.get('net_scope','combined');basis=payroll.get('long_cash_basis','unknown')
 total=net if scope=='combined' else (round(net+cash,2) if net is not None and cash is not None and (cash==0 or basis=='net') else None)
 return dict(cash_received=total,currency='CNY',includes_long_cash=scope=='combined',stock_grants_count=len(payroll.get('stock_grants',[])),note='股票归属单独记录，不计入工资到账现金；本表不会自动修改余额、持仓或生成流水。')


def load(store,month=None,*,prepared=None):
 """Project only the response. Draft templates and freeze inputs retain the original evidence."""
 state=_load(store,month,prepared=prepared)
 state.pop('draft')
 state['accounts']=[_display_details(a) for a in state['accounts']]
 state['baseline']=_display_details(state['baseline'])
 return state


def _previous_balance(baseline,aid,rows):
 """Only the frozen template can establish the previous balance of this account."""
 if not baseline.get('date'):return None,'first'
 if rows:
  if any(p.get('base_value') is None for p in rows):return None,'incomplete'
  return sum(p['base_value'] for p in rows),'known'
 statuses=baseline.get('broker_status') or {}
 if aid in statuses:
  status=statuses[aid] or {}
  if status.get('outcome')!='verified' or status.get('error'):return None,'unverified'
 elif not any(a['id']==aid for a in baseline.get('accounts',[])):
  return None,'absent'
 return 0,'known'


def recent_verified(status,as_of):
 if not status or status.get('outcome')!='verified' or status.get('error'):return False
 at=_clock(as_of)
 keys=['read_at']
 if status.get('provider')=='ths_ledger':keys.append('uploaded_at')
 if status.get('provider')=='snaptrade':keys+=['positions_as_of','balances_as_of']
 return bool(at and all((ts:=_clock(status.get(k))) and timedelta(0)<=at-ts<=timedelta(days=3) for k in keys))


def quick_editable(p):
 return bool(p.get('provider')=='manual' and not p.get('account_sync_provider') and p.get('quantity')==1
             and (p.get('amount_only') or not p.get('symbol') and p.get('asset_class')!='equity')
             and p.get('base_value') is not None and not p.get('sync_error'))


def _load(store,month=None,*,prepared=None):
 month=month_id(month or today()[:7]);editable=month==today()[:7]
 with store.db() as db:
  row=db.execute('SELECT payload FROM collection_drafts WHERE month=?',(month,)).fetchone()
  uploads=[dict(r) for r in db.execute('SELECT id,account_id,mime,created_at FROM collection_uploads WHERE month=? ORDER BY created_at',(month,))]
 draft=json.loads(row[0]) if row else dict(accounts={},notes='',flows=None,saves=[])
 baseline=draft.get('template') or template(store,month)
 closed=draft.get('closed_positions',{}) if editable else {}
 bindings={}
 if editable:
  with store.lock:
   s=store.overview()
   statuses,bindings=broker_status(store,s)
 else:
  saved=next((x for x in reversed(draft.get('saves',[])) if x.get('state')),None)
  if saved:
   s=saved['state'];closed=saved.get('closed_positions',{})
  else:
   with store.db() as db:r=db.execute('SELECT payload FROM monthly_archives WHERE month=? ORDER BY version DESC LIMIT 1',(month,)).fetchone()
   report=json.loads(r[0]) if r else {}
   s=legacy_state(store,report,month)
 before={p['id']:p for p in baseline.get('positions',[])}
 current={p['id']:p for p in s.get('positions',[])}
 account_map={a['id']:a for a in baseline.get('accounts',[])+s.get('accounts',[])}
 for p in list(before.values())+list(current.values()):
  account_map.setdefault(p['account_id'],dict(id=p['account_id'],name=p.get('account','历史账户'),currency=p.get('currency','CNY')))
 if not editable:statuses=s.get('broker_status',{})
 # Frozen nodes retain their own explicit confirmations, including older signatures.
 checks=draft if editable else saved or {}
 accounts=[]
 for a in account_map.values():
  ps=[p.copy() for p in current.values() if p['account_id']==a['id']]
  prior=[p for p in before.values() if p['account_id']==a['id']]
  for p in ps:
   old=before.get(p['id']);p['previous']=old
   p['can_close']=editable and can_close_position(p)
   p['quick_editable']=editable and quick_editable(p)
   p['change']=('unknown' if any(x.get('legacy_summary') for x in prior) else 'new') if not old else 'changed' if any(p.get(k)!=old.get(k) for k in ('quantity','cost_basis','currency')) or (p.get('provider')=='manual' and p.get('price')!=old.get('price')) else 'same'
  removed={p['id']:p for p in prior if p['id'] not in current and not p.get('legacy_summary')}
  for pid,position in closed.items():
   if position['account_id']==a['id'] and pid not in current:
    removed[pid]={**removed.get(pid,position),'closed_at':position['closed_at'],'previous':removed.get(pid)}
  removed=list(removed.values())
  status=statuses.get(a['id'])
  confirmed=checks.get('accounts',{}).get(a['id'],{})
  signature=(_account_signature(month,a,ps,removed,status,bindings.get(a['id'])) if editable
             else confirmed.get('signature',''))
  # The sum of no returned rows must not assert an observed zero balance.
  unknown=not ps and status and status.get('outcome')!='verified'
  value=None if unknown or any(p.get('base_value') is None for p in ps) else sum(p['base_value'] for p in ps)
  previous,previous_status=_previous_balance(baseline,a['id'],prior)
  accounts.append(dict(id=a['id'],name=a['name'],currency=a['currency'],value=value,previous_value=previous,
       previous_value_status=previous_status,summary_only=any(p.get('legacy_summary') for p in prior),signature=signature,
       confirmed=confirmed.get('signature')==signature,confirmed_at=confirmed.get('at'),method=confirmed.get('method'),
       positions=ps,removed=removed,uploads=[u for u in uploads if u['account_id']==a['id']],
       need='自动行情只更新价格；账户同步才会更新股数。请核对本账户全部持仓、现金及增减仓。'))
  if status:accounts[-1]['broker_status']=status
  if editable:
   allowed=bool(status and status['outcome']=='verified' and ps and all(
       p.get('account_sync_provider')==status['provider'] and not p.get('sync_error') and
       p.get('quote_status')=='broker' for p in ps))
   accounts[-1]['automatic_allowed']=allowed
   # Derive the precheck without a write on GET. A revoked or changed
   # confirmation always requires a human before a second freeze.
   if (allowed and not confirmed and not draft.get('manual_review',{}).get(a['id'])
       and not removed and recent_verified(status,s['as_of']) and value is not None):
    accounts[-1].update(confirmed=True,method='automatic',prechecked=True,confirmed_at=status['read_at'])
    draft.setdefault('accounts',{})[a['id']]=dict(signature=signature,at=status['read_at'],method='automatic',prechecked=True)
   if confirmed.get('method')=='automatic' and (not allowed or confirmed.get('prechecked') and not recent_verified(status,s['as_of'])):
    accounts[-1]['confirmed']=False
   if confirmed.get('prechecked') and accounts[-1]['confirmed']:accounts[-1]['prechecked']=True
   if status:
    # Diagnostic clocks belong only to this response, never the signed evidence.
    account=accounts[-1]
    at=_clock(s['as_of'])
    ages={key:(at-ts).total_seconds() for key in ('read_at','uploaded_at','positions_as_of','balances_as_of')
          if at and (ts:=_clock(status.get(key)))}
    account['precheck_ages_seconds']=ages
    update=s['settings'].get('broker_account_updates',{}).get(a['id'],{})
    checked=_clock(update.get('verified_at') or update.get('last_success_at'))
    if (at and checked and checked<=at and update.get('account_id')==a['id']
        and update.get('provider')==status['provider']):
     account['last_verified_at']=checked.isoformat()
    if not account.get('prechecked'):
     if status['outcome']!='verified':reason='unverified'
     elif value is None:reason='missing_valuation'
     elif any(not p.get('account_sync_provider') for p in ps):reason='mixed_manual'
     elif not allowed:reason='incomplete_coverage'
     elif removed:reason='removed'
     elif ages.get('uploaded_at',0)>259200:reason='upload_stale'
     elif not recent_verified(status,s['as_of']):reason='snapshot_stale'
     elif confirmed:reason='confirmed' if account['confirmed'] else 'changed'
     else:reason='manual_review'
     account['precheck_reason']=reason
 entries=[e for e in s.get('ledger',[]) if e['date'].startswith(month)]
 payroll=draft.get('payroll',{}) if editable else s.get('payroll',{})
 flow_signature=digest(dict(entries=entries,payroll=payroll)) if payroll else digest(entries)
 # Reconfirm native changes without inserting synthetic balance movements.
 # Historical drafts retain their original ledger-only signature.
 holdings=sorted((p['id'],p['currency'],p['quantity'],p['asset_class'],None if p.get('symbol') else p['price'])
                 for p in s.get('positions',[]) if p.get('account_sync_provider') in ('ths_ledger','snaptrade','futu'))
 flows=checks.get('flows') or {}
 # Replay the frozen evidence, including pre-versioned saves from both
 # formats. A new signed native book must never fall back to ledger alone.
 if holdings and (editable or checks.get('native_flows') or flows.get('signature')!=flow_signature):
  flow_signature=digest([flow_signature,holdings])
 flow_checked=flows.get('signature')==flow_signature
 missing=[a['name'] for a in accounts if not a['confirmed']]
 if not flow_checked:missing.append('本月收支与归属核对')
 validation=[]
 if editable:
  for p in current.values():
   fx=s['fx'].get(p['currency'])
   if p.get('missing_fx') or not fx or not fx.get('rate') or fx.get('as_of','')>today():validation.append(p['name']+'缺少有效汇率')
   if p.get('missing_price'):validation.append(p['name']+'缺少有效报价，待估值')
   if (p.get('quote_date') or '')>today():validation.append(p['name']+'估值日期在未来')
 preview_digest=estimate=None
 if editable and s.get('valuation_complete') is False and not validation:
  validation.append(s.get('valuation_warning') or '含未完成估值，请更新后核对')
 if editable and s.get('total') is not None and s.get('valuation_complete') is not False and month==s['as_of'][:7]:
  preview=final_preview(store,month,s,draft,uploads,closed,statuses)
  from annual_review import freeze_estimate
  estimate=freeze_estimate(store,s,payroll,entries)
  preview['preview_digest']=digest([preview['preview_digest'],estimate])
  preview_digest=preview['preview_digest']
  if prepared is not None:prepared.update(preview)
 return dict(month=month,editable=editable,estimate=estimate,upcoming_events=s.get('steward',{}).get('upcoming_events',[]),preview_digest=preview_digest,accounts=accounts,completed=sum(a['confirmed'] for a in accounts),required=len(accounts),flow_checked=flow_checked,flow_signature=flow_signature,payroll=payroll,payroll_summary=payroll_summary(payroll),notes=draft.get('notes',''),saves=[{k:v for k,v in x.items() if k not in ('state','fingerprint','closed_positions')} for x in draft.get('saves',[])],ready=bool(accounts) and not missing and not validation,missing=missing,validation=validation,ledger=entries,total=s.get('total'),allocation=s.get('exposure_allocation',{}),baseline=baseline,started=bool(draft.get('template')),first_setup=baseline['date'] is None,sync=_collection_sync(s.get('sync',{})),draft=draft)


def update(store,data,*,interactive=False):
 # Freeze cannot race an automated quote/account sync; all database writers also use store.lock.
 freeze=data.get('action')=='freeze'
 if freeze and not store.sync_lock.acquire(blocking=False):raise ValueError('自动更新尚未完成，请等待后重新核对持仓')
 try:return _update(store,data,interactive)
 finally:
  if freeze:store.sync_lock.release()


def _update(store,data,interactive):
 month=month_id(data.get('month') or today()[:7])
 if month!=today()[:7]:raise ValueError('本入口只更新当前月份；历史记录请查看冻结快照，不用今天余额回填')
 action=data.get('action')
 with store.lock,store.db() as db:
  db.execute('BEGIN IMMEDIATE')
  prepared={}
  state=_load(store,month,prepared=prepared);draft=state.pop('draft')
  draft.setdefault('template',state['baseline'])
  if action=='start':pass
  elif action=='quick_amounts':
   amounts=data.get('amounts')
   if not isinstance(amounts,dict) or not amounts:raise ValueError('请填写本期金额')
   eligible={p['id']:(a,p) for a in state['accounts'] for p in a['positions'] if p['quick_editable']}
   for ident,amount in amounts.items():
    if ident not in eligible:raise ValueError('该持仓不支持快捷录入')
    a,p=eligible[ident]
    if store.managed_holding(db,p):raise ValueError('券商同步持仓不能手动更新金额')
    if data.get('signatures',{}).get(a['id'])!=a['signature']:raise ValueError('持仓已变化，请重新核对')
    if isinstance(amount,bool) or not isinstance(amount,(float,int)) or not 0<=amount<=1e9:
     raise ValueError('请填写有效的本期金额')
    if amount==0 and p['asset_class'] not in ('cash','liability','restricted'):
     raise ValueError('已赎回产品请使用清仓操作')
    db.execute("UPDATE positions SET price=?,quote_date=?,quote_source=?,updated_at=? WHERE id=? AND active=1",
               (amount,today(),'月末手动核对',now(),ident))
    change=(amount-p['price'])*store.rate(db,p['currency'])*(-1 if p['asset_class']=='liability' else 1)
    if change:store.adjustment(db,change,'月末手动金额校正（非投资收益）',ident)
    draft.setdefault('accounts',{}).pop(a['id'],None)
   draft['flows']=None
  elif action=='close_position':
   if data.get('confirmed') is not True:raise ValueError('请确认该持仓已经全部卖出或赎回')
   account=next((a for a in state['accounts'] if a['id']==data.get('account_id')),None)
   if not account or data.get('signature')!=account['signature']:raise ValueError('账户持仓已变化，请重新加载后再标记清仓')
   position=next((p for p in account['positions'] if p['id']==data.get('position_id')),None)
   if not position or not position['can_close']:raise ValueError('请核对持仓来源。自动接管的持仓需通过券商同步更新。')
   store.remove_position(position['id'],db,note='本月更新：已标记清仓，成交与现金待按账单核对')
   closed={k:position[k] for k in ('id','account_id','name','symbol','currency','asset_class','amount_only','quantity','native_value','identity')}
   draft.setdefault('closed_positions',{})[position['id']]={**closed,'closed_at':now()}
   draft.setdefault('accounts',{}).pop(account['id'],None)
   draft['flows']=None
  elif action=='account':
   account=next((a for a in state['accounts'] if a['id']==data.get('account_id')),None)
   if not account:raise ValueError('账户不存在')
   if data.get('confirmed'):
    if data.get('signature')!=account['signature']:raise ValueError('持仓已变化，请重新查看后确认')
    method=data.get('method')
    if method not in ('updated','unchanged','automatic'):raise ValueError('请选择已更新、本月无变化或已核对自动同步')
    if method=='automatic' and not account['automatic_allowed']:
     raise ValueError('自动数据未覆盖全部持仓或尚未核验，请对照账单后选择手动核对')
    draft.setdefault('accounts',{})[account['id']]=dict(signature=account['signature'],at=now(),method=method)
   else:
    draft.setdefault('accounts',{}).pop(account['id'],None)
    draft.setdefault('manual_review',{})[account['id']]=True
  elif action=='payroll':
   payroll=payroll_input(data.get('payroll'),month)
   if payroll!=draft.get('payroll'):draft['flows']=None
   grant_key=lambda p:[(g.get('symbol'),g.get('quantity'),g.get('date')) for g in p.get('stock_grants',[])]
   previous_payroll=draft.get('payroll',{})
   if grant_key(payroll)!=grant_key(previous_payroll):
    symbols={g['symbol'] for g in payroll['stock_grants']+previous_payroll.get('stock_grants',[])}
    affected={a['id'] for a in state['accounts'] if any(symbols.intersection({str(p.get('symbol','')).upper(),str(p.get('quote_symbol','')).upper()}) for p in a['positions'])}
    if not affected:affected={a['id'] for a in state['accounts']}
    for aid in affected:
     draft.setdefault('accounts',{}).pop(aid,None)
     draft.setdefault('manual_review',{})[aid]=True
   draft['payroll']=payroll
  elif action=='notes':draft['notes']=str(data.get('notes',''))[:10000]
  elif action=='flows':
   if data.get('confirmed') and data.get('signature')!=state['flow_signature']:raise ValueError('本月流水已变化，请重新核对')
   draft['flows']=dict(signature=state['flow_signature'],at=now()) if data.get('confirmed') else None
  elif action=='freeze':
   fingerprint=state['preview_digest']
   if (interactive or 'preview_digest' in data) and (not fingerprint or data.get('preview_digest')!=fingerprint):
    raise PreviewStale('终稿核对尚未完成或估值已变化，请刷新并重新查看终稿后确认')
   if not state['ready']:raise ValueError('尚未完成：'+'、'.join(state['missing']+state['validation']))
   if data.get('confirmed') is not True:raise ValueError('请确认按本次收集结果保存快照')
   if not fingerprint:raise PreviewStale('估值日期已变化，请刷新并重新查看终稿后确认')
   closed=draft.get('closed_positions',{})
   saves=draft.setdefault('saves',[])
   if not saves or saves[-1].get('fingerprint')!=fingerprint:
    report=prepared['report']
    store.save_snapshot(db,prepared['live'],report['snapshot_date'])
    confirmation=dict(at=now(),accounts=len(state['accounts']),flow_checked=True,notes=draft.get('notes',''),
                      payroll=draft.get('payroll',{}),preview_digest=fingerprint)
    ident=store.tools.archive(month,confirmation=confirmation,db=db,report=report)
    saves.append(dict(id=ident,created_at=now(),snapshot_date=report['snapshot_date'],notes=draft.get('notes',''),
                      accounts=draft.get('accounts',{}).copy(),flows=draft.get('flows'),native_flows=True,
                      uploads=[u['id'] for a in state['accounts'] for u in a['uploads']],
                      state=prepared['financial'],fingerprint=fingerprint,closed_positions=closed))
  else:raise ValueError('无效月末收集操作')
  db.execute('INSERT OR REPLACE INTO collection_drafts VALUES(?,?,?)',(month,json.dumps(draft,ensure_ascii=False),now()))
 return load(store,month)


def upload(store,data):
 month=month_id(data.get('month') or today()[:7])
 if month!=today()[:7]:raise ValueError('截图只能添加到当前月份')
 account=data.get('account_id');state=load(store,month)
 if account not in {a['id'] for a in state['accounts']}:raise ValueError('请先选择有效账户')
 value=str(data.get('image',''));match=re.fullmatch(r'data:(image/(?:png|jpeg|webp));base64,([A-Za-z0-9+/=\r\n]+)',value)
 if not match:raise ValueError('仅支持PNG、JPEG、WebP截图')
 try:raw=base64.b64decode(match[2],validate=True)
 except Exception:raise ValueError('图片编码无效')
 if len(raw)>6_000_000:raise ValueError('单张图片请小于6MB')
 mime=match[1];valid=raw.startswith(b'\x89PNG\r\n\x1a\n') if mime=='image/png' else raw.startswith(b'\xff\xd8\xff') if mime=='image/jpeg' else raw[:4]==b'RIFF' and raw[8:12]==b'WEBP'
 if not valid:raise ValueError('图片内容与类型不符')
 ident=uuid.uuid4().hex
 with store.db() as db:db.execute('INSERT INTO collection_uploads VALUES(?,?,?,?,?,?)',(ident,month,account,mime,base64.b64encode(raw).decode(),now()))
 return dict(id=ident)


def image(store,ident):
 if not re.fullmatch('[0-9a-f]{32}',ident):raise ValueError('截图不存在')
 with store.db() as db:row=db.execute('SELECT mime,data FROM collection_uploads WHERE id=?',(ident,)).fetchone()
 if not row:raise ValueError('截图不存在')
 return base64.b64decode(row[1]),row[0]
