"""Dated public Yahoo originals shared between a collector and the cloud app.

Only the two request shapes emitted by dividend_stock_data are accepted. This
module has no account/ledger access and never reads paths supplied by a URL.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import urllib.parse

import dividend_stock_data as data
import stock_research_data as research
from connectors import canonical, market_currency

from storage import cache_path as public_cache_path
DEFAULT_ROOT = None
VERSION = 1
MAX_AGE = timedelta(hours=48)
ANNUAL_MAX_AGE = timedelta(days=14)
QUEUE_MAX_AGE = timedelta(days=7)
MAX_PAYLOAD_BYTES = 5_000_000
MAX_ENVELOPE_BYTES = 5_100_000
_CHART = '/v8/finance/chart/'
_ANNUAL = '/ws/fundamentals-timeseries/v1/finance/timeseries/'
_TYPES = ','.join(data.ANNUAL_TYPES)
_HOSTS = ('query1.finance.yahoo.com', 'query2.finance.yahoo.com')


class PublicCacheError(ValueError):
    pass


def _now():
    return datetime.now(timezone.utc)


def _time(value):
    try:
        value = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError('采集时间必须包含时区')
        return value.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        raise PublicCacheError('公共数据采集时间无效或未标明时区') from None


def _request(url):
    if not isinstance(url, str) or len(url) > 3000 or any(ord(ch) <= 32 for ch in url) or '#' in url:
        raise PublicCacheError('不支持的公共红利数据地址')
    try:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != 'https' or parsed.netloc not in _HOSTS:
            raise ValueError('固定HTTPS来源不匹配')
        prefix = _CHART if parsed.path.startswith(_CHART) else _ANNUAL if parsed.path.startswith(_ANNUAL) else None
        if prefix is None:
            raise ValueError('接口不在允许范围')
        symbol = parsed.path[len(prefix):]
        if not re.fullmatch(r'[A-Z0-9][A-Z0-9.\-]{0,24}', symbol):
            raise ValueError('证券代码无效')
        currency = market_currency(symbol)
        if canonical(symbol, currency) != symbol:
            raise ValueError('证券代码未规范化')
        pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True, max_num_fields=6)
        params = dict(pairs)
        expected = {'period1', 'period2', 'interval', 'events'} if prefix == _CHART else {'period1', 'period2', 'symbol', 'type'}
        if len(pairs) != len(params) or set(params) != expected:
            raise ValueError('接口参数重复、缺失或超出允许范围')
        if any(not re.fullmatch(r'[1-9][0-9]{0,11}', params[key]) for key in ('period1', 'period2')):
            raise ValueError('时间范围必须为正整数')
        if int(params['period1']) >= int(params['period2']):
            raise ValueError('时间范围顺序无效')
        if prefix == _CHART:
            if params['interval'] != '1d' or params['events'] != 'div,splits':
                raise ValueError('只允许含现金及拆股事件的日线')
        elif params['symbol'] != symbol or params['type'] != _TYPES:
            raise ValueError('年度财报标的或字段组合不匹配')
        normalized = prefix+symbol+'?'+urllib.parse.urlencode(sorted((k, v) for k, v in params.items() if k not in ('period1', 'period2')))
        return normalized, symbol, currency, prefix
    except (ValueError, TypeError, OverflowError) as exc:
        raise PublicCacheError('不支持的公共红利数据请求：'+str(exc)) from None


def cache_key(url):
    """Return a stable SHA256 key; host and period dates do not change it."""
    normalized, _, _, _ = _request(url)
    return hashlib.sha256(normalized.encode('utf-8')).hexdigest()


def max_age(url):
    """Serving lifetime is separate from the collector's refresh schedule."""
    _, _, _, prefix = _request(url)
    return ANNUAL_MAX_AGE if prefix == _ANNUAL else MAX_AGE


def _json_bytes(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')
    except (ValueError, TypeError, OverflowError):
        raise PublicCacheError('公共数据必须是有限数值的标准JSON') from None


def _validate_payload(url, payload):
    _, symbol, currency, prefix = _request(url)
    if not isinstance(payload, dict) or '_public_cache' in payload:
        raise PublicCacheError('公共原始响应必须是JSON对象，且不能含保留的缓存来源字段')
    raw = _json_bytes(payload)
    if len(raw) > MAX_PAYLOAD_BYTES:
        raise PublicCacheError('公共原始响应超过5MB限制')
    # Reuse existing identity/currency/report-period checks. These parsers do
    # not request data or execute any code from the provider response.
    try:
        if prefix == _CHART:
            research._parse_history(payload, symbol, currency)
        else:
            data._parse_annual(payload, symbol, _now().date(), url)
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError) as exc:
        raise PublicCacheError('公共原始响应校验失败：'+str(exc)) from None
    return raw


def _directory(root=None, *, create=False, queue=False):
    path = Path(root) if root is not None else DEFAULT_ROOT or public_cache_path('dividend-sources')
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        raise PublicCacheError('公共缓存目录不能是符号链接或普通文件')
    if create:
        path.mkdir(parents=True, exist_ok=True)
    if queue:
        path = path/'queue'
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise PublicCacheError('公共待采集目录无效')
        if create:
            path.mkdir(exist_ok=True)
    return path


def _read(path, limit=MAX_ENVELOPE_BYTES):
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    try:
        fd = os.open(path, flags)
        with os.fdopen(fd, 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise PublicCacheError('公共缓存必须是普通文件')
            raw = stream.read(limit+1)
        if len(raw) > limit:
            raise PublicCacheError('公共缓存文件超过读取限制')
        return json.loads(raw, parse_constant=_reject_constant)
    except FileNotFoundError:
        raise PublicCacheError('公共原始缓存尚未取得') from None
    except (OSError, ValueError, TypeError) as exc:
        raise PublicCacheError('公共缓存不可读取或JSON无效：'+str(exc)[:120]) from None


def _reject_constant(value):
    raise ValueError('非有限JSON数字：'+value)


def _atomic(path, value):
    raw = _json_bytes(value)
    temporary = None
    try:
        fd, temporary = tempfile.mkstemp(prefix='.'+path.stem+'-', suffix='.tmp', dir=path.parent)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass


def _enqueue(url, root=None):
    key = cache_key(url)
    directory = _directory(root, create=True, queue=True)
    target = directory/(key+'.json')
    try:
        prior = _read(target, 16_000)
        age = _now()-_time(prior.get('requested_at'))
        if (type(prior.get('version')) is int and prior['version'] == VERSION
                and cache_key(prior.get('url')) == key and timedelta(0) <= age <= QUEUE_MAX_AGE):
            return
    except (PublicCacheError, AttributeError):
        pass
    _atomic(target, dict(version=VERSION, url=url, requested_at=_now().isoformat()))


def write_payload(url, payload, root=None, fetched_at=None):
    """Validate and atomically save an upstream original; return its Path."""
    key = cache_key(url)
    raw = _validate_payload(url, payload)
    at = _time(fetched_at) if fetched_at is not None else _now()
    if at > _now():
        raise PublicCacheError('公共原始采集时间不能在未来')
    envelope = dict(version=VERSION, url=url, fetched_at=at.isoformat(),
                    sha256=hashlib.sha256(raw).hexdigest(), payload=payload)
    directory = _directory(root, create=True)
    target = directory/(key+'.json')
    queued = _directory(root, queue=True)/(key+'.json')
    _atomic(target, envelope)
    try:
        queued.unlink()
    except FileNotFoundError:
        pass
    return target


def _envelope(url, root=None):
    key = cache_key(url)
    path = _directory(root)/(key+'.json')
    value = _read(path)
    if not isinstance(value, dict) or type(value.get('version')) is not int or value['version'] != VERSION:
        raise PublicCacheError('公共缓存版本无效')
    if cache_key(value.get('url')) != key:
        raise PublicCacheError('公共缓存来源与请求不匹配')
    raw = _validate_payload(value['url'], value.get('payload'))
    if value.get('sha256') != hashlib.sha256(raw).hexdigest():
        raise PublicCacheError('公共缓存内容hash校验失败')
    age = _now()-_time(value.get('fetched_at'))
    lifetime = max_age(url)
    if age < timedelta(0) or age > lifetime:
        limit = '14天' if lifetime == ANNUAL_MAX_AGE else '48小时'
        raise PublicCacheError('公共原始缓存超过'+limit+'或采集时间在未来')
    return value


def _result(payload, fetched_at, original_url):
    return {**payload, '_public_cache': dict(fetched_at=fetched_at, original_url=original_url)}


def read_chart(symbol, root=None):
    """Read an existing public original only. Never register a holding for collection."""
    # Periods are validated but excluded from the key of this daily series.
    end = int(_now().timestamp())
    url = (f'https://{_HOSTS[0]}{_CHART}{urllib.parse.quote(symbol, safe="")}'
           f'?period1={end-86400}&period2={end}&interval=1d&events=div,splits')
    envelope = _envelope(url, root)
    return envelope['payload'], _time(envelope['fetched_at'])


def cached_fetch_json(url, root=None, request_upstream=False):
    """Read a verified original; only missing/expired data enters the queue.

    Normal app readers never contact Yahoo. The dedicated scheduled collector
    uses its own explicit transport; callers must opt in to a direct request.
    """
    try:
        envelope = _envelope(url, root)
        return _result(envelope['payload'], envelope['fetched_at'], envelope['url'])
    except PublicCacheError as exc:
        cache_error = str(exc)
    _enqueue(url, root)
    if not request_upstream:
        raise PublicCacheError(cache_error+'；已登记待采集公开请求')
    try:
        payload = research.fetch_json(url)
        at = _now().isoformat()
        write_payload(url, payload, root, at)
        return _result(payload, at, url)
    except Exception as exc:
        raise PublicCacheError(cache_error+'；上游公开采集失败：'+str(exc)[:200]+'；已登记待采集请求') from None


def pending_urls(root=None):
    """Return only validated requests queued within seven days, without I/O elsewhere."""
    directory = _directory(root, queue=True)
    if not directory.exists():
        return []
    result = []
    for path in sorted(directory.glob('*.json')):
        if not re.fullmatch(r'[a-f0-9]{64}\.json', path.name):
            continue
        try:
            value = _read(path, 16_000)
            if not isinstance(value, dict) or type(value.get('version')) is not int or value['version'] != VERSION:
                continue
            url = value.get('url')
            if cache_key(url) != path.stem:
                continue
            age = _now()-_time(value.get('requested_at'))
            if timedelta(0) <= age <= QUEUE_MAX_AGE:
                result.append(url)
        except PublicCacheError:
            continue
    return result
