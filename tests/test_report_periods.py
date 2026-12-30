"""Actual Eastmoney period-label shapes and unchanged legacy evidence proofs."""
import copy
from datetime import date
import json
import unittest
from urllib.parse import parse_qs, urlsplit

import a_share_research as source
import earnings_changes


AT = date(2026, 11, 13)
# Public-source values condensed from root's 2026-11-13 em_income/em_cash
# originals. Keeping source labels, cumulative periods, and exact monetary
# observations matters; no annualization or Q3-minus-Q2 reconstruction occurs.
OBSERVATIONS = (
    (2026, '09-30', '三季报', '10-31', 63056214868.25, 26744007577.4, 40343091061.95, 6028110661.49),
    (2026, '06-30', '中报', '08-31', 37929268927.18, 15033525962.4, 24128313774.37, 4434616153.91),
    (2026, '03-31', '一季报', '04-30', 18111540767.5, 6883297422.33, 11710663090.9, 3220190872.73),
    (2025, '09-30', '三季报', '10-31', 65741285681.72, 28555477836.95, 42895214451.84, 8510542118.34),
    (2025, '06-30', '中报', '08-30', 36697614066.72, 13282623660.27, 23991186511.61, 6309816735.71),
    (2025, '03-31', '一季报', '04-30', 17015283778.59, 5290454546.73, 11847251953.1, 4599560977.39),
)


def remote_rows():
    income, cash = [], []
    for year, end, label, notice, revenue, profit, operating, capex in OBSERVATIONS:
        base = dict(SECUCODE='600900.SH', SECURITY_CODE='600900', SECURITY_TYPE_CODE='058001001',
            CURRENCY='CNY', ORG_TYPE='通用', REPORT_DATE=f'{year}-{end} 00:00:00',
            REPORT_TYPE=label, REPORT_DATE_NAME=f'{year}{label}', NOTICE_DATE=f'{year}-{notice} 00:00:00')
        income.append(dict(base, TOTAL_OPERATE_INCOME=revenue, NETPROFIT=profit))
        # The real Q1/Q3 cash-flow rows omit NETPROFIT; it must keep the
        # income statement's original source instead of manufacturing a value.
        cash.append(dict(base, NETCASH_OPERATE=operating, CONSTRUCT_LONG_ASSET=capex,
                         NETPROFIT=profit if label == '中报' else None))
    return income, cash


class ReportPeriodTests(unittest.TestCase):
    def adapt(self, income=None, cash=None):
        originals = remote_rows()
        income = copy.deepcopy(originals[0] if income is None else income)
        cash = copy.deepcopy(originals[1] if cash is None else cash)
        profile = dict(SECUCODE='600900.SH', SECURITY_CODE='600900', SECURITY_TYPE_CODE='058001001',
            CURRENCY='CNY', ORG_TYPE='通用', SECURITY_TYPE='A股', SECURITY_NAME_ABBR='Synthetic Utility',
            ORG_NAME='Synthetic Utility Company', BOARD_NAME_1LEVEL='Utilities', BOARD_NAME_2LEVEL='Power')
        def fetch(url):
            name = parse_qs(urlsplit(url).query)['reportName'][0]
            rows = ([profile] if name == 'RPT_F10_ORG_BASICINFO' else income
                if name == 'RPT_F10_FINANCE_GINCOME' else cash
                if name == 'RPT_F10_FINANCE_GCASHFLOW' else None)
            self.assertIsNotNone(rows, 'unexpected remote endpoint')
            return {'success': True, 'result': {'data': copy.deepcopy(rows)}}
        value = source.fetch_research('600900.SS', 'CNY', fetcher=fetch, as_of=AT,
            modules=('company', 'financials'))
        json.dumps(value, allow_nan=False)
        return value

    def changes(self, value):
        return earnings_changes.build(value, as_of=AT)

    def test_actual_six_interim_periods_preserve_cumulative_scope_and_original_inputs(self):
        result = self.adapt()
        reports = result['financials']['reports']
        self.assertEqual(len(reports), 6)
        self.assertEqual(reports[0]['period_end'], '2026-09-30')
        for report in reports:
            year = report['period_end'][:4]
            self.assertEqual(report['period_start'], year+'-01-01')
            self.assertEqual(report['period_basis'], 'provider_calendar_year_report_label')
            self.assertIn(report['period_type'], ('year_to_date', 'half_year'))
            self.assertNotIn(report['period_type'], ('quarter', 'quarterly', 'annual'))
            for field, evidence in report['field_evidence'].items():
                self.assertEqual(evidence['period_start'], report['period_start'])
                self.assertEqual(evidence['period_end'], report['period_end'])
                self.assertEqual(evidence['period_type'], report['period_type'])
                self.assertEqual(evidence['currency'], 'CNY')
                self.assertEqual(evidence['unit'], 'currency_units')
                self.assertEqual(evidence['value'], report[field])
        latest = reports[0]
        self.assertEqual(latest['revenue'], OBSERVATIONS[0][4])
        self.assertEqual(latest['operating_cash_flow'], OBSERVATIONS[0][6])
        self.assertEqual(latest['capital_expenditure'], OBSERVATIONS[0][7])
        self.assertEqual(latest['period_type'], 'year_to_date')
        self.assertIn('1—9月累计', latest['period_note'])

    def test_each_of_three_same_phase_pairs_produces_yoy_never_adjacent_period_growth(self):
        income, cash = remote_rows()
        for month in ('03', '06', '09'):
            rows_i = [r for r in income if r['REPORT_DATE'][5:7] == month]
            rows_c = [r for r in cash if r['REPORT_DATE'][5:7] == month]
            with self.subTest(month=month):
                comparisons = self.changes(self.adapt(rows_i, rows_c))['comparisons']
                metrics = {r['metric']: r for r in comparisons}
                self.assertEqual(set(metrics), {'revenue', 'net_income', 'operating_cash_flow', 'net_margin'})
                for metric in ('revenue', 'net_income', 'operating_cash_flow'):
                    comparison = metrics[metric]
                    self.assertEqual(comparison['kind'], 'yoy')
                    self.assertEqual(comparison['current']['period_start'], '2026-01-01')
                    self.assertEqual(comparison['prior']['period_start'], '2025-01-01')
                    self.assertEqual(comparison['current']['period_end'][5:7], month)
                    self.assertEqual(comparison['prior']['period_end'][5:7], month)
                    current, prior = comparison['inputs']['current'], comparison['inputs']['prior']
                    self.assertAlmostEqual(comparison['growth_pct'], (current-prior)/prior*100)
                    self.assertEqual(comparison['current']['currency'], 'CNY')
                self.assertIsNotNone(metrics['net_margin']['change_pp'])
                self.assertIsNone(metrics['net_margin']['growth_pct'])

    def test_q3_label_without_matching_type_date_and_year_has_no_usable_interim(self):
        income, _ = remote_rows()
        original = income[0]
        for edits in ({'REPORT_DATE_NAME': None}, {'REPORT_DATE_NAME': '2025三季报'},
                      {'REPORT_DATE_NAME': '2026中报'}, {'REPORT_TYPE': '中报'},
                      {'REPORT_DATE': '2026-06-30 00:00:00'}, {'REPORT_TYPE': 'quarterly'}):
            row = {**original, **edits}
            with self.subTest(edits=edits):
                self.assertIsNone(source._report_period(row, AT))
                reports = {}
                source._statement([row], AT, 'https://example.invalid/income', reports, 'income')
                self.assertEqual(reports, {})

    def test_future_missing_or_preperiod_publication_cannot_be_used(self):
        row = remote_rows()[0][0]
        for stamp in (None, '2026-11-14 00:00:00', '2026-09-01 00:00:00', 'not-a-date'):
            with self.subTest(stamp=stamp):
                self.assertIsNone(source._report_period({**row, 'NOTICE_DATE': stamp}, AT))

    def test_interim_currency_missing_or_different_cannot_be_assumed_from_listing(self):
        original = remote_rows()[0][0]
        for currency in (None, 'USD', 'HKD'):
            with self.subTest(currency=currency), self.assertRaises(ValueError):
                source._report_period({**original, 'CURRENCY': currency}, AT)

    def test_cumulative_q3_is_not_reconstructed_by_subtracting_semiannual_amounts(self):
        result = self.adapt()
        latest = result['financials']['latest']
        self.assertEqual(latest['revenue'], 63056214868.25)
        self.assertNotEqual(latest['revenue'], 63056214868.25-37929268927.18)
        self.assertEqual(latest['period_start'], '2026-01-01')
        self.assertEqual(latest['published_at'], '2026-10-31')
        comparisons = self.changes(result)['comparisons']
        q3 = [r for r in comparisons if r['current']['period_end'] == '2026-09-30']
        self.assertTrue(q3)
        self.assertTrue(all(r['prior']['period_end'] == '2025-09-30' for r in q3))

    def test_bad_cash_period_labels_do_not_borrow_income_duration_proof(self):
        income, cash = remote_rows()
        for row in cash: row['REPORT_DATE_NAME'] = None
        result = self.adapt(income, cash)
        self.assertTrue(result['financials']['reports'])
        self.assertTrue(all('operating_cash_flow' not in r for r in result['financials']['reports']))
        self.assertTrue(all('operating_cash_flow' not in r['field_evidence'] for r in result['financials']['reports']))
        self.assertFalse(any(r['metric'] == 'operating_cash_flow' for r in self.changes(result)['comparisons']))

    def test_legacy_annual_without_concordant_year_label_keeps_start_unknown(self):
        base = dict(CURRENCY='CNY', REPORT_TYPE='年报', REPORT_DATE='2025-12-31 00:00:00',
            NOTICE_DATE='2026-04-30 00:00:00', TOTAL_OPERATE_INCOME=100, NETPROFIT=20)
        for label in (None, '2024年报', '2025年年报'):
            with self.subTest(label=label):
                remote = {**base, 'REPORT_DATE_NAME': label}
                period = source._report_period(remote, AT)
                self.assertEqual(period['period_type'], 'annual')
                self.assertNotIn('period_start', period)
                reports = {}
                source._statement([remote], AT, 'https://example.invalid/annual', reports, 'income')
                self.assertNotIn('period_start', reports['2025-12-31'])
                self.assertNotIn('period_start', reports['2025-12-31']['field_evidence']['revenue'])

    def test_current_explicit_annual_label_can_supply_documented_calendar_basis(self):
        remote = dict(CURRENCY='CNY', REPORT_TYPE='年报', REPORT_DATE='2025-12-31 00:00:00',
            REPORT_DATE_NAME='2025年报', NOTICE_DATE='2026-04-30 00:00:00')
        period = source._report_period(remote, AT)
        self.assertEqual(period['period_type'], 'annual')
        self.assertEqual(period['period_start'], '2025-01-01')
        self.assertEqual(period['period_basis'], 'provider_calendar_year_report_label')
        self.assertIn('原始披露仍待核验', period['period_note'])

    def test_old_annual_cache_is_not_recertified_by_new_earnings_comparison(self):
        reports = []
        for year, revenue in ((2025, 100), (2024, 80)):
            reports.append(dict(period_type='annual', period_end=f'{year}-12-31', currency='CNY',
                unit='currency_units', source='Legacy public adapter', source_url='https://example.invalid/old',
                scope='provider_reported', net_income_definition='provider_NETPROFIT', revenue=revenue,
                net_income=10, operating_cash_flow=15, published_at=f'{year+1}-04-30'))
        value = dict(symbol='600900.SS', currency='CNY', security_type='EQUITY',
            company={'name': 'Synthetic Utility', 'industry': 'Utilities'}, financials={'reports': reports})
        before = copy.deepcopy(value)
        result = self.changes(value)
        self.assertFalse(result['comparisons'])
        self.assertEqual(value, before)
        self.assertTrue(any('起止日' in gap for gap in result['gaps']))
        self.assertTrue(all('period_start' not in row for row in reports))


if __name__ == '__main__': unittest.main()
