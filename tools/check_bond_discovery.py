#!/usr/bin/env python3
"""Validate public bond-fund sources in an isolated temporary ledger."""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import Store
import bond_fund_data
import fund_discovery


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--per-category', type=int, choices=range(3, 31), default=6)
    parser.add_argument('--probe-dividends', action='store_true')
    args = parser.parse_args()
    root = Path(tempfile.mkdtemp(prefix='jiefolio-bond-live-'))
    if args.probe_dividends:
        for code in ('000084', '000032'):
            url = f'https://fundf10.eastmoney.com/fhsp_{code}.html'
            request = urllib.request.Request(url, headers=bond_fund_data.HEADERS)
            with urllib.request.urlopen(request, timeout=18) as response:
                content = response.read(8_000_000).decode(response.headers.get_content_charset() or 'utf-8')
            (root/f'fhsp_{code}.html').write_text(content)
            print(str(root/f'fhsp_{code}.html'), flush=True)
        return
    store = Store(root/'public-test.sqlite3', seed=False)
    fund_discovery.POOL_PER_CATEGORY = args.per_category

    def capture(url, *a, **kw):
        text = bond_fund_data.fetch_text(url, *a, **kw)
        name = hashlib.sha256(url.encode()).hexdigest()[:18]+'.txt'
        (root/name).write_text(text)
        return text

    fund_discovery.start_refresh(store, fetcher=capture, background=False)
    result = fund_discovery.summary(store)
    (root/'summary.json').write_text(json.dumps(result, ensure_ascii=False, indent=2))
    print(json.dumps(dict(directory=str(root), coverage=result['coverage'], market_date=result['market'].get('date'),
                         market_error=result['market'].get('error'), error=result['error'],
                         examples=[dict(code=f['code'], name=f['name'], category=f['category'], score=f.get('score'),
                                        date=f.get('nav_date'), issues=f.get('rank_issues'))
                                   for f in result['items'][:4]+result['unranked'][:6]]), ensure_ascii=False), flush=True)
    if not result['items']:
        raise SystemExit('No verified comparable fund ranks; inspect isolated public fixtures.')


if __name__ == '__main__':
    import os
    if os.environ.get('JIEFOLIO_NETWORK','off')!='on' or 'market' not in os.environ.get('JIEFOLIO_ADAPTERS','manual,csv').split(','):
        raise SystemExit('This tool needs explicit network and market data consent.')

if __name__ == '__main__':
    main()
