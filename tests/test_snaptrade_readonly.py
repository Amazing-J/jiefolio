"""Offline Personal Portfolio replies. No broker SDK, account files or store."""
from copy import deepcopy
from datetime import datetime, timedelta
import json
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import connectors
import desktop_observations
import snaptrade_readonly as snap


NOW = datetime.fromisoformat("2025-01-03T08:00:00+08:00")


def security(symbol="DEMO", kind="stock"):
    instrument = dict(id=str(uuid4()), kind=kind, symbol=symbol, raw_symbol=symbol,
                      currency="USD", exchange="XNAS")
    return dict(instrument=instrument, units="2.5", price="40", currency="USD", cost_basis="30")


def portfolio():
    account_id, connection_id, institution = (str(uuid4()) for _ in range(3))
    connection = dict(id=connection_id, brokerage=dict(id=institution, slug="SCHWAB"),
                      type="read", disabled=False,
                      data_freshness_mode=dict(institution="realtime", snaptrade="delayed"))
    account = dict(id=account_id, connection_id=connection_id, institution_id=institution,
                   kind="investment", is_paper=False, status="open", cash_or_margin="cash")
    positions = dict(positions=[security()], data_freshness=dict(as_of="2025-01-02T16:01:05Z"))
    balances = dict(account_id=account_id, cash_or_margin="cash", margin=None,
                    net_value=dict(amount="110.00", currency="USD"),
                    cash=[dict(amount="10.00", currency="USD")],
                    buying_power=[dict(amount="9.00", currency="USD", basis="settled")],
                    data_freshness=dict(as_of="2025-01-02T16:02:00.123456+00:00"))
    return {"Connections_listBrokerageAuthorizations": [connection],
            "AccountInformation_getAccountDetails": account,
            "AccountInformation_getAllAccountPositions": positions,
            "AccountInformation_getAccountBalancesV2": balances,
            "positions_account_id": account_id}


class PortfolioRead(unittest.TestCase):
    def setUp(self):
        self.raw = portfolio()
        self.account = self.raw[snap.ACCOUNT]
        self.connection = self.raw[snap.CONNECTIONS][0]
        self.positions = self.raw[snap.POSITIONS]
        self.item = self.positions["positions"][0]
        self.balances = self.raw[snap.BALANCES]
        self.scope = dict(account_id=self.account["id"], connection_id=self.connection["id"])
        day = patch.object(connectors, "today", return_value=NOW.date().isoformat())
        day.start()
        self.addCleanup(day.stop)

    def read(self, *, now=NOW, previous_snapshot=None):
        reader = Mock(return_value=self.raw)
        result = snap.read_snapshot(reader, **self.scope, now=now, previous_snapshot=previous_snapshot)
        reader.assert_called_once_with(self.scope["account_id"], self.scope["connection_id"])
        return result

    def blocked(self, status=None):
        result = self.read()
        self.assertIsNone(result["snapshot"])
        self.assertFalse(result["complete"])
        self.assertTrue(result["error"])
        if status:
            self.assertEqual(result["status"], status)
        return result

    def test_explicit_injection_only_and_sanitized_failures(self):
        reader = Mock(side_effect=RuntimeError(self.scope["account_id"]))
        for field in self.scope:
            for value in (None, "", "missing"):
                args = dict(self.scope, **{field: value})
                self.assertEqual(snap.read_snapshot(reader, **args)["status"], "unbound")
        reader.assert_not_called()
        self.assertIsNone(snap.read_snapshot(None, **self.scope)["snapshot"])
        result = snap.read_snapshot(reader, **self.scope, now=NOW)
        reader.assert_called_once()
        self.assertEqual(result["status"], "read_failed")
        self.assertIsNone(result["snapshot"])
        self.assertNotIn(self.scope["account_id"], json.dumps(result))

    def test_read_only_replay_no_identifiers_no_synthetic_freshness(self):
        self.raw[snap.CONNECTIONS].insert(0, portfolio()[snap.CONNECTIONS][0])
        self.account["display_name"] = "SYNTHETIC_PRIVATE"
        self.item["instrument"]["description"] = self.account["display_name"]
        before = deepcopy(self.raw)
        with patch("socket.socket.connect", side_effect=AssertionError("network")) as network:
            result = self.read()
            again = self.read(now=NOW + timedelta(hours=1))
        network.assert_not_called()
        self.assertEqual(result["status"], "ready")
        self.assertEqual(before, self.raw)
        snapshot = result["snapshot"]
        self.assertEqual(snapshot, again["snapshot"])
        self.assertNotEqual(result["read_at"], again["read_at"])
        for field in (*self.scope.values(), self.account["display_name"], self.account["institution_id"]):
            self.assertNotIn(field, json.dumps(result, allow_nan=False))
        self.assertTrue(snapshot["external_id"].startswith("snaptrade:"))
        self.assertNotIn("verified_cash_only", snapshot)
        self.assertTrue(snapshot["complete"])
        self.assertEqual(snapshot["activity"], [])
        self.assertEqual(snapshot["reported_total"], 110)
        self.assertEqual(snapshot["broker_valuation_total"], 110)
        self.assertEqual(snapshot["reconciliation_difference_native"], 0)
        self.assertEqual(snapshot["report_currency"], "USD")
        stock, cash = snapshot["positions"]
        self.assertEqual((stock["quantity"], stock["price"], stock["cost_basis"]), (2.5, 40, 75))
        self.assertEqual(stock["quote_source"], snap.PRICE_SOURCE)
        self.assertEqual(cash, connectors.cash_position(10, "USD", "2025-01-03"))

    def test_source_times_are_not_sync_status_request_or_market_times(self):
        self.account["sync_status"] = dict(positions=NOW.isoformat(), balances=NOW.isoformat())
        result = self.read()
        self.assertEqual(result["read_at"], NOW.isoformat())
        self.assertEqual(result["positions_as_of"], "2025-01-03T00:01:05+08:00")
        self.assertEqual(result["balances_as_of"], "2025-01-03T00:02:00.123456+08:00")
        self.assertEqual(result["positions_time_source"], snap.POSITIONS + ".data_freshness.as_of")
        self.assertEqual(result["balances_time_source"], snap.BALANCES + ".data_freshness.as_of")
        self.assertEqual(result["as_of"], result["positions_as_of"])
        self.assertEqual(result["snapshot"]["data_freshness_mode"]["snaptrade"], "delayed")
        self.positions["data_freshness"]["as_of"] = "2025-01-03T02:00:30+08:00"
        self.assertEqual(self.read()["as_of"], result["balances_as_of"])
        self.positions["data_freshness"] = self.balances["data_freshness"]
        self.assertIsNone(self.read()["snapshot"]["same_batch"])
        del self.positions["data_freshness"]
        partial = self.blocked("invalid_time")
        self.assertIsNone(partial["as_of"])
        self.assertIsNone(partial["positions_as_of"])
        self.assertEqual(partial["balances_as_of"], result["balances_as_of"])

    def test_both_times_required_and_neither_may_be_in_the_future(self):
        for body in (self.positions, self.balances):
            original = body["data_freshness"]
            for stamp in (None, "2025-01-03", "2025-01-03T01:02:03", "2025-01-03T08:00:01+08:00",
                          "2025-01-03T00:00:01+00:99", "2025-13-03T00:00:00Z"):
                body["data_freshness"] = dict(as_of=stamp)
                self.blocked("invalid_time")
            body["data_freshness"] = original
        self.assertIsNone(self.read(now=NOW.replace(tzinfo=None))["snapshot"])

    def test_cross_midnight_and_weekend_retain_both_real_source_dates(self):
        self.positions["data_freshness"]["as_of"] = "2025-01-02T15:59:59Z"
        first = self.read()
        self.assertEqual(first["status"], "ready")
        self.assertEqual(first["as_of"], "2025-01-02T23:59:59+08:00")
        self.assertEqual([row["quote_date"] for row in first["snapshot"]["positions"]],
                         ["2025-01-02", "2025-01-03"])
        weekend = self.read(now=NOW + timedelta(days=2), previous_snapshot=first["snapshot"])
        self.assertEqual(weekend["snapshot"], first["snapshot"])
        self.assertNotEqual(weekend["read_at"], first["read_at"])
        self.assertIsNone(weekend["same_batch"])

    def test_synthetic_summer_and_winter_offsets_are_not_market_close_times(self):
        for source, expected in (("2024-07-12T17:09:00-04:00", "2024-07-13T05:09:00+08:00"),
                                 ("2024-12-20T17:09:00-05:00", "2024-12-21T06:09:00+08:00")):
            self.positions["data_freshness"]["as_of"] = self.balances["data_freshness"]["as_of"] = source
            read_at = datetime.fromisoformat(expected) + timedelta(days=1)
            result = self.read(now=read_at)
            self.assertEqual(result["snapshot"]["as_of"], expected)
            self.assertNotEqual(result["as_of"], result["read_at"])
            self.assertIsNone(result["same_batch"])

    def test_independent_clock_regression_even_when_minimum_advances(self):
        previous = self.read()["snapshot"]
        for pos, bal in (("00:02:15", "00:02:00"), ("00:01:04", "00:02:16")):
            self.positions["data_freshness"]["as_of"] = f"2025-01-03T{pos}+08:00"
            self.balances["data_freshness"]["as_of"] = f"2025-01-03T{bal}+08:00"
            failure = self.read(previous_snapshot=previous)
            self.assertEqual(failure["status"], "stale")
            self.assertIsNone(failure["snapshot"])
        self.assertIsNone(self.read(previous_snapshot=dict(previous, positions_as_of=None))["snapshot"])
        self.assertEqual(self.read(previous_snapshot=dict(previous, external_id=""))["status"], "mismatch")

    def test_unchanged_source_time_but_conflicting_rows_or_cash_is_not_fresh(self):
        previous = self.read()["snapshot"]
        with patch.dict(self.item, units="5", price="20"):
            self.assertEqual(self.read(previous_snapshot=previous)["status"], "stale")
        self.balances["cash"][0]["amount"] = "9"
        self.balances["net_value"]["amount"] = "109"
        self.positions["data_freshness"]["as_of"] = NOW.isoformat()
        self.assertEqual(self.read(previous_snapshot=previous)["status"], "stale")
        self.balances["data_freshness"]["as_of"] = NOW.isoformat()
        self.assertEqual(self.read(previous_snapshot=previous)["status"], "ready")

    def test_delays_are_independent_and_unknown_mode_cannot_imply_realtime(self):
        mode = self.connection["data_freshness_mode"]
        for provider in ("institution", "snaptrade"):
            mode.update(institution="realtime", snaptrade="realtime")
            self.assertEqual(self.read()["effective_freshness"], "realtime")
            mode[provider] = "delayed"
            self.assertEqual(self.read()["effective_freshness"], "delayed")
            del mode[provider]
            self.assertIsNone(self.blocked("incomplete")["effective_freshness"])

    def test_no_cross_connection_or_cross_account_aggregation(self):
        for obj, key in ((self.raw, "positions_account_id"), (self.account, "id"),
                         (self.connection, "id"), (self.account, "connection_id"),
                         (self.account, "institution_id"), (self.balances, "account_id")):
            with patch.dict(obj, {key: str(uuid4())}):
                self.blocked("mismatch")
        with patch.dict(self.connection["brokerage"], slug="OTHER"):
            self.blocked("mismatch")
        self.raw[snap.CONNECTIONS].append(self.connection)
        self.blocked("mismatch")

    def test_disabled_or_non_investment_or_paper_is_not_live(self):
        for obj, changes in ((self.account, dict(is_paper=True)), (self.account, dict(status="closed")),
                             (self.account, dict(kind="deposit")), (self.connection, dict(disabled=True)),
                             (self.connection, dict(disabled=0)), (self.connection, dict(type="trade"))):
            with patch.dict(obj, changes):
                self.blocked("unavailable")

    def test_native_cash_and_net_never_fall_back_to_buying_power_or_other_total(self):
        self.account["net_value"] = dict(amount=110, currency="USD")
        self.balances["buying_power"] = [dict(amount="10", currency="USD", basis="cash")]
        cash = self.balances["cash"][0]
        for changes in (dict(cash=None), dict(cash=[]), dict(cash=[cash, cash]),
                        dict(cash=[dict(amount="-5", currency="USD")]),
                        dict(cash=[dict(amount="10", currency="CAD")]),
                        dict(net_value=None), dict(net_value=dict(amount=110, currency="CAD"))):
            with patch.dict(self.balances, changes):
                self.blocked()
        for obj in (cash, self.balances["net_value"]):
            with patch.dict(obj, amount=None):
                self.blocked()
        cash["amount"] = "0"
        self.balances["net_value"]["amount"] = "100"
        self.assertEqual(self.read()["snapshot"]["positions"][-1]["price"], 0)

    def test_margin_requires_positive_evidence_of_no_borrowing(self):
        self.account["cash_or_margin"] = self.balances["cash_or_margin"] = "margin"
        for margin in (None, {}, dict(loan_balances=None),
                       dict(loan_balances=[dict(currency="USD", amount="1")])):
            self.balances["margin"] = margin
            self.blocked("margin")
        self.balances["margin"] = dict(loan_balances=[])
        self.assertEqual(self.read()["status"], "ready")
        self.account["cash_or_margin"] = self.balances["cash_or_margin"] = "unknown"
        self.blocked("margin")

    def test_unsupported_row_cannot_disappear_even_if_total_matches(self):
        for kind in ("cash", "option", "future_option", "bond", "mutualfund", "crypto", "other"):
            with patch.dict(self.item["instrument"], kind=kind):
                self.blocked("unsupported")
        for value in (True, None, 0):
            with patch.dict(self.item, cash_equivalent=value):
                self.blocked("cash_equivalent")
        for obj in (self.item, self.item["instrument"]):
            with patch.dict(obj, currency="HKD"):
                self.blocked("unsupported")
        for value in (None, "XLON"):
            with patch.dict(self.item["instrument"], exchange=value):
                self.blocked("unsupported")
        self.positions["option_positions"] = [{}]
        self.blocked("incomplete")

    def test_positions_envelope_must_be_unambiguous_and_complete(self):
        for extra in (dict(results=[]), dict(results=[self.item]), dict(partial=False),
                      dict(pagination={}), dict(next_cursor="more"), dict(truncated=True)):
            with patch.dict(self.positions, extra):
                self.assertEqual(self.blocked("incomplete")["reason"], "positions_keys")
        rows = self.positions.pop("positions")
        for extra in ({}, dict(data=rows), dict(results=rows, other=[])):
            with patch.dict(self.positions, extra):
                self.assertEqual(self.blocked("incomplete")["reason"], "positions_keys")

    def test_empty_incomplete_and_duplicate_rows_cannot_clear(self):
        for extra in (security(), deepcopy(self.item)):
            if extra["instrument"]["id"] == self.item["instrument"]["id"]:
                extra["instrument"].update(symbol="OTHER", raw_symbol="OTHER")
            with patch.dict(self.positions, positions=[self.item, extra]):
                self.blocked("duplicate")
        for items in ([], None, {}, [None], [self.item] * 1000):
            with patch.dict(self.positions, positions=items):
                self.blocked()
        self.positions["positions"] = []
        self.balances["net_value"]["amount"] = "10.00"
        self.blocked("incomplete")

    def test_invalid_numbers_and_missing_cost(self):
        for key in ("units", "price", "cost_basis"):
            for value in (True, "NaN", float("inf"), "", "1,000", "-1", "1e900", 10**16):
                with patch.dict(self.item, {key: value}):
                    self.blocked("invalid_amount")
        for key in ("units", "price"):
            for value in (None, 0):
                with patch.dict(self.item, {key: value}):
                    self.blocked("invalid_amount")
        self.item["cost_basis"] = None
        self.assertIsNone(self.read()["snapshot"]["positions"][0]["cost_basis"])

    def test_split_and_reconciliation_are_not_silently_adjusted(self):
        self.item["units"] = "5"
        failure = self.blocked("unreconciled")
        self.assertEqual(failure["reported_total"], 110)
        self.assertEqual(failure["broker_valuation_total"], 210)
        self.assertEqual(failure["reconciliation_difference_native"], 100)
        self.item.update(price="20", cost_basis="15", tax_lots=[dict(quantity="5", position_type="LONG")])
        self.balances["net_value"]["amount"] = "110.05"
        snapshot = self.read()["snapshot"]
        self.assertEqual(snapshot["positions"][0]["quantity"], 5)
        self.assertEqual(snapshot["positions"][0]["cost_basis"], 75)
        self.assertIn("拆股", snapshot["warnings"][0])
        self.balances["net_value"]["amount"] = "110.06"
        self.blocked("unreconciled")

    def test_tax_lots_and_accounting_flags_cannot_hide_partial_or_short_holdings(self):
        for lots in ([dict(quantity="2", position_type="LONG")],
                     [dict(quantity="2.5", position_type="SHORT")], [dict(quantity=None)]):
            with patch.dict(self.item, tax_lots=lots):
                self.blocked()
        with patch.dict(self.item["instrument"], split_pending=True):
            self.blocked("unsupported")

    def test_order_independent_replay_and_total_of_fractional_holdings(self):
        self.positions["positions"].extend([security("FUND", "etf"), security("SYN", "adr")])
        self.balances["net_value"]["amount"] = "310"
        first = self.read()["snapshot"]
        self.assertEqual(len(first["positions"]), 4)
        self.positions["positions"].reverse()
        self.assertEqual(first, self.read()["snapshot"])
        self.positions["results"] = self.positions.pop("positions")
        self.assertEqual(first, self.read(previous_snapshot=first)["snapshot"])

    def test_old_desktop_replay_is_separate_and_never_impersonated(self):
        old = dict(source="thinkorswim_in_memory_probe", schema=1, observed_at=NOW.isoformat(),
                   account_id=str(uuid4()), currency="USD", raw_cash_balance=10, raw_account_net_liq=110,
                   positions=[dict(symbol="DEMO", currency="USD", quantity=2.5, raw_market_value=100,
                                   raw_open_cost=75, raw_cost_per_unit=30)])
        before = deepcopy(old)
        observed = desktop_observations.normalize(old, now=NOW)
        snapshot = self.read()["snapshot"]
        self.assertEqual(observed["positions"][0]["implied_price"], snapshot["positions"][0]["price"])
        self.assertEqual(observed["account_net_liq"], snapshot["reported_total"])
        self.assertNotEqual(snapshot["positions"][0]["quote_source"], desktop_observations.TOS_PRICE_SOURCE)
        for payload in (old, observed, dict(positions=[], option_positions=[], balances=[])):
            self.raw = payload
            self.blocked("incomplete")
        self.assertEqual(before, old)

    def test_optional_account_status_omission_allowed_but_explicit_non_open_rejected(self):
        del self.account["status"]
        result = self.read()
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["reason"], "")
        for explicit in (None, "closed", "archived", "unavailable", ""):
            self.account["status"] = explicit
            blocked = self.blocked("unavailable")
            self.assertEqual(blocked["reason"], "account_unavailable")

    def test_diagnostic_reason_codes_are_fixed_enums_without_private_data(self):
        import snaptrade_portfolio as st
        self.account["display_name"] = "PRIVATE_ACCOUNT_LABEL"
        # Transport error keeps fixed stage/reason only.
        err = st.PortfolioError("PRIVATE_UPSTREAM_MSG", 429, reason="http_429", stage="positions")
        reader = Mock(side_effect=err)
        out = snap.read_snapshot(reader, **self.scope, now=NOW)
        self.assertEqual(out["status"], "read_failed")
        self.assertEqual(out["reason"], "read_failed:positions:http_429")
        self.assertNotIn("PRIVATE_UPSTREAM_MSG", json.dumps(out))
        # Optional-in-OpenAPI institution_id and cash_or_margin omission report exact fixed codes while staying fail-closed.
        no_inst = deepcopy(self.raw)
        del no_inst[snap.ACCOUNT]["institution_id"]
        res = snap.read_snapshot(Mock(return_value=no_inst), **self.scope, now=NOW)
        self.assertEqual((res["status"], res["reason"]), ("incomplete", "account_institution_missing"))
        no_com = deepcopy(self.raw)
        del no_com[snap.ACCOUNT]["cash_or_margin"]
        res = snap.read_snapshot(Mock(return_value=no_com), **self.scope, now=NOW)
        self.assertEqual((res["status"], res["reason"]), ("incomplete", "account_cash_or_margin_missing"))
        # Specific validation gates produce distinct fixed codes.
        self.item["instrument"]["exchange"] = "NASDAQ"
        self.assertEqual(self.blocked("unsupported")["reason"], "instrument_exchange")
