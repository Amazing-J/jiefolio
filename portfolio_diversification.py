"""Pure, coverage-aware issuer concentration and official fund look-through.

No network, Store, credentials, or account mutations. Amounts are already in the
portfolio's base currency. Published fund weights remain fractions of net assets;
partial holdings are never scaled to one. Rounded weights contribute conservative
lower bounds, with their uncertainty left in the unattributed residual.
"""
from datetime import date, datetime, timezone, timedelta
import math
import re
from urllib.parse import urlsplit
import portfolio_correlations


MAX_HOLDINGS_AGE_DAYS = 120
MAX_SECTOR_AGE_DAYS = 400
EPSILON = 1e-10
METHOD = ('分母为纳入配置的全部正值权益产品金额，跨账户合并已知同一发行人；'
          '基金只使用精确匹配、带日期的官方净资产持仓。未披露、非公司资产及舍入不确定性保留为未归属金额，'
          '不把已知部分重新归一化为整个权益组合。')


def _number(value, *, positive=False):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return result if math.isfinite(result) and (not positive or result > 0) else None


def _text(value):
    return value.strip() if isinstance(value, str) and value.strip() else None


def _day(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            pass
    return None


def _url(value):
    if not isinstance(value, str) or any(c.isspace() for c in value):
        return None
    try:
        parsed = urlsplit(value)
        return value if parsed.scheme == 'https' and parsed.hostname and not parsed.username and not parsed.password else None
    except ValueError:
        return None


def _symbol(value, currency=None, *, fund=False):
    value = _text(value)
    if not value:
        return None
    value = value.upper()
    if value.startswith(('SH.', 'SZ.')):
        value = value[3:]+('.SS' if value.startswith('SH.') else '.SZ')
    elif value.startswith('US.'):
        value = value[3:]
    elif value.startswith('HK.'):
        value = value[3:]+'.HK'
    if value.endswith('.SH'):
        value = value[:-3]+'.SS'
    if re.fullmatch(r'\d+\.HK', value):
        value = str(int(value[:-3])).zfill(4)+'.HK'
    if currency == 'USD' and not fund and re.fullmatch(r'[A-Z]{1,5}\.[AB]', value):
        value = value.replace('.', '-')
    if not fund and currency == 'CNY' and re.fullmatch(r'\d{6}', value):
        if value.startswith(('6', '68')):
            value += '.SS'
        elif value.startswith(('0', '3')):
            value += '.SZ'
    return value if re.fullmatch(r'[A-Z0-9^=._-]{1,35}', value) else None


def _lookup(values, symbol, currency):
    if not isinstance(values, dict):
        return None
    for key in ((symbol, currency), symbol+'|'+currency, symbol):
        result = values.get(key)
        if isinstance(result, dict):
            return result
    return None


class _Issuers:
    def __init__(self):
        self.parents = {}
        self.names = {}

    def find(self, key):
        self.parents.setdefault(key, key)
        if self.parents[key] != key:
            self.parents[key] = self.find(self.parents[key])
        return self.parents[key]

    def join(self, keys):
        keys = [key for key in keys if key]
        if not keys:
            return None
        root = self.find(keys[0])
        for key in keys[1:]:
            other = self.find(key)
            if other != root:
                self.parents[other] = root
        return keys[0]

    def identify(self, row, symbol, currency, *, steward_name=None):
        keys = []
        if symbol and currency:
            keys.append('security:'+symbol+'|'+currency)
        issuer_id = _text(row.get('issuer_id'))
        issuer = _text(row.get('issuer')) or _text(row.get('issuer_name'))
        if issuer_id:
            keys.append('issuer_id:'+issuer_id)
        if issuer:
            keys.append('issuer_name:'+issuer.casefold())
        if steward_name:
            keys.append('recorded_group:'+steward_name.casefold())
        key = self.join(keys)
        if key:
            name = issuer or steward_name or _text(row.get('name')) or symbol or issuer_id
            self.names[key] = (0 if issuer or steward_name else 1, name)
        return key

    def label(self, root):
        choices = [value for key, value in self.names.items() if self.find(key) == root]
        return min(choices, default=(1, root), key=lambda value: (value[0], value[1]))[1]


def _sector(row, at, *, snapshot=None):
    label = _text(row.get('sector')) or _text(row.get('industry'))
    if not label:
        return None
    snapshot = snapshot or {}
    source = _text(row.get('sector_source')) or _text(row.get('source')) or _text(snapshot.get('source'))
    source_url = _url(row.get('sector_source_url')) or _url(row.get('source_url')) or _url(snapshot.get('source_url'))
    # An explicit unknown classification date cannot inherit a newer holdings
    # date (some official tables use previous-month classifications).
    day = _day(row['sector_as_of'] if 'sector_as_of' in row else row.get('as_of') or snapshot.get('as_of'))
    if not source or not source_url or not day or not 0 <= (at-day).days <= MAX_SECTOR_AGE_DAYS:
        return None
    level = 'sector' if _text(row.get('sector')) else 'industry'
    scheme = _text(row.get('sector_scheme') or row.get('sector_taxonomy') or snapshot.get('sector_scheme')) or source
    return dict(label=label, scheme=scheme, level=level, source=source,
                source_url=source_url, as_of=day.isoformat())


def _snapshot(raw, symbol, currency, at):
    """Validate normalized official source input; retain usable partial weights."""
    base = dict(symbol=symbol, currency=currency, usable=False, complete=False,
                approximate=False, net_exposure_supported=False, rows=[], reason='尚无精确匹配的官方持仓快照。')
    if not isinstance(raw, dict):
        return base
    source, link, day = _text(raw.get('source')), _url(raw.get('source_url')), _day(raw.get('as_of'))
    base.update(source=source, source_url=link, as_of=day.isoformat() if day else None)
    if (_symbol(raw.get('symbol'), currency, fund=True) != symbol or raw.get('currency') != currency):
        base['reason'] = '官方持仓的基金代码或报价币种不匹配。'
        return base
    if raw.get('official') is not True or not source or not link:
        base['reason'] = '缺少官方来源标记或可追溯的来源链接。'
        return base
    if not day or not 0 <= (at-day).days <= MAX_HOLDINGS_AGE_DAYS:
        base['reason'] = '官方持仓日期未知、在未来或超过120日。'
        return base
    if raw.get('weight_basis') != 'fund_net_assets':
        base['reason'] = '持仓权重不是明确的基金净资产比例。'
        return base
    rows = raw.get('holdings')
    if not isinstance(rows, list) or not rows:
        base['reason'] = '官方快照没有可核验的持仓列表。'
        return base
    parsed, seen = [], set()
    unresolved = False
    missing_weight = False
    signed = False
    derivative = False
    published_sum = 0.0
    rounding_sum = 0.0
    for row in rows:
        if not isinstance(row, dict):
            unresolved = True
            missing_weight = True
            continue
        kind = str(row.get('kind') or row.get('security_type') or '').casefold()
        published_weight = _number(row.get('published_weight'))
        weight = _number(row.get('weight'))
        signed |= bool(published_weight is not None and published_weight < 0 or weight is not None and weight < 0)
        derivative |= any(part in kind for part in ('derivative', 'future', 'swap', 'option', 'forward'))
        if weight is None or weight < 0:
            unresolved = True
            missing_weight = True
            continue
        if weight == 0:
            continue
        error = _number(row.get('weight_error_bound', 0))
        if error is None or not 0 <= error <= .01:
            unresolved = True
            missing_weight = True
            continue
        company_kind = kind in ('stock', 'equity', 'common_stock', 'common stock', 'common stocks',
                               'ordinary share', 'ordinary shares', 'eq.stock', 'reit', 'adr', 'gdr')
        curr = _text(row.get('currency'))
        ticker = _symbol(row.get('symbol'), curr)
        identified = company_kind and bool(_text(row.get('issuer_id')) or _text(row.get('issuer')) or ticker and curr)
        security_id = _text(row.get('security_id')) or (ticker+'|'+curr if ticker and curr else None)
        if security_id:
            if security_id in seen:
                base['reason'] = '官方快照包含重复证券标识，未重复累计。'
                return base
            seen.add(security_id)
        published_sum += weight
        rounding_sum += error
        parsed.append(dict(row=row, symbol=ticker, currency=curr, weight=weight,
                           lower_weight=max(0.0, weight-error), identified=identified,
                           sector=_sector(row, at, snapshot=raw) if identified else None))
        unresolved |= not identified
    if not parsed:
        base['reason'] = '没有正值、有限且可使用的公开权重。'
        return base
    over_net_assets = False
    if published_sum > 1+1e-12:
        # A complete rounded file may slightly exceed 100%; partial or financed
        # exposures cannot be normalized into a long-only probability measure.
        bound = _number(raw.get('rounding_error_bound'))
        declared_sum = _number(raw.get('published_weight_sum'))
        authorized = (raw.get('complete') is True and raw.get('verified_complete_universe') is True
                      and not unresolved and bound is not None
                      and declared_sum is not None and abs(declared_sum-published_sum) <= EPSILON
                      and abs(published_sum-1) <= min(bound, .01)+EPSILON
                      and rounding_sum > 0 and sum(row['lower_weight'] for row in parsed) <= 1+1e-12)
        over_net_assets = not authorized
    universe_verified = raw.get('complete') is True or raw.get('verified_complete_universe') is True
    net_supported = not (signed or derivative or over_net_assets or missing_weight) and universe_verified
    complete = (raw.get('complete') is True and not unresolved and net_supported
                and abs(published_sum-1) <= EPSILON and rounding_sum == 0)
    reason = ('净资产头寸未完整核验，或含有符号、衍生品及超过净资产的头寸；仅列示已披露正股票贡献，不推断净敞口HHI及有效发行人数。'
              if not net_supported else '完整官方发行人权重。' if complete else '仅使用已识别发行人的保守权重；未披露及舍入差异保留为未知。')
    base.update(usable=True, complete=complete, approximate=rounding_sum > 0,
                net_exposure_supported=net_supported, has_signed_positions=signed,
                has_derivatives=derivative,
                rows=parsed, weight_basis='fund_net_assets', published_weight_sum=published_sum,
                known_weight=sum(row['lower_weight'] for row in parsed if row['identified']),
                reason=reason)
    return base


def build(state, research=None, holdings=None, as_of=None):
    """Analyze the positive, allocation-included equity sleeve without side effects."""
    state = state if isinstance(state, dict) else {}
    at = _day(as_of or state.get('as_of')) or datetime.now(timezone(timedelta(hours=8))).date()
    from exposure import KNOWN_INDEX_ETFS, NON_EQUITY_EXPOSURES
    positions = [p for p in state.get('positions', []) if isinstance(p, dict)
                 and p.get('asset_class') == 'equity' and p.get('include_allocation', True)
                 and p.get('exposure_group') not in NON_EQUITY_EXPOSURES
                 and _number(p.get('base_value'), positive=True) is not None]
    total = math.fsum(float(p['base_value']) for p in positions)
    issuers = _Issuers()
    entries, funds, gaps = [], {}, []
    steward_names = {}
    for group in (state.get('steward') or {}).get('issuers', []):
        if not isinstance(group, dict) or not _text(group.get('name')):
            continue
        for ident in group.get('positions') or []:
            steward_names[ident] = group['name']
    for position in positions:
        value = float(position['base_value'])
        curr = _text(position.get('currency')) or ''
        direct = position.get('strategy') == 'direct' and position.get('provider') != 'fund_nav'
        symbol = _symbol(position.get('quote_symbol') or position.get('symbol'), curr, fund=not direct)
        data = _lookup(research, symbol, curr) if symbol else None
        if isinstance(data, dict) and (data.get('symbol', symbol) != symbol or data.get('currency', curr) != curr):
            data = None
        security_type = str((data or {}).get('security_type') or position.get('security_type') or '').upper()
        etf_like = ((symbol or '') in KNOWN_INDEX_ETFS
                    or 'ETF' in str(position.get('name') or '').upper()
                    or position.get('exposure_detail') == '杠杆／反向产品')
        if security_type in ('ETF', 'MUTUALFUND', 'FUND', 'INDEX') or etf_like or position.get('is_snapshot') or position.get('amount_only'):
            direct = False
            symbol = _symbol(position.get('quote_symbol') or position.get('symbol'), curr, fund=True)
        ident = position.get('id')
        if direct:
            key = issuers.identify(position, symbol, curr, steward_name=steward_names.get(ident))
            sector = _sector(position, at)
            if sector is None and isinstance(data, dict):
                company = data.get('company')
                if isinstance(company, dict) and data.get('symbol', symbol) == symbol and data.get('currency', curr) == curr:
                    sector = _sector(company, at)
            if key:
                entries.append(dict(key=key, value=value, published_value=value, symbol=symbol,
                                    currency=curr, position_id=ident, sector=sector))
            else:
                gaps.append('部分直接权益记录缺少证券或发行人身份，保留为未归属金额。')
            continue
        if not symbol or not curr:
            gaps.append('部分权益产品缺少精确代码或报价币种，未推测底层持仓。')
            continue
        fund = funds.setdefault((symbol, curr), dict(symbol=symbol, currency=curr, value=0.0,
                   position_ids=[], name=_text(position.get('name')) or symbol))
        fund['value'] += value
        fund['position_ids'].append(ident)
    for (symbol, curr), fund in funds.items():
        snapshot = _snapshot(_lookup(holdings, symbol, curr), symbol, curr, at)
        fund['snapshot'] = snapshot
        if not snapshot['usable']:
            gaps.append(symbol+'：'+snapshot['reason'])
            continue
        for row in snapshot['rows']:
            if not row['identified']:
                continue
            key = issuers.identify(row['row'], row['symbol'], row['currency'])
            row['issuer_key'] = key
            entries.append(dict(key=key, value=fund['value']*row['lower_weight'],
                                published_value=fund['value']*row['weight'], symbol=row['symbol'],
                                currency=row['currency'], position_id=None, fund_symbol=symbol,
                                sector=row['sector']))
        if not snapshot['complete']:
            gaps.append(symbol+'：'+snapshot['reason'])
    grouped = {}
    for entry in entries:
        root = issuers.find(entry['key'])
        row = grouped.setdefault(root, dict(id=root, name=issuers.label(root), value=0.0,
                    published_value=0.0, position_ids=set(), symbols=set(), fund_symbols=set(), quote_currencies=set()))
        row['value'] += entry['value']
        row['published_value'] += entry['published_value']
        if entry.get('position_id') is not None:
            row['position_ids'].add(entry['position_id'])
        if entry.get('symbol'):
            row['symbols'].add(entry['symbol'])
        if entry.get('fund_symbol'):
            row['fund_symbols'].add(entry['fund_symbol'])
        if entry.get('currency'):
            row['quote_currencies'].add(entry['currency'])
    rows = []
    for row in grouped.values():
        for key in ('position_ids', 'symbols', 'fund_symbols', 'quote_currencies'):
            row[key] = sorted(row[key])
        row['weight'] = row['value']/total if total else None
        rows.append(row)
    rows.sort(key=lambda row: (-row['value'], row['id']))
    covered = math.fsum(row['value'] for row in rows)
    net_supported = all(f['snapshot']['net_exposure_supported'] for f in funds.values())
    unknown = max(0.0, total-covered) if net_supported else None
    full = bool(total) and unknown is not None and unknown/total <= 1e-10
    lower = min(1.0, sum(row['weight']**2 for row in rows)) if total and net_supported else None
    unresolved_weight = unknown/total if total and unknown is not None else None
    upper = min(1.0, lower+2*unresolved_weight*max((r['weight'] for r in rows), default=0)+unresolved_weight**2) if total and net_supported else None
    exact = full and all(f['snapshot']['complete'] for f in funds.values())
    concentration = dict(status='empty' if not total else 'exact' if exact else 'partial', total=total,
        covered_amount=covered, unknown_amount=unknown, coverage=covered/total if total else None,
        known_long_amount=covered, net_residual_amount=total-covered,
        net_exposure_supported=net_supported, coverage_is_partition=net_supported,
        coverage_basis='已识别正股票市值下限／权益产品金额；含有符号头寸时不代表完整净敞口覆盖率。',
        hhi=lower if exact else None, effective_n=1/lower if exact and lower else None,
        hhi_bounds=dict(lower=lower, upper=upper),
        effective_n_bounds=dict(lower=1/upper if upper else None, upper=1/lower if lower else None,
                               upper_unbounded=bool(total and net_supported and not lower)),
        issuers=rows, denominator_label='纳入配置的全部正值权益产品金额（本位币）',
        method='HHI为发行人占全部权益产品金额比例的平方和；未知部分给出上下界，不按已知部分重新归一化。基金采用净资产权重，未估算衍生品名义经济敞口。')
    sectors = {}
    for entry in entries:
        info = entry.get('sector')
        if not info:
            continue
        key = (info['scheme'], info['level'], info['label'])
        row = sectors.setdefault(key, dict(label=info['label'], scheme=info['scheme'], level=info['level'], value=0.0, sources=[]))
        row['value'] += entry['value']
        evidence = {k: info[k] for k in ('source', 'source_url', 'as_of')}
        if evidence not in row['sources']:
            row['sources'].append(evidence)
    sector_rows = sorted(sectors.values(), key=lambda row: (-row['value'], row['label']))
    sector_covered = min(total, math.fsum(row['value'] for row in sector_rows))
    for row in sector_rows:
        row['weight'] = row['value']/total if total else None
    sector_result = dict(total=total, covered_amount=sector_covered, unknown_amount=max(0.0, total-sector_covered),
                         coverage=sector_covered/total if total else None, items=sector_rows,
                         method='不同来源分类体系分别保留；未知行业单列，交易币种不代表风险地区。')
    pairs, public_funds = [], []
    fund_list = list(funds.values())
    for fund in fund_list:
        snapshot = fund['snapshot']
        fund['weights'] = {}
        for row in snapshot['rows'] if snapshot['usable'] else []:
            if row.get('issuer_key'):
                key = issuers.find(row['issuer_key'])
                fund['weights'][key] = fund['weights'].get(key, 0)+row['lower_weight']
        known = sum(fund['weights'].values())
        public_funds.append(dict(symbol=fund['symbol'], currency=fund['currency'], name=fund['name'],
            value=fund['value'], position_ids=fund['position_ids'], as_of=snapshot.get('as_of'),
            source=snapshot.get('source'), source_url=snapshot.get('source_url'), usable=snapshot['usable'],
            complete=snapshot['complete'], approximate=snapshot['approximate'], known_weight=known,
            net_exposure_supported=snapshot['net_exposure_supported'],
            unknown_weight=max(0.0, 1-known) if snapshot['net_exposure_supported'] else None, reason=snapshot['reason']))
    for index, left in enumerate(fund_list):
        for right in fund_list[index+1:]:
            a, b = left['snapshot'], right['snapshot']
            pair = dict(symbols=[left['symbol'], right['symbol']], currencies=[left['currency'], right['currency']],
                        as_of=a.get('as_of') if a.get('as_of') == b.get('as_of') else None,
                        dates=[a.get('as_of'), b.get('as_of')], status='unavailable', overlap=None,
                        lower_bound=None, upper_bound=None, reason='需要同日、同口径且有效的官方持仓。')
            wa, wb = left['weights'], right['weights']
            shared = sorted(set(wa) & set(wb), key=lambda key: (-min(wa[key], wb[key]), issuers.label(key)))
            pair.update(common_issuers=[dict(id=key, name=issuers.label(key)) for key in shared], shared_count=len(shared))
            if a['usable'] and b['usable'] and a['as_of'] != b['as_of']:
                pair.update(status='different_dates', reason='两份不同日期的官方快照有共同发行人；只作历史定性提示，不计算当前重叠百分比。')
            if a['usable'] and b['usable'] and a['as_of'] == b['as_of'] and a['weight_basis'] == b['weight_basis']:
                overlap = sum(min(weight, wb.get(key, 0)) for key, weight in wa.items())
                exact_pair = a['complete'] and b['complete']
                bounded_pair = a['net_exposure_supported'] and b['net_exposure_supported']
                pair.update(status='exact' if exact_pair else 'lower_bound', overlap=overlap if exact_pair else None,
                    lower_bound=overlap, upper_bound=overlap if exact_pair else min(1.0, overlap+max(0.0, 1-sum(wa.values()))+max(0.0, 1-sum(wb.values()))) if bounded_pair else None,
                    net_exposure_supported=bounded_pair,
                    reason='完整同日官方持仓的发行人重叠。' if exact_pair else '仅为同日已披露正股票持仓重叠下限；净资产头寸尚未完整核验，未扣除可能的有符号或衍生头寸，不代表净敞口加权的组合重叠。' if not bounded_pair else '仅为已披露发行人重叠的下限，未知持仓可能增加重叠。')
            pairs.append(pair)
    benchmarks = {}
    labels = {'sp500': '标普500指数', 'nasdaq100': '纳斯达克100指数'}
    for position in positions:
        if position.get('strategy') == 'direct':
            continue
        detail = position.get('exposure_detail')
        explicit_detail = detail if detail in ('标普500指数', '纳斯达克100指数', '恒生科技指数', '纳斯达克科技市值加权') else None
        label = _text(position.get('benchmark')) or explicit_detail or labels.get(position.get('exposure_group'))
        symbol = _symbol(position.get('quote_symbol') or position.get('symbol'), position.get('currency'), fund=True)
        if not label or not symbol:
            continue
        row = benchmarks.setdefault(label, dict(label=label, symbols=set(), value=0.0,
                  reason='已有配置分类提示跟踪同一基准；这是定性重复提示，不代表实际持仓权重或相关性。'))
        row['symbols'].add(symbol)
        row['value'] += float(position['base_value'])
    benchmark_rows = []
    for row in benchmarks.values():
        if len(row['symbols']) > 1:
            row['symbols'] = sorted(row['symbols'])
            benchmark_rows.append(row)
    if total and unknown:
        gaps.append('发行人未归属金额保留在整个权益分母中，不能据已知部分声称组合充分分散。')
    if total and not net_supported:
        gaps.append('部分基金净资产头寸未完整核验，或含有符号及衍生头寸；HHI及有效发行人数上下界暂停，已披露正股票贡献仍保留。')
    if total and sector_covered < total:
        gaps.append('部分权益缺少带日期及来源的行业分类，未知行业单列。')
    return dict(status='empty' if not total else 'ready' if exact else 'partial', as_of=at.isoformat(),
        equity_total=total, concentration=concentration, sectors=sector_result, funds=public_funds,
        fund_overlap=dict(pairs=pairs, method='同日基金净资产口径；发行人重叠＝Σmin(权重A,权重B)，部分披露只给下限。'),
        benchmark_groups=benchmark_rows,
        correlations=portfolio_correlations.build(state, research=research, as_of=at),
        gaps=list(dict.fromkeys(gaps)), method=METHOD)
