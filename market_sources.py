"""Compute index PE percentiles directly from public CSI observations.

The adapter reads original index data only. It does not import third-party
rankings, scores, weather models or reference snapshots.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import copy
import hashlib
import json
import math
import re
import urllib.parse

TZ = timezone(timedelta(hours=8))
MAX_BYTES = 8_000_000
STALE_DAYS = 7
SOURCE_VERSION = 'public-market-v3'
CSI_BASE = 'https://www.csindex.com.cn/csindex-home/perf/indexCsiDsPe'
INDEXES = (('000300', '沪深300'), ('000905', '中证500'), ('000922', '中证红利'))


def _today():
    return datetime.now(TZ).date()


def _date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and re.fullmatch(r'\d{8}', value):
        return datetime.strptime(value, '%Y%m%d').date()
    return date.fromisoformat(str(value))


def _year_ago(day, years):
    try:
        return day.replace(year=day.year-years)
    except ValueError:
        return day.replace(year=day.year-years, day=28)


def _number(value, minimum=None, maximum=None):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (ValueError, TypeError):
        return None
    if not math.isfinite(number) or (minimum is not None and number < minimum) or (maximum is not None and number > maximum):
        return None
    return number


def _read(fetcher, url):
    text = fetcher(url)
    if not isinstance(text, str):
        raise ValueError('公开来源未返回文本')
    if len(text.encode('utf-8')) > MAX_BYTES:
        raise ValueError('公开来源超过8MB读取上限')
    return text, hashlib.sha256(text.encode('utf-8')).hexdigest()


def _stale(day, at):
    try:
        return (at-_date(day)).days > STALE_DAYS
    except (ValueError, TypeError):
        return True


def _window(points, years):
    end = points[-1][0]
    target = _year_ago(end, years)
    rows = [(day, pe) for day, pe in points if target <= day <= end]
    count = len(rows)
    start = rows[0][0] if rows else None
    span = (end-start).days if start else None
    expected_span = (end-target).days
    complete = bool(start and count >= 200*years and abs(span-expected_span) <= 14)
    complete = complete and all(sum(_year_ago(end, offset+1) < day <= _year_ago(end, offset)
                                   for day, _ in rows) >= 200 for offset in range(years))
    value = points[-1][1]
    percentile = round(sum(pe <= value for _, pe in rows)/count*100, 2) if complete else None
    return dict(percentile=percentile, sample_count=count, start=start.isoformat() if start else None,
                end=end.isoformat(), target_start=target.isoformat(), years=years, complete=complete,
                gap=None if complete else '可用观测数量或跨度不足完整窗口，未补齐历史')


def _parse_csi(text, code, name, at, url, checked_at, content_hash):
    raw = json.loads(text)
    if not isinstance(raw, dict) or raw.get('success') is False or str(raw.get('code')) not in ('200', '0'):
        raise ValueError('中证估值接口未返回成功状态')
    records = raw.get('data')
    if not isinstance(records, list):
        raise ValueError('中证估值接口缺少历史记录')
    points = {}
    cutoff = _year_ago(at, 6)
    discarded = 0
    for row in records:
        if not isinstance(row, dict):
            discarded += 1
            continue
        if row.get('indexCode') is not None and str(row['indexCode']) != code:
            raise ValueError('中证历史记录指数代码不匹配')
        if row.get('indexName') and str(row['indexName']).strip() not in (name, name+'指数'):
            raise ValueError('中证历史记录指数名称不匹配')
        try:
            day = _date(row.get('tradeDate'))
        except (ValueError, TypeError):
            discarded += 1
            continue
        pe = _number(row.get('peg'), minimum=0)
        if day > at or day < cutoff or pe is None or pe <= 0:
            discarded += 1
            continue
        if day in points and abs(points[day]-pe) > 1e-10:
            raise ValueError('同一中证交易日PE存在冲突')
        points[day] = pe
    if not points:
        raise ValueError('没有正值、有限且日期有效的中证PE记录')
    values = sorted(points.items())
    observed = values[-1][0].isoformat()
    return dict(code=code, name=name, available=True, metric='pe', value=values[-1][1],
                as_of=observed, sample_count=len(values), source='中证指数官网', source_url=url,
                checked_at=checked_at, hash=content_hash, stale=_stale(observed, at), error='',
                windows={str(years)+'y': _window(values, years) for years in (1, 3, 5)},
                discarded_rows=discarded,
                note='中证官网PE；盈利计算口径待核验。日期沿用来源标签，部分休市日可能沿用读数。分位越低表示窗口内相对低估值，不是买入信号。',
                method='正有限PE的经验分位＝完整窗口内PE≤当前PE的来源日期样本比例×100；每年至少200个观测，跨度容差14日；未将来源日期标签认定为已核验交易日。',
                provenance=dict(kind='direct_public_source', publisher='中证指数有限公司',
                                field='data[].peg', date_field='data[].tradeDate', url=url,
                                content_sha256=content_hash, calculated_by='JieFolio'))


def _valid_date(value, at):
    try:
        day = _date(value)
        return day.isoformat() if day <= at else None
    except (ValueError, TypeError):
        return None


def _empty_valuation(code, name, url, checked_at, error):
    return dict(code=code, name=name, available=False, metric='pe', value=None, as_of=None,
                sample_count=None, source='中证指数官网', source_url=url, checked_at=checked_at,
                hash=None, stale=True, error=error,
                windows={str(years)+'y': dict(percentile=None, sample_count=None, start=None, end=None,
                                             complete=False, gap='来源暂不可用') for years in (1, 3, 5)},
                provenance=dict(kind='direct_public_source', publisher='中证指数有限公司', url=url))


def refresh(previous=None, fetcher=None, as_of=None):
    if fetcher is None:
        from bond_fund_data import fetch_text
        fetcher = fetch_text
    at = _date(as_of) if as_of is not None else _today()
    if at > _today():
        raise ValueError('市场资料截止日不能在未来')
    checked_at = datetime.now(TZ).isoformat(timespec='seconds')
    previous = previous if isinstance(previous, dict) else {}
    old_valuations = {value.get('code'): value for value in previous.get('valuations', []) if isinstance(value, dict)}
    valuations, sources = [], []
    for code, name in INDEXES:
        query = urllib.parse.urlencode(dict(indexCode=code, startDate=_year_ago(at, 6).strftime('%Y%m%d'), endDate=at.strftime('%Y%m%d')))
        url = CSI_BASE+'?'+query
        try:
            text, content_hash = _read(fetcher, url)
            value = _parse_csi(text, code, name, at, url, checked_at, content_hash)
        except Exception as exc:
            error = str(exc)[:220]
            old = old_valuations.get(code)
            if old and _number(old.get('value'), 0) and _valid_date(old.get('as_of'), at):
                value = copy.deepcopy(old)
                value.update(stale=True, error='本次更新失败，保留上次资料：'+error, checked_at=checked_at,
                             attempted_source_url=url, available=True)
            else:
                value = _empty_valuation(code, name, url, checked_at, error)
        valuations.append(value)
        sources.append(dict(id='csi_'+code, name='中证指数官网 · '+name, status='stale' if value['stale'] and value['available'] else 'available' if value['available'] else 'unavailable',
                            source_url=value['source_url'], as_of=value.get('as_of'), checked_at=checked_at,
                            hash=value.get('hash'), error=value.get('error'), credentials_required=False,
                            provenance=value.get('provenance')))
    sources.extend([
        dict(id='danjuan', name='雪球基金指数估值', status='unavailable', source_url='https://danjuanfunds.com/djapi/index_eva/',
             as_of=None, checked_at=checked_at, hash=None, error='当前未接入该数据源，暂无可展示的直接采集结果。', credentials_required=False),
        dict(id='lixinger', name='理杏仁指数基本面', status='requires_credentials', source_url='https://open.lixinger.com/api/cn/index/fundamental',
             as_of=None, checked_at=checked_at, hash=None, error='需要用户自己的API凭据；当前未配置、未发起请求。', credentials_required=True),
    ])
    return dict(valuations=valuations, sources=sources, updated_at=checked_at, source_version=SOURCE_VERSION,
                as_of=at.isoformat(), method='直接采集中证官网PE原始观测，自算1／3／5年历史分位；不合成买卖信号。')
