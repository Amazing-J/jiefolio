from tests import support
"""Fresh ledgers can receive public boards without opening a web page."""
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from app import Store
import refresh_policy
import fund_discovery
import dividend_discovery


class BackgroundBoardsTests(unittest.TestCase):
    def test_real_fund_start_uses_same_daily_claim_after_late_restart_even_when_sources_fail(self):
        # Keep the actual due -> start_refresh -> Thread path. Only the source
        # worker is replaced by a local completion, so its claim writes cannot
        # be hidden by mocking start_refresh itself.
        for source_error in ('', 'synthetic source failure'):
            with self.subTest(source_error=source_error),tempfile.TemporaryDirectory() as directory:
                path=Path(directory)/'synthetic.sqlite3';store=support.ScheduledStore(path,seed=False)
                at=datetime(2026,11,9,9,30,tzinfo=refresh_policy.TZ)
                class Clock(datetime):
                    current=at
                    @classmethod
                    def now(cls,tz=None):
                        return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)
                workers=[];thread=threading.Thread
                def make_worker(*args,**kwargs):
                    worker=thread(*args,**kwargs);workers.append(worker);return worker
                def local_completion(current,category=None,code=None,fetcher=None):
                    try:
                        fund_discovery._state(current,enabled=True,updated_at=Clock.current.isoformat(),error=source_error)
                    finally:
                        current.fund_discovery_running=False
                        current.fund_discovery_lock.release()
                with patch.object(fund_discovery,'datetime',Clock),\
                     patch.object(fund_discovery,'_run',side_effect=local_completion) as run,\
                     patch.object(fund_discovery.threading,'Thread',side_effect=make_worker),\
                     patch('bond_fund_data.fetch_text',side_effect=AssertionError('no real source')) as source:
                    try:
                        self.assertFalse(fund_discovery.due(store,at.replace(hour=8,minute=59)))
                        self.assertTrue(fund_discovery.due(store,at))
                        workers[-1].join(2);self.assertFalse(workers[-1].is_alive())
                        self.assertEqual(fund_discovery._read_state(store)['attempt'],'2026-11-09/daily')
                        self.assertFalse(fund_discovery.due(store,at+timedelta(minutes=1)))
                        restarted=support.ScheduledStore(path,seed=False)
                        for minute in (2,3,30):
                            self.assertFalse(fund_discovery.due(restarted,at+timedelta(minutes=minute)))
                        self.assertFalse(fund_discovery.due(restarted,at.replace(hour=22,minute=30)))
                        run.assert_called_once()
                        Clock.current=at+timedelta(days=1)
                        self.assertTrue(fund_discovery.due(restarted,Clock.current))
                        workers[-1].join(2);self.assertFalse(workers[-1].is_alive())
                        self.assertEqual(run.call_count,2)
                        self.assertEqual(fund_discovery._read_state(store)['attempt'],'2026-11-10/daily')
                        source.assert_not_called()
                    finally:
                        for worker in workers:worker.join(2)
                with store.db() as db:
                    for table in ('accounts','positions','ledger','watchlist'):
                        self.assertEqual(db.execute('SELECT count(*) FROM '+table).fetchone()[0],0)

    def test_first_schedule_claims_boards_and_does_not_subscribe_or_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'synthetic.sqlite3';store=support.ScheduledStore(path,seed=False)
            at=datetime(2026,11,9,9,tzinfo=refresh_policy.TZ)
            for module in (fund_discovery,dividend_discovery):
                with self.subTest(module=module.__name__),patch.object(module,'start_refresh') as start:
                    self.assertTrue(module.due(store,at));self.assertFalse(module.due(store,at))
                    self.assertFalse(module.due(support.ScheduledStore(path,seed=False),at+timedelta(minutes=1)))
                    start.assert_called_once_with(store)
            with store.db() as db:
                for table in ('accounts','positions','ledger','watchlist'):
                    self.assertEqual(db.execute('SELECT count(*) FROM '+table).fetchone()[0],0)

    def test_fund_screen_is_daily_while_stock_boards_have_two_close_windows(self):
        with tempfile.TemporaryDirectory() as directory:
            store=support.ScheduledStore(Path(directory)/'synthetic.sqlite3',seed=False)
            morning=datetime(2026,11,9,9,tzinfo=refresh_policy.TZ)
            with patch.object(fund_discovery,'start_refresh') as fund,patch.object(dividend_discovery,'start_refresh') as stock:
                self.assertTrue(fund_discovery.due(store,morning));self.assertTrue(dividend_discovery.due(store,morning))
                evening=morning.replace(hour=18,minute=30)
                self.assertFalse(fund_discovery.due(store,evening));self.assertTrue(dividend_discovery.due(store,evening))
                self.assertFalse(fund_discovery.due(store,evening.replace(hour=22,minute=30)))
                self.assertEqual(fund.call_count,1);self.assertEqual(stock.call_count,2)


if __name__=='__main__':unittest.main()
