"""CNINFO announcement metadata and original links, with no content inference.

Routes discovered via a-stock-data at f21534946c42be3ad048ac938eecb1bad84cb8ab;
independent implementation. No guessed organization identifiers or ledger writes.
"""
from datetime import date, datetime, time as daytime, timedelta, timezone
from html import unescape
import hashlib
import json
import math
import re
import ssl
import threading
import time
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

import tencent_market

TZ = timezone(timedelta(hours=8))
SOURCE = '巨潮资讯公告元数据（原文内容待核验）'
MAPPING_URL = 'https://www.cninfo.com.cn/new/data/szse_stock.json'
QUERY_URL = 'https://www.cninfo.com.cn/new/hisAnnouncement/query'
PAGE_SIZE = 30
MAX_PAGES = 3
_lock = threading.Lock()
_last_request = 0.0
_map_lock = threading.Lock()
_mapping_cache = None


def supports(symbol, currency='CNY'):
    return tencent_market.supports(symbol, currency)


def _fetch(url, data=None, headers=None):
    if url not in (MAPPING_URL, QUERY_URL):
        raise ValueError('不支持的巨潮公开接口')
    context = ssl.create_default_context()
    try:
        import certifi
        context = ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        pass
    body = urlencode(data).encode() if data is not None else None
    request = Request(url, data=body, headers={'User-Agent': 'Mozilla/5.0',
        'Referer': 'https://www.cninfo.com.cn/new/disclosure',
        'Content-Type': 'application/x-www-form-urlencoded', **(headers or {})})
    from free_market_sources import retry_with_backoff

    def _once():
        global _last_request
        with _lock:
            delay = .6-(time.monotonic()-_last_request)
            if delay > 0:
                time.sleep(delay)
            try:
                with urlopen(request, timeout=15, context=context) as response:
                    final = urlsplit(response.geturl())
                    if final.scheme != 'https' or final.netloc != 'www.cninfo.com.cn' or final.path != urlsplit(url).path:
                        raise ValueError('巨潮接口返回未知重定向')
                    raw = response.read(5_000_001)
                if len(raw) > 5_000_000:
                    raise ValueError('巨潮响应超过读取上限')
                return json.loads(raw)
            finally:
                _last_request = time.monotonic()

    return retry_with_backoff(_once)


def _json(value):
    value = json.loads(value) if isinstance(value, (str, bytes)) else value
    if not isinstance(value, dict):
        raise ValueError('巨潮响应结构无效')
    return value


def _orgid(code, reader):
    global _mapping_cache
    with _map_lock:
        if reader is _fetch and _mapping_cache and time.monotonic()-_mapping_cache[0] < 21600:
            mapping = _mapping_cache[1]
        else:
            payload = _json(reader(MAPPING_URL))
            rows = payload.get('stockList')
            if not isinstance(rows, list) or not 1 <= len(rows) <= 20000:
                raise ValueError('巨潮证券映射表缺失或结构改变')
            mapping = {}
            for row in rows:
                if not isinstance(row, dict):
                    raise ValueError('巨潮证券映射记录无效')
                stock, org = row.get('code'), row.get('orgId')
                if not isinstance(stock, str) or not re.fullmatch(r'\d{6}', stock):
                    continue
                if not isinstance(org, str) or not re.fullmatch(r'[A-Za-z0-9_-]{3,64}', org):
                    continue
                if stock in mapping and mapping[stock] != org:
                    raise ValueError('巨潮证券机构标识存在冲突')
                mapping[stock] = org
            if reader is _fetch:
                _mapping_cache = (time.monotonic(), mapping)
        if code not in mapping:
            raise ValueError('巨潮未提供该证券真实orgId，未猜测补齐')
        return mapping[code]


def _pdf(value):
    if not isinstance(value, str) or not value or any(ord(c) <= 32 for c in value):
        return None
    if value.startswith('finalpage/'):
        value = 'https://static.cninfo.com.cn/'+value
    elif value.startswith('/finalpage/'):
        value = 'https://static.cninfo.com.cn'+value
    try:
        url = urlsplit(value)
        if (url.scheme != 'https' or url.netloc != 'static.cninfo.com.cn' or url.query or url.fragment
                or not re.fullmatch(r'/finalpage/\d{4}-\d{2}-\d{2}/[A-Za-z0-9_.-]+\.[Pp][Dd][Ff]', url.path)):
            return None
        return value
    except ValueError:
        return None


def _event(row, symbol, code, org, now):
    if not isinstance(row, dict) or row.get('secCode') != code or row.get('orgId') != org:
        raise ValueError('巨潮公告证券或机构身份不匹配')
    ident = row.get('announcementId')
    ident = str(ident) if isinstance(ident, (str, int)) and not isinstance(ident, bool) else ''
    if not re.fullmatch(r'\d{1,30}', ident):
        raise ValueError('巨潮公告ID无效')
    timestamp = row.get('announcementTime')
    if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)) or not math.isfinite(timestamp):
        raise ValueError('巨潮公告缺少有效发布时间')
    try:
        stamp = datetime.fromtimestamp(timestamp/1000, TZ)
    except (ValueError, OverflowError, OSError):
        raise ValueError('巨潮公告时间无效') from None
    if stamp.date() > now.date() or stamp > now+timedelta(minutes=1):
        raise ValueError('巨潮公告发布时间在未来')
    day = stamp.date().isoformat()
    if stamp.date() < now.date()-timedelta(days=90):
        return None
    title = row.get('announcementTitle')
    if not isinstance(title, str) or len(title) > 5000:
        raise ValueError('巨潮公告标题无效')
    title = re.sub(r'\s+', ' ', re.sub(r'<[^>]*>', '', unescape(title))).strip()
    if not title:
        raise ValueError('巨潮公告标题缺失')
    url = 'https://www.cninfo.com.cn/new/disclosure/detail?'+urlencode(dict(
        stockCode=code, announcementId=ident, orgId=org, announcementTime=day))
    document = _pdf(row.get('adjunctUrl'))
    return dict(id=hashlib.sha256((symbol+'|cninfo|'+ident).encode()).hexdigest()[:24],
        announcement_id=ident, symbol=symbol, currency='CNY', sec_code=code, org_id=org,
        title=title, date=day, published_at=stamp.isoformat(timespec='seconds'),
        kind='announcement', source=SOURCE, source_url=url, url=url,
        document_url=document, original_link_available=bool(document), original_verified=False,
        note='仅取得公告标题与原文入口，公告内容、分红金额及实施状态仍待原文核验。',
        fetched_at=datetime.now(TZ).isoformat(timespec='seconds'))


def fetch_research(symbol, currency='CNY', fetcher=None, as_of=None):
    symbol, _ = tencent_market._identity(symbol, currency)
    now = tencent_market._now(as_of)
    code = symbol[:6]
    reader = fetcher or _fetch
    result = dict(symbol=symbol, currency=currency, security_type='EQUITY', events=[],
        source_attempts=[], errors=[], coverage={'events': False})
    attempt = dict(module='events', provider=SOURCE, source_url=QUERY_URL, status='failed',
                   via='direct', data_as_of=None, fetched_at=None, evidence_urls=[])
    result['source_attempts'].append(attempt)
    try:
        org = _orgid(code, reader)
        events = {}
        complete = False
        received = 0
        for page in range(1, MAX_PAGES+1):
            payload = dict(stock=code+','+org, tabName='fulltext', pageSize=str(PAGE_SIZE),
                pageNum=str(page), column='', category='', plate='', searchkey='', secid='',
                seDate=(now.date()-timedelta(days=90)).isoformat()+'~'+now.date().isoformat(),
                sortName='time', sortType='desc', isHLtitle='true')
            response = _json(reader(QUERY_URL, data=payload))
            rows = response.get('announcements')
            total = response.get('totalAnnouncement', response.get('totalRecordNum'))
            if total is not None and (isinstance(total, bool) or not isinstance(total, int) or total < 0):
                raise ValueError('巨潮公告总条数无效')
            if rows is None and total == 0:
                rows = []
            if not isinstance(rows, list) or len(rows) > PAGE_SIZE:
                raise ValueError('巨潮公告列表结构无效')
            if not rows and total not in (None, 0):
                raise ValueError('巨潮声明有公告但返回空页')
            staged = {}
            for row in rows:
                event = _event(row, symbol, code, org, now)
                if event:
                    old = events.get(event['id']) or staged.get(event['id'])
                    if old and any(old.get(k) != event.get(k) for k in ('title', 'date', 'document_url')):
                        raise ValueError('巨潮相同公告ID的内容冲突')
                    staged[event['id']] = event
            events.update(staged)
            result['events'] = sorted(events.values(), key=lambda e: (e['date'], e['id']), reverse=True)
            received += len(rows)
            more = response.get('hasMore')
            pages = response.get('totalpages')
            if more is not None and not isinstance(more, bool):
                raise ValueError('巨潮公告分页标记无效')
            if more is False or more is None and ((isinstance(pages, int) and pages <= page)
                    or total is not None and total <= page*PAGE_SIZE or total is None and len(rows) < PAGE_SIZE):
                if total is not None and received != total:
                    raise ValueError('巨潮公告总条数与已返回记录不一致，覆盖不完整')
                complete = True
                break
            if not rows:
                raise ValueError('巨潮分页未结束却返回空记录')
        attempt.update(status='partial' if result['events'] else 'empty',
            fetched_at=datetime.now(TZ).isoformat(timespec='seconds'),
            data_as_of=max((e['date'] for e in result['events']), default=None),
            complete=complete, pages=page, records=len(result['events']),
            reason='公告元数据已取得；原文内容尚未核验。'+('' if complete else '已达到分页上限，列表可能不完整。'),
            evidence_urls=[u for e in result['events'] for u in (e['url'], e['document_url']) if u])
        if not complete:
            result['errors'].append('巨潮公告达到分页上限，不能视为完整公告覆盖')
    except Exception as exc:
        attempt.update(detail=str(exc)[:250], status='partial' if result['events'] else 'failed', complete=False)
        result['errors'].append('巨潮公告未完整取得：'+str(exc)[:200])
    result['coverage']['events'] = bool(result['events'])
    return result
