"""Replay a verified, unrestricted net-asset cash-flow history against a total-return proxy.

This module is deliberately independent of fetching, storage, and the UI.  It never
uses today's prices/FX to repair a historical valuation or ledger conversion.
"""
from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import date
import json
import math


CURRENCIES = {'hs300': 'CNY', 'cgb': 'CNY', 'sp500': 'USD', 'nasdaq100': 'USD'}
EPSILON = 1e-7


class ComparisonBlocked(ValueError):
    pass


def _number(value, label, positive=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ComparisonBlocked(label + '缺少有效金额')
    value = float(value)
    if not math.isfinite(value) or (positive and value <= 0):
        raise ComparisonBlocked(label + '必须为有限' + ('正数' if positive else '数值'))
    return value


def _day(value, label):
    try:
        if not isinstance(value, str):
            raise ValueError()
        result = date.fromisoformat(value)
        if result.isoformat() != value:
            raise ValueError()
        return result
    except (ValueError, TypeError):
        raise ComparisonBlocked(label + '日期无效') from None


def _safe_day(value):
    try:
        return _day(value, '期间').isoformat()
    except ComparisonBlocked:
        return None


def _close(a, b):
    return abs(a - b) <= max(.02, max(abs(a), abs(b)) * 1e-8)


def _details(snapshot):
    try:
        details = snapshot['details']
        details = json.loads(details) if isinstance(details, str) else details
        if not isinstance(details, dict):
            raise ValueError()
        return details
    except (KeyError, TypeError, ValueError):
        raise ComparisonBlocked('历史快照明细无法读取') from None


def _position_value(position, details, snapshot_date):
    cls = position.get('asset_class')
    if not isinstance(cls, str) or not cls or not position.get('account_id'):
        raise ComparisonBlocked('历史持仓缺少资产类别或账户归属')
    value = position.get('base_value')
    if value is None:
        currency = position.get('currency')
        if not isinstance(currency, str) or not currency:
            raise ComparisonBlocked('历史持仓缺少币种，不能还原金额')
        quantity = _number(position.get('quantity'), '历史持仓数量')
        price = _number(position.get('price'), '历史持仓价格')
        rate = 1.0
        if currency != 'CNY':
            fx = details.get('fx', {}).get(currency)
            if not isinstance(fx, dict):
                raise ComparisonBlocked('历史快照缺少' + currency + '汇率，不能用当前汇率回填')
            rate = _number(fx.get('rate'), '历史汇率', positive=True)
            if fx.get('as_of'):
                if _day(str(fx['as_of'])[:10], '历史汇率') > snapshot_date:
                    raise ComparisonBlocked('历史快照含未来汇率')
        value = quantity * price * rate * (-1 if cls == 'liability' else 1)
    value = _number(value, '历史持仓折人民币金额')
    if (cls == 'liability' and value > EPSILON) or (cls != 'liability' and value < -EPSILON):
        raise ComparisonBlocked('历史持仓金额符号与资产类别不一致')
    return value


def _scope_snapshot(snapshot):
    dt = _day(snapshot.get('date'), '历史估值')
    total = _number(snapshot.get('total'), '历史净资产')
    details = _details(snapshot)
    positions = details.get('positions')
    if not isinstance(positions, list) or (not positions and abs(total) > EPSILON):
        raise ComparisonBlocked('历史快照缺少持仓明细，不能剔除受限资产')
    valued, restricted, liabilities = [], 0.0, 0.0
    for position in positions:
        if not isinstance(position, dict):
            raise ComparisonBlocked('历史持仓明细格式无效')
        value = _position_value(position, details, dt)
        valued.append((position, value))
        if position['asset_class'] == 'restricted':
            restricted += value
        elif position['asset_class'] == 'liability':
            liabilities += value
    if not _close(math.fsum(v for _, v in valued), total):
        raise ComparisonBlocked('历史持仓合计与净资产不一致，不能确定受限资产剔除范围')
    return dict(date=dt.isoformat(), total=total, restricted=restricted,
                net=total - restricted, liabilities=liabilities,
                positions=valued, details=details)


def _selected_snapshot(data, primary, end=False):
    key = 'end' if end else 'start'
    candidates = [s for s in data.get('snaps', []) if s.get('date') == primary.get(key + '_date')]
    if not end and data.get('baseline') and data['baseline'].get('date') == primary.get('start_date'):
        candidates.append(data['baseline'])
    expected = _number(primary.get(key + '_total'), '实际' + key + '净资产')
    matches = [s for s in candidates if _close(_number(s.get('total'), '历史净资产'), expected)]
    if not matches:
        raise ComparisonBlocked('找不到期间实际' + ('期末' if end else '期初') + '快照')
    signatures = {json.dumps(_details(s), sort_keys=True, ensure_ascii=False, allow_nan=False) for s in matches}
    if len(signatures) != 1:
        raise ComparisonBlocked('同日历史快照明细冲突，无法确定实际对照范围')
    return matches[0]


def _ids(details):
    ids = details.get('ledger_ids')
    if not isinstance(ids, list) or any(not isinstance(i, str) or not i for i in ids) or len(set(ids)) != len(ids):
        raise ComparisonBlocked('历史快照缺少完整、唯一的流水关联')
    return set(ids)


def _attribution(scopes, state):
    accounts, positions = defaultdict(set), defaultdict(set)
    rows = [p for scope in scopes for p, _ in scope['positions']]
    current = state.get('positions')
    if not isinstance(current, list):
        raise ComparisonBlocked('当前持仓归属资料缺失')
    rows += current
    for p in rows:
        if not isinstance(p, dict) or not p.get('account_id') or not p.get('asset_class'):
            raise ComparisonBlocked('持仓缺少可核对的账户归属')
        side = 'restricted' if p['asset_class'] == 'restricted' else 'included'
        accounts[p['account_id']].add(side)
        if p.get('id'):
            positions[p['id']].add(side)
    return accounts, positions


def _side(mapping, ident, label):
    values = mapping.get(ident, set())
    if len(values) != 1:
        raise ComparisonBlocked(label + ('混合受限与非受限资产，无法唯一归因' if len(values) > 1 else '缺少历史持仓归属，无法唯一归因'))
    return next(iter(values))


def _flows(data, beginning, ending, scopes):
    bd, ed = beginning['details'], ending['details']
    if not ed.get('cashflows_verified'):
        raise ComparisonBlocked('资金流尚未完整核对')
    start_ids, end_ids = _ids(bd), _ids(ed)
    if not start_ids <= end_ids:
        raise ComparisonBlocked('期间流水关联被删除或不完整')
    entries = data.get('entries')
    if not isinstance(entries, list):
        raise ComparisonBlocked('缺少资金流水记录')
    indexed = {}
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get('id'), str) or not entry['id'] or entry['id'] in indexed:
            raise ComparisonBlocked('资金流水编号缺失或重复')
        indexed[entry['id']] = entry
    if not end_ids <= indexed.keys():
        raise ComparisonBlocked('历史关联流水缺失，不能重建区间现金流')
    start, end = beginning['date'], ending['date']
    for ident in end_ids:
        dt = _day(indexed[ident].get('date'), '资金流水').isoformat()
        if dt > end or (ident in start_ids and dt > start):
            raise ComparisonBlocked('历史快照流水日期与关联边界冲突')
        if ident not in start_ids and dt < start:
            raise ComparisonBlocked('区间新增了期初之前的旧流水，历史关联无法完整复原')
    for entry in entries:
        dt = _day(entry.get('date'), '资金流水').isoformat()
        if start <= dt <= end and entry['id'] not in end_ids:
            raise ComparisonBlocked('区间流水未关联至历史期末快照，需先核对历史记录')
    accounts, position_sides = _attribution(scopes, data.get('state', {}))
    included, excluded, cross = [], [], []
    rows = sorted((indexed[i] for i in end_ids - start_ids), key=lambda e: (e['date'], str(e.get('created_at', '')), e['id']))
    for entry in rows:
        kind = entry.get('kind')
        base_flow = _number(entry.get('base_flow'), '流水历史折人民币资金流')
        row = dict(id=entry['id'], date=entry['date'], kind=kind,
                   account_id=entry.get('account_id'), target_account_id=entry.get('target_account_id'))
        if kind in ('income', 'expense'):
            if (kind == 'income' and base_flow <= 0) or (kind == 'expense' and base_flow >= 0):
                raise ComparisonBlocked('收入或支出历史资金流方向无效')
            if entry.get('currency') == 'CNY' and entry.get('amount') is not None and abs(abs(base_flow)-abs(_number(entry['amount'], '人民币原始金额'))) > EPSILON:
                raise ComparisonBlocked('人民币收支与折算金额不一致，请核对历史记账汇率')
            if entry.get('base_amount') is not None and not _close(abs(base_flow), _number(entry['base_amount'], '历史流水金额', True)):
                raise ComparisonBlocked('历史流水金额与资金流不一致')
            row['amount_cny'] = base_flow
            if _side(accounts, entry.get('account_id'), '收入支出账户') == 'restricted':
                row['reason'] = '仅属于受限账户的收入或支出，随受限余额一起剔除'
                excluded.append(row)
            else:
                included.append(row)
        elif kind == 'transfer':
            if abs(base_flow) > EPSILON:
                raise ComparisonBlocked('内部转账带有外部资金流，需先核对')
            source = _side(accounts, entry.get('account_id'), '转出账户')
            target = _side(accounts, entry.get('target_account_id'), '转入账户')
            if source != target:
                amount = _number(entry.get('base_amount'), '跨受限边界转账的历史折人民币金额', True)
                row['amount_cny'] = amount if source == 'restricted' else -amount
                row['reason'] = '受限资产转入对照范围' if source == 'restricted' else '对照资金转入受限资产'
                included.append(row)
                cross.append(dict(row))
        elif kind == 'adjustment':
            if entry.get('position_id'):
                side = _side(position_sides, entry['position_id'], '校正持仓')
                if entry.get('account_id') and _side(accounts, entry['account_id'], '校正账户') != side:
                    raise ComparisonBlocked('校正持仓与账户归属冲突')
            else:
                side = _side(accounts, entry.get('account_id'), '校正账户')
            if side != 'restricted':
                raise ComparisonBlocked('存在非受限资产校正，需先区分真实资金流与市场变动')
            row.update(amount_cny=base_flow, reason='仅受限持仓校正，随受限余额一起剔除')
            excluded.append(row)
        elif kind in ('dividend', 'buy', 'sell', 'fee'):
            if abs(base_flow) > EPSILON:
                raise ComparisonBlocked('分红、买卖或费用被记为外部资金流，需先核对')
            # Dividend is already part of portfolio value and the total-return proxy.
        else:
            raise ComparisonBlocked('存在无法识别的资金流水类型')
    return included, excluded, cross


def _benchmark_points(bundle, benchmark_id):
    if bundle.get('id') != benchmark_id:
        raise ComparisonBlocked('基准资料标识与所选基准不一致')
    expected = CURRENCIES.get(benchmark_id)
    if expected is None or bundle.get('currency') != expected:
        raise ComparisonBlocked('基准资料币种与所选基准不一致')
    if bundle.get('value_currency', 'CNY') != 'CNY' or bundle.get('native_currency', expected) != expected:
        raise ComparisonBlocked('基准资料未按人民币统一或原币标识冲突')
    raw = bundle.get('points')
    if not isinstance(raw, list):
        raise ComparisonBlocked('基准历史收盘资料格式无效')
    if not raw:
        return []
    as_of = _day(str(bundle.get('as_of', ''))[:10], '基准资料截止日')
    today = date.today()
    if as_of > today:
        raise ComparisonBlocked('基准资料截止日为未来日期')
    if bundle.get('fetched_at') and _day(str(bundle['fetched_at'])[:10], '基准获取日') > today:
        raise ComparisonBlocked('基准资料获取日为未来日期')
    points = {}
    for item in raw:
        if not isinstance(item, dict):
            raise ComparisonBlocked('基准历史收盘资料格式无效')
        dt = _day(item.get('date'), '基准收盘')
        if dt > today or dt > as_of:
            raise ComparisonBlocked('基准资料含未来收盘日期')
        value = _number(item.get('value_cny'), '基准人民币含息指数', True)
        clean = dict(date=dt.isoformat(), value_cny=value)
        if item.get('source_date') is not None:
            source_date = _day(item['source_date'], '原始基准来源')
            if source_date != dt:
                raise ComparisonBlocked('基准日期与原始收盘来源日期不一致')
            clean['source_date'] = source_date.isoformat()
        conversion = any(item.get(k) is not None for k in ('native_value', 'fx_rate', 'fx_date'))
        if expected != 'CNY' or conversion:
            native = _number(item.get('native_value'), '基准原币含息指数', True)
            if expected == 'CNY' and item.get('fx_rate') is None:
                rate, fx_date = 1.0, dt
            else:
                rate = _number(item.get('fx_rate'), '基准历史汇率', True)
                fx_date = _day(item.get('fx_date'), '基准历史汇率')
            if fx_date > dt or (dt - fx_date).days > 7:
                raise ComparisonBlocked('基准历史汇率日期超出可用范围')
            if expected == 'CNY' and abs(rate - 1) > EPSILON:
                raise ComparisonBlocked('人民币基准使用了非一比一汇率')
            if abs(value - native * rate) > max(1e-8, abs(value) * 1e-8):
                raise ComparisonBlocked('基准人民币值与原币及历史汇率不一致')
            clean.update(native_value=native, fx_rate=rate, fx_date=fx_date.isoformat())
        if clean['date'] in points and points[clean['date']] != clean:
            raise ComparisonBlocked('基准同日收盘数据存在重复冲突')
        points[clean['date']] = clean
    result = sorted(points.values(), key=lambda p: p['date'])
    if any((_day(b['date'], '基准') - _day(a['date'], '基准')).days > 14 for a, b in zip(result, result[1:])):
        raise ComparisonBlocked('基准原始收盘序列存在超过14天的资料缺口')
    return result


def _dietz(start, end, flows, start_date, end_date):
    days = (_day(end_date, '期末') - _day(start_date, '期初')).days
    net = math.fsum(f['amount_cny'] for f in flows)
    denominator = start + math.fsum(f['amount_cny'] * ((_day(end_date, '期末') - _day(f['date'], '资金流')).days / days) for f in flows) if days > 0 else None
    gain = end - start - net
    rate = gain / denominator if days > 0 and denominator > 0 else None
    if rate is not None and not math.isfinite(rate):
        raise ComparisonBlocked('收益计算超出有限数值范围')
    return gain, denominator, rate


def solve_xirr(cashflows):
    """Return the annualized rate only when dated, netted flows prove uniqueness."""
    amounts = defaultdict(float)
    for day, amount in cashflows:
        amounts[day] += amount
    terms = [(dt, value) for dt, value in sorted(amounts.items()) if abs(value) > EPSILON]
    signs = [1 if value > 0 else -1 for _, value in terms]
    changes = sum(a != b for a, b in zip(signs, signs[1:]))
    if changes != 1:
        return None, '同日合并后现金流不满足单次变号条件，无法确认XIRR唯一解'
    first_day = _day(terms[0][0], 'XIRR')
    offsets = [((_day(dt, 'XIRR') - first_day).days / 365, value) for dt, value in terms]
    def evaluate(y):
        # Normalize in log space, retaining the sign without exponent overflow.
        logs = [math.log(abs(amount)) - y * t for t, amount in offsets]
        maximum = max(logs)
        return math.fsum(math.copysign(math.exp(log_value - maximum), amount) for log_value, (_, amount) in zip(logs, offsets))
    lo, hi = -1.0, 1.0
    for _ in range(12):
        if evaluate(lo) * evaluate(hi) <= 0:
            break
        lo *= 2
        hi *= 2
    else:
        return None, 'XIRR唯一根超出可可靠表示的求解范围'
    flo = evaluate(lo)
    for _ in range(180):
        mid = (lo + hi) / 2
        fm = evaluate(mid)
        if flo * fm <= 0:
            hi = mid
        else:
            lo, flo = mid, fm
    try:
        result = math.expm1((lo + hi) / 2)
    except OverflowError:
        return None, 'XIRR超出有限数值范围'
    if not math.isfinite(result) or result <= -1:
        return None, 'XIRR超出有限数值范围'
    return result, None


def _unique_xirr(start, end, flows, start_date, end_date):
    days = (_day(end_date, '期末') - _day(start_date, '期初')).days
    if days < 365:
        return None, '不足365天，不展示年化XIRR'
    cashflows = [(start_date, -start)] + [(row['date'], -row['amount_cny']) for row in flows] + [(end_date, end)]
    return solve_xirr(cashflows)


def _simulate(start_value, start_date, end_date, points, flows):
    dates = [p['date'] for p in points]
    begin_index = bisect_right(dates, start_date) - 1
    finish_index = bisect_right(dates, end_date) - 1
    if begin_index < 0 or finish_index < 0:
        return None, '缺少不晚于实际边界的真实基准收盘'
    first, last = points[begin_index], points[finish_index]
    if (_day(start_date, '期初') - _day(first['date'], '基准')).days > 7:
        return None, '期初最近真实基准收盘距实际估值超过7天'
    if (_day(end_date, '期末') - _day(last['date'], '基准')).days > 7:
        return None, '期末最近真实基准收盘距实际估值超过7天'
    scheduled = defaultdict(list)
    pending = []
    annotated = []
    for flow in flows:
        execution_index = bisect_left(dates, flow['date'])
        execution = dates[execution_index] if execution_index < len(dates) and dates[execution_index] <= end_date else None
        row = dict(flow, execution_date=execution,
                   execution_lag_days=(_day(execution, '执行') - _day(flow['date'], '资金流')).days if execution else None,
                   pending=execution is None)
        annotated.append(row)
        (scheduled[execution] if execution else pending).append(row)
    units = start_value / first['value_cny']
    cash = 0.0
    values = {start_date: dict(benchmark=start_value, units=units, cash=cash, benchmark_date=first['date'])}
    last_price = first['value_cny']
    # Cash held between contribution and execution earns no proxy return. Withdrawals
    # execute at the next close; no negative units or cash are permitted at a close.
    for point in points[begin_index:finish_index + 1]:
        dt = point['date']
        if dt < start_date:
            continue
        last_price = point['value_cny']
        daily = defaultdict(list)
        for flow in scheduled.get(dt, []):
            daily[flow['date']].append(flow['amount_cny'])
        # Different original dates sharing a next close retain their ordering:
        # a later deposit cannot conceal an earlier impossible withdrawal.
        for original_date in sorted(daily):
            net = math.fsum(daily[original_date])
            if net < 0:
                remaining = units * last_price + cash + net
                if remaining < -EPSILON:
                    raise ComparisonBlocked('相同提款在基准执行日超过可用资产，不能假设借款或负份额')
                use_cash = min(cash, -net)
                cash -= use_cash
                units += (net + use_cash) / last_price
            elif net > 0:
                units += (net + cash) / last_price
                cash = 0.0
        if units < -EPSILON or cash < -EPSILON:
            raise ComparisonBlocked('现金流执行需要负份额或隐含借款')
        units = max(0.0, units)
        total = _number(units * last_price + cash, '模拟基准资产')
        values[dt] = dict(benchmark=total, units=units, cash=cash, benchmark_date=dt)
    # No next close before the end: deposits stay cash; withdrawals may use that
    # cash only. Group same-day flows under the same daily-close convention.
    pending_days = defaultdict(float)
    for row in pending:
        pending_days[row['date']] += row['amount_cny']
    for dt, net in sorted(pending_days.items()):
        cash += net
        if cash < -EPSILON:
            raise ComparisonBlocked('期末前提款尚无下一真实交易日，待投现金不足；不能倒用前一收盘卖出或借款')
        cash = max(0.0, cash)
        values[dt] = dict(benchmark=_number(units * last['value_cny'] + cash, '模拟基准资产'), units=units, cash=cash, benchmark_date=last['date'])
    finish = _number(units * last['value_cny'] + cash, '模拟基准期末资产')
    values[end_date] = dict(benchmark=finish, units=units, cash=cash, benchmark_date=last['date'])
    return dict(end=finish, values=values, flows=annotated, start_point=first,
                end_point=last, units=units, pending_cash=cash), None


def build_comparison(data, primary, benchmark_id, bundle):
    """Return a JSON-safe comparison; invalid/missing historical facts fail closed.

    `currency` identifies the native proxy currency; `value_currency` is CNY.
    Positive `difference` means actual unrestricted net assets ended higher.
    Rates are Modified Dietz over the actual cash-flow dates for both paths.
    """
    invalid_primary = not isinstance(primary, dict)
    primary = primary if isinstance(primary, dict) else {}
    result = dict(status='unavailable', reason=None, benchmark_id=benchmark_id if isinstance(benchmark_id, str) else None,
                  actual_start=None, actual_end=None, benchmark_end=None, difference=None,
                  actual_gain=None, benchmark_gain=None, actual_return=None, benchmark_return=None,
                  return_difference=None, actual_xirr=None, benchmark_xirr=None,
                  xirr_reasons=[], start_date=_safe_day(primary.get('start_date')), end_date=_safe_day(primary.get('end_date')),
                  flows=[], flow_summary=None, scope=None, source=None, series=[], issues=[],
                  method='同现金流、同实际估值边界的 Modified Dietz',
                  assumptions=['期初净资产在不晚于期初的最近真实基准收盘投入，边界收盘最多相差7天。',
                               '外部资金按当日或下一真实交易日收盘执行；期末未执行流入保留不计息现金。',
                               '期末未执行流出只使用待投现金；不允许借款或负份额。',
                               '使用含息总回报代理，分红不重复加为投入；代理基金费用已体现在其历史值中，未模拟个人税费、交易费与滑点。',
                               '剔除受限资产后的净资产保留实际负债净影响；基准只投入净本金，不复制实际融资杠杆。'])
    if invalid_primary or not isinstance(benchmark_id, str):
        result.update(status='blocked', reason='期间资料或基准标识格式无效')
        return result
    if benchmark_id == 'none':
        result['reason'] = '未选择基准'
        return result
    if not primary.get('available'):
        result['reason'] = str(primary.get('reason')) if primary.get('reason') else '该期间没有真实估值'
        return result
    if not isinstance(bundle, dict):
        result['reason'] = '基准历史资料暂不可用'
        return result
    result['source'] = {k: str(bundle[k]) if bundle.get(k) is not None else None for k in
                        ('id', 'name', 'currency', 'asset_class', 'source', 'source_url', 'basis', 'as_of', 'fetched_at')}
    result['source'].update(native_currency=str(bundle.get('native_currency') or bundle.get('currency') or ''), value_currency='CNY')
    result['issues'] = [str(item) for item in bundle.get('issues', [])] if isinstance(bundle.get('issues', []), list) else []
    try:
        if not isinstance(data, dict):
            raise ComparisonBlocked('期间历史资料格式无效')
        start_date, end_date = _day(primary.get('start_date'), '实际期初'), _day(primary.get('end_date'), '实际期末')
        if end_date <= start_date:
            result['reason'] = '不足两个不同日期的真实估值，不能对照收益'
            return result
        if end_date > date.today():
            raise ComparisonBlocked('实际估值日期在未来')
        start_raw = _selected_snapshot(data, primary)
        end_raw = _selected_snapshot(data, primary, end=True)
        beginning, ending = _scope_snapshot(start_raw), _scope_snapshot(end_raw)
        scopes_by_date = {beginning['date']: beginning, ending['date']: ending}
        for snapshot in data.get('snaps', []):
            if beginning['date'] < snapshot.get('date', '') < ending['date']:
                scope = _scope_snapshot(snapshot)
                if scope['date'] in scopes_by_date:
                    raise ComparisonBlocked('区间存在重复估值日期')
                scopes_by_date[scope['date']] = scope
        scopes = [scope for _, scope in sorted(scopes_by_date.items())]
        if beginning['net'] <= 0:
            raise ComparisonBlocked('剔除受限资产后的期初净资产非正，不能当作可投资本金')
        if ending['net'] < 0:
            raise ComparisonBlocked('剔除受限资产后的期末净资产为负，无法作无借款基准对照')
        flows, excluded, cross = _flows(data, beginning, ending, scopes)
        points = _benchmark_points(bundle, benchmark_id)
        if not points:
            result['reason'] = '基准缺少真实历史收盘资料'
            return result
        simulated, unavailable = _simulate(beginning['net'], beginning['date'], ending['date'], points, flows)
        if unavailable:
            result['reason'] = unavailable
            return result
        actual_gain, denominator, actual_rate = _dietz(beginning['net'], ending['net'], flows, beginning['date'], ending['date'])
        benchmark_gain, _, benchmark_rate = _dietz(beginning['net'], simulated['end'], flows, beginning['date'], ending['date'])
        actual_xirr, actual_reason = _unique_xirr(beginning['net'], ending['net'], flows, beginning['date'], ending['date'])
        benchmark_xirr, benchmark_reason = _unique_xirr(beginning['net'], simulated['end'], flows, beginning['date'], ending['date'])
        actual_values = {scope['date']: scope['net'] for scope in scopes}
        series = [dict(date=dt, actual=actual_values.get(dt), benchmark=simulated['values'].get(dt, {}).get('benchmark'),
                       benchmark_date=simulated['values'].get(dt, {}).get('benchmark_date'),
                       cash=simulated['values'].get(dt, {}).get('cash'))
                  for dt in sorted(set(actual_values) | set(simulated['values']))]
        def restricted_rows(scope):
            return [dict(id=p.get('id'), name=p.get('name'), account_id=p['account_id'], amount_cny=value)
                    for p, value in scope['positions'] if p['asset_class'] == 'restricted']
        net = math.fsum(row['amount_cny'] for row in flows)
        summary = dict(count=len(flows), inflows=math.fsum(max(0, row['amount_cny']) for row in flows),
                       outflows=-math.fsum(min(0, row['amount_cny']) for row in flows), net=net,
                       excluded_count=len(excluded), excluded_flows=excluded, cross_boundary_flows=cross,
                       delayed_count=sum((row['execution_lag_days'] or 0) > 0 for row in simulated['flows']),
                       pending_count=sum(row['pending'] for row in simulated['flows']), pending_cash=simulated['pending_cash'])
        result.update(status='available', reason='可按已核对的相同现金流对照', actual_start=beginning['net'], actual_end=ending['net'],
                      benchmark_end=simulated['end'], difference=ending['net'] - simulated['end'],
                      actual_gain=actual_gain, benchmark_gain=benchmark_gain, actual_return=actual_rate,
                      benchmark_return=benchmark_rate,
                      return_difference=actual_rate - benchmark_rate if actual_rate is not None and benchmark_rate is not None else None,
                      actual_xirr=actual_xirr, benchmark_xirr=benchmark_xirr,
                      xirr_reasons=[dict(path=path, reason=reason) for path, reason in [('actual', actual_reason), ('benchmark', benchmark_reason)] if reason],
                      flows=simulated['flows'], flow_summary=summary, series=series,
                      scope=dict(label='剔除受限资产后的净资产', start_total=beginning['total'], end_total=ending['total'],
                                 start_restricted=beginning['restricted'], end_restricted=ending['restricted'],
                                 start_liabilities=beginning['liabilities'], end_liabilities=ending['liabilities'],
                                 excluded_start_positions=restricted_rows(beginning), excluded_end_positions=restricted_rows(ending),
                                 denominator=denominator, leverage_replicated=False))
        result['source'].update(start_close_date=simulated['start_point']['date'], end_close_date=simulated['end_point']['date'],
                                start_close=simulated['start_point'], end_close=simulated['end_point'])
        if denominator is None or denominator <= 0:
            result['issues'].append('同口径有效投入资本非正，金额对照可用，Modified Dietz收益率保留为空。')
        if beginning['date'] != simulated['start_point']['date'] or ending['date'] != simulated['end_point']['date']:
            result['issues'].append('实际估值日与最近真实基准收盘日不同；未补造休市日价格。')
        # Ensure a strict JSON consumer never receives NaN/Infinity, even after arithmetic.
        json.dumps(result, allow_nan=False)
        return result
    except (ComparisonBlocked, ValueError, TypeError, KeyError, OverflowError) as exc:
        result.update(status='blocked', actual_start=None, actual_end=None, benchmark_end=None,
                      difference=None, actual_gain=None, benchmark_gain=None, actual_return=None,
                      benchmark_return=None, return_difference=None, actual_xirr=None, benchmark_xirr=None,
                      flows=[], flow_summary=None, scope=None, series=[], xirr_reasons=[])
        result['reason'] = str(exc) if isinstance(exc, ComparisonBlocked) else '历史资料格式或金额无法可靠复原，需先核对'
        return result
