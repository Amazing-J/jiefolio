#!/usr/bin/env python3
"""Check explicit public A-share samples without opening any portfolio or vault.

Sina quotes are an independent comparison, not a fallback price used by the app.
PDF checks prove link reachability and format only; no announcement facts are read.
"""
from datetime import datetime, timedelta, timezone
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys
import tempfile
import time
from urllib.request import Request, urlopen
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tencent_market
import cninfo_research

TZ = timezone(timedelta(hours=8))
SAMPLES = ('601398.SS', '601939.SS', '601088.SS', '600900.SS',
           '600028.SS', '600036.SS', '601006.SS', '601288.SS')


def reference_quote(symbol):
    code = ('sh' if symbol.endswith('.SS') else 'sz')+symbol[:6]
    url = 'https://hq.sinajs.cn/list='+code
    req = Request(url, headers={'User-Agent': 'Mozilla/5.0', 'Referer': 'https://finance.sina.com.cn/'})
    with urlopen(req, timeout=12) as response:
        raw = response.read(100_001)
    if len(raw) > 100_000:
        raise ValueError('reference response too large')
    text = raw.decode('gb18030')
    match = re.fullmatch(r'\s*var hq_str_'+code+r'="([^"\r\n]+)";\s*', text)
    if not match:
        raise ValueError('reference identity mismatch')
    fields = match.group(1).split(',')
    if len(fields) < 32:
        raise ValueError('reference fields incomplete')
    stamp = datetime.fromisoformat(fields[30]+'T'+fields[31]).replace(tzinfo=TZ)
    price = float(fields[3])
    previous_close = float(fields[2])
    if not previous_close > 0 or price < 0 or stamp > datetime.now(TZ)+timedelta(minutes=1):
        raise ValueError('reference price/time invalid')
    return dict(price=price or None, previous_close=previous_close,
                date=stamp.date().isoformat(), timestamp=stamp.isoformat(),
                source_url=url, raw_sha256=hashlib.sha256(raw).hexdigest())


def check_pdf(url):
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or parsed.netloc != 'static.cninfo.com.cn' or not parsed.path.lower().endswith('.pdf'):
        raise ValueError('unexpected original document URL')
    request = Request(url, headers={'User-Agent': 'Mozilla/5.0', 'Range': 'bytes=0-31'})
    with urlopen(request, timeout=15) as response:
        if urlsplit(response.geturl()).netloc != 'static.cninfo.com.cn':
            raise ValueError('unexpected PDF redirect')
        header = response.read(8)
        if not header.startswith(b'%PDF-'):
            raise ValueError('original link did not return PDF format')
    return dict(url=url, reachable_pdf=True, contents_reviewed=False)


def inspect(symbol):
    observed = datetime.now(TZ)
    market = tencent_market.fetch_market(symbol, 'CNY')
    notices = cninfo_research.fetch_research(symbol, 'CNY')
    quote = market.get('quote') or {}
    history = market.get('raw_history') or []
    events = notices.get('events') or []
    checks = dict(quote=bool(quote), raw_history=bool(history), announcements=bool(events),
                  adjusted_history_untouched=not market.get('history'),
                  announcement_content_unreviewed=all(e.get('original_verified') is False for e in events))
    out = dict(symbol=symbol, observed_at=observed.isoformat(timespec='seconds'),
               market=market, announcements=notices, checks=checks)
    try:
        ref = reference_quote(symbol)
        out['independent_quote'] = ref
        closed = history[-1] if history else {}
        if closed.get('date') and closed['date'] < ref['date']:
            compared, reference = closed['raw_close'], ref['previous_close']
            basis = 'last_completed_bar_vs_independent_previous_close'
            same_date = 0 < (datetime.fromisoformat(ref['date']).date()-datetime.fromisoformat(closed['date']).date()).days <= 10
        else:
            compared, reference = quote['price'], ref['price']
            basis = 'same_date_latest_snapshot'
            same_date = quote['date'] == ref['date']
        if reference is None:
            raise ValueError('independent current price unavailable; no completed-bar comparison')
        difference = abs(compared-reference)
        # Sequential snapshots can differ during trading. Outside the session,
        # allow only one cent; in-session allow max(one cent, 1% of the price).
        intraday = (9, 15) <= (observed.hour, observed.minute) < (15, 10)
        tolerance = max(.010001, reference*.01) if intraday and basis == 'same_date_latest_snapshot' else .010001
        checks['independent_quote'] = same_date and difference <= tolerance
        out['price_comparison'] = dict(difference=difference, tolerance=tolerance,
                                      date_alignment_valid=same_date, basis=basis,
                                      compared_price=compared, reference_price=reference)
    except Exception as exc:
        checks['independent_quote'] = False
        out['independent_quote_error'] = str(exc)[:250]
    pdf_event = next((e for e in events if e.get('document_url')), None)
    try:
        if not pdf_event:
            raise ValueError('no original PDF link returned')
        out['original_document'] = check_pdf(pdf_event['document_url'])
        checks['original_pdf_link'] = True
    except Exception as exc:
        checks['original_pdf_link'] = False
        out['original_document_error'] = str(exc)[:250]
    out['passed'] = all(checks.values())
    return out


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--symbols', default=','.join(SAMPLES))
    parser.add_argument('--output', help='Public diagnostic JSON output path')
    args = parser.parse_args()
    symbols = args.symbols.split(',')
    if not 1 <= len(symbols) <= 8 or any(not tencent_market.supports(s, 'CNY') for s in symbols):
        parser.error('provide one to eight supported A-share company symbols')
    path = Path(args.output) if args.output else Path(tempfile.mkdtemp(prefix='jiefolio-a-share-', dir='/tmp'))/'validation.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    report = dict(portfolio_accessed=False, started_at=datetime.now(TZ).isoformat(timespec='seconds'),
                  method='Sequential public samples; independent Sina snapshot; original PDF header only.', samples=[])
    for symbol in symbols:
        try:
            sample = inspect(symbol)
        except Exception as exc:
            sample = dict(symbol=symbol, passed=False, error=str(exc)[:250])
        report['samples'].append(sample)
        print(json.dumps(dict(symbol=symbol, passed=sample['passed'], checks=sample.get('checks'),
                              error=sample.get('error')), ensure_ascii=False), flush=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
        time.sleep(.5)
    report.update(finished_at=datetime.now(TZ).isoformat(timespec='seconds'),
                  passed=sum(s['passed'] for s in report['samples']), total=len(symbols))
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    print(json.dumps(dict(output=str(path), passed=report['passed'], total=report['total'], portfolio_accessed=False)), flush=True)
    return 0 if report['passed'] == report['total'] else 2


if __name__ == '__main__':
    import os
    if os.environ.get('JIEFOLIO_NETWORK','off')!='on' or 'market' not in os.environ.get('JIEFOLIO_ADAPTERS','manual,csv').split(','):
        raise SystemExit('This tool needs explicit network and market data consent.')

if __name__ == '__main__':
    raise SystemExit(main())
