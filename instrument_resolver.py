"""Read-only identification for minimal stock/fund holding entry.

Only public instrument codes are sent to fixed metadata endpoints. Account,
quantity, cost and balances never leave the ledger through this module. Nothing
here creates a position or changes a fund's recorded shares.
"""
from __future__ import annotations

from datetime import date
import html
import math
import re
import threading
import time
import urllib.parse

from connectors import canonical, futu_code, market_currency, today


class ResolutionError(ValueError):
    def __init__(self, message, *, entry_hint=None):
        super().__init__(message)
        self.entry_hint = entry_hint


_fund_metadata_cache = {}
_metadata_lock = threading.Lock()


def _text(value, name='产品名称', maximum=160):
    if not isinstance(value, str):
        raise ResolutionError(name + '缺失')
    value = html.unescape(re.sub(r'<[^>]*>', '', value)).strip()
    if not value or len(value) > maximum or any(ord(c) < 32 for c in value):
        raise ResolutionError(name + '无效')
    return value


def _quote(store, kind, symbol, currency):
    # Lazy imports avoid the app -> resolver -> app import cycle.
    from app import fund_quote, yahoo_quote
    try:
        result = store.integrations.quote(kind, symbol, fund_quote if kind == 'fund' else yahoo_quote)
        price, dt, actual_currency, source = result
        if type(price) not in (int, float) or not math.isfinite(price) or not 0 < price <= 1e15:
            raise ValueError()
        quoted = date.fromisoformat(str(dt))
        age = (date.fromisoformat(today()) - quoted).days
        if age < 0:
            raise ResolutionError('数据日期在未来，未创建持仓')
        if age > (10 if kind == 'fund' else 7):
            raise ResolutionError('最新可得净值/行情日期较旧，请核对数据源后再录入；原持仓未改动')
        if actual_currency != currency:
            raise ResolutionError('报价币种与识别份额不符，未创建持仓')
        return float(price), quoted.isoformat(), _text(str(source), '行情来源', 300)
    except ResolutionError:
        raise
    except Exception:
        raise ResolutionError('未取得可用的正式净值/行情，请检查代码、份额类别和已配置的数据源；原持仓未改动') from None


def _stock_candidates(code, market=None):
    code = _text(code, '证券代码', 35).upper()
    aliases = {'USD': 'US', 'HKD': 'HK', 'SS': 'SH'}
    market = aliases.get(str(market).upper(), str(market).upper()) if market else None
    if market not in (None, 'US', 'HK', 'SH', 'SZ'):
        raise ResolutionError('请选择美股、港股、沪市或深市')
    explicit = None
    if re.fullmatch(r'(US|HK|SH|SZ)\.[A-Z0-9.\-]+', code):
        explicit, code = code.split('.', 1)
    elif re.fullmatch(r'[0-9]{4,6}\.(HK|SS|SH|SZ)', code):
        code, explicit = code.rsplit('.', 1)
        explicit = 'SH' if explicit == 'SS' else explicit
    if explicit and market and explicit != market:
        raise ResolutionError('所选市场与代码后缀不符，请核对')
    market = explicit or market
    if market == 'HK' or (not market and re.fullmatch(r'[0-9]{4,5}', code)):
        if not re.fullmatch(r'[0-9]{4,5}', code) or int(code) == 0:
            raise ResolutionError('港股代码需为4至5位数字')
        return [str(int(code)).zfill(4) + '.HK']
    if market in ('SH', 'SZ'):
        if not re.fullmatch(r'[0-9]{6}', code):
            raise ResolutionError('沪深上市证券代码需为6位数字')
        return [code + ('.SS' if market == 'SH' else '.SZ')]
    if not market and re.fullmatch(r'[0-9]{6}', code):
        # Resolve both exchanges using actual security metadata. Do not classify
        # a number as a stock, ETF or OTC fund based only on its prefix.
        return [code + '.SS', code + '.SZ']
    if not re.fullmatch(r'[A-Z][A-Z0-9\-]{0,14}', code):
        raise ResolutionError('请输入证券代码，例如 VOO、9990.HK 或600519；名称不能唯一确定交易市场')
    return [code]


def _stock_metadata(store, candidates):
    with store.db() as db:
        source = store.get_settings(db).get('stock_source', 'yahoo')
    if source == 'futu':
        sdk, ctx = store.integrations.futu(), store.integrations.futu_context()
        try:
            try:
                rows = store.integrations.futu_rows(ctx.get_stock_basicinfo(
                    sdk.Market.HK, code_list=[futu_code(code) for code in candidates]))
            except Exception:
                if len(candidates) == 1:
                    raise
                # OpenD may reject a whole batch when one exchange-qualified
                # candidate does not exist. Stay on the same authorized source
                # and query each explicit candidate; never guess an exchange or
                # switch to a different provider after failure.
                rows = []
                for candidate in candidates:
                    try:
                        single = store.integrations.futu_rows(ctx.get_stock_basicinfo(
                            sdk.Market.HK, code_list=[futu_code(candidate)]))
                    except Exception:
                        continue
                    if any(canonical(row.get('code', '')) != candidate for row in single):
                        raise ResolutionError('元数据返回了不同证券，未创建持仓')
                    rows.extend(single)
        finally:
            ctx.close()
        matched = []
        for row in rows:
            code = canonical(row.get('code', ''))
            if code not in candidates:
                raise ResolutionError('元数据返回了不同证券，未创建持仓')
            kind = str(row.get('stock_type', '')).split('.')[-1].upper()
            if kind not in ('STOCK', 'ETF'):
                continue
            if row.get('delisting') is True:
                raise ResolutionError('该证券已退市，不能按自动行情新增持仓')
            matched.append({'symbol': code, 'name': _text(row.get('name')),
                            'type': kind, 'source': '富途 OpenAPI · 证券静态信息',
                            'source_url': 'https://openapi.futunn.com/futu-api-doc/quote/get-static-info.html'})
    else:
        from app import fetch_json
        matched = []
        for code in candidates:
            try:
                payload = fetch_json('https://query1.finance.yahoo.com/v8/finance/chart/' +
                                     urllib.parse.quote(code, safe='') + '?interval=1d&range=5d')
                meta = payload['chart']['result'][0]['meta']
                if canonical(meta.get('symbol', '')) != code:
                    raise ResolutionError('元数据返回了不同证券，未创建持仓')
                kind = str(meta.get('instrumentType', '')).upper()
                if kind not in ('EQUITY', 'ETF'):
                    continue
                if meta.get('currency') != market_currency(code):
                    raise ResolutionError('元数据币种与证券市场不符')
                matched.append({'symbol': code, 'name': _text(meta.get('longName') or meta.get('shortName')),
                                'type': 'STOCK' if kind == 'EQUITY' else 'ETF',
                                'source': 'Yahoo Finance · 公开证券资料',
                                'source_url': 'https://finance.yahoo.com/quote/' + urllib.parse.quote(code, safe='')})
            except ResolutionError:
                raise
            except Exception:
                continue
    if len(matched) != 1:
        if len(matched) > 1:
            raise ResolutionError('该代码对应多个上市市场，请选择沪市/深市或输入完整市场后缀')
        raise ResolutionError('未识别到唯一的股票/上市ETF，请核对代码和数据源权限；场外基金请选择基金')
    return matched[0]


def _fund_search_metadata(query):
    from app import fetch_json
    query = _text(query, '基金代码或名称', 80)
    payload = fetch_json('https://fundsuggest.eastmoney.com/FundSearch/api/FundSearchAPI.ashx?' +
                         urllib.parse.urlencode({'m': '1', 'key': query}),
                         {'Referer': 'https://fund.eastmoney.com/'})
    if not isinstance(payload, dict) or payload.get('ErrCode') != 0 or not isinstance(payload.get('Datas'), list):
        raise ResolutionError('基金资料暂不可用，请稍后重试')
    rows, seen = [], set()
    for row in payload['Datas'][:100]:
        if not isinstance(row, dict) or row.get('CATEGORY') != 700:
            continue
        base = row.get('FundBaseInfo')
        if not isinstance(base, dict):
            continue
        code = str(row.get('CODE', ''))
        if not re.fullmatch(r'[0-9]{6}', code) or str(base.get('FCODE', '')) != code:
            continue
        try:
            name = _text(row.get('NAME'))
            typ = _text(base.get('FTYPE'), '基金类型')
            manager = _text(base['JJGS'], '基金管理人') if base.get('JJGS') else ''
        except ResolutionError:
            continue
        key = (code, name, typ)
        if key in seen:
            continue
        seen.add(key)
        rows.append({'symbol': code, 'name': name, 'type': typ,
                     'manager': manager,
                     'source': '东方财富/天天基金 · 基金代码与份额资料',
                     'source_url': 'https://fund.eastmoney.com/' + code + '.html'})
    return rows


def _fetch_fund_metadata(query):
    query = _text(query, '基金代码或名称', 80)
    rows = [row for row in _fund_search_metadata(query) if (
        row['symbol'] == query if re.fullmatch(r'[0-9]{6}', query)
        else query.replace(' ', '').casefold() == row['name'].replace(' ', '').casefold()
    )]
    if len(rows) != 1:
        raise ResolutionError('未识别到唯一的基金份额，请输入6位份额代码；A/C类和人民币/美元份额不能混用')
    return rows[0]


def _fund_metadata(query):
    query = _text(query, '基金代码或名称', 80)
    with _metadata_lock:
        cached = _fund_metadata_cache.get(query)
        if cached and time.monotonic() - cached[0] < 3600:
            return dict(cached[1])
    result = _fetch_fund_metadata(query)
    with _metadata_lock:
        if len(_fund_metadata_cache) >= 512:
            _fund_metadata_cache.clear()
        entry = (time.monotonic(), dict(result))
        _fund_metadata_cache[query] = entry
        _fund_metadata_cache[result['symbol']] = entry
    return result


def assert_unit_nav_fund(code):
    """Shared guard for NAV refresh: yield columns must never become prices.

    Return public metadata for this exact share code. Fail closed if metadata is
    unavailable, a money/wealth fund is identified, or the share is non-CNY.
    The cache contains public identities only and expires after one hour.
    """
    if not isinstance(code, str) or not re.fullmatch(r'[0-9]{6}', code):
        hint = amount_entry_hint(code)
        if hint:
            raise ResolutionError('该代码不属于当前支持的6位公募份额代码。若是银行理财或资管产品，请改为按金额记录；代码可原样保留。', entry_hint=hint)
        raise ResolutionError('请输入6位公募基金份额代码；银行理财或资管产品可选择按金额记录')
    meta = _fund_metadata(code)
    if _listed_etf(meta):
        raise ResolutionError('该产品资料显示为ETF，请选择股票/上市ETF并核对交易市场；基金单位净值不能当作上市交易价格')
    if re.search(r'货币|理财型', meta['type']):
        raise ResolutionError('已识别为货币/理财型基金。万份收益、七日年化不能作为单位净值；请按金额核对并保留原值')
    if re.search(r'美元|港币|港元|\bUSD\b|\bHKD\b', meta['name'], re.I):
        raise ResolutionError('当前场外基金自动净值只支持人民币份额；不能套用美元/港币份额')
    if not re.search(r'债|股票|混合|指数|QDII|FOF|商品|REIT', meta['type'], re.I):
        raise ResolutionError('该基金资料未能确认按单位净值估值，请暂按金额记录并核对产品类型')
    return meta


def amount_entry_hint(value):
    """A format hint, never proof of product identity or a fabricated bank name."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not re.fullmatch(r'[A-Za-z0-9]{7,40}', value) or sum(c.isdigit() for c in value) < 6:
        return None
    return {'kind': 'amount', 'code': value, 'name': '', 'valuation_mode': 'amount',
            'auto_nav_supported': False, 'needs_name': True,
            'identity_confirmed': False, 'reason': 'unsupported_public_fund_code',
            'message': '这不是当前支持的6位公募份额代码，尚未确认产品身份。若是银行理财或资管产品，可按金额记录并保留原代码。'}


def _share_class(name):
    match = re.search(r'(?<![A-Za-z])([A-Z])(?:类|份额)?$', name)
    return match[1] if match else None


def _listed_etf(meta):
    """An explicit ETF identity in metadata, never a numeric-prefix guess."""
    return 'ETF' in meta['name'].upper() and not re.search(r'联接|FEEDER', meta['name'], re.I)


def _foreign_fund(meta):
    return bool(re.search(r'QDII|海外', meta['name'] + meta['type'], re.I))


def _fund_search_item(meta):
    name, typ, code = meta['name'], meta['type'], meta['symbol']
    if _listed_etf(meta):
        # The fund directory includes exchange-traded funds but supplies no
        # reliable trading exchange. Preserve the real code; resolve again via
        # the selected stock source before assigning an exchange or a price.
        return {'id': 'listed-fund:' + code, 'code': code, 'name': name, 'kind': 'stock',
                'product_type': '上市ETF · 交易市场需核对', 'currency': None,
                'share_class': None, 'manager': meta.get('manager', ''),
                'source': meta['source'], 'source_url': meta['source_url'],
                'valuation_mode': 'shares', 'auto_nav_supported': False,
                'currency_confirmation_required': False, 'needs_market_verification': True}
    currency = ('USD' if re.search(r'美元|\bUSD\b', name, re.I) else
                'HKD' if re.search(r'港币|港元|\bHKD\b', name, re.I) else
                'CNY' if re.search(r'人民币|\bCNY\b', name, re.I) or not _foreign_fund(meta) else None)
    nav = (bool(re.search(r'债|股票|混合|指数|QDII|FOF|商品|REIT', typ, re.I)) and
           not re.search(r'货币|理财型', typ) and currency not in ('USD', 'HKD'))
    return {'id': 'fund:' + code, 'code': code, 'name': name, 'kind': 'fund',
            'product_type': typ, 'currency': currency, 'share_class': _share_class(name),
            'manager': meta.get('manager', ''), 'source': meta['source'], 'source_url': meta['source_url'],
            'valuation_mode': 'shares' if nav else 'amount', 'auto_nav_supported': nav,
            'currency_confirmation_required': currency is None}


def _stock_search_items(store, query):
    with store.db() as db:
        source = store.get_settings(db).get('stock_source', 'yahoo')
    raw = []
    if source == 'futu':
        ctx = store.integrations.futu_context()
        try:
            rows = store.integrations.futu_rows(ctx.get_search_quote(query, max_count=20))
        finally:
            ctx.close()
        for row in rows:
            market = str(row.get('market', '')).upper()
            typ = str(row.get('sec_type', '')).split('.')[-1].upper()
            if market not in ('US', 'HK', 'SH', 'SZ') or typ not in ('STOCK', 'ETF'):
                continue
            try:
                code = _stock_candidates(str(row.get('code', '')), market)[0]
                name = _text(row.get('name'))
            except ResolutionError:
                continue
            raw.append((code, name, typ, '富途 OpenAPI · 行情标的搜索',
                        'https://openapi.futunn.com/futu-api-doc/quote/overview.html'))
    else:
        from app import fetch_json
        payload = fetch_json('https://query1.finance.yahoo.com/v1/finance/search?' +
                             urllib.parse.urlencode({'q': query, 'quotesCount': '20', 'newsCount': '0'}))
        rows = payload.get('quotes', []) if isinstance(payload, dict) else []
        if not isinstance(rows, list):
            raise ResolutionError('股票搜索响应格式变化')
        for row in rows[:40]:
            if not isinstance(row, dict) or row.get('quoteType') not in ('EQUITY', 'ETF'):
                continue
            try:
                candidates = _stock_candidates(str(row.get('symbol', '')))
                if len(candidates) != 1:
                    continue
                code, name = candidates[0], _text(row.get('longname') or row.get('shortname'))
            except ResolutionError:
                continue
            raw.append((code, name, 'ETF' if row['quoteType'] == 'ETF' else 'STOCK',
                        'Yahoo Finance · 公开证券搜索',
                        'https://finance.yahoo.com/quote/' + urllib.parse.quote(code, safe='')))
    result, seen = [], set()
    for code, name, typ, label, url in raw:
        if code in seen:
            continue
        seen.add(code)
        result.append({'id': 'stock:' + code, 'code': code, 'name': name, 'kind': 'stock',
                       'product_type': '上市ETF' if typ == 'ETF' else '股票',
                       'currency': market_currency(code), 'share_class': None, 'manager': '',
                       'source': label, 'source_url': url, 'valuation_mode': 'shares',
                       'auto_nav_supported': False, 'currency_confirmation_required': False})
    return result[:20]


def _local_amount_items(store, query):
    """Private search is tenant-local and never placed in the public cache."""
    normalize = lambda value: re.sub(r'\s+', '', str(value)).casefold()
    needle = normalize(query)
    with store.db() as db:
        amount_ids = set(store.get_settings(db).get('amount_only_positions', []))
        rows = [dict(row) for row in db.execute(
            "SELECT id,name,symbol,currency,asset_class,quantity,is_snapshot FROM positions WHERE active=1 AND provider='manual' ORDER BY rowid LIMIT 10000")]
    labels = {'wealth': '银行理财', 'money_market': '货币基金（按金额）',
              'multi_asset': '组合/投顾产品（按金额）', 'cash': '现金管理',
              'restricted': '受限资产（按金额）'}
    result = []
    for row in rows:
        if row['quantity'] != 1 or not (row['id'] in amount_ids or row['is_snapshot'] or
            row['asset_class'] in ('wealth', 'money_market', 'multi_asset', 'cash', 'restricted', 'other')):
            continue
        if needle not in normalize(row['name']) and needle not in normalize(row['symbol']):
            continue
        try:
            name = _text(row['name'])
        except ResolutionError:
            continue
        result.append({'id': 'local:' + row['id'], 'code': str(row['symbol'] or '')[:40],
                       'name': name, 'kind': 'amount',
                       'product_type': labels.get(row['asset_class'], '按金额记录的资产'),
                       'currency': row['currency'] if row['currency'] in ('CNY', 'HKD', 'USD') else None,
                       'share_class': _share_class(name), 'manager': '',
                       'source': '我的已存产品 · 手工金额记录', 'source_url': '',
                       'valuation_mode': 'amount', 'auto_nav_supported': False,
                       'existing_position_id': row['id'], 'currency_confirmation_required': False})
        if len(result) == 20:
            break
    return result


def search(store, data):
    """Return explicit candidates without selecting one or fetching a quote."""
    if not isinstance(data, dict) or data.get('kind', 'all') not in ('stock', 'fund', 'amount', 'all'):
        raise ResolutionError('请选择全部、股票/上市ETF、公募基金或按金额记录的产品')
    query = _text(data.get('query'), '搜索词', 80)
    if len(query) < 2:
        raise ResolutionError('请输入至少2个字或字符，再搜索产品名称或代码')
    kind = data.get('kind', 'all')
    hint = amount_entry_hint(query)
    items, warnings = [], []
    # Long product codes are not sent to a public fund directory or mistaken for
    # an exact stock ticker. No identity is inferred from this shape alone.
    if kind in ('fund', 'all') and not hint:
        try:
            public_funds = _fund_search_metadata(query)
            items.extend(_fund_search_item(meta) for meta in public_funds)
            if len(public_funds) >= 10:
                warnings.append('目录只返回部分匹配结果；可增加管理人、A/C类，或填写确切代码缩小范围。')
        except Exception:
            warnings.append('公募基金目录暂不可用；未替你选择产品，可稍后重试或填写确切份额代码。')
    if kind in ('stock', 'all') and not hint:
        try:
            items.extend(_stock_search_items(store, query))
        except Exception:
            warnings.append('当前股票搜索源暂不可用或无权限；未切换其他行情源，可填写完整证券代码后识别。')
    if kind in ('fund', 'amount', 'all'):
        items.extend(_local_amount_items(store, query))
    if hint:
        warnings.append(hint['message'])
    if kind == 'amount' and not items:
        warnings.append('银行理财、资管及组合暂无已接通的统一公开产品目录，可直接填写产品名称和持有金额，代码选填。')
    # Stable source identities; do not collapse different A/C share codes or a
    # personal amount record into a superficially similar public fund entry.
    unique = {item['id']: item for item in items}
    result = {'items': list(unique.values())[:60], 'warnings': warnings,
              'requires_selection': True, 'writes_positions': False}
    if hint:
        result['entry_hint'] = hint
    return result


ETF_EXPOSURES = {
    'VOO': ('sp500', 'US'), 'SPY': ('sp500', 'US'), 'IVV': ('sp500', 'US'), 'SPLG': ('sp500', 'US'),
    'QQQ': ('nasdaq100', 'US'), 'QQQM': ('nasdaq100', 'US'),
    'VTI': ('other_index', 'US'), 'ITOT': ('other_index', 'US'), 'SCHB': ('other_index', 'US'),
    'VT': ('global_index', 'GLOBAL'), 'ACWI': ('global_index', 'GLOBAL'),
    'URTH': ('global_index', 'GLOBAL'), 'IWDA': ('global_index', 'GLOBAL'),
}
SPECIAL_ETF_DEFAULTS = {
    **{s: {'asset_class': 'short_bond', 'strategy': 'index', 'exposure_group': 'short_bond', 'region': 'US'}
       for s in ('SGOV', 'BIL', 'SHV', 'TBIL', 'USFR', 'TFLO', 'CLIP', 'GBIL', 'BOXX')},
    **{s: {'asset_class': 'bond', 'strategy': 'index', 'exposure_group': 'long_bond', 'region': 'US'}
       for s in ('TLT', 'EDV', 'ZROZ', 'VGLT', 'SPTL')},
    **{s: {'asset_class': 'bond', 'strategy': 'index', 'exposure_group': 'bond', 'region': 'US'}
       for s in ('BND', 'AGG', 'IEF', 'VGIT', 'SCHZ', 'VCIT', 'LQD')},
    **{s: {'asset_class': 'other', 'strategy': 'index', 'exposure_group': 'gold', 'region': 'GLOBAL'}
       for s in ('GLD', 'IAU', 'GLDM', 'SGOL', 'BAR')},
    **{s: {'asset_class': 'equity', 'strategy': 'index', 'investment_style': 'dividend',
           'exposure_group': 'dividend', 'region': 'GLOBAL' if s in ('VYMI', 'SCHY') else 'US'}
       for s in ('SCHD', 'VYM', 'DGRO', 'HDV', 'VIG', 'NOBL', 'VYMI', 'SCHY')},
}


def _classify(meta, kind):
    name, typ, symbol = meta['name'], meta['type'], meta['symbol']
    warnings = []
    result = {'asset_class': 'equity', 'strategy': 'other', 'investment_style': 'other',
              'region': 'CN' if market_currency(symbol) in ('HKD', 'CNY') else 'US',
              'issuer': '', 'exposure_group': 'other'}
    if kind == 'stock' and typ == 'STOCK':
        result.update(strategy='direct', exposure_group='stocks', issuer=name)
        return result, warnings
    if kind == 'stock' and symbol in SPECIAL_ETF_DEFAULTS:
        result.update(SPECIAL_ETF_DEFAULTS[symbol])
        return result, warnings
    if kind == 'stock' and symbol in ETF_EXPOSURES:
        exposure, region = ETF_EXPOSURES[symbol]
        result.update(strategy='index', exposure_group=exposure, region=region, investment_style='core')
        return result, warnings
    if kind == 'fund':
        result['region'] = 'GLOBAL' if _foreign_fund(meta) else 'CN'
    if any(word in name for word in ('2倍', '3倍', '杠杆', '反向')):
        result.update(strategy='other', exposure_group='stocks')
        warnings.append('该产品含杠杆/反向标记，不合并为普通指数；请核对实际倍数和每日重置风险。')
    elif '货币' in typ:
        result.update(asset_class='money_market', exposure_group='cash')
    elif '黄金' in name or '黄金' in typ:
        result.update(asset_class='other', exposure_group='gold')
    elif any(word in name + typ for word in ('债券', '纯债', '短债')):
        if any(word in name + typ for word in ('短债', '中短债')):
            result.update(asset_class='short_bond', exposure_group='short_bond')
        else:
            result.update(asset_class='bond', exposure_group='bond')
            warnings.append('已识别为债券基金；未凭基金期限或“长债型”标签推断实际久期，可在更多设置调整短债/长债。')
    elif '标普500' in name or re.search(r'S&P\s*500', name, re.I):
        result.update(strategy='index', exposure_group='sp500', region='US', investment_style='core')
    elif '纳斯达克100' in name or '纳指100' in name or re.search(r'NASDAQ\s*100', name, re.I):
        result.update(strategy='index', exposure_group='nasdaq100', region='US', investment_style='core')
    elif '纳斯达克科技市值加权' in name:
        result.update(strategy='index', exposure_group='nasdaq100', region='US')
        warnings.append('纳斯达克科技市值加权与纳斯达克100并非同一指数，在纳斯达克大类合并展示。')
    elif '红利' in name:
        result.update(strategy='index' if '指数' in name or 'ETF' in name else 'active',
                      investment_style='dividend', exposure_group='dividend')
    elif '指数' in typ or '指数' in name or '恒生科技' in name:
        result.update(strategy='index', exposure_group='other_index')
        if '恒生科技' in name:
            result['region'] = 'CN'
    elif 'FOF' in typ.upper() or 'FOF' in name.upper():
        result.update(asset_class='multi_asset', exposure_group='multi_asset')
    elif kind == 'fund' and any(word in typ for word in ('股票', '混合', '偏股')):
        result.update(strategy='active', exposure_group='active_equity')
    else:
        warnings.append('已识别产品身份，投资方向仍需核对；可在更多设置调整分类。')
    return result, warnings


def resolve(store, data):
    if not isinstance(data, dict) or data.get('kind') not in ('stock', 'fund'):
        raise ResolutionError('请选择股票/上市ETF或场外基金')
    kind = data['kind']
    query = data.get('code') or data.get('query') or data.get('name')
    if kind == 'fund':
        hint = amount_entry_hint(query)
        if hint:
            raise ResolutionError(hint['message'], entry_hint=hint)
    try:
        if kind == 'stock':
            meta = _stock_metadata(store, _stock_candidates(query, data.get('market')))
        else:
            meta = _fund_metadata(query)
    except ResolutionError:
        raise
    except Exception:
        raise ResolutionError('产品资料暂不可用，请检查代码和数据源；未创建持仓') from None
    classification, warnings = _classify(meta, kind)
    name = meta['name']
    requires_currency = False
    if kind == 'fund':
        if _listed_etf(meta):
            raise ResolutionError('该产品资料显示为ETF，请选择股票/上市ETF并核对交易市场；不能将基金单位净值当作上市交易价格')
        if re.search(r'美元|港币|港元|\bUSD\b|\bHKD\b', name, re.I):
            raise ResolutionError('当前场外基金自动净值只支持人民币份额；不能将美元/港币份额套用人民币净值')
        if classification['asset_class'] == 'money_market':
            raise ResolutionError('已识别为货币基金。万份收益/七日年化不是单位净值，请暂按金额录入；收益再投及份额变化需从平台补录')
        requires_currency = _foreign_fund(meta) and not re.search(r'人民币|\bCNY\b', name, re.I)
        if requires_currency:
            warnings.append('本次候选仅适用于人民币份额。公开资料未独立提供计价币种，请核对平台中该代码的份额为人民币；美元份额不能使用此净值。')
        warnings.append('按已确认份额×已公布单位净值估值；定投、赎回、份额折算或红利再投造成的份额变化仍需更新。')
    currency = 'CNY' if kind == 'fund' else market_currency(meta['symbol'])
    price, dt, source = _quote(store, kind, meta['symbol'], currency)
    position = {'name': name, 'symbol': meta['symbol'], 'quote_symbol': meta['symbol'],
                'currency': currency, **classification, 'provider': 'fund_nav' if kind == 'fund' else 'yahoo',
                'price': price, 'quote_date': dt, 'quote_source': source,
                'is_snapshot': False, 'include_allocation': True}
    return {'position': position, 'warnings': warnings, 'needs_confirmation': requires_currency,
            'identification': {'source': meta['source'], 'source_url': meta['source_url'],
                               'security_type': meta['type'], 'manager': meta.get('manager', ''),
                               'share_class': (re.search(r'([A-Z])$', name).group(1) if re.search(r'([A-Z])$', name) else None) if kind == 'fund' else None,
                               'currency_status': 'requires_user_confirmation' if requires_currency else 'identified',
                               'writes_positions': False}}
