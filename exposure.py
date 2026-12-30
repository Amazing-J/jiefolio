"""Mutually exclusive investment-exposure groups, independent of account/product wrapper."""
import product_identity
import math
from datetime import date, datetime, timezone, timedelta
DETAIL_LABELS={
 'global_index':'全球宽基指数','dividend':'红利权益','sp500':'标普500指数','nasdaq100':'纳斯达克100指数','nasdaq_tech':'纳斯达克科技市值加权','hangseng_tech':'恒生科技指数','other_index':'指数基金',
 'cn_stocks':'中国个股（A股／港股／中概）','us_stocks':'美国个股','leveraged':'杠杆／反向产品','active_equity':'主动权益基金',
 'short_bond':'短债／中短债基金','bond':'债券基金','cash':'现金存款','cash_management':'货币基金／现金管理','reverse_repo':'国债逆回购',
 'bank_wealth':'银行理财','multi_asset':'多资产／投顾组合','gold':'黄金','other':'其他','restricted':'公积金／受限资产'}
LABELS={'global_index':'全球宽基','dividend':'红利权益','cash':'现金管理','bank_wealth':'银行理财','short_bond':'短债','long_bond':'长债','bond':'债券基金','sp500':'标普指数','nasdaq100':'纳斯达克指数','other_index':'指数基金','stocks':'个股','active_equity':'主动权益基金','multi_asset':'组合基金','gold':'黄金','restricted':'公积金／受限资产','other':'其他'}
GROUP_MAP={'cash_management':'cash','reverse_repo':'cash','nasdaq_tech':'nasdaq100','hangseng_tech':'other_index','cn_stocks':'stocks','us_stocks':'stocks','leveraged':'stocks'}
COLORS={'global_index':'#4f46e5','dividend':'#bd2d66','cash':'#14804a','bank_wealth':'#2458d3','short_bond':'#df7500','long_bond':'#9a4d00','bond':'#b58b00','sp500':'#7b3fc6','nasdaq100':'#008ba3','other_index':'#6e7817','stocks':'#db4053','active_equity':'#bb3487','multi_asset':'#734c2e','gold':'#c29900','restricted':'#466484','other':'#343a40'}
ULTRA_SHORT_BOND_ETFS={'SGOV','BIL','SHV','TBIL','USFR','TFLO','CLIP','GBIL','BOXX'}
LONG_BOND_ETFS={'TLT','EDV','ZROZ','VGLT','SPTL'}
BOND_ETFS={'BND','AGG','IEF','VGIT','SCHZ','VCIT','LQD'}
GOLD_ETFS={'GLD','IAU','GLDM','SGOL','BAR'}
SP500_ETFS={'VOO','SPY','IVV','SPLG'}
NASDAQ100_ETFS={'QQQ','QQQM'}
GLOBAL_INDEX_ETFS={'VT','ACWI','URTH','IWDA'}
BROAD_US_INDEX_ETFS={'VTI','ITOT','SCHB'}
DIVIDEND_ETFS={'SCHD','VYM','DGRO','HDV','VIG','NOBL','VYMI','SCHY'}
KNOWN_INDEX_ETFS=(ULTRA_SHORT_BOND_ETFS|LONG_BOND_ETFS|BOND_ETFS|GOLD_ETFS
 |SP500_ETFS|NASDAQ100_ETFS|GLOBAL_INDEX_ETFS|BROAD_US_INDEX_ETFS|DIVIDEND_ETFS)
LEVERAGED={'TQQQ','SQQQ','UPRO','SPXU','SOXL','SOXS','QLD','QID','SSO','SDS','TECL','TECS','TMF','TNA','FAS','FAZ'}
NON_EQUITY_EXPOSURES={'cash','bank_wealth','short_bond','long_bond','bond','multi_asset','gold','restricted'}

def classify(p,settings):
 if p['asset_class']=='restricted':return 'restricted','纳入整体资产；不可视为随时可动用资金'
 override=settings.get('exposure_overrides',{}).get(p['id'])
 if override in LABELS or override in DETAIL_LABELS:return override,'用户指定投资方向'
 name=p['name'].replace(' ','');symbol=(p.get('symbol') or '').upper();cls=p['asset_class']
 if cls=='cash':return 'cash','现金存款'
 if '逆回购' in name or settings.get('position_product_types',{}).get(p['id'])=='government_bond_reverse_repo':return 'reverse_repo','已确认国债逆回购'
 if cls=='money_market':return 'cash_management','货币基金或现金管理；产品法律形式另行保留'
 if cls=='multi_asset':return 'multi_asset','投顾组合整体；未取得实际底层权重'
 if cls=='wealth':return 'bank_wealth','理财底层配置未知；不以期限推定短债'
 if '黄金' in name or symbol in GOLD_ETFS:return 'gold','已核验实物黄金或产品名称明确黄金敞口'
 if symbol in LEVERAGED or any(x in name for x in ['2倍','3倍','杠杆','反向']):return 'leveraged','杠杆／反向产品，不合并普通指数'
 if symbol in ULTRA_SHORT_BOND_ETFS and cls in ('equity','short_bond','bond','other'):return 'short_bond','已核验美元超短债／类现金ETF，不计入股票风险敞口'
 if symbol in LONG_BOND_ETFS and cls in ('equity','bond','other'):return 'long_bond','已核验长期债券ETF'
 if symbol in BOND_ETFS and cls in ('equity','bond','other'):return 'bond','已核验债券ETF'
 if cls=='equity':
  if p.get('investment_style')=='dividend' or symbol in DIVIDEND_ETFS:return 'dividend','红利权益或已核验红利ETF；不当作债券或保本产品'
  if symbol in GLOBAL_INDEX_ETFS or (p.get('strategy')=='index' and any(x in name for x in ('MSCI全球','MSCI世界','全球股票指数'))):return 'global_index','明确全球宽基敞口，不凭基金名称中的全球二字推定'
  if symbol in SP500_ETFS or '标普500' in name:return 'sp500','同一跟踪指数，跨账户汇总'
  if symbol in NASDAQ100_ETFS or '纳斯达克100' in name or '纳指100' in name:return 'nasdaq100','同一跟踪指数，跨账户汇总'
  if symbol in BROAD_US_INDEX_ETFS:return 'other_index','美股全市场宽基ETF'
  if '纳斯达克科技市值加权' in name:return 'nasdaq_tech','不同于纳斯达克100'
  if '恒生科技' in name:return 'hangseng_tech','恒生科技指数'
  if p['strategy']=='index':return 'other_index','跟踪指数需核对，未推定为标普或纳指'
  if p['strategy']=='active':return 'active_equity','主动权益／量化选股基金'
  if p['strategy']=='direct':
   if symbol.endswith(('.HK','.SS','.SZ')) or p.get('region')=='CN':return 'cn_stocks','按标的风险地区归类；中概不因美元交易归为美国个股'
   if p.get('region')=='US':return 'us_stocks','美国个股'
   return 'stocks','个股所属地区待核对'
 if cls=='short_bond' or ('短债' in name and cls in ('bond','other')):return 'short_bond','短债／中短债基金'
 if cls=='bond' and ('长债' in name or '长期纯债' in name):return 'long_bond','明确长期债券产品'
 if cls=='other' and ('债券' in name):return 'bond','明确的债券基金；待确认份额不改变投资方向'
 if cls=='bond':return 'bond','债券基金；不推定全部是短债'
 return 'other','投资方向尚未明确'

def validate_lookthrough(raw, as_of=None):
 """Regional percentages describe the equity sleeve, not the entire wrapper."""
 if not isinstance(raw,dict):raise ValueError('请填写组合比例')
 def weights(source,keys):
  if not isinstance(source,dict):raise ValueError('请填写组合比例')
  result={key:source.get(key,0) for key in keys}
  if any(isinstance(v,bool) or not isinstance(v,(int,float)) or not 0<=v<=100 for v in result.values()):
   raise ValueError('各项比例须在 0% 到 100% 之间')
  if not math.isclose(sum(result.values()),100,abs_tol=1e-6):raise ValueError('资产比例和权益地区比例须分别合计 100%')
  return result
 result=weights(raw,('equity_pct','bond_pct','cash_pct','gold_pct'))
 regions=raw.get('regions')
 result['regions']=weights(regions,('cn','us','other')) if result['equity_pct'] else dict(cn=0,us=0,other=0)
 try:day=date.fromisoformat(raw.get('as_of'))
 except (TypeError,ValueError):raise ValueError('请填写组合比例日期') from None
 if day>(as_of or datetime.now(timezone(timedelta(hours=8))).date()):raise ValueError('组合比例日期不能晚于今天')
 return dict(result,as_of=day.isoformat())


def save_holding_metadata(store,db,ident,data):
 """Call in the position write transaction. Omitted fields preserve prior metadata."""
 fields=('maturity_date','redeem_window','expected_yield','lookthrough','note')
 if not any(k in data for k in fields):return
 profiles=store.get_settings(db).get('position_product_profiles',{})
 profile=profiles.setdefault(ident,{})
 for key in fields:
  if key not in data:continue
  value=data[key]
  if value in ('',None):
   profile.pop(key,None);continue
  if key=='lookthrough':value=validate_lookthrough(value)
  elif key=='maturity_date':
   try:value=date.fromisoformat(value).isoformat()
   except (TypeError,ValueError):raise ValueError('到期日期无效') from None
  elif key=='expected_yield':
   if isinstance(value,bool) or not isinstance(value,(int,float)) or not -100<=value<=100:
    raise ValueError('预期年化须在 -100% 到 100% 之间')
  elif key=='note':
   if not isinstance(value,str) or len(value)>500:raise ValueError('持仓备注请控制在 500 字以内')
  elif not isinstance(value,str) or len(value)>120:raise ValueError('请简述赎回窗口（120 字以内）')
  profile[key]=value
 store.put_setting(db,'position_product_profiles',profiles)


def aggregate(positions,settings,as_of=None):
 groups={k:dict(key=k,label=v,value=0.0,positions=[],accounts=[]) for k,v in LABELS.items()}
 excluded=[]
 today=date.fromisoformat(str(as_of)[:10]) if as_of else datetime.now(timezone(timedelta(hours=8))).date()
 split_equity=False
 for p in positions:
  profile=settings.get('position_product_profiles',{}).get(p['id'],{})
  for field in ('maturity_date','expected_yield','redeem_window','lookthrough','note'):
   if field in profile:p[field]=profile[field]
  detail,reason=classify(p,settings);key=GROUP_MAP.get(detail,detail)
  p.update(exposure_group=key,exposure_label=LABELS[key],exposure_detail=DETAIL_LABELS.get(detail,LABELS.get(detail,detail)),exposure_reason=reason)
  if p['asset_class']=='liability' or (not p['include_allocation'] and p['asset_class']!='restricted'):
   if p['asset_class'] in ('restricted','liability'):p['exposure_label']='公积金／受限资产' if p['asset_class']=='restricted' else '融资／负债'
   excluded.append(dict(id=p['id'],name=p['name'],value=p['base_value'],reason=p['asset_class']));continue
  parts={key:1}
  if key=='multi_asset' and p.get('lookthrough'):
   try:weights=validate_lookthrough(p['lookthrough'],today)
   except ValueError:
    p.update(lookthrough_stale=True,exposure_reason='比例待更新，暂按组合整体统计')
   else:
    stale=(today-date.fromisoformat(weights['as_of'])).days>120
    p.update(lookthrough=weights,lookthrough_stale=stale,
             exposure_reason='按用户填写比例穿透'+(' · 比例待更新' if stale else ''))
    parts={('active_equity' if k=='equity' else k):weights[k+'_pct']/100
           for k in ('equity','bond','cash','gold') if weights[k+'_pct']}
    split_equity|='active_equity' in parts
  for leaf,fraction in parts.items():
   value=p['base_value']*fraction
   g=groups[leaf];g['value']+=value
   if p['account'] not in g['accounts']:g['accounts'].append(p['account'])
   g['positions'].append(dict(id=p['id'],name=product_identity.clean_name(p['name']),account=p['account'],value=value,
     symbol=p['symbol'],employer_grant=p.get('employer_grant',False),lookthrough=leaf!=key,
     detail=p['exposure_detail'] if leaf==key else '组合穿透 · '+('权益' if leaf=='active_equity' else LABELS[leaf])+(' · 比例待更新' if p['lookthrough_stale'] else '')))
 labels=dict(LABELS)
 if split_equity:labels['active_equity']=groups['active_equity']['label']='主动权益与组合权益'
 # Use an explicit index name when every member is known to track it.
 index_group=groups['other_index']
 if index_group['positions'] and all(p['detail']=='恒生科技指数' or '恒生科技' in p['name'] for p in index_group['positions']):
  labels['other_index']='恒生科技指数';index_group['label']=labels['other_index']
 for p in positions:
  if p.get('exposure_group')=='other_index':p['exposure_label']=labels['other_index']
 total=sum(g['value'] for g in groups.values())
 for g in groups.values():g['weight']=g['value']/total if total else 0
 return dict(total=total,labels=labels,colors=COLORS,groups=list(groups.values()),values={k:g['value'] for k,g in groups.items()},excluded=excluded)


def investment_view(whole):
 """Read-only allocation projection. Whole-wealth history remains intact."""
 import copy
 result=copy.deepcopy(whole)
 restricted=next((g for g in result['groups'] if g['key']=='restricted'),None)
 result['restricted_total']=restricted['value'] if restricted else 0.0
 result['whole_total']=whole['total']
 result['groups']=[g for g in result['groups'] if g['key']!='restricted']
 result['values']['restricted']=0.0
 result['total']=sum(g['value'] for g in result['groups'])
 for g in result['groups']:g['weight']=g['value']/result['total'] if result['total'] else 0.0
 result['basis']='investable'
 return result

def investment_settings(settings):
 """Rebase legacy CPF-inclusive goals in memory, never rewrite saved goals."""
 import copy,math
 result=copy.deepcopy(settings);targets=result.get('exposure_targets',{})
 restricted=targets.get('restricted',0)
 if isinstance(restricted,(int,float)) and not isinstance(restricted,bool) and math.isfinite(restricted) and restricted>0:
  remaining={k:v for k,v in targets.items() if k!='restricted'}
  if all(isinstance(v,(int,float)) and not isinstance(v,bool) and math.isfinite(v) and v>=0 for v in remaining.values()):
   total=sum(remaining.values())
   result['exposure_targets']={k:v*100/total if total else 0 for k,v in remaining.items()}
   result['exposure_targets']['restricted']=0
   result['allocation_basis_note']='原目标含公积金；其余方向按原相对比例折算为100%，原始记录保留。'
   if not total:result['exposure_targets_confirmed']=False
   if 'dividend' in result['exposure_targets']:result['dividend_target_percent']=result['exposure_targets']['dividend']
 return result
