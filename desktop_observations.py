"""Strict conversion of untrusted desktop observations; no ledger or auth access."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import math,re

TOS_PRICE_SOURCE = '嘉信 · Mac 客户端 · 最新持仓价'


def cash_only_reconciles(cash, net):
    # Decimal amounts keep an exact five-cent difference inside the limit.
    return (cash is not None and net is not None and cash >= 0 and net > 0
            and abs(Decimal(str(cash)) - Decimal(str(net))) <= Decimal('0.05'))


def tos_rows_reconcile(payload):
    """Recheck the actual USD rows, including pre-existing staged/applied copies."""
    try:
        reported = finite(payload['reported_total'])
        original = finite(payload['broker_valuation_total'])
        rows = payload['positions']
        if (payload.get('complete') is not True or payload['report_currency'] != 'USD'
                or not isinstance(rows, list) or not rows or min(original, reported) <= 0):
            return False
        cash, values, symbols = None, [], set()
        for row in rows:
            qty, px = finite(row['quantity']), finite(row['price'])
            if row['currency'] != 'USD' or qty <= 0 or px < 0:
                return False
            if row['symbol'] == '':
                if cash is not None or qty != 1 or row['asset_class'] != 'cash' or row['key'] != 'cash:USD':
                    return False
                cash = px
            else:
                if (row['asset_class'] in ('cash','liability') or px <= 0
                        or row['key'] != row['symbol'] + ':USD'
                        or not re.fullmatch(r'[A-Z][A-Z0-9.\-]{0,14}', row['symbol'])
                        or row['symbol'].endswith(('.HK','.SS','.SZ','.SH'))
                        or row.get('quote_source') != TOS_PRICE_SOURCE or row['symbol'] in symbols):
                    return False
                values.append(qty * px)
                symbols.add(row['symbol'])
        if cash is None:
            return False
        if not values:
            return (payload.get('verified_cash_only') is True and cash == original
                    and cash_only_reconciles(cash, reported))
        booked = math.fsum([cash, *values])
        # No market-price allowance for divergence introduced by our own conversion.
        return (math.isfinite(booked) and abs(booked - original) <= .01 + 1e-9
                and max(abs(booked - reported), abs(original - reported)) <= max(.5, reported * .001) + 1e-9)
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return False


def finite(value, *, optional=False):
    if optional and value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError('Invalid numeric observation')
    return float(value)


def observation_time(value: str, *, now: datetime | None = None) -> datetime:
    observed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if observed.tzinfo is None:
        raise ValueError('Missing observation timezone')
    age = ((now or datetime.now(timezone.utc)) - observed).total_seconds()
    if age < -5 or age > 120:
        raise ValueError('Stale observation; observation time is not market quote time')
    return observed


def normalize(raw: dict, *, now: datetime | None = None) -> dict:
    if raw.get('source') != 'thinkorswim_in_memory_probe' or raw.get('schema') != 1:
        raise ValueError('Unexpected source or schema')
    observation_time(raw['observed_at'], now=now)
    aliases = {'US$': 'USD', 'USD': 'USD', 'HK$': 'HKD', 'HKD': 'HKD', 'CNY': 'CNY'}
    currency = aliases.get(raw.get('currency'))
    if not currency:
        raise ValueError('Unknown account currency')
    if not isinstance(raw.get('positions'), list):
        raise ValueError('Empty observation cannot clear an existing account')
    rows, seen = [], set()
    for row in raw['positions']:
        symbol = row.get('symbol', '')
        # The experimental converter only handles plain stock/ETF symbols;
        # derivatives need contract multipliers and separate validation.
        if not re.fullmatch(r'[A-Z][A-Z0-9.\-]{0,14}', symbol):
            raise ValueError('Unsupported instrument; no derivative conversion')
        row_currency = aliases.get(row.get('currency'))
        if row_currency != currency:
            raise ValueError('Duplicate symbol or mixed currency needs reconciliation')
        quantity = finite(row.get('quantity'))
        unit_cost = finite(row.get('raw_cost_per_unit'), optional=True)
        total_cost = finite(row.get('raw_open_cost'), optional=True)
        value = finite(row.get('raw_market_value'), optional=True)
        # thinkorswim can retain closed positions alongside active ones.
        if (quantity == 0 and value is not None and abs(value) <= 1e-9
                and (total_cost is None or abs(total_cost) <= 1e-9)):
            continue
        if quantity <= 0:
            raise ValueError('Zero/short positions require explicit reconciliation')
        if symbol in seen:
            raise ValueError('Duplicate symbol or mixed currency needs reconciliation')
        seen.add(symbol)
        if unit_cost is not None and total_cost is not None:
            if abs(quantity * unit_cost - total_cost) > max(0.02, abs(total_cost) * 1e-8):
                raise ValueError('Per-share cost does not match total cost')
        if value is None or value <= 0:
            raise ValueError('Missing or invalid stock market value')
        rows.append({'symbol': symbol, 'currency': currency, 'quantity': quantity,
                     'cost_per_share': unit_cost, 'total_cost': total_cost,
                     'market_value': value, 'implied_price': value / quantity})
    cash = finite(raw.get('raw_cash_balance'), optional=True)
    net = finite(raw.get('raw_account_net_liq'), optional=True)
    stock_value = sum((row['market_value'] for row in rows), 0.0)
    if not rows:
        if not cash_only_reconciles(cash, net):
            raise ValueError('Empty observation cannot clear an existing account')
        difference = float(Decimal(str(net)) - Decimal(str(cash)))
    else:
        difference = None if cash is None or net is None else net - cash - stock_value
    return {'source': raw['source'], 'observed_at': raw['observed_at'],
            'client_account_id': str(raw['account_id']), 'account_reference': raw.get('account_reference'),
            'account_reference_kind': 'internal_code_not_account_number',
            'currency': currency, 'positions': rows, 'stock_market_value': stock_value,
            'cash_balance': cash, 'account_net_liq': net,
            'reconciliation_difference': difference,
            'reconciled': difference is not None and abs(difference) <= 0.05,
            'verified': False, 'cloud_write': False,
            'freshness': 'Local observation time; broker quote dates not yet verified'}
