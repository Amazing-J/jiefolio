#!/usr/bin/env python3
"""Probe named public fund/index sources; no portfolio data or remote code execution."""
import argparse
from datetime import date, timedelta
import json
from pathlib import Path
import tempfile
import sys
import urllib.parse
import urllib.request


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--integration',action='store_true')
    args=parser.parse_args()
    root=Path(tempfile.mkdtemp(prefix='jiefolio-fund-sources-'))
    if args.integration:
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
        import market_sources
        result=market_sources.refresh()
        (root/'market_context.json').write_text(json.dumps(result,ensure_ascii=False,indent=2))
        print(json.dumps(dict(directory=str(root), source_version=result.get('source_version'),
            valuations=[{k:v.get(k) for k in ('code','value','as_of','sample_count','windows','error')} for v in result['valuations']]),
            ensure_ascii=False),flush=True)
        if not all(v['available'] for v in result['valuations']):
            raise SystemExit('CSI integration failed; inspect isolated source cache.')
        return
    end=date.today();start=end-timedelta(days=366)
    q=urllib.parse.urlencode(dict(indexCode='000300',startDate=start.strftime('%Y%m%d'),endDate=end.strftime('%Y%m%d')))
    cases=[('csi_pe','https://www.csindex.com.cn/csindex-home/perf/indexCsiDsPe?'+q),
           ('danjuan_detail','https://danjuanfunds.com/djapi/index_eva/detail/000300'),
           ('danjuan_pe','https://danjuanfunds.com/djapi/index_eva/pe_history/000300?day=all')]
    for name,url in cases:
        try:
            request=urllib.request.Request(url,headers={'User-Agent':'Mozilla/5.0','Referer':'https://www.csindex.com.cn/' if name.startswith('csi') else 'https://danjuanfunds.com/'})
            with urllib.request.urlopen(request,timeout=18) as response:
                raw=response.read(8_000_001)
            if len(raw)>8_000_000:raise ValueError('public response too large')
            text=raw.decode('utf-8-sig');(root/(name+'.txt')).write_text(text)
            obj=json.loads(text)
            if isinstance(obj,dict):
                preview={k:(dict(keys=list(v)[:16]) if isinstance(v,dict) else dict(count=len(v),first=v[:1]) if isinstance(v,list) else v) for k,v in obj.items()}
            else:preview=obj[:1]
            print(json.dumps(dict(name=name,directory=str(root),preview=preview),ensure_ascii=False)[:6500],flush=True)
        except Exception as exc:print(json.dumps(dict(name=name,directory=str(root),error=str(exc)),ensure_ascii=False),flush=True)


if __name__ == '__main__':
    import os
    if os.environ.get('JIEFOLIO_NETWORK','off')!='on' or 'market' not in os.environ.get('JIEFOLIO_ADAPTERS','manual,csv').split(','):
        raise SystemExit('This tool needs explicit network and market data consent.')

if __name__=='__main__':main()
