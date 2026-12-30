"""Synthetic session clocks. No exchange or vendor requests."""
from datetime import date, datetime, timedelta
import unittest
from unittest.mock import patch

import app
import connectors
import market_calendar as market
import portfolio_tools
import tencent_market


class CalendarTests(unittest.TestCase):
    def test_coverage_and_observed_holidays(self):
        for key in ("CN", "HK", "US", "CN_SH", "CN_SZ"):
            for year in range(2025, 2030):
                self.assertTrue(market.covers(key, date(year, 7, 1)))
            self.assertFalse(market.covers(key, "2030-01-01"))
            self.assertFalse(market.covers(key, "2024-12-31"))
        for key, closures in (
            ("CN", ("2026-02-23", "2027-02-10", "2028-01-26", "2029-02-13")),
            ("HK", ("2025-04-18", "2025-04-21", "2026-04-07", "2027-02-09", "2028-04-17", "2029-04-02")),
            ("US", ("2025-01-09", "2026-07-03", "2027-12-24", "2028-04-14", "2029-11-22")),
        ):
            for day in closures:
                with self.subTest(key=key, day=day):
                    self.assertFalse(market.is_trading_day(key, day))
        self.assertTrue(market.is_trading_day("US", "2027-12-31"))

    def test_hk_easter_and_us_market_clock(self):
        at = datetime(2026, 4, 8, 8, tzinfo=app.TZ)
        self.assertEqual(market.last_session("HK", at), date(2026, 4, 2))
        self.assertEqual(market.sessions_between("HK", "2026-04-02", "2026-04-08"), 1)
        self.assertEqual(market.sessions_between("HK", "2026-04-08", "2026-04-02"), -1)
        self.assertEqual(market.last_session("US", at), date(2026, 4, 7))
        self.assertTrue(market.recent("HKD", "2026-04-02", at))
        self.assertFalse(market.recent("HKD", "2026-04-02", "2026-04-10"))
        with patch.object(portfolio_tools, "today", return_value="2026-04-08"):
            result = portfolio_tools.market_quote_evidence(
                dict(currency="HKD", price=31, quote_date="2026-04-02", quote_source="合成"),
                "0700.HK", "HKD", "watch_profile")
        self.assertTrue(result["available"], result)

    def test_mainland_2028_and_weekday_fallback(self):
        at = datetime(2028, 1, 5, 10, tzinfo=app.TZ)
        with patch.object(connectors, "datetime", wraps=datetime) as clock:
            clock.now.return_value = at
            self.assertEqual(connectors._mainland_snapshot_day(at), "2028-01-05")
            for invalid in (None, at.replace(tzinfo=None), at + timedelta(seconds=1),
                            at - timedelta(days=10, seconds=1)):
                with self.assertRaises(connectors.ConnectorError):
                    connectors._mainland_snapshot_day(invalid)
        with self.assertLogs("market_calendar", level="WARNING"):
            self.assertEqual(connectors.mainland_session(datetime(2030, 1, 5, 10, tzinfo=app.TZ)),
                             date(2030, 1, 4))
            self.assertTrue(market.is_trading_day("CN", "2030-01-07"))

    def test_raw_quote_requires_a_timestamp_and_positive_numeric_price(self):
        at = datetime(2026, 4, 8, 8, tzinfo=app.TZ)
        raw = dict(currency="HKD", price=20, source="合成", date="2026-04-02",
                   timestamp="2026-04-02T16:00:00+08:00")
        with patch.object(connectors, "datetime", wraps=datetime) as clock:
            clock.now.return_value = at
            self.assertEqual(connectors.tencent_stock_quote(raw)[:2], (20, "2026-04-02"))
            for changes in (dict(timestamp=None), dict(price=True), dict(price=-1), dict(price=0),
                            dict(date="2026-04-08", timestamp="2026-04-08T08:01:00+08:00"),
                            dict(date="2026-03-20", timestamp="2026-03-20T16:00:00+08:00")):
                with self.subTest(changes=changes), self.assertRaises(connectors.ConnectorError):
                    connectors.tencent_stock_quote(dict(raw, **changes))

    def test_bad_payload_and_listing_are_typed(self):
        self.assertIs(app.public_quote, app.yahoo_quote)
        self.assertIs(app.PublicSourceDown, app.YahooUnavailable)
        for cls in (app.BadPayload, app.AuthRequired, app.StaleData, app.SourceDown, app.IdentityMismatch):
            self.assertTrue(cls("synthetic").error_class)
        with self.assertRaises(app.IdentityMismatch):
            tencent_market.quote_fields('v_sh600000="";', 'sh600519', minimum=35)
        with self.assertRaises(app.StaleData):
            tencent_market.check_quote_time(datetime(2026, 4, 1), datetime(2026, 4, 12))
        with patch.object(app, "YAHOO_DIRECT_ENABLED", False), patch(
                "free_market_sources.fetch_tencent_quote", side_effect=app.IdentityMismatch("腾讯 Yahoo 403")):
            with self.assertRaises(app.PublicSourceDown) as error:
                app.public_quote("VOO")
        self.assertEqual(error.exception.error_class, "identity_mismatch")
        self.assertEqual(error.exception.provider, "tencent")
        for value in (error.exception, "腾讯 Yahoo 403", "Tencent: HTTP Error 403", ValueError("Yahoo 403")):
            self.assertFalse(portfolio_tools._is_yahoo_history_error(value))
        self.assertTrue(portfolio_tools._is_yahoo_history_error(portfolio_tools.YahooHistoryError("offline")))
