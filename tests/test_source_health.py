from tests import support
"""Tenant-local sync, status and valuation, with synthetic sources only."""
from datetime import datetime, timedelta
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import app
import connectors
import market_calendar
import multiuser_auth


class SyncTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = support.ScheduledStore(self.root / "synthetic.db", seed=False)
        self.fx = app.today(), {"USD": 7, "HKD": .9}, "合成"
        with self.store.db() as db:
            db.executemany("INSERT INTO fx VALUES(?,?,?,'合成','')",
                           [(code, rate, app.today()) for code, rate in (("USD", 7), ("CNY", 1), ("HKD", .9))])
        for target in ("dividend_public_cache.read_chart", "free_market_sources._http_get", "app.fetch_json"):
            stub = patch(target, side_effect=OSError("synthetic offline"))
            stub.start()
            self.addCleanup(stub.stop)

    def stock(self, currency="USD", symbol="SYNX"):
        day = market_calendar.last_session(currency, datetime.now(app.TZ)).isoformat()
        return self.store.save_position(dict(account="合成", name=symbol, currency=currency, symbol=symbol,
            provider="yahoo", asset_class="equity", quantity=2, price=10, quote_date=day))

    def test_unlinked_source_history_is_inactive(self):
        with self.store.db() as db:
            aid = self.store.account(db, "模拟", "CNY")
            db.execute("INSERT INTO account_links VALUES('futu','mock',?,1,NULL)", (aid,))
            app._record_sources(db, [dict(source_key="account:futu", ok=False, error="合成失败")])
        self.assertTrue(self.store.overview()["source_health"]["account:futu"]["active"])
        with self.store.db() as db:
            db.execute("DELETE FROM account_links WHERE external_id='mock'")
        row = self.store.overview()["source_health"]["account:futu"]
        self.assertFalse(row["active"])
        self.assertEqual(row["fail_streak"], 1)

    def test_one_failure_per_batch_then_scoped_recovery_after_restart(self):
        pid = self.stock()
        other = self.stock("HKD", "0700.HK")
        with patch.object(self.store.integrations, "profile", return_value=None), \
                patch.object(app, "public_quote", side_effect=app.PublicSourceDown("offline")), \
                patch.object(app, "fetch_fx_rates", return_value=self.fx):
            app.run_sync(self.store, "manual")
        self.store = support.ScheduledStore(self.store.path, seed=False)
        before = self.store.overview()["source_health"]
        self.assertEqual(before["stock:US"]["fail_streak"], 1)
        self.assertEqual(before["stock:US"]["error_class"], "source_down")
        day = market_calendar.last_session("US", datetime.now(app.TZ)).isoformat()
        with patch.object(self.store.integrations, "profile", return_value=None), \
                patch.object(app, "public_quote", return_value=(11, day, "USD", "合成")) as quote, \
                patch.object(app, "fetch_fx_rates") as fx, patch.object(self.store.integrations, "automatic") as accounts:
            app.run_sync(self.store, "retry", ["stock:US"])
            quote.assert_called_once_with("SYNX")
            fx.assert_not_called()
            accounts.assert_not_called()
        state = self.store.overview()
        rows = {r["id"]: r for r in state["positions"]}
        self.assertEqual((rows[pid]["price"], rows[pid]["sync_error"]), (11, ""))
        self.assertTrue(rows[other]["sync_error"])
        health = state["source_health"]
        self.assertEqual(before["stock:HK"], health["stock:HK"])
        self.assertEqual(before["fx"], health["fx"])
        us = health["stock:US"]
        self.assertEqual((us["last_error"], us["error_class"], us["fail_streak"]), ("", "", 0))
        self.assertTrue(us["last_ok_at"])
        self.assertEqual(us["last_observation_date"], day)

    def test_legacy_database_reopens_without_losing_existing_status(self):
        with self.store.db() as db:
            db.execute("DROP TABLE source_health")
            self.store.put_setting(db, "daily_update_status", dict(slot="old"))
            self.store.put_setting(db, "broker_account_updates", {})
        store = support.ScheduledStore(self.store.path, seed=False)
        state = store.overview()
        self.assertEqual(state["source_health"], {})
        self.assertEqual(state["settings"]["daily_update_status"], {"slot": "old"})
        self.assertEqual(state["settings"]["broker_account_updates"], {})
        with store.db() as db:
            store.put_setting(db, "fund_nav_last_check", dict(results=[dict(ok=False, error="合成")]))
        self.assertEqual(store.overview()["source_health"]["fund_nav"]["fail_streak"], 1)
        with store.db() as db:
            store.put_setting(db, "fund_nav_last_check", dict(results=[dict(ok=True, date=app.today())]))
        self.assertEqual(store.overview()["source_health"]["fund_nav"]["fail_streak"], 0)

    def test_account_only_preserves_other_provider_bindings(self):
        with self.store.db() as db:
            for provider in ("futu", "schwab"):
                aid = self.store.account(db, provider, "USD")
                db.execute("INSERT INTO account_links VALUES(?,?,?,1,NULL)", (provider, "synthetic", aid))
        with patch.object(self.store.integrations, "fetch", side_effect=app.AuthRequired("合成权限")) as fetch, \
                patch.object(app, "fetch_fx_rates") as fx, patch.object(self.store.tools, "refresh_market") as market:
            app.run_sync(self.store, "manual", ["account:futu"])
        fetch.assert_called_once_with("futu", automatic=True)
        fx.assert_not_called()
        market.assert_not_called()
        sources = self.store.overview()["source_health"]
        self.assertEqual(list(sources), ["account:futu"])
        self.assertEqual(sources["account:futu"]["error_class"], "auth_required")

    def test_scheduled_windows_and_fx_retry(self):
        self.stock("CNY", "600519.SS")
        self.stock()
        at = datetime.now(app.TZ).replace(hour=9, minute=5)
        close = market_calendar.last_session("CN", at).isoformat()
        with self.store.db() as db:
            db.execute("UPDATE positions SET quote_date=? WHERE currency='CNY'", (close,))
        def quote(symbol):
            curr = connectors.market_currency(symbol)
            return 12, market_calendar.last_session(curr, datetime.now(app.TZ)).isoformat(), curr, "合成"
        with patch.object(self.store.integrations, "profile", return_value=None), \
                patch.object(app, "public_quote", side_effect=quote) as public, \
                patch.object(app.market_radar, "refresh", return_value=[]), \
                patch.object(app, "fetch_fx_rates", side_effect=[OSError("offline"), self.fx, self.fx]):
            self.assertTrue(app.daily_update(self.store, at))
            public.assert_called_once_with("SYNX")
            self.assertEqual(self.store.overview()["source_health"]["fx"]["fail_streak"], 1)
            self.assertTrue(app.daily_update(self.store, at + timedelta(hours=1)))
            self.assertEqual(public.call_count, 1)
            self.assertEqual(self.store.overview()["source_health"]["fx"]["fail_streak"], 0)
            self.assertTrue(app.daily_update(self.store, at.replace(hour=16, minute=30)))
            self.assertIn("600519.SS", [c.args[0] for c in public.call_args_list])

    def test_background_recovery(self):
        def fail(_):
            raise RuntimeError("private")
        for fn in (fail, lambda _: True):
            self.assertTrue(app._start_background_job(self.store, "test", fn))
            self.store.background_jobs["test"].join(2)
        status = self.store.overview()["settings"]["background_job_status"]["test"]
        self.assertEqual(status["outcome"], "ok")
        self.assertNotIn("error_type", status)

    def unprice(self, pid):
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            self.store.allow_pending_quotes(db)
            db.execute("UPDATE positions SET price=NULL,quote_date=NULL WHERE id=?", (pid,))

    def test_partial_reference_is_read_only_and_never_archived(self):
        pid = self.stock()
        self.store.capture()
        self.unprice(pid)
        state = self.store.overview()
        self.assertEqual(state["estimated_position_ids"], [pid])
        self.assertEqual(state["valuation_coverage_pct"], 0)
        self.assertEqual((state["total"], state["allocation_total"]), (140, 140))
        self.assertFalse(state["valuation_complete"])
        self.assertTrue(state["valuation_partial"])
        self.assertTrue(state["allocation_views"]["rows"])
        self.assertTrue(state["advice"]["valuation_partial"])
        self.assertIsNone(state["performance"]["period_return"])
        with self.assertRaises(app.MissingValuation):
            self.store.capture()
        with self.assertRaises(ValueError):
            self.store.tools.archive()
        preview = app.collection_workflow.load(self.store)
        self.assertFalse(preview["ready"])
        self.assertTrue(any("报价" in item for item in preview["validation"]))
        with self.assertRaises(ValueError):
            app.collection_workflow.update(self.store, {"action": "freeze", "confirmed": True})
        with self.store.db() as db:
            self.assertIsNone(db.execute("SELECT price FROM positions WHERE id=?", (pid,)).fetchone()[0])
            db.execute("UPDATE positions SET symbol='DIFFERENT',quote_symbol='DIFFERENT'")
        self.assertIsNone(self.store.overview()["total"])

    def test_small_missing_fraction_and_missing_fx(self):
        pid = self.stock()
        self.unprice(pid)
        for i in range(19):
            self.store.save_position(dict(account="合成现金", name=str(i), currency="CNY", price=10,
                                         quantity=1, asset_class="cash", provider="manual", quote_date=app.today()))
        state = self.store.overview()
        self.assertEqual((state["valuation_coverage_pct"], state["total"]), (95, 190))
        self.assertEqual(state["unvalued_position_ids"], [pid])
        with self.assertRaises(app.MissingValuation):
            self.store.capture()
        self.assertFalse(app.collection_workflow.load(self.store)["ready"])
        with self.store.db() as db:
            db.execute("UPDATE positions SET currency='HKD' WHERE id=?", (pid,))
            db.execute("DELETE FROM fx WHERE currency='HKD'")
            db.execute("UPDATE positions SET price=10,quote_date=? WHERE id=?", (app.today(), pid))
        self.assertIsNone(self.store.overview()["total"])

    def test_settings_validate_tenant_and_payload_atomically(self):
        self.stock()
        aid = self.store.overview()["accounts"][0]["id"]
        values = dict(employer_grant_accounts=[aid], red_line_policy={"us_pct": 25},
                      vesting_schedule=[dict(account_id=aid, date="2028-02-01", shares=12, currency="USD")])
        self.store.settings(values)
        for invalid in (dict(employer_grant_accounts=["foreign"]), dict(red_line_policy={"us_pct": True}),
                        dict(red_line_policy={"limit": 25}), dict(red_line_policy={"us_pct": 101}),
                        dict(red_line_policy={"us_pct": float("nan")}), dict(vesting_schedule=[None]),
                        dict(vesting_schedule=[dict(date="bad")]),
                        dict(vesting_schedule=[dict(date=app.today(), shares=-1)])):
            with self.assertRaises(ValueError):
                self.store.settings(invalid)
        saved = self.store.overview()["settings"]
        self.assertEqual({k: saved[k] for k in values}, values)


class HealthHTTPTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        server = self.server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        server.store = support.ScheduledStore(root / "ledger.db", seed=False)
        server.public_origin = "https://synthetic.example.invalid"
        server.auth = multiuser_auth.MultiUserAuth(root / "auth.db")
        server.auth.provision_primary("owner", "synthetic-password")
        support.open_registration(server.auth)
        server.auth.register("reader", "synthetic-password")
        server.tenants = multiuser_auth.TenantRegistry(server.auth, server.store)
        threading.Thread(target=server.serve_forever, kwargs=dict(poll_interval=.02), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def request(self, path, *, user=None, local=False, data=None, proxy=False):
        origin = self.server.public_origin
        headers = {} if local else {"Host": "synthetic.example.invalid"}
        if proxy:
            headers["X-Forwarded-For"] = "192.0.2.1"
        if data is not None:
            headers.update({"Content-Type": "application/json", "X-JieFolio-App": "1", "Origin": origin})
        if user:
            token = self.server.auth.login(user, "synthetic-password", origin)
            headers["Cookie"] = app.personal_auth.set_cookie(origin, token).split(";")[0]
        con = HTTPConnection("127.0.0.1", self.server.server_port, timeout=4)
        try:
            con.request("GET" if data is None else "POST", path,
                        None if data is None else json.dumps(data), headers)
            response = con.getresponse()
            return response.status, json.loads(response.read())
        finally:
            con.close()

    def test_month_review_rejects_estimated_and_partial_totals_even_with_verified_flows(self):
        store = self.server.store
        with store.db() as db:
            db.execute("INSERT INTO fx VALUES('CNY',1,?,'合成','')", (app.today(),))
        pid = store.save_position(dict(account="合成", name="合成股票", currency="CNY", symbol="600000.SS",
            provider="yahoo", asset_class="equity", quantity=2, price=10, quote_date=app.today()))
        store.capture()
        with store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            store.allow_pending_quotes(db)
            db.execute("UPDATE positions SET price=NULL,quote_date=NULL WHERE id=?", (pid,))
        for coverage in (0, 95):
            if coverage == 95:
                with store.db() as db:
                    db.execute("DELETE FROM snapshots")
                for i in range(19):
                    store.save_position(dict(account="合成现金", name=str(i), currency="CNY", price=10,
                        quantity=1, asset_class="cash", provider="manual", quote_date=app.today()))
            with self.subTest(coverage=coverage):
                with store.db() as db:
                    store.put_setting(db, "cashflows_verified", True)
                state = store.overview()
                self.assertTrue(state["settings"]["cashflows_verified"])
                self.assertEqual(state["valuation_coverage_pct"], coverage)
                self.assertIsNotNone(state["total"])
                status, review = self.request("/api/review?mode=month", user="owner")
                self.assertEqual(status, 200)
                primary = review["primary"]
                self.assertFalse(primary["verified"])
                self.assertFalse(primary["available"])
                self.assertTrue(primary["reason"])
                self.assertIsNone(primary["period_return"])
                self.assertIsNone(primary["residual"])

    def test_public_health_never_advertises_release_metadata(self):
        with patch.dict(app.os.environ, {"JIEFOLIO_COMMIT":"a"*40}):
            self.assertEqual(self.request("/api/health")[1], dict(ok=True,db_ok=True))

    def test_public_and_admin_health_without_tenant_leaks(self):
        store = self.server.store
        with store.db() as db:
            store.put_setting(db, "daily_update_status", dict(slot="fixture", outcome="failed",
                              retry_providers={"secret": "sensitive"}))
            app._record_sources(db, [dict(ok=True)], "fx")
            app._record_sources(db, [dict(ok=False, error="private")], "stock:HK")
            for _ in range(3):
                app._record_sources(db, [dict(ok=False)], "account:futu")
        code, public = self.request("/api/health")
        self.assertEqual(code, 200)
        self.assertEqual(public,dict(ok=True,db_ok=True))
        self.assertNotIn("source_health", public)
        path = "/api/health/deep"
        self.assertEqual(self.request(path)[0], 401)
        self.assertEqual(self.request(path, local=True, proxy=True)[0], 403)
        self.assertEqual(self.request(path, user="reader")[0], 403)
        self.assertEqual(self.request(path, user="owner", proxy=True)[0],403)
        code,report=self.request(path,user="owner")
        self.assertEqual(code,200)
        self.assertEqual(report,dict(ok=True,db_ok=True,quick_check='ok'))
        self.assertEqual(self.request("/api/state", user="reader")[1]["source_health"], {})
        self.assertEqual(self.request("/api/state", user="owner")[1]["source_health"]["fx"]["fail_streak"], 0)
        store.path = store.path.parent / "missing.db"
        code, result = self.request("/api/health")
        self.assertEqual(code, 503)
        self.assertFalse(result["ok"] or result["db_ok"] or store.path.exists())

    def test_sync_api_accepts_empty_or_valid_scope_only(self):
        for value in ("fx", [], None, [True], ["fx", "foreign"]):
            self.assertEqual(self.request("/api/sync", user="owner", data={"scope": value})[0], 400)
        for data in ({}, {"scope": ["fx"]}):
            started = threading.Event()
            with patch.object(app, "run_sync", side_effect=lambda *args: started.set()) as sync:
                self.assertEqual(self.request("/api/sync", user="owner", data=data)[0], 202)
                self.assertTrue(started.wait(2))
                sync.assert_called_once_with(self.server.store, "manual", data.get("scope"))

def setUpModule():
    import unittest
    from unittest.mock import patch
    import runtime_policy
    adapters=patch.object(runtime_policy,'_enabled',runtime_policy.LOCAL | runtime_policy.EXTERNAL)
    adapters.start()
    unittest.addModuleCleanup(adapters.stop)
