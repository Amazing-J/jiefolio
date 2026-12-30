from tests import support
"""Synthetic attribution, projection and HTTP integrity checks."""
import copy
import http.client
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

import annual_review
import app
import multiuser_auth
import personal_auth
import wealth_reports
import wealth_steward as steward


def point(price, rate, cash=0):
    positions = [dict(id="us", name="合成指数", account_id="a", asset_class="equity", currency="USD",
                      base_value=price*rate, quantity=1, price=price, exposure_group="sp500"),
                 dict(id="cash", name="现金", account_id="a", asset_class="cash", currency="USD",
                      base_value=cash*rate, quantity=1, price=cash),
                 dict(id="hk", name="港股", account_id="a", asset_class="equity", currency="HKD",
                      base_value=90, quantity=1, price=100)]
    return dict(positions=positions, fx={"USD": {"rate": rate}, "HKD": .9}, ledger_ids=[], cashflows_verified=True)


def entry(kind, amount, booked, **extra):
    return dict(id=kind, kind=kind, currency="USD", amount=amount, date="2025-01-15",
                base_flow=booked if kind == "income" else 0, base_amount=booked, note="", position_id="us", **extra)


class Attribution(unittest.TestCase):
    def setUp(self):
        self.opening, self.closing = point(100, 7), point(110, 7.5, 12)
        self.flows = [entry("dividend", 2, 14), entry("income", 10, 71)]
        self.closing["ledger_ids"] = [e["id"] for e in self.flows]

    def period(self):
        def snap(day, details):
            return dict(date=day, details=json.dumps(details), total=sum(p["base_value"] for p in details["positions"]))
        data = dict(state=dict(as_of="2025-02-01", accounts=[]), baseline=None, entries=self.flows,
                    snaps=[snap("2024-12-31", self.opening), snap("2025-01-31", self.closing)])
        return wealth_reports.period(data, "2025-01-01", "2025-01-31")

    def panorama(self):
        def anchor(day, details):
            return annual_review._anchor(day, sum(p["base_value"] for p in details["positions"]), details, "snapshot")
        row = annual_review._row("2025-01", anchor("2024-12-31", self.opening), anchor("2025-01-31", self.closing),
                                 None, self.flows, dict.fromkeys(annual_review.DEFAULTS, 0), False, False)
        return annual_review._summary([row])

    def test_custom_period_booking_fx_and_income_principal(self):
        report = self.period()
        split = report["return_attribution"]
        self.assertEqual(split["status"], "available")
        self.assertEqual(split["price_return_cny"], 75)
        self.assertEqual(split["dividend_return_cny"], 14)
        self.assertEqual(split["fx_return_cny"], 55)  # 50 opening, 4 income, 1 dividend
        self.assertEqual(split["total_return_cny"], report["residual"])
        self.assertEqual(split["by_currency"]["HKD"]["total_return_cny"], 0)
        # Neither the income nor the dividend has a cash-position link.
        self.assertEqual(self.panorama()["return_attribution"]["by_currency"], split["by_currency"])

    def test_record_only_fx_agrees_across_all_review_views(self):
        for kind, closing, expected in (("income", 200, 90), ("expense", 0, 10)):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                store = app.Store(Path(tmp)/"cash.db", seed=False)
                with store.db() as db:
                    db.execute("INSERT INTO fx VALUES('USD',8,?,'合成','')", (app.today(),))
                    account = store.account(db, "合成账户", "USD")
                    store.put_setting(db, "cash_yield_percent", 0)
                ident = store.transaction(dict(kind=kind, date="2025-01-15", amount=100, currency="USD",
                                               fx_rate=7.1, account_id=account, record_only=True))
                with store.db() as db:
                    self.assertIsNone(db.execute("SELECT cash_position_id FROM ledger WHERE id=?", (ident,)).fetchone()[0])
                    for day, units, rate, links in (("2024-12-31", 100, 7, []), ("2025-01-31", closing, 7.5, [ident])):
                        cash = dict(point(0, rate, units)["positions"][1], account_id=account)
                        details = dict(positions=[cash], ledger_ids=links, fx={"USD": {"rate": rate}}, cashflows_verified=True)
                        db.execute("INSERT INTO snapshots VALUES(?,?,?,?,?)",
                                   (day, units*rate, units*rate, json.dumps(details), day))
                monthly = store.tools.monthly_report("2025-01")
                custom = wealth_reports.period(wealth_reports.load(store), "2025-01-01", "2025-01-31")
                panorama = annual_review.panorama(store, dict(year="2025"))
                for report in (monthly, custom, panorama["months"][0], panorama["summary"]):
                    split = report["return_attribution"]
                    self.assertEqual(split["status"], "available")
                    self.assertAlmostEqual(split["price_return_cny"], 0)
                    self.assertAlmostEqual(split["fx_return_cny"], expected)
                    self.assertAlmostEqual(split["by_currency"]["USD"]["total_return_cny"], expected)
                    self.assertAlmostEqual(split["total_return_cny"], monthly["estimated_profit"])

    def test_external_flow_uses_signed_base_flow_once_and_requires_historical_rates(self):
        self.flows = [dict(entry("expense", 10, 71), base_flow=-71, base_amount=None)]
        for link in (None, "cash"):
            self.flows[0]["cash_position_id"] = link
            split = self.panorama()["return_attribution"]
            self.assertAlmostEqual(split["fx_return_cny"], 46)
        self.flows = [dict(entry("income", 10, 71), currency="HKD")]
        for endpoint in (self.opening, self.closing):
            endpoint["positions"] = [p for p in endpoint["positions"] if p["currency"] != "HKD"]
        del self.opening["fx"]["HKD"]
        split = self.panorama()["return_attribution"]
        self.assertEqual(split["status"], "unavailable")
        self.assertIsNone(split["fx_return_cny"])

    def test_annual_trade_and_interest_reconcile(self):
        self.closing["positions"][0].update(quantity=2, base_value=1650)
        self.flows += [entry("buy", 108, 756, quantity=1)]
        self.flows.append(dict(entry("dividend", 2, 14), position_id="cash"))
        summary = self.panorama()
        split = summary["return_attribution"]
        self.assertEqual(split["price_return_cny"], 90)
        self.assertEqual(split["dividend_return_cny"], 28)
        self.assertEqual(split["additional_fx_cny"], 6)  # 4 on income, 1 on each dividend
        self.assertEqual(split["fx_return_cny"], 104 + 6)
        self.assertEqual(split["total_return_cny"], summary["total_investment_return"] + 6)

    def test_annual_foreign_cash_translation_separate_from_yield(self):
        self.opening = point(100, 7, 40)
        self.closing = point(100, 7.5, 40)
        self.flows = []
        summary = self.panorama()
        split = summary["return_attribution"]
        self.assertAlmostEqual(split["additional_fx_cny"], 20)
        self.assertAlmostEqual(split["fx_return_cny"], 70)
        self.assertAlmostEqual(split["total_return_cny"], summary["total_investment_return"] + 20)

    def test_linked_equity_purchase_does_not_double_count_cash_fx(self):
        self.opening = point(100, 7, 100)
        self.closing = point(100, 7.5)
        self.closing["positions"][0].update(quantity=2, base_value=1500)
        self.flows = [entry("buy", 100, 710, quantity=1, cash_position_id="cash")]
        split = self.panorama()["return_attribution"]
        self.assertAlmostEqual(split["fx_return_cny"], 100)
        self.assertAlmostEqual(split["price_return_cny"], 0)

    def test_missing_start_or_end_fx_and_missing_booking(self):
        for endpoint in (self.opening, self.closing):
            original = endpoint["fx"]["USD"]
            for invalid in (None, {"rate": True}, 0, -1, float("nan"), float("inf")):
                endpoint["fx"]["USD"] = invalid
                for view in (self.period, self.panorama):
                    split = view()["return_attribution"]
                    self.assertEqual(split["status"], "unavailable")
                    self.assertIn("汇率", split["reason"])
                    self.assertTrue(all(split[k] is None for k in wealth_reports.RETURN_COMPONENTS))
            endpoint["fx"]["USD"] = original
        self.flows[0]["base_amount"] = None
        for view in (self.period, self.panorama):
            self.assertEqual(view()["return_attribution"]["status"], "unavailable")

    def test_automatic_archive_upgrade_does_not_add_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = app.Store(Path(tmp)/"fixture.db", seed=False)
            with store.db() as db:
                for day in ("2024-12-31","2025-01-31"):
                    db.execute("INSERT INTO snapshots VALUES(?,?,?,?,?)", (day,790,790,json.dumps(self.opening),day))
            report = store.tools.monthly_report("2025-01")
            report.pop("return_attribution")
            old = store.tools.archive("2025-01", automatic=True, report=report)
            self.assertEqual(store.tools.archive("2025-01", automatic=True), old)

    def test_monthly_archive_keeps_original_split(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = app.Store(Path(tmp)/"fake.db", seed=False)
            self.closing["ledger_ids"] = []
            with store.db() as db:
                for day, details in (("2024-12-31", self.opening), ("2025-01-31", self.closing)):
                    total = sum(p["base_value"] for p in details["positions"])
                    db.execute("INSERT INTO snapshots VALUES(?,?,?,?,?)", (day, total, total, json.dumps(details), day))
            report = store.tools.monthly_report("2025-01")
            self.assertEqual(report["return_attribution"]["total_return_cny"], report["estimated_profit"])
            archive = store.tools.archive("2025-01")
            with store.db() as db:
                db.execute("DELETE FROM snapshots")
            frozen = store.tools.monthly_report("2025-01", archive)
            self.assertEqual(frozen["return_attribution"], report["return_attribution"])


def leg(src="new_cash", dst="cash:CNY", amount=100):
    return {"from": src, "to": dst, "amount_cny": amount}


class Simulation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = app.Store(self.root/"fixture.db", seed=False)
        with self.store.db() as db:
            for c, rate in (("CNY", 1), ("USD", 7), ("HKD", .9)):
                db.execute("INSERT INTO fx VALUES(?,?,?,?,?)", (c, rate, app.today(), "合成", ""))
        def add(name, asset, amount, **kw):
            args = dict(name=name, account=name, currency="CNY", asset_class=asset, strategy="other",
                        quote_date=app.today(), quantity=1, price=amount, provider="manual")
            return self.store.save_position({**args, **kw})
        self.employer = add("激励", "equity", 100, symbol="ORBT", currency="USD", region="HK", strategy="direct")
        self.pf = add("公积金", "restricted", 20000)
        add("现金", "cash", 200)
        add("组合", "multi_asset", 100, lookthrough=dict(equity_pct=60, cash_pct=10, bond_pct=20, gold_pct=10,
                                                      regions=dict(us=50, cn=50, other=0), as_of=app.today()))
        with self.store.db() as db:
            ident = db.execute("SELECT account_id FROM positions WHERE id=?", (self.employer,)).fetchone()[0]
            for key, value in dict(employer_grant_accounts=[ident], cash_yield_percent=1.5, bond_yield_percent=3, red_line_policy=dict(employer_cap_pct=5), monthly_expenses=100,
                                   exposure_targets=dict(cash=20, bond=30, sp500=50),
                                   exposure_targets_confirmed=True).items():
                self.store.put_setting(db, key, value)
        self.state = self.store.overview()

    def test_projection_is_pure_and_shocks_compound(self):
        original = copy.deepcopy(self.state)
        result = steward.simulate(self.state, {"legs": [leg("holding:"+self.employer, "equity:USD", 700),
                                                       leg("cash:CNY", "fixed_income:HKD", 100), leg()]})
        self.assertEqual(original, self.state)
        a, b = result["before"], result["after"]
        self.assertEqual(a["red_lines"], self.state["steward"]["red_lines"])
        self.assertEqual(a["investable_net_worth_cny"], 1000)
        self.assertEqual(b["investable_net_worth_cny"], 1100)
        self.assertEqual(a["allocation"]["equity"]["weight_pct"], 76)
        self.assertEqual(a["allocation"]["cash"]["gap_pp"], -1)
        self.assertEqual(b["currency_cny"], dict(CNY=300, USD=700, HKD=100))
        self.assertEqual(b["region_cny"], dict(onshore=300, offshore=800))
        self.assertEqual(result["annual_income_delta_cny"], 3)
        self.assertEqual(len(result["transitions"]), len(a["red_lines"]["rows"]))
        self.assertIn(dict(id="employer", before="red", after="green"), result["transitions"])
        for side, losses in [(a, [35+30*.2875, 146, 350]), (b, [730*.2875+5, 6, 0])]:
            for key, loss in zip(("us_drop_cny_up","cnhk_drop","employer_halve"), losses):
                scenario = side["stress_tests"][key]
                self.assertAlmostEqual(scenario["drawdown_cny"], loss)
                self.assertAlmostEqual(scenario["drawdown_pct"], loss*100/side["investable_net_worth_cny"])
                self.assertAlmostEqual(scenario["post_shock_investable_cny"], side["investable_net_worth_cny"]-loss)
                self.assertEqual(scenario["onshore_cash_months"], 2)

    def test_dividend_coverage_and_debt(self):
        state = copy.deepcopy(self.state)
        state["positions"].append(dict(state["positions"][0], id="debt", asset_class="liability",
                                       currency="USD", base_value=-200, include_allocation=False))
        watches = [dict(ttm_yield=.04, positions=[dict(id=self.employer)])]
        result = steward.simulate(state, {"legs":[leg("holding:"+self.employer,"gold:USD",350)]}, watches=watches)
        self.assertEqual(result["annual_income_delta_cny"], -14)
        self.assertEqual(result["before"]["investable_net_worth_cny"], 800)
        self.assertEqual(result["before"]["currency_cny"]["USD"], 500)
        self.assertEqual(result["after"]["income_uncovered_cny"], 450)
        self.assertAlmostEqual(result["before"]["stress_tests"]["us_drop_cny_up"]["drawdown_cny"], 25+30*.2875)

    def test_invalid_legs_and_insufficient_funds(self):
        cases = [[leg(amount=x)] for x in [True, None, {}, [], "12", -1, 0, 10**500, float("inf"), float("nan")]]
        for legs in cases + [[], [leg()]*21, [dict(leg(), extra=True)], [leg("cash:CNY","cash:CNY")],
                             [leg(dst="holding:"+self.pf)], [leg("holding:absent")], [leg(dst="equity:EUR")],
                             [leg(src={})], [leg("cash:CNY","gold:CNY",110)]*2]:
            with self.assertRaises(ValueError):
                steward.simulate(self.state, {"legs": legs})
        for state, data in [(self.state, {"legs":[leg()], "account_id":"x"}),
                            (dict(self.state, valuation_partial=True), {"legs":[leg()]})]:
            with self.assertRaises(ValueError):
                steward.simulate(state, data)

    def test_http_auth_origin_viewer_bounds_and_no_database_writes(self):
        server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        server.store = self.store
        server.auth = multiuser_auth.MultiUserAuth(self.root/"auth.db")
        server.tenants = multiuser_auth.TenantRegistry(server.auth, self.store)
        user = server.auth.provision_primary("fixture", support.PASSWORD)
        support.open_registration(server.auth)
        origin = "http://127.0.0.1:"+str(server.server_port)
        token = server.auth.login("fixture", support.PASSWORD, origin)
        other = server.auth.register("secondary", "fake-password-1234")
        other_token = server.auth.login("secondary", "fake-password-1234", origin)
        other_cookie = personal_auth.cookie_name(origin)+"="+other_token
        server.tenants.for_user(server.auth.principal(other_token, origin))
        thread = threading.Thread(target=server.serve_forever, kwargs=dict(poll_interval=.01), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        def post(body=None, **headers):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
            args = {"Cookie":personal_auth.cookie_name(origin)+"="+token, "Origin":origin, "X-JieFolio-App":"1",
                    "X-JieFolio-Viewer":user, "Content-Type":"application/json", **headers}
            try:
                conn.request("POST", "/api/steward/simulate", body or json.dumps({"legs":[leg()]}),
                             {k:v for k,v in args.items() if v is not None})
                res = conn.getresponse()
                res.read()
                return res.status
            finally:
                conn.close()
        writes = []
        connect = sqlite3.connect
        def monitored(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(lambda sql: writes.append(sql.split()[0]) if sql.lstrip().upper().startswith(
                ("INSERT","UPDATE","DELETE","REPLACE","CREATE","ALTER","DROP")) else None)
            return db
        with patch("sqlite3.connect", monitored), patch.object(self.store, "capture", side_effect=AssertionError):
            self.assertEqual(post(Cookie=None), 401)
            self.assertEqual(post(Origin=None), 403)
            self.assertEqual(post(Origin="https://invalid.example.invalid"), 403)
            self.assertEqual(post(**{"X-JieFolio-App":None}), 403)
            self.assertEqual(post(**{"X-JieFolio-Viewer":"wrong"}), 409)
            for data in ('{"legs":[],"legs":[]}', '{"legs":[NaN]}', '{"legs":[Infinity]}',
                         '{"legs":[1e999]}', '[]', '['*1500+']'*1500, ' '*17000):
                self.assertEqual(post(data), 400)
            self.assertEqual(post(), 200)
            secondary = {"Cookie":other_cookie, "X-JieFolio-Viewer":other}
            self.assertEqual(post(**secondary), 200)
            cross = json.dumps({"legs":[leg("holding:"+self.employer)]})
            self.assertEqual(post(cross, **secondary), 400)
            self.assertEqual(post(cross), 200)
        self.assertEqual(writes, [])
