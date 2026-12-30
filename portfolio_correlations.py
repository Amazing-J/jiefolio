"""Pure pairwise correlations of proven Yahoo cash/split-adjusted returns.

Prices and currencies never get mixed or inferred. No optimizer, network,
credential access, or whole-portfolio covariance estimate is involved.
"""
from datetime import date, datetime, timedelta, timezone
import math
import re
from urllib.parse import unquote, urlsplit


MIN_RETURNS = 200
MAX_PRICES = 520
MAX_GAP_DAYS = 14
MAX_AGE_DAYS = 10
ADJUSTMENT = 'cash_and_split_adjusted'


def _day(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(value[:10]) if isinstance(value, str) else None
    except ValueError:
        return None


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _symbol(value, currency):
    if not isinstance(value, str):
        return None
    value = value.strip().upper()
    if value.startswith('US.'):
        value = value[3:]
    elif value.startswith(('SH.', 'SZ.')):
        value = value[3:]+('.SS' if value.startswith('SH.') else '.SZ')
    elif value.startswith('HK.'):
        value = value[3:]+'.HK'
    if value.endswith('.SH'):
        value = value[:-3]+'.SS'
    if re.fullmatch(r'\d+\.HK', value):
        value = str(int(value[:-3])).zfill(4)+'.HK'
    if currency == 'USD' and re.fullmatch(r'[A-Z]{1,5}\.[AB]', value):
        value = value.replace('.', '-')
    if currency == 'CNY' and re.fullmatch(r'\d{6}', value):
        if value.startswith('6'):
            value += '.SS'
        elif value.startswith(('0', '3')):
            value += '.SZ'
    return value if re.fullmatch(r'[A-Z0-9^=._-]{1,35}', value) else None


def _lookup(research, symbol, currency):
    if not isinstance(research, dict):
        return None
    for key in ((symbol, currency), symbol+'|'+currency, symbol):
        value = research.get(key)
        if isinstance(value, dict):
            return value
    return None


def _series(symbol, currency, data, at):
    if not isinstance(data, dict) or data.get('symbol') != symbol or data.get('currency') != currency:
        return None, '缺少精确证券身份与币种匹配的当前用户研究。'
    meta = data.get('history_meta')
    if not isinstance(meta, dict) or meta.get('adjustment') != ADJUSTMENT:
        return None, '缺少已核验的现金分红及拆股调整口径；未使用未复权日线。'
    source, url = meta.get('source'), meta.get('source_url') or data.get('history_source_url')
    try:
        parsed = urlsplit(url) if isinstance(url, str) else None
    except ValueError:
        parsed = None
    if (not isinstance(source, str) or not source.strip() or not parsed
            or parsed.scheme != 'https' or parsed.hostname not in ('query1.finance.yahoo.com', 'query2.finance.yahoo.com')
            or parsed.username or parsed.password or not parsed.path.startswith('/v8/finance/chart/')
            or _symbol(unquote(parsed.path.removeprefix('/v8/finance/chart/')), currency) != symbol
            or any(c.isspace() for c in url) or meta.get('currency') != currency):
        return None, '调整日线来源、原始链接或币种证明不足。'
    raw = data.get('history')
    if not isinstance(raw, list):
        return None, '尚无调整日线序列。'
    values = {}
    for row in raw:
        if not isinstance(row, dict):
            return None, '调整日线记录结构无效。'
        day, value = _day(row.get('date')), _number(row.get('adjusted_close'))
        if (not day or row.get('date') != day.isoformat() or day > at or value is None or value <= 0
                or day in values):
            return None, '调整日线存在无效价格、日期或重复记录。'
        values[day] = value
    cutoff = at-timedelta(days=3*366)
    prices = sorted((day, value) for day, value in values.items() if day >= cutoff)[-MAX_PRICES:]
    if len(prices) < MIN_RETURNS+1:
        return None, '不足201个调整价格，不能形成200个匹配回报区间。'
    end = prices[-1][0]
    if meta.get('as_of') != end.isoformat() or not 0 <= (at-end).days <= MAX_AGE_DAYS:
        return None, '调整日线资料日期不匹配或最近收盘超过10日。'
    returns = {}
    for (previous, old), (day, current) in zip(prices, prices[1:]):
        if (day-previous).days > MAX_GAP_DAYS:
            return None, '调整日线存在超过14日的价格缺口。'
        value = current/old-1
        if not math.isfinite(value):
            return None, '调整回报不是有限数值。'
        returns[(previous, day)] = value
    return dict(symbol=symbol, currency=currency, source=source.strip(), source_url=url,
                as_of=end.isoformat(), returns=returns), None


def _pearson(left, right):
    count = len(left)
    sa, sb = max(map(abs, left)), max(map(abs, right))
    if not sa or not sb:
        return None
    # Correlation is scale-invariant. Scale first so extreme finite returns
    # cannot overflow fsum, squared deviations, or the covariance product.
    left, right = [x/sa for x in left], [x/sb for x in right]
    ma, mb = math.fsum(left)/count, math.fsum(right)/count
    a, b = [x-ma for x in left], [x-mb for x in right]
    aa, bb = math.fsum(x*x for x in a), math.fsum(x*x for x in b)
    if aa <= count*1e-24 or bb <= count*1e-24:
        return None
    result = math.fsum(x*y for x, y in zip(a, b))/math.sqrt(aa*bb)
    return max(-1.0, min(1.0, result)) if math.isfinite(result) else None


def build(state, research=None, as_of=None):
    state = state if isinstance(state, dict) else {}
    at = _day(as_of or state.get('as_of')) or datetime.now(timezone(timedelta(hours=8))).date()
    identities = set()
    excluded, valid = [], []
    for position in state.get('positions', []):
        if not isinstance(position, dict) or position.get('asset_class') != 'equity' or not position.get('include_allocation', True):
            continue
        amount = _number(position.get('base_value'))
        if amount is None or amount <= 0:
            continue
        currency = position.get('currency')
        symbol = _symbol(position.get('quote_symbol') or position.get('symbol'), currency)
        key = (symbol, currency)
        if key in identities:
            continue
        identities.add(key)
        series, reason = _series(symbol, currency, _lookup(research, symbol, currency), at) if symbol and isinstance(currency, str) else (None, '缺少明确证券代码或报价币种。')
        if series:
            valid.append(series)
        else:
            excluded.append(dict(symbol=symbol, currency=currency, reason=reason))
    pairs = []
    for index, a in enumerate(valid):
        for b in valid[index+1:]:
            pair = dict(symbols=[a['symbol'], b['symbol']], currencies=[a['currency'], b['currency']],
                        currency=a['currency'] if a['currency'] == b['currency'] else None,
                        source=a['source'] if a['source'] == b['source'] else None,
                        source_urls=[a['source_url'], b['source_url']], status='missing', value=None,
                        observations=0, start=None, end=None)
            if a['currency'] != b['currency'] or a['source'] != b['source']:
                pair['reason'] = '报价币种或调整日线提供者不同，未推测汇率回报或跨来源口径。'
            else:
                intervals = sorted(set(a['returns']) & set(b['returns']))
                pair['observations'] = len(intervals)
                if len(intervals) < MIN_RETURNS:
                    pair['reason'] = '不足200个起止日期均一致的调整回报区间。'
                elif any((later[1]-earlier[1]).days > MAX_GAP_DAYS for earlier, later in zip(intervals, intervals[1:])):
                    pair['reason'] = '共同回报区间存在超过14日的缺口。'
                elif (at-intervals[-1][1]).days > MAX_AGE_DAYS:
                    pair['reason'] = '共同回报区间末日超过10日。'
                else:
                    value = _pearson([a['returns'][key] for key in intervals], [b['returns'][key] for key in intervals])
                    pair.update(start=intervals[0][0].isoformat(), end=intervals[-1][1].isoformat())
                    if value is None:
                        pair['reason'] = '至少一个序列的回报方差为零或接近零，相关系数未定义。'
                    else:
                        pair.update(status='available', value=value, reason='同币种、同来源且现金分红及拆股调整的匹配区间Pearson相关性。')
            pairs.append(pair)
    calculated = sum(pair['status'] == 'available' for pair in pairs)
    return dict(status='available' if calculated else 'missing', pairs=pairs, excluded=excluded,
                coverage=dict(instruments=len(identities), eligible=len(valid), pairs=len(pairs), calculated_pairs=calculated),
                reason='只描述历史共同波动，不代表未来分散效果或资产配置建议。' if calculated else '尚无满足同币种、同来源、明确调整口径与200个匹配回报区间的证券对。',
                method='Pearson相关性；逐一匹配(前收盘日,本收盘日)，最多520个价格，最长约3年；不计算整个组合协方差或优化权重。')
