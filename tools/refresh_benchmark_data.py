#!/usr/bin/env python3
"""Explicitly prepare public proxy benchmarks. No ledger, balances or holdings.

Example (temporary output, safe for a first public connectivity check):
  python3 tools/refresh_benchmark_data.py --cache benchmark-public.json --keys hs300 cgb
"""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import benchmark_data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--keys', nargs='+', choices=[item['id'] for item in benchmark_data.catalog()])
    parser.add_argument('--cache', type=Path, default=benchmark_data.CACHE_PATH,
                        help='public JSON output only (default: data/public/benchmark_history.json)')
    parser.add_argument('--scheduled', action='store_true', help='respect daily 08:45 and one 60-minute failed retry')
    args = parser.parse_args()
    result = benchmark_data.refresh(args.keys, cache_path=args.cache, force=not args.scheduled)
    result['cache_path'] = str(args.cache)
    result['items'] = [dict(id=key, status=bundle['status'], as_of=bundle.get('as_of'),
                            fetched_at=bundle.get('fetched_at'), observations=len(bundle['points']),
                            error=bundle.get('error'))
                       for key in (args.keys or [item['id'] for item in benchmark_data.catalog()])
                       for bundle in [benchmark_data.get(key, cache_path=args.cache)]]
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get('ok') else 1


if __name__ == '__main__':
    import os
    if os.environ.get('JIEFOLIO_NETWORK','off')!='on' or 'market' not in os.environ.get('JIEFOLIO_ADAPTERS','manual,csv').split(','):
        raise SystemExit('This tool needs explicit network and market data consent.')

if __name__ == '__main__':
    raise SystemExit(main())
