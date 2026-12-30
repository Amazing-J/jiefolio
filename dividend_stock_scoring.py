"""Transparent cash-dividend history screens, never a dividend safety forecast.

Chart cash events can include special distributions. Their kind is not inferred.
All computations are read-only; stock/issuer/ADR units are never reconstructed
from company-wide income or from another listing's price.
"""
from __future__ import annotations

import copy
from datetime import date, datetime, timedelta, timezone
import math
import re
import statistics


MODEL_VERSION = 'dividend-history-v1'
WEIGHTS = {'cash_yield_ttm': 20, 'dividend_record': 25, 'earnings_stability': 20,
           'max_drawdown_3y': 20, 'volatility_3y': 15}
METHOD = dict(version=MODEL_VERSION, name='现金派息历史粗筛分', weights=copy.deepcopy(WEIGHTS),
    note='透明历史初筛偏好，未经预测性回测；图表现金可能包含特别分配，不代表未来普通股息安全、实际税后收入或买入建议。',
    formulas={
        'cash_yield_ttm': '100×min(TTM图表现金股息率÷6%,1)，超过6%不继续加分；12%以上提示异常高息风险',
        'dividend_record': '80×最近5完整自然年正现金年数÷5 + 20×(1−相邻年度图表总现金下降超过15%的年数÷4)',
        'earnings_stability': '60×最近3连续年度净利为正年数÷3 + 40×clamp(最新年度净利÷正净利中位数,0,1)',
        'max_drawdown_3y': '100×max(0,1−3年总回报最大回撤÷60%)',
        'volatility_3y': '100×max(0,1−3年总回报年化波动÷60%)',
    },
    limits={'years': 3, 'min_observations_per_year': 200, 'max_gap_days': 14,
            'max_stale_days': 10, 'min_currency_peers': 3, 'financial_age_days': 550},
    exclusions=['非公司普通股票及已识别REIT不使用通用盈利模型',
                '缺必需字段不调整权重凑总分；估值及真实派息覆盖不计分',
                '银行保险不按经营现金流减资本开支判断派息覆盖',
                '同一发行人同市场仅一票，各币种独立排名，不能跨市场收益税费横比'])


def _day(value=None):
    if value is None:
        return datetime.now(timezone(timedelta(hours=8))).date()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _years_ago(day, years):
    try:
        return day.replace(year=day.year-years)
    except ValueError:
        return day.replace(year=day.year-years, day=28)


def _number(value, name, minimum=None):
    if isinstance(value, bool):
        raise ValueError(name+'不是有效数值')
    try:
        value = float(value)
    except (TypeError, ValueError):
        raise ValueError(name+'缺失或无效') from None
    if not math.isfinite(value) or (minimum is not None and value < minimum):
        raise ValueError(name+'缺失或无效')
    return value


def _market(stock):
    if stock.get('market'):
        return str(stock['market']).upper()
    return {'CNY': 'CN', 'HKD': 'HK', 'USD': 'US'}.get(stock.get('currency'), 'UNKNOWN')


def _is_reit(stock):
    company = stock.get('company') or {}
    return (stock.get('is_reit') is True or company.get('is_reit') is True
            or 'REIT' in str(stock.get('security_type') or '').upper()
            or 'REIT' in str(company.get('industry') or stock.get('industry') or '').upper())


def _history(stock, cutoff):
    points = {}
    for point in stock.get('history') or []:
        day = _day(point.get('date')) if point.get('date') else None
        if day is None or day > _day():
            raise ValueError('历史价格日期缺失或在未来')
        if day > cutoff:
            continue
        value = _number(point.get('adjusted_close'), '同源调整收盘价', .000000001)
        raw = point.get('raw_close')
        raw = _number(raw, '未调整收盘价', .000000001) if raw is not None else None
        current = (value, raw)
        if day in points and points[day] != current:
            raise ValueError('同一日期存在冲突收盘价')
        points[day] = current
    if not points:
        raise ValueError('尚无可核验历史价格')
    return [(day, *points[day]) for day in sorted(points)]


def _cash_events(stock, cutoff, currency):
    events, seen = [], set()
    for point in stock.get('dividends') or []:
        raw_day = point.get('ex_date') or point.get('date')
        if not raw_day:
            raise ValueError('现金事件缺少除息日')
        day = _day(raw_day)
        if day > cutoff:
            continue
        amount = _number(point.get('amount'), '图表每股现金金额', 0)
        if point.get('currency') != currency:
            raise ValueError('图表现金与报价币种不一致或尚未核验')
        key = (day, amount, currency, str(point.get('kind') or 'unknown'))
        if key in seen:
            continue
        seen.add(key)
        events.append(dict(date=day, amount=amount, kind=key[3]))
    return sorted(events, key=lambda e: e['date'])


def _splits(stock, start, end):
    return [point for point in stock.get('splits') or []
            if point.get('date') and start <= _day(point['date']) <= end]


def _three_years(rows, end, start=None):
    target = _years_ago(end, 3)
    bases = [i for i, point in enumerate(rows) if point[0] <= target]
    if not bases:
        raise ValueError('未满3年真实总回报历史')
    if start is None:
        first = bases[-1]
    else:
        matches = [i for i in bases if rows[i][0] == start]
        if not matches:
            raise ValueError('缺少共同三年起点收盘价')
        first = matches[-1]
    selected = rows[first:]
    if (target-selected[0][0]).days > 14:
        raise ValueError('三年起点附近价格缺失')
    if any((b[0]-a[0]).days > 14 for a, b in zip(selected, selected[1:])):
        raise ValueError('三年历史内存在超过14日的价格缺口')
    for year in range(3):
        begin, finish = _years_ago(end, year+1), _years_ago(end, year)
        if sum(begin < point[0] <= finish for point in selected) < 200:
            raise ValueError('三年窗口某周年段不足200个真实观测')
    peak = selected[0][1]
    dd = 0.0
    changes = []
    for index, point in enumerate(selected):
        peak = max(peak, point[1])
        dd = max(dd, 1-point[1]/peak)
        if index:
            changes.append(point[1]/selected[index-1][1]-1)
    return dict(start=selected[0][0].isoformat(), sample_count=len(selected),
                max_drawdown_3y=dd, volatility_3y=statistics.stdev(changes)*math.sqrt(252),
                return_3y=selected[-1][1]/selected[0][1]-1)


def _earnings(stock, end):
    values = {}
    for report in (stock.get('financials') or {}).get('reports') or []:
        if report.get('period_type') != 'annual' and report.get('periodType') != '12M':
            continue
        # Cash-flow/revenue series can use another reporting currency.  They
        # cannot supply, or invalidate, this company's own net-income trend.
        if 'net_income' not in report:
            continue
        if not report.get('period_end'):
            continue
        day = _day(report['period_end'])
        if day > end:
            continue
        amount = _number(report.get('net_income'), '年度净利润')
        currency = report.get('currency')
        if not isinstance(currency, str) or not re.fullmatch(r'[A-Z]{3}', currency):
            raise ValueError('年度净利润币种待核验')
        value = (amount, currency)
        if day in values and values[day] != value:
            raise ValueError('同一年度净利润或币种存在冲突')
        values[day] = value
    latest = [(day, *values[day]) for day in sorted(values, reverse=True)[:3]]
    if len(latest) != 3:
        raise ValueError('缺少最近3个完整年度净利润')
    if (end-latest[0][0]).days > 550:
        raise ValueError('最新年度净利润报告期超过550日')
    if len({point[2] for point in latest}) != 1:
        raise ValueError('三个年度净利润币种不一致，未混算趋势')
    if any(not 330 <= (a[0]-b[0]).days <= 400 for a, b in zip(latest, latest[1:])):
        raise ValueError('年度净利润期间不连续或不是可比完整年度')
    positive = [point[1] for point in latest if point[1] > 0]
    ratio = max(0, min(1, latest[0][1]/statistics.median(positive))) if positive else 0
    return dict(profit_years=[dict(period_end=point[0].isoformat(), net_income=point[1], currency=point[2])
                              for point in reversed(latest)], positive_profit_years=len(positive),
                earnings_stability=60*len(positive)/3+40*ratio,
                latest_net_income=latest[0][1], financial_currency=latest[0][2])


def _status(result, status=None):
    result['issues'] = list(dict.fromkeys(str(x) for x in result['issues'] if x))
    result['rank_issues'] = list(result['issues'])
    result['status'] = status or ('eligible' if result['rankable'] else 'pending')
    stage = {'ranked': 'ranked', 'eligible': 'scored', 'insufficient_peers': 'peer_sample'}.get(result['status'], 'research_data')
    result['eligibility'] = dict(status=result['status'], stage=stage, rankable=result['rankable'],
                                scored=result['score'] is not None, issues=list(result['issues']))


def analyze_stock(stock, as_of=None, *, window_start=None):
    """Score only fully covered cash history, earnings trend and 3y risk."""
    cutoff = _day(as_of)
    result = copy.deepcopy(stock)
    symbol = str(stock.get('symbol') or '').strip().upper()
    currency = stock.get('currency')
    result.update(symbol=symbol, currency=currency, market=_market(stock), model_version=MODEL_VERSION,
                  score=None, rank=None, rankable=False, peer_count=0, issues=[], risks=[], gaps=[], reasons=[],
                  score_components=[], score_breakdown=[], factor_basis=None)
    m = dict(cash_yield_ttm=None, ttm_cash_per_share=None, dividend_years=[], paid_years=None,
             cash_drop_years=None, profit_years=[], positive_profit_years=None, earnings_stability=None,
             max_drawdown_3y=None, volatility_3y=None, return_3y=None, as_of=None, start=None, sample_count=0)
    result['metrics'] = m
    issues, risks, gaps = result['issues'], result['risks'], result['gaps']
    hard_exclusion = False
    if not symbol or not re.fullmatch(r'[A-Z0-9._-]{1,35}', symbol):
        issues.append('股票代码无效')
        hard_exclusion = True
    if currency not in ('CNY', 'HKD', 'USD'):
        issues.append('报价币种尚未支持或未核验')
        hard_exclusion = True
    security_type = str(stock.get('security_type') or '').upper()
    if security_type != 'EQUITY':
        issues.append('证券尚未核验为公司普通股票，ETF及其他证券不参与')
        hard_exclusion = hard_exclusion or bool(security_type)
    if _is_reit(stock):
        issues.append('已识别REIT，需FFO／AFFO或可分派收入专用基准；不使用通用净利润模型评分')
        hard_exclusion = True
    elif stock.get('is_reit') is None and (stock.get('company') or {}).get('is_reit') is None:
        gaps.append('尚无完整REIT身份核验；若实际为REIT，通用净利润历史分不适用')
    company = stock.get('company') or {}
    sector = ' '.join(str(v or '') for v in (stock.get('sector'), stock.get('industry'), company.get('sector'), company.get('industry')))
    if any(word in sector.upper() for word in ('BANK', 'INSURANCE', '银行', '保险')):
        risks.append('银行保险的资本充足及偿付能力另需核验；本模型只看净利历史，不按经营现金流减资本开支评估覆盖')
    gaps.extend(['普通／特别股息、真实派息率及盈利覆盖未完整核验，不参与总分',
                 '估值如有仅供独立核对，不计入此历史粗筛分；未判断估值便宜或昂贵'])
    if stock.get('history_error'):
        issues.append(str(stock['history_error']))
    try:
        rows = _history(stock, cutoff)
        end = rows[-1][0]
        m['as_of'] = end.isoformat()
        if (cutoff-end).days > 10:
            issues.append('最新已收盘价格日期过旧')
        adjustment = stock.get('history_adjustment_verified', stock.get('adjustment_verified', True))
        if adjustment is not True:
            issues.append('历史总回报调整口径尚未核验')
        else:
            try:
                m.update(_three_years(rows, end, _day(window_start) if window_start else None))
            except ValueError as exc:
                issues.append(str(exc))
        first_year, last_year = end.year-5, end.year-1
        cash_begin = date(first_year, 1, 1)
        coverage = stock.get('dividend_coverage') or {}
        try:
            coverage_ok = (coverage.get('complete') is True and _day(coverage['start']) < cash_begin
                           and _day(coverage['end']) >= end)
        except (KeyError, ValueError, TypeError):
            coverage_ok = False
        if not coverage_ok:
            issues.append('现金事件覆盖不足最近5个完整自然年及当前TTM，不能把缺失年份当作零派息')
        events = _cash_events(stock, end, currency)
        relevant = [event for event in events if cash_begin <= event['date'] <= end]
        if any(event['kind'] not in ('regular', 'special') for event in relevant):
            risks.append('图表现金未完整区分普通与特别股息；年度总现金下降不等于常规股息削减')
        if any(event['kind'] == 'special' for event in relevant):
            risks.append('图表历史含特别分配，本模型统计总现金，不将其视为未来可重复的普通股息')
        if stock.get('adr_ratio') is None:
            gaps.append('未独立核验ADR／跨上市换算比例，未用其他上市份额拼算股息或EPS')
        risks.append('图表现金采用该上市份额的来源报价币种；原始宣派币种及个人税费／存托费另核对，非实际税后到账')
        cash_splits = _splits(stock, cash_begin, end)
        # Explicit failure with no locatable recent split can be a malformed
        # corporate event; never assume an empty parsed list proves no split.
        unknown_split = stock.get('split_basis_verified') is False and not cash_splits
        split_problem = unknown_split or (bool(cash_splits) and stock.get('split_basis_verified') is not True)
        ttm_begin = end-timedelta(days=365)
        ttm_split = unknown_split or (bool(_splits(stock, ttm_begin, end)) and stock.get('split_basis_verified') is not True)
        if split_problem:
            issues.append('五年现金记录期间拆股或事件基准未核验；仅保留各年有无派息，不计算金额稳定度')
        annual = []
        for year in range(first_year, last_year+1):
            observed = [event for event in events if event['date'].year == year]
            total = sum(event['amount'] for event in observed)
            paid = any(event['amount'] > 0 for event in observed)
            annual.append(dict(year=year, amount=total if coverage_ok and not split_problem else None,
                               event_count=len(observed), paid=paid if coverage_ok else (True if paid else None)))
        m['dividend_years'] = annual
        if coverage_ok:
            m['paid_years'] = sum(point['paid'] for point in annual)
            if m['paid_years'] < 3:
                issues.append('最近5完整自然年正现金派息不足3年')
            if not annual[-1]['paid']:
                issues.append('最近完整自然年未取得正现金派息')
            if not split_problem:
                m['cash_drop_years'] = sum(a['amount'] > 0 and b['amount'] < .85*a['amount']
                                            for a, b in zip(annual, annual[1:]))
                if m['cash_drop_years']:
                    risks.append(f"最近5完整年有{m['cash_drop_years']}次图表年度总现金下降超过15%，含特别股息及汇率影响可能")
        ttm = sum(event['amount'] for event in events if ttm_begin < event['date'] <= end)
        if coverage_ok and not ttm_split:
            m['ttm_cash_per_share'] = ttm
            if rows[-1][2] is None:
                issues.append('共同末日未调整收盘价缺失，未用调整价计算股息率')
            else:
                m['cash_yield_ttm'] = ttm/rows[-1][2]
                m['price'] = rows[-1][2]
            if ttm <= 0:
                issues.append('TTM图表现金派息不是正数')
            if m['cash_yield_ttm'] is not None and m['cash_yield_ttm'] >= .12:
                risks.append('TTM图表现金股息率达到12%或以上，可能含特别分配或价格大跌；不是安全收益界限')
        try:
            earnings = _earnings(stock, end)
            m.update(earnings)
            if earnings['latest_net_income'] <= 0:
                issues.append('最新完整年度净利润非正，不参与本版红利历史排名')
            if earnings['positive_profit_years'] < 3:
                risks.append('最近3完整年度存在亏损；净利稳定度不等于派息盈利覆盖')
        except (TypeError, ValueError) as exc:
            issues.append(str(exc))
    except (TypeError, ValueError, OverflowError) as exc:
        issues.append(str(exc))
    definitions = [
        ('cash_yield_ttm', 'TTM图表现金股息率', m['cash_yield_ttm'],
         None if m['cash_yield_ttm'] is None else 100*min(m['cash_yield_ttm']/.06, 1),
         '图表除息现金之和÷共同末日未调整收盘价；超过6%不继续加分，非未来普通股息率'),
        ('dividend_record', '五年现金派息记录', {'paid_years': m['paid_years'], 'cash_drop_years': m['cash_drop_years']},
         None if m['paid_years'] is None or m['cash_drop_years'] is None else
         80*m['paid_years']/5 + 20*(1-m['cash_drop_years']/4),
         '五个完整自然年现金记录；总现金下降超过15%，不称常规股息削减'),
        ('earnings_stability', '三年度净利稳定度', m['earnings_stability'], m['earnings_stability'],
         '同币种、连续完整年度净利自身趋势；不是DPS/EPS或自由现金流覆盖'),
        ('max_drawdown_3y', '三年总回报最大回撤', m['max_drawdown_3y'],
         None if m['max_drawdown_3y'] is None else 100*max(0, 1-m['max_drawdown_3y']/.60),
         '同源已调整收盘序列；已含现金及拆股调整，不再另加现金'),
        ('volatility_3y', '三年总回报年化波动', m['volatility_3y'],
         None if m['volatility_3y'] is None else 100*max(0, 1-m['volatility_3y']/.60),
         '调整日回报样本标准差×√252；未含个人税费及跨币种收益'),
    ]
    for key, name, value, score, basis in definitions:
        result['score_components'].append(dict(key=key, name=name, label=name, weight=WEIGHTS[key], value=value,
            score=score, points=None if score is None else WEIGHTS[key]*score/100, basis=basis,
            status='available' if score is not None else 'missing'))
    result['score_breakdown'] = copy.deepcopy(result['score_components'])
    result['rankable'] = not issues and all(point['score'] is not None for point in result['score_components'])
    if result['rankable']:
        result['score'] = round(sum(point['points'] for point in result['score_components']), 1)
        result['reasons'] = [f"已取得最近5完整自然年记录，其中{m['paid_years']}年有正现金",
                             f"最近3完整年度净利为正{m['positive_profit_years']}年；已核验三年总回报窗口"]
    result['risks'], result['gaps'] = list(dict.fromkeys(risks)), list(dict.fromkeys(gaps))
    result['factor_basis'] = dict(model_version=MODEL_VERSION, currency=currency, market=result['market'],
        start=m['start'], end=m['as_of'], weights=copy.deepcopy(WEIGHTS),
        dividend_years=[point['year'] for point in m['dividend_years']],
        financial_periods=[point['period_end'] for point in m['profit_years']],
        financial_currency=m.get('financial_currency'), cash_basis='来源图表现金事件，非普通股息承诺或个人税后到账',
        price_basis='共同末日raw_close', risk_basis='同源adjusted_close，无重复现金再投资',
        financial_time_basis='报告期末不是公告日，未核验历史时点可得性；不得作为无前视回测',
        formulas=copy.deepcopy(METHOD['formulas']))
    _status(result, 'excluded' if hard_exclusion else None)
    return result


def rank_stocks(stocks, as_of=None):
    """One issuer/listing-market vote; compare complete stocks per currency."""
    cutoff = _day(as_of)
    families = {}
    for stock in stocks:
        key = (stock.get('currency'), _market(stock), stock.get('issuer_id') or stock.get('symbol'))
        families.setdefault(key, []).append(stock)
    originals, analyzed = {}, []
    for family in families.values():
        family = sorted(family, key=lambda point: str(point.get('symbol') or '').upper())
        chosen = copy.deepcopy(family[0])
        chosen['share_listings'] = [dict(symbol=f.get('symbol'), name=f.get('name'), currency=f.get('currency'),
                                        market=_market(f), issuer_id=f.get('issuer_id')) for f in family]
        result = analyze_stock(chosen, cutoff)
        originals[id(result)] = chosen
        analyzed.append(result)
    groups = {}
    for result in analyzed:
        if result['rankable']:
            groups.setdefault(result['currency'], []).append(result)
    for currency, group in groups.items():
        date_sets = [{point[0] for point in _history(originals[id(result)], cutoff)} for result in group]
        common_dates = set.intersection(*date_sets)
        if not common_dates:
            for result in group:
                result['rankable'], result['score'] = False, None
                result['issues'].append('缺少共同比较末日收盘价')
                _status(result)
            continue
        common = max(common_dates)
        if (cutoff-common).days > 10:
            for result in group:
                result['rankable'], result['score'] = False, None
                result['issues'].append('最近共同收盘日期过旧，未用陈旧交集排名')
                _status(result)
            continue
        shared = []
        for result in group:
            current = analyze_stock(originals[id(result)], common)
            if current['metrics']['as_of'] != common.isoformat():
                current['rankable'] = False
                current['score'] = None
                current['issues'].append('缺少共同比较末日收盘价')
                _status(current)
            result.clear(); result.update(current)
            if result['rankable']:
                shared.append(result)
        if shared:
            target = _years_ago(common, 3)
            dates = None
            for result in shared:
                raw = _history(originals[id(result)], common)
                bases = {point[0] for point in raw if target-timedelta(days=14) <= point[0] <= target}
                dates = bases if dates is None else dates & bases
            if not dates:
                for result in shared:
                    result['rankable'], result['score'] = False, None
                    result['issues'].append('缺少共同三年起点收盘价')
                    _status(result)
                shared = []
            else:
                aligned = []
                for result in shared:
                    current = analyze_stock(originals[id(result)], common, window_start=max(dates))
                    result.clear(); result.update(current)
                    if result['rankable']:
                        aligned.append(result)
                shared = aligned
        peers = sorted(result['symbol'] for result in shared)
        for result in shared:
            result['peer_count'] = len(shared)
            result['factor_basis'].update(peer_count=len(shared), peer_symbols=list(peers),
                                           ranking_basis='同币种合格发行人代表份额，分项为固定规则分，不是同业估值或派息安全概率')
        if len(shared) < 3:
            for result in shared:
                result['rankable'] = False
                result['issues'].append(f'同币种合格样本仅{len(shared)}只，至少3只才显示名次；完整历史分仅供观察')
                _status(result, 'insufficient_peers')
            continue
        ordered = sorted(shared, key=lambda result: (-result['score'], result['symbol']))
        previous_score, previous_rank = None, None
        for index, result in enumerate(ordered, 1):
            if result['score'] != previous_score:
                previous_rank = index
            result['rank'] = previous_rank
            previous_score = result['score']
            _status(result, 'ranked')
    return sorted(analyzed, key=lambda result: (str(result.get('currency') or ''), result['rank'] is None,
                                                result['rank'] or 0, result['symbol']))
