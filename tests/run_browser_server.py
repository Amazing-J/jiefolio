"""Deterministic provider fixtures; never use this server for a real portfolio."""
import sys
import tempfile
from pathlib import Path
from datetime import datetime, date, timedelta, timezone
from urllib.parse import urlparse, unquote

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import app


def fake_fetch(url, headers=None):
    dt=date.fromisoformat(app.today())
    timestamp=lambda d:int(datetime.combine(d,datetime.min.time(),timezone.utc).timestamp())
    if "frankfurter" in url:
        return {"date":dt.isoformat(),"rates":{"CNY":6.68,"HKD":6.68/.85}}
    if "eastmoney" in url:
        return {"Data":{"LSJZList":[{"DWJZ":"1.2","FSRQ":dt.isoformat()}]}}
    symbol=unquote(urlparse(url).path.rsplit("/",1)[1])
    curr="USD" if symbol=="ORBT" else "HKD" if symbol.endswith(".HK") else "CNY"
    stamps=[timestamp(dt-timedelta(days=700)),timestamp(dt-timedelta(days=100)),timestamp(dt)]
    return {"chart":{"result":[{"meta":{"regularMarketPrice":100,"regularMarketTime":timestamp(dt),"currency":curr,"gmtoffset":0},
        "timestamp":stamps,"indicators":{"quote":[{"close":[80,90,100]}]},
        "events":{"dividends":{"one":{"date":timestamp(dt-timedelta(days=100)),"amount":3},"two":{"date":timestamp(dt-timedelta(days=200)),"amount":3}}}}]}}


app.fetch_json=fake_fetch
if __name__=='__main__':
    if '--demo' not in sys.argv:
        sys.argv.append('--demo')
    app.main()
