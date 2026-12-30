#!/usr/bin/env python3
"""Read public research for an explicit sample; never reads a portfolio database."""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import tempfile

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app import fetch_json
from stock_research_data import fetch_research


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--symbol',default='ORBT')
    parser.add_argument('--currency',choices=['USD','HKD','CNY'],default='USD')
    args=parser.parse_args()
    root=Path(tempfile.mkdtemp(prefix='jiefolio-stock-public-'))
    def capture(url,headers=None):
        try:
            data=fetch_json(url,headers)
            (root/(hashlib.sha256(url.encode()).hexdigest()[:18]+'.json')).write_text(json.dumps(data,ensure_ascii=False))
            return data
        except Exception as exc:
            (root/(hashlib.sha256(url.encode()).hexdigest()[:18]+'.error')).write_text(url+'\n'+str(exc))
            raise
    result=fetch_research(args.symbol,args.currency,capture)
    (root/'research.json').write_text(json.dumps(result,ensure_ascii=False,indent=2))
    print(json.dumps(dict(directory=str(root),symbol=result.get('symbol'),coverage=result.get('coverage'),
          history_last=(result.get('history') or [{}])[-1],financials=result.get('financials'),
          events=(result.get('events') or [])[:2],errors=result.get('errors')),ensure_ascii=False),flush=True)
    if not result.get('history'):raise SystemExit('Public history unavailable; inspect source responses.')


if __name__ == '__main__':
    import os
    if os.environ.get('JIEFOLIO_NETWORK','off')!='on' or 'market' not in os.environ.get('JIEFOLIO_ADAPTERS','manual,csv').split(','):
        raise SystemExit('This tool needs explicit network and market data consent.')

if __name__=='__main__':main()
