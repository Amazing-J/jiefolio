"""Small, deterministic decision aid. No price forecast, trade, or inferred fund holdings."""
from datetime import date,datetime,timedelta,timezone
from decimal import Decimal,ROUND_DOWN
import math
import market_calendar
from connectors import canonical, BROKER_REUSE_PREFIX, UNIFIED_MARKET_PREFIX, stock_valuation_key
from desktop_observations import TOS_PRICE_SOURCE
from exposure import KNOWN_INDEX_ETFS,LABELS,LEVERAGED

DEFAULT_POLICY=dict(cash_floor_cny=None,cash_management_floor_cny=None,drift_band_pp=None,single_issuer_limit_percent=None,annual_return_goal_percent=None,confirmed=False)


def _valuation_stale(p,at):
 """Use exchange sessions for market quotes and calendar days for manual and account marks."""
 if p.get('quote_status')=='stale':return True
 try:quoted=date.fromisoformat(p.get('quote_date'))
 except (ValueError,TypeError):return True
 day=at.date() if isinstance(at,datetime) else at
 age=(day-quoted).days
 if age<0:return True
 if (p.get('account_sync_provider') or p.get('provider','manual'))=='manual':return age>35
 if p.get('provider')=='fund_nav':return age>5
 if stock_valuation_key(p):
  return market_calendar.stale_mark(p['currency'],quoted,at)
 return age>4


def asset_update_summary(state,connections=(),record_updates=None,*,cached_profiles=None,profile_misses=frozenset()):
 """Read-only provenance of existing timestamps; no inferred portfolio-wide success.

 ``as_of`` is only the validation clock. Connection checks, desktop observations,
 quote sessions and manual valuation dates retain their different meanings.
 """
 tz=timezone(timedelta(hours=8))
 def stamp(value):
  if not isinstance(value,str) or 'T' not in value:return None
  try:
   result=datetime.fromisoformat(value.replace('Z','+00:00'))
   return result.astimezone(tz) if result.tzinfo is not None else None
  except (ValueError,TypeError,OverflowError):return None
 at=stamp(state.get('as_of')) or datetime.now(tz)
 def timestamp(value):
  result=stamp(value)
  return result.isoformat(timespec='seconds') if result and result<=at else None
 def day(value):
  if not isinstance(value,str):return None
  try:result=date.fromisoformat(value)
  except (ValueError,TypeError):return None
  return result.isoformat() if result<=at.date() else None
 def latest(values):return max((v for v in values if v),default=None)
 def range_fields(rows,key,values):
  rows[key+'_min']=min(values,default=None);rows[key+'_max']=max(values,default=None)
 labels={'manual':'手动金额','tos':'嘉信桌面持仓','futu':'富途账户快照','schwab':'嘉信账户快照','snaptrade':'嘉信 · SnapTrade Personal',
         'ths_ledger':'同花顺账本同步','hithink':'同花顺金融数据',
         'yahoo':'股票行情','fund_nav':'基金净值'}
 settings=state.get('settings',{});positions=state.get('positions',[])
 checks={r['provider']:r for r in connections}
 sources={};all_dates={'quote_date':[],'manual_date':[],'broker_snapshot_date':[]}
 coverage=dict(total=len(positions),automatic=0,manual=0,valid_quote_dates=0,
               valid_manual_dates=0,valid_broker_snapshot_dates=0,missing_dates=0,errors=0,stale=0,pending=0)
 for p in positions:
  provider=p.get('account_sync_provider') or p.get('provider','manual')
  manual=provider=='manual'
  qsrc=str(p.get('quote_source') or '')
  is_broker_reuse=qsrc.startswith(BROKER_REUSE_PREFIX)
  is_unified_market=qsrc.startswith(UNIFIED_MARKET_PREFIX)
  own_account_sync=bool(p.get('account_sync_provider'))
  snapshot=bool((is_broker_reuse and not own_account_sync)
                or (own_account_sync and not is_broker_reuse and not is_unified_market
                    and (provider!='tos' or p.get('asset_class')=='cash'
                         or p.get('amount_only') or p.get('quote_source')==TOS_PRICE_SOURCE)))
  key=(p.get('account_id'),provider)
  if key not in sources:
   sources[key]=dict(account_id=p.get('account_id'),account=p.get('account',''),provider=provider,affected_position_ids=[],
    label=labels.get(provider,provider),mode='manual' if manual else 'account_sync' if p.get('account_sync_provider') else 'quote',
    position_count=0,reconciliation_only=False,errors=0,stale=0,pending=False,
    last_record_update_at=None,last_sync_attempt_at=None,last_successful_sync_at=None,
    last_observed_at=None,last_read_at=None,cache_modified_at=None,last_seen=None,
    last_connection_check_at=timestamp(checks.get(provider,{}).get('last_sync')),error='',
    _dates={'quote_date':[],'manual_date':[],'broker_snapshot_date':[]})
  source=sources[key];source['position_count']+=1
  if p.get("market_checked_at"):
   source['market_checked_at']=latest([source.get('market_checked_at'),timestamp(p['market_checked_at'])])
  source['last_record_update_at']=latest([source['last_record_update_at'],timestamp(p.get('updated_at'))])
  coverage['manual' if manual else 'automatic']+=1
  kind='manual_date' if manual else 'broker_snapshot_date' if snapshot else 'quote_date'
  dt=day(p.get('quote_date'))
  observed=timestamp(p.get('broker_observed_at'))
  if snapshot and provider=='tos' and not observed:
   bridge=settings.get('legacy_binding_tos',{})
   if isinstance(bridge,dict) and bridge.get('account_id')==p.get('account_id'):
    observed=timestamp(bridge.get('last_observed_at'))
  if snapshot:
   if observed:
    if p.get('symbol') and dt:
     source['_dates'].setdefault('market_reference_date',[]).append(dt)
    dt=observed[:10]
  if dt:
   source['_dates'][kind].append(dt);all_dates[kind].append(dt)
   coverage[{'quote_date':'valid_quote_dates','manual_date':'valid_manual_dates','broker_snapshot_date':'valid_broker_snapshot_dates'}[kind]]+=1
  else:coverage['missing_dates']+=1
  stale=not p.get('missing_price') and _valuation_stale(p,at)
  if stale:source['stale']+=1;coverage['stale']+=1
  pending=bool(p.get('missing_price') or p.get('is_snapshot') and not p.get('amount_only'))
  if pending:source['pending']=True;coverage['pending']+=1
  if p.get('missing_price'):
   source['missing_price']=True
  elif p.get('sync_error'):
   source['errors']+=1;coverage['errors']+=1;source['error']=str(p['sync_error'])[:300]
  if (stale or pending or p.get('sync_error')) and p.get('id'):
   source['affected_position_ids'].append(p['id'])
 # An omitted account can have no active rows. Keep it visible without
 # assigning another account's most recent observation or connection check.
 accounts={a.get('id'):a.get('name','') for a in state.get('accounts',[])}
 broker_outcomes=set()
 for aid,update in settings.get('broker_account_updates',{}).items():
  provider=update.get('provider')
  if aid not in accounts or provider not in ('futu','schwab','ths_ledger','snaptrade'):continue
  if provider=='snaptrade' and (aid,provider) not in sources:continue
  broker_outcomes.add(update['outcome'])
  key=(aid,provider)
  if key not in sources:
   sources[key]=dict(account_id=aid,account=accounts[aid],provider=provider,label=labels[provider],
    mode='account_sync',position_count=0,affected_position_ids=[],reconciliation_only=False,
    errors=0,stale=0,pending=False,last_record_update_at=None,
    last_connection_check_at=timestamp(checks.get(provider,{}).get('last_sync')),
    _dates={'quote_date':[],'manual_date':[],'broker_snapshot_date':[]})
  sources[key].update(outcome=update['outcome'],error=update['error'],
   last_sync_attempt_at=timestamp(update.get('last_attempt_at')),
   last_successful_sync_at=timestamp(update.get('last_success_at')),
   last_observed_at=timestamp(update.get('as_of')),
   last_read_at=timestamp(update.get('read_at')), verified_at=timestamp(update.get('verified_at')),
   applied_at=timestamp(update.get('applied_at')), valuation_only=update.get('valuation_only') is True,
   no_new_upload=update.get('no_new_upload') is True)
  if provider=='ths_ledger':
   from connectors import _ths_time
   upload=_ths_time(update.get('uploaded_at'),local=True)
   sources[key]['uploaded_at']=timestamp(upload.isoformat()) if upload else None
  if provider=='snaptrade':
   sources[key].update(last_read_at=timestamp(update.get('checked_read_at',update.get('read_at'))),last_observed_at=None,
     positions_as_of=timestamp(update.get('positions_as_of')),balances_as_of=timestamp(update.get('balances_as_of')))
 # Only the thinkorswim bridge supplies desktop observations.
 provider='tos'
 bridge=settings.get('legacy_binding_tos',{})
 desktop_pending=False
 if isinstance(bridge,dict) and (bridge.get('account_id'),'snaptrade') in sources:
  request=bridge.get('request_id')
  desktop_pending=bool(bridge.get('enabled') and request and request not in
                       (bridge.get('completed_request_id'),bridge.get('failed_request_id')))
  if desktop_pending:
   sources[(bridge.get('account_id'),'snaptrade')]['pending']=True
 elif isinstance(bridge,dict) and bridge:
  key=(bridge.get('account_id'),provider)
  if key not in sources:
   sources[key]=dict(account_id=bridge.get('account_id'),account=accounts.get(bridge.get('account_id'),''),
    provider=provider,label=labels[provider],mode='account_sync',
    position_count=0,reconciliation_only=False,errors=0,stale=0,pending=False,
    last_record_update_at=None,_dates={'quote_date':[],'manual_date':[],'broker_snapshot_date':[]})
  source=sources[key]
  source.update(last_sync_attempt_at=timestamp(bridge.get('last_attempt')),
   last_successful_sync_at=timestamp(bridge.get('last_success')),
   last_observed_at=timestamp(bridge.get('last_observed_at')),last_read_at=timestamp(bridge.get('last_read_at')),
   last_seen=timestamp(bridge.get('last_seen')),last_connection_check_at=timestamp(checks.get(provider,{}).get('last_sync')),
   cache_modified_at=None,last_reconciliation_at=None,
   enabled=bridge.get('enabled') is True,error=str(bridge.get('last_error') or source.get('error') or '')[:300])
  request=bridge.get('request_id')
  desktop_pending=bool(source['enabled'] and request and request not in
                       (bridge.get('completed_request_id'),bridge.get('failed_request_id')))
  if desktop_pending:
   source.update(pending=True,outcome='requested')
  elif request and request==bridge.get('failed_request_id'):
   source.update(outcome='failed',error=source['error'] or '嘉信客户端读取失败')
  elif source['enabled'] and request and request==bridge.get('completed_request_id'):
   batch=settings.get('daily_update_status')
   receipt=batch.get('desktop') if isinstance(batch,dict) else None
   if isinstance(receipt,dict) and receipt.get('request_id')==request and receipt.get('account_id')==key[0]:
    if receipt.get('outcome')=='unverified':
     source.update(outcome='unverified',error=receipt.get('error') or '嘉信回报待核对')
    elif receipt.get('ok') is True and not (source['error'] or source['stale'] or source['pending']):
     source['outcome']='updated'
 for source in sources.values():
  for key,values in source.pop('_dates').items():range_fields(source,key,values)
  source['status']='error' if source.get('error') else 'pending' if source.get('pending') else 'partial' if source.get('stale') else 'ready'
 fx_dates=[]
 for curr,fx in state.get('fx',{}).items():
  if curr=='CNY' or not isinstance(fx,dict):continue
  dt=day(fx.get('as_of'))
  if dt:fx_dates.append(dt)
  source=dict(account_id=None,account='',provider='fx',currency=curr,label=curr+'人民币参考汇率',
   mode='reference_fx',position_count=0,reconciliation_only=False,last_record_update_at=None,
   last_sync_attempt_at=None,last_successful_sync_at=None,last_connection_check_at=None,
   last_observed_at=None,last_read_at=None,cache_modified_at=None,last_seen=None,
   error=str(fx.get('error') or '')[:300],pending=False,fx_date_min=dt,fx_date_max=dt,
   quote_date_min=None,quote_date_max=None,manual_date_min=None,manual_date_max=None,
   broker_snapshot_date_min=None,broker_snapshot_date_max=None)
  source['status']='error' if source['error'] else 'partial' if not dt else 'ready'
  sources[('fx',curr)]=source
 sync=state.get('sync') or {};results=sync.get('results') or []
 counts={'succeeded':sum(r.get('ok') is True for r in results),'failed':sum(r.get('ok') is False for r in results)}
 result=dict(last_record_update_at=latest(timestamp(r.get('updated_at')) for r in (record_updates if record_updates is not None else positions)),
  last_sync_attempt_at=timestamp(sync.get('started_at')),last_sync_finished_at=timestamp(sync.get('finished_at')),
  last_successful_sync_at=latest(s.get('last_successful_sync_at') for s in sources.values()),
  running=sync.get('running') is True,sync_result_counts=counts,source_errors=sum(bool(s.get('error')) for s in sources.values()),coverage=coverage,sources=list(sources.values()),
  notes=['账本记录更新时间包含编辑、记账及行情写入，不代表全资产同时更新。',
         '同步结束不代表成功；未记录的历史成功时间保持空白。',
         '行情日、账户快照日与手动估值日分列；客户端读取时间不代表交易所实时行情。',
         '汇率日为人民币折算的参考日期，现有记录未提供汇率采集时刻。'])
 for key,values in all_dates.items():range_fields(result,key,values)
 range_fields(result,'fx_date',fx_dates)
 result['status']='running' if result['running'] else 'error' if coverage['errors'] or counts['failed'] or result['source_errors'] else 'empty' if not positions else 'partial' if coverage['stale'] or coverage['pending'] else 'ready'
 if any(s.get('missing_price') for s in sources.values()):result['missing_price']=True
 if not result['running'] and broker_outcomes & {'missing','failed','unverified','pending'} and broker_outcomes & {'updated','unchanged'}:
  result['status']='partial'
 # Keep the actual attempt counts. Only the exact profile misses recorded
 # alongside recovered prices can qualify for the less severe notice.
 if (cached_profiles and counts['failed']==len(profile_misses) and not result['running'] and not result['source_errors']
     and not coverage['errors']
     and sync.get('account_sync_status') not in ('partial','failed')
     and not broker_outcomes & {'missing','failed','unverified','pending'}):
  cached=set();cleared=set();pending=False
  for p in positions:
   if p['id'] not in cached_profiles:continue
   used,checked,failed=cached_profiles[p['id']]
   key=(p['quote_symbol'],p['currency'])
   checked=timestamp(checked);saved=timestamp(p.get('updated_at'))
   if used:
    cached.add(key)
    if failed and checked and saved and checked>=saved:pending=True
   if not failed and checked and result['last_sync_finished_at'] and checked>result['last_sync_finished_at']:
    cleared.add(key)
  if profile_misses <= cached | cleared:
   if cached:result.update(status='partial',quote_notice='cached_profile_pending' if pending else 'cached')
   elif profile_misses:
    result.update(status='partial' if coverage['stale'] or coverage['pending'] else 'ready',profile_errors_superseded=True)
 if desktop_pending:
  result['desktop_pending']=True
  if result['status'] in ('ready','empty'):result['status']='pending'
 return result


def policy(settings):return {**DEFAULT_POLICY,**settings.get('wealth_policy',{})}


def validate_policy(data):
 if not isinstance(data,dict):raise ValueError('配置纪律格式无效')
 result={}
 for key,upper in [('cash_floor_cny',1e9),('cash_management_floor_cny',1e9),('drift_band_pp',100),('single_issuer_limit_percent',100),('annual_return_goal_percent',100)]:
  value=data.get(key,DEFAULT_POLICY[key])
  if value in (None,''):
   if key=='drift_band_pp' and value=='':raise ValueError('偏离阈值不能为空')
   result[key]=None;continue
  if isinstance(value,bool):raise ValueError('请填写有效数值')
  try:value=float(value)
  except (TypeError,ValueError):raise ValueError('请填写有效数值')
  if not math.isfinite(value) or not 0<=value<=upper:raise ValueError('配置纪律数值超出有效范围')
  result[key]=value
 result['confirmed']=data.get('confirmed') is True
 return result


def summary(state):
 ps=state['positions'];at=datetime.fromisoformat(state['as_of']);pol=policy(state['settings'])
 if at.tzinfo is None:at=at.date()
 asof=_day(state)
 gross=sum(max(0,p['base_value']) for p in ps);debt=-sum(min(0,p['base_value']) for p in ps if p['asset_class']=='liability')
 cash=sum(max(0,p['base_value']) for p in ps if p['asset_class']=='cash')
 cny_cash=sum(max(0,p['base_value']) for p in ps if p['asset_class']=='cash' and _liquid_cny(p))
 cny_managed=sum(max(0,p['base_value']) for p in ps if _liquid_cny(p))
 restricted=sum(p['base_value'] for p in ps if p['asset_class']=='restricted');pending=sum(p['base_value'] for p in ps if p.get('exposure_group')=='pending')
 buckets={k:0. for k in ['cash','steady','growth','mixed','restricted','pending','other']};attention=[];manual=automatic=0.;dates=[]
 for p in ps:
  if p['base_value']<0:continue
  group=p.get('exposure_group');value=p['base_value'];asset=p['asset_class']
  key='restricted' if asset=='restricted' else 'pending' if group=='pending' else 'cash' if group=='cash' else 'steady' if group in ('bank_wealth','short_bond','long_bond','bond') else 'mixed' if group in ('multi_asset','gold') else 'growth' if asset=='equity' else 'other'
  buckets[key]+=value
  auto=bool(p.get('account_sync_provider')) or p.get('provider')!='manual'
  if auto:automatic+=value
  else:manual+=value
  try:quoted=date.fromisoformat(p.get('quote_date'))
  except (ValueError,TypeError):quoted=None
  if quoted and quoted<=asof:dates.append(p['quote_date'])
  stale=_valuation_stale(p,at)
  if p.get('lookthrough_stale'):
   attention.append(dict(id=p['id'],account=p['account'],name=p['name'],value=value,date=p.get('lookthrough',{}).get('as_of') if isinstance(p.get('lookthrough'),dict) else None,mode='组合穿透',reason='比例待更新'))
  if stale or p.get('sync_error'):
   attention.append(dict(id=p['id'],account=p['account'],name=p['name'],value=value,date=p.get('quote_date'),mode='自动估值' if auto else '按月手动金额',reason='同步异常' if p.get('sync_error') else '估值日期缺失或滞后'))
 lines=red_lines(state)
 issuers=_issuers(ps,state['settings'],lines['investable_total'])
 for e in issuers.values():
  cap=lines['policy']['employer_cap_pct' if e['employer_grant'] else 'single_issuer_pct']
  e['over_limit']=cap is not None and e['weight']*100>cap
 x=state['exposure_allocation']
 if x.get('values',{}).get('restricted'):
  from exposure import investment_view
  x=investment_view(x)
 targets=state['settings'].get('exposure_targets',{});confirmed=bool(state['settings'].get('exposure_targets_confirmed'));drift=[]
 for key,label in LABELS.items():
  label=x.get('labels',{}).get(key,label);actual=x['values'].get(key,0);target=targets.get(key,0);weight=actual/x['total']*100 if x['total'] else 0
  if actual or target:
   delta=weight-target if confirmed else None
   drift.append(dict(key=key,label=label,value=actual,weight_percent=weight,target_percent=target if confirmed else None,drift_pp=delta,target_amount=x['total']*target/100 if confirmed else None,review=bool(confirmed and pol['confirmed'] and pol['drift_band_pp'] is not None and abs(delta)>pol['drift_band_pp'])))
 reserve_gap=max(0,pol['cash_floor_cny']-cny_cash) if pol['confirmed'] and pol['cash_floor_cny'] is not None else None
 emergency_gap=max(0,pol['cash_management_floor_cny']-cny_managed) if pol['confirmed'] and pol['cash_management_floor_cny'] is not None else None
 priorities=[]
 for row in lines['rows']:
  if row['status']=='red' and row['id'] in ('debt','leveraged','cash','employer'):
   priorities.append(dict(title=row['label']+'超出范围',body=row['current_display']+' · '+row['action_hint'],page='allocation'))
 if emergency_gap:priorities.append(dict(title='先补足应急与近期资金',body=f'人民币现金管理距离已确认预留还差{emergency_gap:,.2f}元；新增资金先填这里，再配置长期仓。',page='allocation'))
 if any(p.get('lookthrough_stale') for p in ps):
  priorities.append(dict(title='更新组合穿透比例',body='比例待更新，请对照投顾最新报告调整。',page='holdings'))
 outdated=[a for a in attention if a['mode']!='组合穿透']
 if outdated:priorities.append(dict(title='先更新滞后数据',body=f'{len(outdated)}项估值滞后或同步异常，继续保留上次金额。',page='collection' if all(a['mode']=='按月手动金额' for a in outdated) else 'data'))
 if reserve_gap:priorities.append(dict(title='补足你设置的现金预留',body=f'人民币现金存款距离预留线还差{reserve_gap:,.2f}元；货币基金、逆回购不自动当作可立即支付的存款。',page='allocation'))
 over=[e for e in issuers.values() if e['over_limit']]
 if over:priorities.append(dict(title='查看个股集中度',body='、'.join(e['name'] for e in over)+'超过你设置的单发行人占比。',page='allocation'))
 if not confirmed:priorities.append(dict(title='先定目标，再分配工资',body='先查看系统按资金用途生成的仓位建议，采用或调整后再模拟工资分配；不按浮亏大小补仓。',page='allocation'))
 elif any(r['review'] for r in drift):priorities.append(dict(title='用新增资金修正配置',body='有类别超过你确认的偏离阈值，先模拟新资金能修复多少。',page='allocation'))
 if not state['settings'].get('cashflows_verified'):priorities.append(dict(title='把储蓄增加和投资收益分开',body='工资、激励和支出还需核账；目标收益不作为已经实现的收益。',page='reviews'))
 if not state.get('collection_status',{}).get('saved'):priorities.append(dict(title='发薪后完成本月收集',body='逐账户确认金额和股数，再保存本月快照。',page='collection'))
 return dict(red_lines=lines,upcoming_events=upcoming_events(state),excess_cash_cny=excess_cash(state,lines),gross_assets=gross,liabilities=debt,net_assets=state['total'],cash_deposits=cash,cny_cash_deposits=cny_cash,available_cny_cash=available_cny_cash(state),cny_cash_management=cny_managed,emergency_gap=emergency_gap,restricted=restricted,pending=pending,buckets=buckets,policy=pol,reserve_gap=reserve_gap,manual_amount=manual,automatic_amount=automatic,attention=attention,oldest_valuation=min(dates) if dates else None,newest_valuation=max(dates) if dates else None,drift=sorted(drift,key=lambda r:abs(r['drift_pp'] or 0),reverse=True),targets_confirmed=confirmed,issuers=sorted(issuers.values(),key=lambda e:-e['value']),priorities=priorities[:3])


def _liquid_cny(p):
 """Onshore reserve assets. Cash management does not authorize spending."""
 return (_invested(p) and p.get('exposure_group')=='cash' and p.get('currency')=='CNY'
         and p.get('asset_class') in ('cash','wealth','money_market')
         and p.get('region') in (None,'','CN','CHINA','OTHER') and not p.get('offshore')
         and (not p.get('is_snapshot') or p.get('amount_only'))
         and not any(p.get(k) for k in ('locked','restricted','maturity_date','redeem_window','missing_price','missing_fx','estimated'))
         and '逆回购' not in (p.get('exposure_detail') or '') and '逆回购' not in (p.get('name') or ''))


def available_cny_cash(state):
 """Bound directly spendable deposits by the bucket debited in the plan."""
 deposits=math.fsum(max(0,p.get('base_value') or 0) for p in state['positions']
                    if _liquid_cny(p) and p['asset_class']=='cash' and not p.get('is_snapshot')
                    and not p.get('account_sync_provider') and p.get('provider')=='manual')
 bucket=state.get('exposure_allocation',{}).get('values',{}).get('cash',deposits)
 return min(deposits,max(0,bucket or 0))


def cash_covers(balance,amount):
 # Use the ledger's micro-unit tolerance. An empty account never funds a debit.
 return amount<=balance or (balance>0 and amount<=balance+.000001)


def budget_scope(state,budget,funding_mode):
 if any(p.get('missing_price') for p in state.get('positions',[])):
  raise ValueError('请先更新缺失的证券价格，再模拟配置')
 if state.get('missing_fx'):
  raise ValueError('请先更新缺失的估值汇率，再模拟配置')
 deposits=available_cny_cash(state)
 if funding_mode=='existing' and not cash_covers(deposits,budget):
  raise ValueError('预算超过已入账的可动用人民币现金，请核对账户和币种')
 return dict(budget_currency='CNY',available_cny_cash=deposits)


def assign_budget_remainder(rows,budget):
 # Preserve fractional balances instead of rounding a sub-cent remainder up
 # to a cent that cannot be spent.
 largest=max(rows,key=lambda r:r['gap'])
 largest['amount']=float(Decimal(str(budget))-sum(Decimal(str(r['amount'])) for r in rows if r is not largest))


RED_LINE_DEFAULTS = dict.fromkeys(("debt_pct","leveraged_pct","employer_target_pct","employer_cap_pct",
 "single_issuer_pct","direct_stocks_pct","china_pct","us_pct","cash_floor_pct","fx_min_pct","fx_max_pct",
 "equity_drift_pp","bond_drift_pp","gold_drift_pp"))
EQUITY_KEYS=('global_index','dividend','sp500','nasdaq100','other_index','stocks','active_equity')
BOND_KEYS=('bank_wealth','short_bond','long_bond','bond')


def validate_red_line_policy(values):
 if not isinstance(values,dict) or set(values)-set(RED_LINE_DEFAULTS):raise ValueError('风控参数无效')
 result={**RED_LINE_DEFAULTS,**values}
 if any(type(v) not in (int,float) or not 0<=v<=100 for v in values.values()):
  raise ValueError('风控数值须在 0 到 100 之间')
 for low,high in [('employer_target_pct','employer_cap_pct'),('fx_min_pct','fx_max_pct')]:
  if low in values and high in values and result[low]>result[high]:raise ValueError('目标或下限不能超过上限')
 return result


def _day(state):
 return date.fromisoformat(state['as_of'][:10]) if state.get('as_of') else datetime.now(timezone(timedelta(hours=8))).date()


def _invested(p):
 return p.get('include_allocation',True) and p.get('asset_class') not in ('restricted','liability') and p.get('exposure_group')!='restricted'


def _leveraged(p):
 name=(p.get('name') or '').upper()
 return ((p.get('symbol') or '').upper() in LEVERAGED or p.get('exposure_detail')=='杠杆／反向产品'
         or any(k in name for k in ('杠杆','反向','2倍','3倍','2X ','3X ','ULTRAPRO')))


def _direct(p):
 return (p.get('asset_class')=='equity' and p.get('strategy')=='direct'
         and p.get('exposure_group') in (None,'stocks','dividend','other')
         and _issuer_symbol(p) not in KNOWN_INDEX_ETFS
         and p.get('provider')!='fund_nav' and not any(k in (p.get('name') or '').upper() for k in ('ETF','QDII','基金'))
         and not _leveraged(p))


def _issuer_symbol(p):
 symbol=(p.get('symbol') or p.get('quote_symbol') or '').strip().upper()
 try:return canonical(symbol,p.get('currency')) if symbol else ''
 except ValueError:return symbol


def _issuer(p):
 symbol=_issuer_symbol(p)
 return (p.get('issuer') or '').strip() or symbol or (p.get('name') or '').strip() or '待核对'


def _issuer_aliases(stocks):
 names={}
 for p in stocks:
  symbol=_issuer_symbol(p)
  if symbol and (symbol not in names or (p.get('issuer') or '').strip()):names[symbol]=_issuer(p)
 return names


def _issuers(positions,settings,total):
 accounts=set(settings.get('employer_grant_accounts') or [])
 stocks=[p for p in positions if _invested(p) and _direct(p)]
 names=_issuer_aliases(stocks)
 issuers={}
 for p in stocks:
  name=names.get(_issuer_symbol(p),_issuer(p))
  row=issuers.setdefault(name.casefold(),dict(name=name,value=0.,positions=[],employer_grant=False))
  row['positions'].append(p.get('id'));row['value']+=p.get('base_value') or 0
  row['employer_grant']|=bool(p.get('employer_grant') or p.get('account_id') in accounts)
 for row in issuers.values():row['weight']=row['value']/total if total else 0
 return issuers


def _risk_fractions(p):
 """Fractions for regional equity and an unhedged currency sensitivity proxy."""
 from exposure import BROAD_US_INDEX_ETFS
 key=p.get('exposure_group');symbol=_issuer_symbol(p)
 cn=us=0.
 if key=='multi_asset' and p.get('lookthrough'):
  from exposure import validate_lookthrough
  try:w=validate_lookthrough(p['lookthrough'])
  except ValueError:pass
  else:
   cn=w['equity_pct']*w['regions']['cn']/10000
   us=w['equity_pct']*w['regions']['us']/10000
 elif key in EQUITY_KEYS or _direct(p):
  if key in ('sp500','nasdaq100') or symbol in BROAD_US_INDEX_ETFS|{'SCHD','VYM','DGRO','HDV','VIG','NOBL'}:us=1.
  elif p.get('simulated_equity_region') in ('CN','HK') or '恒生' in p.get('name',''):cn=1.
  elif _direct(p):
   if symbol.endswith(('.SS','.SZ','.BJ','.HK')) or p.get('region') in ('CN','HK','CHINA'):cn=1.
   elif p.get('region')=='US' or p.get('exposure_detail')=='美国个股':us=1.
  # A fund's trading venue is not evidence of its underlying geography.
 fx=1. if p.get('currency','CNY')!='CNY' else us
 return dict(china=cn,us=us,fx=fx,direct_stocks=float(_direct(p)),leveraged=float(_leveraged(p)))


def _cash_floor(settings,limits,total):
 profile=settings.get('allocation_profile',{})
 expenses=profile.get('monthly_expenses_cny') or settings.get('monthly_expenses') or 0
 months=profile.get('emergency_months') or settings.get('emergency_months') or 0
 return max(total*(limits['cash_floor_pct'] or 0)/100,months*expenses)


def adoption_issuer_limit(settings):
 explicit=(settings.get('red_line_policy') or {}).get('single_issuer_pct')
 legacy=policy(settings)['single_issuer_limit_percent']
 return explicit if explicit is not None else legacy


def red_lines(state,policy=None):
 """Use positive, included investable balances. Never treat a missing valuation as zero."""
 settings=state.get('settings',{})
 saved=settings.get('red_line_policy') or {}
 legacy=settings.get('wealth_policy') or {}
 fallback=legacy.get('single_issuer_limit_percent') if legacy.get('confirmed') else None
 known=dict(saved)
 if fallback is not None:
  known.setdefault('single_issuer_pct',fallback)
 if policy is not None:known.update(policy)
 limits=validate_red_line_policy(known)
 ps=state.get('positions',[])
 invested=[p for p in ps if _invested(p)]
 total=math.fsum(p.get('base_value') or 0 for p in invested)
 complete=not (state.get('valuation_complete') is False or state.get('valuation_partial') or state.get('missing_fx')
               or any(p.get('base_value') is None or p.get('missing_price') for p in ps))
 issuers=_issuers(ps,settings,total)
 employer=sum(e['value'] for e in issuers.values() if e['employer_grant'])
 other=max((e['value'] for e in issuers.values() if not e['employer_grant']),default=0)
 debt=sum(abs(p.get('base_value') or 0) for p in ps if p.get('asset_class')=='liability' and p.get('interest_bearing') is not False)
 amounts=dict(debt=debt,employer=employer,single_issuer=other,leveraged=0.,china=0.,us=0.,direct_stocks=0.,fx=0.,cash=0.)
 uncertain=False
 for p in invested:
  value=p.get('base_value') or 0
  fractions=_risk_fractions(p)
  for key,fraction in fractions.items():amounts[key]+=value*fraction
  if _liquid_cny(p):
   amounts['cash']+=value
  if p.get('exposure_group')=='multi_asset' and (not p.get('lookthrough') or p.get('lookthrough_stale')):uncertain=True
  if (p.get('exposure_group') in EQUITY_KEYS or _direct(p)) and not (fractions['us'] or fractions['china']):uncertain=True
 amounts['fx']-=sum(abs(p.get('base_value') or 0) for p in ps if p.get('asset_class')=='liability' and p.get('currency','CNY')!='CNY')
 rows=[]
 def add(key,label,current,threshold,breach,hint,warn=False):
  unknown=not complete or total<=0 or current is None
  status='yellow' if unknown else 'red' if breach else 'yellow' if warn else 'green'
  if not complete or total<=0:current=None;hint='先补齐估值和可配置资产'
  rows.append(dict(id=key,label=label,current_display=current or '待核对',threshold_display=threshold,
                   status=status,action_hint=hint if status!='green' else '保持现有安排'))
 for key,label,hint in (
  ('debt','融资与有息负债','核对利息与还款计划'),('leveraged','杠杆与反向产品','暂停新增，核对杠杆风险'),
  ('employer','雇主股','暂停增持，归属时复核集中度'),('single_issuer','其他单一个股（最高）','暂停增持超限个股'),
  ('direct_stocks','直持个股合计','暂停增加直持个股'),('china','中国相关权益','核对中国相关权益，暂停超限增配'),
  ('us','美国权益','核对美国权益，暂停超限增配')):
  cap=limits['employer_cap_pct' if key=='employer' else key+'_pct']
  if cap is None:continue
  pct=amounts[key]*100/total if total else 0
  target=limits['employer_target_pct'] if key=='employer' else None
  warning=target is not None and pct>target
  threshold=('目标 %g%% · '%target if target is not None else '')+f'≤ {cap:g}%'
  if uncertain and key in ('us','china') and pct<=cap:warning=True;hint='核对组合比例及权益地区'
  add(key,label,f'{pct:.2f}%',threshold,pct>cap+1e-9,hint,warning)
 floor=_cash_floor(settings,limits,total)
 if limits['cash_floor_pct'] is not None or floor>0:
  add('cash','境内活期及现金理财',f"¥{amounts['cash']:,.2f}",f"≥ ¥{floor:,.2f}",amounts['cash']+.000001<floor,'优先补足现金理财')
 fx=amounts['fx']*100/total if total else 0
 lo,hi=limits['fx_min_pct'],limits['fx_max_pct']
 if lo is not None or hi is not None:
  add('fx','净外汇敏感敞口（估算）',f'{fx:.2f}%',f"{lo if lo is not None else '不限'} – {hi if hi is not None else '不限'}%",(lo is not None and fx<lo) or (hi is not None and fx>hi),'复核外币净额、海外底层与对冲安排',uncertain)
 values=state.get('exposure_allocation',{}).get('values',{})
 targets=settings.get('exposure_targets',{})
 for key,label,keys in [('equity','权益',EQUITY_KEYS),('bond','固收',BOND_KEYS),('gold','黄金',('gold',))]:
  limit=limits[key+'_drift_pp']
  if limit is None:continue
  actual=sum(values.get(k,0) for k in keys)
  delta=actual*100/total-sum(targets.get(k,0) for k in keys) if total and settings.get('exposure_targets_confirmed') and targets else None
  add(key+'_drift',label+'偏离',None if delta is None else f'{delta:+.2f} 个百分点',f'±{limit:g} 个百分点',
      delta is not None and abs(delta)>limit+1e-9,'先确认配置目标' if delta is None else '暂停增配，复核目标' if delta>0 else '在其他上限内优先补缺口')
 counts={color:sum(r['status']==color for r in rows) for color in ('green','yellow','red')}
 return dict(rows=rows,summary=dict(total=len(rows),**counts),policy=limits,amounts=amounts,
             investable_total=total if complete else None,cash_floor_cny=floor,valuation_complete=complete)


def upcoming_events(state):
 today=_day(state);end=today+timedelta(days=30);events=[]
 def add(kind,day,name,amount,**extra):
  try:when=date.fromisoformat(day)
  except (ValueError,TypeError):return
  if not today<=when<=end:return
  if isinstance(amount,bool) or not isinstance(amount,(float,int)) or not math.isfinite(amount) or amount<0:amount=None
  events.append(dict(kind=kind,date=when.isoformat(),name=str(name),amount=amount,**extra))
 for p in state.get('positions',[]):
  if p.get('maturity_date') and _invested(p) and p.get('exposure_group') in BOND_KEYS:
   add('maturity',p['maturity_date'],p['name'],p.get('base_value'),holding_id=p['id'],
       redeem_window=p.get('redeem_window'),expected_yield=p.get('expected_yield'))
 for e in state.get('settings',{}).get('vesting_schedule') or []:
  if isinstance(e,dict):
   add('vesting',e.get('date') or e.get('vest_date') or e.get('vesting_date'),e.get('name') or e.get('symbol') or '限制性股票',
       e.get('amount_cny',e.get('amount') if e.get('currency','CNY')=='CNY' else None))
 return sorted(events,key=lambda e:e['date'])


def _floors(state,lines,total):
 settings=state['settings'];pol=policy(settings)
 deposits=available_cny_cash(state)
 liquid=_cash_floor(settings,lines['policy'],total)
 managed=lines['amounts']['cash']
 return max(liquid-lines['amounts']['cash'],
            ((pol['cash_floor_cny'] or 0) if pol['confirmed'] else 0)-deposits,
            ((pol['cash_management_floor_cny'] or 0) if pol['confirmed'] else 0)-managed)


def excess_cash(state,lines):
 if not lines['valuation_complete']:return 0
 return max(0,min(available_cny_cash(state),-_floors(state,lines,lines['investable_total'])))


def _products(state,redeemed):
 from exposure import classify,GROUP_MAP
 catalog={}
 for source,items in [('held',state['positions']),('watch',state.get('watchlist',[]))]:
  for p in items:
   if not p.get('active',True) or not _invested(p) or (redeemed and p.get('id')==redeemed) or _leveraged(p):continue
   if source=='held' and (p.get('base_value',0)<=0 or p.get('is_snapshot') and not p.get('amount_only')):continue
   key=p.get('exposure_group')
   if not key:
    detail,_=classify({'id':'','strategy':'other','asset_class':'other','name':'',**p},{})
    key=GROUP_MAP.get(detail,detail)
   if key=='cash' and (p.get('asset_class')!='cash' or p.get('currency')!='CNY' or p.get('account_sync_provider') or p.get('region') in ('HK','US')):continue
   catalog.setdefault(key,[]).append(dict(p,source=source,exposure_group=key))
 return catalog


def allocate(state,budget,funding_mode,maturing_holding_id=None):
 """Simulate an inflow or a transfer. All constraints share one post-transfer balance sheet."""
 if funding_mode not in ('new','existing','excess','maturing'):raise ValueError('资金来源无效')
 lines=red_lines(state)
 if not lines['valuation_complete']:raise ValueError('请先补齐估值，再模拟配置')
 holding=None
 if funding_mode=='maturing':
  holding=next((p for p in state['positions'] if p.get('id')==maturing_holding_id and _invested(p)
                and p.get('exposure_group') in BOND_KEYS and p.get('base_value',0)>0),None)
  if not holding:raise ValueError('请选择可配置的到期理财或定期持仓')
  budget=holding['base_value']
 elif funding_mode=='excess':budget=excess_cash(state,lines)
 if isinstance(budget,bool) or not isinstance(budget,(float,int)) or not math.isfinite(budget) or budget<0:
  raise ValueError('请填写有效金额')
 scope=budget_scope(state,budget,funding_mode)
 x=state['exposure_allocation'];settings=state['settings'];targets=settings.get('exposure_targets',{})
 common=dict(scope,budget=budget,funding_mode=funding_mode,maturing_holding_id=holding['id'] if holding else None,
             allocation_basis='exposure',market_context=None)
 if not targets or not settings.get('exposure_targets_confirmed'):
  return dict(common,rows=[],confirmed=False,provisional=True,explanation='请先确认配置目标。')
 total=lines['investable_total']+(budget if funding_mode=='new' else 0)
 outgoing=budget if funding_mode in ('existing','excess') else 0
 reserve=min(budget,max(0,_floors(state,lines,total)+outgoing))
 actual={k:x['values'].get(k,0) if k!='restricted' else 0 for k in LABELS}
 actual['cash']=max(0,actual['cash']-outgoing)
 if holding:actual[holding['exposure_group']]-=budget
 limits={key:(100 if v is None else v) for key,v in lines['policy'].items()};amounts=lines['amounts'].copy()
 if holding:
  for k,v in _risk_fractions(holding).items():amounts[k]-=budget*v
 caps={k:limits[k+'_pct'] for k in ('china','us','direct_stocks','leveraged')}
 caps['fx']=limits['fx_max_pct']
 remaining={k:max(0,total*cap/100-amounts[k]) if lines['amounts'][k]<=lines['investable_total']*cap/100 else 0
            for k,cap in caps.items()}
 for group,keys in [('equity',EQUITY_KEYS),('bond',BOND_KEYS),('gold',('gold',))]:
  cap=(sum(targets.get(k,0) for k in keys)+limits[group+'_drift_pp'])/100
  current=sum(actual[k] for k in keys)
  remaining[group]=max(0,total*cap-current) if current<=lines['investable_total']*cap+1e-8 else 0
 issuers=_issuers(state['positions'],settings,lines['investable_total'])
 catalog=_products(state,common['maturing_holding_id'])
 # A watch entry may supply an alias but never override a held issuer or its employer status.
 candidates=[p for items in catalog.values() for p in items if p['source']=='watch' or _direct(p)]
 aliases=_issuer_aliases(candidates)
 aliases.update(_issuer_aliases(p for p in state['positions'] if _invested(p) and _direct(p)))
 def issuer_key(p):return aliases.get(_issuer_symbol(p),_issuer(p)).casefold()
 employers={name for name,row in issuers.items() if row['employer_grant']}
 employers.update(issuer_key(p) for p in candidates if p.get('employer_grant'))
 employer_value=sum(issuers[n]['value'] for n in employers if n in issuers)
 rule_labels={r['id']:r['label'] for r in lines['rows']}
 rule_labels.update(equity='权益偏离',bond='固收偏离',gold='黄金偏离')
 def constraints(key,p):
  factors=_risk_fractions(p)
  if key in EQUITY_KEYS:
   factors['equity']=1.
   # Unclassified equity must fit either regional cap and the FX ceiling.
   # These bounds apply only to the simulation, never to measured holdings.
   if not (factors['china'] or factors['us']):factors.update(china=1.,us=1.,fx=1.)
  if key in BOND_KEYS:factors['bond']=1.
  if key=='gold':factors['gold']=1.
  # Changing a watch row's strategy or bucket cannot change a held stock's identity.
  name=issuer_key(p)
  if _direct(p) or (p.get('source')=='watch' and (name in issuers or name in employers)):
   factors['direct_stocks']=1.
   issuer=issuers.get(name,{})
   employer=name in employers
   rule='employer' if employer else 'issuer:'+name
   cap=limits['employer_cap_pct' if employer else 'single_issuer_pct']
   used=employer_value if employer else issuer.get('value',0)
   remaining.setdefault(rule,max(0,total*cap/100-used) if used<=lines['investable_total']*cap/100 else 0)
   factors[rule]=1.
  return {k:v for k,v in factors.items() if v}
 rows=[]
 for key in LABELS:
  target=targets.get(key,0);goal=total*target/100
  gap=0 if key in ('restricted','other','multi_asset') else max(0,goal-actual[key]-(reserve if key=='cash' else 0))
  rows.append(dict(category=key,label=x.get('labels',{}).get(key,LABELS[key]),target_percent=target,actual=actual[key],
                   target_value=goal,gap=gap,amount=0,products=[]))
 free=budget-reserve;gaps=sum(r['gap'] for r in rows)
 cash=next(r for r in rows if r['category']=='cash')
 for row in rows:
  key=row['category']
  if not free or not row['gap'] or key=='cash':continue
  desired=min(row['gap'],free*row['gap']/gaps)
  candidates=catalog.get(key,[])
  if not candidates and key!='stocks':
   candidates=[dict(exposure_group=key,region='US' if key in ('sp500','nasdaq100') else 'OTHER')]
  reason='暂无可用标的';room=0
  for p in candidates:
   factors=constraints(key,p)
   room,rule=min(((remaining[k]/fraction,k) for k,fraction in factors.items()),default=(desired,''))
   reason=rule_labels.get(rule,'单一发行人上限')
   amount=float(Decimal(str(min(room,desired))).quantize(Decimal('.01'),rounding=ROUND_DOWN))
   if amount<=0:continue
   for k,fraction in factors.items():remaining[k]=max(0,remaining[k]-amount*fraction)
   row['amount']=amount
   if p.get('source'):row['products']=[{k:p.get(k) for k in ('id','name','symbol','source','account')}]
   break
  if room<desired-1e-8:row.update(limited=True,limit_reason=reason)
 cash['amount']=float(Decimal(str(budget))-sum(Decimal(str(r['amount'])) for r in rows))
 if catalog.get('cash'):cash['products']=[{k:catalog['cash'][0].get(k) for k in ('id','name','symbol','source','account')}]
 for r in rows:
  r['after_value']=r['actual']+r['amount'];r['after_percent']=r['after_value']/total*100 if total else 0
  r['after_drift_pp']=r['after_percent']-r['target_percent']
 return dict(common,rows=rows,confirmed=True,provisional=False,post_allocation_total=total,reserve_amount=reserve,
             available_for_allocation=free,policy_applied=True,
             explanation='先保留境内人民币应急金，再按目标缺口和风控上限分配。超限或无法分配的部分留作现金。到期款按当前估值模拟赎回，未计税费。仅供试算。')


# All legs are transfers of CNY-equivalent value. No account, quantity, quote
# or trade record is constructed. Generic sales draw pro rata from whole
# positions, never from an inaccessible sleeve inside a mixed fund.
_SIM_CLASSES = {'equity': EQUITY_KEYS, 'fixed_income': BOND_KEYS, 'cash': ('cash',), 'gold': ('gold',)}
_SIM_REGIONS = {'CNY': 'CN', 'USD': 'US', 'HKD': 'HK'}


def _simulation_view(positions, settings, as_of):
    from exposure import aggregate, investment_view

    allocation = investment_view(aggregate(positions, settings, as_of))
    lines = red_lines(dict(positions=positions, exposure_allocation=allocation, settings=settings, as_of=as_of))
    total = lines['investable_total']
    targets = settings.get('exposure_targets', {}) if settings.get('exposure_targets_confirmed') else {}
    weights = {}
    for key, groups in {**_SIM_CLASSES, 'other': ('other', 'multi_asset')}.items():
        value = sum(allocation['values'][g] for g in groups)
        pct = value * 100 / total if total else None
        target = sum(targets.get(g, 0) for g in groups) if targets else None
        weights[key] = dict(value_cny=value, weight_pct=pct, target_pct=target,
                            gap_pp=target-pct if target is not None and pct is not None else None)

    currencies = dict.fromkeys(_SIM_REGIONS, 0.)
    regions = dict(onshore=0., offshore=0.)
    employers = {pid for row in _issuers(positions, settings, total).values()
                 if row['employer_grant'] for pid in row['positions']}
    losses = dict(us_drop_cny_up=0., cnhk_drop=0., employer_halve=0.)
    net, annual, uncovered = total, 0., 0.
    for p in positions:
        debt = p['asset_class'] == 'liability'
        if not debt and not _invested(p):
            continue
        value = p['base_value']
        currency = p['currency']
        currencies[currency] += value
        offshore = p.get('offshore', p.get('region') in ('US', 'HK') or currency != 'CNY')
        regions['offshore' if offshore else 'onshore'] += value
        if debt:
            net += value
            if currency != 'CNY':
                losses['us_drop_cny_up'] += .05 * value
            continue
        risk = _risk_fractions(p)
        # FX applies to the post-equity-shock exposure, including the
        # identified US sleeve of a CNY wrapper (the red-line FX proxy).
        us_loss = .25 * risk['us']
        losses['us_drop_cny_up'] += value * (us_loss + .05 * (risk['fx'] - us_loss))
        losses['cnhk_drop'] += value * .20 * risk['china']
        if p['id'] in employers:
            losses['employer_halve'] += value * .50
        rate = p.get('expected_yield')
        if rate is None and p.get('ttm_yield') is not None and p['exposure_group'] in EQUITY_KEYS:
            rate = p['ttm_yield'] * 100
        if rate is None:
            group = p['exposure_group']
            if group in BOND_KEYS or group == 'cash':
                key = group if group in ('cash', 'bank_wealth') else 'bond'
                rate = settings.get(key + '_yield_percent')
        if rate is None:
            uncovered += value
        else:
            annual += value * rate / 100

    expenses = settings.get('allocation_profile', {}).get('monthly_expenses_cny') or settings.get('monthly_expenses')
    months = lines['amounts']['cash'] / expenses if expenses and expenses > 0 else None
    stress = {key: dict(drawdown_cny=loss, drawdown_pct=100*loss/net if net > 0 else None,
                        post_shock_investable_cny=net-loss, onshore_cash_months=months)
              for key, loss in losses.items()}
    return dict(investable_net_worth_cny=net, allocation=weights, currency_cny=currencies, region_cny=regions,
                annual_income_cny=annual, income_uncovered_cny=uncovered, red_lines=lines, stress_tests=stress)


def simulate(state, data, *, watches=()):
    """Pure before/after projection. Selectors are scoped to this viewer's positions."""
    from exposure import investment_settings

    legs = data.get('legs') if isinstance(data, dict) else None
    if not isinstance(legs, list) or set(data) != {'legs'} or not 1 <= len(legs) <= 20:
        raise ValueError('请填写 1 至 20 笔调仓')
    if (state.get('valuation_complete') is False or state.get('valuation_partial') or state.get('missing_fx')
            or any(p.get('missing_price') or p.get('missing_fx') or p.get('base_value') is None
                   or p.get('currency') not in _SIM_REGIONS for p in state['positions'])):
        raise ValueError('请先补齐估值与汇率')
    # PortfolioTools has already checked listing, source and dividend history.
    # Snapshot the yield once, so both sides project from identical evidence.
    yields = {h['id']: w['ttm_yield'] for w in watches if w.get('ttm_yield') is not None
              for h in w['positions']}
    positions = [dict(p, ttm_yield=yields.get(p['id'])) for p in state['positions']]
    settings = investment_settings(state['settings'])
    before = _simulation_view(positions, settings, state['as_of'])
    holdings = {'holding:' + p['id']: p for p in positions if _invested(p)}
    buckets = {key + ':' + c: (key, c) for key in _SIM_CLASSES for c in _SIM_REGIONS}

    def destination(selector, index):
        if selector in holdings:
            return holdings[selector]
        key, currency = buckets[selector]
        region = _SIM_REGIONS[currency]
        name, asset = {'fixed_income': ('模拟债券', 'bond'), 'cash': ('模拟现金', 'cash'),
                       'gold': ('模拟黄金', 'other'), 'equity': ('模拟权益指数', 'equity')}[key]
        if key == 'equity':
            name = {'US': '模拟标普500', 'HK': '模拟恒生指数', 'CN': '模拟境内权益指数'}[region]
        p = dict(id=f'simulation:{index}', name=name, symbol='', account='模拟', asset_class=asset,
                 strategy='index', include_allocation=True, currency=currency, region=region, base_value=0.,
                 exposure_group={'fixed_income': 'bond', 'equity': 'other_index'}.get(key, key),
                 simulated_equity_region=region if key == 'equity' else None)
        positions.append(p)
        return p

    for index, leg in enumerate(legs):
        if not isinstance(leg, dict) or set(leg) != {'from', 'to', 'amount_cny'}:
            raise ValueError('调仓字段无效')
        src, dst, amount = leg['from'], leg['to'], leg['amount_cny']
        if (not all(isinstance(x, str) and (x in holdings or x in buckets or x == 'new_cash') for x in (src, dst))
                or dst == 'new_cash' or src == dst):
            raise ValueError('请选择不同的有效调仓来源和去向')
        if type(amount) not in (int, float) or not .01 <= amount <= 1e10:
            raise ValueError('模拟金额须在 0.01 元至 100 亿元之间')
        if src != 'new_cash':
            if src in holdings:
                sources = [holdings[src]]
            else:
                key, currency = buckets[src]
                sources = [p for p in positions if _invested(p) and p['currency'] == currency
                           and p['exposure_group'] in _SIM_CLASSES[key]]
            available = math.fsum(p['base_value'] for p in sources)
            if available + 1e-7 < amount:
                raise ValueError(f'第 {index+1} 笔可用金额不足，不能模拟做空')
            for p in sources:
                p['base_value'] *= max(0., 1 - amount/available)
        destination(dst, index)['base_value'] += amount

    after = _simulation_view(positions, settings, state['as_of'])
    transitions = [dict(id=a['id'], before=a['status'], after=b['status'])
                   for a, b in zip(before['red_lines']['rows'], after['red_lines']['rows'], strict=True)]
    return dict(before=before, after=after, transitions=transitions,
                annual_income_delta_cny=after['annual_income_cny']-before['annual_income_cny'])
