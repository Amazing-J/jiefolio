from datetime import datetime, timezone
import unittest
import refresh_policy as policy


class RefreshPolicyTests(unittest.TestCase):
    def test_quotes_use_beijing_time_and_only_the_latest_elapsed_window(self):
        for hour, minute, due, upcoming in (
                (8, 0, None, '09:05'), (9, 4, None, '09:05'),
                (9, 5, 'morning', '16:30'), (16, 29, 'morning', '16:30'),
                (16, 30, 'asia', '09:05'), (18, 0, 'asia', '09:05')):
            at = datetime(2026, 12, 30, hour, minute, tzinfo=policy.TZ).astimezone(timezone.utc)
            self.assertEqual(policy.slot(at, 'quotes'), due)
            day = '31' if due == 'asia' else '30'
            self.assertEqual(policy.next_run(at, 'quotes'), f'2026-12-{day}T{upcoming}:00+08:00')

    def test_sources_precede_derived_research_in_both_daily_windows(self):
        for day in ('2026-06-09','2026-11-09'):
            def at(hour, minute):return datetime.fromisoformat(day+f'T{hour:02d}:{minute:02d}:00+08:00')
            self.assertEqual(policy.slot(at(7,30),'public'),'morning')
            self.assertIsNone(policy.slot(at(7,30),'research'))
            self.assertEqual(policy.slot(at(8,30),'research'),'morning')
            self.assertEqual(policy.slot(at(17,30),'public'),'asia')
            self.assertEqual(policy.slot(at(18,30),'research'),'asia')
            self.assertEqual(policy.slot(at(22,30),'research'),'asia')
            self.assertEqual(policy.slot(at(22,30),'nav'),'evening')

    def test_date_key_timezone_and_next_run_survive_midnight(self):
        at=datetime(2026,11,9,23,tzinfo=policy.TZ)
        self.assertEqual(policy.attempt(at,'research'),'2026-11-09/asia')
        self.assertEqual(policy.next_run(at,'research'),'2026-11-10T08:30:00+08:00')
        self.assertEqual(policy.attempt(at.astimezone(timezone.utc),'research'),'2026-11-09/asia')
        self.assertEqual(policy.next_run(at.replace(hour=8,minute=15),'fund_screen'),'2026-11-09T09:00:00+08:00')

    def test_windows_do_not_invent_a_trading_calendar(self):
        sunday=datetime(2026,11,8,18,30,tzinfo=policy.TZ)
        self.assertEqual(policy.attempt(sunday,'research'),'2026-11-08/asia')
        with self.assertRaises(ValueError):policy.slot(datetime(2026,11,9,8))
        with self.assertRaises(ValueError):policy.slot(sunday,'unknown')


if __name__=='__main__':unittest.main()
