from tests import support
"""Synthetic monthly attribution and HTTP write-boundary checks."""
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import annual_review
import app


def holdings(cash=12000, wealth=24000, bond=12000, pf=10000, qty=100, price=100, cost=8000):
    result = []
    for key, name, amount in (("cash", "活期", cash), ("wealth", "银行理财", wealth),
                              ("bond", "债券组合", bond), ("restricted", "公积金", pf),
                              ("equity", "指数基金", qty*price)):
        p = dict(id=key, asset_class=key, currency="CNY", base_value=amount, quantity=1, price=amount,
                 account_id=key, account=name, name=name)
        if key == "equity":
            p.update(quantity=qty, price=price, cost_basis=cost, exposure_group="global_index")
        result.append(p)
    return result


def snapshot(db, day, positions, *, archive=False, payroll=None):
    total = sum(p["base_value"] for p in positions)
    details = dict(positions=positions, categories={}, fx={}, ledger_ids=[], cashflows_verified=False)
    if archive:
        payload = dict(month=day[:7], snapshot_date=day, end_details=details, end_total=total,
                       confirmation=dict(payroll=payroll or {}))
        db.execute("INSERT INTO monthly_archives VALUES(?,?,?,?,?,?,?,?)",
                   (day, day[:7], 1, day, json.dumps(payload), "合成存档", day, day))
    else:
        db.execute("INSERT INTO snapshots VALUES(?,?,?,?,?)", (day, total, total, json.dumps(details), day))


def entry(db, day, kind, amount, note="", pid=None, qty=None):
    db.execute("""INSERT INTO ledger(id,date,kind,amount,currency,base_flow,note,created_at,base_amount,position_id,quantity)
                  VALUES(?,?,?,?,'CNY',?,?,?,?,?,?)""",
               (day+kind, day, kind, amount, amount if kind in ("income", "adjustment") else 0,
                note, day, amount, pid, qty))


class Panorama(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = app.Store(Path(tmp.name)/"synthetic.sqlite3", seed=False)
        with self.store.db() as db:
            db.execute("INSERT INTO fx VALUES('CNY',1,?,'合成','')", (app.today(),))

    def review(self, **params):
        return annual_review.panorama(self.store, dict(year="2025", **params))

    def test_archive_priority_last_valid_day_and_live_month(self):
        with self.store.db() as db:
            snapshot(db, "2025-09-30", holdings())
            snapshot(db, "2025-10-31", holdings(price=105), archive=True)
            snapshot(db, "2025-10-31", holdings(price=150))
            for m in ("11", "12"):
                for d in range(1, 30):
                    snapshot(db, f"2025-{m}-{d:02}", holdings(price=100+d))
            db.execute("INSERT INTO snapshots VALUES('2025-11-30',1,1,?,?)",
                       (json.dumps(dict(positions=[dict(base_value=None)])), "2025-11-30"))
        state = self.store.overview()
        state.update(as_of="2025-12-29T17:15:00", total=68000, positions=holdings())
        with patch.object(self.store, "overview", return_value=state):
            data = self.review(start="2025-10")
        oct_, nov, dec = data["months"]
        self.assertEqual((oct_["source"], oct_["equity_return"]), ("archive", 500))
        self.assertEqual(nov["date"], "2025-11-29")
        self.assertEqual(dec["status"], "in_progress")
        self.assertIsNone(dec["monthly_return"])
        self.assertEqual(data["summary"]["rate_months"], 2)
        self.assertEqual(len(data["daily"]), 29)
        self.assertEqual(data["daily"][-1]["total"], 68000)

    def test_internal_transfer_and_recurring_purchase_no_windfall(self):
        self.store.settings(dict.fromkeys(annual_review.DEFAULTS, 0))
        with self.store.db() as db:
            snapshot(db, "2024-12-31", holdings())
            snapshot(db, "2025-01-31", holdings(wealth=19000, qty=150, cost=13000))
            entry(db, "2025-01-20", "transfer", 5000)
            entry(db, "2025-01-21", "adjustment", 5000, "合成持仓校正")
        data = self.review()
        jan = data["months"][0]
        for key in ("investable_delta", "equity_return", "net_savings", "monthly_return"):
            self.assertEqual(jan[key], 0)
        self.assertEqual(len(data["audit_details"]), 1)
        self.assertIsNone(jan["salary_income"])
        self.assertIsNone(jan["implied_expense"])

    def test_payroll_no_double_count_dietz_compounding_and_provident(self):
        with self.store.db() as db:
            for key,rate in dict(cash=1.5,bank_wealth=2.5,bond=3).items():
                self.store.put_setting(db,key+'_yield_percent',rate)
            snapshot(db, "2024-12-31", holdings())
            snapshot(db, "2025-01-31", holdings(price=110, pf=10500, cash=16000), archive=True,
                     payroll=dict(net_salary=9000, net_scope="salary_only", long_cash=1000, long_cash_basis="net"))
            entry(db, "2025-01-01", "income", 10000, "工资与长期现金实际到账")
            entry(db, "2025-01-02", "dividend", 80, pid="equity")
            entry(db, "2025-02-20", "income", 8000, "薪资实发")
            snapshot(db, "2025-02-28", holdings(price=105, pf=11500, cash=16000))
        data = self.review(end="2025-02")
        a, b = data["months"]
        fixed = (14000*.015 + 24000*.025 + 12000*.03)/12
        savings = 5000-1080-fixed
        self.assertEqual(a["salary_income"], 10000)
        self.assertEqual(b["salary_income"], 8000)
        self.assertEqual((a["provident_fund_total"], a["provident_fund_delta"]), (10500, 500))
        self.assertEqual((a["investable"], a["investable_delta"]), (63000, 5000))
        self.assertAlmostEqual(a["fixed_cash_return"], fixed)
        self.assertAlmostEqual(a["equity_return"], 1080)
        self.assertAlmostEqual(a["net_savings"], savings)
        self.assertAlmostEqual(a["implied_expense"], 10000-savings)
        r1 = (1080+fixed)/(58000+savings/2)
        r2 = (-500+100)/(63000-50)
        self.assertAlmostEqual(a["monthly_return"], r1)
        self.assertAlmostEqual(b["monthly_return"], r2)
        self.assertAlmostEqual(data["summary"]["cumulative_return"], (1+r1)*(1+r2)-1)
        self.assertAlmostEqual(data["summary"]["simple_return"], (1080+fixed-400)/((58000+savings/2+62950)/2))

    def test_trades_sale_proceeds_fx_and_interest_override(self):
        with self.store.db() as db:
            start, end = holdings(), holdings(qty=80, price=110, cost=6400)
            for p, fx in ((start[-1], 7), (end[-1], 7.2)):
                p.update(currency="USD", base_value=p["base_value"]*fx)
            snapshot(db, "2024-12-31", start)
            snapshot(db, "2025-01-31", end)
            entry(db, "2025-01-15", "sell", 15500, pid="equity", qty=20)
            entry(db, "2025-01-16", "dividend", 55, "债券利息", pid="bond")
        row = self.review()["months"][0]
        self.assertAlmostEqual(row["equity_return"], 80*110*7.2-100*100*7+15500)
        self.assertEqual(row["bond_return"], 55)
        self.assertEqual(row["dividends"], [])

    def test_totals_only_do_not_turn_prior_unrealized_gains_into_income(self):
        with self.store.db() as db:
            db.execute("INSERT INTO snapshots VALUES('2024-12-31',68000,58000,'{}','2024-12-31')")
            snapshot(db, "2025-01-31", holdings())
            entry(db, "2025-01-15", "dividend", 75)
            entry(db, "2025-01-16", "income", 10000, "额外入账")
        row = self.review()["months"][0]
        self.assertTrue(row["estimated"])
        self.assertEqual(row["start_investable"], 58000)
        self.assertEqual(row["equity_return"], 75)
        self.assertIsNone(row["salary_income"])

    def test_other_restricted_balance_is_not_a_housing_fund_or_investment(self):
        with self.store.db() as db:
            snapshot(db, "2024-12-31", holdings())
            end = holdings(pf=11000)
            end.append(dict(end[3], id="locked", name="其他受限", account="其他受限", base_value=9000))
            snapshot(db, "2025-01-31", end)
        row = self.review()["months"][0]
        self.assertEqual(row["provident_fund_delta"], 1000)
        self.assertEqual(row["other_restricted_delta"], 9000)
        self.assertEqual(row["investable_delta"], 0)
        self.assertEqual(row["total"], 78000)

    def test_unpriced_month_end_cannot_be_bridged_and_no_fabricated_rate(self):
        with self.store.db() as db:
            for day in ("2024-12-31", "2025-01-31", "2025-02-28"):
                snapshot(db, day, holdings())
            self.store.put_setting(db, "pending_month_close:2025-01-31", True)
        data = self.review(end="2025-02")
        self.assertEqual([r["status"] for r in data["months"]], ["incomplete", "incomplete"])
        self.assertIsNone(data["summary"]["cumulative_return"])

    def test_missing_opening_gap_unknown_cost_and_nonpositive_capital(self):
        with self.store.db() as db:
            snapshot(db, "2025-01-31", holdings())
            snapshot(db, "2025-03-31", holdings(cost=None))
            snapshot(db, "2025-04-30", holdings(qty=110, price=101, cost=None))
            db.execute("INSERT INTO snapshots VALUES('2025-05-31',-100000,0,?,?)",
                       (json.dumps(dict(categories=dict(restricted=0, liability=-100000))), "2025-05-31"))
        a, b, c, d, e = self.review(end="2025-05")["months"]
        self.assertEqual([a["status"], b["status"], c["status"]], ["baseline", "missing", "baseline"])
        self.assertIsNone(c["monthly_return"])
        self.assertTrue(d["estimated"])
        self.assertAlmostEqual(d["equity_return"], 100)
        self.assertTrue(e["estimated"])
        self.assertIsNone(e["monthly_return"])
        with self.assertRaises(ValueError):
            self.review(start="2025-13")

    def test_settings_http_recomputes_only_and_keeps_old_interfaces(self):
        with self.store.db() as db:
            snapshot(db, "2024-12-31", holdings())
            snapshot(db, "2025-01-31", holdings())
        server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        server.auth, server.store = support.SignedIn(), self.store
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def api(path, body=None, status=200):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
            try:
                conn.request("POST" if body else "GET", "/api/"+path, json.dumps(body) if body else None,
                             support.headers(server))
                response = conn.getresponse()
                result = json.loads(response.read())
                self.assertEqual(response.status, status, result)
                return result
            finally:
                conn.close()

        def records():
            with self.store.db() as db:
                return {t: list(db.execute("SELECT * FROM "+t)) for t in
                        ("accounts", "positions", "ledger", "snapshots", "monthly_archives", "portfolio_baseline")}

        before = records()
        url = "review/panorama?year=2025"
        self.assertEqual(api(url)["rates"], annual_review.DEFAULTS)
        api("settings", {"cash_yield_percent": 3})
        api("settings", {"bond_yield_percent": -1, "cash_yield_percent": 8}, 400)
        result = api(url)
        self.assertEqual(result["rates"]["cash_yield_percent"], 3)
        self.assertEqual(result["months"][0]["cash_return"], 30)
        self.assertIn("primary", api("review?year=2025"))
        self.assertIn("end_details", api("monthly?month=2025-01"))
        self.assertEqual(records(), before)
