"""Goal-based reference allocation. Public principles + explicit local rules, never trades."""
import hashlib,json,math
from datetime import date
from exposure import LABELS

VERSION='2026-11-30.investable'
REVIEWED='2026-11-06'
SOURCES=[
 dict(key='buffett',title='巴菲特：2013年股东信',date='2014-02-28',kind='原始策略',url='https://www.berkshirehathaway.com/letters/2013ltr.pdf',summary='为特定信托提出90%低费率标普500、10%短期美国国债的长期安排；不是适合所有人的比例，也不是10%回报承诺。'),
 dict(key='suitability',title='Vanguard：先确定适合的资产组合',date=None,kind='配置原则',url='https://retirementplans.vanguard.com/VGApp/pe/PubQuizActivity?Step=start',summary='目标、投资期限、风险承受能力和财务状况共同决定配置；不能只看想赚多少。'),
 dict(key='emergency',title='FINRA：先建立应急金',date=None,kind='现金预留',url='https://syndication.finra.org/content/start-your-financial-road-trip-emergency-fund',summary='应急金通常覆盖3至6个月生活支出。本工具以6个月作为可修改的保守起点。'),
 dict(key='dividend',title='Vanguard：红利权益的角色',date='2025-08-26',kind='研究原则',url='https://corporate.vanguard.com/content/corporatesite/us/en/corp/articles/inside-minds-equity-income-fund-investors.html',summary='红利权益可提供不同的权益风格和现金流，但仍承担股票风险，不能替代债券。'),
 dict(key='gold',title='DBS CIO：黄金的战略配置作用',date='2026-09-25',kind='机构观点',url='https://www.dbs.com.sg/treasures-private-client/aics/investment-strategy/templatedata/article/generic/data/en/CIO/092026/260925CIOP2.xml',summary='该行对均衡组合提出5%至10%黄金的参考。本工具采用长期资金5%的起点，并按风险预算压缩；不是普适最优比例。'),
 dict(key='outlook',title='Vanguard：长期资本市场参考',date='2026-10-21',kind='长期参考',url='https://corporate.vanguard.com/content/corporatesite/us/en/corp/vemo/vemo-return-forecasts.html',summary='2026年9月底模型给出美国股票未来10年年化4.8%至6.8%的美元名义区间。不是标普单只基金或人民币组合预测，也不能外推为逐年收益。')]
SHOCK={'cash':0,'bank_wealth':-8,'short_bond':-8,'long_bond':-15,'bond':-10,'sp500':-50,'global_index':-50,'nasdaq100':-60,'other_index':-55,'dividend':-50,'stocks':-60,'active_equity':-55,'multi_asset':-25,'gold':-30,'restricted':0,'other':-50}
PROFILE_DEFAULTS=dict(max_drawdown_percent=None,monthly_expenses_cny=None,near_term_need_cny=None,emergency_months=6,long_term_years=10)

def validate_profile(data):
 if not isinstance(data,dict) or set(data)-set(PROFILE_DEFAULTS):raise ValueError('配置资料字段无效')
 result={}
 for key,default in PROFILE_DEFAULTS.items():
  value=data.get(key,default)
  if value in ('',None):result[key]=None;continue
  if isinstance(value,bool):raise ValueError('配置资料需填写有效数值')
  try:value=float(value)
  except (ValueError,TypeError):raise ValueError('配置资料需填写有效数值') from None
  lo,hi=(0,80) if key=='max_drawdown_percent' else (1,24) if key=='emergency_months' else (5,40) if key=='long_term_years' else (0,1e9)
  if not math.isfinite(value) or not lo<=value<=hi:raise ValueError('配置资料数值超出有效范围')
  result[key]=value
 return result

def build(state):
 settings=state['settings'];pol=state['steward']['policy'];goal=pol['annual_return_goal_percent'];profile={**PROFILE_DEFAULTS,**settings.get('allocation_profile',{})}
 asof=state['as_of'][:10];outlook_stale=(date.fromisoformat(asof)-date(2026,9,30)).days>150
 base=dict(version=VERSION,reviewed_at=REVIEWED,profile=profile,goal_percent=goal,sources=SOURCES,source_note='原始专家观点与本工具规则分别标明；具体建议比例由系统结合个人资料生成，不是专家对你的直接推荐。',outlook_stale=outlook_stale)
 missing=[]
 if goal is None:missing.append('个人长期年化目标')
 if profile['max_drawdown_percent'] is None:missing.append('可接受的整体临时下跌幅度')
 if state.get('missing_fx'):
  return dict(**base,available=False,missing=missing,provisional=True,
              reason='请先更新缺失的估值汇率，再查看配置建议')
 if missing:return dict(**base,available=False,missing=missing,reason='补充'+ '、'.join(missing)+'，系统会自动生成仓位，无需从零填写百分比。')
 total=state['exposure_allocation']['total'];values=state['exposure_allocation']['values'];risk_base=total-state['steward']['liabilities'];restricted=max(0,state['exposure_allocation'].get('restricted_total',0));available=max(0,total)
 if restricted>0 and total<=0:return dict(**base,available=False,missing=[],reason='目前只有公积金等受限资产，尚无可配置资产')
 if total>0 and risk_base<=0:return dict(**base,available=False,missing=[],reason='配置资产扣除融资负债后不足，请先核对负债与还款安排，暂不生成新增风险仓位')
 exp=profile['monthly_expenses_cny'];months=profile['emergency_months'] or 6;years=profile['long_term_years'] or 10;dd=profile['max_drawdown_percent']
 fixed_cash=pol.get('cash_floor_cny') or 0
 emergency_request=max(fixed_cash,exp*months if exp is not None else available*.10)
 need=profile['near_term_need_cny'];planned_request=need or 0
 emergency=min(available,emergency_request);planned=min(max(0,available-emergency),planned_request);long_term=max(0,available-emergency-planned)
 provisional=exp is None or need is None or bool(state['steward']['attention'])
 notes=[]
 if state['steward']['attention']:notes.append(f"有{len(state['steward']['attention'])}项估值需更新，目标金额先按最近保存值参考，更新后再复核。")
 if exp is None:notes.append('必要生活支出未填：应急金暂按可配置资产10%预留，尚不能确认覆盖几个月。')
 if need is None:notes.append('近期大额用款未填：尚未扣除专项资金，不代表你未来没有用款。')
 if emergency_request+planned_request>available:notes.append('已知应急和近期需求超过可配置余额，优先现金，不以借款填补投资仓位。')
 notes.append(f'长期资金按至少{years:g}年的持有计划配置；应急及近期资金不要求长期锁定。')
 if state['steward']['liabilities']>0:notes.append('账本仍有融资负债，请先核对利率及还款安排；建议不增加杠杆，未计借款成本。')
 bank_known=sum(p['base_value'] for p in state['positions'] if p['exposure_group']=='bank_wealth' and settings.get('allocation_risk_overrides',{}).get(p['id'],{}).get('band')=='low' and p['include_allocation'])
 direct=sum(p['base_value'] for p in state['positions'] if p['exposure_group']=='stocks' and p.get('strategy')=='direct' and p['include_allocation'])
 desired=0 if goal<=2 else .20 if goal<=3 else .35 if goal<=4 else .45 if goal<=5 else .55 if goal<=6 else .65 if goal<=7 else .75 if goal<=8 else .85 if goal<=10 else .90
 time_cap=.60 if years<10 else .90;desired=min(desired,time_cap)
 gold=.05 if goal>=3 and dd>=10 else 0
 def weights(equity,gold_ratio):
  w={k:0.0 for k in LABELS};w['cash']=.05;w['gold']=gold_ratio
  w['dividend']=equity*.20
  w['nasdaq100']=min(.05,equity*.10) if goal>=7 and dd>=30 else 0
  w['stocks']=min(.05,equity*.10) if direct>0 else 0
  core=max(0,equity-w['dividend']-w['nasdaq100']-w['stocks'])
  w['sp500']=core*.60 if values.get('sp500',0)>0 else 0
  w['global_index']=core-w['sp500']
  defensive=max(0,1-sum(w.values()))
  w['bank_wealth']=min(defensive*.30,bank_known/long_term) if long_term>0 and bank_known>0 else 0
  bond=defensive-w['bank_wealth'];w['long_bond']=bond*.20 if dd>=30 else 0;w['short_bond']=bond-w['long_bond']
  return w
 equity=desired;w=weights(equity,gold)
 stress=lambda w:sum(-SHOCK[k]*v for k,v in w.items())*(long_term/risk_base if risk_base>0 else 1)
 while equity>0 and stress(w)>dd+1e-9:
  equity=max(0,equity-.01);w=weights(equity,gold)
 if stress(w)>dd+1e-9:
  factor=dd/stress(w) if stress(w)>0 else 0
  w={k:(v*factor if k!='cash' else v) for k,v in w.items()};w['cash']=1-sum(v for k,v in w.items() if k!='cash')
 if total>0:
  targets={k:round(100*v*long_term/total,2) for k,v in w.items()}
  targets['cash']=round(targets['cash']+100*(emergency+planned)/total,2);targets['restricted']=0
 else:targets={k:round(v*100,2) for k,v in w.items()}
 targets['cash']=round(targets['cash']+100-sum(targets.values()),2)
 reasons={
 'cash':'先留应急金和明确近期用款；长期仓另留5%调配现金。活期、货基和逆回购到账条件不同。',
 'short_bond':'用于防守仓，优先高质量、短久期；不按高票息选信用风险未知的产品，不视为保本。',
 'long_bond':'仅在较高波动接受度下留少量长期债券；利率敏感度高，不是应急资金。',
 'bank_wealth':'仅给已有且风险说明已核对的低波动理财留部分防守预算；等待赎回窗口逐步调整，不自动认定到期可取。',
 'sp500':'用已有低成本标普仓作为核心的一部分，兼顾费用与调整成本；不再把全部权益集中于单一市场。',
 'global_index':'即使目前未持有，也评估全球宽基以扩展地区分散；与标普有美国成分重叠，不把二者当完全独立资产。',
 'dividend':'主动留出红利权益预算，补充成长持仓的风格和现金流；仍属于股票，不替代债券，避免只追最高股息率。',
 'nasdaq100':'只作为有限成长卫星仓，限制与宽基及雇主股票叠加的科技集中度。',
 'stocks':'已有个股与公司激励纳入小额卫星预算；不因浮亏大就追加同一公司，新资金优先填宽基、红利等不足。',
 'gold':'即使目前仓位很少也纳入评估，作为长期小比例分散配置；不产生利息或股息，可能与股票同时下跌。',
 'restricted':'公积金按现有金额保留，包含在全资产视角中，不把它当作可以买基金的钱。'}
 if settings.get('dividend_market_preference','CN_A')=='CN_A':reasons['dividend']+=' 红利新增方向优先A股，可在自选与榜单调整主要市场。'
 rows=[]
 for key,target in targets.items():
  current=values.get(key,0)
  if target==0 and current==0:continue
  amount=total*target/100 if total>0 else None
  rows.append(dict(key=key,label=state['exposure_allocation']['labels'].get(key,LABELS[key]),current_value=current,current_percent=current/total*100 if total else 0,target_percent=target,target_amount=amount,gap=None if amount is None else amount-current,reason=reasons.get(key,'没有为了覆盖所有类别而分配；资料和费用核对前不增加此方向。'),new_direction=current<max(1,total*.001) and target>0,stress_shock_percent=SHOCK[key]))
 actual_stress=sum(-SHOCK[k]*v/100 for k,v in targets.items())*(total/risk_base if risk_base>0 else 1)
 goal_note='收益目标作为偏好输入，未计算达标概率，也没有把目标当成收益预测。'
 if goal>6.8 and not outlook_stale:goal_note=f'{goal:g}%目标偏积极，超过已核验机构对美国股票长期参考区间上沿。本方案优先照顾你的{dd:g}%回撤偏好，不能证明能达到收益目标；该机构区间为美元口径，不能套算人民币组合。'
 if outlook_stale:goal_note='机构季度收益参考需要更新，暂不据旧区间评价目标可达性；仓位仍按资金用途和风险约束生成。'
 notes.extend(['红利权益与黄金是主动评估后的配置方向，不取决于你当前是否持有。','建议先以新增资金和理财到期款修正缺口；不自动卖出，不忽略税费、限购和交易门槛。','未来购房等计划明确时，先重新切出近期专项用款，再调整长期投资，不要求整笔资产始终不动。'])
 from wealth_steward import adoption_issuer_limit
 issuer_limit=adoption_issuer_limit(settings)
 # Preserve the fingerprint of existing recommendations with the original 5% cap.
 inputs=[VERSION,goal,profile,targets,round(emergency_request,2),round(planned_request,2)]
 if issuer_limit!=5:inputs.append(issuer_limit)
 digest=hashlib.sha256(json.dumps(inputs,sort_keys=True).encode()).hexdigest()
 return dict(**base,available=True,missing=[],reason='已依据目标、资金用途和回撤偏好生成建议。',targets=targets,rows=rows,single_issuer_pct=issuer_limit,fingerprint=digest,provisional=provisional,buckets=dict(emergency=emergency,emergency_requested=emergency_request,near_term=planned,near_term_requested=planned_request,long_term=long_term,restricted=restricted,total=total,unfunded=max(0,emergency_request+planned_request-available),monthly_expenses=exp,daily_cash=max(fixed_cash,min(emergency,exp*2 if exp is not None else emergency)),emergency_months=months,long_term_years=years),equity_percent=round(sum(targets.get(k,0) for k in ('sp500','global_index','dividend','stocks','nasdaq100','other_index','active_equity')),2),stress_loss_percent=round(actual_stress,2),stress_note='损失按配置资产扣负债后的净额比较。这是一次假设性压力试算，不是实际最大回撤预测；实际市场、信用、流动性和汇率风险可能更差。',stress_assumptions=SHOCK,goal_note=goal_note,notes=notes,method='先分应急、近期、长期与受限资金。可修改的默认起点：应急6个月生活费，长期仓5%调配现金、5%黄金，权益内20%红利，其余以宽基为核心；成长和个股卫星设上限。收益期望给初始权益倾向，再以现金和压力预算限制。具体比例是系统结合公开原则生成的起始方案，不是专家原文或唯一最优解。',opportunities=sorted([r for r in rows if r['gap'] is not None and r['gap']>0 and r['key'] not in ('cash','restricted')],key=lambda r:r['gap'],reverse=True))
