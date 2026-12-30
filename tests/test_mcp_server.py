"""Black-box, isolated stdio contracts using invented holdings and local data only."""

import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import date, timedelta
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import app
import demo
import jiefolio_mcp as mcp

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "jiefolio_mcp.py"
TOOLS = {
    "overview",
    "holdings",
    "red_lines",
    "maturity_calendar",
    "review_summary",
    "simulate_rebalance",
}
SENTINEL = "PRIVATE_FIXTURE_DO_NOT_REVEAL"

# The observer runs before the entry point and its own guard. A caught or
# suppressed attempt still fails the test. No site packages are available.
WATCH = r"""
import sys,os,runpy
def observe(event,args):
    if event.startswith(("socket.","subprocess.","os.spawn","os.exec")) or event=="os.system":
        sys.stderr.write("outbound attempt\n")
        raise AssertionError()
    if event=="open" and args[2] & (os.O_CREAT|os.O_RDWR|os.O_WRONLY|os.O_TRUNC):
        sys.stderr.write("file write attempt\n")
        raise AssertionError()
    if event=="sqlite3.connect" and ("--demo" in sys.argv or not args[0].endswith("?mode=ro&immutable=1")):
        sys.stderr.write("unexpected SQLite connection\n")
        raise AssertionError()
sys.argv=sys.argv[1:]
sys.addaudithook(observe)
runpy.run_path(sys.argv[0],run_name="__main__")
"""


def request(ident, method, params=None):
    msg = dict(jsonrpc="2.0", method=method)
    if ident is not None:
        msg["id"] = ident
    if params is not None:
        msg["params"] = params
    return msg


def start(version="2025-06-18"):
    return [
        request(
            1,
            "initialize",
            dict(
                protocolVersion=version,
                clientInfo=dict(name="fixture", version="1"),
                capabilities={},
            ),
        ),
        request(None, "notifications/initialized"),
    ]


def call(name, args=None, ident=7):
    return request(
        ident, "tools/call", dict(name=name, arguments={} if args is None else args)
    )


def leg(amount=1, src="new_cash", dst="fixed_income:CNY", key="amount"):
    return {"from": src, "to": dst, key: amount}


def fingerprint(root):
    return {
        f.name: (
            f.stat().st_mtime_ns,
            f.stat().st_size,
            sha256(f.read_bytes()).hexdigest(),
        )
        for f in root.iterdir()
        if f.is_file()
    }


class MCPTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "synthetic balance.db"
        self.month = (
            date.fromisoformat(app.today()).replace(day=1) - timedelta(days=1)
        ).strftime("%Y-%m")

    def seed(self):
        store = demo.build(app, self.path)
        with store.db() as db:
            store.put_setting(db, "private_account_notes", SENTINEL)
            db.execute("UPDATE accounts SET name=?||rowid", (SENTINEL,))
            db.execute("UPDATE positions SET name=? WHERE id='cash'", (SENTINEL,))
            db.execute("UPDATE ledger SET note=? WHERE kind='income'", (SENTINEL,))
            settings = store.get_settings(db)
            events = settings["vesting_schedule"]
            events[0]["name"] = SENTINEL
            store.put_setting(db, "vesting_schedule", events)
        return store

    def run_server(self, frames, *args, watch=False, ok=True):
        cmd = [sys.executable, "-BS"]
        if watch:
            cmd += ["-c", WATCH]
        raw = b"".join(
            (x if isinstance(x, bytes) else json.dumps(x).encode()) + b"\n"
            for x in frames
        )
        proc = subprocess.run(
            [*cmd, str(SERVER), *args],
            cwd=ROOT,
            timeout=12,
            input=raw,
            capture_output=True,
            env=dict(
                HOME=str(self.root), TMPDIR=str(self.root), PATH=os.environ["PATH"]
            ),
        )
        self.assertNotIn(SENTINEL.encode(), proc.stdout + proc.stderr)
        if not ok:
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(proc.stdout)
            return []
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, b"")
        self.assertTrue(proc.stdout.endswith(b"\n"))
        lines = proc.stdout.splitlines(keepends=True)
        self.assertTrue(all(len(line) <= 65536 for line in lines))
        return [json.loads(line) for line in lines]

    def lifecycle(self, disk=False, cny=False):
        args = ["--db", str(self.path)] if disk else ["--demo"]
        month = self.month if disk else "2025-12"
        if cny:
            args += ["--unit", "cny"]
        scenario = leg(5000, key="amount_cny") if cny else leg(5)
        requests = start() + [
            request(2, "ping"),
            request(3, "tools/list", {}),
            call("overview", {}, 4),
            call("holdings", {}, 5),
            call("red_lines", {"only_breaches": True}, 6),
            call("maturity_calendar", {}, 7),
            call("review_summary", dict(start_month=month, end_month=month), 8),
            call("simulate_rebalance", dict(legs=[scenario]), 9),
            call("overview", {}, 10),
        ]
        rows = self.run_server(requests, *args, watch=True)
        self.assertEqual([r["id"] for r in rows], list(range(1, 11)))
        self.assertTrue(
            all(r["jsonrpc"] == "2.0" and "result" in r for r in rows), rows[:2]
        )
        self.assertEqual(rows[0]["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(rows[1]["result"], {})
        tools = rows[2]["result"]["tools"]
        self.assertEqual({t["name"] for t in tools}, TOOLS)
        self.assertEqual(len(tools), 6)
        for t in tools:
            self.assertEqual(
                t["annotations"],
                dict(
                    readOnlyHint=True,
                    destructiveHint=False,
                    idempotentHint=True,
                    openWorldHint=False,
                ),
            )
            self.assertIs(t["inputSchema"]["additionalProperties"], False)
        data = []
        for row in rows[3:]:
            r = row["result"]
            self.assertFalse(r["isError"])
            payload = json.loads(r["content"][0]["text"])
            self.assertEqual(payload, r["structuredContent"])
            self.assertEqual(payload["unit"], "cny" if cny else "unit100")
            data.append(payload)
        overview, holdings, lines, calendar, review, sim, after = data
        self.assertEqual(overview, after)
        self.assertEqual(overview["net"], 130000 if cny else 100)
        self.assertTrue(overview["valuation_complete"])
        self.assertEqual(holdings["total_count"], 8)
        self.assertEqual(
            set(holdings["rows"][0]),
            {"label", "asset_class", "currency", "value", "weight_bp", "stale"},
        )
        self.assertAlmostEqual(
            holdings["rows"][0]["value"], 20000 if cny else 20000 / 1300, places=5
        )
        self.assertEqual(
            lines["rules"],
            [dict(code="employer", state="red", actual_bp=2033, limit_bp=1500)],
        )
        self.assertEqual(
            [e["kind"] for e in calendar["events"]], ["maturity", "vesting"]
        )
        self.assertTrue(review["verified"])
        self.assertFalse(review["estimated"])
        divisor = 1 if cny else 1300
        for key, value in dict(
            opening=110000, closing=118000, external_flow=6000
        ).items():
            self.assertAlmostEqual(review[key], value / divisor, places=5)
        for key, value in dict(
            price=1300, fx=500, dividends=100, interest=150, fees=-50, residual=0
        ).items():
            self.assertAlmostEqual(
                review["attribution"][key], value / divisor, places=5
            )
        self.assertEqual(len(sim["before"]["stress_tests"]), 3)
        self.assertEqual(len(sim["after"]["stress_tests"]), 3)
        self.assertNotEqual(
            sim["before"]["allocation_bp"], sim["after"]["allocation_bp"]
        )
        self.assertEqual(len(sim["transitions"]), 12)
        self.assertEqual(sim["annual_income_delta"], 0)
        self.assertAlmostEqual(
            sim["after"]["investable_net"] - sim["before"]["investable_net"],
            5000 if cny else 5,
        )
        for token in (
            "Harbor cash",
            "Orbit",
            "DEMO-US",
            "employee grant",
            "account_id",
            "issuer",
            "quote_symbol",
            "access_token",
        ):
            self.assertNotIn('"' + token + '"', json.dumps(data))
        if not cny:
            for raw in ("130000.0", "123000.0", "118000.0", "20000.0", "110000.0"):
                self.assertNotIn(raw, json.dumps(data))

    def test_demo_full_lifecycle_no_network_or_sqlite(self):
        self.lifecycle()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_demo_explicit_cny(self):
        self.lifecycle(cny=True)

    def test_all_tools_leave_sqlite_and_sidecars_untouched(self):
        self.seed()
        before = fingerprint(self.root)
        self.assertEqual(set(before), {self.path.name})
        for cny in (False, True):
            self.lifecycle(disk=True, cny=cny)
            self.assertEqual(before, fingerprint(self.root))
            self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_real_read_handle_is_query_only(self):
        self.seed()
        before = fingerprint(self.root)
        with patch.object(app.Store, "__init__", side_effect=AssertionError()):
            db, _, _ = mcp.database(str(self.path))
            with mcp.closing(db):
                db.set_authorizer(None)
                self.assertEqual(db.execute("PRAGMA query_only").fetchone()[0], 1)
                with self.assertRaises(sqlite3.DatabaseError):
                    db.execute("DELETE FROM positions")
                self.assertEqual(mcp.Portfolio("unit100", db).overview()["net"], 100)
        self.assertEqual(before, fingerprint(self.root))

    def test_file_rejection_never_creates_files(self):
        for name in (
            str(self.path),
            "file:synthetic.db?mode=rwc",
            ":memory:",
            "https://example.invalid/book",
        ):
            self.run_server([], "--db", name, ok=False)
        self.assertEqual(list(self.root.iterdir()), [])
        self.seed()
        link = self.root / "alias.db"
        link.symlink_to(self.path)
        self.run_server([], "--db", str(link), ok=False)
        link.unlink()
        sidecar = Path(str(self.path) + "-wal")
        sidecar.write_bytes(b"uncheckpointed fixture")
        before = fingerprint(self.root)
        self.run_server([], "--db", str(self.path), ok=False)
        self.assertEqual(before, fingerprint(self.root))

    def test_lifecycle_and_version_negotiation(self):
        for version in ("2024-11-05", "2025-03-26", "2025-11-25", "2099-01-01"):
            rows = self.run_server(
                [
                    request(0, "tools/list"),
                    *start(version),
                    request(2, "unknown"),
                    call("overview"),
                ],
                "--demo",
            )
            self.assertEqual(rows[0]["error"]["code"], -32002)
            self.assertEqual(
                rows[1]["result"]["protocolVersion"],
                version if version in mcp.PROTOCOLS else mcp.PROTOCOLS[0],
            )
            self.assertEqual(rows[2]["error"]["code"], -32601)
            self.assertEqual(
                "structuredContent" in rows[3]["result"], version >= "2025-06-18"
            )

    def rejected(self, bad):
        rows = self.run_server(
            [*start(), *bad, request(99, "ping")], "--demo", watch=True
        )
        self.assertEqual(len(rows), len(bad) + 2)
        for row in rows[1:-1]:
            self.assertIn("error", row)
        self.assertEqual(rows[-1]["result"], {})

    def test_malformed_duplicate_oversize_and_nonfinite(self):
        self.rejected(
            [
                b"[",
                b'{"jsonrpc":"2.0","id":4,"id":8,"method":"ping"}',
                b"{}",
                b"[]",
                b"\xff",
                b"x" * 8193,
                b"x" * 80000,
                b"[" * 1100 + b"]" * 1100,
                call("holdings", {"limit": float("nan")}),
                call("holdings", {"limit": float("inf")}),
                b'{"id":9,"method":"ping","jsonrpc":"2.0","params":{"k":1e9999}}',
                call("holdings", {"asset_class": "x" * 513}),
            ]
        )

    def test_closed_tool_contracts(self):
        self.rejected(
            [
                call("__class__"),
                call("unknown"),
                call("overview", dict(db=SENTINEL)),
                call("holdings", dict(asset_class="https://example.invalid")),
                call("maturity_calendar", dict(kind="../file")),
                call("red_lines", dict(only_breaches=1)),
                call("maturity_calendar", dict(days=31)),
                call("holdings", dict(limit=False)),
                call("holdings", dict(limit=51)),
                call("holdings", dict(limit=0)),
                request(
                    5, "tools/call", dict(name="overview", arguments={}, path="file")
                ),
                call("overview", []),
                request(True, "tools/list"),
            ]
        )

    def test_calendar_and_filter_limits(self):
        rows = self.run_server(
            [
                *start(),
                call("holdings", dict(asset_class="equity", limit=1)),
                call("maturity_calendar", dict(days=14)),
                call("maturity_calendar", dict(kind="vesting", days=20)),
            ],
            "--demo",
        )
        data = [r["result"]["structuredContent"] for r in rows[1:]]
        self.assertEqual(data[0]["total_count"], 4)
        self.assertEqual(len(data[0]["rows"]), 1)
        self.assertEqual(len(data[1]["events"]), 1)
        self.assertFalse(data[2]["events"])

    def test_invalid_months_and_missing_history(self):
        self.rejected(
            [
                call("review_summary", dict(start_month=a, end_month=b))
                for a, b in (
                    ("2025-12", "2025-11"),
                    ("2024-12", "2025-12"),
                    ("2025-13", "2025-13"),
                    ("2025-1", "2025-02"),
                )
            ]
        )
        data = self.run_server(
            [
                *start(),
                call(
                    "review_summary", dict(start_month="2020-01", end_month="2020-12")
                ),
            ],
            "--demo",
        )
        summary = data[-1]["result"]["structuredContent"]
        self.assertFalse(summary["verified"])
        self.assertIsNone(summary["opening"])

    def test_leg_validation_and_no_overselling(self):
        self.rejected(
            [
                call("simulate_rebalance", dict(legs=legs))
                for legs in (
                    [],
                    [leg()] * 21,
                    [leg(-1)],
                    [leg(True)],
                    [leg(0)],
                    [leg(100, src="cash:CNY")],
                    [leg(src="holding:H999")],
                    [leg(dst="new_cash")],
                    [leg(src="cash:CNY", dst="cash:CNY")],
                    [leg(src="file:sqlite")],
                    [leg(dst="https://example.invalid")],
                    [leg(key="amount_cny")],
                    [dict(leg(), order=True)],
                    [leg(), None],
                )
            ]
        )

    def test_unit100_simulation_is_independent_of_book_scale(self):
        store = self.seed()
        # The first amount used to cross the CNY cent cutoff only on the
        # larger book. The last inflow crossed the CNY upper bound there.
        amounts = [0.0000075, 0.009, 0.011, 0.01, 0.29, 6_000_000]
        scenarios = [[leg(a)] for a in amounts] + [
            [leg(25.01, src="cash:CNY")],
            [leg(100, src="cash:CNY")],
            [leg(100.01, src="cash:CNY")],
            [leg(1), leg(0.999)],
        ]
        frames = [*start(), request(2, "tools/list")] + [
            call("simulate_rebalance", dict(legs=legs), i)
            for i, legs in enumerate(scenarios, 3)
        ]
        reports = []
        for net in (100_000, 200_000):
            with store.db() as db:
                db.execute("UPDATE positions SET active=(id='cash')")
                db.execute(
                    "UPDATE positions SET quantity=?, price=1 WHERE id='cash'", (net,)
                )
                store.put_setting(
                    db,
                    "allocation_profile",
                    dict(monthly_expenses_cny=net / 4, emergency_months=3),
                )
            before = fingerprint(self.root)
            rows = self.run_server(frames, "--db", str(self.path), watch=True)
            self.assertEqual(before, fingerprint(self.root))
            tool = next(
                t
                for t in rows[1]["result"]["tools"]
                if t["name"] == "simulate_rebalance"
            )
            spec = tool["inputSchema"]["properties"]["legs"]["items"]["properties"][
                "amount"
            ]
            self.assertEqual((spec["minimum"], spec["multipleOf"]), (0.01, 0.01))
            reports.append(rows[2:])
        self.assertEqual(*reports)
        self.assertEqual(
            ["result" in row for row in reports[0]],
            [False, False, False, True, True, True, True, True, False, False],
        )
        sale = reports[0][6]["result"]["structuredContent"]
        cash = next(r for r in sale["transitions"] if r["code"] == "cash")
        self.assertEqual((cash["before"], cash["after"]), ("green", "red"))
        self.assertEqual(sale["after"]["investable_net"], 100)

    def test_unit100_precision_is_checked_before_float_rounding(self):
        wire = json.dumps(call("simulate_rebalance", dict(legs=[leg(0.01)])))
        self.rejected([wire.replace("0.01", "0.01000000000000000001").encode()])

    def test_missing_fx_cannot_invent_valuation(self):
        store = self.seed()
        with store.db() as db:
            db.execute("DELETE FROM fx WHERE currency='USD'")
        rows = self.run_server(
            [
                *start(),
                call("overview"),
                call("simulate_rebalance", dict(legs=[leg()])),
            ],
            "--db",
            str(self.path),
        )
        data = rows[1]["result"]["structuredContent"]
        self.assertFalse(data["valuation_complete"])
        self.assertIsNone(data["net"])
        self.assertIn("error", rows[2])

    def test_nonpositive_base_does_not_fall_back_to_currency(self):
        store = self.seed()
        with store.db() as db:
            db.execute("UPDATE positions SET quantity=135000 WHERE id='debt'")
        rows = self.run_server(
            [
                *start(),
                call("overview"),
                call("holdings"),
                call("simulate_rebalance", dict(legs=[leg()])),
            ],
            "--db",
            str(self.path),
            watch=True,
        )
        status = rows[1]["result"]["structuredContent"]
        self.assertIn("normalization_unavailable", status["warnings"])
        self.assertIsNone(status["net"])
        self.assertTrue(
            all(
                p["value"] is None
                for p in rows[2]["result"]["structuredContent"]["rows"]
            )
        )
        self.assertIn("error", rows[3])

    def test_anonymous_holding_selector_rebalances_without_inflow(self):
        scenario = call("simulate_rebalance", dict(legs=[leg(2, src="holding:H001")]))
        rows = self.run_server([*start(), scenario, scenario], "--demo", watch=True)
        self.assertEqual(rows[1], rows[2])
        report = rows[1]["result"]["structuredContent"]
        self.assertEqual(
            report["before"]["investable_net"], report["after"]["investable_net"]
        )
        self.assertLess(
            report["after"]["allocation_bp"]["cash"],
            report["before"]["allocation_bp"]["cash"],
        )

    def test_unreconciled_cash_flow_remains_visible(self):
        store = self.seed()
        with store.db() as db:
            db.execute("UPDATE ledger SET base_flow=base_flow-100 WHERE kind='income'")
        request = call(
            "review_summary", dict(start_month=self.month, end_month=self.month)
        )
        rows = self.run_server(
            [*start(), request], "--db", str(self.path), "--unit", "cny"
        )
        report = rows[1]["result"]["structuredContent"]
        self.assertFalse(report["verified"])
        self.assertEqual(report["external_flow"], 5900)
        self.assertEqual(report["attribution"]["residual"], 100)

    def test_snapshot_replacement_invalidates_open_session(self):
        self.seed()
        db, path, stamp = mcp.database(str(self.path))
        with mcp.closing(db):
            session = mcp.Session(mcp.Portfolio("unit100", db), path, stamp)
            for req in start():
                session.dispatch(req)
            self.assertIn("result", session.dispatch(call("overview")))
            path.rename(self.root / "original.db")
            path.write_bytes(b"replacement")
            self.assertIn("error", session.dispatch(call("overview")))

    def test_response_budget(self):
        sink = io.BytesIO()
        session = mcp.Session(mcp.Portfolio("unit100"))
        with patch.object(
            session, "dispatch", return_value=dict(id=1, result="x" * 65536)
        ):
            mcp.serve(session, io.BytesIO(b"{}\n"), sink)
        self.assertLessEqual(len(sink.getvalue()), 65536)
        self.assertIn("error", json.loads(sink.getvalue()))
