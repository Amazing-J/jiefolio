"""Fixed public benchmark histories, prepared explicitly and read without I/O writes.

Only four public fund codes and USD/CNY leave this module. ``store`` is an API
compatibility argument and is deliberately never inspected. Currency names the
original ETF currency; every point's ``value_cny`` is the comparable CNY value.
"""
from __future__ import annotations

import bisect
import copy
from datetime import date, datetime, time as daytime, timedelta, timezone
import fcntl
import json
import math
import os
from pathlib import Path
import re
import tempfile
import threading
import urllib.request
from urllib.parse import quote
from zoneinfo import ZoneInfo

import bond_fund_data

ROOT = Path(__file__).resolve().parent
from storage import cache_path as public_cache_path
TZ = timezone(timedelta(hours=8))
VERSION = 1
RETRY_MINUTES = 60
MANUAL_COOLDOWN_SECONDS = 60
IDENTITY_CHECKED_AT = '2026-11-15'
_CATALOG = (
    dict(id='hs300', name='华泰柏瑞沪深300ETF', symbol='510300', currency='CNY',
         asset_class='equity', proxy_for='沪深300',
         identity_source_url='https://www.sse.com.cn/disclosure/fund/announcement/c/new/2025-03-25/510300_20250325_W5NO.pdf'),
    dict(id='cgb', name='国泰上证5年期国债ETF', symbol='511010', currency='CNY',
         asset_class='bond', proxy_for='上证5年期国债',
         identity_source_url='https://www.sse.com.cn/disclosure/fund/announcement/c/new/2026-03-19/511010_20260319_W8OE.pdf'),
    dict(id='sp500', name='SPY · State Street SPDR S&P 500 ETF Trust', symbol='SPY', currency='USD',
         asset_class='equity', proxy_for='S&P 500',
         identity_source_url='https://www.ssga.com/us/en/institutional/etfs/state-street-spdr-sp-500-etf-trust-spy'),
    dict(id='nasdaq100', name='QQQ · Invesco QQQ Trust, Series 1', symbol='QQQ', currency='USD',
         asset_class='equity', proxy_for='Nasdaq-100',
         identity_source_url='https://www.invesco.com/us/en/financial-products/etfs/invesco-qqq-trust-series-1.html'),
)
_BY_ID = {item['id']: item for item in _CATALOG}
_workers_lock = threading.Lock()
_workers = {}


def catalog():
    """Return the fixed, public proxy choices; this never fetches or writes."""
    return [dict(copy.deepcopy(item), value_currency='CNY', native_currency=item['currency'],
                 identity_checked_at=IDENTITY_CHECKED_AT, is_proxy=True,
                 basis=_basis(item)) for item in _CATALOG]


def _basis(item):
    if item['currency'] == 'CNY':
        return ('ETF单位净值及已核验除息日每份现金分红构造再投资指数（首点100）；'
                '包含基金净值内已扣费用，不含场内交易价的溢折价、交易费用或个人税费；不是指数官方总回报。')
    return ('Yahoo Finance原始adjclose含息代理（不以raw close替代）；按同日或此前最多7个自然日的'
            'CNY=X收盘汇率（每美元人民币）折算；保留ETF市场价格溢折价影响，'
            '不是ETF净值或指数官方总回报，不含交易费用或个人税费。')


def _at(at=None):
    value = at or datetime.now(TZ)
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('更新时刻必须标明时区')
    return value.astimezone(TZ)


def _cutoff(at):
    try:
        anniversary = at.date().replace(year=at.year - 5)
    except ValueError:
        anniversary = at.date().replace(year=at.year - 5, day=28)
    # One real base observation near a five-year anniversary may precede it.
    return anniversary - timedelta(days=14)


def _keys(keys):
    if keys is None:
        return list(_BY_ID)
    if isinstance(keys, str):
        keys = [keys]
    result = list(dict.fromkeys(keys))
    if any(not isinstance(key, str) or key not in _BY_ID for key in result):
        raise ValueError('未知的公开代理基准')
    return result


def _path(cache_path=None):
    return Path(cache_path) if cache_path is not None else public_cache_path('benchmark_history.json')


def _read(cache_path=None):
    path = _path(cache_path)
    try:
        # Public history only. A bounded read also handles incomplete/bad cache.
        if path.stat().st_size > 12_000_000:
            raise ValueError('公开基准缓存超过读取上限')
        data = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(data, dict) or data.get('version') != VERSION or not isinstance(data.get('benchmarks'), dict):
            raise ValueError('公开基准缓存格式无效')
        return data
    except FileNotFoundError:
        return dict(version=VERSION, benchmarks={})
    except (OSError, ValueError, TypeError):
        return dict(version=VERSION, benchmarks={}, cache_error='公开基准缓存不可读，需显式重新采集')


def _empty(key, error=None):
    item = _BY_ID[key]
    return dict(copy.deepcopy(item), native_currency=item['currency'], value_currency='CNY',
                source='尚未取得公开历史', source_url=item['identity_source_url'],
                basis=_basis(item), as_of=None, fetched_at=None, points=[],
                status='unavailable', issues=[error or '尚无已保存的公开历史，请显式更新后再比较'])


def get(key, cache_path=None):
    """Read a cached bundle. Unknown IDs return None; no cache means no points.

    No networking, directory creation, lock file, cache repair or auto-refresh is
    allowed here. Returned objects are detached copies, safe for callers to edit.
    """
    if not isinstance(key, str) or key not in _BY_ID:
        return None
    cache = _read(cache_path)
    saved = cache['benchmarks'].get(key)
    if not isinstance(saved, dict) or saved.get('id') != key or not isinstance(saved.get('points'), list):
        return _empty(key, cache.get('cache_error'))
    return copy.deepcopy(saved)


def fetch_text(url):
    """Read only allowlisted public URLs, without credentials or browser state."""
    if re.fullmatch(r'https://(?:fund\.eastmoney\.com/pingzhongdata/|fundf10\.eastmoney\.com/(?:jbgk_|fhsp_|zcpz_))(?:510300|511010)\.(?:js|html)', url):
        return bond_fund_data.fetch_text(url)
    if not re.fullmatch(r'https://query1\.finance\.yahoo\.com/v8/finance/chart/(?:SPY|QQQ|CNY%3DX)\?period1=\d+&period2=\d+&interval=1d&events=div%2Csplits&includeAdjustedClose=true', url):
        raise ValueError('不支持的公开基准资料地址')
    request = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json'})
    with urllib.request.urlopen(request, timeout=18) as response:
        raw = response.read(8_000_001)
        if len(raw) > 8_000_000:
            raise ValueError('公开基准资料超过读取上限')
        return raw.decode('utf-8')


def _number(value, label, allow_zero=False):
    if isinstance(value, bool):
        raise ValueError(label + '无效')
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(label + '无效') from None
    if not math.isfinite(result) or result < 0 or (result == 0 and not allow_zero):
        raise ValueError(label + '无效')
    return result


def _cny_bundle(item, fetcher, at):
    code = item['symbol']
    script_url = bond_fund_data.HISTORY_URL.format(code=code)
    profile_url = bond_fund_data.PROFILE_URL.format(code=code)
    dividend_url = bond_fund_data.DIVIDEND_URL.format(code=code)
    documents = {url: fetcher(url) for url in (script_url, profile_url, dividend_url)}

    def cached_fetch(url):
        # fetch_fund can request other public disclosure metadata. It must not
        # cause a second copy of any already retrieved source to be fetched.
        if url not in documents:
            documents[url] = fetcher(url)
        return documents[url]

    fund = bond_fund_data.fetch_fund(code, fetcher=cached_fetch)
    script_code = bond_fund_data._assignment(documents[script_url], 'fS_code')
    profile_code = bond_fund_data._cell(documents[profile_url], '基金代码')
    if str(script_code) != code or code not in re.findall(r'(?<!\d)\d{6}(?!\d)', profile_code or ''):
        raise ValueError('基金身份代码未同时通过净值文档和档案核验')
    public_name = re.sub(r'\s+', '', fund.get('name') or '')
    name_ok = (all(token in public_name for token in ('华泰柏瑞', '沪深300')) if code == '510300'
               else all(token in public_name for token in ('国泰', '国债')))
    if not name_ok or fund.get('currency') != 'CNY':
        raise ValueError('公开基金身份或人民币币种未通过核验')
    currency_text = (bond_fund_data._cell(documents[profile_url], '交易币种')
                     or bond_fund_data._cell(documents[profile_url], '计价币种'))
    if currency_text and currency_text not in ('人民币', '人民币元', 'CNY'):
        raise ValueError('公开档案币种与官方已核身份不一致')
    # Always reconcile the exact per-share cash table, including chart entries
    # with no event marker. Category=unknown is irrelevant to a fixed ETF proxy.
    dividends = bond_fund_data._parse_dividends(documents[dividend_url])
    history, issues = bond_fund_data._parse_history(documents[script_url], dividends, _cutoff(at).isoformat())
    if issues:
        raise ValueError('现金分红或份额折算尚未核验：' + '；'.join(issues)[:250])
    if len(history) < 2:
        raise ValueError('可核验单位净值历史不足')
    points, value, previous = [], 100.0, None
    for row in history:
        day = date.fromisoformat(row['date'])
        if day > at.date():
            raise ValueError('净值含未来日期')
        nav = _number(row['nav'], '单位净值')
        cash = _number(row.get('cash_dividend', 0), '每份现金分红', allow_zero=True)
        if row.get('event_verified') is False or row.get('split') or row.get('split_factor') not in (None, 1):
            raise ValueError('现金分红或份额折算尚未核验')
        if previous is not None:
            growth = (nav + cash) / previous
            # Such a jump in these broad index proxies needs explicit split or
            # data-error verification; never silently manufacture continuity.
            if abs(growth - 1) > .35:
                raise ValueError(row['date'] + ' 净值异常变动，份额折算待核验')
            value *= growth
        points.append(dict(date=row['date'], value_cny=value, native_value=value,
                           unit_nav=nav, cash_dividend=cash, source_date=row['date']))
        previous = nav
    return dict(points=points, source=fund['source'], source_url=script_url,
                profile_source_url=profile_url, dividend_source_url=dividend_url,
                identity_verified=True, currency_verified=True, dividend_adjustment_verified=True,
                price_basis='unit_nav_dividend_reinvestment', market_premium_discount_included=False,
                normalization='first_observed_point_100', issues=[])


def _chart_url(symbol, at):
    start = datetime.combine(_cutoff(at) - timedelta(days=7), daytime.min, timezone.utc)
    end = datetime.combine(at.date() + timedelta(days=1), daytime.min, timezone.utc)
    return (f'https://query1.finance.yahoo.com/v8/finance/chart/{quote(symbol, safe="")}'
            f'?period1={int(start.timestamp())}&period2={int(end.timestamp())}'
            '&interval=1d&events=div%2Csplits&includeAdjustedClose=true')


def _chart(symbol, fetcher, at, adjusted=True):
    url = _chart_url(symbol, at)
    raw = fetcher(url)
    data = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    try:
        chart = data['chart']
        if chart.get('error'):
            raise ValueError('Yahoo公开chart返回错误')
        result = chart['result'][0]
        meta = result['meta']
        if meta.get('symbol') != symbol or meta.get('currency') != ('CNY' if symbol == 'CNY=X' else 'USD'):
            raise ValueError('Yahoo历史代码或币种不一致')
        stamps = result['timestamp']
        indicators = result['indicators']
        # A raw close is never an acceptable replacement for missing adjclose.
        values = (indicators['adjclose'][0]['adjclose'] if adjusted
                  else indicators['quote'][0]['close'])
        if not isinstance(stamps, list) or not isinstance(values, list) or len(stamps) != len(values):
            raise ValueError('Yahoo历史日期与数值长度不一致')
        zone_name = meta.get('exchangeTimezoneName')
        if not zone_name:
            raise ValueError('Yahoo历史缺少可追溯交易所时区')
        zone = ZoneInfo(zone_name)
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError('Yahoo缺少可核验的' + ('adjclose含息历史' if adjusted else 'USD/CNY历史汇率')) from exc
    seen, missing = {}, 0
    for stamp, value in zip(stamps, values):
        stamp = _number(stamp, 'Yahoo原始时间戳')
        try:
            day = datetime.fromtimestamp(stamp, timezone.utc).astimezone(zone).date()
        except (ValueError, OSError, OverflowError):
            raise ValueError('Yahoo历史日期无效') from None
        if day > at.date():
            raise ValueError('Yahoo历史含未来日期')
        if value is None:
            missing += 1
            continue
        number = _number(value, 'Yahoo含息净价' if adjusted else '每美元人民币汇率')
        if day in seen and seen[day]['value'] != number:
            raise ValueError('Yahoo同日历史数值冲突')
        if day not in seen:
            seen[day] = dict(value=number, timestamp=int(stamp))
    if len(seen) < 2:
        raise ValueError('Yahoo可核验历史不足')
    return seen, url, missing, zone_name


def _usd_bundle(item, fetcher, at, shared):
    native, source_url, missing, zone = _chart(item['symbol'], fetcher, at)
    if 'fx' not in shared:
        shared['fx'] = _chart('CNY=X', fetcher, at, adjusted=False)
    fx, fx_url, fx_missing, fx_zone = shared['fx']
    days = sorted(fx)
    points, unmatched = [], 0
    for day in sorted(native):
        if day < _cutoff(at):
            continue
        index = bisect.bisect_right(days, day) - 1
        if index < 0 or (day - days[index]).days > 7:
            unmatched += 1
            continue
        fx_day = days[index]
        rate, value = fx[fx_day]['value'], native[day]['value']
        points.append(dict(date=day.isoformat(), source_date=day.isoformat(),
                           native_value=value, value_cny=value * rate,
                           source_timestamp=native[day]['timestamp'],
                           fx_rate=rate, fx_date=fx_day.isoformat(),
                           fx_source_timestamp=fx[fx_day]['timestamp']))
    if len(points) < 2:
        raise ValueError('缺少含息历史及同日或此前7日内可核验USD/CNY汇率')
    issues = []
    if unmatched:
        issues.append(f'{unmatched}个含息观测缺少当日或此前7日内汇率，未纳入且未填补')
    if missing or fx_missing:
        issues.append(f'原始含息历史空值{missing}个、汇率空值{fx_missing}个；未填补')
    return dict(points=points, source='Yahoo Finance · ETF adjclose及CNY=X公开chart（非官方授权接口）',
                source_url=source_url, fx_source_url=fx_url,
                source_timezone=zone, fx_source_timezone=fx_zone,
                identity_verified=True, currency_verified=True, dividend_adjustment_verified=True,
                price_basis='yahoo_adjclose_total_return_proxy', fx_basis='CNY per USD; same date or prior observation, maximum 7 calendar days',
                market_premium_discount_included=True, issues=issues)


def _atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=path.name + '.', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(handle, 'w', encoding='utf-8') as stream:
            json.dump(data, stream, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _batch(at):
    return at.date().isoformat() + '/daily' if (at.hour, at.minute) >= (8, 45) else None


def _eligible(cache, keys, at, force=False):
    batch = _batch(at)
    if not batch and not force:
        return []
    result = []
    for key in keys:
        old = cache['benchmarks'].get(key) or {}
        if force:
            try:
                previous = datetime.fromisoformat(old['last_attempt_at'])
                if previous.tzinfo is not None and at - previous < timedelta(seconds=MANUAL_COOLDOWN_SECONDS):
                    continue
            except (KeyError, TypeError, ValueError):
                pass
            result.append(key)
            continue
        if old.get('last_attempt_batch') != batch:
            result.append(key)
            continue
        if not old.get('error') or old.get('last_attempt_count', 0) >= 2:
            continue
        try:
            previous = datetime.fromisoformat(old['last_attempt_at'])
            if previous.tzinfo is not None and at - previous >= timedelta(minutes=RETRY_MINUTES):
                result.append(key)
        except (KeyError, TypeError, ValueError):
            pass
    return result


def due(store=None, at=None, cache_path=None):
    """Read-only daily eligibility; callers explicitly start a bounded refresh.

    Daily 08:45 Beijing time, one failed retry after at least sixty minutes.
    Attempt claims persist before public network I/O, so restarts do not replay
    an already attempted batch. No private store/settings access occurs here.
    """
    at = _at(at)
    path = str(_path(cache_path).resolve())
    with _workers_lock:
        if path in _workers:
            return False
    return bool(_eligible(_read(cache_path), list(_BY_ID), at))


def refresh(keys=None, *, cache_path=None, fetcher=None, at=None, force=True):
    """Explicit public collection and atomic cache write; per-item failure keeps
    its real old history/as_of/fetched_at. ``force=False`` applies daily limits.
    A nonblocking process lock prevents concurrent provider sweeps.
    """
    keys, at, path = _keys(keys), _at(at), _path(cache_path)
    fetcher = fetcher or fetch_text
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(path.suffix + '.lock').open('a') as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return dict(ok=True, status='running', running=True, updated=[], failed=[], skipped=keys)
        cache = _read(path)
        selected = _eligible(cache, keys, at, force)
        stamp, batch = at.isoformat(timespec='seconds'), _batch(at) or at.date().isoformat() + '/manual'
        for key in selected:
            old = cache['benchmarks'].get(key) or _empty(key)
            count = old.get('last_attempt_count', 0) + 1 if old.get('last_attempt_batch') == batch else 1
            cache['benchmarks'][key] = dict(old, last_attempt_at=stamp, last_attempt_batch=batch,
                                           last_attempt_count=count, error='公开历史更新尚未完成',
                                           status='refreshing' if old.get('points') else 'unavailable')
        if selected:
            _atomic_write(path, cache)
        updated, failed, shared = [], [], {}
        for key in selected:
            item, claimed = _BY_ID[key], cache['benchmarks'][key]
            try:
                result = (_cny_bundle(item, fetcher, at) if item['currency'] == 'CNY'
                          else _usd_bundle(item, fetcher, at, shared))
                if claimed.get('points') and result['points'][-1]['date'] < claimed.get('as_of',''):
                    raise ValueError('新取得的基准历史早于已有资料，保留较新历史及原采集时间')
                cache['benchmarks'][key] = dict(copy.deepcopy(item), **result,
                    native_currency=item['currency'], value_currency='CNY', basis=_basis(item),
                    identity_checked_at=IDENTITY_CHECKED_AT,
                    as_of=result['points'][-1]['date'], fetched_at=stamp, status='ready', error=None,
                    last_attempt_at=stamp, last_attempt_batch=batch,
                    last_attempt_count=claimed['last_attempt_count'])
                updated.append(key)
            except Exception as exc:
                # Public source errors are bounded; old observations are kept
                # byte-for-byte in value and original successful timestamps.
                message = (str(exc) or type(exc).__name__)[:350]
                claimed.update(status='stale' if claimed.get('points') else 'unavailable', error=message)
                failed.append(dict(id=key, error=message))
            _atomic_write(path, cache)
        return dict(ok=not failed, status='idle' if not selected else 'partial' if failed and updated else 'failed' if failed else 'ready',
                    running=False, updated=updated, failed=failed, skipped=[key for key in keys if key not in selected])


def start_refresh(keys=None, store=None, *, cache_path=None, fetcher=None, at=None,
                  background=True, force=False):
    """Merge concurrent thread requests into one worker per public cache path.

    Automatic callers use default ``force=False``. An explicit user refresh may
    set ``force=True``. ``store`` is ignored and never leaks private inputs.
    """
    keys, at, path = _keys(keys), _at(at), _path(cache_path)
    if not background:
        return refresh(keys, cache_path=path, fetcher=fetcher, at=at, force=force)
    identity = str(path.resolve())
    with _workers_lock:
        active = _workers.get(identity)
        if active is not None:
            # Already active keys are merged, not queued for a redundant sweep.
            active['pending'].update(set(keys) - active['active'] - active['completed'])
            return dict(ok=True, status='running', running=True, started=False)
        eligible = _eligible(_read(path), keys, at, force)
        if not eligible:
            return dict(ok=True, status='idle', running=False, started=False)
        state = dict(pending=set(eligible), active=set(), completed=set())
        _workers[identity] = state

        def run():
            try:
                while True:
                    with _workers_lock:
                        selected = [key for key in _BY_ID if key in state['pending']]
                        state['pending'].clear()
                        if not selected:
                            # Removal and the empty-queue decision are atomic.
                            _workers.pop(identity, None)
                            return
                        state['active'] = set(selected)
                    refresh(selected, cache_path=path, fetcher=fetcher, at=at, force=force)
                    with _workers_lock:
                        state['completed'].update(selected)
                        state['active'].clear()
            finally:
                with _workers_lock:
                    if _workers.get(identity) is state:
                        _workers.pop(identity, None)

        worker = threading.Thread(target=run, name='public-benchmark-refresh', daemon=True)
        state['thread'] = worker
        worker.start()
    return dict(ok=True, status='running', running=True, started=True)
