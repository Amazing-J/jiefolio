from tests import support
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from datetime import date, timedelta
from unittest.mock import patch

from app import DEFAULT_TARGETS, Handler, Store, ThreadingHTTPServer, fund_quote, number, sync_quotes, today, yahoo_quote
from tests.synthetic_ledger import synthetic_store


class AssetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="jiefolio-tests-")
        self.opening_date = (date.fromisoformat(today()) - timedelta(days=1)).isoformat()
        self.store = synthetic_store(Path(self.tmp.name)/"assets.db", self.opening_date)

    def tearDown(self):
        self.tmp.cleanup()

    def snapshot(self, name="合成甲"):
        return next(p for p in self.store.overview()["positions"] if p["account"] == name)

    def create(self, **kwargs):
        return self.store.save_position({"account":"测试账户", "name":"测试股票", "currency":"CNY",
            "quantity":10,"price":20,"asset_class":"equity","strategy":"direct","provider":"manual",
            "quote_date":today(), **kwargs})

    def cash(self, account=None, amount=1000):
        aid = account or self.snapshot()["account_id"]
        self.store.transaction(dict(kind="income",date=today(),account_id=aid,currency="CNY",amount=amount))
        return aid

    def test_initial_total_reconciles_original_snapshot(self):
        s = self.store.overview()
        # CNY 13950.25 + HKD 140.21 × 0.85 + USD 30.25 × 7 + 受限 600.50
        self.assertAlmostEqual(s["total"],14881.6785,places=6)
        self.assertAlmostEqual(s["allocation_total"],14281.1785,places=6)
        self.assertEqual(s["health"]["pending"],4)
        self.assertFalse(s["settings"]["targets_confirmed"])
        self.assertIsNone(s["performance"]["period_return"])

    def test_us_ads_conversion_is_not_double_converted(self):
        p = next(p for p in self.store.overview()["positions"] if p["symbol"]=="SYNX")
        self.assertEqual(p["currency"],"USD")
        self.assertEqual(p["quantity"],2)
        self.assertAlmostEqual(p["price"],8.51275,places=6)
        self.assertAlmostEqual(p["base_value"],119.1785,places=6)

    def test_split_does_not_double_count_assets(self):
        original = self.snapshot("合成乙")
        before = self.store.overview()["total"]
        self.create(account_id=original["account_id"],name="测试基金",quantity=1000,price=1.2,
                    deduct_from_snapshot_id=original["id"])
        self.assertAlmostEqual(self.store.overview()["total"],before,places=6)
        after = next(p for p in self.store.overview()["positions"] if p["id"]==original["id"])
        self.assertAlmostEqual(after["native_value"],original["native_value"]-1200)

    def test_adjustment_display_is_bounded_to_local_corrections(self):
        self.create()
        self.cash()
        before = self.store.overview()
        ident = next(row["id"] for row in before["ledger"] if row["kind"] == "adjustment")
        income = next(row["id"] for row in before["ledger"] if row["kind"] == "income")
        display = dict(id=ident, category="sync", removed=True)
        for invalid in (dict(id="foreign"), dict(id=income), dict(category="income"), dict(removed="false")):
            with self.assertRaises(ValueError):
                self.store.settings({"adjustment_display": {**display, **invalid}})
        self.store.settings({"adjustment_display": display})
        after = self.store.overview()
        self.assertEqual(after["settings"]["adjustment_display"], {ident:dict(category="sync", removed=True)})
        for key in ("ledger", "total", "performance", "snapshots"):
            self.assertEqual(before[key], after[key])

    def test_full_split_deactivates_snapshot(self):
        p = self.snapshot("合成乙")
        self.create(account_id=p["account_id"],quantity=p["native_value"],price=1,deduct_from_snapshot_id=p["id"])
        self.assertFalse(any(x["id"]==p["id"] for x in self.store.overview()["positions"]))

    def test_cross_currency_split_conserves_wealth(self):
        p=self.snapshot("合成丁")
        before=self.store.overview()["total"]
        self.create(account_id=p["account_id"],currency="HKD",quantity=100,price=100,deduct_from_snapshot_id=p["id"])
        self.assertAlmostEqual(self.store.overview()["total"],before,places=6)
        after=next(x for x in self.store.overview()["positions"] if x["id"]==p["id"])
        self.assertAlmostEqual(after["native_value"],p["native_value"]-8500,places=6)

    def test_cross_currency_csv_reuses_account(self):
        before=self.store.overview()
        text="account,name,currency,quantity,price\n合成丁,测试港股,HKD,100,100\n"
        self.store.csv_import(text,commit=True)
        after=self.store.overview()
        self.assertAlmostEqual(after["total"],before["total"],places=6)
        self.assertEqual(len(after["accounts"]),len(before["accounts"]))

    def test_amount_only_trade_and_watch_buy_preserve_balance(self):
        pid=self.create(name="合成金额产品", symbol="600000.SS", asset_class="wealth",
                        quantity=1, price=1000, amount_only=True)
        aid=next(p["account_id"] for p in self.store.overview()["positions"] if p["id"]==pid)
        self.cash(aid,500)
        watch=self.store.tools.save_watch(dict(name="同代码",currency="CNY",symbol="600000.SS",
                                                 asset_class="equity",provider="yahoo",strategy="direct"))
        before=self.store.overview()
        order=dict(date=today(),account_id=aid,position_id=pid,currency="CNY",amount=100,quantity=1,price=100)
        for kind in ("buy","sell"):
            with self.assertRaisesRegex(ValueError,"按金额"):
                self.store.transaction(dict(order,kind=kind))
        with self.assertRaisesRegex(ValueError,"按金额"):
            self.store.tools.buy_watch(watch,order)
        after=self.store.overview()
        self.assertEqual(after["total"],before["total"])
        self.assertEqual(after["ledger"],before["ledger"])
        self.assertTrue(next(p["amount_only"] for p in after["positions"] if p["id"]==pid))

    def test_invalid_split_rolls_back(self):
        p = self.snapshot("合成乙")
        before = self.store.overview()
        with self.assertRaises(ValueError):
            self.create(account_id=p["account_id"],price=1e9,deduct_from_snapshot_id=p["id"])
        self.assertEqual(len(self.store.overview()["positions"]),len(before["positions"]))
        self.assertEqual(self.store.overview()["total"],before["total"])

    def test_amount_only_manual_product_needs_no_share_split(self):
        before=self.store.overview()
        p=self.snapshot('合成甲')
        with self.store.db() as db:
            self.store.put_setting(db,'amount_only_positions',[p['id']])
        after=self.store.overview()
        amount=next(x for x in after['positions'] if x['id']==p['id'])
        self.assertEqual(amount['quote_status'],'amount')
        self.assertIsNone(amount['cost_profit'])
        self.assertEqual(after['total'],before['total'])
        self.assertEqual(after['ledger'],before['ledger'])
        self.assertEqual(after['health']['pending'],before['health']['pending']-1)

    def test_screenshot_cost_is_labelled_estimated_without_changing_asset_value(self):
        pid=self.create(quantity=10,price=20,cost_basis=300)
        before=self.store.overview()
        with self.store.db() as db:
            self.store.put_setting(db,'position_cost_sources',{pid:dict(basis=300,quantity=10,estimated=True,source='截图')})
        after=self.store.overview()
        stock=next(p for p in after['positions'] if p['id']==pid)
        self.assertEqual(stock['unit_cost'],30)
        self.assertEqual(stock['cost_profit'],-100)
        self.assertTrue(stock['cost_basis_is_estimate'])
        self.assertEqual(after['total'],before['total'])
        self.assertEqual(after['ledger'],before['ledger'])
        with self.store.db() as db:
            db.execute('UPDATE positions SET cost_basis=250 WHERE id=?',(pid,))
        stock=next(p for p in self.store.overview()['positions'] if p['id']==pid)
        self.assertFalse(stock['cost_basis_is_estimate'])
        self.assertEqual(stock['unit_cost'],25)

    def test_fractional_stock_unit_cost_round_trip_is_not_divided_twice(self):
        pid=self.create(quantity=2.5707,price=694.7485120784222,unit_cost='700.16')
        p=next(x for x in self.store.overview()['positions'] if x['id']==pid)
        self.assertAlmostEqual(p['cost_basis'],1799.901312,places=8)
        self.assertAlmostEqual(p['unit_cost'],700.16,places=8)
        self.assertAlmostEqual(p['cost_profit'],-13.911312,places=6)
        self.create(quantity=2,price=1,unit_cost=0)
        unknown=self.create(quantity=2,price=1,unit_cost='')
        self.assertIsNone(next(x for x in self.store.overview()['positions'] if x['id']==unknown)['cost_basis'])
        with self.assertRaises(ValueError):self.create(quantity=2,price=1,unit_cost=10,cost_basis=10)
        total=self.create(quantity=2,price=1,cost_basis=10)
        self.assertEqual(next(x for x in self.store.overview()['positions'] if x['id']==total)['unit_cost'],5)

    def test_multi_asset_combination_is_not_counted_as_equity_or_bond(self):
        before=self.store.overview()
        self.create(name='投顾组合',quantity=1,price=100,asset_class='multi_asset')
        state=self.store.overview()
        self.assertEqual(state['categories']['multi_asset'],100)
        self.assertEqual(state['categories']['equity'],before['categories']['equity'])
        self.assertEqual(state['categories']['bond'],before['categories']['bond'])
        self.assertAlmostEqual(state['total']-before['total'],100)
        self.assertEqual(state['settings']['targets']['multi_asset'],0)

    def test_income_is_not_investment_return(self):
        self.cash(amount=875.25)
        self.assertAlmostEqual(self.store.overview()["performance"]["estimated_profit"],0,places=6)

    def test_employer_grant_zero_cost_is_not_shown_as_entire_market_value_profit(self):
        stock=next(p for p in self.store.overview()['positions'] if p['symbol']=='SYNX')
        before=self.store.overview()
        with self.store.db() as db:
            self.store.put_setting(db,'employer_grant_accounts',[stock['account_id']])
            db.execute('UPDATE positions SET cost_basis=0 WHERE account_id=?',(stock['account_id'],))
        state=self.store.overview()
        grant=next(p for p in state['positions'] if p['id']==stock['id'])
        self.assertTrue(grant['employer_grant'])
        self.assertEqual(grant['cost_basis'],0)
        self.assertIsNone(grant['cost_profit'])
        self.assertEqual(state['total'],before['total'])
        self.assertEqual(state['ledger'],before['ledger'])
        self.assertEqual(state['performance']['estimated_profit'],before['performance']['estimated_profit'])

    def test_income_idempotency(self):
        aid=self.snapshot()["account_id"]
        t=dict(kind="income",date=today(),account_id=aid,currency="CNY",amount=500,request_id="one-request")
        self.store.transaction(t);self.store.transaction(t)
        self.assertEqual(self.store.overview()["performance"]["income"],500)

    def test_expense_is_not_investment_loss(self):
        aid=self.cash(amount=1000)
        self.store.transaction(dict(kind="expense",date=today(),account_id=aid,currency="CNY",amount=300))
        s=self.store.overview()
        self.assertEqual(s["performance"]["expense"],300)
        self.assertAlmostEqual(s["performance"]["estimated_profit"],0,places=6)

    def test_transfer_does_not_change_total(self):
        aid=self.cash(amount=1000)
        before=self.store.overview()["total"]
        target=self.snapshot("合成丙")["account_id"]
        self.store.transaction(dict(kind="transfer",date=today(),account_id=aid,target_account_id=target,currency="CNY",amount=400))
        self.assertAlmostEqual(self.store.overview()["total"],before)

    def test_insufficient_cash_does_not_spend_bank_wealth(self):
        with self.assertRaises(ValueError):
            self.store.transaction(dict(kind="expense",date=today(),account_id=self.snapshot()["account_id"],currency="CNY",amount=100))
        self.assertEqual(self.store.overview()["ledger"],[])

    def test_buy_and_sell_conserve_wealth_at_quote_price(self):
        aid=self.cash(amount=1000)
        pid=self.create(account_id=aid,quantity=0,price=20,cost_basis=0)
        before=self.store.overview()["total"]
        self.store.transaction(dict(kind="buy",date=today(),account_id=aid,position_id=pid,currency="CNY",quantity=10,price=20,amount=200))
        self.assertAlmostEqual(self.store.overview()["total"],before)
        self.store.transaction(dict(kind="sell",date=today(),account_id=aid,position_id=pid,currency="CNY",quantity=4,price=20,amount=80))
        self.assertAlmostEqual(self.store.overview()["total"],before)
        p=next(p for p in self.store.overview()["positions"] if p["id"]==pid)
        self.assertEqual(p["quantity"],6)
        self.assertEqual(p["cost_basis"],120)

    def test_oversell_is_rejected(self):
        pid=self.create(quantity=1)
        p=next(p for p in self.store.overview()["positions"] if p["id"]==pid)
        with self.assertRaises(ValueError):
            self.store.transaction(dict(kind="sell",date=today(),account_id=p["account_id"],position_id=pid,currency="CNY",quantity=2,price=20,amount=40))

    def test_trade_amount_must_reconcile(self):
        aid=self.cash(amount=1000)
        pid=self.create(account_id=aid,quantity=0)
        with self.assertRaises(ValueError):
            self.store.transaction(dict(kind="buy",date=today(),account_id=aid,position_id=pid,currency="CNY",quantity=10,price=20,amount=199))

    def test_unknown_cost_remains_unknown(self):
        self.assertTrue(all(p["cost_profit"] is None for p in self.store.overview()["positions"]))

    def test_new_baseline_is_not_income(self):
        self.create(quantity=30)
        s=self.store.overview()
        self.assertEqual(s["performance"]["adjustments"],600)
        self.assertAlmostEqual(s["performance"]["estimated_profit"],0,places=6)

    def test_rebalancing_budget_is_fully_allocated(self):
        self.store.settings(dict(targets=dict(cash=10,bond=40,equity=50),targets_confirmed=True))
        for b in (0,.01,123.45,20000,1e6):
            p=self.store.plan(b)
            self.assertAlmostEqual(sum(r["amount"] for r in p["rows"]),b,places=6)
            self.assertTrue(p["provisional"])

    def test_invalid_targets_are_not_saved(self):
        with self.assertRaises(ValueError):
            self.store.settings({"targets":{"equity":120}})
        self.assertEqual(self.store.overview()["settings"]["targets"],DEFAULT_TARGETS)

    def test_numeric_nan_and_infinity_rejected(self):
        for bad in ("nan","inf",float("nan"),float("inf"),-1):
            with self.assertRaises(ValueError):
                number(bad)

    def test_fund_currency_guard(self):
        with self.assertRaises(ValueError):
            self.create(provider="fund_nav",symbol="110011",currency="USD")

    def test_csv_duplicate_blocked(self):
        text=f"account,name,currency,quantity,price,asset_class,quote_date\n测试导入,基金,CNY,100,1.2,equity,{self.opening_date}\n"
        self.assertFalse(self.store.csv_import(text)["duplicate"])
        self.store.csv_import(text,commit=True)
        with self.assertRaises(ValueError):
            self.store.csv_import(text,commit=True)

    def test_csv_preview_does_not_mutate(self):
        before=self.store.overview()["total"]
        self.store.csv_import("account,name,currency,quantity,price\n预览,测试,CNY,100,2\n")
        self.assertEqual(self.store.overview()["total"],before)

    def test_csv_entire_batch_is_atomic(self):
        before=self.store.overview()
        text="account,name,currency,quantity,price\n合成乙,基金1,CNY,10,1\n合成乙,基金2,CNY,999999999,1\n"
        with self.assertRaises(ValueError):
            self.store.csv_import(text,commit=True)
        self.assertEqual(self.store.overview()["total"],before["total"])
        self.assertEqual(len(self.store.overview()["positions"]),len(before["positions"]))

    def test_provider_failure_preserves_value(self):
        before=self.store.overview()["total"]
        with patch("app.fetch_json",side_effect=OSError("test offline")), \
                patch("free_market_sources.fetch_tencent_quote", side_effect=OSError("test offline")):
            sync_quotes(self.store)
        self.assertEqual(self.store.overview()["total"],before)
        self.assertEqual(self.store.overview()["health"]["errors"],2)
        self.assertFalse(self.store.sync_state["running"])

    def test_quote_currency_mismatch_not_applied(self):
        before=self.store.overview()["total"]
        with patch("app.fetch_json",side_effect=OSError("offline")),patch("app.yahoo_quote",return_value=(9999,today(),"CNY","test")):
            sync_quotes(self.store)
        self.assertEqual(self.store.overview()["total"],before)

    def test_quote_price_change_is_investment_gain(self):
        def quote(symbol):
            if symbol=="SYNX":return 9.51275,today(),"USD","test"
            raise ValueError("not updated")
        with patch("app.fetch_json",side_effect=OSError("offline")),patch("app.yahoo_quote",side_effect=quote):
            sync_quotes(self.store)
        self.assertAlmostEqual(self.store.overview()["performance"]["estimated_profit"],2*7,places=6)

    def test_snapshot_upsert_keeps_baseline(self):
        self.store.capture();self.store.capture()
        self.assertEqual([s["date"] for s in self.store.snapshots()], [self.opening_date, today()])

    def test_verified_state_reset_after_new_income(self):
        self.store.settings({"cashflows_verified":True})
        self.cash(amount=100)
        self.assertFalse(self.store.overview()["performance"]["verified"])

    def test_position_url_is_not_accepted(self):
        with self.assertRaises(ValueError):
            self.create(provider="yahoo",symbol="http://localhost/private")

    def test_future_valuation_date_rejected(self):
        future=(date.fromisoformat(today())+timedelta(days=1)).isoformat()
        with self.assertRaises(ValueError):
            self.create(quote_date=future)


class HTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp=tempfile.TemporaryDirectory(prefix="jiefolio-http-")
        cls.server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        cls.server.store=Store(Path(cls.tmp.name)/"test.db",seed=False);cls.server.auth=support.SignedIn()
        cls.thread=threading.Thread(target=cls.server.serve_forever,daemon=True);cls.thread.start()
        cls.url=f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown();cls.server.server_close();cls.tmp.cleanup()

    def test_health_and_security_headers(self):
        with urllib.request.urlopen(self.url+"/api/health") as r:
            self.assertTrue(json.load(r)["ok"])
            self.assertEqual(r.headers["X-Frame-Options"],"DENY")

    def test_cross_origin_write_is_rejected(self):
        req=urllib.request.Request(self.url+"/api/settings",data=b"{}",headers={"Origin":"https://evil.example.invalid","X-JieFolio-App":"1"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req)
        self.assertEqual(cm.exception.code,403)

    def test_without_custom_header_write_is_rejected(self):
        req=urllib.request.Request(self.url+"/api/settings",data=b"{}")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req)
        self.assertEqual(cm.exception.code,403)

    def test_static_and_unknown_paths(self):
        with urllib.request.urlopen(self.url+"/") as r:
            self.assertIn("JieFolio".encode(),r.read())
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(self.url+"/../app.py")
        self.assertEqual(cm.exception.code,404)


if __name__ == "__main__":
    unittest.main()
