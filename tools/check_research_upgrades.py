#!/usr/bin/env python3
"""Public source + synthetic portfolio smoke; never opens a personal ledger."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import ssl
import sys
import tempfile
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import a_share_research
import earnings_changes
import fund_holdings_cache
import official_fund_holdings
import portfolio_diversification


def public_json(url):
    if urlsplit(url).hostname != 'datacenter.eastmoney.com':
        raise ValueError('unexpected public report source')
    context = ssl.create_default_context()
    try:
        import certifi
        context = ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        pass
    req = Request(url, headers={'User-Agent': 'Mozilla/5.0', 'Referer': 'https://emweb.securities.eastmoney.com/'})
    with urlopen(req, timeout=18, context=context) as response:
        raw = response.read(4_000_001)
    if len(raw) > 4_000_000:
        raise ValueError('public report response too large')
    return json.loads(raw)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--raw-dir', type=Path, help='Use saved public samples without network')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--cache-root', type=Path, help='Write only checked public fund originals here')
    args = parser.parse_args()
    root = Path(tempfile.mkdtemp(prefix='jiefolio-research-upgrades-', dir='/tmp'))
    cache_root = args.cache_root or root/'official-holdings'
    output = args.output or root/'validation.json'
    if args.raw_dir:
        def fund_reader(url):
            symbol = next(s for s, fund in official_fund_holdings.FUNDS.items() if fund['url'] == url)
            return json.loads((args.raw_dir/(symbol.lower()+'.json')).read_text())
        def financial_reader(url):
            report = parse_qs(urlsplit(url).query).get('reportName', [''])[0]
            key = {'RPT_F10_FINANCE_GINCOME': 'em_income', 'RPT_F10_FINANCE_GCASHFLOW': 'em_cash'}.get(report)
            if not key:
                raise OSError('optional company classification is not in the saved public sample')
            return json.loads((args.raw_dir/(key+'.json')).read_text())
    else:
        fund_reader, financial_reader = None, public_json
    if args.raw_dir:
        metadata = {m['key'].upper(): m for m in json.loads((args.raw_dir/'metadata.json').read_text()) if 'fetched_at' in m}
        for symbol in ('VOO', 'QQQ', 'QQQM'):
            fund_holdings_cache.write_original(symbol, fund_reader(official_fund_holdings.FUNDS[symbol]['url']),
                                              metadata[symbol]['fetched_at'], root=cache_root)
    else:
        fund_holdings_cache.refresh(['VOO', 'QQQ', 'QQQM'], root=cache_root, fetcher=fund_reader)
    snapshots = fund_holdings_cache.load_all(cache_root)
    print(json.dumps({'official_funds': {s: {'as_of': r['as_of'], 'rows': len(r['holdings']),
        'complete': r['complete'], 'stock_coverage': r['coverage']} for s, r in snapshots.items()}}, ensure_ascii=False), flush=True)
    positions = [dict(id=s, symbol=s, quote_symbol=s, currency='USD', base_value=value,
        asset_class='equity', strategy='index' if s != 'NVDA' else 'direct',
        include_allocation=True, name=s, account='synthetic public-source validation')
        for s, value in [('VOO', 25000), ('QQQM', 15000), ('QQQ', 10000), ('NVDA', 10000)]]
    state = dict(as_of=datetime.now(timezone.utc).isoformat(), positions=positions, steward={'issuers': []})
    risk = portfolio_diversification.build(state, holdings=snapshots)
    research = a_share_research.fetch_research('600900.SS', 'CNY', fetcher=financial_reader, modules=('financials',))
    earnings = earnings_changes.build(research)
    pairs = risk['fund_overlap']['pairs']
    checks = dict(official_sources=len(snapshots) == 3,
        full_fund_identity=all(s['official'] for s in snapshots.values()),
        signed_positions_not_normalized=all(not s.get('normalized') for s in snapshots.values()),
        no_false_hhi=risk['concentration']['hhi'] is None,
        dated_overlap=any((p.get('lower_bound') or 0) > 0 for p in pairs),
        date_mismatch_disclosed=any(p['status'] == 'different_dates' and p.get('shared_count', 0) > 0 for p in pairs),
        qualified_financial_comparisons=len(earnings['comparisons']) >= 2,
        cumulative_periods_explicit=any(r['period_type'] == 'year_to_date' and r.get('period_start') for r in research['financials']['reports']))
    report = dict(portfolio_accessed=False, observed_at=datetime.now(timezone.utc).isoformat(),
        checks=checks, passed=all(checks.values()), official_funds={s: {k: snap.get(k) for k in
            ('as_of','source_url','fetched_at','complete','coverage','published_weight_sum','errors','raw_sha256')}
            for s,snap in snapshots.items()},
        synthetic_portfolio=risk, financial_earnings=earnings,
        financial_source_attempts=research['source_attempts'])
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    print(json.dumps({'passed': report['passed'], 'checks': checks, 'output': str(output),
        'cache_root': str(cache_root), 'portfolio_accessed': False}, ensure_ascii=False), flush=True)
    return 0 if report['passed'] else 2


if __name__ == '__main__':
    import os
    if os.environ.get('JIEFOLIO_NETWORK','off')!='on' or 'market' not in os.environ.get('JIEFOLIO_ADAPTERS','manual,csv').split(','):
        raise SystemExit('This tool needs explicit network and market data consent.')

if __name__ == '__main__':
    raise SystemExit(main())
