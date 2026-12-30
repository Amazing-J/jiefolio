"""Comparable, dividend-reinvested historical screens for RMB bond funds.

Scores are peer-relative historical observations, not a forecast, credit rating,
or a complete assessment of product quality.  This module has no I/O or writes.
"""
from __future__ import annotations

import copy
import math
import re
import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone


CATEGORIES = {"short_bond": "短债／中短债", "intermediate_bond": "中长期纯债",
              "fixed_plus": "固收＋", "bond_index": "债券指数（观察）"}
WINDOW_YEARS = (1, 3, 5)
MIN_PEERS = 3
MIN_YEAR_SAMPLES = 200
MAX_GAP_DAYS = 14
MAX_STALE_DAYS = 10
ROLLING_OBSERVATIONS = 63
MIN_QUARTER_SAMPLES = 50
MIN_COMPARABLE_QUARTERS = 2
WEIGHTS_BY_CATEGORY = {
    'short_bond': {'annualized_return': 20, 'max_drawdown': 35, 'volatility': 20,
                   'max_underwater_days': 15, 'quarter_consistency': 10},
    'intermediate_bond': {'annualized_return': 30, 'max_drawdown': 30, 'volatility': 15,
                          'max_underwater_days': 15, 'quarter_consistency': 10},
    'fixed_plus': {'calmar': 30, 'max_drawdown': 25, 'volatility': 15,
                   'max_underwater_days': 15, 'quarter_consistency': 15},
    'bond_index': {},
}
CATEGORY_WEIGHTS = WEIGHTS_BY_CATEGORY
METHOD = {
    "version": "bond-history-v3",
    "score_label": "历史表现分",
    "description": "仅在同类人民币份额、相同起止日及所选1／3／5年窗口内比较；各分类与各窗口分数不能横向比较，不代表预期收益或买入建议。",
    "return_method": "按单位净值及已核验的每份现金分红构建分红再投资总回报；不使用累计净值比值。",
    "weights": copy.deepcopy(WEIGHTS_BY_CATEGORY['short_bond']),
    "category_weights": copy.deepcopy(WEIGHTS_BY_CATEGORY),
    "weights_by_category": copy.deepcopy(WEIGHTS_BY_CATEGORY),
    "percentile_method": "同类等值取平均名次百分位；同分并列，至少3只资料合格产品。",
    "min_peers": MIN_PEERS,
    "min_year_samples": MIN_YEAR_SAMPLES,
    "max_gap_days": MAX_GAP_DAYS,
    "max_stale_days": MAX_STALE_DAYS,
    "rolling_observations": ROLLING_OBSERVATIONS,
    "min_quarter_samples": MIN_QUARTER_SAMPLES,
    "min_comparable_quarters": MIN_COMPARABLE_QUARTERS,
    "quarter_method": "所选窗口内已结束的自然季度，先求同类所有样本的共有净值日，统一季度前基点与季末日（各容差14日）；每只每季至少50个观测、无超过14日缺口及未核验事件。至少2季同类回报排名分位的均值，范围0至100。",
    "factor_method": "纯债仅用年化收益作为业绩因子；固收＋仅用年化收益÷max(最大回撤,0.1%)的卡玛因子。另比较最大回撤、波动、回撤持续天数及季度同类表现；不按缺失因子自动调权。",
    "window_years": list(WINDOW_YEARS),
    "window_policy": "所选窗口须有完整年限、每年至少200个观测且无超过14日缺口；历史不足不以全期年化替代3年或5年。",
    "yearly_return_policy": "仅列已结束的完整自然年：至少200个年内观测、有上年末基点及年末净值，间隔不超过14日；不纳入当年或成立当年不足部分。",
    "volatility_method": "日总回报样本标准差 × √252；收益／波动的波动下限为0.1%，不是夏普比率。",
    "quality_note": "久期、信用结构、杠杆和费率资料缺口单列，未计入历史表现分；固收＋独立同类比较，债券指数仅作历史观察，不评分。",
}


def _validate_window(value):
    if isinstance(value, bool) or str(value) not in ('1', '3', '5'):
        raise ValueError('请选择1年、3年或5年历史窗口')
    return int(value)


def _day(value=None):
    if value is None:
        return datetime.now(timezone(timedelta(hours=8))).date()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


def _year_ago(day, years=1):
    try:
        return day.replace(year=day.year - years)
    except ValueError:
        return day.replace(year=day.year - years, day=28)


def _finite(value, name, minimum=0, positive=False):
    if isinstance(value, bool):
        raise ValueError(name + "无效")
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        raise ValueError(name + "缺失或无效") from None
    if not math.isfinite(parsed) or parsed < minimum or (positive and parsed <= 0):
        raise ValueError(name + "缺失或无效")
    return parsed


def _history(fund, cutoff):
    rows = fund.get("nav_history") or []
    if not isinstance(rows, list):
        raise ValueError("历史净值格式无效")
    points = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("历史净值格式无效")
        dt = _day(row.get("date")) if row.get("date") else None
        if dt is None:
            raise ValueError("净值日期缺失")
        # A retrospective comparison may discard later real observations, but
        # future observations relative to the actual calendar are untrustworthy.
        if dt > _day():
            raise ValueError("净值含未来日期，待核验")
        if dt > cutoff:
            continue
        nav = _finite(row.get("nav"), "单位净值", positive=True)
        cash = _finite(row.get("cash_dividend", 0), "每份现金分红")
        value = (nav, cash)
        if dt in points and points[dt] != value:
            raise ValueError("同一天存在冲突净值或分红")
        points[dt] = value
    if len(points) < 2:
        raise ValueError("历史净值不足")
    ordered = [(dt, *points[dt]) for dt in sorted(points)]
    return ordered


def _quality_issues(fund, rows, cutoff):
    """Keep dated event uncertainty separate from structural/global failures."""
    dated, global_issues = [], []
    recorded = fund.get('history_issues') or []
    recorded = recorded if isinstance(recorded, list) else [recorded]
    for issue in recorded:
        message = str(issue.get('message') or issue) if isinstance(issue, dict) else str(issue)
        found = re.search(r'\d{4}-\d{2}-\d{2}', str(issue.get('date') or '') if isinstance(issue, dict) else message)
        try:
            day = _day(found[0]) if found else None
        except ValueError:
            day = None
        if day is None:
            global_issues.append(message)
        else:
            dated.append((day, message))
    for point in fund.get('nav_history') or []:
        day = _day(point['date'])  # Structural/date validation already ran.
        if point.get('split') or point.get('split_factor') not in (None, 1, 1.0):
            dated.append((day, '历史含未核验的份额拆分或折算'))
        if point.get('adjustment_verified') is False or point.get('event_verified') is False:
            dated.append((day, '历史分红／折算尚未核验'))
    if fund.get('history_error'):
        global_issues.append(str(fund['history_error']))
    if (fund.get('adjustment_verified') is False or fund.get('dividend_adjustment_verified') is False) and not dated and not global_issues:
        global_issues.append('现金分红／折算口径待核验，缺少可定位的事件日期')
    # A large unexplained total-return jump is an event on its ending date,
    # rather than a reason to discard valid windows entirely after that date.
    for previous, current in zip(rows, rows[1:]):
        change = (current[1] + current[2]) / previous[1] - 1
        if abs(change) > .10:
            dated.append((current[0], '历史存在超过10%的单期异常变动，分红／折算待核验'))
    return [(day, message) for day, message in dict.fromkeys(dated) if day <= cutoff], list(dict.fromkeys(global_issues))


def _blocked_quality(start, end, quality):
    dated, global_issues = quality or ([], [])
    return global_issues + [day.isoformat() + ' ' + message for day, message in dated if start < day <= end]


def _window(rows, end, years=1, start_date=None, quality=None):
    target = _year_ago(end, years)
    bases = [i for i, p in enumerate(rows) if p[0] <= target]
    if not bases:
        raise ValueError(f"未满{years}年可比较历史")
    if start_date is None:
        start = bases[-1]
    else:
        exact = [i for i in bases if rows[i][0] == _day(start_date)]
        if not exact:
            raise ValueError("缺少共同窗口起点净值")
        start = exact[-1]
    selected = rows[start:]
    if (target - selected[0][0]).days > MAX_GAP_DAYS:
        raise ValueError("窗口起点附近缺少净值")
    if selected[-1][0] != end:
        raise ValueError("缺少共同比较日净值")
    if len(selected) < MIN_YEAR_SAMPLES * years:
        raise ValueError(f"{years}年净值样本不足{MIN_YEAR_SAMPLES * years}个")
    if any((b[0] - a[0]).days > MAX_GAP_DAYS for a, b in zip(selected, selected[1:])):
        raise ValueError("窗口内净值间隔过长")
    # A dense year must not compensate for a weekly/sparse year elsewhere in
    # a long window. Count actual observations in every anniversary segment,
    # excluding its initial baseline so the same date is never counted twice.
    for segment in range(years):
        segment_start = _year_ago(end, segment + 1)
        segment_end = _year_ago(end, segment)
        observed = sum(segment_start < p[0] <= segment_end for p in selected)
        if observed < MIN_YEAR_SAMPLES:
            raise ValueError(f"{years}年窗口第{segment + 1}个周年段净值样本不足{MIN_YEAR_SAMPLES}个（实际{observed}个）")
    blocked = _blocked_quality(selected[0][0], end, quality)
    if blocked:
        raise ValueError('窗口含待核验历史事件，未计算指标：' + '；'.join(blocked)[:300])
    values = [1.0]
    changes = []
    for previous, current in zip(selected, selected[1:]):
        growth = (current[1] + current[2]) / previous[1]
        values.append(values[-1] * growth)
        changes.append(growth - 1)
    return selected, values, changes


def _drawdown(rows, values):
    peak_value = values[0]
    peak_index = worst_peak = trough = 0
    maximum = 0.0
    longest = 0
    underwater = False
    for i, value in enumerate(values):
        if value >= peak_value or math.isclose(value, peak_value, rel_tol=1e-10, abs_tol=1e-12):
            if underwater:
                longest = max(longest, (rows[i][0] - rows[peak_index][0]).days)
            underwater = False
            peak_value, peak_index = value, i
        else:
            underwater = True
            dd = 1 - value / peak_value
            longest = max(longest, (rows[i][0] - rows[peak_index][0]).days)
            if dd > maximum:
                maximum, worst_peak, trough = dd, peak_index, i
    if maximum == 0:
        return dict(max_drawdown=0.0, recovery_days=0, drawdown_ongoing=False,
                    drawdown_peak_date=None, drawdown_trough_date=None,
                    recovery_date=None, max_underwater_days=0, underwater_days=0)
    recovered = next((i for i in range(trough + 1, len(values))
                      if values[i] >= values[worst_peak]
                      or math.isclose(values[i], values[worst_peak], rel_tol=1e-10, abs_tol=1e-12)), None)
    return dict(max_drawdown=maximum,
                recovery_days=None if recovered is None else (rows[recovered][0] - rows[worst_peak][0]).days,
                drawdown_ongoing=recovered is None,
                drawdown_peak_date=rows[worst_peak][0].isoformat(),
                drawdown_trough_date=rows[trough][0].isoformat(),
                recovery_date=None if recovered is None else rows[recovered][0].isoformat(),
                max_underwater_days=longest,
                underwater_days=(rows[-1][0] - rows[peak_index][0]).days
                if values[-1] < peak_value and not math.isclose(values[-1], peak_value, rel_tol=1e-10, abs_tol=1e-12) else 0)


def _disclosures(fund):
    source = fund.get("disclosures") or []
    result = list(source) if isinstance(source, list) else [str(source)]
    for key, name in (("duration", "组合久期"), ("credit_structure", "完整信用结构"),
                      ("leverage", "杠杆水平")):
        if fund.get(key) is None:
            result.append(name + "待核验，未计入评分")
    if fund.get("fee_rate") is None and not fund.get("fees"):
        result.append("完整费率待核验；历史净值通常已扣管理等持续费用，申赎费用另计")
    result.append("历史表现分是当前样本内的相对排序，不是综合产品评级或未来收益预测")
    return list(dict.fromkeys(str(x) for x in result if x))


def _window_metrics(rows, end, years, start_date=None, quality=None):
    selected, values, changes = _window(rows, end, years, start_date=start_date, quality=quality)
    volatility = statistics.stdev(changes) * math.sqrt(252)
    ret = values[-1] - 1
    days = (selected[-1][0] - selected[0][0]).days
    annualized = math.expm1(math.log(values[-1]) * 365.25 / days)
    rolling = [values[i] / values[i - ROLLING_OBSERVATIONS] - 1
               for i in range(ROLLING_OBSERVATIONS, len(values))]
    drawdown = _drawdown(selected, values)
    return dict(start=selected[0][0].isoformat(), end=selected[-1][0].isoformat(),
                target_start=_year_ago(end, years).isoformat(), sample_count=len(selected),
                calendar_days=days, total_return=ret, annualized_return=annualized,
                volatility=volatility, positive_rolling_ratio=sum(x > 0 for x in rolling) / len(rolling),
                rolling_window_count=len(rolling),
                # Preserve the existing one-year score numerator. Long windows
                # use annualized returns, not a cumulative return / daily vol.
                risk_adjusted_return=(ret if years == 1 else annualized) / max(volatility, .001),
                calmar=annualized / max(drawdown['max_drawdown'], .001),
                **drawdown)


def _yearly_returns(rows, end, quality=None):
    """Actual completed calendar years, with an observed previous-year base."""
    result = []
    for year in range(rows[0][0].year, end.year):
        start, finish = date(year, 1, 1), date(year, 12, 31)
        previous = [p for p in rows if p[0] < start]
        current = [p for p in rows if start <= p[0] <= finish]
        if not previous or len(current) < MIN_YEAR_SAMPLES:
            continue
        selected = [previous[-1], *current]
        if (start - selected[0][0]).days > MAX_GAP_DAYS or (finish - selected[-1][0]).days > MAX_GAP_DAYS:
            continue
        if any((b[0] - a[0]).days > MAX_GAP_DAYS for a, b in zip(selected, selected[1:])):
            continue
        if _blocked_quality(selected[0][0], selected[-1][0], quality):
            continue
        value = 1.0
        for previous, current in zip(selected, selected[1:]):
            value *= (current[1] + current[2]) / previous[1]
        result.append(dict(year=year, start=selected[0][0].isoformat(), end=selected[-1][0].isoformat(),
                           sample_count=len(selected) - 1, **{'return': value - 1}))
    return list(reversed(result))


def _eligibility(result, stage=None):
    if stage is None:
        stage = result.get('screening_stage', 'history')
    result['screening_stage'] = stage
    status = 'ranked' if result.get('score') is not None else 'eligible' if result['rankable'] else \
        'observation' if stage == 'observation' else 'pending'
    result['eligibility'] = dict(status=status, stage=stage, rankable=result['rankable'],
                                 issues=list(result['rank_issues']))


def analyze_fund(fund, as_of=None, window_years=1, *, window_start=None):
    """Analyze true 1/3/5-year windows without substituting partial history.

    Legacy ``max_drawdown``, ``volatility`` and recovery fields always describe
    one year. ``window_*`` fields describe only the selected scoring window.
    Explicit historical ``as_of`` discards observations later than that cutoff.
    """
    years = _validate_window(window_years)
    result = copy.deepcopy(fund)
    m = dict(window_years=years, window_complete=False, window_return=None,
             window_annualized_return=None, window_max_drawdown=None,
             window_calmar=None, window_max_underwater_days=None,
             window_quarter_consistency=None, window_quarter_count=0, window_quarters=[],
             window_volatility=None, window_positive_rolling_ratio=None,
             window_risk_adjusted_return=None, window_recovery_days=None,
             window_drawdown_ongoing=None, window_start=None, sample_count=0,
             return_1y=None, return_3y=None, return_5y=None,
             annualized_1y=None, annualized_3y=None, annualized_5y=None,
             max_drawdown=None, volatility=None, positive_rolling_ratio=None,
             risk_adjusted_return=None, recovery_days=None, drawdown_ongoing=None,
             max_drawdown_1y=None, max_drawdown_3y=None, max_drawdown_5y=None,
             volatility_1y=None, volatility_3y=None, volatility_5y=None,
             yearly_returns=[], windows={}, window_issues={})
    result.update(metrics=m, rankable=False, rank_issues=[], score=None, rank=None,
                  peer_count=0, score_breakdown=[], quality_score=None, factor_basis=None,
                  model_version=f'{METHOD["version"]}:{years}y', window_years=years,
                  score_label=METHOD['score_label'], disclosures=_disclosures(fund))
    cutoff = _day(as_of)
    issues = result['rank_issues']
    stage = 'history'
    category = fund.get('category')
    if category not in CATEGORIES or fund.get('classification_verified') is not True:
        issues.append('基金细分类待核验')
        stage = 'classification'
    if fund.get('currency') != 'CNY':
        issues.append('仅比较人民币份额')
        stage = 'classification'
    try:
        rows = _history(fund, cutoff)
        quality = _quality_issues(fund, rows, cutoff)
        issues.extend(quality[1])
        if quality[1] and stage != 'classification':
            stage = 'data_quality'
        result['history_quality_issues'] = [dict(date=day.isoformat(), message=message) for day, message in quality[0]]
        if quality[0]:
            result['disclosures'].append('历史含待核验事件；覆盖事件的窗口指标留空，事件之前或之后的完整窗口独立核验')
        last = rows[-1][0]
        m.update(nav_date=last.isoformat(), as_of=last.isoformat(),
                 history_days=(last - rows[0][0]).days, latest_nav=rows[-1][1],
                 target_window_start=_year_ago(last, years).isoformat(),
                 rolling_observations=ROLLING_OBSERVATIONS)
        if (cutoff - last).days > MAX_STALE_DAYS:
            issues.append('最新净值日期过旧')
            if stage != 'classification':
                stage = 'data_quality'
        for period in WINDOW_YEARS:
            try:
                observed = _window_metrics(rows, last, period,
                                           start_date=window_start if period == years else None, quality=quality)
            except (ValueError, OverflowError) as exc:
                m['window_issues'][str(period)] = str(exc)
                if period == years:
                    issues.append(str(exc))
                    if '待核验' in str(exc) and stage != 'classification':
                        stage = 'data_quality'
                continue
            m['windows'][str(period)] = observed
            m[f'return_{period}y'] = observed['total_return']
            m[f'annualized_{period}y'] = observed['annualized_return']
            m[f'max_drawdown_{period}y'] = observed['max_drawdown']
            m[f'volatility_{period}y'] = observed['volatility']
            if period == 1:
                m.update(volatility=observed['volatility'], risk_adjusted_return=observed['risk_adjusted_return'],
                         positive_rolling_ratio=observed['positive_rolling_ratio'],
                         rolling_window_count=observed['rolling_window_count'], one_year_window_start=observed['start'],
                         **{key: observed[key] for key in ('max_drawdown', 'recovery_days', 'drawdown_ongoing',
                            'drawdown_peak_date', 'drawdown_trough_date', 'recovery_date', 'max_underwater_days', 'underwater_days')})
            if period == years:
                m.update(window_complete=True, window_start=observed['start'], sample_count=observed['sample_count'],
                         window_end=observed['end'], window_calendar_days=observed['calendar_days'],
                         window_return=observed['total_return'], window_annualized_return=observed['annualized_return'],
                         window_max_drawdown=observed['max_drawdown'], window_volatility=observed['volatility'],
                         window_calmar=observed['calmar'], window_max_underwater_days=observed['max_underwater_days'],
                         window_risk_adjusted_return=observed['risk_adjusted_return'],
                         window_positive_rolling_ratio=observed['positive_rolling_ratio'],
                         window_rolling_count=observed['rolling_window_count'],
                         window_recovery_days=observed['recovery_days'],
                         window_drawdown_ongoing=observed['drawdown_ongoing'])
        m['yearly_returns'] = _yearly_returns(rows, last, quality=quality)
    except (TypeError, ValueError, OverflowError) as exc:
        issues.append(str(exc))
        if stage != 'classification':
            stage = 'data_quality'
    result['rank_issues'] = list(dict.fromkeys(str(x) for x in issues if x))
    result['rankable'] = not result['rank_issues'] and m['window_complete']
    if category == 'bond_index':
        result['rankable'] = False
        result['rank_issues'].append('债券指数仅作历史观察；跟踪指数、跟踪误差及费用资料未完整核验，不参与主动基金评分')
        if not issues:
            stage = 'observation'
    if category == 'fixed_plus':
        risk_note = '固收＋可能含股票或可转债风险，仅在固收＋类别内比较历史；不作为纯债或信用质量评级'
        if risk_note not in result['disclosures']:
            result['disclosures'].append(risk_note)
    _eligibility(result, stage)
    return result


def _percentile(values, value):
    """Average-rank percentile, where better/high values receive 100."""
    equal = sum(math.isclose(x, value, rel_tol=1e-9, abs_tol=1e-12) for x in values)
    lower = sum(x < value and not math.isclose(x, value, rel_tol=1e-9, abs_tol=1e-12)
                for x in values)
    if len(values) < 2:
        return 50.0
    return (lower + (equal - 1) / 2) / (len(values) - 1) * 100


def _aligned_quarters(funds, start, cutoff):
    """Use the same actual quarter endpoints for every member of a peer pool."""
    histories, qualities, common_dates = {}, {}, None
    for fund in funds:
        code = str(fund['code'])
        rows = _history(fund, _day(fund['metrics']['as_of']))
        histories[code] = rows
        qualities[code] = _quality_issues(fund, rows, cutoff)
        dates = {p[0] for p in rows if start <= p[0]}
        common_dates = dates if common_dates is None else common_dates & dates
    dates = sorted(common_dates or [])
    quarters = []
    for year in range(start.year, cutoff.year + 1):
        for quarter in range(1, 5):
            first_month = 3 * (quarter - 1) + 1
            calendar_start = date(year, first_month, 1)
            following = date(year + 1, 1, 1) if quarter == 4 else date(year, first_month + 3, 1)
            calendar_end = following - timedelta(days=1)
            if calendar_end > cutoff:
                continue  # Never compare the current, unfinished quarter.
            bases = [day for day in dates if day < calendar_start]
            ends = [day for day in dates if calendar_start <= day <= calendar_end]
            if not bases or not ends:
                continue
            base, end = bases[-1], ends[-1]
            if base < start or (calendar_start-base).days > MAX_GAP_DAYS or (calendar_end-end).days > MAX_GAP_DAYS:
                continue
            observations = {}
            for code, rows in histories.items():
                selected = [p for p in rows if base <= p[0] <= end]
                if len(selected) - 1 < MIN_QUARTER_SAMPLES or _blocked_quality(base, end, qualities[code]):
                    break
                if any((b[0]-a[0]).days > MAX_GAP_DAYS for a, b in zip(selected, selected[1:])):
                    break
                value = math.prod((current[1] + current[2]) / previous[1]
                                  for previous, current in zip(selected, selected[1:])) - 1
                observations[code] = dict(total_return=value, sample_count=len(selected)-1)
            if len(observations) != len(funds):
                continue
            returns = [point['total_return'] for point in observations.values()]
            for point in observations.values():
                point['percentile'] = _percentile(returns, point['total_return'])
            quarters.append(dict(year=year, quarter=quarter, label=f'{year}Q{quarter}',
                                 calendar_start=calendar_start.isoformat(), calendar_end=calendar_end.isoformat(),
                                 start=base.isoformat(), end=end.isoformat(), observations=observations))
    return quarters


def rank_funds(funds, as_of=None, window_years=1):
    """Analyze all funds, then compare each category on a common recent date.

    One stale or invalid fund cannot move the rest of a category to an old
    baseline. A fund missing the common date remains visibly unranked.
    """
    years = _validate_window(window_years)
    cutoff = _day(as_of)
    analyzed = [analyze_fund(fund, cutoff, years) for fund in funds]
    groups = defaultdict(list)
    for result in analyzed:
        if result["rankable"]:
            groups[result["category"]].append(result)
    for category, group in groups.items():
        common = min(_day(row["metrics"]["as_of"]) for row in group)
        shared = []
        for result in group:
            current = analyze_fund(result, common, years)
            # Require an actual observation at the shared endpoint, not merely
            # the latest observation before it.
            if current["metrics"].get("as_of") != common.isoformat():
                current["rank_issues"].append("缺少共同比较日净值")
                current["rankable"] = False
                _eligibility(current, 'comparison_window')
            result.clear()
            result.update(current)
            if result["rankable"]:
                shared.append(result)
        # The starting observation must be shared as well as the endpoint.
        # Otherwise a fund missing the anniversary NAV could silently receive
        # several extra days of returns compared with its peers.
        if shared:
            target_start = _year_ago(common, years)
            common_starts = None
            for result in shared:
                dates = {_day(point["date"]) for point in result["nav_history"]
                         if target_start - timedelta(days=MAX_GAP_DAYS) <= _day(point["date"]) <= target_start}
                common_starts = dates if common_starts is None else common_starts & dates
            if not common_starts:
                for result in shared:
                    result["rankable"] = False
                    result["rank_issues"].append("同类缺少共同窗口起点净值")
                    _eligibility(result, 'comparison_window')
                shared = []
            else:
                common_start = max(common_starts)
                aligned = []
                for result in shared:
                    current = analyze_fund(result, common, years, window_start=common_start)
                    result.clear()
                    result.update(current)
                    if result["rankable"]:
                        aligned.append(result)
                shared = aligned
        count = len(shared)
        weights = WEIGHTS_BY_CATEGORY[category]
        for result in shared:
            result["peer_count"] = count
            result["comparison_as_of"] = common.isoformat()
            result['factor_basis'] = dict(model_version=result['model_version'], category=category, currency='CNY',
                window_years=years, start=result['metrics']['window_start'], end=common.isoformat(),
                peer_count=count, peer_codes=sorted(str(r.get('code', '')) for r in shared),
                weights=copy.deepcopy(weights),
                metrics={key: 'window_' + key for key in weights},
                return_basis='所选完整窗口按实际日数年化收益；固收＋卡玛分母下限0.1%',
                factor_definitions=copy.deepcopy({
                    'annualized_return': '分红再投总回报按实际日数年化，越高越好（仅纯债）',
                    'calmar': '窗口年化收益÷max(窗口最大回撤,0.1%)，越高越好（仅固收＋）',
                    'max_drawdown': '完整所选窗口最大回撤幅度，越低越好',
                    'volatility': '窗口日回报样本标准差×√252，越低越好',
                    'max_underwater_days': '从前高至修复或窗口末日的最长自然日数，越低越好，含未修复段',
                    'quarter_consistency': '至少2个共有日期对齐、完整自然季度的同类收益平均排名分位，越高越好',
                }),
                note='分位分母为同类且具备相同起止日、完整所选窗口的合格母基金代表份额；不混用其他窗口或类别。')
        if count < MIN_PEERS:
            for result in shared:
                result["rankable"] = False
                result["rank_issues"].append(f"同类合格样本仅{count}只，至少需要{MIN_PEERS}只才排名")
                _eligibility(result, 'peer_sample')
            continue
        quarters = _aligned_quarters(shared, _day(shared[0]['metrics']['window_start']), common)
        quarter_basis = [{k: value for k, value in quarter.items() if k != 'observations'} for quarter in quarters]
        for result in shared:
            observations = []
            for quarter in quarters:
                point = quarter['observations'][str(result['code'])]
                observations.append({**{k: value for k, value in quarter.items() if k != 'observations'}, **point})
            result['metrics']['window_quarters'] = observations
            result['metrics']['window_quarter_count'] = len(observations)
            result['metrics']['window_quarter_consistency'] = statistics.mean(p['percentile'] for p in observations) \
                if len(observations) >= MIN_COMPARABLE_QUARTERS else None
            result['factor_basis']['quarters'] = copy.deepcopy(quarter_basis)
            result['factor_basis']['quarter_peer_codes'] = sorted(str(r['code']) for r in shared)
            result['factor_basis']['quarter_min_samples'] = MIN_QUARTER_SAMPLES
            result['factor_basis']['quarter_min_count'] = MIN_COMPARABLE_QUARTERS
        if len(quarters) < MIN_COMPARABLE_QUARTERS:
            for result in shared:
                result['rankable'] = False
                result['rank_issues'].append(f'所选窗口仅{len(quarters)}个完整可比季度，至少需要{MIN_COMPARABLE_QUARTERS}个；未按缺失因子调权')
                _eligibility(result, 'performance')
            continue
        labels = {'annualized_return': '窗口年化收益', 'calmar': '卡玛（年化收益／回撤）',
                  'max_drawdown': '最大回撤', 'volatility': '年化波动',
                  'max_underwater_days': '回撤持续天数', 'quarter_consistency': '季度同类表现'}
        for key, weight in weights.items():
            metric_key = 'window_' + key
            label = labels[key]
            direction = -1 if key in ('max_drawdown', 'volatility', 'max_underwater_days') else 1
            values = [direction * r["metrics"][metric_key] for r in shared]
            for result in shared:
                value = result["metrics"][metric_key]
                # Quarterly consistency is already the mean of comparable
                # quarter ranking percentiles. Re-ranking that mean would
                # amplify small differences and change the stated factor.
                percentile = value if key == 'quarter_consistency' else _percentile(values, direction * value)
                result["score_breakdown"].append(dict(key=key, label=label, weight=weight,
                                                       metric_key=metric_key, window_years=years,
                                                       value=value, percentile=round(percentile, 2),
                                                       points=round(percentile * weight / 100, 4)))
        for result in shared:
            result["score"] = round(sum(x["points"] for x in result["score_breakdown"]), 1)
        ordered = sorted(shared, key=lambda r: (-r["score"], str(r.get("code", ""))))
        previous_score, previous_rank = None, 0
        for i, result in enumerate(ordered, 1):
            if result["score"] != previous_score:
                previous_rank = i
            result["rank"] = previous_rank
            previous_score = result["score"]
            _eligibility(result, 'scoring')
    return sorted(analyzed, key=lambda r: (r.get("category", "unknown"), r["rank"] is None,
                                           r["rank"] or 0, str(r.get("code", ""))))
