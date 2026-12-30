"""Dated actual-fund holdings from allowlisted official issuer JSON feeds.

Published weights are never silently rescaled. Cash, derivatives, unknown
identities and unsupported signed positions remain explicit coverage gaps.
"""
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from html import unescape
import json
import math
import re
import ssl
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


FUNDS = {
    'VOO': dict(provider='Vanguard',
        url='https://investor.vanguard.com/irr/funds/profile/VOO-AdditionalFundData',
        identity_url='https://investor.vanguard.com/investment-products/etfs/profile/voo'),
    'QQQ': dict(provider='Invesco', cusip='46090E103',
        url='https://dng-api.invesco.com/cache/v1/accounts/en_US/shareclasses/46090E103/holdings/fund?idType=cusip&productType=ETF',
        identity_url='https://www.invesco.com/us/en/financial-products/etfs/invesco-qqq-trust-series-1.html'),
    'QQQM': dict(provider='Invesco', cusip='46138G649',
        url='https://dng-api.invesco.com/cache/v1/accounts/en_US/shareclasses/46138G649/holdings/fund?idType=cusip&productType=ETF',
        identity_url='https://www.invesco.com/us/en/financial-products/etfs/invesco-nasdaq-100-etf.html'),
}
MAX_BYTES = 8_000_000
MAX_HOLDINGS = 10000
MAX_AGE_DAYS = 120


def _symbol(value):
    if not isinstance(value, str):
        raise ValueError('基金代码无效')
    value = value.strip().upper()
    if value.startswith('US.'):
        value = value[3:]
    if value.endswith('.US'):
        value = value[:-3]
    if value not in FUNDS:
        raise ValueError('尚未接入该基金的官方实际持仓快照')
    return value


def supports(symbol):
    try:
        _symbol(symbol)
        return True
    except ValueError:
        return False


def _today(as_of=None):
    if isinstance(as_of, datetime):
        if as_of.tzinfo is None:
            raise ValueError('核验时刻必须带时区')
        return as_of.date()
    if isinstance(as_of, date):
        return as_of
    if isinstance(as_of, str):
        return date.fromisoformat(as_of)
    if as_of is None:
        return datetime.now(timezone.utc).date()
    raise ValueError('核验日期无效')


def _day(value):
    if not isinstance(value, str):
        raise ValueError('官方快照日期缺失')
    try:
        if re.fullmatch(r'\d{2}/\d{2}/\d{4}', value):
            return datetime.strptime(value, '%m/%d/%Y').date()
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}(?:T[^\s]+)?', value):
            return date.fromisoformat(value[:10])
    except ValueError:
        pass
    raise ValueError('官方快照日期无效')


def _text(value, limit=300):
    if not isinstance(value, str):
        return None
    value = re.sub(r'\s+', ' ', re.sub(r'<[^>]*>', '', unescape(value))).strip()
    return value[:limit] or None


def _fetch(url):
    if url not in {fund['url'] for fund in FUNDS.values()}:
        raise ValueError('不支持的官方持仓来源地址')
    context = ssl.create_default_context()
    try:
        import certifi
        context = ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        pass
    request = Request(url, headers={'User-Agent': 'JieFolio/1.0 public-fund-research',
        'Accept': 'application/json'})
    with urlopen(request, timeout=18, context=context) as response:
        if response.geturl() != url:
            raise ValueError('官方持仓接口发生未核验的重定向')
        raw = response.read(MAX_BYTES+1)
    if len(raw) > MAX_BYTES:
        raise ValueError('官方持仓快照超过读取上限')
    return json.loads(raw)


def _json(payload):
    if isinstance(payload, (str, bytes)):
        payload = json.loads(payload)
    if not isinstance(payload, dict):
        raise ValueError('官方持仓快照结构无效')
    return payload


def _percent(value, *, needs_percent=False):
    """Return published fraction and its last-digit rounding uncertainty."""
    if isinstance(value, bool) or value is None:
        return None, None
    raw = str(value).strip()
    if needs_percent and not raw.endswith('%'):
        return None, None
    raw = raw.removesuffix('%').replace(',', '')
    if not re.fullmatch(r'-?\d+(?:\.\d+)?(?:[eE][+-]?\d{1,3})?', raw):
        return None, None
    try:
        number = Decimal(raw)
        if not number.is_finite():
            return None, None
        decimals = max(0, -number.as_tuple().exponent)
        # Numeric JSON drops trailing zeroes. A whole number must not imply
        # +/-0.5 percentage point uncertainty when the table prints 2dp.
        unit = Decimal(10) ** -max(decimals, 2) / 100
        fraction, bound = float(number/100), float(unit/2)
        if not math.isfinite(fraction) or not math.isfinite(bound) or (number and fraction == 0):
            return None, None
        return fraction, bound
    except (InvalidOperation, OverflowError):
        return None, None


def _stock_symbol(value):
    value = _text(value, 35)
    if not value or value.lower() in ('n/a', 'na', 'none', '-'):
        return None
    value = value.upper().replace('/', '-')
    return value if re.fullmatch(r'[A-Z][A-Z0-9.-]{0,14}', value) else None


def _cusip(value):
    value = value.upper() if isinstance(value, str) else ''
    return value if re.fullmatch(r'[A-Z0-9]{9}', value) and value != '000000000' else None


def _position(*, raw, name, security, stock, kind, currency, weight, bound,
              cusip=None, sector=None, source_url=None, as_of=None):
    valid = weight is not None and 0 <= weight <= 1
    holding = dict(name=name or '未标明持仓名称', symbol=stock if kind == 'stock' else None,
        currency=currency, issuer_id='CUSIP6:'+cusip[:6] if kind == 'stock' and cusip else None,
        security_id='CUSIP:'+cusip if cusip else security,
        kind=kind, security_type=raw, weight=weight if valid else None,
        published_weight=weight, weight_error_bound=bound,
        source_url=source_url, as_of=as_of)
    if sector and kind == 'stock':
        # Holdings dates do not certify a classification's own effective date.
        holding.update(sector=sector, sector_source=source_url, sector_as_of=None)
    return holding


def _vanguard(payload, symbol, result):
    historical = payload.get('historicalPrice')
    if not isinstance(historical, dict) or historical.get('ticker') != symbol:
        raise ValueError('Vanguard快照基金身份不匹配')
    detail = payload.get('holdingDetails')
    if not isinstance(detail, dict) or not isinstance(detail.get('equityHoldings'), list):
        raise ValueError('Vanguard未返回实际基金持仓列表')
    day = _day(detail.get('asOfDate')).isoformat()
    result['as_of'] = day
    # All holding arrays are parsed, including reserves and derivatives. The
    # separate portfolio-composition basket is never used as fund holdings.
    arrays = [(key, rows) for key, rows in detail.items() if key.endswith('Holdings')]
    if any(not isinstance(rows, list) for _, rows in arrays):
        raise ValueError('Vanguard持仓分类结构无效')
    positions = []
    for key, rows in arrays:
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError('Vanguard持仓记录无效')
            security_type = row.get('securityType')
            kind = 'stock' if key == 'equityHoldings' and security_type in ('EQ.STOCK', 'EQ.REIT') else (
                'cash' if security_type in ('MM.CASH', 'CRNY') else
                'derivative' if key == 'derivativeHoldings' else 'unknown')
            weight, bound = _percent(row.get('marketValuePercentage'), needs_percent=True)
            cusip = _cusip(row.get('cusip'))
            positions.append(_position(raw=security_type, name=_text(row.get('securityLongDescription')),
                security=_text(row.get('securityId')), stock=_stock_symbol(row.get('ticker')),
                kind=kind, currency='USD', weight=weight, bound=bound, cusip=cusip,
                source_url=result['source_url'], as_of=day))
    result.update(holdings=positions, verified_complete_universe=True,
        fund_identity=dict(ticker=symbol, verified_by='official_response_ticker',
            source_url=FUNDS[symbol]['identity_url']))


def _invesco(payload, symbol, result):
    expected = FUNDS[symbol]['cusip']
    # The immutable CUSIP route is bound to an actual ETF, checked against
    # its official product page. Any returned explicit identity must agree.
    if payload.get('cusip') != expected:
        raise ValueError('Invesco快照缺少匹配的基金CUSIP')
    for key in ('cusip', 'shareClassCusip', 'shareclassCusip'):
        if payload.get(key) is not None and payload[key] != expected:
            raise ValueError('Invesco快照CUSIP身份不匹配')
    for key in ('ticker', 'fundTicker', 'shareClassTicker'):
        if payload.get(key) is not None and str(payload[key]).upper() != symbol:
            raise ValueError('Invesco快照基金代码不匹配')
    rows = payload.get('holdings')
    if not isinstance(rows, list):
        raise ValueError('Invesco未返回实际基金持仓列表')
    if payload.get('hasMore') is True or payload.get('nextPage'):
        raise ValueError('Invesco持仓仍有后续分页，未声称完整')
    for key in ('totalCount', 'totalRecords', 'totalNumberOfHoldings'):
        if payload.get(key) is not None and (isinstance(payload[key], bool)
                or not isinstance(payload[key], int) or payload[key] != len(rows)):
            raise ValueError('Invesco持仓总条数不匹配')
    day = _day(payload.get('effectiveBusinessDate') or payload.get('effectiveDate')).isoformat()
    result['as_of'] = day
    positions = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('Invesco持仓记录无效')
        security_type = _text(row.get('securityTypeName')) or ''
        if re.search(r'cash|currency|money market', security_type, re.I):
            kind = 'cash'
        elif re.search(r'future|swap|option|forward', security_type, re.I):
            kind = 'derivative'
        elif re.fullmatch(r'(?:Common Stocks?|Equity|Ordinary Shares?|REIT|American Depository Receipt(?: - NY)?)', security_type, re.I):
            kind = 'stock'
        else:
            kind = 'unknown'
        local = _text(row.get('localCurrencyName'))
        explicit_currency = row.get('currency')
        currency = explicit_currency if isinstance(explicit_currency, str) and re.fullmatch(r'[A-Z]{3}', explicit_currency) else None
        if local:
            local_usd = bool(re.fullmatch(r'US Dollars?|USD|U\.S\. Dollars?', local, re.I))
            currency = 'USD' if local_usd and currency in (None, 'USD') else None
        if currency != 'USD':
            kind = 'unknown' if kind == 'stock' else kind
        weight, bound = _percent(row.get('percentageOfTotalNetAssets'))
        positions.append(_position(raw=security_type, name=_text(row.get('issuerName')),
            security=_text(row.get('cusip')), stock=_stock_symbol(row.get('ticker')),
            kind=kind, currency=currency, weight=weight, bound=bound,
            cusip=_cusip(row.get('cusip')), sector=_text(row.get('sectorName')),
            source_url=result['source_url'], as_of=day))
    result.update(holdings=positions, verified_complete_universe=True,
        fund_identity=dict(ticker=symbol, cusip=expected, verified_by='official_cusip_endpoint',
            source_url=FUNDS[symbol]['identity_url']))


def _finish(result, today):
    rows = result['holdings']
    if not 1 <= len(rows) <= MAX_HOLDINGS:
        raise ValueError('官方持仓记录数量无效')
    day = _day(result['as_of'])
    age = (today-day).days
    if age < 0:
        raise ValueError('官方持仓日期在未来')
    result['age_days'] = age
    if age > MAX_AGE_DAYS:
        result['errors'].append('官方持仓快照超过120天，未当作当前穿透证据')
    seen = set()
    for row in rows:
        # An Invesco future and its offsetting synthetic-cash leg share the
        # contract id but are distinct actual reported positions.
        key = (row.get('security_id'), row.get('security_type')) if row.get('security_id') else None
        if key and key in seen:
            raise ValueError('官方持仓证券标识重复，未合并可能冲突的记录')
        if key:
            seen.add(key)
    published = [r['published_weight'] for r in rows if r['published_weight'] is not None]
    total = sum(published)
    bound = sum(r['weight_error_bound'] or 0 for r in rows)
    known = sum(r['weight'] for r in rows if r['kind'] == 'stock' and r['symbol'] and r['weight'] is not None)
    known_lower = sum(max(0.0, r['weight']-(r['weight_error_bound'] or 0)) for r in rows
        if r['kind'] == 'stock' and r['symbol'] and r['weight'] is not None)
    unresolved = any(r['weight'] is None for r in rows)
    result.update(published_weight_sum=total, rounding_error_bound=bound,
        weight_rounding_unit=max((2*(r['weight_error_bound'] or 0) for r in rows), default=0),
        published_stock_weight_sum=known, coverage=max(0.0, min(1.0, known_lower)),
        normalized=False, normalization_factor=None,
        complete=bool(age <= MAX_AGE_DAYS and not unresolved and 0.99 <= total <= 1.01
            and abs(total-1) <= bound+1e-10),
        status='available' if age <= MAX_AGE_DAYS else 'stale')
    if unresolved:
        result['errors'].append('含缺失权重或不支持的有符号头寸，未将股票子集归一为完整基金')
    if not 0.99 <= total <= 1.01 or abs(total-1) > bound+1e-10:
        result['errors'].append('已发布持仓权重合计未在可核验舍入范围内达到100%')
    # Keep the reported fractions unchanged even for complete rounded files;
    # consumers can use explicit uncertainty rather than inventing weights.
    return result


def fetch_snapshot(symbol, fetcher=None, as_of=None):
    result = dict(symbol=str(symbol or '').upper(), currency='USD', as_of=None,
        source=None, source_url=None, official=False, holdings=[], coverage=0.0,
        complete=False, verified_complete_universe=False, weight_basis='fund_net_assets',
        errors=[], status='unavailable')
    try:
        symbol = _symbol(symbol)
        fund = FUNDS[symbol]
        result.update(symbol=symbol, source=fund['provider']+'官方实际基金持仓',
            source_url=fund['url'], official=True,
            fetched_at=datetime.now(timezone.utc).isoformat(timespec='seconds'))
        payload = _json((fetcher or _fetch)(fund['url']))
        (_vanguard if symbol == 'VOO' else _invesco)(payload, symbol, result)
        return _finish(result, _today(as_of))
    except Exception as exc:
        result.update(complete=False, verified_complete_universe=False, status='failed', holdings=[], coverage=0.0)
        result['errors'].append(str(exc)[:250])
        return result
