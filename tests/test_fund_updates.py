from tests import support
import copy
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app import Store, TZ, identified_position_input, today
import app
import fund_updates


class FundUpdateTests(unittest.TestCase):
    def setUp(self):
        self.guard = patch('instrument_resolver.assert_unit_nav_fund', return_value={})
        self.guard.start()
        self.addCleanup(self.guard.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.store = support.ScheduledStore(Path(self.tmp.name) / 'assets.sqlite3', seed=False)
        with self.store.db() as db:
            db.execute("INSERT INTO fx VALUES('CNY',1,?,'test','')", (today(),))
            self.aid = self.store.account(db, '基金账户', 'CNY')
        self.fund = {'account_id': self.aid, 'name': '合成指数基金A', 'symbol': '110011',
            'quote_symbol': '110011', 'currency': 'CNY', 'provider': 'fund_nav',
            'quantity': 123.45, 'price': 1.1, 'quote_date': '2026-01-01',
            'asset_class': 'equity', 'strategy': 'index'}
        self.pid = self.store.save_position(self.fund)

    def tearDown(self):
        self.tmp.cleanup()

    def row(self, pid=None):
        with self.store.db() as db:
            return dict(db.execute('SELECT * FROM positions WHERE id=?', (pid or self.pid,)).fetchone())

    def test_formal_nav_updates_values_once_per_code_without_inventing_shares(self):
        other = self.store.save_position({**self.fund, 'quantity': 10})
        manual = self.store.save_position({**self.fund, 'name': '仅有金额', 'provider': 'manual',
            'quantity': 1, 'price': 900, 'amount_only': True})
        with patch.object(self.store.integrations, 'quote', return_value=(1.25, today(), 'CNY', '正式单位净值')) as quote:
            results = fund_updates.refresh(self.store)
        self.assertEqual(quote.call_count, 1)
        self.assertTrue(all(r['ok'] for r in results))
        self.assertEqual((self.row()['quantity'], self.row()['price']), (123.45, 1.25))
        self.assertEqual((self.row(other)['quantity'], self.row(other)['price']), (10, 1.25))
        self.assertEqual((self.row(manual)['quantity'], self.row(manual)['price']), (1, 900))
        with self.store.db() as db:
            self.assertFalse(db.execute('SELECT 1 FROM monthly_archives').fetchone())

    def test_invalid_raw_nav(self):
        for value in (True, False, 0, -1, float('nan'), float('inf')):
            payload = {'Data': {'LSJZList': [{'DWJZ': value, 'FSRQ': today()}]}}
            with self.subTest(value=value), patch('app.fetch_json', return_value=payload):
                with self.assertRaises(ValueError):
                    app.fund_quote(self.fund['symbol'])

    def test_nav_date_observes_both_session_and_calendar_limits(self):
        with patch('app.datetime') as clock:
            clock.now.return_value = datetime(2026, 11, 9, 16, tzinfo=TZ)  # Monday
            self.assertEqual(app.valid_nav_date('2026-11-05'), '2026-11-05')
            with self.assertRaises(app.StaleData):
                app.valid_nav_date('2026-11-04')  # three sessions
            clock.now.return_value = datetime(2026, 10, 7, 16, tzinfo=TZ)
            with self.assertRaises(app.StaleData):
                app.valid_nav_date('2026-09-30')  # long closure, over five days

    def test_boolean_nav_fails_manual_and_scheduled_health(self):
        payload = {'Data': {'LSJZList': [{'DWJZ': True, 'FSRQ': today()}]}}
        with patch('app.fetch_json', return_value=payload):
            self.assert_rejected_nav('bad_payload')

    def test_stale_nav_newer_than_existing_mark_fails_manual_and_scheduled_health(self):
        stale = (datetime.now(TZ).date() - timedelta(days=20)).isoformat()
        with patch.object(self.store.integrations, 'quote', return_value=(1.7, stale, 'CNY', 'synthetic')):
            self.assert_rejected_nav('stale_data')

    def assert_rejected_nav(self, category):
        current = datetime.now(TZ)
        old = (current.date() - timedelta(days=30)).isoformat()
        with self.store.db() as db:
            db.execute('UPDATE positions SET quote_date=? WHERE id=?', (old, self.pid))
        fields = ('quantity', 'price', 'quote_date', 'updated_at')
        before = self.row()
        for streak, scheduled in enumerate((False, True), start=1):
            with self.subTest(scheduled=scheduled):
                if scheduled:
                    self.assertTrue(fund_updates.due(self.store, current.replace(hour=8, minute=35)))
                else:
                    app.run_sync(self.store, 'manual', ['fund_nav'])
                row = self.row()
                self.assertEqual([row[k] for k in fields], [before[k] for k in fields])
                self.assertTrue(row['sync_error'])
                health = self.store.overview()['source_health']['fund_nav']
                self.assertEqual((health['error_class'], health['fail_streak']), (category, streak))
                self.assertIsNone(health['last_ok_at'])
                self.assertTrue(health['last_error'])

    def test_missing_old_future_wrong_currency_nonfinite_preserve_valuation(self):
        bad = [(0, today(), 'CNY', 'test'), (float('nan'), today(), 'CNY', 'test'),
            (1.3, '2025-12-31', 'CNY', 'test'), (1.3, '2099-01-01', 'CNY', 'test'),
            (1.3, today(), 'USD', 'test')]
        for quote in bad:
            with self.subTest(quote=quote), patch.object(self.store.integrations, 'quote', return_value=quote):
                self.assertFalse(fund_updates.refresh(self.store)[0]['ok'])
                row = self.row()
                self.assertEqual((row['price'], row['quantity'], row['quote_date']), (1.1, 123.45, '2026-01-01'))
        with patch.object(self.store.integrations, 'quote', side_effect=OSError('offline')):
            self.assertFalse(fund_updates.refresh(self.store)[0]['ok'])
        self.assertEqual(self.row()['price'], 1.1)

    def test_failed_source_is_checked_once_for_three_positions_in_the_same_fund(self):
        second = self.store.save_position({**self.fund, 'quantity': 10})
        third = self.store.save_position({**self.fund, 'quantity': 25})
        fields = ('quantity', 'price', 'quote_date', 'updated_at')
        before = {pid: tuple(self.row(pid)[key] for key in fields) for pid in (self.pid, second, third)}
        with patch.object(self.store.integrations, 'quote', side_effect=OSError('synthetic source unavailable')) as quote, \
                patch.object(self.store, 'capture') as capture:
            results = fund_updates.refresh(self.store)
        quote.assert_called_once()
        capture.assert_not_called()
        self.assertEqual(len(results), 3)
        self.assertTrue(all(result['ok'] is False for result in results))
        for pid, values in before.items():
            row = self.row(pid)
            self.assertEqual(tuple(row[key] for key in fields), values)
            self.assertTrue(row['sync_error'])

    def test_product_identity_failure_is_shared_without_rechecking_each_position(self):
        self.store.save_position({**self.fund, 'quantity': 10})
        self.store.save_position({**self.fund, 'quantity': 25})
        with patch('instrument_resolver.assert_unit_nav_fund', side_effect=ValueError('产品类型尚不能核验')) as identity, \
                patch.object(self.store.integrations, 'quote') as quote:
            results = fund_updates.refresh(self.store)
        identity.assert_called_once_with(self.fund['quote_symbol'])
        quote.assert_not_called()
        self.assertEqual(len(results), 3)
        self.assertTrue(all(result['ok'] is False for result in results))

    def test_concurrent_change_to_manual_is_not_overwritten(self):
        def quote(*args):
            with self.store.db() as db:
                db.execute("UPDATE positions SET provider='manual',price=99 WHERE id=?", (self.pid,))
            return 1.5, today(), 'CNY', 'test'
        with patch.object(self.store.integrations, 'quote', side_effect=quote):
            self.assertFalse(fund_updates.refresh(self.store)[0]['updated'])
        self.assertEqual((self.row()['provider'], self.row()['price']), ('manual', 99))

    def test_morning_evening_checks_are_persisted_and_only_refresh_funds(self):
        with patch('fund_updates.refresh', return_value=[]) as refresh:
            self.assertFalse(fund_updates.due(self.store, datetime(2026, 11, 7, 8, 29, tzinfo=TZ)))
            self.assertTrue(fund_updates.due(self.store, datetime(2026, 11, 7, 8, 30, tzinfo=TZ)))
            again = support.ScheduledStore(self.store.path, seed=False)
            self.assertFalse(fund_updates.due(again, datetime(2026, 11, 7, 12, 0, tzinfo=TZ)))
            self.assertTrue(fund_updates.due(self.store, datetime(2026, 11, 7, 22, 30, tzinfo=TZ)))
            self.assertFalse(fund_updates.due(self.store, datetime(2026, 11, 7, 23, 0, tzinfo=TZ)))
            self.assertTrue(fund_updates.due(self.store, datetime(2026, 11, 8, 8, 30, tzinfo=TZ)))
            self.assertEqual(refresh.call_count, 3)

    def test_same_published_nav_is_unchanged_and_keeps_original_update_time(self):
        with self.store.db() as db:
            db.execute('UPDATE positions SET updated_at=?,quote_date=? WHERE id=?',('2026-01-01T12:00:00+08:00',today(),self.pid))
        with patch.object(self.store.integrations,'quote',return_value=(1.1,today(),'CNY','synthetic formal NAV')),\
                patch('fund_updates.now',return_value='2026-11-09T22:30:00+08:00'):
            result=fund_updates.refresh(self.store)[0]
        self.assertTrue(result['ok']);self.assertFalse(result['updated']);self.assertEqual(result['outcome'],'unchanged')
        self.assertEqual(self.row()['updated_at'],'2026-01-01T12:00:00+08:00')
        self.assertEqual(self.row()['quote_date'],today());self.assertEqual(self.row()['quantity'],123.45)

    def test_nav_updated_even_if_another_account_lacks_valuation_fx(self):
        with self.store.db() as db:
            db.execute("INSERT INTO fx VALUES('USD',7,?,'合成','')",(today(),))
            usd=self.store.account(db,'美元账户','USD')
        self.store.save_position(dict(account_id=usd,name='合成余额',currency='USD',asset_class='cash',price=100))
        self.store.capture()
        with self.store.db() as db:
            original=tuple(db.execute("SELECT * FROM snapshots").fetchone())
            entries=db.execute("SELECT * FROM ledger ORDER BY id").fetchall()
            db.execute("DELETE FROM fx WHERE currency='USD'")
        at=datetime(2026,11,7,8,35,tzinfo=TZ)
        with patch.object(self.store.integrations,'quote',return_value=(1.62,today(),'CNY','合成净值')) as quote:
            self.assertTrue(fund_updates.due(self.store,at))
            self.assertFalse(fund_updates.due(support.ScheduledStore(self.store.path,seed=False),at))
            quote.assert_called_once()
        row=self.row()
        self.assertEqual((row['quantity'],row['price'],row['quote_source'],row['quote_date']),
                         (123.45,1.62,'合成净值',today()))
        self.assertIsNone(self.store.overview()['total'])
        with self.store.db() as db:
            settings=self.store.get_settings(db)
            self.assertEqual(tuple(db.execute("SELECT * FROM snapshots").fetchone()),original)
            self.assertEqual(db.execute("SELECT * FROM ledger ORDER BY id").fetchall(),entries)
            db.execute("INSERT INTO fx VALUES('USD',7,?,'合成','')",(today(),))
        self.assertEqual(settings['fund_nav_last_check']['results'][0]['outcome'],'updated')
        status=settings['fund_nav_status']
        self.assertEqual((status['outcome'],status['data_dates']),('updated',[today()]))
        self.assertEqual(status['last_success_at'],status['finished_at'])
        self.assertEqual(status['snapshot_status'],'pending')
        self.assertIn('汇率',status['warning'])
        with patch.object(self.store.integrations,'quote',return_value=(1.63,today(),'CNY','合成净值')):
            self.assertTrue(fund_updates.due(self.store,at.replace(hour=22)))
        self.assertAlmostEqual(self.store.snapshots()[0]['total'],700+123.45*1.63)
        with self.store.db() as db:
            self.assertEqual(self.store.get_settings(db)['fund_nav_status']['snapshot_status'],'ok')

    def test_nav_failure_records_attempt_and_waits_for_next_window(self):
        at=datetime(2026,11,7,22,30,tzinfo=TZ)
        with patch('fund_updates.refresh',side_effect=OSError('synthetic offline')) as refresh:
            self.assertTrue(fund_updates.due(self.store,at))
            again=support.ScheduledStore(self.store.path,seed=False)
            self.assertFalse(fund_updates.due(again,at.replace(minute=31)))
            refresh.assert_called_once()
        with self.store.db() as db:state=self.store.get_settings(db)['fund_nav_status']
        self.assertEqual(state['outcome'],'failed');self.assertIsNone(state['last_success_at'])

    def test_amount_to_shares_requires_real_shares_and_clears_amount_flag(self):
        pid = self.store.save_position({**self.fund, 'provider': 'manual', 'quantity': 1,
            'price': 300, 'amount_only': True, 'is_snapshot': True})
        with self.store.db() as db:
            self.assertIn(pid, self.store.get_settings(db)['amount_only_positions'])
        self.store.save_position({**self.fund, 'quantity': 234.56, 'price': 1.25,
            'amount_only': False, 'is_snapshot': False}, pid)
        with self.store.db() as db:
            self.assertNotIn(pid, self.store.get_settings(db)['amount_only_positions'])
        self.assertEqual(self.row(pid)['quantity'], 234.56)
        with self.assertRaises(ValueError):
            self.store.save_position({**self.fund, 'amount_only': True})

    def test_resolved_save_uses_server_quote_and_requires_currency_confirmation(self):
        resolved = {'name': '合成QDII人民币A', 'symbol': '110011', 'quote_symbol': '110011',
            'currency': 'CNY', 'provider': 'fund_nav', 'price': 1.25, 'quote_date': today(),
            'quote_source': '已公布正式净值'}
        preview = {'position': resolved, 'needs_confirmation': True}
        data = {**self.fund, 'instrument_kind': 'fund', 'instrument_code': '110011',
            'price': 999, 'quote_date': '2099-01-01'}
        with patch('instrument_resolver.resolve', return_value=preview):
            with self.assertRaises(ValueError):
                identified_position_input(self.store, data)
            checked = identified_position_input(self.store, {**data, 'instrument_confirmed': True})
        self.assertEqual((checked['price'], checked['quote_date'], checked['quantity']), (1.25, today(), 123.45))
        pid = self.store.save_position(checked)
        self.assertEqual(self.row(pid)['quote_source'], '已公布正式净值')


if __name__ == '__main__':
    unittest.main()
