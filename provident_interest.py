"""Read-only nominal interest references for identified CNY housing-fund balances.

The current balance is not the daily balance history needed for an actual
settlement. Nothing in this module updates a position, setting or ledger.
"""
from datetime import date
import math
import re



def _number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def _day(value):
    try:
        return date.fromisoformat(str(value)[:10])
    except (ValueError, TypeError):
        return None


def _restricted(position):
    return position.get('asset_class') != 'liability' and (
        position.get('asset_class') == 'restricted' or position.get('exposure_group') == 'restricted')


def _identified(position):
    if position.get('currency') != 'CNY':
        return False
    fields = [value for key in ('name', 'account') if isinstance(value := position.get(key), str)]
    text = ' '.join(fields)
    if re.search(r'mpf|强积金|強積金|强制性公积金|強制性公積金', text, re.I):
        return False
    name = position.get('name')
    name = re.sub(r'\s+', '', name) if isinstance(name, str) else ''
    if '等受限' in name or re.search(r'公积金[／/、或及和].*受限', name):
        return False
    # A generic category caption is not evidence of the actual holding type.
    for value in fields:
        compact = re.sub(r'\s+', '', value)
        if '等受限' in compact or re.search(r'公积金[／/、或及和].*受限', compact):
            continue
        if '公积金' in compact:
            return True
    return False


def build(state, positions):
    """Build a reference from known holdings, without inventing accrued interest."""
    as_of = _day(state.get('as_of'))
    reference=state.get("settings",{}).get("provident_reference",{})
    rate=_number(reference.get("rate"))
    effective=_day(reference.get("effective"))
    if not effective or not as_of or effective>as_of or rate is None or not 0<=rate<=100:
        rate=None
    cycle_start=cycle_end=None
    records = []
    seen = set()
    matched_balance = 0.0
    unmatched_balance = 0.0
    matched_unknown = unmatched_unknown = False
    other_restricted = False
    for position in positions:
        ident = position.get('id')
        # Real ledger holdings have stable IDs. Without one there is no safe
        # way to distinguish an actual second balance from a duplicated row.
        if not isinstance(ident, (str, int)) or isinstance(ident, bool) or ident == '' or ident in seen:
            continue
        seen.add(ident)
        if not _restricted(position):
            continue
        balance = _number(position.get('base_value'))
        if balance is not None and balance <= 0:
            continue
        if not _identified(position):
            other_restricted = True
            if balance is None:
                unmatched_unknown = True
            else:
                unmatched_balance += balance
            continue
        if balance is None:
            matched_unknown = True
        else:
            matched_balance += balance
        day = _day(position.get('quote_date'))
        records.append(dict(id=ident, name=position.get('name') or '', account=position.get('account') or '',
                            balance_cny=balance, balance_as_of=day.isoformat() if day else None,
                            annual_static_interest_cny=None if balance is None or rate is None else balance*rate/100))
    balance = None if matched_unknown else matched_balance
    available = rate is not None and bool(records) and not matched_unknown and matched_balance > 0
    annual = matched_balance*rate/100 if available else None
    total = _number((state.get('exposure_allocation') or {}).get('total'))
    contribution = annual/total*100 if annual is not None and total is not None and total > 0 else None
    all_identified = available and not other_restricted and not unmatched_unknown
    # If supplied, the aggregate must also agree before one rate can represent
    # the entire restricted category in the scenario table.
    values = (state.get('exposure_allocation') or {}).get('values') or {}
    if 'restricted' in values:
        aggregate = _number(values['restricted'])
        all_identified = all_identified and aggregate is not None and math.isclose(aggregate, matched_balance, rel_tol=1e-9, abs_tol=0.005)
    note = "仅按已确认的年利率作静态测算，实际利息以到账记录为准。" if rate is not None else "未设置有效利率，不估算利息。"
    if matched_unknown:
        note += '已识别公积金中存在未知余额，未将缺失金额按零处理，也未给出完整静态利息。'
    if other_restricted:
        note += '其他受限资产未套用公积金利率。'
    return dict(available=available, balance_cny=balance, annual_rate_percent=rate,
                annual_static_interest_cny=annual, contribution_pp=contribution,
                cycle_start=cycle_start, cycle_end=cycle_end, settlement_date=cycle_end,
                source=dict(title="用户确认",reviewed_at=reference.get("effective")), positions=records, actual_interest_cny=None,
                unmatched_restricted_cny=None if unmatched_unknown else unmatched_balance,
                scenario_reference_percent=rate if all_identified else None,
                method="静态参考＝已记录余额×用户确认年利率。",
                note=note)
