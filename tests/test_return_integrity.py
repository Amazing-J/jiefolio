import hashlib
import json
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from app import Store, today
from wealth_reports import load, period, xirr


class ReturnIntegrityTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name) / 'synthetic.sqlite3', seed=False)

    def snapshot(self, day, value, ids=(), *, initial=False):
        details = {'positions': [], 'categories': {}, 'fx': {}, 'cashflows_verified': True}
        if ids is not None:
            details['ledger_ids'] = list(ids)
        values = (day, value, value, json.dumps(details), day + 'T15:00:00+08:00')
        with self.store.db() as db:
            db.execute('INSERT INTO snapshots VALUES(?,?,?,?,?)', values)
            if initial:
                db.execute('INSERT INTO portfolio_baseline VALUES(1,?,?,?,?,?)', values)

    def entry(self, ident, day, kind, amount):
        with self.store.db() as db:
            db.execute('INSERT INTO ledger(id,date,kind,amount,currency,base_flow,created_at) VALUES(?,?,?,?,?,?,?)',
                       (ident, day, kind, amount, 'CNY', amount, day + 'T15:00:00+08:00'))

    def test_backdated_income_blocks_dynamic_return_but_does_not_amend_frozen_archive(self):
        self.snapshot('2025-01-31', 1000, initial=True)
        self.snapshot('2025-02-28', 1100)
        frozen = self.store.tools.archive('2025-02')
        self.entry('late', '2025-02-15', 'income', 500)

        monthly = self.store.tools.monthly_report('2025-02')
        review = period(load(self.store), '2025-02-01', '2025-02-28')
        for result in (monthly, review):
            self.assertIsNone(result['period_return'])
            self.assertFalse(result['verified'])
            self.assertEqual(result['external_net'], 0)
            self.assertIn('所选期间有流水未计入期末估值，请核对补录记录', result['rate_reasons'])
        self.assertEqual(monthly['estimated_profit'], 100)
        historical = self.store.tools.monthly_report('2025-02', archive_id=frozen)
        self.assertAlmostEqual(historical['period_return'], 0.1)
        self.assertTrue(historical['verified'])

    def test_missing_linked_entry_or_legacy_opening_prevents_certified_returns(self):
        self.snapshot('2025-01-31', 1000, ids=None, initial=True)
        self.snapshot('2025-02-28', 1300, ids=['missing'])
        result = self.store.tools.monthly_report('2025-02')
        self.assertIsNone(result['period_return'])
        self.assertIn('期末快照关联的部分流水已缺失，请核对历史记录', result['rate_reasons'])
        self.assertIn('历史快照缺少完整流水关联，无法核实区间回报', result['rate_reasons'])

    def test_linked_cash_flow_returns_agree_between_monthly_and_review(self):
        self.snapshot('2025-01-31', 1000, initial=True)
        self.entry('income', '2025-02-14', 'income', 500)
        self.snapshot('2025-02-28', 1600, ids=['income'])
        monthly = self.store.tools.monthly_report('2025-02')
        review = period(load(self.store), '2025-02-01', '2025-02-28')
        self.assertAlmostEqual(monthly['period_return'], 0.08)
        self.assertAlmostEqual(review['period_return'], monthly['period_return'])
        self.assertEqual(monthly['estimated_profit'], 100)

    def test_monthly_and_overview_both_gate_adjusted_principal(self):
        current = date.fromisoformat(today())
        prior_month_end = current.replace(day=1) - timedelta(days=1)
        self.snapshot(prior_month_end.isoformat(), 1000, initial=True)
        self.entry('adjusted', current.isoformat(), 'adjustment', 500)
        with self.store.db() as db:
            self.store.put_setting(db, 'cashflows_verified', True)
            account = self.store.account(db, '合成账户', 'CNY')
            db.execute('INSERT INTO fx(currency,rate,as_of,source) VALUES(?,?,?,?)',
                       ('CNY', 1, current.isoformat(), '合成资料'))
            self.store.insert_position(db, dict(account_id=account, name='合成现金', currency='CNY',
                                                quantity=1, price=1600, provider='manual', region='OTHER',
                                                asset_class='cash', strategy='other'))
        monthly = self.store.tools.monthly_report(current.strftime('%Y-%m'))
        overview = self.store.overview()['performance']
        for result in (monthly, overview):
            self.assertIsNone(result['period_return'])
            self.assertFalse(result['verified'])
            self.assertEqual(result['estimated_profit'], 100)
            self.assertEqual(result['adjustments'], 500)
            self.assertTrue(any('未归因' in reason for reason in result['rate_reasons']))

    def test_missing_month_open_uses_first_observation_inside_month(self):
        self.snapshot('2025-01-29', 1000, initial=True)
        self.snapshot('2025-02-03', 1200)
        self.snapshot('2025-02-28', 1300)
        result = self.store.tools.monthly_report('2025-02')
        self.assertEqual(result['baseline_date'], '2025-02-03')
        self.assertTrue(result['incomplete'])
        self.assertAlmostEqual(result['period_return'], 100/1200)

    def test_automatic_capture_keeps_legacy_archive_when_financial_data_matches(self):
        self.snapshot('2025-01-31', 1000, initial=True)
        self.snapshot('2025-02-28', 1100)
        frozen = self.store.tools.archive('2025-02', automatic=True)
        with self.store.db() as db:
            payload = json.loads(db.execute('SELECT payload FROM monthly_archives WHERE id=?', (frozen,)).fetchone()[0])
            payload.pop('rate_reasons')
            stable = {key: value for key, value in payload.items() if key not in ('generated_at', 'version')}
            fingerprint = hashlib.sha256(json.dumps(stable, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            db.execute('UPDATE monthly_archives SET payload=?,fingerprint=? WHERE id=?', (json.dumps(payload), fingerprint, frozen))

        self.assertEqual(self.store.tools.archive('2025-02', automatic=True), frozen)
        self.assertNotIn('rate_reasons', self.store.tools.monthly_report('2025-02', archive_id=frozen))

    def test_review_does_not_report_farther_root_when_two_close_roots_exist(self):
        self.snapshot('2021-01-01', 25000, initial=True)
        self.entry('withdrawal', '2022-01-01', 'expense', -85750)
        self.entry('deposit', '2023-01-01', 'income', 96805)
        self.snapshot('2024-01-01', 36057, ids=['withdrawal', 'deposit'])

        # The 1%, 2%, and 40% solutions all zero the same NPV.
        for rate in (0.01, 0.02, 0.40):
            amounts = (-25000, 85750, -96805, 36057)
            self.assertAlmostEqual(sum(amount / (1 + rate)**year for year, amount in enumerate(amounts)), 0)
        report = period(load(self.store), '2021-01-02', '2024-01-01')
        self.assertIsNotNone(report['period_return'])
        self.assertIsNone(report['xirr'])
        self.assertIn('无法确认XIRR唯一解', report['xirr_reason'])

    def test_xirr_uses_net_cash_flow_per_day_to_determine_sign_pattern(self):
        self.assertAlmostEqual(xirr([
            ('2024-01-01', -100), ('2024-07-01', 20), ('2024-07-01', -20), ('2024-12-31', 110),
        ]), 0.10)
