"""Identity-checked public quotes and raw A-share daily bars, never total returns.

Endpoint discovery informed by simonlin1212/a-stock-data (reviewed main
f21534946c42be3ad048ac938eecb1bad84cb8ab); independently implemented with stdlib.
"""
from datetime import date, datetime, time as daytime, timedelta, timezone
import json
import math
import re
import ssl
import threading
import time
from zoneinfo import ZoneInfo
from connectors import BadPayload, IdentityMismatch, StaleData
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

TZ = timezone(timedelta(hours=8))
SOURCE = '腾讯财经公开行情（非官方接入）'
QUOTE_BASE = 'https://qt.gtimg.cn/q='
HISTORY_BASE = 'https://web.ifzq.gtimg.cn/appstock/app/fqkline/get'
US_EXCHANGE_SUFFIXES = ('.OQ', '.N', '.AM')
_lock = threading.Lock()
_last_call = 0.0


def _identity(symbol, currency):
    if currency != 'CNY' or not isinstance(symbol, str):
        raise ValueError('腾讯备用源只支持明确人民币沪深A股公司股票')
    s = symbol.strip().upper()
    if s.startswith(('SH.', 'SZ.')):
        s = s[3:]+('.SS' if s.startswith('SH.') else '.SZ')
    if s.endswith('.SH'):
        s = s[:-3]+'.SS'
    if re.fullmatch(r'(?:60[0135]|68[89])\d{3}\.SS', s):
        return s, 'sh'+s[:6]
    if re.fullmatch(r'(?:00[0123]|30[01])\d{3}\.SZ', s):
        return s, 'sz'+s[:6]
    raise ValueError('腾讯备用源的公司股票代码或交易所不匹配')


def supports(symbol, currency='CNY'):
    try:
        _identity(symbol, currency)
        return True
    except ValueError:
        return False


def _now(as_of=None):
    if as_of is None:
        return datetime.now(TZ)
    if isinstance(as_of, str):
        as_of = date.fromisoformat(as_of)
    if isinstance(as_of, datetime):
        if as_of.tzinfo is None:
            raise ValueError('核验时间必须标明时区')
        return as_of.astimezone(TZ)
    if isinstance(as_of, date):
        return datetime.combine(as_of, daytime(23, 59, 59), TZ)
    raise ValueError('核验日期无效')


def _number(value, positive=False):
    if isinstance(value, bool) or value in (None, ''):
        raise ValueError('行情数值缺失')
    n = float(value)
    if not math.isfinite(n) or positive and n <= 0:
        raise ValueError('行情数值无效')
    return n


def _fetch(url):
    if not (url.startswith(QUOTE_BASE) or url.startswith(HISTORY_BASE+'?')):
        raise ValueError('不支持的腾讯公开接口')
    context = ssl.create_default_context()
    try:
        import certifi
        context = ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        pass
    from free_market_sources import retry_with_backoff

    def _once():
        global _last_call
        with _lock:
            delay = .35-(time.monotonic()-_last_call)
            if delay > 0:
                time.sleep(delay)
            try:
                request = Request(url, headers={'User-Agent': 'Mozilla/5.0', 'Referer': 'https://gu.qq.com/'})
                with urlopen(request, timeout=12, context=context) as response:
                    final = urlsplit(response.geturl())
                    if final.scheme != 'https' or final.hostname not in ('qt.gtimg.cn', 'web.ifzq.gtimg.cn'):
                        raise ValueError('腾讯接口返回未知重定向')
                    raw = response.read(2_000_001)
                if len(raw) > 2_000_000:
                    raise ValueError('腾讯行情响应超过读取上限')
                return raw
            finally:
                _last_call = time.monotonic()

    return retry_with_backoff(_once)


def quote_fields(text, ticker, *, minimum):
    """Verify the exchange-qualified envelope and its independent security code."""
    if not isinstance(text, str):
        raise ValueError('腾讯报价响应结构无效')
    match = re.fullmatch(r'\s*v_'+re.escape(ticker)+r'="([^"\r\n]+)";\s*', text)
    if not match:
        raise IdentityMismatch('腾讯报价证券身份不匹配')
    fields = match.group(1).split('~')
    code = ticker[2:]
    allowed = (code,)
    if ticker.startswith('us'):
        allowed += tuple(code + suffix for suffix in US_EXCHANGE_SUFFIXES)
        if len(fields) > 35 and fields[35] not in ('', 'USD'):
            raise IdentityMismatch('腾讯美股报价币种不匹配')
    if len(fields) < max(3, minimum) or fields[2] not in allowed:
        raise IdentityMismatch('腾讯报价字段或证券身份不匹配')
    return fields


def check_quote_time(stamp, now):
    if stamp > now or now - stamp > timedelta(days=10):
        raise StaleData('腾讯报价日期在未来或超过10日')


def parse_quote(text, symbol, currency, ticker, url, now, *, source=SOURCE, minimum=35):
    """One identity, timestamp and price parser for both public adapters."""
    fields = quote_fields(text, ticker, minimum=minimum)
    raw = fields[30].strip()
    zone = ZoneInfo({"USD": "America/New_York", "HKD": "Asia/Hong_Kong", "CNY": "Asia/Shanghai"}[currency])
    try:
        if re.fullmatch(r"\d{14}", raw):
            stamp = datetime.strptime(raw, "%Y%m%d%H%M%S")
        elif re.fullmatch(r"\d{4}([/-])\d{2}\1\d{2} \d{2}:\d{2}:\d{2}", raw):
            stamp = datetime.strptime(raw.replace("/", "-"), "%Y-%m-%d %H:%M:%S")
        else:
            raise ValueError
    except ValueError:
        raise BadPayload("腾讯报价缺少有效来源时间") from None
    stamp = stamp.replace(tzinfo=zone)
    check_quote_time(stamp, now)
    try:
        price = _number(fields[3], True)
    except ValueError:
        raise BadPayload("腾讯报价最新价无效") from None

    def metric(index):
        try:
            return _number(fields[index]) or None
        except (IndexError, ValueError, TypeError):
            return None

    # Field 46 is the English name outside mainland listings.
    return dict(symbol=symbol, currency=currency, price=price, date=stamp.date().isoformat(),
                timestamp=stamp.isoformat(timespec="seconds"), name=fields[1].strip(),
                source=source, source_url=url, price_basis="raw", pe_ttm=metric(39),
                pb=metric(46) if currency == "CNY" else None,
                fetched_at=datetime.now(TZ).isoformat(timespec="seconds"))


def fetch_quote(symbol, currency='CNY', fetcher=None, as_of=None):
    if currency in ('HKD', 'USD'):
        # The raw history and CNInfo eligibility gate deliberately stays A-share only.
        from free_market_sources import fetch_tencent_quote
        return fetch_tencent_quote(symbol, currency, fetcher=fetcher, as_of=as_of)
    symbol, ticker = _identity(symbol, currency)
    url = QUOTE_BASE+ticker
    raw = (fetcher or _fetch)(url)
    text = raw.decode('gb18030') if isinstance(raw, bytes) else raw
    return parse_quote(text, symbol, currency, ticker, url, _now(as_of), minimum=47)


def history_url(symbol, currency='CNY'):
    _, ticker = _identity(symbol, currency)
    return HISTORY_BASE+'?'+urlencode({'param': ticker+',day,,,520,'})


def fetch_history(symbol, currency='CNY', fetcher=None, as_of=None):
    _, ticker = _identity(symbol, currency)
    raw = (fetcher or _fetch)(history_url(symbol, currency))
    payload = raw if isinstance(raw, dict) else json.loads(raw)
    if not isinstance(payload, dict) or payload.get('code') != 0:
        raise ValueError('腾讯日线接口未返回成功状态')
    data = payload.get('data')
    if not isinstance(data, dict) or ticker not in data:
        raise ValueError('腾讯日线证券身份不匹配')
    item = data[ticker]
    if not isinstance(item, dict) or not isinstance(item.get('day'), list):
        raise ValueError('腾讯未返回明确未复权日线，未使用前复权替代')
    quote = (item.get('qt') or {}).get(ticker)
    if quote is not None and (not isinstance(quote, list) or len(quote) < 3 or quote[2] != ticker[2:]):
        raise ValueError('腾讯日线附带证券身份不匹配')
    bars = item['day']
    if not 1 <= len(bars) <= 800:
        raise ValueError('腾讯日线条数无效')
    now = _now(as_of)
    cutoff = now.date() if (now.hour, now.minute) >= (15, 10) else now.date()-timedelta(days=1)
    rows = {}
    for bar in bars:
        if not isinstance(bar, list) or len(bar) < 5 or not isinstance(bar[0], str):
            raise ValueError('腾讯日线记录结构无效')
        day = date.fromisoformat(bar[0])
        if day.isoformat() != bar[0] or day > now.date():
            raise ValueError('腾讯日线日期无效或在未来')
        values = [_number(v, True) for v in bar[1:5]]
        op, close, high, low = values
        if high < max(op, close, low) or low > min(op, close, high):
            raise ValueError('腾讯日线高低价冲突')
        if day > cutoff:
            continue
        row = dict(date=day.isoformat(), raw_close=close, open=op, high=high, low=low)
        if row['date'] in rows:
            raise ValueError('腾讯日线存在重复或冲突日期')
        rows[row['date']] = row
    if not rows:
        raise ValueError('腾讯没有有效已收盘日线')
    return [rows[key] for key in sorted(rows)]


def fetch_market(symbol, currency='CNY', fetcher=None, as_of=None, include_history=True):
    symbol, _ = _identity(symbol, currency)
    result = dict(symbol=symbol, currency=currency, security_type='EQUITY', quote={},
                  raw_history=[], raw_history_meta={}, source_attempts=[], errors=[])
    tasks = [('quote', QUOTE_BASE+_identity(symbol, currency)[1], fetch_quote)]
    if include_history:
        tasks.append(('raw_history', history_url(symbol, currency), fetch_history))
    for module, url, function in tasks:
        attempt = dict(module=module, provider=SOURCE, source_url=url, via='direct', status='failed',
                       fetched_at=None, data_as_of=None)
        result['source_attempts'].append(attempt)
        try:
            value = function(symbol, currency, fetcher=fetcher, as_of=as_of)
            result[module] = value
            stamp = datetime.now(TZ).isoformat(timespec='seconds')
            day = value['date'] if module == 'quote' else value[-1]['date']
            attempt.update(status='available', fetched_at=stamp, data_as_of=day)
            if module == 'raw_history':
                result['raw_history_meta'] = dict(source=SOURCE, source_url=url, as_of=day,
                    start=value[0]['date'], sample_count=len(value), fetched_at=stamp, adjustment='raw')
        except Exception as exc:
            attempt['detail'] = str(exc)[:220]
            result['errors'].append(('腾讯报价' if module == 'quote' else '腾讯未复权日线')+'未取得：'+str(exc)[:180])
    return result
