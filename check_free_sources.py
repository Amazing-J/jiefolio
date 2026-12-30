#!/usr/bin/env python3
"""Read-only health probe for cloud free market sources and optional DB status.

Strictly read-only: never writes to any database, never reads account balances,
positions, ledgers, or credentials, and never prints secrets.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import sys
import time
from urllib.parse import quote

import app
import free_market_sources as fms
import stock_research_data

TZ = timezone(timedelta(hours=8))


def _timed(name, fn):
    started = time.monotonic()
    try:
        detail = fn()
        ok = True
    except Exception as exc:
        detail = f'{type(exc).__name__}: {str(exc)[:240]}'
        ok = False
    latency_ms = int(round((time.monotonic() - started) * 1000))
    return dict(name=name, ok=ok, latency_ms=latency_ms, detail=detail)


def _check_yahoo_direct_disabled():
    if app.YAHOO_DIRECT_ENABLED is not False:
        raise AssertionError('app.YAHOO_DIRECT_ENABLED is not False')
    if stock_research_data.YAHOO_DIRECT_ENABLED is not False:
        raise AssertionError('stock_research_data.YAHOO_DIRECT_ENABLED is not False')
    return 'app & stock_research_data YAHOO_DIRECT_ENABLED=False'


def _check_tencent_quote(sources):
    cn = sources.fetch_tencent_quote('600900.SS', 'CNY')
    if not (cn.get('price') and cn['price'] > 0):
        raise ValueError('600900.SS price missing')
    if cn.get('pe_ttm') is None or cn.get('pb') is None:
        raise ValueError(f"600900.SS pe_ttm/pb missing: pe={cn.get('pe_ttm')}, pb={cn.get('pb')}")
    hk = sources.fetch_tencent_quote('9990.HK', 'HKD')
    if not (hk.get('price') and hk['price'] > 0):
        raise ValueError('9990.HK price missing')
    if hk.get('pb') is not None:
        raise ValueError(f"9990.HK pb must be None, got {hk.get('pb')}")
    us = sources.fetch_tencent_quote('VOO', 'USD')
    if not (us.get('price') and us['price'] > 0):
        raise ValueError('VOO price missing')
    if us.get('pb') is not None:
        raise ValueError(f"VOO pb must be None, got {us.get('pb')}")
    return (
        f"600900.SS={cn['price']} (pe={cn['pe_ttm']}, pb={cn['pb']}, {cn['date']}); "
        f"9990.HK={hk['price']} ({hk['date']}); "
        f"VOO={us['price']} ({us['date']})"
    )


def _check_tencent_kline(sources, *, today_date=None):
    ref_day = today_date or datetime.now(TZ).date()
    fresh_floor = (ref_day - timedelta(days=30)).isoformat()
    parts = []
    for sym, curr in (('600900.SS', 'CNY'), ('9990.HK', 'HKD'), ('NVDA', 'USD'), ('ORBT', 'USD')):
        rows, meta = sources.fetch_tencent_kline(sym, curr, count=30)
        if not rows or len(rows) < 2:
            raise ValueError(f'{sym} kline returned insufficient bars ({len(rows) if rows else 0})')
        latest = rows[-1]['date']
        if latest < fresh_floor:
            raise ValueError(f'{sym} kline stale: latest={latest} < {fresh_floor} (ticker={meta.get("ticker")})')
        parts.append(f"{sym}[{meta.get('ticker')}]={len(rows)} bars, latest={latest}")
    return '; '.join(parts)


def _check_eastmoney_a_dividends(sources):
    div = sources.fetch_eastmoney_a_share_dividends('600900.SS')
    if not div.get('dividends'):
        raise ValueError('600900.SS dividends list empty')
    if not (isinstance(div.get('ttm_dividend'), (int, float)) and div['ttm_dividend'] > 0):
        raise ValueError(f"600900.SS ttm_dividend invalid: {div.get('ttm_dividend')}")
    return f"600900.SS ttm_dividend={div['ttm_dividend']}, count={len(div['dividends'])}"


def _check_eastmoney_hk_profile(sources):
    res = sources.fetch_eastmoney_hk_profile('9990.HK')
    name = (res.get('company') or {}).get('name')
    if not name:
        raise ValueError('9990.HK company name missing')
    return f'9990.HK name={name}'


def _check_eastmoney_us_profile(sources):
    res = sources.fetch_eastmoney_us_profile('NVDA')
    name = (res.get('company') or {}).get('name')
    if not name:
        raise ValueError('NVDA company name missing')
    return f'NVDA name={name}'


def _check_sec_edgar_financials(sources):
    res = sources.fetch_sec_edgar_financials('NVDA')
    reports = (res.get('financials') or {}).get('reports') or []
    if not reports:
        raise ValueError('NVDA SEC EDGAR reports empty')
    latest = reports[0]
    return f"NVDA reports={len(reports)}, latest={latest.get('period_end')} ({latest.get('currency')})"


def _check_prod_db_status(db_path):
    path = Path(db_path).resolve(strict=True)
    uri = f'file:{quote(str(path))}?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
        conn.row_factory = sqlite3.Row
        ht = conn.execute("SELECT last_sync, error FROM connections WHERE provider='hithink'").fetchone()
        daily_row = conn.execute("SELECT value FROM settings WHERE key='daily_update_status'").fetchone()
    issues = []
    ht_last = ht['last_sync'] if ht else None
    ht_err = (ht['error'] or '').strip() if ht else ''
    if ht_err:
        issues.append(f'hithink error={ht_err[:120]}')
    daily = json.loads(daily_row['value']) if daily_row and daily_row['value'] else {}
    profile_error = bool(daily.get('profile_error'))
    daily_errors = daily.get('errors') or []
    if profile_error:
        issues.append('daily_update_status.profile_error=True')
    if daily_errors:
        issues.append(f"daily_update_status.errors={daily_errors[:3]}")
    summary = (
        f"hithink_last_sync={ht_last}, hithink_error={ht_err!r}, "
        f"daily_outcome={daily.get('outcome')}, profile_error={profile_error}"
    )
    if issues:
        raise ValueError('; '.join(issues) + ' | ' + summary)
    return summary


def run_checks(*, db_path=None, sources=fms, today_date=None):
    checks = [
        _timed('yahoo_direct_disabled', _check_yahoo_direct_disabled),
        _timed('tencent_quote', lambda: _check_tencent_quote(sources)),
        _timed('tencent_kline', lambda: _check_tencent_kline(sources, today_date=today_date)),
        _timed('eastmoney_a_dividends', lambda: _check_eastmoney_a_dividends(sources)),
        _timed('eastmoney_hk_profile', lambda: _check_eastmoney_hk_profile(sources)),
        _timed('eastmoney_us_profile', lambda: _check_eastmoney_us_profile(sources)),
        _timed('sec_edgar_financials', lambda: _check_sec_edgar_financials(sources)),
    ]
    if db_path:
        checks.append(_timed('prod_db_status', lambda: _check_prod_db_status(db_path)))
    overall_ok = all(item['ok'] for item in checks)
    return dict(
        ok=overall_ok,
        checked_at=datetime.now(TZ).isoformat(timespec='seconds'),
        passed=sum(1 for item in checks if item['ok']),
        total=len(checks),
        checks=checks,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description='Read-only JieFolio free market sources health check.')
    parser.add_argument('--json', action='store_true', dest='as_json', help='Emit structured JSON output.')
    parser.add_argument('--db', default=None, help='Optional SQLite DB path for read-only status check.')
    args = parser.parse_args(argv)
    report = run_checks(db_path=args.db)
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for item in report['checks']:
            mark = 'PASS' if item['ok'] else 'FAIL'
            print(f"[{mark}] {item['name']} ({item['latency_ms']}ms): {item['detail']}")
        print(f"Summary: {report['passed']}/{report['total']} checks passed (ok={report['ok']})")
    return 0 if report['ok'] else 1


if __name__ == '__main__':
    import os
    if os.environ.get('JIEFOLIO_NETWORK','off')!='on' or 'market' not in os.environ.get('JIEFOLIO_ADAPTERS','manual,csv').split(','):
        raise SystemExit('This tool needs explicit network and market data consent.')

if __name__ == '__main__':
    sys.exit(main())
