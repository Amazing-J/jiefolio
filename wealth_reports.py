"""Historical reviews; never backfill a missing valuation or equate contributions with returns."""
import calendar,hashlib,json,uuid,math
from datetime import date,timedelta
from benchmark_review import solve_xirr
from portfolio_tools import valuation_gap


def init_schema(db):
 db.execute('CREATE TABLE IF NOT EXISTS review_archives(id TEXT PRIMARY KEY,title TEXT NOT NULL,mode TEXT NOT NULL,created_at TEXT NOT NULL,fingerprint TEXT NOT NULL UNIQUE,payload TEXT NOT NULL)')


def xirr(cashflows):
 return solve_xirr(cashflows)[0]


def pending_closes(db,today):
 # A live report uses today's valuation. Past closes cannot be repaired by
 # projecting that valuation onto a prior day, even if that day has no row.
 return {r[0].split(':',1)[1] for r in db.execute(
     "SELECT key FROM settings WHERE key GLOB 'pending_month_close:*' AND key<?",
     ('pending_month_close:'+today,))}


def require_complete_close(result):
 result.update(verified=False,period_return=None,return_attribution=unavailable_attribution('月末估值待核对，无法拆分收益'))
 result['rate_reasons'].append('月末更新后缺少完整日快照，期末或期初估值待核对')


def load(store,state=None):
 # Read valuation and ledger links under one lock, including current-day edits.
 with store.lock:
  state=store.overview() if state is None else state
  with store.db() as db:
   snaps=[dict(r) for r in db.execute('SELECT * FROM snapshots ORDER BY date')]
   gaps=pending_closes(db,state['as_of'][:10])
   baseline=db.execute('SELECT * FROM portfolio_baseline WHERE singleton=1').fetchone()
  entries=sorted(state['ledger'],key=lambda entry:(entry['date'],entry['created_at'],entry['id']))
 baseline=dict(baseline) if baseline else None
 live=dict(date=state['as_of'][:10],total=state['total'],allocation_total=state['allocation_total'],details=json.dumps(dict(positions=state['positions'],categories=state['categories'],fx=state['fx'],cashflows_verified=state['settings']['cashflows_verified'],ledger_ids=[e['id'] for e in entries],exposure_allocation=state.get('whole_wealth_exposure',state['exposure_allocation']))))
 # A display subtotal or snapshot estimate is not a closing valuation.
 if state.get('valuation_complete') is False or state.get('valuation_partial') or state.get('estimated_position_ids'):
  live.update(total=None,allocation_total=None,valuation_warning=state.get('valuation_warning'))
 snaps=[s for s in snaps if s['date']!=live['date']]+[live]
 return dict(state=state,pending_closes=gaps,snaps=sorted(snaps,key=lambda s:s['date']),baseline=baseline,entries=entries)


def _ledger_ids(details):
 ids=details.get('ledger_ids')
 if not isinstance(ids,list) or any(not isinstance(ident,str) or not ident for ident in ids):
  return None
 linked=set(ids)
 return linked if len(linked)==len(ids) else None


def cashflow_result(entries,start,end,start_total,end_total,beginning,ending):
 """Use linked cash flows and gate Dietz returns on reconcilable snapshots."""
 start_ids,end_ids=_ledger_ids(beginning),_ledger_ids(ending)
 reasons=[];blocking=[]
 def flag(code,entry):
  item=dict(code=code,ledger_id=entry['id'])
  for key in ('date','account_id','position_id','kind'):
   if entry.get(key):item[key]=entry[key]
  if entry.get('base_flow') is not None:item['amount_cny']=entry['base_flow']
  blocking.append(item)
 if not ending.get('cashflows_verified'):
  reasons.append('资金流尚未完整核对')
 if start_ids is None or end_ids is None:
  reasons.append('历史快照缺少完整流水关联，无法核实区间回报')
 if start_ids is not None and end_ids is not None and not start_ids<=end_ids:
  reasons.append('期初有流水未关联到期末快照，请核对历史记录')
 linked_at_open=start_ids or set()
 represented={entry['id']:entry for entry in entries}
 if end_ids is not None:
  for ident in sorted(linked_at_open-end_ids):
   flag('missing_at_close',represented.get(ident,dict(id=ident)))
  if not end_ids<=represented.keys():
   reasons.append('期末快照关联的部分流水已缺失，请核对历史记录')
   for ident in sorted(end_ids-represented.keys()):flag('missing_entry',dict(id=ident))
  inconsistent=[entry for entry in entries if entry['id'] in end_ids and
                (entry['date']>end or (entry['date']>start if entry['id'] in linked_at_open else entry['date']<start))]
  if inconsistent:
   reasons.append('流水日期与估值快照范围不一致，请核对历史记录')
   for entry in inconsistent:flag('date_mismatch',entry)
  late=[entry for ident,entry in represented.items()
        if start<=entry['date']<=end and ident not in end_ids and ident not in linked_at_open]
  if late:
   reasons.append('所选期间有流水未计入期末估值，请核对补录记录')
   for entry in late:flag('unlinked_entry',entry)
 flows=[entry for entry in entries if start<=entry['date']<=end
        and entry['id'] not in linked_at_open and (end_ids is None or entry['id'] in end_ids)]
 adjustments=[e for e in flows if e['kind']=='adjustment' and abs(e['base_flow'])>1e-6]
 if adjustments:
  reasons.append('存在未归因的持仓校正，需先区分收入、划转和市场变动')
  for entry in adjustments:flag('adjustment',entry)
 invalid=[e for e in flows if e.get('currency')=='CNY' and e['kind'] in ('income','expense')
          and e.get('amount') is not None and abs(abs(e['amount'])-abs(e['base_flow']))>1e-6]
 if invalid:
  reasons.append('人民币收支与折算金额不一致，请核对历史记账汇率')
  for entry in invalid:flag('cny_rate',entry)
 external=sum(entry['base_flow'] for entry in flows if entry['kind']!='adjustment')
 corrections=sum(entry['base_flow'] for entry in flows if entry['kind']=='adjustment')
 gain=end_total-start_total-external-corrections
 days=(date.fromisoformat(end)-date.fromisoformat(start)).days
 verified=not reasons
 denominator=start_total
 if days>0:
  denominator+=sum(entry['base_flow']*((date.fromisoformat(end)-date.fromisoformat(entry['date'])).days/days)
                   for entry in flows if entry['kind']!='adjustment')
 else:
  reasons.append('不足两个不同日期的估值')
 if denominator<=0:
  reasons.append('有效投入资本非正，不能计算收益率')
 return dict(flows=flows,external_net=external,adjustments=corrections,residual=None if invalid else gain,
             days=days,verified=verified,period_return=gain/denominator if verified and denominator>0 and days>0 else None,
             rate_reasons=reasons,blocking_items=blocking)


RETURN_COMPONENTS = ('price_return_cny', 'dividend_return_cny', 'fx_return_cny', 'cost_return_cny')


def unavailable_attribution(reason='缺少可比的期初、期末持仓或历史汇率，无法拆分收益'):
    return dict.fromkeys((*RETURN_COMPONENTS, 'total_return_cny')) | dict(status='unavailable', reason=reason, by_currency={})


def attribution_result(parts, *, estimated=False):
    """Combine unrounded contributions, including annual composites of monthly results."""
    def combine(rows):
        result = {key: math.fsum(row.get(key,0) for row in rows) for key in RETURN_COMPONENTS}
        result['total_return_cny'] = sum(result.values())
        return result
    currencies = {c: combine([part[c] for part in parts if c in part])
                  for c in ('CNY', 'USD', 'HKD') if any(c in part for part in parts)}
    return dict(combine(currencies.values()), status='available', estimated=estimated, by_currency=currencies)


def historical_rate(details, currency):
    if currency == 'CNY':
        return 1.
    rates = details.get('fx')
    rate = rates.get(currency) if isinstance(rates, dict) else None
    if isinstance(rate, dict):
        rate = rate.get('rate')
    if currency in ('USD', 'HKD') and type(rate) in (int, float) and 0 < rate < math.inf:
        return rate


def return_attribution(opening, closing, performance):
    """Value local gains at close. Cash flows and distributions use booked CNY.
    Their movement from booking to close belongs to FX. Same-currency trades
    and transfers are internal to each currency's portfolio (including cash).
    """
    balances = {}
    for i, point in enumerate((opening, closing)):
        positions = point.get('positions')
        if not isinstance(positions, list) or not positions or point.get('valuation_complete') is False:
            return unavailable_attribution()
        for p in positions:
            c, value = p.get('currency'), p.get('base_value')
            if (c not in ('CNY','USD','HKD') or type(value) not in (int,float) or not math.isfinite(value)
                    or p.get('missing_fx') or p.get('missing_price') or p.get('estimated')):
                return unavailable_attribution()
            balances.setdefault(c, [0., 0.])[i] += value
    if performance['days'] <= 0 or performance['residual'] is None or performance.get('blocking_items'):
        return unavailable_attribution('可比日期、资金流或基准校正待核对，暂不拆分收益')
    flows = [e for e in performance['flows'] if e['base_flow'] or e['kind']=='dividend']
    for e in flows:
        if e.get('currency') not in ('CNY','USD','HKD'):
            return unavailable_attribution()
        balances.setdefault(e['currency'], [0., 0.])
    parts = {}
    for c, (start, end) in balances.items():
        r0, r1 = historical_rate(opening, c), historical_rate(closing, c)
        if not r0 or not r1:
            return unavailable_attribution(f'{c} 期初或期末历史汇率缺失，无法拆分收益')
        price, dividend, fx = end - start/r0*r1, 0., start/r0*(r1-r0)
        for e in flows:
            if e['currency'] != c:
                continue
            native = e.get('amount')
            if type(native) not in (int, float) or not math.isfinite(native):
                return unavailable_attribution()
            if e['kind']=='dividend':
                booked = e.get('base_amount')
                if booked is None and c == 'CNY':
                    booked = native
                if type(booked) not in (int,float) or not math.isfinite(booked):
                    return unavailable_attribution('缺少分红入账时的历史折算金额，无法拆分收益')
                dividend += booked
            else:
                booked = e['base_flow']
                native = math.copysign(native, booked)
            price -= native*r1
            fx += native*r1 - booked
        parts[c] = dict(price_return_cny=price, dividend_return_cny=dividend, fx_return_cny=fx)
    result = attribution_result([parts], estimated=not performance['verified'])
    if not math.isclose(result['total_return_cny'], performance['residual'], abs_tol=1e-6):
        return unavailable_attribution('持仓与区间估值不一致，无法拆分收益')
    return result


def period(data,start,end):
 date.fromisoformat(start);date.fromisoformat(end)
 if start>end:raise ValueError('起始日不能晚于结束日')
 today=data['state']['as_of'][:10]
 if start>today:return dict(available=False,return_attribution=unavailable_attribution(),requested_start=start,requested_end=end,reason='该期间尚未发生')
 end=min(end,today);within=[s for s in data['snaps'] if start<=s['date']<=end]
 if not within:return dict(available=False,return_attribution=unavailable_attribution(),requested_start=start,requested_end=end,reason='没有该期间的真实估值记录')
 finish=within[-1];prior=[s for s in data['snaps'] if s['date']<start]
 if finish['total'] is None:
  reason=finish.get('valuation_warning') or valuation_gap(json.loads(finish['details']).get('positions',[]))
  return dict(available=False,return_attribution=unavailable_attribution(),verified=False,requested_start=start,requested_end=end,reason=reason or '估值资料不完整',
              period_return=None,residual=None)
 candidates=([data['baseline']] if data['baseline'] and start<=data['baseline']['date']<=finish['date'] else [])+[within[0]]
 opening=(date.fromisoformat(start)-timedelta(days=1)).isoformat()
 gaps=data.get('pending_closes',())
 base=prior[-1] if prior and prior[-1]['date']==opening and opening not in gaps else min(candidates,key=lambda s:s['date'])
 bd,ed=json.loads(base['details']),json.loads(finish['details'])
 performance=cashflow_result(data['entries'],base['date'],finish['date'],base['total'],finish['total'],bd,ed)
 if opening in gaps or end in gaps or finish['date'] in gaps or base['date'] in gaps:
  require_complete_close(performance)
 flows=performance['flows']
 change=finish['total']-base['total']
 days,verified,rate=performance['days'],performance['verified'],performance['period_return']
 annual=(1+rate)**(365/days)-1 if rate is not None and rate>-1 and days>=365 else None
 external=[e for e in flows if abs(e['base_flow'])>1e-6]
 twr=rate if verified and not external and days>0 and base['total']>0 else None
 mw=None
 if days<365:
  xirr_reason='不足365天，不展示年化XIRR'
 elif not verified:
  xirr_reason='期间估值与资金流水尚未完成核对'
 else:
  cf=[(base['date'],-base['total'])]+[(e['date'],-e['base_flow']) for e in external]+[(finish['date'],finish['total'])]
  mw,xirr_reason=solve_xirr(cf)
 exposure_changes=None
 if 'exposure_allocation' in bd and 'exposure_allocation' in ed:
  old=bd['exposure_allocation']['values'];new=ed['exposure_allocation']['values']
  exposure_changes=[dict(key=k,label=ed['exposure_allocation']['labels'].get(k,k),start=old.get(k,0),end=v,change=v-old.get(k,0)) for k,v in new.items() if v or old.get(k,0)]
 def accounts(details):
  result={}
  for p in details.get('positions',[]):
   amount=p.get('base_value')
   if amount is None:
    fx=historical_rate(details,p.get('currency'));amount=p['quantity']*p['price']*fx*(-1 if p.get('asset_class')=='liability' else 1) if fx and p.get('price') is not None else None
   if amount is not None:result[p['account_id']]=result.get(p['account_id'],0)+amount
  return result
 ac1,ac2=accounts(bd),accounts(ed);names={a['id']:a['name'] for a in data['state']['accounts']}
 return dict(available=True,return_attribution=performance.get('return_attribution') or return_attribution(bd,ed,performance),requested_start=start,requested_end=end,start_date=base['date'],end_date=finish['date'],days=days,start_total=base['total'],end_total=finish['total'],change=change,external_net=performance['external_net'],adjustments=performance['adjustments'],residual=performance['residual'],income=sum(e['base_flow'] for e in flows if e['kind']=='income'),expense=-sum(e['base_flow'] for e in flows if e['kind']=='expense'),dividends=sum((e.get('base_amount') or 0) for e in flows if e['kind']=='dividend'),verified=verified,period_return=rate,annualized_return=annual,twr=twr,xirr=mw,xirr_reason=xirr_reason,rate_reasons=performance['rate_reasons'],blocking_items=performance['blocking_items'],incomplete_start=base['date']!=opening,incomplete_end=finish['date']!=end or end in gaps,series=[dict(date=s['date'],total=s['total']) for s in within],exposure_changes=exposure_changes,account_changes=[dict(account=names.get(k,k),start=ac1.get(k,0),end=ac2.get(k,0),change=ac2.get(k,0)-ac1.get(k,0)) for k in set(ac1)|set(ac2)])


def month_bounds(m):
 year,month=map(int,m.split('-'));return f'{year:04d}-{month:02d}-01',f'{year:04d}-{month:02d}-{calendar.monthrange(year,month)[1]:02d}'


def insights(state):
 positions=state['positions'];total=state['exposure_allocation']['total'];x=state['exposure_allocation'];result=[]
 def add(title,body,action,page):result.append(dict(title=title,body=body,action=action,page=page))
 gap=valuation_gap(positions)
 if gap:
  add('估值待补',gap,'核对数据来源','data')
  return result
 if any(p['asset_class']=='liability' for p in positions):
  debt=-sum(p['base_value'] for p in positions if p['asset_class']=='liability');add('融资余额',f'负债 {debt:,.2f} 元已从净资产扣除。公积金计入净资产，在可配置资产中单列排除。','核对融资余额与利息','connections')
 pending=x['values'].get('pending',0)
 if pending:add('在途资金',f'{pending:,.2f} 元单列在途，到账后更新状态和金额；不要求你补基金份额。','核对在途状态','holdings')
 stale=[p for p in positions if p['quote_status'] in ('error','stale')]
 if stale:add('数据需要处理',f'{len(stale)} 项报价失败或较旧，当前仍用上次有效值。','检查数据来源','data')
 if not state['settings'].get('exposure_targets_confirmed'):add('方向目标尚未确认','标普、纳指已跨账户合并；原股票类目标没有擅自拆分成指数目标。','设置方向目标','allocation')
 if not state['settings']['cashflows_verified']:add('收益尚待核账','资产已更新，不代表工资、归属、转账和历史校正都已归因；先核对，再展示可信收益率。','核对资金流水','ledger')
 return result


def review(store,params):
 import benchmark_data,benchmark_review
 benchmark_id=params.get('benchmark') or 'none'
 options=benchmark_data.catalog()
 if not isinstance(benchmark_id,str) or benchmark_id not in {'none',*(row['id'] for row in options)}:raise ValueError('请选择支持的对照基准')
 data=load(store);today=data['state']['as_of'][:10];mode=params.get('mode','year');year=int(params.get('year') or today[:4])
 if not 1900<=year<=int(today[:4]):raise ValueError('年份不在有效历史范围')
 if mode=='month':
  month=params.get('month') or today[:7];start,end=month_bounds(month);previous=(date.fromisoformat(start)-timedelta(days=1)).isoformat()[:7];compare=params.get('compare_month') or previous;cstart,cend=month_bounds(compare);title=month+' 与 '+compare+' 对比'
 elif mode=='year':
  start,end=f'{year}-01-01',f'{year}-12-31';cstart,cend=f'{year-1}-01-01',f'{year-1}-12-31';title=f'{year}年度复盘'
 elif mode=='custom':
  start=params.get('start') or today[:7]+'-01';end=params.get('end') or today;days=(date.fromisoformat(end)-date.fromisoformat(start)).days+1;cend=(date.fromisoformat(start)-timedelta(days=1)).isoformat();cstart=(date.fromisoformat(cend)-timedelta(days=days-1)).isoformat();title=start+' 至 '+end
 else:raise ValueError('无效复盘视图')
 primary=period(data,start,end);comparison=period(data,cstart,cend)
 months=[dict(month=f'{year}-{m:02d}',report=period(data,*month_bounds(f'{year}-{m:02d}'))) for m in range(1,13)]
 positions=[]
 for p in data['state']['positions']:
  gap=valuation_gap([p])
  known=(not gap and p['native_value'] is not None and p['cost_profit'] is not None
         and p['cost_basis'] is not None and p['cost_basis']>0 and not p.get('employer_grant')
         and not p.get('amount_only') and p['asset_class']=='equity')
  reason=gap or ('公司股票激励，不以零成本计算收益率' if p.get('employer_grant') else
                 '按金额统计，不从资产变动推算收益率' if p.get('amount_only') else
                 '成本未知或该类型不适用' if not known else '现仓相对剩余成本，不含已卖出部分及分红')
  positions.append(dict(name=p['name'],account=p['account'],exposure=p['exposure_label'],value=p['base_value'],
      cost_return=p['native_value']/p['cost_basis']-1 if known else None,
      unrealized_cny=p['cost_profit']*data['state']['fx'][p['currency']]['rate'] if known else None,
      missing_price=p.get('missing_price',False),missing_fx=p.get('missing_fx',False),
      estimated=p.get('cost_basis_is_estimate',False),reason=reason))
 with store.db() as db:archives=[dict(r) for r in db.execute('SELECT id,title,mode,created_at FROM review_archives ORDER BY created_at DESC LIMIT 100')]
 bundle=None if benchmark_id=='none' else benchmark_data.get(benchmark_id)
 benchmark=benchmark_review.build_comparison(data,primary,benchmark_id,bundle)
 if bundle:
  benchmark.update(data_status=bundle.get('status'),data_error=bundle.get('error'),last_attempt_at=bundle.get('last_attempt_at'))
  if benchmark.get('source'):
   benchmark['source'].update({k:bundle[k] for k in ('fx_source_url','profile_source_url','dividend_source_url','price_basis') if k in bundle})
 return dict(mode=mode,year=year,title=title,primary=primary,comparison=comparison,months=months,insights=insights(data['state']),positions=positions,archives=archives,benchmark=benchmark,benchmark_id=benchmark_id,benchmark_options=options,method='Modified Dietz（按资金停留天数加权的近似收益率）',method_source='https://www.gipsstandards.org/standards/gips-standards-for-asset-owners/gips-standards-handbook-for-asset-owners/',created_at=data['state']['as_of'])


def archive(store,params):
 data=review(store,params)
 if not data['primary']['available']:raise ValueError('该期间没有真实估值，不能冻结空复盘')
 stable={k:v for k,v in data.items() if k not in ('created_at','archives','insights','positions')};fp=hashlib.sha256(json.dumps(stable,sort_keys=True).encode()).hexdigest()
 with store.db() as db:
  existing=db.execute('SELECT id FROM review_archives WHERE fingerprint=?',(fp,)).fetchone()
  if existing:return existing[0]
  ident=uuid.uuid4().hex;db.execute('INSERT INTO review_archives VALUES(?,?,?,?,?,?)',(ident,data['title'],data['mode'],data['created_at'],fp,json.dumps(data,ensure_ascii=False)))
 return ident
