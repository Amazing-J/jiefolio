"""User-scoped company/news supplements from an already authorised OpenD.

Only quote-context company/profile and news-search RPCs are used.  No account,
position, trade, subscription, connector-setting or public-cache writes occur.
"""
from collections import deque
from datetime import date, datetime, timedelta
from html import unescape
import hashlib
import re
import threading
import time
from urllib.parse import urlsplit

from connectors import canonical, futu_code, market_currency, TZ

PROVIDER = '富途OpenD · 当前账号权限'
_MODULES = {'company': '公司资料', 'events': '资讯与事件'}
_LIMITS = {'company': 30, 'events': 10}
_CALLS = {key: deque() for key in _MODULES}
_RATE_LOCK = threading.Lock()


def _now():
    return datetime.now(TZ).isoformat(timespec='seconds')


def _today():
    return datetime.now(TZ).date()


def _text(value, limit=4000):
    if not isinstance(value, str):
        return None
    value = re.sub(r'\s+', ' ', unescape(re.sub(r'<[^>]*>', '', value))).strip()
    return value[:limit] or None


def _url(value):
    try:
        if not isinstance(value, str) or len(value) > 3000 or any(ord(c) <= 32 for c in value):
            return None
        p = urlsplit(value)
        return value if p.scheme == 'https' and p.hostname and not p.username and not p.password else None
    except (TypeError, ValueError):
        return None


def _identity(symbol, currency):
    if currency not in ('CNY', 'HKD', 'USD') or not isinstance(symbol, str):
        raise ValueError('研究代码或币种无效')
    value = canonical(symbol, currency)
    if not re.fullmatch(r'[A-Z0-9][A-Z0-9.\-]{0,24}', value) or market_currency(value) != currency:
        raise ValueError('研究代码与市场币种不符')
    code = futu_code(value)
    if currency == 'CNY' and not re.fullmatch(r'(?:SH|SZ)\.\d{6}', code):
        raise ValueError('A股研究代码无效')
    if currency == 'HKD' and not re.fullmatch(r'HK\.\d{5}', code):
        raise ValueError('港股研究代码无效')
    return value, code


def _security_url(code):
    market, native = code.split('.', 1)
    return 'https://www.futunn.com/stock/'+native+'-'+market


def _reserve(module):
    """Protect this process's RPC allowance; never sleep or retry automatically."""
    at = time.monotonic()
    with _RATE_LOCK:
        calls = _CALLS[module]
        while calls and at-calls[0] >= 30:
            calls.popleft()
        if len(calls) >= _LIMITS[module]:
            return False
        calls.append(at)
    return True


def _rows(response):
    if not isinstance(response, (tuple, list)) or len(response) != 2:
        raise ValueError('OpenD返回结构无效')
    ret, payload = response
    if isinstance(ret, bool) or ret != 0:
        raise ValueError(_text(payload, 220) or 'OpenD接口未成功返回')
    if hasattr(payload, 'to_dict'):
        payload = payload.to_dict('records')
    if not isinstance(payload, list) or len(payload) > 200 or any(not isinstance(row, dict) for row in payload):
        raise ValueError('OpenD返回记录结构无效')
    return payload


def _company(rows, symbol, currency, code, fetched):
    fields = {}
    for row in rows:
        key, value = _text(row.get('name'), 100), _text(row.get('value'), 12000)
        if not key or value is None:
            continue
        if key in fields and fields[key] != value:
            raise ValueError('公司资料存在同字段冲突')
        fields[key] = value
    names = {'CNY': ('A股证券代码', 'A股代码', '公司代码', '股票代码', '证券代码'),
             'HKD': ('H股证券代码', '港股代码', '公司代码', '股份代号', '股票代码', '证券代码'),
             'USD': ('公司代码', '股票代码', '证券代码', 'Ticker', 'Symbol')}[currency]
    claimed = [fields[key] for key in names if key in fields]
    if not claimed:
        raise ValueError('公司资料缺少可核验的证券代码')
    for value in claimed:
        candidate = value.strip().upper()
        if currency == 'HKD' and re.fullmatch(r'\d{1,5}', candidate):
            candidate = candidate.zfill(4)+'.HK'
        elif currency == 'CNY' and re.fullmatch(r'\d{6}', candidate):
            candidate += '.SS' if code.startswith('SH.') else '.SZ'
        elif currency == 'USD' and candidate.endswith('.US'):
            candidate = candidate[:-3]
        if canonical(candidate, currency) != symbol:
            raise ValueError('公司资料证券身份与请求不符')
    name = fields.get('公司名称') or fields.get('Company Name')
    description = fields.get('公司简介') or fields.get('公司业务') or fields.get('Company Profile')
    if not name or not description:
        raise ValueError('公司名称或业务介绍尚未取得')
    return dict(name=name, description=description, sector=fields.get('行业') or fields.get('Sector'),
                industry=fields.get('所属行业') or fields.get('Industry'), country=fields.get('国家'),
                website=_url(fields.get('网址') or fields.get('Website')), metrics={},
                as_of=None, fetched_at=fetched, source=PROVIDER, source_url=_security_url(code),
                symbol=symbol, currency=currency,
                note='公司资料由当前账号OpenD get_company_profile取得；来源未提供资料更新时间，采集时间不代替资料日期。')


def _related(value, symbol, currency):
    if not isinstance(value, list):
        return False
    for row in value:
        original = row.get('code') or row.get('symbol') if isinstance(row, dict) else row
        if not isinstance(original, str):
            continue
        code = original.strip().upper()
        # Related security strings must declare their market; a keyword or
        # same-name company is not enough to bind an article to this listing.
        if code.endswith('.US'):
            code = 'US.'+code[:-3]
        elif code.endswith('.SH'):
            code = code[:-3]+'.SS'
        explicit = bool(re.fullmatch(r'(?:US\.[A-Z0-9.\-]+|HK\.\d{1,5}|(?:SH|SZ)\.\d{6}|\d{1,5}\.HK|\d{6}\.(?:SS|SZ))', code))
        if not explicit:
            continue
        try:
            converted = canonical(code, currency)
            if converted == symbol and market_currency(converted) == currency:
                return True
        except (ValueError, TypeError):
            continue
    return False


def _published(value):
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r'(\d{4})[/-](\d{1,2})[/-](\d{1,2})(?:[ T](\d{2}):(\d{2})(?::(\d{2}))?)?', value.strip())
    if not match:
        return None
    try:
        parts = match.groups()
        day = date(*(int(part) for part in parts[:3]))
        if parts[3] is not None:
            datetime(day.year, day.month, day.day, int(parts[3]), int(parts[4]), int(parts[5] or 0))
    except ValueError:
        return None
    return day if _today()-timedelta(days=30) <= day <= _today() else None


def _news(rows, symbol, currency):
    result, seen = [], set()
    for row in rows:
        if not _related(row.get('related_securities'), symbol, currency):
            continue
        title, publisher, url = _text(row.get('title'), 400), _text(row.get('source'), 160), _url(row.get('url'))
        published = _published(row.get('publish_time'))
        if not title or not publisher or not url or not published or row.get('news_sub_type') != 'NEWS':
            continue
        ident = hashlib.sha256((symbol+'|'+url+'|'+published.isoformat()).encode()).hexdigest()[:24]
        if ident in seen:
            continue
        seen.add(ident)
        result.append(dict(id=ident, title=title, date=published.isoformat(), source=publisher, url=url,
                           kind='news', symbol=symbol, currency=currency, discovery_source=PROVIDER,
                           published_precision='day'))
    return sorted(result, key=lambda item: (item['date'], item['id']), reverse=True)[:10]


def _diagnostic(value):
    text = str(value)
    text = re.sub(r'https?://\S+', '[来源地址]', text)
    text = re.sub(r'(?i)(password|token|secret|authorization|api[_ -]?key)\s*[:=]\s*\S+', r'\1=[已隐藏]', text)
    return re.sub(r'[\r\n]+', ' ', text)[:220]


def fetch_research(store, symbol, currency, *, modules=('company', 'events'), context_factory=None):
    symbol, code = _identity(symbol, currency)
    if isinstance(modules, str):
        modules = (modules,)
    if not isinstance(modules, (tuple, list)) or any(not isinstance(key, str) or key not in _MODULES for key in modules):
        raise ValueError('富途研究模块无效')
    modules = tuple(dict.fromkeys(modules))
    result = dict(symbol=symbol, currency=currency, company={}, events=[], source_attempts=[],
                  coverage={'company': False, 'events': False}, errors=[])
    if not modules:
        return result
    with store.db() as db:
        settings = store.get_settings(db)
    allowed = settings.get('stock_source') == 'futu' and getattr(store, 'allow_local_broker', True) is True

    def attempt(module, status, reason, *, fetched=None, day=None, detail=None):
        result['source_attempts'].append(dict(module=module, label=_MODULES[module], provider=PROVIDER,
            source=PROVIDER, source_url=_security_url(code), status=status, via='native_opend',
            data_as_of=day, fetched_at=fetched, reason=reason, detail=detail))

    if not allowed:
        for module in modules:
            attempt(module, 'not_attempted', '当前用户未选择富途来源或没有本机OpenD访问许可。')
        return result
    admitted = []
    for module in modules:
        if _reserve(module):
            admitted.append(module)
        else:
            attempt(module, 'not_attempted', '本轮达到OpenD接口频率限制，保留缺口并等待后续检查。')
    if not admitted:
        return result
    ctx = None
    try:
        ctx = context_factory() if context_factory is not None else store.integrations.futu_context()
        for module in admitted:
            fetched = None
            try:
                if module == 'company':
                    rows = _rows(ctx.get_company_profile(code));fetched = _now()
                    if not rows:
                        attempt(module, 'missing', '来源未返回公司资料，保留已有档案。', fetched=fetched)
                        continue
                    result['company'] = _company(rows, symbol, currency, code, fetched)
                    result['coverage']['company'] = True
                    attempt(module, 'available', '已取得公司名称与业务介绍；资料更新时间由来源保持待核。', fetched=fetched)
                else:
                    rows = _rows(ctx.get_search_news(code, max_count=10, news_sub_type='NEWS'));fetched = _now()
                    result['events'] = _news(rows, symbol, currency)
                    result['coverage']['events'] = bool(result['events'])
                    kept = len(result['events'])
                    reason = '已取得精确关联本证券的近期报道，报道内容仍需原文复核。' if kept else '搜索结果没有同时通过标的关联、发布时间与来源链接校验的近期报道。'
                    attempt(module, 'available' if kept == len(rows) and kept else 'partial' if rows else 'missing', reason,
                            fetched=fetched, day=max((row['date'] for row in result['events']), default=None),
                            detail=f'搜索返回{len(rows)}条，精确证券关联及日期链接通过{kept}条；搜索词或标题不替代关联证券字段。')
                    result['source_attempts'][-1]['evidence_urls']=[row['url'] for row in result['events']]
            except Exception as exc:
                detail = _diagnostic(exc)
                blocked = bool(re.search(r'权限|permission|无权|not authorized|未登录|login', detail, re.I))
                attempt(module, 'blocked' if blocked else 'error', '当前账号没有该资料访问权限。' if blocked else 'OpenD研究接口未完成，保留已有资料。', fetched=fetched, detail=detail)
                result['errors'].append(_MODULES[module]+'补充失败：'+detail)
    except Exception as exc:
        detail = _diagnostic(exc)
        for module in admitted:
            attempt(module, 'error', '当前用户OpenD研究连接不可用，保留已有资料。', detail=detail)
        result['errors'].append('OpenD研究连接不可用：'+detail)
    finally:
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                result['errors'].append('OpenD研究连接关闭异常；已取得资料仍保留。')
    return result
