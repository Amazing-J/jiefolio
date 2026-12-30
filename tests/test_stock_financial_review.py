"""Financial arithmetic must abstain on ambiguous evidence, never fill gaps.

All reports are synthetic. No ledger, provider credentials or remote code is used.
"""
import copy
from datetime import date, datetime
import json
import math
import unittest

from stock_financial_review import build


NOW = date(2026, 11, 9)
COMPANY = {'name': '合成制造企业', 'sector': 'Industrials', 'industry': 'Industrial Machinery'}


def report(**changes):
    row = dict(period_type='annual', period_start='2025-01-01', period_end='2025-12-31',
               published_at='2026-03-20', currency='CNY', unit='currency_units',
               source='合成年度报告', source_url='https://example.invalid/filings/2025',
               revenue=1000, net_income=100, operating_cash_flow=150,
               capital_expenditure=-40, capital_expenditure_convention='cash_flow_signed')
    row.update(changes)
    return row


def financials(*rows, **changes):
    result = {'currency': 'CNY', 'reports': list(rows) if rows else [report()]}
    result.update(changes)
    return result


class FinancialReviewTests(unittest.TestCase):
    def review(self, data=None, *, company=None, **kwargs):
        result = build(data if data is not None else financials(),
                       COMPANY if company is None else company, as_of=NOW, **kwargs)
        # Every return path must remain JSON-safe, including numerical extremes.
        json.dumps(result, allow_nan=False)
        return result

    def checks(self, result):
        return {row['key']: row for row in result['checks']}

    def assertAbstains(self, result, status=None):
        self.assertTrue(all(row['value'] is None for row in result['checks']))
        self.assertFalse(any(row['status'] == 'calculated' for row in result['checks']))
        if status is not None:
            self.assertEqual(result['status'], status)

    def test_same_original_report_arithmetic_formula_and_sources(self):
        result = self.review()
        self.assertEqual(result['status'], 'calculated')
        self.assertEqual(result['period_end'], '2025-12-31')
        self.assertEqual(result['period_start'], '2025-01-01')
        self.assertEqual(result['published_at'], '2026-03-20')
        self.assertEqual(result['currency'], 'CNY')
        self.assertEqual(result['unit'], 'currency_units')
        self.assertEqual(result['source'], '合成年度报告')
        self.assertEqual(result['source_url'], 'https://example.invalid/filings/2025')
        checks = self.checks(result)
        self.assertAlmostEqual(checks['net_margin']['value'], .1)
        self.assertAlmostEqual(checks['cash_conversion']['value'], 1.5)
        self.assertEqual(checks['cash_after_capex']['value'], 110)
        self.assertEqual(checks['cash_after_capex']['inputs'],
                         {'operating_cash_flow': 150., 'capital_expenditure': -40.})
        self.assertIn('不是完整FCFF', ' '.join(result['notes']))
        self.assertTrue(all(check['formula'] for check in checks.values()))

    def test_quote_currency_does_not_convert_statement_or_create_per_share(self):
        data = financials(report(currency='CNY'), currency='CNY', quote_currency='USD',
                          quote_price=100, shares_outstanding=2)
        result = self.review(data)
        self.assertEqual(result['currency'], 'CNY')
        self.assertEqual(self.checks(result)['cash_after_capex']['value'], 110)
        for key in ('target_price', 'fair_value', 'per_share', 'dividend_coverage', 'fcff'):
            self.assertNotIn(key, result)

    def test_zero_is_valid_and_zero_profit_is_not_cash_conversion_denominator(self):
        result = self.review(financials(report(net_income=0, operating_cash_flow=0,
                                             capital_expenditure=0)))
        checks = self.checks(result)
        self.assertEqual(checks['net_margin']['value'], 0)
        self.assertEqual(checks['net_margin']['status'], 'calculated')
        self.assertIsNone(checks['cash_conversion']['value'])
        self.assertEqual(checks['cash_conversion']['status'], 'not_applicable')
        self.assertEqual(checks['cash_after_capex']['value'], 0)
        self.assertEqual(checks['cash_after_capex']['status'], 'calculated')

    def test_negative_profit_keeps_negative_margin_and_abstains_cash_ratio(self):
        checks = self.checks(self.review(financials(report(net_income=-100))))
        self.assertEqual(checks['net_margin']['value'], -.1)
        self.assertIsNone(checks['cash_conversion']['value'])
        self.assertIn('亏损', checks['cash_conversion']['reason'])

    def test_nonpositive_revenue_is_not_margin_denominator(self):
        for value in (0, -100):
            with self.subTest(value=value):
                checks = self.checks(self.review(financials(report(revenue=value))))
                self.assertIsNone(checks['net_margin']['value'])
                self.assertEqual(checks['net_margin']['status'], 'not_applicable')

    def test_units_required_and_scaled_or_invalid_units_are_not_assumed(self):
        for value in (None, '', 'CNY', 'millions', '万元', [], {}, True, math.nan):
            with self.subTest(value=value):
                self.assertAbstains(self.review(financials(report(unit=value))), 'missing')

    def test_source_and_https_reference_required(self):
        for changes in ({'source': None}, {'source': ''}, {'source': '   '},
                        {'source': []}, {'source': {'name': 'unverified'}},
                        {'source': True}, {'source_url': None},
                        {'source_url': 'http://example.invalid/report'},
                        {'source_url': 'javascript:alert(1)'},
                        {'source_url': 'https' + chr(58) + '//user:pass' + chr(64) + 'example.invalid'},
                        {'source_url': 'https://example.invalid/white space'},
                        {'source_url': ['https://example.invalid/report']}):
            with self.subTest(changes=changes):
                self.assertAbstains(self.review(financials(report(**changes))), 'missing')

    def test_parent_source_can_identify_one_original_record(self):
        data = financials(report(source=None, source_url=None), source='合成来源',
                          source_url='https://example.invalid/report')
        result = self.review(data)
        self.assertEqual(result['status'], 'calculated')
        self.assertEqual(result['source'], '合成来源')

    def test_capex_convention_must_be_explicit_and_consistent(self):
        cases = ((None, -40), ('unknown', -40), ('cash_flow_signed', 40),
                 ('outflow_positive', -40), ({'value': 'cash_flow_signed'}, -40))
        for convention, capex in cases:
            with self.subTest(convention=convention, capex=capex):
                result = self.review(financials(report(capital_expenditure=capex,
                                       capital_expenditure_convention=convention)))
                checks = self.checks(result)
                self.assertIsNone(checks['cash_after_capex']['value'])
                self.assertIn('符号', checks['cash_after_capex']['reason'])
                self.assertEqual(checks['cash_conversion']['value'], 1.5)
        positive = self.review(financials(report(capital_expenditure=40,
                                     capital_expenditure_convention='outflow_positive')))
        self.assertEqual(self.checks(positive)['cash_after_capex']['value'], 110)

    def test_missing_inputs_are_neither_zero_nor_estimated(self):
        for field in ('revenue', 'net_income', 'operating_cash_flow', 'capital_expenditure'):
            data = report();data.pop(field)
            result = self.review(financials(data))
            for check in result['checks']:
                if field in check['inputs']:
                    self.assertIsNone(check['value'])
                    self.assertEqual(check['status'], 'missing')
                    self.assertIsNone(check['inputs'][field])

    def test_no_sample_never_reports_success(self):
        for data in ({}, {'reports': []}, {'reports': None}, {'reports': 'not rows'},
                     {'reports': 1}, {'reports': {'annual': report()}}, None, [], 1):
            with self.subTest(data=data):
                result = build(data, COMPANY, as_of=NOW)
                json.dumps(result, allow_nan=False)
                self.assertAbstains(result, 'missing')

    def test_future_quarterly_and_malformed_periods_do_not_become_annual_data(self):
        for changes in ({'period_end': '2026-12-31'}, {'period_type': 'quarterly'},
                        {'period_end': '20251231'}, {'period_end': '2025-W52-3'},
                        {'period_end': '2025-02-30'}, {'period_end': True},
                        {'period_end': ['2025-12-31']}):
            with self.subTest(changes=changes):
                self.assertAbstains(self.review(financials(report(**changes))), 'missing')

    def test_stale_report_period_not_refreshed_by_fetch_time(self):
        result = self.review(financials(report(period_start='2022-01-01',
                           period_end='2022-12-31', published_at='2023-03-01'),
                           updated_at=NOW.isoformat(), fetched_at=NOW.isoformat()))
        self.assertAbstains(result, 'stale')
        self.assertEqual(result['period_end'], '2022-12-31')

    def test_stub_year_or_invalid_start_is_not_full_annual_period(self):
        for start in ('2025-02-01', '2025-10-01', '2024-01-01', '2026-01-01',
                      '20250101', ['2025-01-01'], True):
            with self.subTest(start=start):
                self.assertAbstains(self.review(financials(report(period_start=start))), 'conflict')

    def test_52_and_53_week_years_are_accepted(self):
        for start in ('2025-01-02', '2024-12-26'):
            with self.subTest(start=start):
                self.assertEqual(self.review(financials(report(period_start=start)))['status'], 'calculated')

    def test_unknown_start_and_disclosure_date_are_explicit_and_not_pit_evidence(self):
        result = self.review(financials(report(period_start=None, published_at=None)))
        self.assertEqual(result['status'], 'calculated')
        notes = ' '.join(result['notes'])
        self.assertIn('完整起止日尚未取得', notes)
        self.assertIn('不能将报告期末当作当时已知日期用于历史回测', notes)
        self.assertIsNone(result['published_at'])

    def test_invalid_future_or_preperiod_disclosure_blocks_calculation(self):
        for published in ('2026-12-31', '2025-12-01', '20260320', 'invalid', True, ['2026-03-20']):
            with self.subTest(published=published):
                self.assertAbstains(self.review(financials(report(published_at=published))), 'conflict')

    def test_duplicate_identical_records_are_counted_once_and_conflicts_abstain(self):
        self.assertEqual(self.review(financials(report(), report()))['status'], 'calculated')
        for field, value in (('net_income', 99), ('revenue', 999), ('unit', 'millions'),
                             ('capital_expenditure_convention', 'outflow_positive'),
                             ('period_start', '2024-12-31'), ('published_at', '2026-03-21')):
            with self.subTest(field=field):
                self.assertAbstains(self.review(financials(report(), report(**{field: value}))), 'conflict')

    def test_latest_same_period_multiple_or_invalid_currencies_abstain(self):
        self.assertAbstains(self.review(financials(report(), report(currency='USD'))), 'conflict')
        for value in (None, '', 'cny', 'RMB ', [], {}, ['CNY'], True, math.nan):
            with self.subTest(value=value):
                self.assertAbstains(self.review(financials(report(currency=value))), 'conflict')

    def test_no_splicing_missing_fields_from_other_reports_periods_or_currencies(self):
        left = report();left.pop('capital_expenditure')
        right = report();right.pop('net_income')
        right.pop('revenue')
        result = self.review(financials(left, right))
        self.assertIsNone(self.checks(result)['cash_after_capex']['value'])
        previous = report(period_start='2024-01-01', period_end='2024-12-31',
                          published_at='2025-03-20', capital_expenditure=-50, currency='USD')
        result = self.review(financials(left, previous))
        self.assertEqual(result['period_end'], '2025-12-31')
        self.assertEqual(result['currency'], 'CNY')
        self.assertIsNone(self.checks(result)['cash_after_capex']['value'])

    def test_invalid_bool_nan_infinite_or_unparseable_amounts_fail_closed(self):
        for field in ('revenue', 'net_income', 'operating_cash_flow', 'capital_expenditure'):
            for value in (True, False, math.nan, math.inf, -math.inf, 'NaN', {}, [], 10**1000):
                with self.subTest(field=field, value_type=type(value).__name__):
                    self.assertAbstains(self.review(financials(report(**{field: value}))), 'conflict')

    def test_arithmetic_overflow_never_produces_nonfinite_json(self):
        cases = (report(revenue=1e-308, net_income=1e308),
                 report(net_income=1e-308, operating_cash_flow=1e308),
                 report(operating_cash_flow=-1e308, capital_expenditure=-1e308))
        for row in cases:
            with self.subTest(row=row):
                result = self.review(financials(row))
                self.assertTrue(any(check['status'] == 'conflict' for check in result['checks']))
                self.assertTrue(all(check['value'] is None or math.isfinite(check['value']) for check in result['checks']))

    def test_financial_and_reit_templates_abstain_cash_checks(self):
        cases = ({'sector': 'Financial Services', 'industry': 'Banks - Diversified'},
                 {'industry': 'Insurance - Life'}, {'industry': 'REIT - Retail'},
                 {'sector': 'Real Estate', 'industry': 'Property', 'is_reit': True},
                 {'industry': '银行'}, {'industry': '证券'}, {'industry': '保险'})
        for company in cases:
            with self.subTest(company=company):
                result = self.review(company=company)
                self.assertEqual(result['applicability'], 'not_applicable')
                checks = self.checks(result)
                self.assertEqual(checks['net_margin']['status'], 'calculated')
                for key in ('cash_conversion', 'cash_after_capex'):
                    self.assertIsNone(checks[key]['value'])
                    self.assertEqual(checks[key]['status'], 'not_applicable')

    def test_missing_or_placeholder_industry_abstains_cash_template(self):
        for company in ({}, {'sector': 'unknown'}, {'industry': 'N/A'},
                        {'sector': '未分类'}, {'sector': []}, {'industry': {}}):
            with self.subTest(company=company):
                result = self.review(company=company)
                self.assertEqual(result['applicability'], 'unverified')
                for check in result['checks'][1:]:
                    self.assertIsNone(check['value'])
                    self.assertEqual(check['status'], 'missing')

    def test_explicit_noncompany_instruments_do_not_run_company_template(self):
        for kind in ('ETF', 'MUTUALFUND', 'INDEX', 'BOND'):
            with self.subTest(kind=kind):
                self.assertAbstains(self.review(security_type=kind), 'not_applicable')
        self.assertEqual(self.review(security_type='EQUITY')['status'], 'calculated')

    def test_finance_subindustries_and_arbitrary_unknown_industry_abstain(self):
        for industry in ('Finance', 'Credit Services', 'Capital Markets',
                         'Asset Management', 'Securities Brokerage'):
            with self.subTest(industry=industry):
                result = self.review(company={'industry': industry})
                self.assertEqual(result['applicability'], 'not_applicable')
                self.assertTrue(all(check['value'] is None for check in result['checks'][1:]))
        for company in ({'industry': 'unverified user label'}, {'sector': 'Other'},
                        {'industry': '其他'}, {'sector': 'not a standardized sector'}):
            with self.subTest(company=company):
                result = self.review(company=company)
                self.assertEqual(result['applicability'], 'unverified')
                self.assertTrue(all(check['value'] is None for check in result['checks'][1:]))

    def evidence_report(self, **changes):
        row = report(**changes)
        row['field_evidence'] = {
            key: dict(value=row[key], unit='currency_units', currency='CNY',
                      period_type='annual', period_end=row['period_end'],
                      source='original '+key, source_url='https://example.invalid/'+key,
                      published_at='2026-03-20' if key == 'net_income' else '2026-03-21')
            for key in ('revenue', 'net_income', 'operating_cash_flow', 'capital_expenditure')
        }
        row['field_evidence']['capital_expenditure']['capital_expenditure_convention'] = 'cash_flow_signed'
        return row

    def test_each_input_keeps_its_original_source_and_date(self):
        row = self.evidence_report()
        before = copy.deepcopy(row)
        result = self.review(financials(row))
        self.assertEqual(result['status'], 'calculated')
        for check in result['checks']:
            for field, evidence in check['evidence'].items():
                self.assertEqual(evidence['value'], check['inputs'][field])
                self.assertEqual(evidence['source'], 'original '+field)
                self.assertEqual(evidence['source_url'], 'https://example.invalid/'+field)
                self.assertEqual(evidence['published_at'], row['field_evidence'][field]['published_at'])
        self.assertEqual(row, before)
        self.assertEqual(result['published_at'], '2026-03-20')

    def test_single_report_fallback_evidence_is_explicit_and_complete(self):
        result = self.review()
        for check in result['checks']:
            self.assertEqual(set(check['evidence']), set(check['inputs']))
            for field, evidence in check['evidence'].items():
                self.assertEqual(evidence['source'], '合成年度报告')
                self.assertEqual(evidence['currency'], 'CNY')
                self.assertEqual(evidence['period_end'], '2025-12-31')
                self.assertEqual(evidence['unit'], 'currency_units')
                self.assertEqual(evidence['value'], check['inputs'][field])

    def test_explicit_evidence_map_missing_field_cannot_inherit_newer_top_source(self):
        row = self.evidence_report();row['field_evidence'].pop('operating_cash_flow')
        checks = self.checks(self.review(financials(row)))
        self.assertEqual(checks['net_margin']['status'], 'calculated')
        for key in ('cash_conversion', 'cash_after_capex'):
            self.assertIsNone(checks[key]['value'])
            self.assertEqual(checks[key]['status'], 'missing')
        row['field_evidence'] = {}
        self.assertAbstains(self.review(financials(row)), 'missing')
        row['field_evidence'] = []
        self.assertAbstains(self.review(financials(row)), 'conflict')

    def test_field_evidence_value_currency_unit_and_period_conflicts_abstain(self):
        for changes in ({'value': 99}, {'value': True}, {'value': math.inf},
                        {'currency': 'USD'}, {'currency': ['CNY']},
                        {'unit': 'millions'}, {'unit': {}}, {'period_type': 'quarterly'},
                        {'period_end': '2024-12-31'}, {'period_end': '20251231'},
                        {'period_start': '2025-10-01'}, {'published_at': '2026-12-31'},
                        {'published_at': '2025-12-01'}, {'published_at': []}):
            with self.subTest(changes=changes):
                row = self.evidence_report();row['field_evidence']['net_income'].update(changes)
                checks = self.checks(self.review(financials(row)))
                for key in ('net_margin', 'cash_conversion'):
                    self.assertIsNone(checks[key]['value'])
                    self.assertEqual(checks[key]['status'], 'conflict')

    def test_field_evidence_source_is_required_and_missing_disclosure_stays_unknown(self):
        for changes in ({'source': ''}, {'source': {}}, {'source_url': 'http://example.invalid'},
                        {'source_url': []}):
            with self.subTest(changes=changes):
                row = self.evidence_report();row['field_evidence']['net_income'].update(changes)
                checks = self.checks(self.review(financials(row)))
                self.assertIsNone(checks['net_margin']['value'])
                self.assertEqual(checks['net_margin']['status'], 'missing')
        row = self.evidence_report();row['field_evidence']['net_income'].pop('published_at')
        result = self.review(financials(row))
        self.assertEqual(result['status'], 'calculated')
        evidence = self.checks(result)['net_margin']['evidence']['net_income']
        self.assertNotIn('published_at', evidence)
        self.assertIn('部分输入缺少各自的披露日期', ' '.join(result['notes']))

    def test_capex_cannot_borrow_top_level_sign_from_a_different_field_owner(self):
        row = self.evidence_report()
        row['field_evidence']['capital_expenditure'].pop('capital_expenditure_convention')
        checks = self.checks(self.review(financials(row)))
        self.assertIsNone(checks['cash_after_capex']['value'])
        self.assertEqual(checks['cash_after_capex']['status'], 'not_applicable')
        self.assertEqual(checks['cash_conversion']['value'], 1.5)
        row['field_evidence']['capital_expenditure']['capital_expenditure_convention'] = 'outflow_positive'
        checks = self.checks(self.review(financials(row)))
        self.assertIsNone(checks['cash_after_capex']['value'])
        self.assertEqual(checks['cash_after_capex']['status'], 'conflict')

    def test_field_start_dates_cannot_differ_when_report_start_is_unknown(self):
        row = self.evidence_report(period_start=None)
        row['field_evidence']['net_income']['period_start'] = '2025-01-01'
        row['field_evidence']['revenue']['period_start'] = '2025-01-02'
        checks = self.checks(self.review(financials(row)))
        self.assertIsNone(checks['net_margin']['value'])
        self.assertEqual(checks['net_margin']['status'], 'conflict')
        self.assertIn('年度起始日不同', checks['net_margin']['reason'])

    def test_explicit_scope_or_profit_definition_conflicts_abstain(self):
        for field in ('scope', 'net_income_definition'):
            with self.subTest(field=field):
                self.assertAbstains(self.review(financials(report(**{field: 'consolidated'}),
                                                           report(**{field: 'parent'}))), 'conflict')
                row = self.evidence_report(**{field: 'consolidated'})
                row['field_evidence']['net_income'][field] = 'parent'
                checks = self.checks(self.review(financials(row)))
                self.assertIsNone(checks['net_margin']['value'])
                self.assertEqual(checks['net_margin']['status'], 'conflict')
        row = self.evidence_report()
        row['field_evidence']['net_income']['scope'] = 'parent'
        row['field_evidence']['revenue']['scope'] = 'consolidated'
        checks = self.checks(self.review(financials(row)))
        self.assertIsNone(checks['net_margin']['value'])
        self.assertEqual(checks['net_margin']['status'], 'conflict')
        self.assertIn('尚未独立核对公司原始披露', ' '.join(self.review()['notes']))

    def test_original_inputs_are_not_mutated_or_shared_across_calls(self):
        data = financials();company = copy.deepcopy(COMPANY)
        before = copy.deepcopy((data, company))
        first = self.review(data, company=company)
        self.assertEqual((data, company), before)
        first['checks'][0]['inputs']['revenue'] = 1
        first['notes'].append('temporary UI note')
        second = self.review(data, company=company)
        self.assertEqual(second['checks'][0]['inputs']['revenue'], 1000)
        self.assertNotIn('temporary UI note', second['notes'])
        self.assertEqual((data, company), before)

    def test_as_of_date_is_explicit_and_invalid_value_rejected(self):
        result = build(financials(), COMPANY, as_of='2026-11-09')
        self.assertEqual(result['status'], 'calculated')
        result = build(financials(), COMPANY, as_of=datetime(2026, 11, 9, 13, 30))
        self.assertEqual(result['status'], 'calculated')
        with self.assertRaises(ValueError):
            build(financials(), COMPANY, as_of='20261109')


if __name__ == '__main__':
    unittest.main()
