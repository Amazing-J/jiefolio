"""Dated stock research, personal review conditions and immutable observations.

All account data stays in the current Store. Research never changes valuation,
positions, cash, ledger, allocation settings or broker state.
"""
from datetime import date, datetime, timedelta
import hashlib
import json
import math
import re
import threading
import uuid
from contextlib import nullcontext
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

from connectors import canonical, market_currency, TZ
from portfolio_tools import now, today
import stock_financial_review
import earnings_changes
import thesis_reviews
import research_source_status
import refresh_policy

METHOD = '依据已保存持仓、行情及带来源资料作规则研究；历史走势不是收益预测，资料缺失不视为风险已排除，不生成买卖总分。'


def init_schema(db):
    thesis_reviews.init_schema(db)
    db.executescript('''
      CREATE TABLE IF NOT EXISTS stock_research_cache(symbol TEXT,currency TEXT,data TEXT NOT NULL,
        updated_at TEXT NOT NULL,error TEXT NOT NULL DEFAULT '',PRIMARY KEY(symbol,currency));
      CREATE TABLE IF NOT EXISTS stock_research_notes(symbol TEXT,currency TEXT,thesis TEXT NOT NULL,
        review_date TEXT NOT NULL,conditions TEXT NOT NULL,updated_at TEXT NOT NULL,PRIMARY KEY(symbol,currency));
      CREATE TABLE IF NOT EXISTS stock_research_reports(id TEXT PRIMARY KEY,subject_key TEXT NOT NULL,
        created_at TEXT NOT NULL,fingerprint TEXT NOT NULL,data TEXT NOT NULL,UNIQUE(subject_key,fingerprint));
      CREATE TABLE IF NOT EXISTS stock_research_state(key TEXT PRIMARY KEY,data TEXT NOT NULL);
    ''')


def _finite(value, minimum=None):
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (ValueError, TypeError):
        return None
    return value if math.isfinite(value) and (minimum is None or value >= minimum) else None


def _dated(value, max_age=None):
    try:
        dt = date.fromisoformat(str(value)[:10])
        age = (date.fromisoformat(today())-dt).days
        return 0 <= age and (max_age is None or age <= max_age)
    except (ValueError, TypeError):
        return False


def _identity(symbol, currency):
    if currency not in ('CNY', 'HKD', 'USD') or not isinstance(symbol, str):
        raise ValueError('股票代码或币种无效')
    symbol = canonical(symbol.strip(), currency)
    if not re.fullmatch(r'[A-Za-z0-9^=._-]{1,35}', symbol) or market_currency(symbol) != currency:
        raise ValueError('股票代码与市场币种不符')
    return symbol, currency


def _is_stock(row):
    name = str(row.get('name') or '').upper()
    return (row.get('asset_class') == 'equity' and row.get('strategy') == 'direct'
            and row.get('provider') != 'fund_nav' and not row.get('is_snapshot')
            and not row.get('amount_only') and not any(x in name for x in ('ETF', '基金', '杠杆', '反向')))


def _subject_identity(row, *, held):
    if not _is_stock(row) or (held and (_finite(row.get('quantity'), 0) or 0) <= 0):
        return None
    try:
        symbol = row.get('quote_symbol') if held else None
        return _identity(symbol or row.get('symbol'), row.get('currency'))
    except ValueError:
        return None


def subjects(store, state=None):
    state = state or store.overview()
    result = {}
    for p in state['positions']:
        identity = _subject_identity(p, held=True)
        if not identity:
            continue
        symbol, curr = identity
        key = symbol+'|'+curr
        entry = result.setdefault(key, dict(key=key, symbol=symbol, currency=curr, name=p['name'], positions=[], watches=[]))
        entry['positions'].append(p)
    with store.db() as db:
        watches = [dict(r) for r in db.execute('SELECT * FROM watchlist WHERE active=1')]
    for w in watches:
        identity = _subject_identity(w, held=False)
        if not identity:
            continue
        symbol, curr = identity
        key = symbol+'|'+curr
        entry = result.setdefault(key, dict(key=key, symbol=symbol, currency=curr, name=w['name'], positions=[], watches=[]))
        entry['watches'].append(w)
    return result


def _has_subjects(db):
    """Check eligibility without building an overview or loading research history."""
    for row in db.execute('''SELECT name,symbol,currency,provider,asset_class,strategy
                             FROM watchlist WHERE active=1'''):
        if _subject_identity(dict(row), held=False):
            return True
    amount_only = None
    for row in db.execute('''SELECT p.id,p.name,p.symbol,p.quote_symbol,p.currency,p.provider,
                                    p.asset_class,p.strategy,p.is_snapshot,p.quantity
                             FROM positions p JOIN accounts a ON a.id=p.account_id WHERE p.active=1'''):
        if not _subject_identity(dict(row), held=True):
            continue
        # Match Store.overview's amount-only flag for manual unit balances.
        if row['provider'] == 'manual' and row['quantity'] == 1:
            if amount_only is None:
                saved = db.execute("SELECT value FROM settings WHERE key='amount_only_positions'").fetchone()
                amount_only = json.loads(saved[0]) if saved else []
            if row['id'] in amount_only:
                continue
        return True
    return False


def _ranking_company_allowed(symbol, currency, original=None, previous=None):
    """Pure company gate shared by list affordances and selected research."""
    try:
        symbol,currency=_identity(symbol,currency)
    except ValueError:
        return False
    original={} if original is None else original
    previous={} if previous is None else previous
    for value in (original,previous):
        if not isinstance(value,dict) or (value and (value.get('symbol')!=symbol or value.get('currency')!=currency)):
            return False
        kind=str(value.get('security_type') or '').upper()
        if kind and kind!='EQUITY':return False
    import dividend_discovery
    default=any((symbol,currency)==row[:2] for row in dividend_discovery.DEFAULT_CANDIDATES)
    return default or str(original.get('security_type') or '').upper()=='EQUITY'


def _selected_subject(store, symbol, currency, state=None, targets=None):
    """Resolve a clicked company without silently subscribing to every candidate.

    Personal subjects keep their existing semantics. Unwatched public rows must
    be a disclosed default company or a company-identified candidate cached in
    this user's ledger; arbitrary codes and identified ETFs are not admitted.
    """
    symbol,currency=_identity(symbol,currency);key=symbol+'|'+currency
    targets=targets if targets is not None else subjects(store,state)
    if key in targets:return targets[key]
    import dividend_discovery
    with store.db() as db:
        cached=db.execute('SELECT data FROM dividend_discovery_cache WHERE symbol=? AND currency=?',(symbol,currency)).fetchone()
        research=db.execute('SELECT data FROM stock_research_cache WHERE symbol=? AND currency=?',(symbol,currency)).fetchone()
    original=json.loads(cached[0]) if cached else {}
    previous=json.loads(research[0]) if research else {}
    for value in (original,previous):
        if not isinstance(value,dict) or (value and (value.get('symbol')!=symbol or value.get('currency')!=currency)):
            raise ValueError('候选研究资料的股票身份或币种不符')
    seed=dividend_discovery.candidates(store,state).get((symbol,currency))
    if seed is None and str(original.get('security_type') or '').upper()=='EQUITY':
        seed=dict(symbol=symbol,currency=currency,name=original.get('name') or symbol)
    if seed is None:raise ValueError('该股票不在当前持仓、有效自选或已核验的榜单候选中')
    kinds=[str(value.get('security_type') or '').upper() for value in (original,previous)]
    if any(kind and kind!='EQUITY' for kind in kinds):
        raise ValueError('该候选被数据源识别为非公司股票，不使用个股公司分析')
    if not _ranking_company_allowed(symbol,currency,original,previous):
        raise ValueError('榜单候选的公司股票身份尚未核验，请先更新候选资料')
    return dict(key=key,symbol=symbol,currency=currency,name=seed['name'],positions=[],watches=[],analysis_scope='ranking')


def _load(store):
    with store.db() as db:
        cache = {(r['symbol'], r['currency']): {**json.loads(r['data']), '_fetched_at':r['updated_at'], '_error':r['error']}
                 for r in db.execute('SELECT * FROM stock_research_cache')}
        notes = {(r['symbol'], r['currency']): dict(text=r['thesis'], review_date=r['review_date'],
                 conditions=json.loads(r['conditions']), updated_at=r['updated_at']) for r in db.execute('SELECT * FROM stock_research_notes')}
        profiles = [dict(r) for r in db.execute('SELECT * FROM market_profiles')]
        control = {r['key']:json.loads(r['data']) for r in db.execute('SELECT * FROM stock_research_state')}
        history = {}
        for r in db.execute('SELECT * FROM stock_research_reports ORDER BY created_at DESC,rowid DESC'):
            rows = history.setdefault(r['subject_key'], [])
            if len(rows) < 12:
                rows.append(dict(id=r['id'], at=r['created_at'], **json.loads(r['data'])))
    return cache, notes, profiles, control, history


def _state(store, **values):
    with store.db() as db:
        for key, value in values.items():
            db.execute('INSERT OR REPLACE INTO stock_research_state VALUES(?,?)', (key,json.dumps(value,ensure_ascii=False)))


def _profile(subject, profiles):
    matches = []
    for raw in profiles:
        if raw['currency'] != subject['currency'] or raw['provider'] != 'yahoo':
            continue
        try:
            symbol, curr = _identity(raw['symbol'], raw['currency'])
        except ValueError:
            continue
        if symbol == subject['symbol']:
            p = json.loads(raw['data'])
            if p.get('currency') and p['currency'] != subject['currency']:
                continue
            matches.append({**p, '_error':raw['error'], '_fetched_at':raw['updated_at']})
    return max(matches, key=lambda p:(p.get('quote_date',''),p.get('_fetched_at','')), default={})


def _price(research, profile):
    history, seen = [], {}
    for row in research.get('history') or []:
        value = _finite(row.get('adjusted_close', row.get('close')), .000000001)
        if not _dated(row.get('date')) or value is None:
            continue
        dt = row['date'][:10]
        if dt in seen and seen[dt] != value:
            return dict(value=None, date=None, history=[], quality='conflict', error='调整日线存在同日冲突，未计算走势')
        seen[dt] = value
    history = [dict(date=dt,close=v) for dt,v in sorted(seen.items())]
    last = history[-1] if history else {}
    quote_ok = (_dated(profile.get('quote_date'),7) and not profile.get('_error') and _finite(profile.get('price'), .000000001) is not None
                and (not last or profile['quote_date']>=last['date']))
    raw_last = next((r for r in reversed(research.get('history') or []) if r.get('date') == last.get('date')), {})
    result = dict(value=profile.get('price') if quote_ok else raw_last.get('raw_close'),
                  date=profile.get('quote_date') if quote_ok else last.get('date'),
                  source=profile.get('quote_source') or profile.get('source') if quote_ok else research.get('source'),
                  history=history[-520:], history_date=last.get('date'), adjustment=research.get('history_adjustment'),
                  change_1d=None, return_30d=None, return_1y=None, drawdown=None, ma200=None,
                  quality='available' if history and _dated(last.get('date'), 7) else 'stale' if history else 'missing')
    quote = research.get('quote') or {}
    if (_dated(quote.get('date'), 7) and _finite(quote.get('price'), .000000001) is not None
            and (not result.get('date') or quote['date'] > result['date']
                 or not quote_ok and quote['date'] == result['date'])):
        result.update(value=quote['price'], date=quote['date'], source=quote.get('source'),
                      source_url=quote.get('source_url'))
    raw_points = {}
    raw_conflict = False
    for row in research.get('raw_history') or []:
        value = _finite(row.get('raw_close'), .000000001)
        dt = row.get('date')
        if not _dated(dt) or value is None:
            continue
        if dt in raw_points and raw_points[dt] != value:
            raw_conflict = True
        raw_points[dt] = value
    raw_history = [] if raw_conflict else [dict(date=dt, close=v) for dt, v in sorted(raw_points.items())]
    result['raw_history'] = raw_history[-520:]
    result['raw_history_date'] = raw_history[-1]['date'] if raw_history else None
    result['raw_history_note'] = '未复权收盘价，仅供价格观察；除权除息可能形成跳变，不计算区间回报或回撤。'
    if raw_history and (not result.get('date') or raw_history[-1]['date'] > result['date']):
        meta = research.get('raw_history_meta') or {}
        result.update(value=raw_history[-1]['close'], date=raw_history[-1]['date'],
                      source=meta.get('source'), source_url=meta.get('source_url'))
    if not history:
        return result
    end = date.fromisoformat(last['date'])
    year_cut = end-timedelta(days=365)
    month_cut = end-timedelta(days=30)
    past = lambda cut: next((p for p in reversed(history) if p['date'] <= cut.isoformat()), None)
    for key, cut in (('return_30d',month_cut),('return_1y',year_cut)):
        base = past(cut)
        if base and (cut-date.fromisoformat(base['date'])).days <= 7:
            result[key] = last['close']/base['close']-1
    if len(history)>1 and (end-date.fromisoformat(history[-2]['date'])).days <= 7:
        result['change_1d'] = last['close']/history[-2]['close']-1
    yearly = [p['close'] for p in history if p['date'] >= year_cut.isoformat()]
    year_rows=[p for p in history if p['date'] >= year_cut.isoformat()]
    dense=result['return_1y'] is not None and len(year_rows)>=200 and all((date.fromisoformat(b['date'])-date.fromisoformat(a['date'])).days<=14 for a,b in zip(year_rows,year_rows[1:]))
    if result['return_1y'] is not None and dense:
        result['drawdown'] = max(0,1-last['close']/max(yearly))
    result['drawdown_sample_complete']=dense
    if len(history)>=200:
        tail = history[-200:]
        if all((date.fromisoformat(b['date'])-date.fromisoformat(a['date'])).days <= 14 for a,b in zip(tail,tail[1:])):
            result['ma200'] = sum(x['close'] for x in tail)/200
            result['deviation_ma200'] = last['close']/result['ma200']-1
    return result


def _portfolio(subject, state):
    positions = subject['positions']
    value = sum(p['base_value'] for p in positions)
    gross = state['steward']['gross_assets']
    issuer_ids = {p['id'] for p in positions}
    related = [g for g in state['steward']['issuers'] if issuer_ids.intersection(g['positions'])]
    issuer = max(related,key=lambda g:g['value'],default={})
    issuer_value=sum(g['value'] for g in related) if related else value
    issuer_weight=issuer_value/gross if gross else None
    policy=state['steward']['policy']
    over_limit=bool(policy.get('confirmed') and policy.get('single_issuer_limit_percent') is not None and issuer_weight is not None and issuer_weight*100>policy['single_issuer_limit_percent'])
    employer = any(p.get('employer_grant') for p in positions)
    known = bool(positions) and not employer and all(p.get('cost_basis') is not None and p['cost_basis']>0 for p in positions)
    cost = sum(p['cost_basis']*state['fx'][p['currency']]['rate'] for p in positions) if known else None
    return dict(value_cny=value,weight=value/gross if gross else None,denominator='全部正资产（含受限资产）',note='按已记录的全部正资产计算占比，含受限资产；不重复累计自选。',
                accounts=sorted({p['account'] for p in positions}), issuer=issuer.get('name'),
                issuer_weight=issuer_weight,issuer_value_cny=issuer_value,issuer_over_limit=over_limit,
                profit_cny=value-cost if cost is not None else None,return_on_cost=value/cost-1 if cost else None,
                employer_grant=employer,cost_complete=known,position_count=len(positions),
                valuation_dates=sorted({p['quote_date'] for p in positions}),
                valuation_issues=[p['name'] for p in positions if p.get('quote_status') in ('stale','error','pending') or p.get('sync_error')])


def _financials(research):
    f = dict(research.get('financials') or {})
    reports = [r for r in f.get('reports',[]) if _dated(r.get('period_end'))]
    f['reports'] = sorted(reports,key=lambda r:r['period_end'],reverse=True)
    f['latest'] = f['reports'][0] if reports else None
    if f['latest']:
        for field in ('source','source_url'):
            if f['latest'].get(field):f[field]=f['latest'][field]
    annual = [r for r in f['reports'] if r.get('period_type')=='annual']
    f['revenue_growth_yoy'] = None
    if len(annual)>=2:
        a,b=annual[:2]
        distance=(date.fromisoformat(a['period_end'])-date.fromisoformat(b['period_end'])).days
        va,vb=_finite(a.get('revenue')), _finite(b.get('revenue'),.000000001)
        comparable=(a.get('unit')==b.get('unit')=='currency_units'
                    and a.get('scope')==b.get('scope')
                    and (a.get('source') or f.get('source'))==(b.get('source') or f.get('source')))
        if comparable and 330<=distance<=400 and a.get('currency') and a.get('currency')==b.get('currency') and va is not None and vb:
            f['revenue_growth_yoy']=va/vb-1
    return f


def _merge_financial_report(old, new):
    """Retain old numbers without certifying their units/signs with new metadata."""
    result={**old,**{k:v for k,v in new.items() if v is not None}}
    fields=(*stock_financial_review.FIELDS,'operating_income')
    fresh=[key for key in fields if new.get(key) is not None]
    retained=[key for key in fields if old.get(key) is not None and new.get(key) is None]
    if (fresh and new.get('unit')!='currency_units') or (retained and old.get('unit')!='currency_units'):
        result['unit']=None
        result['unit_issue']='部分沿用字段的金额单位未核实，不能用本次元数据补证。'
    elif fresh or retained:
        result['unit']='currency_units';result.pop('unit_issue',None)
    if 'capital_expenditure' in retained:
        result['capital_expenditure_convention']=old.get('capital_expenditure_convention')
    evidence={}
    for key in fields:
        owner=new if key in fresh else old
        if owner.get(key) is None:continue
        supplied=owner.get('field_evidence')
        observation=supplied.get(key) if isinstance(supplied,dict) else None
        evidence[key]=dict(observation) if isinstance(observation,dict) else dict(
            value=owner[key],period_end=owner.get('period_end'),period_type=owner.get('period_type'),
            currency=owner.get('currency'),unit=owner.get('unit'),source=owner.get('source'),
            source_url=owner.get('source_url'),capital_expenditure_convention=owner.get('capital_expenditure_convention') if key=='capital_expenditure' else None)
    result['field_evidence']=evidence
    if retained:result['retained_fields']=retained
    else:result.pop('retained_fields',None)
    return result


def _item(subject, state, research, profile, note, history):
    key=subject['key']; price=_price(research,profile); portfolio=_portfolio(subject,state)
    company=dict(research.get('company') or {}); metrics=company.get('metrics') or {}
    valuation={};valuation_evidence=[]
    for name in ('pe_ttm','pb','market_cap'):
        cached=_finite(profile.get(name)) if _dated(profile.get('quote_date'),7) and not profile.get('_error') else None
        observation=metrics.get(name) or {}
        public=_finite(observation.get('value')) if _dated(observation.get('as_of'),7) else None
        valuation[name]=cached if cached is not None else public
        if valuation[name] is not None:
            valuation_evidence.append(dict(label={'pe_ttm':'市盈率TTM','pb':'市净率','market_cap':'市值'}[name],value=valuation[name],
                date=profile.get('quote_date') if cached is not None else observation.get('as_of'),
                source=profile.get('source') if cached is not None else observation.get('source'),
                url=observation.get('source_url') if cached is None else None,status='available'))
    valuation.update(date=max((e['date'] for e in valuation_evidence if e.get('date')),default=None),
                     source='；'.join(dict.fromkeys(e['source'] for e in valuation_evidence if e.get('source'))),currency=subject['currency'])
    dividend=dict(ttm_dividend=profile.get('ttm_dividend') if _dated(profile.get('ttm_as_of'),14) else None,
                  date=profile.get('ttm_as_of'),source=profile.get('source'),calendar=profile.get('dividend_calendar',[]),ttm_yield=None)
    if dividend['ttm_dividend'] is not None and _finite(price['value'],.000000001):
        dividend['ttm_yield']=dividend['ttm_dividend']/price['value']
    gaps=list(research.get('errors') or [])
    if research.get('_error'):gaps.append('研究资料更新失败，保留旧值：'+research['_error'])
    if profile.get('_error'):gaps.append('主行情资料更新失败：'+profile['_error'])
    if price.get('quality')!='available':gaps.append('已收盘调整日线缺失或日期偏旧，走势观察待更新')
    if price.get('quality')=='available' and not price.get('drawdown_sample_complete'):gaps.append('近一年日线样本不足或间隔过长，未计算高点回落指标')
    if research.get('security_type') and research['security_type']!='EQUITY':gaps.append('数据源标记为非公司股票，请核对持仓分类；不使用公司研究模板作交易判断')
    financials=_financials(research)
    financial_review=stock_financial_review.build(financials,company,name=subject['name'],
        security_type=research.get('security_type'),as_of=today())
    if not financials.get('reports'):gaps.append('业绩与现金流报表尚未取得，不能核验公司经营变化')
    if not any(valuation.get(x) is not None for x in ('pe_ttm','pb')):gaps.append('估值指标待核验，未据价格涨跌判断便宜或昂贵')
    if not note.get('text'):gaps.append('尚未填写持有或关注理由，无法自动核验原始判断')
    events=[e for e in research.get('events',[]) if e.get('symbol')==subject['symbol'] and _dated(e.get('date'),30)]
    if not events:gaps.append('尚无可核验的近期资讯；不表示没有重要事件')
    if events:gaps.append('资讯或公告索引按来源标的关联展示，公告及报道事实仍需核验原文')
    if portfolio['valuation_issues']:gaps.append('部分持仓估值滞后或失败，仓位及成本表现需核对')
    previous=history[0] if history else None
    if previous and (previous.get('price') or {}).get('history_date')==price.get('history_date') and (previous.get('price') or {}).get('value')==price.get('value'):
        previous=history[1] if len(history)>1 else None
    changes=[]
    earnings_review = earnings_changes.build({**research, 'name': subject['name'], 'financials': financials},
        previous=previous, thesis=note, as_of=today())
    def add(kind,label,detail,severity='info',dt=None):
        changes.append(dict(type=kind,label=label,detail=detail,severity=severity,date=dt or price.get('date') or today()))
    if research.get('security_type') and research['security_type']!='EQUITY':
        add('classification','请核对证券分类','资料源标记为ETF或其他非公司股票，已停止公司财报和资讯分析；持仓分类不会被自动改写。','warning')
    if portfolio.get('issuer_over_limit'):
        add('issuer','单家公司仓位需复核',f"{portfolio['issuer']}跨账户、跨上市市场合计占全部正资产{portfolio['issuer_weight']:.1%}，超过已确认上限。",'warning')
    conditions=note.get('conditions') or {}
    limit=conditions.get('max_weight_percent')
    if limit is not None and portfolio['weight'] is not None and portfolio['weight']*100>=limit:
        add('weight','触发个人仓位复核条件',f"当前证券占比{portfolio['weight']:.1%}，已达到你设置的{limit:g}%观察上限。",'warning')
    limit=conditions.get('max_drawdown_percent')
    if limit is not None and price.get('drawdown') is not None and price.get('quality')=='available' and price['drawdown']*100>=limit:
        add('drawdown','触发个人回落复核条件',f"调整收盘价较近一年高点回落{price['drawdown']:.1%}，达到你设置的{limit:g}%；这不是账户最大回撤。",'warning',price.get('history_date'))
    if note.get('review_date') and note['review_date']<=today():
        add('review','已到计划复核日','结合新资料重新检查持有理由和观察条件。','warning',note['review_date'])
    if portfolio.get('employer_grant'):
        add('employer','工作收入与公司风险一起看','包含公司股票激励；未按零买入成本计算投资收益率。')
    latest=financials.get('latest') or {}
    cash_check=next(c for c in financial_review['checks'] if c['key']=='cash_conversion')
    cash_ratio=cash_check['value'] if cash_check['status']=='calculated' else None
    if cash_ratio is not None and cash_ratio<0:
        add('cashflow','盈利与经营现金流方向不同',f"{financial_review['period_end']}年度标签报表净利润为正、经营现金流为负；请核对现金回款及营运资金变化。",'warning',financial_review['period_end'])
    elif cash_ratio is not None and cash_ratio<1:
        add('cashflow','核对利润与现金回款',f"{financial_review['period_end']}年度标签报表经营现金流低于净利润，需结合业务、营运资金和资本开支一起复核。",dt=financial_review['period_end'])
    if latest and not _dated(latest.get('period_end'),550):gaps.append('最近取得的财务报告期较旧，不能当作最新经营状态')
    if previous:
        old=previous.get('price') or {}; dt=old.get('history_date')
        base=next((p['close'] for p in price.get('history',[]) if p['date']==dt),None)
        if base and price.get('history_date') and price['history_date']>dt and price.get('quality')=='available':
            change=price['history'][-1]['close']/base-1
            add('price','与上次研究比较',f'同源调整收盘序列变化{change:+.2%}；比较基准为{dt}。',dt=price['history_date'])
        old_period=(previous.get('financials',{}).get('latest') or {}).get('period_end')
        new_period=(financials.get('latest') or {}).get('period_end')
        if new_period and old_period and new_period>old_period:
            add('financial','取得新一期财务资料',f'最新报告期由{old_period}更新为{new_period}；需结合报表币种和口径复核。',dt=new_period)
        old_ids={e.get('id') for e in previous.get('events',[])}
        new_events=[e for e in events if e.get('id') not in old_ids]
        if new_events:add('event','新增相关资讯',f"{len(new_events)}条带来源的相关资讯，打开原文核验；未自动推断利好或利空。",dt=max(e['date'][:10] for e in new_events))
    elif events:
        add('event','近期相关资讯',f'{len(events)}条近期资讯待核对，保留发布时间及原始来源。',dt=max(e['date'][:10] for e in events))
    if price.get('quality')!='available' or research.get('_error') or profile.get('_error'):
        add('quality','研究资料需要更新','部分证据缺失、日期偏旧或本次获取失败，判断范围已受限。','warning')
    changed=any(c['type'] in ('price','financial','event') for c in changes)
    headline=next((c['label'] for c in changes if c['severity']=='warning'),None) or ('有资料变化可复看' if previous and changed else '暂无新增资料变化' if previous else '已汇总当前研究资料')
    evidence=[dict(label='研究报价',date=price.get('date'),source=price.get('source'),url=price.get('source_url'),status='available' if _dated(price.get('date'),7) and _finite(price.get('value'),.000000001) is not None else 'missing',value=price.get('value')),
              dict(label='已收盘调整日线',date=price.get('history_date'),source=research.get('source'),url=research.get('source_url'),status=price.get('quality'),note=price.get('adjustment')),
              dict(label='公司财务报表',date=(financials.get('latest') or {}).get('period_end'),source=financials.get('source'),url=financials.get('source_url'),status='available' if financials.get('reports') else 'missing'),*valuation_evidence]
    if price.get('raw_history'):
        meta = research.get('raw_history_meta') or {}
        evidence.append(dict(label='备用未复权日线', date=price['raw_history_date'],
                             source=meta.get('source'), url=meta.get('source_url'),
                             status='partial', note=price['raw_history_note']))
    return dict(key=key,symbol=subject['symbol'],currency=subject['currency'],name=subject['name'],
        analysis_scope=subject.get('analysis_scope','personal'),
        held=bool(subject['positions']),watched=bool(subject['watches']),position_ids=[p['id'] for p in subject['positions']],
        watch_ids=[w['id'] for w in subject['watches']],portfolio=portfolio,company=company,valuation=valuation,dividend=dividend,
        price=price,financials=financials,financial_review=financial_review,earnings_review=earnings_review,
        events=events,changes=changes,summary=headline,evidence=evidence,gaps=list(dict.fromkeys(str(g) for g in gaps if g)),
        source_status=research_source_status.build(research,price=price,financials=financials,company=company,events=events),
        source_schema_version=research.get('source_schema_version'),
        thesis=note or dict(text='',review_date='',conditions={}),history=history,
        updated_at=research.get('_fetched_at'),quality='pending' if not research else 'partial' if gaps else 'ready',
        method=METHOD,comparison_at=previous.get('at') if previous else None)


def summary(store, symbol=None, currency=None):
    state=store.overview(); targets=subjects(store,state)
    cache,notes,profiles,control,history=_load(store)
    selected=None
    if symbol is not None or currency is not None:
        selected='|'.join(_identity(symbol,currency))
        targets={selected:_selected_subject(store,symbol,currency,state,targets)}
    items=[]
    for key,subject in targets.items():
        if selected and key!=selected:continue
        identity=(subject['symbol'],subject['currency'])
        items.append(_item(subject,state,cache.get(identity,{}),_profile(subject,profiles),notes.get(identity,{}),history.get(key,[])))
        items[-1]['review_evidence'] = thesis_reviews.evidence_options(cache.get(identity, {}))
        items[-1]['manual_reviews'] = thesis_reviews.list_reviews(store, *identity)
    priority=lambda f:(not any(c['severity']=='warning' for c in f['changes']),not f['held'],-f['portfolio']['value_cny'],f['key'])
    items.sort(key=priority)
    held=[f for f in items if f['held']]
    current=datetime.now(TZ)
    import stock_research_data
    needs=any(not f['updated_at'] or f.get('source_schema_version')!=stock_research_data.SOURCE_SCHEMA_VERSION
              or (current-datetime.fromisoformat(f['updated_at'])).total_seconds()>21600 for f in items)
    return dict(items=items,attention=held[:3],coverage=dict(held=len(held),watched=sum(f['watched'] for f in items),total=len(items),
                ready=sum(f['quality']=='ready' for f in items),partial=sum(f['quality']=='partial' for f in items),pending=sum(f['quality']=='pending' for f in items)),
                running=getattr(store,'stock_analysis_running',False),needs_refresh=needs,progress=control.get('progress',{}),
                updated_at=control.get('updated_at'),error=control.get('error',''),method=METHOD,
                schedule=refresh_policy.schedule_label('research')+' 公司与年报成功后每7天复核，资讯每日检查；沿用资料保留原日期。',
                next_run=refresh_policy.next_run(current,'research'))


def _freeze(store, item, db=None):
    payload={k:item[k] for k in ('key','symbol','currency','name','summary','portfolio','company','valuation','financials','financial_review','events','thesis','evidence','gaps','source_status')}
    payload['price']={k:v for k,v in item['price'].items() if k not in ('history', 'raw_history')}
    payload['changes']=item['changes']
    payload['earnings_review'] = item.get('earnings_review')
    # Arrival time and comparison wording do not create an endless report loop.
    identity={k:v for k,v in payload.items() if k not in ('changes','summary','source_status','earnings_review')}
    def stable(value):
        if isinstance(value,dict):return {k:stable(v) for k,v in value.items() if k not in ('fetched_at','_fetched_at')}
        if isinstance(value,list):return [stable(v) for v in value]
        if isinstance(value,str) and value.startswith('https://'):
            parts=urlsplit(value)
            return urlunsplit((parts.scheme,parts.netloc,parts.path,urlencode([(k,v) for k,v in parse_qsl(parts.query) if k not in ('period1','period2')]),parts.fragment))
        return value
    fingerprint=hashlib.sha256(json.dumps(stable(identity),sort_keys=True,ensure_ascii=False,allow_nan=False).encode()).hexdigest()
    with (nullcontext(db) if db is not None else store.db()) as db:
        db.execute('INSERT OR IGNORE INTO stock_research_reports VALUES(?,?,?,?,?)', (uuid.uuid4().hex,item['key'],now(),fingerprint,json.dumps(payload,ensure_ascii=False,allow_nan=False)))


def _run(store, selected=None, fetcher=None, scheduled=False):
    try:
        import stock_research_data
        import dividend_discovery
        state=store.overview();targets=subjects(store,state)
        generation=dividend_discovery._public_generation()
        old_generation=_load(store)[3].get('public_cache_generation')
        with store.db() as db:
            native_enabled=store.get_settings(db).get('stock_source')=='futu' and getattr(store,'allow_local_broker',True) is True
        if selected:
            symbol,currency=selected.split('|')
            targets={selected:_selected_subject(store,symbol,currency,state,targets)}
        elif scheduled:
            # Prepare public candidates without adding them to personal watches.
            for seed in dividend_discovery.candidates(store).values():
                key=seed['symbol']+'|'+seed['currency']
                if key in targets:continue
                try:targets[key]=_selected_subject(store,seed['symbol'],seed['currency'],state,targets)
                except ValueError:continue
        _state(store,enabled=True,error='',public_cache_generation=generation,progress=dict(processed=0,total=len(targets)))
        current=datetime.now(TZ)
        slot=refresh_policy.slot(current,'research')
        if selected is None and slot:_state(store,attempt=current.date().isoformat()+'/'+slot)
        errors=[]
        for i,subject in enumerate(targets.values(),1):
            try:
                if scheduled and fetcher is None:
                    with store.db() as db:
                        prior=db.execute('SELECT data FROM stock_research_cache WHERE symbol=? AND currency=?',(subject['symbol'],subject['currency'])).fetchone()
                    previous=json.loads(prior[0]) if prior else None
                    if previous and generation and generation!=old_generation and not stock_research_data._complete_annual(previous.get('financials') or {}):
                        previous=dict(previous,module_checks={**previous.get('module_checks',{}),'financials':None})
                    data=stock_research_data.fetch_research(
                        subject['symbol'],subject['currency'],previous=previous,scheduled=True,native_enabled=native_enabled)
                else:
                    data=stock_research_data.fetch_research(subject['symbol'],subject['currency'],fetcher)
                if data.get('symbol')!=subject['symbol'] or data.get('currency')!=subject['currency']:
                    raise ValueError('研究资料的股票身份或币种不符')
                if native_enabled and fetcher is None and data.get('security_type') in (None,'EQUITY'):
                    modules=[]
                    deferred=set(data.get('deferred_modules') or [])
                    if 'company' not in deferred and (not data.get('company') or data['company'].get('identity_only')):modules.append('company')
                    if 'events' not in deferred and not any(e.get('kind') == 'news' or
                            e.get('kind') in ('announcement','official_announcement','filing') and e.get('original_verified') is not False
                            for e in data.get('events') or []):modules.append('events')
                    if modules:
                        try:
                            import native_stock_research
                            extra=native_stock_research.fetch_research(store,subject['symbol'],subject['currency'],modules=modules)
                            stock_research_data.apply_supplement(data,extra)
                            for module in modules:
                                if extra.get('coverage',{}).get(module):
                                    data.setdefault('module_check_status',{})[module]='available'
                                    data.setdefault('module_checks',{})[module]=now()
                        except Exception as exc:
                            stock_research_data.supplement_failure(data,'富途OpenD（当前账号权限）',modules,exc)
                with store.db() as db:
                    old=db.execute('SELECT data FROM stock_research_cache WHERE symbol=? AND currency=?',(subject['symbol'],subject['currency'])).fetchone()
                    if old:
                        previous=json.loads(old[0])
                        for field, meta_field in (('raw_history', 'raw_history_meta'),):
                            prior = previous.get(field) or []
                            fresh = data.get(field) or []
                            if prior and (not fresh or prior[-1]['date'] > fresh[-1]['date']):
                                data[field] = prior
                                data[meta_field] = previous.get(meta_field) or {}
                        prior_quote, fresh_quote = previous.get('quote') or {}, data.get('quote') or {}
                        if prior_quote.get('date') and (not fresh_quote.get('date') or prior_quote['date'] > fresh_quote['date']):
                            data['quote'] = prior_quote
                        old_history=previous.get('history') or []
                        new_history=data.get('history') or []
                        if old_history and (not new_history or max(x['date'] for x in old_history)>max(x['date'] for x in new_history)):
                            data['history']=previous['history'];data['history_adjustment']=previous.get('history_adjustment')
                            for field in ('history_meta','history_source_url'):
                                if field in previous:data[field]=previous[field]
                            data.setdefault('errors',[]).append('本次历史日线缺失或比已有日期更旧，保留原日线及日期')
                        new_company=data.get('company') or {};old_company=previous.get('company') or {}
                        if old_company and (not new_company or new_company.get('identity_only')):
                            data['company']=dict(old_company)
                            if new_company.get('name'):
                                data['company'].update(name=new_company['name'],identity_as_of=new_company.get('as_of'))
                            data.setdefault('errors',[]).append('本次完整公司档案缺失，保留原资料、指标及各自日期')
                        old_fin=previous.get('financials') or {};new_fin=data.get('financials') or {}
                        old_reports=old_fin.get('reports') or [];new_reports=new_fin.get('reports') or []
                        if old_reports:
                            merged={(r['period_end'],r.get('period_type'),r.get('currency')):r for r in old_reports}
                            for r in new_reports:
                                k=(r['period_end'],r.get('period_type'),r.get('currency'))
                                merged[k]=_merge_financial_report(merged.get(k,{}),r)
                            values=sorted(merged.values(),key=lambda r:(r['period_end'],r.get('period_type','')),reverse=True)
                            currencies={r.get('currency') for r in values}
                            data['financials']={**old_fin,**new_fin,'reports':values,'latest':values[0],
                                'currency':next(iter(currencies)) if len(currencies)==1 else None}
                            if not new_reports or max(r['period_end'] for r in new_reports)<max(r['period_end'] for r in old_reports):
                                data.setdefault('errors',[]).append('本次未覆盖已有最近财报期，保留原报告及来源日期')
                        current_events={e['id']:e for e in data.get('events') or [] if e.get('id')}
                        retained=[e for e in previous.get('events') or [] if e.get('id') not in current_events
                                  and e.get('symbol')==subject['symbol'] and _dated(e.get('date'),30)]
                        if retained:
                            data['events']=sorted([*current_events.values(),*retained],key=lambda e:(e['date'],e['id']),reverse=True)
                            data.setdefault('errors',[]).append('本次资讯未覆盖全部既有记录，保留仍在近期范围内的原资讯及发布时间')
                    if not native_enabled and data.get('errors'):
                        data['errors']=[e for e in data['errors'] if not str(e).startswith(stock_research_data._NATIVE_ERROR_PREFIXES)]
                    db.execute('INSERT OR REPLACE INTO stock_research_cache VALUES(?,?,?,?,?)',(subject['symbol'],subject['currency'],json.dumps(data,ensure_ascii=False,allow_nan=False),now(),''))
            except Exception as exc:
                message=str(exc)[:220];errors.append(subject['symbol']+'：'+message)
                with store.db() as db:
                    old=db.execute('SELECT data FROM stock_research_cache WHERE symbol=? AND currency=?',(subject['symbol'],subject['currency'])).fetchone()
                    data=old[0] if old else json.dumps(dict(symbol=subject['symbol'],currency=subject['currency'],history=[],errors=[]))
                    db.execute('INSERT OR REPLACE INTO stock_research_cache VALUES(?,?,?,?,?)',(subject['symbol'],subject['currency'],data,now(),message))
            _state(store,progress=dict(processed=i,total=len(targets)))
        result=summary(store,*selected.split('|')) if selected else summary(store)
        if scheduled:
            cache,notes,profiles,control,history=_load(store);fresh_state=store.overview()
            personal={item['key'] for item in result['items']}
            for key,subject in targets.items():
                if key not in personal and subject.get('analysis_scope')=='ranking':
                    identity=subject['symbol'],subject['currency']
                    result['items'].append(_item(subject,fresh_state,cache.get(identity,{}),_profile(subject,profiles),notes.get(identity,{}),history.get(key,[])))
        for item in result['items']:
            if item['key'] in targets:_freeze(store,item)
        _state(store,updated_at=now(),error='；'.join(errors[:5]))
    except Exception as exc:
        _state(store,error='研究更新失败，保留已有资料：'+str(exc)[:220])
    finally:
        store.stock_analysis_running=False
        store.stock_analysis_lock.release()


def start_refresh(store, data=None, fetcher=None, background=True, *, scheduled=False):
    data=data or {}
    if set(data)-{'symbol','currency'}:raise ValueError('研究更新参数无效')
    selected=None
    if data.get('symbol') is not None or data.get('currency') is not None:
        selected='|'.join(_identity(data.get('symbol'),data.get('currency')))
        _selected_subject(store,data.get('symbol'),data.get('currency'))
    if not store.stock_analysis_lock.acquire(blocking=False):return dict(ok=True,running=True)
    store.stock_analysis_running=True
    if background:threading.Thread(target=_run,args=(store,selected,fetcher,scheduled),daemon=True).start()
    else:_run(store,selected,fetcher,scheduled)
    return dict(ok=True,running=getattr(store,'stock_analysis_running',False))


def save_thesis(store,data):
    if set(data)-{'symbol','currency','thesis','review_date','conditions'}:raise ValueError('研究记录参数无效')
    symbol,curr=_identity(data.get('symbol'),data.get('currency'));key=symbol+'|'+curr
    _selected_subject(store,symbol,curr)
    text=data.get('thesis','')
    if not isinstance(text,str) or len(text)>2000:raise ValueError('关注理由最多2000字')
    review=data.get('review_date') or ''
    if review:
        try:review=date.fromisoformat(review).isoformat()
        except (ValueError,TypeError):raise ValueError('复核日期无效') from None
        if review<today():raise ValueError('请选择今天或以后的复核日期')
    raw=data.get('conditions') or {}
    if not isinstance(raw,dict) or set(raw)-{'max_weight_percent','max_drawdown_percent'}:raise ValueError('复核条件无效')
    conditions={}
    for name,value in raw.items():
        if value in ('',None):continue
        number=_finite(value,.01)
        if number is None or number>100:raise ValueError('观察阈值需大于0且不超过100%')
        conditions[name]=number
    state=store.overview();target=_selected_subject(store,symbol,curr,state)
    cache,notes,profiles,control,history=_load(store)
    note=dict(text=text.strip(),review_date=review,conditions=conditions,updated_at=now())
    item=_item(target,state,cache.get((symbol,curr),{}),_profile(target,profiles),note,history.get(key,[]))
    with store.db() as db:
        db.execute('INSERT OR REPLACE INTO stock_research_notes VALUES(?,?,?,?,?,?)',(symbol,curr,text.strip(),review,json.dumps(conditions),now()))
        _freeze(store,item,db=db)
    return dict(ok=True,item=summary(store,symbol,curr)['items'][0])


def due(store,at=None):
    at=(at or datetime.now(TZ)).astimezone(TZ)
    slot=refresh_policy.slot(at,'research')
    if getattr(store,'stock_analysis_running',False):return False
    with store.db() as db:
        auto = db.execute("SELECT value FROM settings WHERE key='auto_sync'").fetchone()
        if not auto or not json.loads(auto[0]):return False
        control = {r['key']: json.loads(r['data']) for r in db.execute("""
            SELECT key,data FROM stock_research_state
            WHERE key IN ('enabled','attempt','cadence_version','source_schema_attempt',
                          'public_cache_generation','public_source_attempt')""")}
    initial='enabled' not in control
    if not initial and control.get('enabled') is not True:return False
    if not initial and not slot:return False
    import stock_research_data
    attempt=at.date().isoformat()+'/'+slot if slot else None
    import dividend_discovery
    generation=dividend_discovery._public_generation()
    new_sources=bool(generation and generation!=control.get('public_cache_generation')
                     and generation!=control.get('public_source_attempt'))
    if not initial:
        upgrade=(control.get('source_schema_attempt')!=stock_research_data.SOURCE_SCHEMA_VERSION
                 or control.get('cadence_version')!=refresh_policy.VERSION)
        if not upgrade and not new_sources and control.get('attempt')==attempt:return False
    with store.db() as db:
        if not _has_subjects(db):
            board = db.execute("SELECT data FROM dividend_discovery_state WHERE key='enabled'").fetchone()
            if not board or not json.loads(board[0]):return False
    # The server prepares the first research without waiting for a page view.
    # Persist every gate before starting work so a failure or restart cannot
    # turn the one-minute scheduler into a repeated first-fetch loop.
    values=dict(source_schema_attempt=stock_research_data.SOURCE_SCHEMA_VERSION,cadence_version=refresh_policy.VERSION)
    if generation:values['public_source_attempt']=generation
    if initial:values.update(enabled=True,initial_attempt=at.isoformat(timespec='seconds'))
    if attempt:values['attempt']=attempt
    _state(store,**values);start_refresh(store,scheduled=True);return True
