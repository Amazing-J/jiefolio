"""Explainable portfolio diagnostics from owned holdings and cached, dated market data."""
import market_radar,wealth_reports
from datetime import date,timedelta

SOURCES=[dict(title='资产配置、分散与再平衡',url='https://www.investor.gov/introduction-investing/getting-started/asset-allocation'),dict(title='用新增资金修正配置',url='https://www.sec.gov/files/investor/alerts/yearendbulletin.pdf'),dict(title='纳指ETF产品与成分说明',url='https://www.invesco.com/us/en/financial-products/etfs/invesco-nasdaq-100-etf.html')]


def build(store,state):
 asof=state['as_of'][:10];year=wealth_reports.period(wealth_reports.load(store,state),asof[:4]+'-01-01',asof)
 total=state['exposure_allocation']['total'];values=state['exposure_allocation']['values'];b=state['steward'];policy=b['policy']
 share=lambda keys:sum(values.get(k,0) for k in keys)/total if total>0 else 0
 growth=share(['global_index','dividend','sp500','nasdaq100','other_index','stocks','active_equity'])
 defensive=share(['cash','bank_wealth','short_bond','long_bond','bond'])
 other_investable=share(['multi_asset','gold','other'])
 cards=[]
 def add(key,title,fact,view,action,page='allocation'):cards.append(dict(key=key,title=title,fact=fact,interpretation=view,action=action,page=page))
 if total<=0:
  mix='暂无可配置资产，暂不计算配置比例。公积金单列。'
 elif other_investable>=0.0005:
  mix=f'可配置资产中，权益方向占{growth:.1%}，现金、理财与债券合计{defensive:.1%}，组合与黄金等占{other_investable:.1%}。公积金单列。'
 else:
  mix=f'可配置资产中，权益方向占{growth:.1%}，现金、理财与债券合计{defensive:.1%}。公积金单列。'
 add('mix','收益目标与当前配置',mix,(f'你的目标是年化{policy["annual_return_goal_percent"]:g}%。配置结构决定需要承担的波动；仅凭当前比例无法预测能否达标。' if policy['annual_return_goal_percent'] is not None else '尚未设置个人收益目标。先确定生活预留和可接受波动，系统再生成可修改的配置建议。'),'系统会先建议应急、近期和长期资金，再自动生成各仓比例；你可以在建议上修改，不必从零填写。')
 issuers=b['issuers']
 if issuers:
  e=issuers[0]
  add('issuer','最大单一个股敞口',f'{e["name"]}跨账户合计¥{e["value"]:,.2f}，占可配置资产{e["weight"]:.1%}。','含雇主股票激励，工作收入与公司股价风险可能叠加。' if e['employer_grant'] else '同一家公司不同账户、不同市场持仓合并观察，避免把账户分散当成风险分散。','已超过当前单发行人上限，优先查看可否通过新增资金降低占比。' if e['over_limit'] else '为单个公司设定可接受的占比上限；股票归属后先复核集中度，再决定保留比例。')
 sp=values.get('sp500',0);nq=values.get('nasdaq100',0)
 if sp and nq:
  add('index','标普与纳指一起看',f'标普占{sp/total:.1%}，纳指占{nq/total:.1%}，合计{(sp+nq)/total:.1%}。','两类指数存在共同成分股；多个基金名称不会自动增加底层分散度，当前不虚构精确重叠比例。','新增定投先看合计指数仓位。同指数多只产品可比较费率、跟踪误差与交易成本后再决定是否收敛。','holdings')
 if b['targets_confirmed']:
  candidates=[r for r in b['drift'] if r['drift_pp'] is not None]
  if candidates:
   r=max(candidates,key=lambda x:abs(x['drift_pp']))
   add('drift','最大配置偏离',f'{r["label"]}当前{r["weight_percent"]:.1f}%，目标{r["target_percent"]:.1f}%，偏离{r["drift_pp"]:+.1f}个百分点。','优先按你已确认的目标复核，不把近期涨跌直接当作买卖理由。','发薪后先模拟新增资金填补低配方向，必要时再比较调仓费用。')
 else:
  add('target','给下一笔工资一个去向','配置目标尚未确认。','没有目标占比，就无法判断某个方向是低配还是超配。','先设定符合现金需求与回撤承受能力的配置目标，再使用新资金模拟。')
 radar=market_radar.summary(store,state)
 usable=[m for m in radar['items'] if m['available'] and not m['stale'] and not m['error'] and m.get('related_value',0)>0 and m.get('quote_date','')<=asof]
 usable.sort(key=lambda m:-m['related_value']);markets=[]
 for m in usable[:3]:
  drift=next((r for r in b['drift'] if r['key']==m.get('group')),None)
  if drift and drift['drift_pp'] is not None and drift['drift_pp']<0 and m['deviation']<0:
   action='本方向低于你确认的目标且价格低于均线；保留现金预留后，可用新增资金分批修正配置。'
  elif drift and drift['drift_pp'] is not None and drift['drift_pp']>0:
   action='本方向已高于你确认的目标，新增资金优先看其他低配方向；不据此自动卖出。'
  else:action='均线偏离只作趋势背景；先结合配置目标与现金需求，避免仅凭一个指标追涨或抄底。'
  markets.append(dict(key=m['key'],name=m['name'],symbol=m['symbol'],date=m['quote_date'],deviation=m['deviation'],window=m['window'],source=m['source'],weight=m['related_weight'],action=action))
 rec=state.get('allocation_recommendation',{})
 if rec.get('available'):
  cards[0]['interpretation']=f"按当前资料，建议权益{rec['equity_percent']:g}%，红利{rec['targets'].get('dividend',0):g}%，黄金{rec['targets'].get('gold',0):g}%；先保留应急金¥{rec['buckets']['emergency']:,.0f}。"
  cards[0]['action']=rec['goal_note']
  opportunities=rec.get('opportunities',[])[:2]
  if opportunities:
   entry=dict(key='new-directions',title='系统建议补充的方向',fact='；'.join(f"{r['label']}：当前{r['current_percent']:.1f}%，建议{r['target_percent']:.1f}%" for r in opportunities),interpretation='即使目前没有持有，也会评估红利、全球宽基、黄金等方向；各类理由在配置页展示。',action='先比较建议和当前仓位，再用工资结余或理财到期款逐步补缺口。',page='allocation')
   if sp and nq:entry['interpretation']='标普与纳指一起看：共同成分会叠加风险；新增方向按地区与风格分散，不因基金名称多就视为充分分散。'
   cards.insert(1,entry)
 prior=[x for x in state['snapshots'] if x['date']<asof[:7]+'-01']
 within=[x for x in state['snapshots'] if asof[:7]+'-01'<=x['date']<=asof]
 baseline=prior[-1] if prior else within[0] if within else None
 return dict(as_of=state['as_of'],goal_percent=policy['annual_return_goal_percent'],year=year,month_change=None if baseline is None else state['total']-baseline['total'],month_baseline=None if baseline is None else baseline['date'],month_incomplete=baseline is None or baseline['date'] not in (asof[:7]+'-01',(date.fromisoformat(asof[:7]+'-01')-timedelta(days=1)).isoformat()),cards=cards,markets=markets,market_status='已取得相关持仓的可用收盘行情' if markets else '相关市场行情缺失、过期或更新失败，暂不判断机会',quality_count=len(b['attention']),method='依据已保存持仓、确认目标与可用收盘行情的规则分析；随数据更新，不是收益预测或自动交易。',sources=SOURCES)
