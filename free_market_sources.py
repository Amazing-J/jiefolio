"""Cloud-verified free market data fallbacks with unified short-backoff retry.

Standard library only (urllib/json). Supports:
- Unified retry_with_backoff for transient HTTP/network/rate-limit failures.
- Tencent Finance snapshots (qt.gtimg.cn) for A-share, HK, and US quotes (+ A-share PE/PB).
- Tencent Finance daily klines (web.ifzq.gtimg.cn) for A-share, HK, and US history.
- Eastmoney DataCenter A-share historical dividends (RPT_SHAREBONUS_DET, per-10-shares / 10).
- Eastmoney F10 HK & US company profiles (RPT_HKF10_INFO_ORGPROFILE / RPT_USF10_INFO_ORGPROFILE).
- SEC EDGAR XBRL companyfacts annual financials (10-K / 20-F) with cached ticker->CIK map.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from html import unescape
import http.client
import json
import math
import re
import ssl
import threading
import time
import urllib.error
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from connectors import ConnectorTransientError, IdentityMismatch, canonical, market_currency, stock_symbol_key
import tencent_market

TZ = timezone(timedelta(hours=8))
DEFAULT_RETRY_BACKOFF = (0.3, 0.8)

TENCENT_QUOTE_SOURCE = '腾讯财经公开行情（A/港/美股快照）'
TENCENT_KLINE_SOURCE = '腾讯财经历史日K（公开行情）'
EASTMONEY_DIVIDEND_SOURCE = '东方财富 DataCenter · A股历史分红（税前每10股折算每股）'
EASTMONEY_HK_F10_SOURCE = '东方财富港股F10公开资料（第三方汇总）'
EASTMONEY_US_F10_SOURCE = '东方财富美股F10公开资料（第三方汇总）'
SEC_EDGAR_SOURCE = 'SEC EDGAR 官方 XBRL 财报（10-K/20-F）'

TENCENT_QUOTE_BASE = 'https://qt.gtimg.cn/q='
TENCENT_KLINE_BASE = 'https://web.ifzq.gtimg.cn/appstock/app/fqkline/get'
EASTMONEY_DIVIDEND_API = 'https://datacenter-web.eastmoney.com/api/data/v1/get'
EASTMONEY_F10_API = 'https://datacenter.eastmoney.com/securities/api/data/v1/get'
SEC_TICKERS_URL = 'https://www.sec.gov/files/company_tickers.json'
SEC_FACTS_URL = 'https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json'
SEC_USER_AGENT = 'JieFolio/1.0 (contact@example.invalid)'

_ALLOWED_HOSTS = {
    'qt.gtimg.cn',
    'web.ifzq.gtimg.cn',
    'datacenter-web.eastmoney.com',
    'datacenter.eastmoney.com',
    'www.sec.gov',
    'data.sec.gov',
}

_SEC_LOCK = threading.Lock()
_SEC_LAST_CALL = 0.0
_SEC_TICKERS_CACHE = None  # (monotonic_ts, {ticker: cik_int})
_SEC_TICKERS_TTL = 86400.0


def is_retryable_error(exc):
    """Return True only for transient transport/rate-limit/5xx errors, never auth/404/quota."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in (408, 429) or 500 <= exc.code < 600
    status = getattr(exc, 'status', None)
    if isinstance(status, int):
        if status in (401, 403, 404):
            return False
        if status == 429:
            payload = getattr(exc, 'payload', None)
            msg = str(payload.get('message') if isinstance(payload, dict) else exc)
            return 'daily_limited' not in msg and '额度已达上限' not in msg
        return status == 408 or 500 <= status < 600
    return isinstance(exc, (ConnectorTransientError, http.client.HTTPException, OSError))


def retry_with_backoff(fn, *, retries=2, backoff=DEFAULT_RETRY_BACKOFF, sleep=None, should_retry=is_retryable_error):
    """Run fn with bounded short exponential backoff on transient failures."""
    wait = time.sleep if sleep is None else sleep
    last_exc = None
    for attempt in range(retries + 1):
        try:
            return fn()
        except Exception as exc:
            last_exc = exc
            if attempt >= retries or not should_retry(exc):
                raise
            delay = backoff[min(attempt, len(backoff) - 1)] if backoff else 0.0
            if delay > 0:
                wait(delay)
    raise last_exc


def _now(as_of=None):
    if as_of is None:
        return datetime.now(TZ)
    if isinstance(as_of, datetime):
        return as_of.astimezone(TZ) if as_of.tzinfo else as_of.replace(tzinfo=TZ)
    if isinstance(as_of, date):
        return datetime.combine(as_of, datetime.max.time().replace(microsecond=0), TZ)
    if isinstance(as_of, str):
        d = date.fromisoformat(as_of[:10])
        return datetime.combine(d, datetime.max.time().replace(microsecond=0), TZ)
    raise ValueError('核验日期无效')


def _ssl_context():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def _http_get(url, *, headers=None, timeout=12, max_bytes=8_000_000, sleep=None):
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or parsed.hostname not in _ALLOWED_HOSTS:
        raise ValueError('不支持的公开数据源地址：' + str(parsed.hostname or ''))
    ctx = _ssl_context()
    req_headers = {'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json, text/plain, */*', **(headers or {})}

    def _once():
        if parsed.hostname in ('www.sec.gov', 'data.sec.gov'):
            global _SEC_LAST_CALL
            with _SEC_LOCK:
                gap = 0.12 - (time.monotonic() - _SEC_LAST_CALL)
                if gap > 0:
                    (time.sleep if sleep is None else sleep)(gap)
                _SEC_LAST_CALL = time.monotonic()
        req = Request(url, headers=req_headers)
        with urlopen(req, timeout=timeout, context=ctx) as resp:
            final = urlsplit(resp.geturl())
            if final.scheme != 'https' or final.hostname not in _ALLOWED_HOSTS:
                raise ValueError('公开接口返回未知重定向')
            raw = resp.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise ValueError('公开接口响应超过读取上限')
        return raw

    return retry_with_backoff(_once, sleep=sleep)


def _finite(value, *, positive=False):
    if isinstance(value, bool) or value in (None, ''):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(num) or (positive and num <= 0):
        return None
    return num


def _clean_text(value, limit=3000):
    if not isinstance(value, str):
        return None
    clean = re.sub(r'\s+', ' ', unescape(re.sub(r'<[^>]*>', '', value))).strip()
    return clean[:limit] or None


def _clean_url(value):
    if not isinstance(value, str):
        return None
    v = value.strip()
    if not v:
        return None
    if not v.startswith(('http://', 'https://')):
        v = 'https://' + v
    try:
        p = urlsplit(v)
        if p.scheme == 'https' and p.hostname and not p.username and not p.password and not any(c.isspace() for c in v):
            return v[:3000]
    except ValueError:
        pass
    return None


def _market_zone(currency):
    if currency == 'USD':
        return ZoneInfo('America/New_York')
    if currency == 'HKD':
        return ZoneInfo('Asia/Hong_Kong')
    return ZoneInfo('Asia/Shanghai')


# ---------------------------------------------------------------------------
# 1. Tencent Finance Multi-Market Quotes (CNY / HKD / USD)
# ---------------------------------------------------------------------------

def tencent_ticker(symbol, currency=None):
    """Map canonical symbol to Tencent qt.gtimg.cn ticker (sh/sz/hk/us)."""
    sym = canonical(symbol, currency)
    curr = currency or market_currency(sym)
    if curr == 'CNY':
        if not re.fullmatch(r'\d{6}\.(?:SS|SZ)', sym):
            raise ValueError('不支持的A股/场内基金代码：' + sym)
        return sym, curr, ('sh' if sym.endswith('.SS') else 'sz') + sym[:6]
    if curr == 'HKD':
        if not re.fullmatch(r'\d{4,5}\.HK', sym):
            raise ValueError('不支持的港股代码：' + sym)
        return sym, curr, 'hk' + sym[:-3].zfill(5)
    if curr == 'USD':
        if not re.fullmatch(r'[A-Z][A-Z0-9.\-]{0,14}', sym):
            raise ValueError('不支持的美股代码：' + sym)
        return sym, curr, 'us' + sym
    raise ValueError('不支持的市场币种：' + str(curr))


def _quote_ticker(symbol, currency):
    sym, curr, ticker = tencent_ticker(symbol, currency)
    # Validate the original market qualifier before trusting a normalized code.
    key = stock_symbol_key(symbol, curr)
    if not key or key[1] != sym:
        raise IdentityMismatch('腾讯报价市场或币种与证券代码不匹配')
    if curr == 'CNY' and canonical(sym[:6], curr) != sym:
        raise IdentityMismatch('腾讯报价证券代码与交易所不匹配')
    return sym, curr, ticker


def _parse_tencent_quote_line(line, symbol, currency, ticker, url, as_of):
    return tencent_market.parse_quote(line, symbol, currency, ticker, url, _now(as_of),
                                      source=TENCENT_QUOTE_SOURCE)


def fetch_tencent_quotes_batch(symbols, *, fetcher=None, as_of=None, sleep=None):
    """Batch-fetch quotes from qt.gtimg.cn for CNY/HKD/USD symbols."""
    mapped = []
    for item in symbols:
        sym, curr = item if isinstance(item, tuple) else (item, None)
        try:
            canon, actual_curr, ticker = _quote_ticker(sym, curr)
            mapped.append((canon, actual_curr, ticker))
        except ValueError:
            continue
    if not mapped:
        return {}
    results = {}
    seen = {}
    for start in range(0, len(mapped), 30):
        chunk = mapped[start:start + 30]
        tickers = [t for _, _, t in chunk]
        url = TENCENT_QUOTE_BASE + ','.join(tickers)
        if fetcher is not None:
            raw = retry_with_backoff(lambda u=url: fetcher(u), sleep=sleep)
        else:
            raw = _http_get(url, headers={'Referer': 'https://gu.qq.com/'}, sleep=sleep)
        text = raw.decode('gb18030', errors='replace') if isinstance(raw, bytes) else str(raw)
        by_ticker = {t.lower(): (s, c, t) for s, c, t in chunk}
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            m = re.match(r'v_([A-Za-z0-9._-]+)=', line)
            if not m:
                continue
            key = m.group(1).lower()
            if key not in by_ticker:
                continue
            s, c, t = by_ticker[key]
            # Conflicting copies invalidate this listing in either order.
            if seen.setdefault(key, line) != line:
                results.pop(s, None)
                seen[key] = None
                continue
            try:
                results[s] = _parse_tencent_quote_line(line, s, c, t, url, as_of)
            except ValueError:
                continue
    return results


def fetch_tencent_quote(symbol, currency=None, *, fetcher=None, as_of=None, sleep=None):
    """Fetch a single A/HK/US quote from qt.gtimg.cn with retry and US class-share compatibility."""
    canon, curr, ticker = _quote_ticker(symbol, currency)
    candidates = [ticker]
    if curr == 'USD' and '-' in canon:
        candidates.append('us' + canon.replace('-', '.'))
    elif curr == 'USD' and '.' in canon:
        candidates.append('us' + canon.replace('.', '-'))
    last_err = None
    for cand in candidates:
        url = TENCENT_QUOTE_BASE + cand
        try:
            if fetcher is not None:
                raw = retry_with_backoff(lambda u=url: fetcher(u), sleep=sleep)
            else:
                raw = _http_get(url, headers={'Referer': 'https://gu.qq.com/'}, sleep=sleep)
            text = raw.decode('gb18030', errors='replace') if isinstance(raw, bytes) else str(raw)
            return _parse_tencent_quote_line(text, canon, curr, cand, url, as_of)
        except Exception as exc:
            last_err = exc
    raise last_err or ValueError('腾讯行情未返回有效报价：' + canon)


# ---------------------------------------------------------------------------
# 2. Tencent Finance Multi-Market Daily K-Line (CNY / HKD / USD)
# ---------------------------------------------------------------------------

def _kline_candidates(symbol, currency=None):
    canon, curr, ticker = tencent_ticker(symbol, currency)
    if curr != 'USD':
        return canon, curr, [ticker]
    suffixes = tencent_market.US_EXCHANGE_SUFFIXES
    if ticker.upper().endswith(suffixes):
        return canon, curr, [ticker]
    cands = [ticker + suffix for suffix in (*suffixes, '')]
    if '-' in canon:
        alt = 'us' + canon.replace('-', '.')
        if alt.upper().endswith(suffixes):
            cands.append(alt)
        else:
            cands.extend(alt + suffix for suffix in (*suffixes, ''))
    return canon, curr, list(dict.fromkeys(cands))


def _completed_cutoff(currency, as_of=None):
    now_dt = _now(as_of)
    local = now_dt.astimezone(_market_zone(currency))
    close = (15, 10) if currency == 'CNY' else (16, 15)
    return local.date() if (local.hour, local.minute) >= close else local.date() - timedelta(days=1)


def fetch_tencent_kline(symbol, currency=None, *, count=520, fetcher=None, as_of=None, sleep=None):
    """Fetch daily K-line bars from web.ifzq.gtimg.cn (qfq preferred, fallback to day)."""
    canon, curr, candidates = _kline_candidates(symbol, currency)
    cutoff = _completed_cutoff(curr, as_of)
    fresh_cutoff = (cutoff - timedelta(days=30)).isoformat()
    last_err = None
    best = None  # (rank_tuple, history, meta)
    for cand in candidates:
        url = TENCENT_KLINE_BASE + '?' + urlencode({'param': f'{cand},day,,,{int(count)},qfq'})
        try:
            if fetcher is not None:
                raw = retry_with_backoff(lambda u=url: fetcher(u), sleep=sleep)
            else:
                raw = _http_get(url, headers={'Referer': 'https://gu.qq.com/'}, sleep=sleep)
            payload = raw if isinstance(raw, dict) else json.loads(raw)
            if not isinstance(payload, dict) or payload.get('code') != 0:
                last_err = ValueError('腾讯日K接口未返回成功状态')
                continue
            data = payload.get('data')
            if not isinstance(data, dict) or cand not in data:
                last_err = ValueError('腾讯日K未包含标的：' + cand)
                continue
            item = data[cand]
            if not isinstance(item, dict):
                last_err = ValueError('腾讯日K数据结构无效')
                continue
            bars = item.get('qfqday')
            is_qfq = isinstance(bars, list) and bool(bars)
            if not is_qfq:
                bars = item.get('day')
            if not isinstance(bars, list) or not bars:
                last_err = ValueError('腾讯日K返回空序列：' + cand)
                continue
            rows = {}
            for bar in bars:
                if not isinstance(bar, list) or len(bar) < 5 or not isinstance(bar[0], str):
                    continue
                try:
                    d = date.fromisoformat(bar[0][:10])
                except ValueError:
                    continue
                if d > cutoff:
                    continue
                op = _finite(bar[1], positive=True)
                cl = _finite(bar[2], positive=True)
                hi = _finite(bar[3], positive=True)
                lo = _finite(bar[4], positive=True)
                if None in (op, cl, hi, lo) or hi < max(op, cl, lo) or lo > min(op, cl, hi):
                    continue
                day_str = d.isoformat()
                if day_str in rows and rows[day_str]['close'] != cl:
                    raise ValueError('腾讯日K存在同日收盘价冲突')
                rows[day_str] = dict(
                    date=day_str,
                    close=cl,
                    adjusted_close=cl,
                    raw_close=cl,
                    open=op,
                    high=hi,
                    low=lo,
                )
            if not rows:
                last_err = ValueError('腾讯日K无有效已收盘交易日')
                continue
            history = [rows[k] for k in sorted(rows)]
            stamp = datetime.now(TZ).isoformat(timespec='seconds')
            adjustment = 'qfq' if is_qfq else 'raw_daily'
            note = (
                '腾讯财经前复权日K（qfq）；仅已收盘交易日，非盘中报价。'
                if is_qfq
                else '腾讯财经日K（来源未提供前复权序列时按日收盘展示）；仅已收盘交易日。'
            )
            meta = dict(
                symbol=canon,
                currency=curr,
                ticker=cand,
                sample_count=len(history),
                start=history[0]['date'],
                as_of=history[-1]['date'],
                source=TENCENT_KLINE_SOURCE,
                source_url=url,
                adjustment=adjustment,
                adjustment_note=note,
                is_qfq=is_qfq,
                fetched_at=stamp,
            )
            if len(history) > 2 and history[-1]['date'] >= fresh_cutoff:
                return history, meta
            rank = (history[-1]['date'], len(history), 1 if is_qfq else 0)
            if best is None or rank > best[0]:
                best = (rank, history, meta)
        except Exception as exc:
            last_err = exc
    if best is not None:
        return best[1], best[2]
    raise last_err or ValueError('腾讯日K未取得有效数据：' + canon)


# ---------------------------------------------------------------------------
# 3. Eastmoney DataCenter A-Share Historical Dividends (RPT_SHAREBONUS_DET)
# ---------------------------------------------------------------------------

def fetch_eastmoney_a_share_dividends(symbol, *, fetcher=None, as_of=None, sleep=None):
    """Fetch A-share cash dividend history from Eastmoney DataCenter (PRETAX_BONUS_RMB / 10)."""
    sym = canonical(symbol, 'CNY')
    if not re.fullmatch(r'\d{6}\.(?:SS|SZ)', sym):
        raise ValueError('东财分红仅支持6位A股代码：' + sym)
    code6 = sym[:6]
    secucode = code6 + ('.SH' if sym.endswith('.SS') else '.SZ')
    params = urlencode({
        'reportName': 'RPT_SHAREBONUS_DET',
        'columns': 'SECUCODE,SECURITY_CODE,REPORT_DATE,EX_DIVIDEND_DATE,EQUITY_RECORD_DATE,IMPL_PLAN_PROFILE,PRETAX_BONUS_RMB,ASSIGN_PROGRESS',
        'filter': f'(SECURITY_CODE="{code6}")',
        'pageSize': '20',
        'sortColumns': 'EX_DIVIDEND_DATE',
        'sortTypes': '-1',
    })
    url = EASTMONEY_DIVIDEND_API + '?' + params
    if fetcher is not None:
        raw = retry_with_backoff(lambda: fetcher(url), sleep=sleep)
    else:
        raw = _http_get(url, headers={'Referer': 'https://data.eastmoney.com/'}, sleep=sleep)
    payload = raw if isinstance(raw, dict) else json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError('东财分红响应结构无效')
    as_of_day = _now(as_of).date()
    if payload.get('success') is not True:
        # Code 9201 = empty dataset (stock has never declared cash dividends).
        if payload.get('code') == 9201 or '数据为空' in str(payload.get('message') or ''):
            return dict(
                currency='CNY',
                ttm_dividend=0.0,
                ttm_as_of=as_of_day.isoformat(),
                history_complete=True,
                split_warning=False,
                dividends=[],
                dividend_calendar=[],
                history_error='',
                calendar_error='',
                analyst_target={},
                source=EASTMONEY_DIVIDEND_SOURCE,
                source_url=url,
                fetched_at=datetime.now(TZ).isoformat(timespec='seconds'),
            )
        raise ValueError('东财分红接口返回失败：' + str(payload.get('message') or payload.get('code'))[:120])
    rows = (payload.get('result') or {}).get('data') or []
    if not isinstance(rows, list):
        raise ValueError('东财分红记录结构无效')

    dividends = []
    seen = set()
    calendar = []
    rejected_progress = ('停止', '未通过', '取消', '终止', '不分配', '否决')
    for row in rows:
        if not isinstance(row, dict):
            continue
        if str(row.get('SECURITY_CODE') or '') != code6:
            raise ValueError('东财分红证券代码不匹配')
        row_sec = str(row.get('SECUCODE') or '').upper()
        if row_sec and row_sec != secucode:
            raise ValueError('东财分红交易所代码不匹配')
        progress = str(row.get('ASSIGN_PROGRESS') or '').strip()
        if any(word in progress for word in rejected_progress):
            continue
        pretax_per_10 = _finite(row.get('PRETAX_BONUS_RMB'), positive=True)
        if pretax_per_10 is None:
            continue
        per_share = round(pretax_per_10 / 10.0, 8)
        ex_raw = str(row.get('EX_DIVIDEND_DATE') or '').strip()[:10]
        rec_raw = str(row.get('EQUITY_RECORD_DATE') or '').strip()[:10]
        rep_raw = str(row.get('REPORT_DATE') or '').strip()[:10]
        ex_date = None
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}', ex_raw):
            try:
                ex_date = date.fromisoformat(ex_raw)
            except ValueError:
                ex_date = None
        if ex_date is not None and ex_date <= as_of_day:
            dedup_key = (ex_date.isoformat(), per_share)
            if dedup_key not in seen:
                seen.add(dedup_key)
                dividends.append(dict(
                    ex_date=ex_date.isoformat(),
                    amount_per_share=per_share,
                    currency='CNY',
                ))
        else:
            calendar.append(dict(
                ex_date=ex_date.isoformat() if ex_date else None,
                record_date=rec_raw if re.fullmatch(r'\d{4}-\d{2}-\d{2}', rec_raw) else None,
                pay_date=None,
                statement=_clean_text(row.get('IMPL_PLAN_PROFILE'), 200) or '',
                process=progress,
                pub_date=rep_raw if re.fullmatch(r'\d{4}-\d{2}-\d{2}', rep_raw) else None,
            ))

    dividends.sort(key=lambda e: e['ex_date'], reverse=True)
    cutoff_iso = (as_of_day - timedelta(days=365)).isoformat()
    as_of_iso = as_of_day.isoformat()
    ttm = round(sum(e['amount_per_share'] for e in dividends if cutoff_iso < e['ex_date'] <= as_of_iso), 8)
    return dict(
        currency='CNY',
        ttm_dividend=ttm,
        ttm_as_of=as_of_iso,
        history_complete=True,
        split_warning=False,
        dividends=dividends,
        dividend_calendar=calendar,
        history_error='',
        calendar_error='',
        analyst_target={},
        source=EASTMONEY_DIVIDEND_SOURCE,
        source_url=url,
        fetched_at=datetime.now(TZ).isoformat(timespec='seconds'),
    )


# ---------------------------------------------------------------------------
# 4. Eastmoney HK & US F10 Company Profiles
# ---------------------------------------------------------------------------

def _eastmoney_f10_get(report_name, filter_expr, *, fetcher=None, sleep=None):
    url = EASTMONEY_F10_API + '?' + urlencode({
        'reportName': report_name,
        'columns': 'ALL',
        'filter': filter_expr,
        'pageSize': '1',
    })
    if fetcher is not None:
        raw = retry_with_backoff(lambda: fetcher(url), sleep=sleep)
    else:
        raw = _http_get(url, headers={'Referer': 'https://emweb.securities.eastmoney.com/'}, sleep=sleep)
    payload = raw if isinstance(raw, dict) else json.loads(raw)
    if not isinstance(payload, dict) or payload.get('success') is not True:
        return None, url
    rows = (payload.get('result') or {}).get('data') or []
    if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
        return None, url
    return rows[0], url


def fetch_eastmoney_hk_profile(symbol, *, fetcher=None, sleep=None):
    """Fetch HK company profile from Eastmoney RPT_HKF10_INFO_ORGPROFILE."""
    sym = canonical(symbol, 'HKD')
    if not re.fullmatch(r'\d{4,5}\.HK', sym):
        raise ValueError('港股F10代码无效：' + sym)
    secucode = sym[:-3].zfill(5) + '.HK'
    row, url = _eastmoney_f10_get('RPT_HKF10_INFO_ORGPROFILE', f'(SECUCODE="{secucode}")', fetcher=fetcher, sleep=sleep)
    if row is None:
        raise ValueError('东方财富港股F10未返回公司资料：' + secucode)
    got_sec = str(row.get('SECUCODE') or '').upper()
    if got_sec and got_sec != secucode:
        raise ValueError('东方财富港股F10证券代码不匹配')
    name = _clean_text(row.get('ORG_NAME') or row.get('SECURITY_NAME_ABBR') or row.get('COMNAME') or row.get('ORG_EN_ABBR'), 200)
    if not name:
        raise ValueError('东方财富港股F10缺少公司名称')
    fetched_at = datetime.now(TZ).isoformat(timespec='seconds')
    company = dict(
        name=name,
        sector=_clean_text(row.get('BELONG_INDUSTRY') or row.get('INDUSTRY'), 160),
        industry=_clean_text(row.get('BELONG_INDUSTRY') or row.get('INDUSTRY'), 200),
        description=_clean_text(row.get('ORG_PROFILE') or row.get('ORG_PROFIE') or row.get('MAIN_BUSINESS')),
        business=_clean_text(row.get('MAIN_BUSINESS'), 1000),
        website=_clean_url(row.get('WEB_SITE') or row.get('ORG_WEB') or row.get('WEBSITE')),
        as_of=None,
        fetched_at=fetched_at,
        source=EASTMONEY_HK_F10_SOURCE,
        source_url=url,
        metrics={},
    )
    return dict(
        symbol=sym,
        currency='HKD',
        security_type='EQUITY',
        company=company,
        source_attempts=[dict(
            module='company', label='公司资料与估值', provider=EASTMONEY_HK_F10_SOURCE,
            source_url=url, status='available', via='direct', data_as_of=None,
            fetched_at=fetched_at, reason='', detail='',
        )],
        errors=[],
        coverage={'company': True},
    )


def fetch_eastmoney_us_profile(symbol, *, fetcher=None, sleep=None):
    """Fetch US company profile from Eastmoney RPT_USF10_INFO_ORGPROFILE (.O / .N / SECURITY_CODE)."""
    sym = canonical(symbol, 'USD')
    if not re.fullmatch(r'[A-Z][A-Z0-9.\-]{0,14}', sym):
        raise ValueError('美股F10代码无效：' + sym)
    filters = [f'(SECUCODE="{sym}.O")', f'(SECUCODE="{sym}.N")', f'(SECURITY_CODE="{sym}")']
    row = url = None
    for expr in filters:
        row, url = _eastmoney_f10_get('RPT_USF10_INFO_ORGPROFILE', expr, fetcher=fetcher, sleep=sleep)
        if row is not None:
            break
    if row is None:
        raise ValueError('东方财富美股F10未返回公司资料：' + sym)
    got_code = str(row.get('SECURITY_CODE') or '').upper()
    got_sec = str(row.get('SECUCODE') or '').upper()
    if got_code and got_code != sym:
        raise ValueError('东方财富美股F10证券代码不匹配')
    if got_sec and not (got_sec == sym or got_sec.startswith(sym + '.')):
        raise ValueError('东方财富美股F10证券后缀不匹配')
    name = _clean_text(row.get('ORG_NAME') or row.get('ORG_EN_ABBR') or row.get('SECURITY_NAME_ABBR') or row.get('COMNAME'), 200)
    if not name:
        raise ValueError('东方财富美股F10缺少公司名称')
    fetched_at = datetime.now(TZ).isoformat(timespec='seconds')
    company = dict(
        name=name,
        sector=_clean_text(row.get('GICS_SECTOR') or row.get('BELONG_INDUSTRY') or row.get('INDUSTRY'), 160),
        industry=_clean_text(row.get('GICS_INDUSTRY') or row.get('BELONG_INDUSTRY') or row.get('INDUSTRY'), 200),
        description=_clean_text(row.get('ORG_PROFILE') or row.get('ORG_PROFIE') or row.get('MAIN_BUSINESS')),
        business=_clean_text(row.get('MAIN_BUSINESS'), 1000),
        website=_clean_url(row.get('WEB_SITE') or row.get('ORG_WEB') or row.get('WEBSITE')),
        as_of=None,
        fetched_at=fetched_at,
        source=EASTMONEY_US_F10_SOURCE,
        source_url=url,
        metrics={},
    )
    return dict(
        symbol=sym,
        currency='USD',
        security_type='EQUITY',
        company=company,
        source_attempts=[dict(
            module='company', label='公司资料与估值', provider=EASTMONEY_US_F10_SOURCE,
            source_url=url, status='available', via='direct', data_as_of=None,
            fetched_at=fetched_at, reason='', detail='',
        )],
        errors=[],
        coverage={'company': True},
    )


# ---------------------------------------------------------------------------
# 5. SEC EDGAR US Official XBRL Financials (10-K / 20-F)
# ---------------------------------------------------------------------------

_SEC_CONCEPTS = {
    'revenue': (
        ('us-gaap', 'RevenueFromContractWithCustomerExcludingAssessedTax'),
        ('us-gaap', 'Revenues'),
        ('us-gaap', 'SalesRevenueNet'),
        ('us-gaap', 'SalesRevenueGoodsNet'),
        ('us-gaap', 'RevenueFromContractWithCustomerIncludingAssessedTax'),
        ('ifrs-full', 'Revenue'),
    ),
    'net_income': (
        ('us-gaap', 'NetIncomeLoss'),
        ('us-gaap', 'ProfitLoss'),
        ('ifrs-full', 'ProfitLoss'),
        ('ifrs-full', 'ProfitLossAttributableToOwnersOfParent'),
    ),
    'operating_cash_flow': (
        ('us-gaap', 'NetCashProvidedByUsedInOperatingActivities'),
        ('ifrs-full', 'CashFlowsFromUsedInOperatingActivities'),
    ),
    'capital_expenditure': (
        ('us-gaap', 'PaymentsToAcquirePropertyPlantAndEquipment'),
        ('us-gaap', 'PaymentsToAcquireProductiveAssets'),
        ('ifrs-full', 'PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities'),
    ),
}
_SEC_ANNUAL_FORMS = {'10-K', '20-F', '40-F', '10-K/A', '20-F/A', '40-F/A'}


def _sec_ticker_map(*, fetcher=None, sleep=None):
    global _SEC_TICKERS_CACHE
    with _SEC_LOCK:
        if fetcher is None and _SEC_TICKERS_CACHE and (time.monotonic() - _SEC_TICKERS_CACHE[0]) < _SEC_TICKERS_TTL:
            return _SEC_TICKERS_CACHE[1]
    if fetcher is not None:
        raw = retry_with_backoff(lambda: fetcher(SEC_TICKERS_URL), sleep=sleep)
    else:
        raw = _http_get(SEC_TICKERS_URL, headers={'User-Agent': SEC_USER_AGENT}, timeout=15, max_bytes=12_000_000, sleep=sleep)
    payload = raw if isinstance(raw, dict) else json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError('SEC公司代码映射表结构无效')
    mapping = {}
    for row in payload.values():
        if not isinstance(row, dict):
            continue
        ticker = str(row.get('ticker') or '').strip().upper()
        cik = row.get('cik_str')
        if ticker and isinstance(cik, (int, str)):
            try:
                mapping[ticker] = int(cik)
            except ValueError:
                continue
    if not mapping:
        raise ValueError('SEC公司代码映射表为空')
    if fetcher is None:
        with _SEC_LOCK:
            _SEC_TICKERS_CACHE = (time.monotonic(), mapping)
    return mapping


def _sec_annual_facts(facts_root, concept_list, as_of_day):
    """Extract best full-year (~300-405 days) 10-K/20-F facts per (period_end, currency)."""
    best = {}  # (end_iso, currency) -> (priority, filed_iso, val, tag)
    for priority, (taxonomy, tag) in enumerate(concept_list):
        tag_data = (facts_root.get(taxonomy) or {}).get(tag)
        if not isinstance(tag_data, dict):
            continue
        units = tag_data.get('units')
        if not isinstance(units, dict):
            continue
        for unit_key, entries in units.items():
            if not isinstance(unit_key, str) or not re.fullmatch(r'[A-Z]{3}', unit_key):
                continue
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                if str(entry.get('form') or '').upper() not in _SEC_ANNUAL_FORMS:
                    continue
                val = _finite(entry.get('val'))
                if val is None:
                    continue
                start_s = str(entry.get('start') or '')[:10]
                end_s = str(entry.get('end') or '')[:10]
                filed_s = str(entry.get('filed') or '')[:10]
                if not (re.fullmatch(r'\d{4}-\d{2}-\d{2}', start_s) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', end_s)):
                    continue
                try:
                    d_start, d_end = date.fromisoformat(start_s), date.fromisoformat(end_s)
                except ValueError:
                    continue
                span = (d_end - d_start).days
                if not (300 <= span <= 405) or d_end > as_of_day:
                    continue
                key = (end_s, unit_key)
                prev = best.get(key)
                # Prefer higher-priority concept tag, then latest filing date for restatements.
                if prev is None or priority < prev[0] or (priority == prev[0] and filed_s > prev[1]):
                    best[key] = (priority, filed_s, val, f'{taxonomy}:{tag}')
    return {k: (v[1], v[2], v[3]) for k, v in best.items()}


def fetch_sec_edgar_financials(symbol, *, fetcher=None, as_of=None, sleep=None):
    """Fetch official annual 10-K/20-F financials from SEC EDGAR companyfacts."""
    sym = canonical(symbol, 'USD')
    mapping = _sec_ticker_map(fetcher=fetcher, sleep=sleep)
    cik = mapping.get(sym)
    if cik is None and '-' in sym:
        cik = mapping.get(sym.replace('-', '.'))
    if cik is None and '.' in sym:
        cik = mapping.get(sym.replace('.', '-'))
    if cik is None:
        raise ValueError('SEC EDGAR未找到该美股CIK：' + sym)
    url = SEC_FACTS_URL.format(cik=cik)
    if fetcher is not None:
        raw = retry_with_backoff(lambda: fetcher(url), sleep=sleep)
    else:
        raw = _http_get(url, headers={'User-Agent': SEC_USER_AGENT}, timeout=15, max_bytes=20_000_000, sleep=sleep)
    payload = raw if isinstance(raw, dict) else json.loads(raw)
    facts = payload.get('facts') if isinstance(payload, dict) else None
    if not isinstance(facts, dict):
        raise ValueError('SEC EDGAR companyfacts 结构无效')

    as_of_day = _now(as_of).date()
    reports = {}
    for field, concepts in _SEC_CONCEPTS.items():
        extracted = _sec_annual_facts(facts, concepts, as_of_day)
        for (end_iso, curr), (filed_iso, val, tag) in extracted.items():
            rep = reports.setdefault((end_iso, curr), dict(
                period_end=end_iso,
                period_type='annual',
                currency=curr,
                unit='currency_units',
                capital_expenditure_convention='outflow_positive',
                source=SEC_EDGAR_SOURCE,
                source_url=url,
                published_at=filed_iso or end_iso,
                field_evidence={},
            ))
            if filed_iso and filed_iso > rep['published_at']:
                rep['published_at'] = filed_iso
            # SEC PaymentsToAcquire* are normally positive cash outflows; normalize sign explicitly.
            stored_val = abs(val) if field == 'capital_expenditure' else val
            rep[field] = stored_val
            rep['field_evidence'][field] = dict(
                value=stored_val,
                period_end=end_iso,
                period_type='annual',
                currency=curr,
                unit='currency_units',
                published_at=filed_iso or end_iso,
                source=SEC_EDGAR_SOURCE,
                source_url=url,
                provider_field=tag,
                capital_expenditure_convention='outflow_positive' if field == 'capital_expenditure' else None,
            )

    values = sorted(
        (r for r in reports.values() if any(k in r for k in ('revenue', 'net_income', 'operating_cash_flow', 'capital_expenditure'))),
        key=lambda r: (r['period_end'], r['currency']),
        reverse=True,
    )[:6]
    if not values:
        raise ValueError('SEC EDGAR未提取到有效年度财报：' + sym)
    for rep in values:
        rep['complete'] = all(k in rep for k in ('revenue', 'net_income', 'operating_cash_flow', 'capital_expenditure'))
    currencies = {r['currency'] for r in values}
    fetched_at = datetime.now(TZ).isoformat(timespec='seconds')
    return dict(
        symbol=sym,
        currency='USD',
        security_type='EQUITY',
        financials=dict(
            currency=next(iter(currencies)) if len(currencies) == 1 else None,
            reports=values,
            latest=values[0],
            source=SEC_EDGAR_SOURCE,
            source_url=url,
            note='年度财报取自 SEC EDGAR 官方 XBRL 10-K/20-F 归档，按原始报表币种列示。',
        ),
        source_attempts=[dict(
            module='financials',
            label='年度财务报表',
            provider=SEC_EDGAR_SOURCE,
            source_url=url,
            status='available',
            via='direct',
            data_as_of=values[0]['period_end'],
            fetched_at=fetched_at,
            reason='',
            detail=f'CIK {cik:010d}，取得 {len(values)} 期年度报表',
        )],
        errors=[],
        coverage={'financials': True},
    )
