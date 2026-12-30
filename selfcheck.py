"""Synthetic end-to-end smoke test by default. Live probes are explicit and read-only."""
import argparse
from contextlib import closing
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent


class Failed(Exception):
    pass


def health(port, deep=False):
    path = "/api/health/deep" if deep else "/api/health"
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=4)) as conn:
        conn.request("GET", path)
        response = conn.getresponse()
        if deep and response.status in (401, 403):
            return "access_denied"
        if response.status != 200:
            raise Failed(f"{path} HTTP {response.status}")
        report = json.loads(response.read(65536))
        if report.get("ok") is not True or (not deep and set(report)!={"ok","db_ok"}):
            raise Failed(f"{path} unhealthy")
        return "ok"


def offline():
    os.umask(0o077)
    # Import a clean code-only copy. Some modules derive cache paths from __file__.
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"HOME": tmp}, clear=True), \
            patch.object(sys, "path", [tmp, *sys.path]):
        root = Path(tmp)
        for source in ROOT.glob("*.py"):
            shutil.copyfile(source, root / source.name)
        data = root / "data"
        data.mkdir()
        with patch.object(socket.socket, "connect", side_effect=Failed("unexpected network access")) as network:
            import app
            day = app.today()
            fixture = dict(date=day, fx={"CNY": 1, "USD": 6},
                           accounts=[["Synthetic", "CNY", 1000, "wealth", "other"]],
                           stocks=[dict(account="Mock", name="Sample", symbol="SYNX", currency="USD",
                                        quantity=2, value=10, value_currency="USD")])
            store = app.Store(data / "assets.sqlite3",fixture=fixture)
            with patch.object(app, "fetch_fx_rates", return_value=(day, {"USD": 7}, "mock")), \
                    patch.object(store.integrations, "prime_stock_quotes", return_value=None), \
                    patch.object(store.integrations, "quote", return_value=(20, day, "USD", "mock")), \
                    patch.object(store.tools, "refresh_market", return_value=[]):
                results = app.sync_quotes(store, include_funds=False)
            state = store.overview()
            network.assert_not_called()
        if not results or any(item.get("ok") is not True for item in results) or state["health"]["errors"]:
            raise Failed("mock sync or valuation failed")
        if not 1279.99 <= state["total"] <= 1280.01:
            raise Failed("synthetic net worth outside expected bounds")
        with app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler) as server:
            server.auth = app.multiuser_auth.MultiUserAuth(data / "auth.sqlite3")
            server.store = store
            thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
            thread.start()
            try:
                status = health(server.server_port)
            finally:
                server.shutdown()
                thread.join()
        return dict(health=status, sync=len(results), errors=0, net_worth=state["total"])


def live():
    if os.getenv('JIEFOLIO_NETWORK')!='on' or 'market' not in os.getenv('JIEFOLIO_ADAPTERS','').split(','):
        raise Failed('Live checks require explicit network and market consent')
    basic = health(8765)
    deep = health(8765, deep=True)
    proc = subprocess.run([sys.executable, "-B", str(ROOT / "check_free_sources.py"), "--json"],
                          capture_output=True, timeout=180)
    if proc.returncode or json.loads(proc.stdout).get("ok") is not True:
        raise Failed("public source checks failed")
    return dict(health=basic, deep=deep, sources="ok")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--offline", action="store_true")
    modes.add_argument("--live", action="store_true")
    mode = "live" if parser.parse_args().live else "offline"
    try:
        checks = live() if mode == "live" else offline()
    except Exception as exc:
        # Provider errors can contain URLs, headers or response bodies.
        reason = str(exc) if isinstance(exc, Failed) else type(exc).__name__
        print(json.dumps(dict(ok=False, mode=mode, reason=reason)))
        return 1
    print(json.dumps(dict(ok=True, mode=mode, **checks)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
