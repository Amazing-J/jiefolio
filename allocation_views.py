"""Read-only portfolio lenses; risk bands are qualitative, never official R ratings."""
import math
import provident_interest
from product_identity import clean_name
from exposure import DETAIL_LABELS
RISK_LABELS={'low':'较低波动','medium':'中等波动','high':'较高波动','unknown':'风险待核实'}
RISK_COLORS={'low':'#14804a','medium':'#df7500','high':'#c83443','unknown':'#64748b'}
LIQUIDITY_LABELS={'cash':'现金管理','traded':'证券卖出变现','fund':'场外基金赎回','holding':'有最低持有期','wealth':'理财赎回规则待核实','restricted':'公积金受限','unknown':'可用规则待核实'}
LIQUIDITY_COLORS={'cash':'#14804a','traded':'#2458d3','fund':'#7b3fc6','holding':'#df7500','wealth':'#9a4d00','restricted':'#466484','unknown':'#64748b'}
SOURCES=[dict(title='资产配置与风险承受能力',url='https://www.investor.gov/introduction-investing/getting-started/asset-allocation')]
HIERARCHY_GROUPS={
 'bonds':('债券与银行理财',('short_bond','long_bond','bond','bank_wealth'),'#df7500'),
 'equities':('股票',('global_index','dividend','sp500','nasdaq100','other_index','stocks','active_equity'),'#4f46e5'),
 'gold':('黄金',('gold',),'#c29900'),
 'cash':('现金管理',('cash',),'#14804a'),
 'multi_asset':('多资产组合／底层待确认',('multi_asset',),'#734c2e'),
 'restricted':('公积金／受限资产',('restricted',),'#466484'),
 'other':('其他／方向待核',('other',),'#343a40')}


def hierarchy(state):
 """Group existing mutually exclusive exposures, without reclassifying holdings.

 Targets stay attached to existing exposure keys. Detail-only children (such as
 deposits versus money funds) receive no invented share of a parent target.
 """
 x=state['exposure_allocation'];total=x['total'];settings=state['settings']
 confirmed=settings.get('exposure_targets_confirmed') is True
 targets=settings.get('exposure_targets',{})
 def target(keys):
  if not confirmed:return None
  values=[]
  for key in keys:
   value=targets.get(key,0)
   if isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value) or not 0<=value<=100:return None
   values.append(value)
  return sum(values)
 groups={key:dict(key=key,label=label,value=0.,weight=0.,target_keys=list(keys),
         target_percent=target(keys),children=[]) for key,(label,keys,color) in HIERARCHY_GROUPS.items()}
 owners={leaf:key for key,(_,leaves,_) in HIERARCHY_GROUPS.items() for leaf in leaves}
 detail_keys={label:key for key,label in DETAIL_LABELS.items()}
 detail_groups={'gold','cash','multi_asset','restricted','other'}
 positions={p['id']:p for p in state['positions']};seen=set()
 for source in x['groups']:
  exposure_key=source['key'];parent=groups[owners.get(exposure_key,'other')]
  if exposure_key not in parent['target_keys']:parent['target_keys'].append(exposure_key)
  children={}
  # Existing key-based children remain visible for a confirmed target even if
  # no position currently occupies that exposure.
  if exposure_key not in detail_groups:
   label='其他债券（久期未核）' if exposure_key=='bond' else source['label']
   children[exposure_key]=dict(key=exposure_key,exposure_key=exposure_key,label=label,
      value=0.,weight=0.,within_parent_weight=0.,target_keys=[exposure_key],
      target_percent=target([exposure_key]),holdings=[])
  for member in source['positions']:
   ident=member['id']
   if (ident,exposure_key) in seen:continue
   seen.add((ident,exposure_key));p=positions.get(ident,{})
   detail=member.get('detail') or p.get('exposure_detail') or source['label']
   key=exposure_key+':'+detail_keys.get(detail,exposure_key) if exposure_key in detail_groups else exposure_key
   if key not in children:
    children[key]=dict(key=key,exposure_key=exposure_key,label=detail,value=0.,weight=0.,
     within_parent_weight=0.,target_keys=[exposure_key],target_percent=None,holdings=[])
   child=children[key];value=member.get('value',p.get('base_value',0));child['value']+=value
   child['holdings'].append(dict(id=ident,name=clean_name(member.get('name',p.get('name',''))),account=member.get('account',p.get('account','')),
    symbol=member.get('symbol') or p.get('symbol',''),currency=p.get('currency'),value=value,
    weight=value/total if total else 0.,within_parent_weight=0.,detail=detail,
    quote_date=p.get('quote_date'),updated_at=p.get('updated_at')))
  parent['children'].extend(children.values())
 for parent in groups.values():
  parent['children'].sort(key=lambda child:parent['target_keys'].index(child['exposure_key']))
  parent['target_percent']=target(parent['target_keys'])
  parent['value']=sum(child['value'] for child in parent['children'])
  parent['weight']=parent['value']/total if total else 0.
  for child in parent['children']:
   child['weight']=child['value']/total if total else 0.
   child['within_parent_weight']=child['value']/parent['value'] if parent['value'] else 0.
   for holding in child['holdings']:
    holding['within_parent_weight']=holding['value']/child['value'] if child['value'] else 0.
 return dict(total=total,groups=list(groups.values()),values={k:g['value'] for k,g in groups.items()},
  labels={k:g['label'] for k,g in groups.items()},colors={k:v[2] for k,v in HIERARCHY_GROUPS.items()},
  targets_confirmed=confirmed,restricted_total=x.get('restricted_total',0),
  note='债券与银行理财合并看配置占比，下分短债、长债、其他债券和银行理财。合并展示不代表收益或风险相同，理财仍按各产品风险及赎回规则核对。大类、细分和持仓逐层展开，不相加；按已填比例拆分组合，未填比例的组合单列。目标仅汇总已确认的既有投资方向。')

def risk(p,settings):
 override=settings.get('allocation_risk_overrides',{}).get(p['id'],{})
 if override.get('band') in RISK_LABELS:return override['band'],override.get('basis','已保存的风险说明')
 group=p['exposure_group']
 if group in ('cash','restricted'):return 'low','现金管理或公积金的参考波动分层；仍有产品、汇率和使用限制'
 if group=='short_bond':return 'low','短久期债券参考分层，存在利率与信用风险，不保本'
 if group=='long_bond':return 'medium','长期债券对利率变化更敏感，实际风险还取决于久期和信用'
 if group in ('global_index','dividend','sp500','nasdaq100','other_index','stocks','active_equity','gold'):return 'high','股票或黄金价格波动；不以指数或股息策略视为低风险'
 return 'unknown','需核对产品风险等级、久期或组合底层持仓，不凭名称填R等级'

def liquidity(p):
 name=p['name'];group=p['exposure_group']
 if group=='restricted':return 'restricted','需符合公积金提取条件，未视为可投资现金'
 if group=='cash':return 'cash','含存款、货币基金、逆回购；到账时间及可取金额看具体产品'
 if any(x in name for x in ('持有','季季宝','半年宝','封闭')):return 'holding','名称已显示持有期；到期日、申赎窗口需逐产品核对'
 if p.get('provider')=='yahoo' or (p.get('strategy')=='direct' and p.get('asset_class')=='equity'):return 'traded','可交易不代表即时到账；需考虑开市、停牌和交收安排'
 if group=='bank_wealth':return 'wealth','尚未完整录入赎回日历和到账规则'
 if group in ('short_bond','long_bond','bond','global_index','dividend','sp500','nasdaq100','other_index','active_equity','multi_asset','gold'):return 'fund','按基金赎回规则到账；QDII可能较慢，不假定T+1'
 return 'unknown','需补充产品可赎回和到账规则'

def build(state):
 x=state['exposure_allocation'];settings=state['settings'];ids={p['id'] for g in x['groups'] for p in g['positions']}
 positions=[p for p in state['positions'] if p['id'] in ids]
 # Underlying assets drive volatility. Redemption and denomination still
 # belong to the wrapper, regardless of how much cash it holds.
 by_id={p['id']:p for p in positions}
 slices={g['key']:[dict(by_id[m['id']],base_value=m['value'],exposure_group=g['key'])
                   if m.get('lookthrough') else by_id[m['id']] for m in g['positions'] if m['id'] in by_id]
         for g in x['groups']}
 def lens(key,title,labels,colors,classifier,note,items=positions):
  groups={k:dict(key=k,label=v,value=0,positions=[]) for k,v in labels.items()}
  for p in items:
   k,reason=classifier(p);g=groups[k];g['value']+=p['base_value'];g['positions'].append(dict(id=p['id'],name=clean_name(p['name']),account=p['account'],value=p['base_value'],reason=reason))
  return dict(key=key,title=title,total=x['total'],labels=labels,colors=colors,values={k:g['value'] for k,g in groups.items()},groups=list(groups.values()),note=note)
 risk_view=lens('risk','波动风险',RISK_LABELS,RISK_COLORS,lambda p:risk(p,settings),'按资产性质及已核对资料作相对分层，不是产品官方R1—R5评级，也不是风险测评分数。组合按已填写的比例穿透。',
                (p for group in slices.values() for p in group))
 liquidity_view=lens('liquidity','资金可用方式',LIQUIDITY_LABELS,LIQUIDITY_COLORS,liquidity,'显示变现方式；可交易不等于立即到账，持有期和申赎窗口需看产品规则。')
 currencies=sorted({p['currency'] for p in positions});labels={k:dict(CNY='人民币 CNY',HKD='港币 HKD',USD='美元 USD').get(k,k) for k in currencies}
 palette=['#2458d3','#df7500','#7b3fc6','#14804a','#64748b'];colors={k:dict(CNY='#2458d3',HKD='#df7500',USD='#7b3fc6').get(k,palette[i%len(palette)]) for i,k in enumerate(currencies)}
 currency_view=lens('currency','计价币种',labels,colors,lambda p:(p['currency'],'按持仓计价币种统计，已用账本汇率折合人民币；不代表底层货币敞口'),'人民币QDII仍按人民币计价，其海外底层敞口请结合投资方向查看。')
 rows=[]
 for g in x['groups']:
  if g['value']<=0:continue
  bands={risk(p,settings)[0] for p in slices[g['key']]}
  rows.append(dict(key=g['key'],label=g['label'],value=g['value'],weight=g['weight'],risk_label=RISK_LABELS[next(iter(bands))] if len(bands)==1 else '逐产品风险不同'))
 whole_state={**state,'exposure_allocation':state.get('whole_wealth_exposure',x)}
 return dict(total=x['total'],hierarchy=hierarchy(state),lenses=[risk_view,liquidity_view,currency_view],rows=rows,sources=SOURCES,provident_interest=provident_interest.build(whole_state,state['positions'] if 'whole_wealth_exposure' in state else positions),method='各图是同一批配置资产的不同视角，图与图不相加；公积金等受限资产单列，排除负债及手工排除项，未知项不填零。')

def validate_assumptions(values,labels):
 if not isinstance(values,dict) or set(values)-set(labels):raise ValueError('年化假设类别无效')
 clean={}
 for key,value in values.items():
  if value in ('',None):clean[key]=None;continue
  if isinstance(value,bool):raise ValueError('年化假设须为数值')
  try:value=float(value)
  except (ValueError,TypeError):raise ValueError('年化假设须为数值') from None
  if not math.isfinite(value) or not -100<=value<=100:raise ValueError('年化假设范围为-100%至100%')
  clean[key]=value
 return clean
