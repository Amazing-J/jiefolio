from tests import support
"""Real SQLite checks for the minute scheduler. All data and source events are synthetic."""
from contextlib import contextmanager, ExitStack
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from app import Store, today
import dividend_discovery as board
import refresh_policy as policy
import stock_analysis as stock
import stock_research_data


@contextmanager
def trace_reads(store):
    connect = store.db
    tables, statements, rows = set(), [], []

    def authorize(action, table, column, database, trigger):
        if action == sqlite3.SQLITE_READ:
            tables.add(table)
        return sqlite3.SQLITE_OK

    @contextmanager
    def traced():
        with connect() as db:
            def record(cursor, values):
                rows.append(values)
                return sqlite3.Row(cursor, values)
            db.row_factory = record
            db.set_authorizer(authorize)
            db.set_trace_callback(statements.append)
            yield db

    with patch.object(store, 'db', traced):
        yield tables, statements, rows


class ResearchDueTests(unittest.TestCase):
    at = datetime(2026, 12, 27, 13, tzinfo=policy.TZ)

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        folder = stack.enter_context(tempfile.TemporaryDirectory())
        self.store = support.ScheduledStore(Path(folder)/'synthetic.sqlite3', seed=False)
        self.generation = stack.enter_context(patch.object(board, '_public_generation', return_value='g1'))
        self.research = stack.enter_context(patch.object(stock, 'start_refresh'))
        self.dividends = stack.enter_context(patch.object(board, 'start_refresh'))

    def claimed(self):
        shared = dict(enabled=True, attempt=policy.attempt(self.at), cadence_version=policy.VERSION,
                      public_cache_generation='g1')
        board._state(self.store, **shared)
        stock._state(self.store, **shared, public_source_attempt='g1',
                     source_schema_attempt=stock_research_data.SOURCE_SCHEMA_VERSION)

    def test_idle_checks_only_read_indexed_keys_even_with_large_history(self):
        self.claimed()
        value = json.dumps({'padding': 'x'*8192})
        with self.store.db() as db:
            db.executemany('INSERT INTO stock_research_reports VALUES(?,?,?,?,?)',
                           ((str(i), 'TEST|USD', '2026-12-26', str(i), value) for i in range(1024)))
            for table in ('stock_research_cache', 'dividend_discovery_cache'):
                db.executemany('INSERT INTO '+table+' VALUES(?,?,?,?,?)',
                               ((str(i), 'USD', value, '2026-12-26', '') for i in range(128)))
            for table in ('stock_research_state', 'dividend_discovery_state', 'settings'):
                db.executemany('INSERT INTO '+table+' VALUES(?,?)',
                               (('unrelated'+str(i), value) for i in range(64)))
        for module, table, limit in ((stock, 'stock_research_state', 7), (board, 'dividend_discovery_state', 5)):
            for hour in (5, 13, 16):
                with self.subTest(module=module.__name__, hour=hour):
                    with trace_reads(self.store) as (tables, sql, rows):
                        self.assertFalse(module.due(self.store, self.at.replace(hour=hour)))
                    self.assertEqual(tables, {'settings', table})
                    self.assertLessEqual(len(rows), limit)
                    with self.store.db() as db:
                        for statement in sql:
                            self.assertTrue(statement.strip().upper().startswith('SELECT'))
                            plan = list(db.execute('EXPLAIN QUERY PLAN '+statement))
                            self.assertTrue(all('SEARCH' in row[3] for row in plan), statement)
        self.research.assert_not_called()
        self.dividends.assert_not_called()

    def test_running_and_missing_auto_sync_stop_before_state_reads(self):
        self.store.stock_analysis_running = self.store.dividend_discovery_running = True
        with trace_reads(self.store) as (_, statements, _):
            self.assertFalse(stock.due(self.store, self.at))
            self.assertFalse(board.due(self.store, self.at))
        self.assertEqual(statements, [])
        self.store.stock_analysis_running = self.store.dividend_discovery_running = False
        with self.store.db() as db:
            db.execute("DELETE FROM settings WHERE key='auto_sync'")
        with trace_reads(self.store) as (tables, _, rows):
            self.assertFalse(stock.due(self.store, self.at))
            self.assertFalse(board.due(self.store, self.at))
        self.assertEqual(tables, {'settings'})
        self.assertFalse(rows)
        self.generation.assert_not_called()
        self.research.assert_not_called()
        self.dividends.assert_not_called()

    def test_empty_ledger_waits_for_board_and_never_reads_unrelated_payloads(self):
        with self.store.db() as db:
            db.execute("INSERT INTO stock_research_reports VALUES('1','TEST|USD','2026-12-26','one','bad')")
            db.execute("INSERT INTO dividend_discovery_cache VALUES('TEST','USD','bad','2026-12-26','')")
            db.execute("INSERT INTO dividend_discovery_state VALUES('progress','bad')")
        before = self.at.replace(hour=7)
        with trace_reads(self.store) as (tables, _, _):
            self.assertFalse(stock.due(self.store, before))
            self.assertFalse(board.due(self.store, before))
            self.assertFalse(stock.due(self.store, self.at))
            self.assertTrue(board.due(self.store, self.at))
            self.assertTrue(stock.due(self.store, self.at))
            self.assertFalse(stock.due(self.store, self.at))
            self.assertFalse(board.due(self.store, self.at))
        self.assertLessEqual(tables, {'settings', 'stock_research_state', 'dividend_discovery_state',
                                      'watchlist', 'positions', 'accounts'})
        self.research.assert_called_once_with(self.store, scheduled=True)
        self.dividends.assert_called_once_with(self.store)
        with self.store.db() as db:
            self.assertEqual(db.execute('SELECT data FROM stock_research_reports').fetchone()[0], 'bad')
            self.assertEqual(db.execute('SELECT data FROM dividend_discovery_cache').fetchone()[0], 'bad')

    def test_subject_check_matches_personal_research_with_and_without_fx(self):
        with self.store.db() as db:
            db.execute("INSERT INTO fx VALUES('USD',7,?,'synthetic','')", (today(),))
        fields = dict(name='Synthetic', symbol='TEST', currency='USD', provider='yahoo',
                      asset_class='equity', strategy='direct')
        pid = self.store.save_position(dict(fields, price=5, quantity=1, quote_date=today()))
        self.store.tools.save_watch(dict(fields, region='US'))
        with self.store.db() as db:
            self.store.put_setting(db, 'amount_only_positions', [pid])
            db.execute('UPDATE watchlist SET active=0')
        for change, expected in (("UPDATE positions SET provider='manual'", False),
                                 ("UPDATE positions SET quantity=2", True),
                                 ("DELETE FROM fx", True),
                                 ("UPDATE positions SET quantity=0", False),
                                 ("UPDATE positions SET quantity=1,provider='yahoo',is_snapshot=1", False),
                                 ("UPDATE positions SET is_snapshot=0,quote_symbol='!'", False),
                                 ("UPDATE positions SET quote_symbol=''", True),
                                 ("UPDATE positions SET account_id='orphan'", False),
                                 ("UPDATE watchlist SET active=1,name='Example ETF'", False),
                                 ("UPDATE watchlist SET name='Test',strategy='index'", False),
                                 ("UPDATE watchlist SET strategy='direct'", True)):
            with self.subTest(change=change):
                with self.store.db() as db:
                    db.execute(change)
                    db.execute('DELETE FROM stock_research_state')
                self.assertEqual(bool(stock.subjects(self.store)), expected)
                with patch.object(self.store, 'overview', side_effect=AssertionError('expensive overview')):
                    self.assertEqual(stock.due(self.store, self.at), expected)

    def test_invalid_gate_json_is_not_treated_as_first_run(self):
        for module, table in ((stock, 'stock_research_state'), (board, 'dividend_discovery_state')):
            with self.subTest(table=table):
                with self.store.db() as db:
                    db.execute("INSERT INTO "+table+" VALUES('enabled','bad')")
                with self.assertRaises(json.JSONDecodeError):
                    module.due(self.store, self.at)
                with self.store.db() as db:
                    self.assertEqual([tuple(r) for r in db.execute('SELECT * FROM '+table)], [('enabled', 'bad')])
        self.research.assert_not_called()
        self.dividends.assert_not_called()

    def test_legacy_enabled_values_keep_distinct_board_and_stock_rules(self):
        for value in (None, 0, 1, 'false'):
            with self.subTest(value=value):
                stock._state(self.store, enabled=value)
                board._state(self.store, enabled=value, attempt=None)
                self.assertFalse(stock.due(self.store, self.at))
                self.assertTrue(board.due(self.store, self.at))
                self.assertFalse(board.due(self.store, self.at))
        self.research.assert_not_called()

    def test_generation_and_old_cadence_claim_once_across_failure_restart_and_midnight(self):
        self.claimed()
        self.generation.return_value = 'g2'
        for module, start in ((stock, self.research), (board, self.dividends)):
            with self.subTest(module=module.__name__):
                start.side_effect = RuntimeError('synthetic start failure')
                with self.assertRaisesRegex(RuntimeError, 'synthetic start'):
                    module.due(self.store, self.at)
                start.side_effect = None
                store = support.ScheduledStore(self.store.path, seed=False)
                self.assertFalse(module.due(store, self.at+timedelta(minutes=1)))
                module._state(store, cadence_version='old')
                self.assertTrue(module.due(store, self.at))
                self.assertFalse(module.due(store, self.at))
                tomorrow = self.at+timedelta(days=1)
                self.assertFalse(module.due(store, tomorrow.replace(hour=0)))
                self.assertTrue(module.due(store, tomorrow.replace(hour=8, minute=30)))
                self.assertFalse(module.due(store, tomorrow))
                self.assertEqual(start.call_count, 3)
