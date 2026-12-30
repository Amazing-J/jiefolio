"""Read public, identity-checked stock research supplements.

Existing broker profiles remain authoritative for live quotes/valuation. This
adapter supplies adjusted completed daily bars, explicitly dated company reports
and attributable news/calendar items. Missing data never becomes a zero metric.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from html import unescape
import hashlib
import json
import math
import os
import re
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

from connectors import canonical, market_currency
import copy

SOURCE = 'Yahoo Finance公开数据（非官方授权接口）'
MODULES = ('price,assetProfile,summaryDetail,defaultKeyStatistics,financialData,'
           'incomeStatementHistory,incomeStatementHistoryQuarterly,'
           'cashflowStatementHistory,cashflowStatementHistoryQuarterly,calendarEvents')
TIMESERIES = {'annualTotalRevenue': 'revenue', 'annualNetIncome': 'net_income',
              'annualOperatingCashFlow': 'operating_cash_flow', 'annualCapitalExpenditure': 'capital_expenditure'}
TZ = timezone(timedelta(hours=8))
SOURCE_SCHEMA_VERSION = 'research-sources-v5'
YAHOO_DIRECT_ENABLED = os.environ.get('JIEFOLIO_ENABLE_YAHOO_DIRECT', '').strip().lower() in ('1', 'true', 'yes')

_NATIVE_ERROR_PREFIXES = (
    '资讯与事件补充失败：',
    '公司资料补充失败：',
    'OpenD研究连接不可用：',
    'OpenD研究连接关闭异常',
    '富途OpenD（当前账号权限）补充未取得：',
)
_YAHOO_DIRECT_ERROR_PREFIXES = (
    '公开新闻未取得：',
    '暂无通过日期、链接及精确标的关联核验的公开报道',
    '公司档案／财报未取得：',
    '公司简介及部分估值接口未取得：',
)


def _today():
    return datetime.now(TZ).date()


def _raw(value):
    return value.get('raw') if isinstance(value, dict) else value


def _number(value, *, positive=False):
    value = _raw(value)
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (ValueError, TypeError):
        return None
    if not math.isfinite(number) or (positive and number <= 0):
        return None
    return number


def _text(value, limit=4000):
    if not isinstance(value, str):
        return None
    clean = re.sub(r'\s+', ' ', unescape(re.sub(r'<[^>]*>', '', value))).strip()
    return clean[:limit] or None


def _url(value):
    if not isinstance(value, str):
        return None
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password:
        return None
    return value if len(value) <= 3000 else None


def _day(timestamp, zone=TZ):
    timestamp = _number(timestamp)
    if timestamp is None:
        raise ValueError('来源日期缺失或无效')
    try:
        return datetime.fromtimestamp(timestamp, timezone.utc).astimezone(zone).date()
    except (ValueError, OverflowError, OSError):
        raise ValueError('来源日期缺失或无效') from None


def _completed_cutoff(currency, at=None):
    at = at or datetime.now(timezone.utc)
    zone = _market_zone(currency)
    local = at.astimezone(zone)
    close = (15, 10) if currency == 'CNY' else (16, 15)
    return local.date() if (local.hour, local.minute) >= close else local.date()-timedelta(days=1)


def _market_zone(currency):
    return ZoneInfo('America/New_York' if currency == 'USD' else 'Asia/Hong_Kong' if currency == 'HKD' else 'Asia/Shanghai')


def fetch_json(url):
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != 'https' or parsed.hostname not in ('query1.finance.yahoo.com', 'query2.finance.yahoo.com'):
        raise ValueError('不支持的公开研究资料地址')
    if not parsed.path.startswith(('/v8/finance/chart/', '/v10/finance/quoteSummary/', '/v1/finance/search', '/ws/fundamentals-timeseries/v1/finance/timeseries/')):
        raise ValueError('不支持的公开研究接口')
    request = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json'})
    with urllib.request.urlopen(request, timeout=15) as response:
        raw = response.read(5_000_001)
        if len(raw) > 5_000_000:
            raise ValueError('公开研究数据超过读取上限')
    return json.loads(raw)


def _parse_history(payload, symbol, currency):
    chart = payload.get('chart') or {}
    if chart.get('error'):
        raise ValueError('历史日线接口暂不可用')
    results = chart.get('result') or []
    if len(results) != 1:
        raise ValueError('历史日线未返回唯一标的')
    item = results[0]
    meta = item.get('meta') or {}
    if str(meta.get('symbol', '')).upper() != symbol.upper():
        raise ValueError('历史日线标的身份不匹配')
    if meta.get('currency') != currency:
        raise ValueError('历史日线报价币种不匹配')
    zone_name = meta.get('exchangeTimezoneName')
    try:
        zone = ZoneInfo(zone_name) if isinstance(zone_name, str) else timezone(timedelta(seconds=int(meta.get('gmtoffset', 0))))
    except (ValueError, KeyError, TypeError):
        raise ValueError('历史日线时区无效') from None
    stamps = item.get('timestamp') or []
    indicators = item.get('indicators') or {}
    adjusted_sets = indicators.get('adjclose') or []
    if len(adjusted_sets) != 1:
        raise ValueError('缺少可核验的调整收盘价，未用未复权价格代替')
    adjusted = adjusted_sets[0].get('adjclose') or []
    raw_sets = indicators.get('quote') or []
    raw_closes = raw_sets[0].get('close') or [] if raw_sets else []
    if len(stamps) != len(adjusted):
        raise ValueError('调整日线日期与价格长度不一致')
    cutoff = _completed_cutoff(currency)
    rows = {}
    for index, stamp in enumerate(stamps):
        day = _day(stamp, zone)
        if day > cutoff:
            continue
        value = _number(adjusted[index], positive=True)
        if value is None:
            continue
        raw_close = _number(raw_closes[index], positive=True) if index < len(raw_closes) else None
        point = dict(date=day.isoformat(), close=value, adjusted_close=value, raw_close=raw_close)
        if day in rows and rows[day] != point:
            raise ValueError('同一交易日调整收盘价冲突')
        rows[day] = point
    if not rows:
        raise ValueError('没有有效的已收盘调整日线')
    return [rows[key] for key in sorted(rows)]


def _metric(value, as_of, url, currency=None):
    number = _number(value)
    if number is None:
        return None
    metric = dict(value=number, as_of=as_of, source=SOURCE, source_url=url)
    if currency:
        metric['currency'] = currency
    return metric


def _parse_company(payload, symbol, currency, url):
    wrapper = payload.get('quoteSummary') or {}
    if wrapper.get('error'):
        raise ValueError('公司与财报接口暂不可用或需要数据权限')
    result = wrapper.get('result') or []
    if len(result) != 1:
        raise ValueError('公司与财报接口未返回唯一标的')
    item = result[0]
    price = item.get('price') or {}
    if str(price.get('symbol', '')).upper() != symbol.upper():
        raise ValueError('公司档案标的身份不匹配')
    if price.get('currency') != currency:
        raise ValueError('公司档案报价币种不匹配')
    quoted = _day(price.get('regularMarketTime'), _market_zone(currency))
    if quoted > _today():
        raise ValueError('公司指标报价日期在未来')
    profile = item.get('assetProfile') or {}
    summary = item.get('summaryDetail') or {}
    stats = item.get('defaultKeyStatistics') or {}
    as_of = quoted.isoformat()
    company = dict(name=_text(price.get('longName') or price.get('shortName'), 200),
                   sector=_text(profile.get('sector'), 160), industry=_text(profile.get('industry'), 160),
                   website=_url(profile.get('website')), description=_text(profile.get('longBusinessSummary')),
                   as_of=as_of, source=SOURCE, source_url=url, metrics={})
    fields = {'market_cap': (price.get('marketCap'), currency),
              'pe_ttm': (summary.get('trailingPE'), None),
              'forward_pe': (summary.get('forwardPE'), None),
              'pb': (stats.get('priceToBook'), None),
              'dividend_yield': (summary.get('dividendYield'), None),
              'payout_ratio': (summary.get('payoutRatio'), None),
              'beta': (summary.get('beta'), None)}
    for name, (value, denom) in fields.items():
        metric = _metric(value, as_of, url, denom)
        if metric is not None:
            company['metrics'][name] = metric
    # EPS, book value per share, share count and ADR ratios are deliberately not
    # inferred from corporate reports and a different listed share's price.
    financial_currency = (item.get('financialData') or {}).get('financialCurrency')
    financial_currency = financial_currency if isinstance(financial_currency, str) and re.fullmatch(r'[A-Z]{3}', financial_currency) else None
    reports = {}
    for period_type, income_module, cash_module in (
            ('annual', 'incomeStatementHistory', 'cashflowStatementHistory'),
            ('quarterly', 'incomeStatementHistoryQuarterly', 'cashflowStatementHistoryQuarterly')):
        for module, list_key, mapping in (
                (income_module, 'incomeStatementHistory', {'totalRevenue': 'revenue', 'netIncome': 'net_income', 'operatingIncome': 'operating_income'}),
                (cash_module, 'cashflowStatements', {'totalCashFromOperatingActivities': 'operating_cash_flow', 'capitalExpenditures': 'capital_expenditure'})):
            for statement in (item.get(module) or {}).get(list_key) or []:
                if not financial_currency or not isinstance(statement, dict):
                    continue
                try:
                    end = _day(statement.get('endDate'))
                except ValueError:
                    continue
                if end > _today():
                    continue
                report = reports.setdefault((end.isoformat(), period_type), dict(period_end=end.isoformat(),
                    period_type=period_type, currency=financial_currency, unit='currency_units',
                    capital_expenditure_convention='cash_flow_signed', source=SOURCE, source_url=url))
                for remote, local in mapping.items():
                    value = _number(statement.get(remote))
                    if value is not None:
                        if local in report and abs(report[local]-value) > max(1e-6, abs(value)*1e-12):
                            raise ValueError('同一财报期、币种及指标存在冲突')
                        report[local] = value
                        report.setdefault('field_evidence',{})[local] = dict(value=value,period_end=report['period_end'],
                            period_type=period_type,currency=financial_currency,unit='currency_units',
                            source=SOURCE,source_url=url,capital_expenditure_convention='cash_flow_signed' if local=='capital_expenditure' else None)
    values = [value for value in reports.values() if any(key in value for key in ('revenue', 'net_income', 'operating_income', 'operating_cash_flow', 'capital_expenditure'))]
    values.sort(key=lambda r: (r['period_end'], r['period_type']), reverse=True)
    financials = dict(currency=financial_currency, reports=values, latest=values[0] if values else None,
                      source=SOURCE, source_url=url,
                      note='公司报表金额按原始财报币种列示；不与跨上市份额股价、股数或每股指标混算。')
    calendar = []
    earnings = (item.get('calendarEvents') or {}).get('earnings') or {}
    for value in earnings.get('earningsDate') or []:
        try:
            day = _day(value)
        except ValueError:
            continue
        if abs((day-_today()).days) > 366:
            continue
        ident = hashlib.sha256((symbol+'|earnings|'+day.isoformat()).encode()).hexdigest()[:24]
        calendar.append(dict(id=ident, title='财报日历日期（以公司正式公告为准）', date=day.isoformat(),
                             url=f'https://finance.yahoo.com/quote/{urllib.parse.quote(symbol, safe="")}/calendar/',
                             source=SOURCE, kind='earnings_calendar', symbol=symbol,
                             estimated=earnings.get('isEarningsDateEstimate') is not False))
    return company, financials, calendar


def _parse_news(payload, symbol):
    result, seen = [], set()
    for row in payload.get('news') or []:
        if not isinstance(row, dict) or symbol.upper() not in {str(s).upper() for s in row.get('relatedTickers') or []}:
            continue
        title, url = _text(row.get('title'), 400), _url(row.get('link'))
        publisher = _text(row.get('publisher'), 160)
        try:
            day = _day(row.get('providerPublishTime'))
        except ValueError:
            continue
        if not title or not url or not publisher or day > _today():
            continue
        ident = hashlib.sha256((symbol+'|'+url+'|'+day.isoformat()).encode()).hexdigest()[:24]
        if ident in seen:
            continue
        seen.add(ident)
        result.append(dict(id=ident, title=title, date=day.isoformat(), url=url, source=publisher,
                           kind='news', symbol=symbol, discovery_source=SOURCE))
    return sorted(result, key=lambda row: (row['date'], row['id']), reverse=True)[:15]


def _parse_financial_timeseries(payload, symbol, url):
    wrapper = payload.get('timeseries') or {}
    if wrapper.get('error'):
        raise ValueError('年度报表时间序列接口暂不可用')
    reports = {}
    for series in wrapper.get('result') or []:
        if not isinstance(series, dict):
            continue
        meta = series.get('meta') or {}
        symbols = meta.get('symbol')
        if isinstance(symbols, str):
            symbols = [symbols]
        if not isinstance(symbols, list) or len(symbols) != 1 or str(symbols[0]).upper() != symbol.upper():
            raise ValueError('年度报表时间序列标的身份不匹配')
        kinds = meta.get('type')
        if isinstance(kinds, str):
            kinds = [kinds]
        if not isinstance(kinds, list) or len(kinds) != 1 or kinds[0] not in TIMESERIES:
            continue
        remote = kinds[0]
        local = TIMESERIES[remote]
        for row in series.get(remote) or []:
            if not isinstance(row, dict) or row.get('periodType') != '12M':
                continue
            try:
                end = date.fromisoformat(str(row.get('asOfDate')))
            except (ValueError, TypeError):
                continue
            currency = row.get('currencyCode')
            value = _number(row.get('reportedValue'))
            if end > _today() or value is None or not isinstance(currency, str) or not re.fullmatch(r'[A-Z]{3}', currency):
                continue
            key = (end.isoformat(), currency)
            report = reports.setdefault(key, dict(period_end=end.isoformat(), period_type='annual',
                currency=currency, unit='currency_units', capital_expenditure_convention='cash_flow_signed',
                source=SOURCE, source_url=url))
            if local in report and abs(report[local]-value) > max(1e-6, abs(value)*1e-12):
                raise ValueError('同一财报期、币种及指标存在冲突')
            report[local] = value
            report.setdefault('field_evidence',{})[local] = dict(value=value,period_end=report['period_end'],
                period_type='annual',currency=currency,unit='currency_units',source=SOURCE,source_url=url,
                capital_expenditure_convention='cash_flow_signed' if local=='capital_expenditure' else None)
    values = sorted(reports.values(), key=lambda r: (r['period_end'], r['currency']), reverse=True)
    if not values:
        raise ValueError('没有同时标明标的、12个月财报期及报表币种的有效年度金额')
    currencies = {row['currency'] for row in values}
    for report in values:
        report['complete'] = all(key in report for key in ('revenue', 'net_income', 'operating_cash_flow', 'capital_expenditure'))
    return dict(currency=next(iter(currencies)) if len(currencies) == 1 else None,
                reports=values, latest=values[0], source=SOURCE, source_url=url,
                note='年度报表金额按各记录currencyCode和12M财报期列示；跨币种或不同期间不合并，不换算成每股金额。')


def fetch_research_json(url):
    """Use the existing validated public-original route for compatible data only.

    The raw ``fetch_json`` function stays direct because the cache calls it on
    a miss. Profile and news URLs are not accepted by the public collector.
    """
    parsed = urllib.parse.urlsplit(url)
    if parsed.hostname in ('query1.finance.yahoo.com', 'query2.finance.yahoo.com') and parsed.path.startswith(
            ('/v8/finance/chart/', '/ws/fundamentals-timeseries/v1/finance/timeseries/')):
        from dividend_public_cache import cached_fetch_json
        return cached_fetch_json(url)
    return fetch_json(url)


def _source_reason(error):
    text = str(error).casefold()
    if '403' in text or 'forbidden' in text:
        return '公开接口拒绝访问，等待可用来源或公共原始资料'
    if '401' in text or 'unauthorized' in text:
        return '公开接口需要数据权限，尚未取得此模块'
    if '429' in text or 'rate limit' in text:
        return '公开接口暂时限流，保留已有资料'
    if 'timeout' in text or 'timed out' in text:
        return '公开接口响应超时，保留已有资料'
    if '48小时' in text or '14天' in text or '过期' in text:
        return '公共原始资料已过期，等待重新采集'
    return '来源未返回通过标的、日期及口径校验的资料'


def _cache_provenance(payload, url):
    meta = payload.get('_public_cache') if isinstance(payload, dict) else None
    if meta is None:
        return None
    if not isinstance(meta, dict):
        raise ValueError('公共缓存来源标记无效')
    from dividend_public_cache import cache_key, max_age
    try:
        fetched = datetime.fromisoformat(str(meta.get('fetched_at')).replace('Z', '+00:00'))
        if fetched.tzinfo is None or fetched.utcoffset() is None:
            raise ValueError('缓存时间未标明时区')
        age = datetime.now(timezone.utc)-fetched.astimezone(timezone.utc)
        if age < timedelta(0) or age > max_age(url) or cache_key(meta.get('original_url')) != cache_key(url):
            raise ValueError('缓存时间或来源不一致')
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError('公共缓存来源标记校验失败：'+str(exc)) from None
    return dict(fetched_at=meta['fetched_at'], original_url=meta['original_url'])


def _complete_annual(financials):
    annual=[r for r in financials.get('reports') or [] if r.get('period_type')=='annual']
    latest=max(annual,key=lambda r:r.get('period_end',''),default={})
    needed=('revenue','net_income','operating_cash_flow','capital_expenditure')
    return bool(latest) and latest.get('unit')=='currency_units' and all(_number(latest.get(key)) is not None for key in needed)


def _check_now():
    return datetime.now(TZ)


def _module_complete(result, module):
    if module == 'company':
        company=result.get('company') or {}
        return bool(company and not company.get('identity_only') and any(company.get(key) for key in
                    ('description','business','industry','sector','metrics')))
    if module == 'financials':
        return _complete_annual(result.get('financials') or {})
    return bool(result.get('events')) if module == 'events' else bool(result.get('history'))


def _error_modules(error):
    text = str(error or '')
    if text.startswith('调整日线未取得：'):
        return ('history',)
    if text.startswith(('公司档案／财报未取得：',)):
        return ('company', 'financials')
    if text.startswith(('公司简介及部分估值接口未取得：', '公司资料未取得：', '公司资料补充失败：')):
        return ('company',)
    if text.startswith(('年度报表补充未取得：', '未取得标明财报期和报表币种的公司财报金额', '年度财报未取得：', '年度利润表口径待核验：', '年度现金流口径待核验：', '部分年度报表字段缺失', '暂无同时标明年报')):
        return ('financials',)
    if text.startswith(('公开新闻未取得：', '暂无通过日期、链接及精确标的关联核验的公开报道', '公告索引未取得：', '资讯与事件补充失败：', '巨潮公告')):
        return ('events',)
    return ()


def _filter_reusable_errors(errors, *, deferred, result, yahoo_direct=False, native_enabled=None):
    cleaned = []
    has_company = bool(result.get('company') and not result['company'].get('identity_only'))
    has_financials = bool((result.get('financials') or {}).get('reports'))
    events = result.get('events') or []
    has_news = any(isinstance(e, dict) and e.get('kind') == 'news' for e in events)
    has_announcements = any(isinstance(e, dict) and e.get('kind') in ('announcement', 'announcement_index') for e in events)
    for raw in errors or ():
        text = str(raw)
        if not text or text.startswith('调整日线未取得：'):
            continue
        if native_enabled is False and text.startswith(_NATIVE_ERROR_PREFIXES):
            continue
        if not yahoo_direct and text.startswith(_YAHOO_DIRECT_ERROR_PREFIXES):
            continue
        mods = _error_modules(text)
        if mods and not any(m in deferred for m in mods):
            continue
        if has_company and text.startswith(('公司档案／财报未取得：', '公司简介及部分估值接口未取得：', '公司资料未取得：', '公司资料补充失败：')):
            continue
        if has_financials and text.startswith(('年度报表补充未取得：', '未取得标明财报期和报表币种的公司财报金额', '年度财报未取得：')):
            continue
        if has_news and text.startswith(('公开新闻未取得：', '暂无通过日期、链接及精确标的关联核验的公开报道', '资讯与事件补充失败：')):
            continue
        if not yahoo_direct and has_announcements and text.startswith(('公开新闻未取得：', '暂无通过日期、链接及精确标的关联核验的公开报道')):
            continue
        cleaned.append(text)
    return list(dict.fromkeys(cleaned))


def _reuse_scheduled_modules(result, previous, scheduled, modules=('company','financials','events'),
                             *, yahoo_direct=False, native_enabled=None):
    """Reuse only this exact user's stored security; clocks are checks, not data dates."""
    result.update(module_checks={}, module_check_status={}, deferred_modules=[])
    if not scheduled or not isinstance(previous,dict) or any(previous.get(key)!=result[key] for key in ('symbol','currency')):
        return set()
    if previous.get('source_schema_version') and previous['source_schema_version'] != SOURCE_SCHEMA_VERSION:
        return set()
    checks=previous.get('module_checks');statuses=previous.get('module_check_status')
    checks=checks if isinstance(checks,dict) else {};statuses=statuses if isinstance(statuses,dict) else {}
    now=_check_now()
    deferred=set()
    for module in modules:
        stamp=checks.get(module)
        try:
            at=datetime.fromisoformat(stamp.replace('Z','+00:00'))
            if at.tzinfo is None or at.utcoffset() is None or at>now:
                continue
        except (AttributeError,TypeError,ValueError,OverflowError):
            continue
        result['module_checks'][module]=stamp
        if module in statuses:result['module_check_status'][module]=statuses[module]
        success=_module_complete(previous,module) and statuses.get(module,'available')=='available'
        interval=timedelta(days=7 if module in ('company','financials') and success else 1)
        if now-at>=interval:
            continue
        deferred.add(module)
        if module in previous:result[module]=copy.deepcopy(previous[module])
        result['coverage'][module]=bool((previous.get('coverage') or {}).get(module,_module_complete(previous,module)))
    result['deferred_modules']=[module for module in modules if module in deferred]
    if deferred:
        for attempt in previous.get('source_attempts') or []:
            if isinstance(attempt,dict) and attempt.get('module') in deferred:
                saved=copy.deepcopy(attempt)
                if saved.get('status') in ('available','partial','cached','ok'):saved['via']='cache'
                result['source_attempts'].append(saved)
        result['data_provenance']=copy.deepcopy([row for row in previous.get('data_provenance') or []
            if isinstance(row,dict) and row.get('module') in deferred])
        result['errors'].extend(_filter_reusable_errors(
            previous.get('errors') or [],
            deferred=deferred,
            result=result,
            yahoo_direct=yahoo_direct,
            native_enabled=native_enabled,
        ))
        if previous.get('security_type'):result['security_type']=previous['security_type']
    return deferred


def _record_module_check(result, module):
    result.setdefault('module_checks',{})[module]=_check_now().isoformat(timespec='seconds')


def _finish_module_checks(result, attempted):
    for module in attempted:
        result.setdefault('module_check_status',{})[module]='available' if _module_complete(result,module) else 'failed'
    result['errors']=list(dict.fromkeys(result.get('errors') or []))
    return result


def supplement_failure(result, provider, modules, exc):
    """A failed optional source must not discard independently obtained evidence."""
    detail=str(exc)[:220]
    for module in modules:
        result.setdefault('source_attempts',[]).append(dict(module=module,provider=provider,
            source_url=None,status='failed',via='direct',data_as_of=None,fetched_at=None,
            reason=_source_reason(exc),detail=detail))
    result.setdefault('errors',[]).append(provider+'补充未取得：'+detail)


def apply_supplement(result, supplement):
    # Commit a supplement only after every module passed structural validation.
    # A malformed optional source cannot leave half of a primary result changed.
    import copy
    staged=copy.deepcopy(result)
    _apply_supplement(staged,supplement)
    result.clear();result.update(staged)
    return result


def _apply_supplement(result, supplement):
    """Fill missing modules without mixing amounts or identities across sources."""
    if (not isinstance(supplement,dict) or supplement.get('symbol')!=result['symbol']
            or supplement.get('currency')!=result['currency']):
        raise ValueError('备用研究来源的证券身份或币种不匹配')
    if result.get('security_type') not in (None,'EQUITY'):
        return result
    if supplement.get('security_type') not in (None,'EQUITY'):
        raise ValueError('备用来源标记为非公司股票，暂停公司研究补充')
    for key in ('company','financials'):
        if supplement.get(key) is not None and not isinstance(supplement[key],dict):
            raise ValueError('备用来源的'+key+'模块结构无效')
    for key in ('events','source_attempts','errors'):
        if supplement.get(key) is not None and not isinstance(supplement[key],list):
            raise ValueError('备用来源的'+key+'模块结构无效')
    extra_reports=(supplement.get('financials') or {}).get('reports') or []
    if not isinstance(extra_reports,list) or any(not isinstance(r,dict) for r in extra_reports):
        raise ValueError('备用来源的报表结构无效')
    result.setdefault('source_attempts',[]).extend(supplement.get('source_attempts') or [])
    company=result.get('company') or {};other=supplement.get('company') or {}
    if other and (not company or company.get('identity_only')):
        result['company']=other
        result['coverage']['company']=not other.get('identity_only',False)
    financials=result.get('financials') or {};alternate=supplement.get('financials') or {}
    # Keep each statement intact. A recent quarter cannot block an annual
    # supplement, and an older annual cannot erase a newer partial statement.
    def report_key(report):return (report.get('period_end'),report.get('period_type'),report.get('currency'))
    needed=('revenue','net_income','operating_cash_flow','capital_expenditure')
    merged={report_key(r):r for r in financials.get('reports') or []}
    alternate_owned=set()
    for report in alternate.get('reports') or []:
        key=report_key(report);prior=merged.get(key)
        prior_fields={k for k in needed if prior and _number(prior.get(k)) is not None}
        new_fields={k for k in needed if _number(report.get(k)) is not None}
        better=(report.get('unit')=='currency_units' and prior_fields<=new_fields
                and (prior_fields<new_fields or prior and prior.get('unit')!='currency_units'))
        if prior is None or better:
            merged[key]=report;alternate_owned.add(key)
    if alternate_owned:
        reports=sorted(merged.values(),key=lambda r:(r.get('period_end',''),r.get('period_type','')),reverse=True)
        latest=reports[0]
        owner=alternate if report_key(latest) in alternate_owned else financials
        currencies={r.get('currency') for r in reports}
        result['financials']={**owner,'reports':reports,'latest':latest,
            'currency':next(iter(currencies)) if len(currencies)==1 else None}
        result['coverage']['financials']=True
    originals={e['id']:e for e in result.get('events') or [] if isinstance(e,dict) and e.get('id')}
    for event in supplement.get('events') or []:
        if not isinstance(event,dict) or event.get('symbol')!=result['symbol'] or not event.get('id'):
            continue
        originals[event['id']]=event
    result['events']=sorted(originals.values(),key=lambda e:(e.get('date',''),e['id']),reverse=True)
    result['coverage']['events']=bool(result['events'])
    if result.get('security_type') is None and supplement.get('security_type')=='EQUITY':
        result['security_type']='EQUITY'
    errors=list(result.get('errors') or [])
    resolved=[]
    if result.get('company') and not result['company'].get('identity_only'):
        resolved.extend(('公司档案／财报未取得：','公司简介及部分估值接口未取得：'))
    if result.get('financials',{}).get('reports'):
        resolved.extend(('年度报表补充未取得：','未取得标明财报期和报表币种的公司财报金额'))
    if any(e.get('kind')=='news' for e in result['events']):
        resolved.extend(('公开新闻未取得：','暂无通过日期、链接及精确标的关联核验的公开报道','资讯与事件补充失败：'))
    elif not YAHOO_DIRECT_ENABLED and any(e.get('kind') in ('announcement','announcement_index') for e in result['events']):
        resolved.extend(('公开新闻未取得：','暂无通过日期、链接及精确标的关联核验的公开报道'))
    result['errors']=list(dict.fromkeys([str(e) for e in errors if not any(str(e).startswith(prefix) for prefix in resolved)]
                                       +[str(e) for e in supplement.get('errors') or []]))
    return result


def fetch_research(symbol, currency, fetch_json=None, *, alternate_fetcher=None, market_fetcher=None,
                   cninfo_fetcher=None, kline_fetcher=None, profile_fetcher=None, sec_fetcher=None,
                   previous=None, scheduled=False, native_enabled=None):
    symbol = canonical(symbol, currency)
    if currency not in ('CNY', 'HKD', 'USD') or market_currency(symbol) != currency:
        raise ValueError('研究标的代码与报价币种不匹配')
    yahoo_direct = (fetch_json is not None) or YAHOO_DIRECT_ENABLED
    fetcher = fetch_json or fetch_research_json
    encoded = urllib.parse.quote(symbol, safe='')
    root = f'https://finance.yahoo.com/quote/{encoded}/'
    result = dict(symbol=symbol, currency=currency, company={}, financials=dict(currency=None, reports=[], latest=None),
                  events=[], history=[], source=SOURCE, source_url=root, errors=[],
                  security_type=None, source_attempts=[], data_provenance=[],source_schema_version=SOURCE_SCHEMA_VERSION,
                  fetched_at=datetime.now(TZ).isoformat(timespec='seconds'),
                  history_adjustment='Yahoo同源调整收盘价adjclose；仅已收盘交易日，包含其分红及拆分调整口径，非盘中报价。',
                  coverage=dict(history=False, company=False, financials=False, events=False),
                  limitations=['新闻是结构化来源关联的公开报道，未经公司公告确认的内容不能视为已证实事件。',
                               '公开公司档案或财报接口可能受权限限制；数据缺失时保留缺口。'])
    deferred=_reuse_scheduled_modules(result,previous,scheduled,yahoo_direct=yahoo_direct,native_enabled=native_enabled)
    attempted=set()

    def observe(module, label, url, parser):
        attempted.add(module);_record_module_check(result,module)
        attempt = dict(module=module, label=label, provider=SOURCE, source_url=url,
                       status='failed', via='direct', data_as_of=None,
                       fetched_at=None, reason='', detail='')
        result['source_attempts'].append(attempt)
        try:
            payload = fetcher(url)
            provenance = _cache_provenance(payload, url)
            original = provenance['original_url'] if provenance else url
            parsed = parser(payload, original)
            attempt.update(status='available', source_url=original,
                           fetched_at=provenance['fetched_at'] if provenance else datetime.now(TZ).isoformat(timespec='seconds'),
                           via='public_cache' if provenance else 'direct')
            if provenance:
                result['data_provenance'].append(dict(module=module, label=label, **provenance))
            return parsed, payload, attempt
        except Exception as exc:
            attempt.update(reason=_source_reason(exc), detail=str(exc)[:220])
            raise

    # Matching request keys let research reuse the same checked originals as
    # the dividend screen. A different requested period never redates a cache.
    zone = _market_zone(currency)
    end_day = _today()+timedelta(days=1)
    end_stamp = int(datetime.combine(end_day, datetime.min.time(), zone).timestamp())
    start_stamp = int(datetime.combine(_today()-timedelta(days=2*366), datetime.min.time(), zone).timestamp())
    chart_params = urllib.parse.urlencode(dict(period1=start_stamp, period2=end_stamp, interval='1d', events='div,splits'))
    chart_errors = []
    for host in ('query1.finance.yahoo.com', 'query2.finance.yahoo.com'):
        url = f'https://{host}/v8/finance/chart/{encoded}?'+chart_params
        try:
            history, payload, attempt = observe('history', '已收盘调整日线', url,
                lambda value, original: _parse_history(value, symbol, currency))
            result['history'] = history
            # Identity and quote currency were checked by the parser above.
            meta = payload['chart']['result'][0]['meta']
            instrument_type = meta.get('instrumentType')
            if isinstance(instrument_type, str) and instrument_type.strip():
                result['security_type'] = instrument_type.strip().upper()
            name = _text(meta.get('longName') or meta.get('shortName'), 200)
            original = attempt['source_url']
            if name and 'company' not in deferred:
                result['company'] = dict(name=name, as_of=history[-1]['date'],
                                         source=SOURCE, source_url=original, metrics={}, identity_only=True)
            result['history_source_url'] = original
            result['history_meta'] = dict(sample_count=len(history), start=history[0]['date'],
                                          as_of=history[-1]['date'], currency=currency, source=SOURCE, source_url=original,
                                          adjustment='cash_and_split_adjusted')
            result['coverage']['history'] = True
            attempt['data_as_of'] = history[-1]['date']
            break
        except Exception as exc:
            chart_errors.append(str(exc)[:160])
    if not result['history'] and (fetch_json is None or kline_fetcher is not None):
        try:
            import free_market_sources
            k_rows, k_meta = free_market_sources.fetch_tencent_kline(symbol, currency, fetcher=kline_fetcher)
            result['history'] = k_rows
            result['history_source_url'] = k_meta['source_url']
            result['history_meta'] = k_meta
            result['history_adjustment'] = k_meta['adjustment_note']
            result['coverage']['history'] = True
            result['source_attempts'].append(dict(
                module='history', label='已收盘调整日线', provider=k_meta['source'],
                source_url=k_meta['source_url'], status='available', via='direct',
                data_as_of=k_meta['as_of'], fetched_at=k_meta['fetched_at'],
                reason='', detail=f"腾讯日K回退（{k_meta['ticker']}，{k_meta['adjustment']}）",
            ))
            result['errors'] = [e for e in result['errors'] if not str(e).startswith('调整日线未取得：')]
        except Exception as exc:
            result['source_attempts'].append(dict(
                module='history', label='已收盘调整日线', provider='腾讯财经历史日K（公开行情）',
                source_url=None, status='failed', via='direct',
                data_as_of=None, fetched_at=None, reason=_source_reason(exc), detail=str(exc)[:220],
            ))
    if not result['history']:
        result['errors'].append('调整日线未取得：'+(chart_errors[-1] if chart_errors else '来源无有效结果'))
    if result['security_type'] not in (None, 'EQUITY'):
        result['company'] = {}
        result['financials'] = dict(currency=None,reports=[],latest=None)
        result['events'] = []
        for module in ('company','financials','events'):result['coverage'][module]=False
        message = '公开档案将此标的分类为'+result['security_type']+'，需核对产品分类，未生成公司个股研究。'
        result['errors'].append(message)
        for module, label in (('company', '公司资料与估值'), ('financials', '公司财务报表'), ('events', '公开资讯')):
            result['source_attempts'].append(dict(module=module,label=label,provider=SOURCE,source_url=None,
                status='not_attempted',via=None,data_as_of=None,fetched_at=None,reason=message,detail=''))
        return _finish_module_checks(result,attempted)
    company_due='company' not in deferred
    financials_due='financials' not in deferred
    events_due='events' not in deferred
    requested=['price']
    if company_due:requested.extend(('assetProfile','summaryDetail','defaultKeyStatistics','financialData'))
    if financials_due:requested.extend(('financialData','incomeStatementHistory','incomeStatementHistoryQuarterly','cashflowStatementHistory','cashflowStatementHistoryQuarterly'))
    if events_due:requested.append('calendarEvents')
    url = f'https://query1.finance.yahoo.com/v10/finance/quoteSummary/{encoded}?modules='+urllib.parse.quote(','.join(dict.fromkeys(requested)), safe='')
    if (company_due or financials_due) and yahoo_direct:
        try:
            values, payload, attempt = observe('company' if company_due else 'financials', '公司资料与估值' if company_due else '公司财务报表', url,
                lambda value, original: _parse_company(value, symbol, currency, original))
            company, financials, calendar = values
            if company_due:
                result['company']=company
                result['coverage']['company'] = bool(company.get('name') or company.get('metrics'))
            if financials_due:
                attempted.add('financials');_record_module_check(result,'financials')
                result['financials']=financials
                result['coverage']['financials'] = bool(financials.get('reports'))
            if events_due:result['events'].extend(calendar)
            attempt['data_as_of'] = company.get('as_of')
            if company_due and not result['coverage']['company']:
                attempt.update(status='empty', reason='接口有响应，但未取得有效公司资料')
            if financials_due and financials.get('reports'):
                result['source_attempts'].append(dict(module='financials',label='公司财务报表',provider=SOURCE,
                    source_url=financials.get('source_url'),status='available',via=attempt['via'],
                    data_as_of=max(r['period_end'] for r in financials['reports']),fetched_at=attempt['fetched_at'],reason='',detail=''))
            elif financials_due:
                result['errors'].append('未取得标明财报期和报表币种的公司财报金额')
        except Exception as exc:
            result['errors'].append('公司档案／财报未取得：'+str(exc)[:160])
    elif company_due and not yahoo_direct:
        attempted.add('company'); _record_module_check(result, 'company')
        result['source_attempts'].append(dict(module='company', label='公司资料与估值', provider=SOURCE,
            source_url=None, status='not_attempted', via=None, data_as_of=None, fetched_at=None,
            reason='已停用云端Yahoo直连，不请求Yahoo公司档案接口', detail=''))
    if financials_due and not result['coverage']['financials']:
        from dividend_stock_data import ANNUAL_TYPES
        # Use the collector's exact type order, not an equivalent reordered list.
        params = urllib.parse.urlencode(dict(symbol=symbol, type=','.join(ANNUAL_TYPES),
                                             period1=end_stamp-6*366*86400, period2=end_stamp))
        annual_errors = []
        for host in ('query1.finance.yahoo.com', 'query2.finance.yahoo.com'):
            url = f'https://{host}/ws/fundamentals-timeseries/v1/finance/timeseries/{encoded}?'+params
            try:
                financials, payload, attempt = observe('financials', '年度财务报表', url,
                    lambda value, original: _parse_financial_timeseries(value, symbol, original))
                result['financials'] = financials
                result['coverage']['financials'] = True
                attempt['data_as_of'] = max(r['period_end'] for r in financials['reports'])
                break
            except Exception as exc:
                annual_errors.append(str(exc)[:160])
        if not result['coverage']['financials']:
            result['errors'].append('年度报表补充未取得：'+(annual_errors[-1] if annual_errors else '来源无有效结果'))
    if result['coverage']['financials']:
        result['errors'] = [error.replace('公司档案／财报未取得：', '公司简介及部分估值接口未取得：')
                            for error in result['errors']]
    url = 'https://query1.finance.yahoo.com/v1/finance/search?'+urllib.parse.urlencode(dict(q=symbol, quotesCount=0, newsCount=15))
    if events_due and yahoo_direct:
        try:
            events, payload, attempt = observe('events', '公开资讯', url,
                lambda value, original: _parse_news(value, symbol))
            result['events'].extend(events)
            attempt['data_as_of'] = max((event['date'] for event in events), default=None)
            attempt['evidence_urls'] = [event['url'] for event in events]
            if not events:
                attempt.update(status='empty', reason='接口有响应，但暂无通过标的关联校验的近期报道')
        except Exception as exc:
            result['errors'].append('公开新闻未取得：'+str(exc)[:160])
    elif events_due and not yahoo_direct:
        attempted.add('events'); _record_module_check(result, 'events')
        result['source_attempts'].append(dict(module='events', label='公开资讯', provider=SOURCE,
            source_url=None, status='not_attempted', via=None, data_as_of=None, fetched_at=None,
            reason='已停用云端Yahoo直连，不请求Yahoo公开新闻接口', detail=''))
    result['events'].sort(key=lambda row: (row['date'], row['id']), reverse=True)
    result['coverage']['events'] = bool(result['events'])
    if events_due and yahoo_direct and not any(event['kind'] == 'news' for event in result['events']):
        result['errors'].append('暂无通过日期、链接及精确标的关联核验的公开报道')
    missing_company=not result.get('company') or result['company'].get('identity_only')
    missing_reports=not _complete_annual(result.get('financials') or {})
    missing_news=not any(event.get('kind')=='news' for event in result.get('events') or [])
    # Explicit test readers remain fully isolated from disk and external APIs.
    # A complete annual Yahoo row cannot supply the explicitly typed A-share
    # interim/cumulative periods needed by the earnings comparison module.
    financial_periods_due = missing_reports or currency == 'CNY' and financials_due
    missing_modules=[module for module,missing in (('company',missing_company),('financials',financial_periods_due),('events',missing_news)) if missing and module not in deferred]
    if currency=='CNY' and (fetch_json is None or alternate_fetcher is not None) and missing_modules:
        try:
            import a_share_research
            supplement=a_share_research.fetch_research(symbol,currency,fetcher=alternate_fetcher,modules=missing_modules)
            for module in missing_modules:attempted.add(module);_record_module_check(result,module)
            apply_supplement(result,supplement)
        except Exception as exc:
            supplement_failure(result,'东方财富A股公开数据',missing_modules,exc)
    # The raw backup is deliberately outside `history`: cash-adjusted returns
    # and dividend ranks must never silently consume an unadjusted series.
    if currency == 'CNY' and (fetch_json is None or market_fetcher is not None):
        import tencent_market
        if tencent_market.supports(symbol, currency):
            try:
                market = tencent_market.fetch_market(symbol, currency, fetcher=market_fetcher,
                                                     include_history=not bool(result['history']))
                if market.get('symbol') != symbol or market.get('currency') != currency:
                    raise ValueError('A股备用行情证券身份或币种不匹配')
                result['quote'] = market.get('quote') or {}
                result['raw_history'] = market.get('raw_history') or []
                result['raw_history_meta'] = market.get('raw_history_meta') or {}
                result['source_attempts'].extend(market.get('source_attempts') or [])
                result['errors'].extend(market.get('errors') or [])
            except Exception as exc:
                supplement_failure(result, '腾讯A股公开行情', ['quote', 'raw_history'], exc)
    if currency == 'CNY' and events_due and (fetch_json is None or cninfo_fetcher is not None):
        import cninfo_research
        if cninfo_research.supports(symbol, currency):
            try:
                supplement = cninfo_research.fetch_research(symbol, currency, fetcher=cninfo_fetcher)
                apply_supplement(result, supplement)
                attempted.add('events'); _record_module_check(result, 'events')
            except Exception as exc:
                supplement_failure(result, '巨潮公告', ['events'], exc)
    # Multi-source cloud fallbacks for HK & US company profiles (Eastmoney F10) and US financials (SEC EDGAR).
    if currency == 'HKD' and missing_company and 'company' not in deferred and (fetch_json is None or profile_fetcher is not None):
        try:
            import free_market_sources
            supplement = free_market_sources.fetch_eastmoney_hk_profile(symbol, fetcher=profile_fetcher)
            apply_supplement(result, supplement)
            attempted.add('company'); _record_module_check(result, 'company')
        except Exception as exc:
            supplement_failure(result, '东方财富港股F10公开资料', ['company'], exc)
    if currency == 'USD' and missing_company and 'company' not in deferred and (fetch_json is None or profile_fetcher is not None):
        try:
            import free_market_sources
            supplement = free_market_sources.fetch_eastmoney_us_profile(symbol, fetcher=profile_fetcher)
            apply_supplement(result, supplement)
            attempted.add('company'); _record_module_check(result, 'company')
        except Exception as exc:
            supplement_failure(result, '东方财富美股F10公开资料', ['company'], exc)
    if currency == 'USD' and missing_reports and 'financials' not in deferred and (fetch_json is None or sec_fetcher is not None):
        try:
            import free_market_sources
            supplement = free_market_sources.fetch_sec_edgar_financials(symbol, fetcher=sec_fetcher)
            apply_supplement(result, supplement)
            attempted.add('financials'); _record_module_check(result, 'financials')
        except Exception as exc:
            supplement_failure(result, 'SEC EDGAR 官方 XBRL 财报', ['financials'], exc)
    return _finish_module_checks(result,attempted)
