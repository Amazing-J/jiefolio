import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import market_calendar
from app import Store, today, TZ
from portfolio_tools import market_profile
from tests.synthetic_ledger import synthetic_store


class FeatureTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="jiefolio-products-")
        self.opening_date = today()[:7] + "-01"
        self.store = synthetic_store(Path(self.tmp.name)/"test.db", self.opening_date)
        self.aid = next(a["id"] for a in self.store.overview()["accounts"] if a["name"] == "合成甲")

    def tearDown(self):self.tmp.cleanup()

    def watch(self, **data):
        return self.store.tools.save_watch({**dict(name="测试红利产品",symbol="600001.SS",currency="CNY",provider="yahoo",asset_class="equity",strategy="direct",investment_style="dividend",target_price=100,target_yield=5),**data})

    def profile(self, symbol="600001.SS", currency="CNY", **data):
        profile={**dict(price=90,quote_date=today(),currency=currency,source="Synthetic quote and dividends",
                        ttm_dividend=5,ttm_as_of=today(),history_complete=True,fetched_at=today()+"T12:00:00+08:00"),**data}
        with self.store.db() as db:db.execute("INSERT OR REPLACE INTO market_profiles VALUES(?,?,?,?,?,?)",("yahoo",symbol,currency,json.dumps(profile),today()+"T12:00:00+08:00",""))

    def income(self, amount=10000):
        self.store.transaction(dict(kind="income",date=today(),account_id=self.aid,currency="CNY",amount=amount))

    def buy(self, wid=None):
        wid=wid or self.watch();self.income()
        pid=self.store.tools.buy_watch(wid,dict(account_id=self.aid,quantity=10,price=90,date=today(),request_id="test-buy"))
        return wid,pid

    def event(self, symbol="600001.SS", amount=5):
        return self.store.tools.save_dividend(dict(symbol=symbol,currency="CNY",ex_date=today(),pay_date=today(),amount_per_share=amount,event_kind="regular",source_url="https://example.invalid/announced"))

    def test_schema_migration_preserves_assets(self):
        before=self.store.overview()["total"]
        self.assertAlmostEqual(before, 14881.6785, places=6)
        again=synthetic_store(self.store.path, self.opening_date)
        self.assertEqual(again.overview()["total"],before)
        self.assertEqual(again.overview()["ledger"],[])

    def test_watchlist_does_not_increase_assets(self):
        before=self.store.overview()["total"]
        self.watch()
        self.assertEqual(self.store.overview()["total"],before)

    def test_third_party_reference_does_not_activate_personal_buy_condition(self):
        before=self.store.overview()['total'];wid=self.watch(target_price=None,target_yield=None);self.profile(price=20)
        with self.store.db() as db:self.store.put_setting(db,'watch_reference_data',{wid:{'sector':'电力','price_reference':{'levels':[25,22,20],'source':'用户截图','market_confirmed':False}}})
        watch=next(w for w in self.store.tools.watches() if w['id']==wid)
        self.assertIsNone(watch['target_price']);self.assertIsNone(watch['entry_price']);self.assertEqual(watch['condition'],'unset')
        self.assertEqual(watch['reference_data']['price_reference']['levels'],[25,22,20]);self.assertEqual(self.store.overview()['total'],before)
        self.assertEqual(self.store.tools.product('watch',wid)['reference_data']['sector'],'电力')

    def test_grant_and_personally_bought_same_stock_do_not_invent_cost_yield(self):
        stock=next(p for p in self.store.overview()['positions'] if p['symbol']=='SYNX')
        with self.store.db() as db:
            self.store.put_setting(db,'employer_grant_accounts',[stock['account_id']])
            db.execute('UPDATE positions SET cost_basis=0 WHERE account_id=?',(stock['account_id'],))
        self.profile(symbol='SYNX',currency='USD',ttm_dividend=1)
        product=self.store.tools.product('position',stock['id'])
        grant=next(p for p in product['positions'] if p['id']==stock['id'])
        self.assertTrue(grant['employer_grant'])
        self.assertIsNone(grant['price_return'])
        self.assertTrue(product['all_employer_grants'])
        self.assertIsNone(product['yield_on_current_cost'])
        paid=self.store.save_position(dict(account='自行买入',name='合成甲股',symbol='SYNX',currency='USD',quantity=10,price=100,cost_basis=900,provider='yahoo',asset_class='equity'))
        product=self.store.tools.product('position',stock['id'])
        bought=next(p for p in product['positions'] if p['id']==paid)
        self.assertFalse(bought['employer_grant'])
        self.assertAlmostEqual(bought['price_return'],1000/900-1)
        self.assertFalse(product['all_employer_grants'])
        self.assertIsNone(product['yield_on_current_cost'])

    def test_mainland_stock_code_is_normalized_without_changing_fund_codes(self):
        self.watch(symbol='600900')
        stock=next(w for w in self.store.tools.watches() if w['symbol']=='600900.SS')
        self.assertEqual(stock['currency'],'CNY')
        self.watch(symbol='110011',provider='fund_nav')
        self.assertTrue(any(w['symbol']=='110011' for w in self.store.tools.watches()))

    def test_existing_bare_stock_code_can_refresh_without_editing_watch(self):
        from unittest.mock import patch
        self.watch(symbol='600900')
        with self.store.db() as db:
            db.execute("UPDATE watchlist SET symbol='600900'")
            db.execute("UPDATE positions SET active=0")
        # The simulated feed cannot quote today's session before it opens.
        session = market_calendar.last_session("CNY", datetime.now(TZ)).isoformat()
        def quote(symbol):
            self.assertEqual(symbol,'600900.SS')
            return 30,session,'CNY','test'
        with patch.object(self.store.integrations,'profile',return_value={'currency':'CNY','price':30,'quote_date':session,'dividends':[]}):
            results=self.store.tools.refresh_market(lambda _:None,quote,lambda _:None,force=True)
        self.assertTrue(all(r['ok'] for r in results))
        item=next(w for w in self.store.tools.watches() if w['symbol']=='600900')
        self.assertEqual(item['profile']['price'],30)

    def test_watch_conditions_require_both_price_and_yield(self):
        self.watch();self.profile()
        self.assertEqual(self.store.tools.watches()[0]["condition"],"reached")
        self.profile(price=99,ttm_dividend=2)
        self.assertEqual(self.store.tools.watches()[0]["condition"],"waiting")

    def test_unknown_dividend_is_not_zero(self):
        self.watch();self.profile(ttm_dividend=None)
        w=self.store.tools.watches()[0]
        self.assertIsNone(w["ttm_yield"])
        self.assertEqual(w["condition"],"unknown")

    def test_old_quote_cannot_trigger_buy_condition(self):
        self.watch();self.profile(quote_date=(date.fromisoformat(today())-timedelta(days=8)).isoformat())
        self.assertEqual(self.store.tools.watches()[0]["condition"],"unknown")

    def test_watch_buy_is_atomic_without_cash(self):
        wid=self.watch();n=len(self.store.overview()["positions"])
        with self.assertRaises(ValueError):self.store.tools.buy_watch(wid,dict(account_id=self.aid,quantity=10,price=90,date=today()))
        self.assertEqual(len(self.store.overview()["positions"]),n)

    def test_watch_buy_is_idempotent_and_not_income(self):
        wid,pid=self.buy();before=self.store.overview()["total"]
        self.store.tools.buy_watch(wid,dict(account_id=self.aid,quantity=10,price=90,date=today(),request_id="test-buy"))
        self.assertEqual(self.store.overview()["total"],before)
        p=next(p for p in self.store.overview()["positions"] if p["id"]==pid)
        self.assertEqual(p["quantity"],10)
        self.assertEqual(p["cost_basis"],900)
        self.assertEqual(p["investment_style"],"dividend")
        self.assertAlmostEqual(self.store.overview()["performance"]["estimated_profit"],0,places=6)

    def test_dividend_sleeve_is_subset_not_added_assets(self):
        self.buy();s=self.store.overview()
        self.assertEqual(s["dividend_sleeve"]["value"],900)
        self.assertGreater(s["categories"]["equity"],900)

    def test_dividend_goal_cannot_exceed_equity_goal(self):
        self.store.settings(dict(targets=dict(cash=10,bond=40,equity=50),targets_confirmed=True))
        with self.assertRaises(ValueError):self.store.settings({"dividend_target_percent":60})
        self.store.settings({"dividend_target_percent":10})
        targets={"cash":40,"money_market":20,"short_bond":20,"bond":15,"equity":5,"wealth":0,"other":0}
        with self.assertRaises(ValueError):self.store.settings({"targets":targets})

    def test_declared_dividend_does_not_credit_cash(self):
        before=self.store.overview()["total"]
        self.event()
        self.assertEqual(self.store.overview()["total"],before)

    def test_dividend_receipt_gross_tax_net_and_idempotency(self):
        _,pid=self.buy();eid=self.event();before=self.store.overview()["total"]
        payload=dict(event_id=eid,position_id=pid,eligible_quantity=8,tax=4,fees=1,received_date=today(),eligibility_confirmed=True)
        self.store.tools.receive_dividend(payload)
        state=self.store.overview()
        self.assertAlmostEqual(state["total"]-before,35)
        self.assertEqual(state["performance"]["income"],10000)
        self.assertAlmostEqual(state["performance"]["estimated_profit"],35,places=6)
        detail=self.store.tools.product("position",pid)
        self.assertEqual(detail["received_this_year_cny"],35)
        with self.assertRaises(ValueError):self.store.tools.receive_dividend(payload)
        self.assertEqual(self.store.overview()["total"],state["total"])

    def test_current_quantity_is_not_auto_entitlement(self):
        _,pid=self.buy();eid=self.event()
        with self.assertRaises(ValueError):self.store.tools.receive_dividend(dict(event_id=eid,position_id=pid,eligible_quantity=10,received_date=today()))

    def test_future_payment_not_credited_early(self):
        _,pid=self.buy()
        eid=self.store.tools.save_dividend(dict(symbol="600001.SS",currency="CNY",ex_date=today(),pay_date=(date.fromisoformat(today())+timedelta(days=5)).isoformat(),amount_per_share=5))
        with self.assertRaises(ValueError):self.store.tools.receive_dividend(dict(event_id=eid,position_id=pid,eligible_quantity=10,received_date=today(),eligibility_confirmed=True))

    def test_invalid_source_link_blocked(self):
        with self.assertRaises(ValueError):self.store.tools.save_dividend(dict(symbol="TEST",currency="CNY",ex_date=today(),amount_per_share=1,source_url="javascript:alert(1)"))

    def test_existing_cash_budget_is_not_added_twice(self):
        self.store.settings(dict(targets=dict(cash=10,bond=40,equity=50),targets_confirmed=True))
        self.income();s=self.store.overview();p=self.store.plan(5000,"existing")
        self.assertEqual(p["post_allocation_total"],s["allocation_total"])
        self.assertAlmostEqual(sum(r["amount"] for r in p["rows"]),5000)
        self.assertEqual(self.store.plan(5000,"new")["post_allocation_total"],s["allocation_total"]+5000)

    def test_existing_budget_cannot_spend_wealth_balance(self):
        with self.assertRaises(ValueError):self.store.plan(1000,"existing")

    def test_monthly_income_is_not_profit(self):
        self.income(875.25)
        report=self.store.tools.monthly_report(today()[:7])
        self.assertEqual(report["baseline_date"], self.opening_date)
        self.assertAlmostEqual(report["baseline_total"], 14881.6785, places=6)
        self.assertAlmostEqual(report["end_total"], 15756.9285, places=6)
        self.assertEqual(report["income"],875.25)
        self.assertAlmostEqual(report["estimated_profit"],0,places=6)
        self.assertIsNone(report["period_return"])

    def test_same_day_baseline_survives_income_and_daily_overwrite(self):
        other=Store(Path(self.tmp.name)/"same-day.db",seed=False)
        with other.db() as db:db.execute("INSERT INTO fx VALUES(?,?,?,?,?)",("CNY",1,today(),"test",""))
        pid=other.save_position(dict(account="现金账户",name="现金",currency="CNY",quantity=1000,price=1,asset_class="cash",provider="manual",quote_date=today()))
        other.capture()
        aid=other.overview()["positions"][0]["account_id"]
        other.transaction(dict(kind="income",date=today(),account_id=aid,currency="CNY",amount=500))
        other.capture()
        self.assertEqual([s["date"] for s in other.snapshots()], [today()])
        self.assertEqual(other.overview()["total"],1500)
        self.assertEqual(other.overview()["performance"]["estimated_profit"],0)
        report=other.tools.monthly_report(today()[:7])
        self.assertEqual(report["baseline_total"],1000)
        self.assertEqual(report["income"],500)
        self.assertEqual(report["estimated_profit"],0)

    def test_watch_symbol_case_is_canonical(self):
        ident=self.watch(symbol="lower")
        self.assertEqual(self.store.tools.watches()[0]["symbol"],"LOWER")
        with self.assertRaises(ValueError):self.watch(symbol="LOWER")

    def test_no_symbol_does_not_merge_unrelated_cash_products(self):
        pid=self.store.save_position(dict(account="测试现金",name="单独现金产品",currency="CNY",quantity=100,price=1,asset_class="cash",provider="manual",quote_date=today()))
        detail=self.store.tools.product("position",pid)
        self.assertEqual(len(detail["positions"]),1)
        self.assertEqual(detail["positions"][0]["id"],pid)

    def test_monthly_frozen_versions_do_not_change(self):
        self.income();self.store.capture()
        ident=self.store.tools.archive()
        frozen=self.store.tools.monthly_report(today()[:7],ident)
        self.income(5000);self.store.capture()
        self.assertEqual(self.store.tools.monthly_report(today()[:7],ident)["end_total"],frozen["end_total"])
        newer=self.store.tools.archive()
        self.assertNotEqual(ident,newer)
        archives = self.store.tools.archive_list()
        self.assertEqual(len(archives),2)
        self.assertEqual(sorted((a["month"], a["version"]) for a in archives),
                         [(today()[:7], 1), (today()[:7], 2)])
        self.assertAlmostEqual(frozen["end_total"], 24881.6785, places=6)
        latest = self.store.tools.monthly_report(today()[:7], newer)
        self.assertAlmostEqual(latest["end_total"], 29881.6785, places=6)

    def test_missing_past_month_is_not_fabricated(self):
        with self.assertRaises(ValueError):self.store.tools.monthly_report("2020-01")

    def test_automatic_archive_uses_last_available_date(self):
        current=date.fromisoformat(today()).replace(day=1)
        prev_end=current-timedelta(days=1)
        prev_start=prev_end.replace(day=1)
        last=prev_end-timedelta(days=2)
        details=json.dumps({"categories":{"cash":1000},"positions":[],"fx":{"CNY":{"rate":1}},"cashflows_verified":False,"ledger_ids":[]})
        with self.store.db() as db:
            for dt,total in ((prev_start.isoformat(),900),(last.isoformat(),1000)):
                db.execute("INSERT OR REPLACE INTO snapshots VALUES(?,?,?,?,?)",(dt,total,total,details,dt+"T18:00:00+08:00"))
        self.store.tools.archive_completed();archives=self.store.tools.archive_list()
        old=next(a for a in archives if a["month"]==prev_end.isoformat()[:7])
        self.assertEqual(old["snapshot_date"],last.isoformat())
        report=self.store.tools.monthly_report(old["month"],old["id"])
        self.assertTrue(report["month_end_missing"])
        self.assertEqual(report["end_total"],1000)
        count=len(archives);self.store.tools.archive_completed()
        self.assertEqual(len(self.store.tools.archive_list()),count)

    def test_product_historical_payment_date_is_not_inferred(self):
        wid=self.watch();self.profile()
        eid=self.store.tools.save_dividend(dict(symbol="600001.SS",currency="CNY",ex_date=today(),amount_per_share=5))
        d=self.store.tools.product("watch",wid)
        self.assertIsNone(d["events"][0]["pay_date"])


class MonthBoundaryTests(unittest.TestCase):
    def test_previous_close_and_missing_close_at_month_start_and_end(self):
        # No prior month-end means the first current-month snapshot is the opening.
        for opening, day, complete in (
            ("2024-02-29", "2024-03-01", True),
            ("2024-02-28", "2024-03-01", False),
            ("2025-12-31", "2026-01-31", True),
            ("2025-12-30", "2026-01-31", False),
        ):
            with self.subTest(opening=opening, day=day), tempfile.TemporaryDirectory() as tmp, \
                    patch("app.today", return_value=day), patch("portfolio_tools.today", return_value=day):
                store = synthetic_store(Path(tmp)/"boundary.db", opening)
                prior = store.tools.archive_list()
                self.assertEqual(len(prior), 1)
                previous = store.tools.monthly_report(opening[:7], prior[0]["id"])
                self.assertEqual(previous["snapshot_date"], opening)
                self.assertEqual(previous["month_end_missing"], not complete)
                store.capture()
                aid = next(a["id"] for a in store.overview()["accounts"] if a["name"] == "合成甲")
                store.transaction(dict(kind="income", date=day, account_id=aid, currency="CNY", amount=125))
                report = store.tools.monthly_report(day[:7])
                self.assertEqual(report["baseline_date"], opening if complete else day)
                self.assertEqual(report["incomplete"], not complete)
                self.assertEqual(report["income"], 125)
                self.assertAlmostEqual(report["estimated_profit"], 0, places=6)
                self.assertAlmostEqual(report["end_total"], 15006.6785, places=6)
                store.tools.archive()
                archives = store.tools.archive_list()
                self.assertEqual(sorted((a["month"], a["version"]) for a in archives),
                                 [(opening[:7], 1), (day[:7], 1)])
                self.assertEqual(store.tools.monthly_report(opening[:7], prior[0]["id"]), previous)


class MarketProfileTests(unittest.TestCase):
    def fixture(self,split=False,short=False):
        end=date.fromisoformat(today())
        ts=lambda d:int(datetime.combine(d,datetime.min.time(),timezone.utc).timestamp())
        start=end-timedelta(days=100 if short else 700)
        return {"chart":{"result":[{"meta":{"regularMarketPrice":100,"regularMarketTime":ts(end),"currency":"USD","gmtoffset":0},"timestamp":[ts(start),ts(end-timedelta(days=40)),ts(end)],"indicators":{"quote":[{"close":[80,90,100]}]},"events":{"dividends":{"a":{"date":ts(end-timedelta(days=10)),"amount":2},"b":{"date":ts(end-timedelta(days=180)),"amount":3},"old":{"date":ts(end-timedelta(days=400)),"amount":99}},"splits":{"s":{"date":ts(end-timedelta(days=50))}} if split else {}}}]}}

    def test_ttm_excludes_old_dividends_and_preserves_ex_date(self):
        p=market_profile("TEST",lambda _:self.fixture())
        self.assertEqual(p["ttm_dividend"],5)
        self.assertAlmostEqual(p["price_change_30d"],100/90-1)
        self.assertNotIn("pay_date",p["dividends"][0])

    def test_splits_require_manual_basis_check(self):
        p=market_profile("TEST",lambda _:self.fixture(split=True))
        self.assertIsNone(p["ttm_dividend"])
        self.assertTrue(p["split_warning"])

    def test_incomplete_history_is_unknown_not_zero(self):
        self.assertIsNone(market_profile("TEST",lambda _:self.fixture(short=True))["ttm_dividend"])


if __name__=="__main__":unittest.main()
