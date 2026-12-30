"""Identity-checked A-share research supplements from public Eastmoney pages.

This adapter supplies provider-reported company facts, annual statements and
announcement-index leads. It never supplies prices, valuation targets or trades.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from html import unescape
import hashlib
import json
import math
import re
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from connectors import canonical

SOURCE = '东方财富F10公开数据（第三方汇总）'
ANNOUNCEMENT_SOURCE = '东方财富公告索引（原文待核）'
API = 'https://datacenter.eastmoney.com/securities/api/data/v1/get'
ANNOUNCEMENTS = 'https://np-anotice-stock.eastmoney.com/api/security/ann'
TZ = timezone(timedelta(hours=8))
STOCK_TYPES = {'058001001', '058001008'}
FINANCE_PAGE = 'https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/Index'
UNIT_REFERENCE = 'https://emweb.securities.eastmoney.com/PC_HSF10/Content/js/lib/formatData.js'


def _number(value):
    if isinstance(value, bool) or value is None or value == '':
        return None
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _text(value, limit=3000):
    if not isinstance(value, str):
        return None
    value = re.sub(r'\s+', ' ', unescape(re.sub(r'<[^>]*>', '', value))).strip()
    return value[:limit] or None


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}(?: 00:00:00)?', value):
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _identity(symbol, currency):
    if currency != 'CNY' or not isinstance(symbol, str):
        raise ValueError('此研究来源只支持已规范的人民币A股公司代码')
    symbol = canonical(symbol.strip(), currency)
    if not re.fullmatch(r'(?:[569]\d{5}\.SS|[0123]\d{5}\.SZ)', symbol):
        raise ValueError('A股公司代码或交易所不匹配')
    return symbol, symbol[:6], symbol[:6]+('.SH' if symbol.endswith('.SS') else '.SZ')


def _url(value):
    try:
        parts = urlsplit(value)
        return value if isinstance(value, str) and parts.scheme == 'https' and parts.hostname and not parts.username and not parts.password and not any(c.isspace() for c in value) else None
    except (ValueError, TypeError, AttributeError):
        return None


def fetch_json(url):
    parsed = urlsplit(url)
    if (parsed.scheme != 'https' or parsed.username or parsed.password
            or (parsed.hostname, parsed.path) not in {
                ('datacenter.eastmoney.com', '/securities/api/data/v1/get'),
                ('np-anotice-stock.eastmoney.com', '/api/security/ann')}):
        raise ValueError('不支持的A股公开研究地址')
    from free_market_sources import retry_with_backoff
    request = Request(url, headers={'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json',
                                   'Referer': 'https://emweb.securities.eastmoney.com/'})

    def _once():
        with urlopen(request, timeout=15) as response:
            raw = response.read(3_000_001)
        if len(raw) > 3_000_000:
            raise ValueError('A股公开研究响应超过读取上限')
        return json.loads(raw)

    return retry_with_backoff(_once)


def _request(report, secucode):
    return API+'?'+urlencode(dict(reportName=report, columns='ALL', filter=f'(SECUCODE="{secucode}")',
        pageNumber=1, pageSize=20, sortColumns='SECUCODE' if report == 'RPT_F10_ORG_BASICINFO' else 'REPORT_DATE',
        sortTypes=-1, source='HSF10', client='PC'))


def _rows(payload, code, secucode):
    if not isinstance(payload, dict) or payload.get('success') is not True:
        raise ValueError('公开报表接口未返回有效记录')
    rows = (payload.get('result') or {}).get('data')
    if not isinstance(rows, list) or len(rows) > 100:
        raise ValueError('公开报表记录结构无效')
    for row in rows:
        if (not isinstance(row, dict) or row.get('SECURITY_CODE') != code or row.get('SECUCODE') != secucode
                or row.get('SECURITY_TYPE_CODE') not in STOCK_TYPES):
            raise ValueError('报表标的、交易所或公司股票类型不匹配')
    return rows


def _company(rows, url, fetched_at):
    if len(rows) != 1:
        raise ValueError('公司资料没有返回唯一公司')
    row = rows[0]
    if row.get('SECURITY_TYPE') != 'A股' or row.get('CURRENCY') != 'CNY':
        raise ValueError('公司证券类型或币种不匹配')
    name = _text(row.get('SECURITY_NAME_ABBR') or row.get('ORG_NAME'), 200)
    if not name:
        raise ValueError('公司资料缺少名称')
    website = _text(row.get('ORG_WEB'), 400)
    if website and not website.startswith(('http://', 'https://')):
        website = 'https://'+website
    return dict(name=name, legal_name=_text(row.get('ORG_NAME'), 250),
                sector=_text(row.get('BOARD_NAME_1LEVEL'), 120),
                industry=_text(row.get('BOARD_NAME_2LEVEL') or row.get('EM2016'), 200),
                description=_text(row.get('ORG_PROFIE') or row.get('ORG_PROFILE')),
                business=_text(row.get('MAIN_BUSINESS'), 1000), website=_url(website),
                org_type=_text(row.get('ORG_TYPE'), 100), source=SOURCE, source_url=url,
                as_of=None, fetched_at=fetched_at,
                date_note='来源未标明公司档案更新时间；抓取时间不作为公司资料生效日期。', metrics={})


def _annual(rows, at):
    result = []
    for row in rows:
        end, published = _day(row.get('REPORT_DATE')), _day(row.get('NOTICE_DATE'))
        # Q1/Q2/Q3 amounts are cumulative and are never labelled full-year.
        if row.get('REPORT_TYPE') != '年报' or not end or (end.month, end.day) != (12, 31):
            continue
        if not published or published < end or published > at or end > at:
            continue
        if row.get('CURRENCY') != 'CNY':
            raise ValueError('年度报表原币种缺失或不是人民币，不拼接计算')
        result.append(row)
    return result


def _report_period(row, at):
    """Interpret only concordant A-share report labels; never call Q3 a quarter.

    Period starts below are parsed from the provider's explicit calendar-year
    report label, not a new source field or proof of original filing review.
    """
    end, published = _day(row.get('REPORT_DATE')), _day(row.get('NOTICE_DATE'))
    kind = row.get('REPORT_TYPE')
    if not end or not published or published < end or published > at or end > at:
        return None
    if kind == '年报' and (end.month, end.day) == (12, 31):
        result = dict(period_type='annual')
    else:
        types = {'一季报': ((3, 31), 'year_to_date'), '中报': ((6, 30), 'half_year'),
                 '三季报': ((9, 30), 'year_to_date')}
        if kind not in types or (end.month, end.day) != types[kind][0]:
            return None
        if row.get('REPORT_DATE_NAME') != f'{end.year}{kind}':
            return None
        result = dict(period_type=types[kind][1])
    if row.get('CURRENCY') != 'CNY':
        raise ValueError('报表原币种缺失或不是人民币，不拼接计算')
    if row.get('REPORT_DATE_NAME') == f'{end.year}{kind}':
        result.update(period_start=f'{end.year}-01-01',
            period_basis='provider_calendar_year_report_label', report_label=f'{end.year}{kind}',
            period_note='起点按来源明确的A股历年累计报告标签解析；三季报为1—9月累计，未拆成单季。原始披露仍待核验。')
    return result


def _statement(rows, at, url, reports, kind):
    mapping = {'TOTAL_OPERATE_INCOME': 'revenue', 'NETPROFIT': 'net_income',
               'PARENT_NETPROFIT': 'parent_net_income'} if kind == 'income' else {
                   'NETCASH_OPERATE': 'operating_cash_flow', 'CONSTRUCT_LONG_ASSET': 'capital_expenditure',
                   'NETPROFIT': 'net_income'}
    count = 0
    for row in rows:
        period = _report_period(row, at)
        if period is None:
            continue
        end, published = row['REPORT_DATE'][:10], row['NOTICE_DATE'][:10]
        report = reports.setdefault(end, dict(period_end=end, **period, currency='CNY',
            unit='currency_units', source=SOURCE, source_url=url, scope='provider_reported',
            net_income_definition='provider_NETPROFIT', capital_expenditure_convention='outflow_positive',
            field_evidence={}, published_at=published))
        report['published_at'] = max(report['published_at'], published)
        for remote, field in mapping.items():
            value = _number(row.get(remote))
            if value is None:
                continue
            if field == 'capital_expenditure' and value < 0:
                raise ValueError('购建长期资产支付现金字段为负，支出方向需重新核验')
            if field in report:
                if not math.isclose(report[field], value, rel_tol=1e-12, abs_tol=1e-6):
                    raise ValueError('同年度、同币种及指标出现冲突，暂停拼接报表')
                # A cash-flow statement can repeat net profit. Validate that
                # repetition without overwriting the original income source.
                continue
            report[field] = value
            report['field_evidence'][field] = dict(value=value, period_end=end, **period,
                published_at=published, currency='CNY', unit='currency_units', scope='provider_reported',
                net_income_definition='provider_NETPROFIT' if field == 'net_income' else None,
                source=SOURCE, source_url=url, provider_field=remote,
                capital_expenditure_convention='outflow_positive' if field == 'capital_expenditure' else None,
                unit_reference_url=UNIT_REFERENCE,
                definition='购建固定资产、无形资产和其他长期资产支付的现金' if field == 'capital_expenditure' else remote)
            count += 1
    return count


def _announcements(payload, symbol, code, at):
    if not isinstance(payload, dict) or payload.get('success') != 1:
        raise ValueError('公告索引接口未返回有效结果')
    rows = (payload.get('data') or {}).get('list')
    if not isinstance(rows, list) or len(rows) > 100:
        raise ValueError('公告索引结构无效')
    events, seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        codes = row.get('codes')
        if not isinstance(codes, list) or not any(isinstance(c, dict) and c.get('stock_code') == code for c in codes):
            continue
        day = _day(row.get('notice_date'))
        article = row.get('art_code')
        title = _text(row.get('title_ch') or row.get('title'), 500)
        if (not day or not 0 <= (at-day).days <= 90 or not title or not isinstance(article, str)
                or not re.fullmatch(r'AN\d{14,24}', article) or article in seen):
            continue
        seen.add(article)
        url = f'https://data.eastmoney.com/notices/detail/{code}/{article}.html'
        ident = hashlib.sha256((symbol+'|'+url+'|'+day.isoformat()).encode()).hexdigest()[:24]
        events.append(dict(id=ident, title=title, date=day.isoformat(), url=url, symbol=symbol,
            source=ANNOUNCEMENT_SOURCE, kind='announcement_index', original_verified=False,
            date_basis='notice_date', note='日期按公告登记日；公告原文及事实仍需逐项核验。'))
    return sorted(events, key=lambda e: (e['date'], e['id']), reverse=True)


def _error(exc):
    if isinstance(exc, HTTPError):
        return f'公开接口访问受限（HTTP {exc.code}）' if exc.code in (401, 403, 429) else f'公开接口暂不可用（HTTP {exc.code}）'
    if isinstance(exc, ValueError):
        return str(exc)[:180]
    return '公开接口连接失败或超时，保留资料缺口'


def fetch_research(symbol, currency, fetcher=None, *, as_of=None, modules=('company','financials','events'), previous=None, scheduled=False):
    symbol, code, secucode = _identity(symbol, currency)
    if isinstance(modules,str):modules=(modules,)
    if not isinstance(modules,(tuple,list)) or any(not isinstance(module,str) or module not in ('company','financials','events') for module in modules):
        raise ValueError('A股研究模块无效')
    modules=tuple(dict.fromkeys(modules))
    at = as_of.date() if isinstance(as_of, datetime) else as_of if isinstance(as_of, date) else _day(as_of) if as_of is not None else datetime.now(TZ).date()
    if at is None or at > datetime.now(TZ).date():
        raise ValueError('研究截止日期无效或在未来')
    fetcher = fetcher or fetch_json
    fetched_at = datetime.now(TZ).isoformat(timespec='seconds')
    result = dict(symbol=symbol, currency='CNY', company={}, financials=dict(reports=[], currency='CNY'),
        events=[], history=[], security_type=None, source=SOURCE, fetched_at=fetched_at,
        coverage=dict(company=False, financials=False, events=False, history=False),
        errors=[], source_attempts=[], limitations=['东方财富为第三方汇总来源，原始公司披露及完整会计范围仍需独立核对。'])

    from stock_research_data import _reuse_scheduled_modules, _record_module_check, _finish_module_checks
    deferred=_reuse_scheduled_modules(result,previous,scheduled,modules)
    active=set(modules)-deferred
    attempted=set()

    def request(module, url, parse, dataset=None):
        attempted.add(module);_record_module_check(result,module)
        attempt = dict(module=module, dataset=dataset, source=SOURCE if module != 'events' else ANNOUNCEMENT_SOURCE,
                       source_url=url, status='failed', fetched_at=fetched_at)
        try:
            value = parse(fetcher(url))
            attempt['status'] = 'available' if value else 'unavailable'
            if isinstance(value, list):
                attempt['records'] = len(value)
                if not value:
                    attempt['error'] = '接口可访问，但未返回匹配记录'
            return value
        except Exception as exc:
            attempt['error'] = _error(exc)
            result['errors'].append(('公司资料' if module == 'company' else '公告索引' if module == 'events' else '年度财报')+'未取得：'+attempt['error'])
            return None
        finally:
            result['source_attempts'].append(attempt)

    company=None
    if active & {'company','financials'}:
        profile_url = _request('RPT_F10_ORG_BASICINFO', secucode)
        company = request('company' if 'company' in active else 'financials', profile_url,
            lambda p: _company(_rows(p, code, secucode), profile_url, fetched_at),
            None if 'company' in active else 'classification_dependency')
        if company and 'company' in active:
            result['company'] = company
            result['security_type'] = 'EQUITY'
            result['coverage']['company'] = True
    if 'financials' in active:
        income_url = _request('RPT_F10_FINANCE_GINCOME', secucode)
        income = request('financials', income_url, lambda p: _rows(p, code, secucode), 'income')
        reports = {}
        if income is not None:
            try:
                count = _statement(income, at, income_url, reports, 'income')
                if reports:
                    latest_income = reports[max(reports)]
                    result['source_attempts'][-1].update(date=latest_income['period_end'], published_at=latest_income['published_at'])
                    if not all(_number(latest_income.get(key)) is not None for key in ('revenue', 'net_income')):
                        result['source_attempts'][-1].update(status='partial', error='最新年度营业收入或报表净利润缺失，不以归母净利润替代')
                if not count:
                    result['source_attempts'][-1].update(status='partial', error='接口已返回资料，但没有可使用的已公告年度金额')
            except ValueError as exc:
                reports = {};result['errors'].append('年度利润表口径待核验：'+str(exc));result['source_attempts'][-1].update(status='failed', error=str(exc))
        org_type = (company or {}).get('org_type') or next((_text(r.get('ORG_TYPE')) for r in income or [] if _text(r.get('ORG_TYPE'))), None)
        cash_name = 'RPT_F10_FINANCE_BCASHFLOW' if org_type == '银行' else 'RPT_F10_FINANCE_GCASHFLOW' if org_type == '通用' else None
        if cash_name:
            cash_url = _request(cash_name, secucode)
            cash = request('financials', cash_url, lambda p: _rows(p, code, secucode), 'cashflow')
            if cash is not None:
                # A partial failed statement must not leave half-merged numbers.
                prior = json.loads(json.dumps(reports, allow_nan=False))
                try:
                    count = _statement(cash, at, cash_url, reports, 'cashflow')
                    dated_cash = [row for row in cash if _report_period(row, at) is not None]
                    periods = [row['REPORT_DATE'][:10] for row in dated_cash]
                    if periods:
                        latest_cash = reports[max(periods)]
                        cash_notice = max(row['NOTICE_DATE'][:10] for row in dated_cash
                                          if row['REPORT_DATE'][:10] == max(periods))
                        result['source_attempts'][-1].update(date=latest_cash['period_end'], published_at=cash_notice)
                        if not all(_number(latest_cash.get(key)) is not None for key in ('operating_cash_flow', 'capital_expenditure')):
                            result['source_attempts'][-1].update(status='partial', error='最新年度经营现金流或资本支出缺失，不估算补齐')
                    if not count:
                        result['source_attempts'][-1].update(status='partial', error='接口已返回资料，但没有可使用的已公告年度金额')
                except ValueError as exc:
                    reports = prior;result['errors'].append('年度现金流口径待核验：'+str(exc));result['source_attempts'][-1].update(status='failed', error=str(exc))
        else:
            result['source_attempts'].append(dict(module='financials', dataset='cashflow', source=SOURCE,
                source_url=None, status='not_supported', error='该公司类型的现金流接口尚未独立验通，不套用通用企业接口'))
        values = sorted((r for r in reports.values() if any(_number(r.get(key)) is not None for key in (
            'revenue', 'net_income', 'parent_net_income', 'operating_cash_flow', 'capital_expenditure'))),
            key=lambda r: r['period_end'], reverse=True)[:20]
        for report in values:
            report['complete'] = all(_number(report.get(field)) is not None for field in ('revenue', 'net_income', 'operating_cash_flow', 'capital_expenditure'))
        if values:
            result['financials'] = dict(reports=values, latest=values[0], currency='CNY', source=SOURCE,
                source_url=income_url, note='按来源报告类型保留年报、中报及累计季报；逐字段保留原币金额、公告日与资本支出定义。累计期间起点由明确年标识解析，未将三季报拆为单季；原始披露仍待核验。')
            result['coverage']['financials'] = True
            result['security_type'] = 'EQUITY'
            if not all(row['complete'] for row in values):
                result['errors'].append('部分年度报表字段缺失，不估算补齐或替换为归母净利润')
        elif income is not None:
            result['errors'].append('暂无同时标明年报、报告期、公告日及人民币的年度金额')
    if 'events' in active:
        announcement_url = ANNOUNCEMENTS+'?'+urlencode(dict(sr=-1, page_size=10, page_index=1, ann_type='A', stock_list=code))
        events = request('events', announcement_url, lambda p: _announcements(p, symbol, code, at))
        if events is not None:
            result['events'] = events
            result['coverage']['events'] = bool(events)
            result['source_attempts'][-1].update(status='partial', date=max((e['date'] for e in events), default=None),
                error='公告索引已取得，原文及事实尚未逐项核验' if events else '近90日未取得精确关联的公告索引')
            result['source_attempts'][-1]['evidence_urls'] = [event['url'] for event in events]
    for attempt in result['source_attempts']:
        attempt.setdefault('provider', attempt.get('source') or SOURCE)
        attempt.setdefault('via', 'direct')
        attempt.setdefault('data_as_of', attempt.get('date'))
        attempt.setdefault('attempted', bool(attempt.get('source_url')))
    return _finish_module_checks(result,attempted)
