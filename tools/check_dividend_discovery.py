#!/usr/bin/env python3
"""Validate public dividend inputs using an isolated empty temporary ledger.

No existing account/configuration is opened. Passing the capture fetcher to
start_refresh disables the optional local native-quote refresh path.
"""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import Store
import dividend_discovery
import stock_research_data

SAMPLES = (('KO', 'USD'), ('0941.HK', 'HKD'), ('600036.SS', 'CNY'))


def selected_candidates(market='all', per_market=None, all_defaults=False):
    markets = ('USD', 'HKD', 'CNY') if market == 'all' else (market,)
    defaults = list(dividend_discovery.DEFAULT_CANDIDATES)
    selected = []
    for currency in markets:
        pool = [row for row in defaults if row[1] == currency]
        primary = next(symbol for symbol, curr in SAMPLES if curr == currency)
        if not all_defaults:
            pool.sort(key=lambda row: row[0] != primary)
        count = 8 if all_defaults else per_market or 1
        selected.extend(pool[:count])
    return tuple(selected)


def run(market='all', per_market=None, all_defaults=False, fetcher=None):
    selected = selected_candidates(market, per_market, all_defaults)
    root = Path(tempfile.mkdtemp(prefix='jiefolio-dividend-public-'))
    store = Store(root/'empty-public-test.sqlite3', seed=False)
    with store.db() as db:
        if any(db.execute('SELECT count(*) FROM '+table).fetchone()[0]
               for table in ('positions', 'watchlist', 'ledger', 'accounts')):
            raise ValueError('Public validation requires an empty isolated ledger')
    public_fetcher = fetcher or stock_research_data.fetch_json

    def capture(url):
        name = hashlib.sha256(url.encode()).hexdigest()[:18]
        try:
            payload = public_fetcher(url)
            (root/(name+'.json')).write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
            return payload
        except Exception as exc:
            (root/(name+'.error')).write_text(str(exc)[:500], encoding='utf-8')
            raise

    original = dividend_discovery.DEFAULT_CANDIDATES
    try:
        # Process-local test universe only; never write application defaults.
        dividend_discovery.DEFAULT_CANDIDATES = selected
        dividend_discovery.start_refresh(store, fetcher=capture, background=False)
        results = {currency: dividend_discovery.summary(store, currency)
                   for currency in dict.fromkeys(row[1] for row in selected)}
        control, cached = dividend_discovery._load(store)
    finally:
        dividend_discovery.DEFAULT_CANDIDATES = original
    (root/'summary.json').write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding='utf-8')
    preview = dict(directory=str(root), selected=[dict(symbol=row[0], currency=row[1]) for row in selected],
        markets={currency: dict(coverage=result['coverage'], as_of=result.get('as_of'), error=result.get('error'),
            examples=[dict(symbol=row['symbol'], score=row.get('score'), rank=row.get('rank'),
                date=(row.get('metrics') or {}).get('as_of'),
                issues=row.get('issues') or (row.get('eligibility') or {}).get('issues') or row.get('gaps', [])[:3])
                for row in (result['items']+result['unranked']+result['excluded'])[:3]])
            for currency, result in results.items()},
        inputs=[dict(symbol=row['symbol'], currency=row['currency'], issuer_id=row.get('issuer_id'),
            history_count=len(row.get('history') or []), history_end=(row.get('history') or [{}])[-1].get('date'),
            dividend_count=len(row.get('dividends') or []), dividend_coverage=row.get('dividend_coverage'),
            annual_reports=len((row.get('financials') or {}).get('reports') or []),
            errors=row.get('errors'), fetch_error=row.get('_error')) for row in cached])
    (root/'validation.json').write_text(json.dumps(preview, ensure_ascii=False, indent=2), encoding='utf-8')
    return preview


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--market', choices=('HKD', 'CNY', 'USD', 'all'), default='all',
                        help='默认all只取KO、0941.HK、600036.SS；单市场仅取对应一只样例')
    parser.add_argument('--per-market', type=int, choices=range(3, 9), help='各选定市场3至8只观察样本')
    parser.add_argument('--all-defaults', action='store_true', help='各选定市场采集全部8只默认观察样本')
    args = parser.parse_args()
    if args.all_defaults and args.per_market is not None:
        parser.error('--all-defaults与--per-market请只选一种')
    preview = run(args.market, args.per_market, args.all_defaults)
    print(json.dumps(preview, ensure_ascii=False), flush=True)
    if not all(row['history_count'] for row in preview['inputs']):
        raise SystemExit('Some public histories were unavailable; inspect isolated JSON and diagnostics.')


if __name__ == '__main__':
    import os
    if os.environ.get('JIEFOLIO_NETWORK','off')!='on' or 'market' not in os.environ.get('JIEFOLIO_ADAPTERS','manual,csv').split(','):
        raise SystemExit('This tool needs explicit network and market data consent.')

if __name__ == '__main__':
    main()
