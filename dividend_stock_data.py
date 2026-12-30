"""Public inputs for cash-dividend-history screening, not payout safety ratings.

Only completed price bars and attributable cash-event observations are used.
Special/ordinary classification and declared payment currency are not invented.
No ledger, brokerage account, news feed, or trading context is accessed.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import urllib.parse
from zoneinfo import ZoneInfo

import stock_research_data as research
from connectors import canonical, market_currency

SOURCE = 'Yahoo Finance公开历史数据（非官方授权接口）'
ANNUAL_TYPES = {'annualNetIncome': 'net_income', 'annualTotalRevenue': 'revenue',
                'annualOperatingCashFlow': 'operating_cash_flow', 'annualCapitalExpenditure': 'capital_expenditure'}
HOSTS = ('query1.finance.yahoo.com', 'query2.finance.yahoo.com')


def _year_ago(day, years):
    try:
        return day.replace(year=day.year-years)
    except ValueError:
        return day.replace(year=day.year-years, day=28)


def _as_date(value):
    if isinstance(value, datetime):
        return value.date()
    return value if isinstance(value, date) else date.fromisoformat(str(value))


def _stamp(day, zone):
    return int(datetime.combine(day, datetime.min.time(), zone).timestamp())


def _fingerprint(payload):
    payload = {key: value for key, value in payload.items() if key != '_public_cache'}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def _parse_events(item, currency, start, end, source_url):
    meta = item['meta']
    zone = ZoneInfo(meta['exchangeTimezoneName']) if meta.get('exchangeTimezoneName') else research._market_zone(currency)
    events = item.get('events') or {}
    if not isinstance(events, dict):
        raise ValueError('公司行动事件结构无效')
    dividends, splits, issues = [], [], []
    seen_dividends, seen_splits = {}, {}
    for event_type, target, seen in [('dividends', dividends, seen_dividends), ('splits', splits, seen_splits)]:
        values = events.get(event_type, {})
        if not isinstance(values, dict):
            issues.append(event_type+'事件格式无效')
            continue
        for record in values.values():
            try:
                if not isinstance(record, dict):
                    raise ValueError('事件记录格式无效')
                day = research._day(record.get('date'), zone)
                if not start <= day <= end:
                    continue
                if event_type == 'dividends':
                    amount = research._number(record.get('amount'), positive=True)
                    if amount is None:
                        raise ValueError('现金派息金额缺失或无效')
                    if record.get('currency') not in (None, '', currency):
                        raise ValueError('事件币种与报价币种不同，未换汇或混合每股金额')
                    point = dict(date=day.isoformat(), ex_date=day.isoformat(), amount=amount, currency=currency,
                        kind='unknown', currency_basis='provider_chart_quote_currency',
                        source=SOURCE, source_url=source_url,
                        note='来源除息记录；未核验普通／特别类别及发行人宣派原币，不代表个人分红到账。')
                else:
                    numerator = research._number(record.get('numerator'), positive=True)
                    denominator = research._number(record.get('denominator'), positive=True)
                    ratio = numerator/denominator if numerator is not None and denominator is not None else None
                    if ratio is None and isinstance(record.get('splitRatio'), str):
                        parts = record['splitRatio'].split(':')
                        if len(parts) == 2:
                            a, b = (research._number(value, positive=True) for value in parts)
                            ratio = a/b if a is not None and b is not None else None
                    point = dict(date=day.isoformat(), ratio=ratio, source=SOURCE, source_url=source_url,
                                 basis_verified=False, reported_ratio=record.get('splitRatio'))
                    if ratio is None:
                        issues.append(day.isoformat()+' 拆合股比例待核验')
                if day in seen:
                    if seen[day] != point:
                        raise ValueError('同一除息／拆股日出现冲突记录')
                    continue
                seen[day] = point
                target.append(point)
            except (ValueError, TypeError, OverflowError, OSError) as exc:
                issues.append(event_type+'：'+str(exc))
    dividends.sort(key=lambda row: row['date'])
    splits.sort(key=lambda row: row['date'])
    return dividends, splits, list(dict.fromkeys(issues)), 'dividends' in events


def _parse_annual(payload, symbol, as_of, source_url):
    wrapper = payload.get('timeseries') or {}
    if wrapper.get('error'):
        raise ValueError('年度报表接口未返回成功结果')
    grouped = {}
    for series in wrapper.get('result') or []:
        if not isinstance(series, dict):
            continue
        meta = series.get('meta') or {}
        symbols = meta.get('symbol')
        symbols = [symbols] if isinstance(symbols, str) else symbols
        if symbols != [symbol]:
            raise ValueError('年度财报标的身份不一致')
        kinds = meta.get('type')
        kinds = [kinds] if isinstance(kinds, str) else kinds
        if not isinstance(kinds, list) or len(kinds) != 1 or kinds[0] not in ANNUAL_TYPES:
            continue
        remote = kinds[0]
        for row in series.get(remote) or []:
            if not isinstance(row, dict) or row.get('periodType') != '12M':
                continue
            try:
                period = date.fromisoformat(str(row.get('asOfDate')))
            except (ValueError, TypeError):
                continue
            if period > as_of:
                continue
            currency = row.get('currencyCode')
            if not isinstance(currency, str) or len(currency) != 3 or not currency.isupper() or not currency.isalpha():
                continue
            number = research._number(row.get('reportedValue'))
            if number is None:
                continue
            report = grouped.setdefault((period.isoformat(), currency), dict(period_end=period.isoformat(),
                period_type='annual', currency=currency, source=SOURCE, source_url=source_url,
                publication_date=None, publication_date_verified=False))
            key = ANNUAL_TYPES[remote]
            if key in report and abs(report[key]-number) > max(1e-6, abs(number)*1e-12):
                raise ValueError('同报告期、币种及财务字段存在冲突')
            report[key] = number
    reports = sorted(grouped.values(), key=lambda row: (row['period_end'], row['currency']), reverse=True)
    periods = sorted({row['period_end'] for row in reports}, reverse=True)[:3]
    reports = [row for row in reports if row['period_end'] in periods]
    if not any('net_income' in row for row in reports):
        raise ValueError('没有标明年度、币种和报告期的净利润数据')
    currencies = {row['currency'] for row in reports}
    return dict(reports=reports, currency=next(iter(currencies)) if len(currencies)==1 else None,
                source=SOURCE, source_url=source_url,
                note='仅年度公司净利润趋势，保留报表原币；不计算EPS、派息覆盖率或跨币种每股比率。报告期末不等于公告日。')


def _quote(profile, symbol, currency, as_of, history):
    latest = history[-1] if history else {}
    quote = dict(price=latest.get('raw_close'), date=latest.get('date'), currency=currency,
                 pe_ttm=None, pb=None, source=SOURCE if latest else None,
                 price_basis='最近已收盘原始收盘价' if latest else None,
                 valuation_as_of=None, valuation_source=None)
    if not isinstance(profile, dict) or not profile:
        return quote, []
    issues = []
    try:
        if profile.get('symbol') and canonical(profile['symbol'], currency) != symbol:
            raise ValueError('缓存证券代码不匹配')
        if profile.get('currency') != currency:
            raise ValueError('缓存报价币种不匹配')
        day = _as_date(profile.get('quote_date') or profile.get('date'))
        if day > as_of:
            raise ValueError('缓存报价日期晚于观察截止日')
        source = profile.get('source') or profile.get('quote_source')
        if not isinstance(source, str) or not source:
            raise ValueError('缓存报价来源缺失')
        price = research._number(profile.get('price'), positive=True)
        if price is not None:
            quote.update(price=price, date=day.isoformat(), source=source, price_basis='既有行情缓存；TTM计算仍用历史原始收盘价')
        valuation_day = _as_date(profile.get('valuation_as_of') or profile.get('ttm_as_of') or day)
        if valuation_day > as_of:
            raise ValueError('缓存估值日期晚于观察截止日')
        quote.update(pe_ttm=research._number(profile.get('pe_ttm')), pb=research._number(profile.get('pb')),
                     valuation_as_of=valuation_day.isoformat(), valuation_source=profile.get('valuation_source') or source)
    except (ValueError, TypeError) as exc:
        issues.append('既有行情缓存未采用：'+str(exc))
    return quote, issues


def fetch_stock(symbol, currency, fetcher=None, quote_profile=None, as_of=None):
    symbol = canonical(symbol, currency)
    if currency not in ('CNY', 'HKD', 'USD') or market_currency(symbol) != currency:
        raise ValueError('红利研究证券代码与币种不一致')
    at = _as_date(as_of) if as_of is not None else research._today()
    if at > research._today():
        raise ValueError('观察截止日不能在未来')
    if fetcher is None:
        from dividend_public_cache import cached_fetch_json
        fetcher = cached_fetch_json
    zone = research._market_zone(currency)
    requested_start = _year_ago(at, 6)
    period1, period2 = _stamp(requested_start, zone), _stamp(at+timedelta(days=1), zone)
    encoded = urllib.parse.quote(symbol, safe='')
    result = dict(symbol=symbol, currency=currency, market={'CNY': 'CN', 'HKD': 'HK', 'USD': 'US'}[currency],
        name=None, issuer_id=None, sector=None, is_reit=None, security_type=None,
        history=[], dividends=[], splits=[], split_issues=[], split_basis_verified=False,
        dividend_coverage=dict(start=None, end=None, complete=False, source_url=None,
            currency_basis='provider_chart_quote_currency', note='来源尚未取得；未知不当作零派息。'),
        financials=dict(reports=[], source_url=None), quote=dict(price=None, date=None, currency=currency, pe_ttm=None, pb=None, source=None),
        source_url=None, errors=[], diagnostics=[],
        coverage=dict(history=False, dividends=False, financials=False, quote=False, equity=False),
        fetched_at=datetime.now(research.TZ).isoformat(timespec='seconds'), data_provenance=[])
    failures = []
    for host in HOSTS:
        url = f'https://{host}/v8/finance/chart/{encoded}?'+urllib.parse.urlencode(dict(period1=period1, period2=period2, interval='1d', events='div,splits'))
        try:
            payload = fetcher(url)
            if payload.get('_public_cache'):
                result['data_provenance'].append(dict(module='历史日线与现金事件', **payload['_public_cache']))
            accepted = [point for point in research._parse_history(payload, symbol, currency) if _as_date(point['date']) <= at]
            if not accepted:
                raise ValueError('截止日之前无有效已收盘历史')
            item = payload['chart']['result'][0]
            meta = item['meta']
            result.update(source_url=url, name=meta.get('longName') or meta.get('shortName'),
                          security_type=str(meta.get('instrumentType') or '').upper() or None,
                          history=[dict(date=point['date'], adjusted_close=point['adjusted_close'], raw_close=point['raw_close']) for point in accepted],
                          history_as_of=accepted[-1]['date'], history_sha256=_fingerprint(payload))
            result['coverage']['history'] = True
            if result['security_type'] != 'EQUITY':
                result['errors'].append('仅限明确EQUITY正股；来源分类为'+str(result['security_type'])+'，未继续生成红利公司研究。')
                result['quote'], issues = _quote(None, symbol, currency, at, result['history'])
                result['errors'].extend(issues)
                result['diagnostics'].extend(failures)
                result['coverage']['quote'] = result['quote']['price'] is not None
                return result
            result['coverage']['equity'] = True
            end = _as_date(accepted[-1]['date'])
            dividends, splits, issues, event_field_present = _parse_events(item, currency, requested_start, end, url)
            result.update(dividends=dividends, splits=splits)
            result['split_issues'] = [issue for issue in issues if issue.startswith('splits') or '拆' in issue]
            calendar_years = list(range(at.year-5, at.year))
            counts = {str(year): sum(_as_date(point['date']).year==year for point in accepted) for year in calendar_years}
            first = _as_date(accepted[0]['date'])
            cash_issues = [issue for issue in issues if issue.startswith('dividends')]
            complete = first <= date(at.year-5, 1, 1) and end >= date(at.year-1, 12, 31) and all(value >= 200 for value in counts.values()) and not cash_issues
            result['dividend_coverage'] = dict(start=first.isoformat(), end=end.isoformat(), complete=complete,
                source_url=url, currency_basis='provider_chart_quote_currency', requested_start=requested_start.isoformat(),
                requested_end=at.isoformat(), calendar_years=calendar_years, observations_by_year=counts,
                events_requested=True, dividend_field_present=event_field_present,
                note='complete仅说明来源响应及日线覆盖最近5个完整自然年；无现金事件不保证零分红。除息年不冒充财政年度，普通／特别类别与宣派原币未核验。')
            recent_split = any(date(at.year-5, 1, 1) <= _as_date(row['date']) <= end for row in splits)
            result['split_basis_verified'] = not recent_split and not any('splits' in issue or '拆' in issue for issue in issues)
            if recent_split:
                result['errors'].append('最近5个完整自然年起存在拆合股；历史每股派息调整基础未统一，未再次机械调整金额。')
            result['errors'].extend(issues)
            result['coverage']['dividends'] = complete
            break
        except Exception as exc:
            failures.append(host+'：'+str(exc)[:180])
            # An exception after reading bars (e.g. a malformed events object)
            # must not leave a half-committed successful chart response.
            result['history'] = []
            result['coverage']['history'] = False
            result['coverage']['equity'] = False
    result['diagnostics'].extend(failures)
    if not result['coverage']['history']:
        result['errors'].append('历史日线／派息未取得：'+'；'.join(failures))
        return result
    result['quote'], issues = _quote(quote_profile, symbol, currency, at, result['history'])
    result['errors'].extend(issues)
    if not issues and isinstance(quote_profile, dict) and isinstance(quote_profile.get('is_reit'), bool):
        result['is_reit'] = quote_profile['is_reit']
    result['coverage']['quote'] = result['quote']['price'] is not None
    failures = []
    params = urllib.parse.urlencode(dict(symbol=symbol, type=','.join(ANNUAL_TYPES), period1=period1, period2=period2))
    for host in HOSTS:
        url = f'https://{host}/ws/fundamentals-timeseries/v1/finance/timeseries/{encoded}?'+params
        try:
            payload = fetcher(url)
            if payload.get('_public_cache'):
                result['data_provenance'].append(dict(module='年度财报', **payload['_public_cache']))
            result['financials'] = _parse_annual(payload, symbol, at, url)
            result['financials']['sha256'] = _fingerprint(payload)
            result['coverage']['financials'] = True
            break
        except Exception as exc:
            failures.append(host+'：'+str(exc)[:180])
    result['diagnostics'].extend(failures)
    if not result['coverage']['financials']:
        result['errors'].append('年度净利润资料未取得：'+'；'.join(failures))
    return result
