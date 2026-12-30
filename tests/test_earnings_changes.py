"""Comparable periods, original evidence and human-only thesis review."""
import copy
from datetime import date
import json
import unittest

import earnings_changes as changes

AS_OF = date(2026, 11, 13)
COMPANY = {'name': '合成制造公司', 'sector': 'Industrials', 'industry': 'Industrial Machinery'}


def report(year=2025, **kwargs):
    row = dict(period_type='annual', period_start=f'{year}-01-01', period_end=f'{year}-12-31',
               published_at=f'{year+1}-03-20', currency='CNY', unit='currency_units',
               scope='consolidated', net_income_definition='total_net_income',
               source='合成披露来源', source_url=f'https://example.invalid/reports/{year}',
               revenue=1000, net_income=100, operating_cash_flow=150)
    row.update(kwargs)
    return row


def research(*rows, **kwargs):
    result = dict(symbol='600000.SS', name=COMPANY['name'], security_type='EQUITY',
                  company=copy.deepcopy(COMPANY), financials={'reports': list(rows)}, events=[])
    result.update(kwargs)
    return result


def evidence_row(row):
    row = copy.deepcopy(row)
    row['field_evidence'] = {field: dict(row, value=row[field]) for field, _ in changes.METRICS}
    return row


class EarningsChangesTests(unittest.TestCase):
    def build(self, value, previous=None, thesis=None):
        original = copy.deepcopy(value)
        old = copy.deepcopy(previous)
        result = changes.build(value, previous, thesis, AS_OF)
        self.assertEqual(value, original)
        self.assertEqual(previous, old)
        json.dumps(result, allow_nan=False)
        return result

    def pair(self, **kwargs):
        return research(report(**kwargs), report(2024, revenue=800, net_income=40, operating_cash_flow=120))

    def comparisons(self, value):
        return {row['metric']: row for row in value['comparisons']}

    def test_annual_changes_keep_original_currency_inputs_and_percentpoint_margin(self):
        result = self.build(self.pair())
        rows = self.comparisons(result)
        self.assertEqual(set(rows), {'revenue', 'net_income', 'operating_cash_flow', 'net_margin'})
        self.assertEqual(rows['revenue']['difference'], 200)
        self.assertEqual(rows['revenue']['growth_pct'], 25)
        self.assertEqual(rows['net_income']['growth_pct'], 150)
        self.assertEqual(rows['net_margin']['change_pp'], 5)
        self.assertIsNone(rows['net_margin']['growth_pct'])
        self.assertEqual(rows['revenue']['prior']['published_at'], '2025-03-20')
        self.assertEqual(rows['revenue']['current']['currency'], 'CNY')
        self.assertEqual(rows['revenue']['inputs'], {'current': 1000, 'prior': 800})
        self.assertTrue(result['sources'])

    def test_quarter_half_and_ytd_compare_same_phase_of_previous_year(self):
        periods = [('quarterly', '07-01', '09-30'), ('half_year', '01-01', '06-30'),
                   ('year_to_date', '01-01', '09-30')]
        for kind, start, end in periods:
            with self.subTest(kind=kind):
                a = report(2026, period_type=kind, period_start='2026-'+start,
                           period_end='2026-'+end, published_at='2026-10-30')
                b = report(2025, period_type=kind, period_start='2025-'+start,
                           period_end='2025-'+end, published_at='2025-10-30', revenue=800)
                rows = self.comparisons(self.build(research(a, b)))
                self.assertEqual(rows['revenue']['growth_pct'], 25)
                self.assertEqual(rows['revenue']['current']['period_type'], changes.PERIODS[kind])

    def test_adjacent_quarter_or_full_year_cannot_replace_same_quarter(self):
        q4 = report(2025, period_type='quarter', period_start='2025-10-01')
        for prior in (report(2024), report(2025, period_type='quarter', period_start='2025-07-01',
                                         period_end='2025-09-30', published_at='2025-10-30')):
            with self.subTest(prior=prior):
                self.assertFalse(self.build(research(q4, prior))['comparisons'])

    def test_missing_start_scope_or_units_never_gains_false_comparability(self):
        for field in ('period_start', 'scope', 'unit'):
            for value in (None, 'unknown'):
                a, b = report(**{field: value}), report(2024, **{field: value})
                with self.subTest(field=field, value=value):
                    self.assertFalse(self.build(research(a, b))['comparisons'])

    def test_different_currency_source_scope_or_profit_definition_abstains(self):
        for field, value in [('currency', 'USD'), ('source', '另一个来源'), ('scope', 'parent')]:
            with self.subTest(field=field):
                self.assertFalse(self.build(self.pair(**{field: value}))['comparisons'])

    def test_profit_definition_proof_applies_only_to_net_income_and_margin(self):
        for definition in (None, 'unknown', 'attributable_to_parent'):
            with self.subTest(definition=definition):
                result = self.build(self.pair(net_income_definition=definition))
                self.assertEqual(set(self.comparisons(result)), {'revenue', 'operating_cash_flow'})

    def test_profit_evidence_cannot_borrow_row_definition_when_its_own_is_missing(self):
        a, b = evidence_row(report()), evidence_row(report(2024, revenue=800))
        a['field_evidence']['net_income']['net_income_definition'] = None
        result = self.build(research(a, b))
        self.assertEqual(set(self.comparisons(result)), {'revenue', 'operating_cash_flow'})

    def test_real_a_share_field_evidence_does_not_require_profit_definition_on_revenue_or_cash(self):
        from a_share_research import _statement
        reports = {}
        for year, revenue, profit, cash in ((2025, 1000, 100, 150), (2024, 800, 40, 120)):
            remote = dict(CURRENCY='CNY', REPORT_DATE=f'{year}-12-31 00:00:00', REPORT_TYPE='年报',
                          REPORT_DATE_NAME=f'{year}年年报', NOTICE_DATE=f'{year+1}-03-20 00:00:00',
                          TOTAL_OPERATE_INCOME=revenue, NETPROFIT=profit, NETCASH_OPERATE=cash)
            _statement([remote], AS_OF, 'https://example.invalid/income', reports, 'income')
            _statement([remote], AS_OF, 'https://example.invalid/cash', reports, 'cash')
        for row in reports.values():
            # Explicit duration proof is independent of this test's profit-definition
            # boundary. Legacy source rows omit the start and still must abstain.
            row['period_start'] = row['period_end'][:4]+'-01-01'
            for owner in row['field_evidence'].values():
                owner['period_start'] = row['period_start']
            self.assertIsNone(row['field_evidence']['revenue']['net_income_definition'])
            self.assertIsNone(row['field_evidence']['operating_cash_flow']['net_income_definition'])
            self.assertEqual(row['field_evidence']['net_income']['net_income_definition'], 'provider_NETPROFIT')
        result = self.build(research(*reports.values()))
        rows = self.comparisons(result)
        self.assertEqual(set(rows), {'revenue', 'net_income', 'operating_cash_flow', 'net_margin'})
        self.assertEqual(rows['revenue']['growth_pct'], 25)
        self.assertEqual(rows['net_margin']['change_pp'], 5)

    def test_duplicate_latest_does_not_fall_back_to_old_year_and_look_fresh(self):
        for duplicate in (report(), report(revenue=999)):
            result = self.build(research(report(), duplicate, report(2024), report(2023)))
            self.assertFalse(result['comparisons'])
            self.assertEqual(result['status'], 'conflict')
            self.assertIsNone(result['current_period'])

    def test_contradictory_publication_and_periods_abstain(self):
        for kwargs in ({'published_at': '2025-12-01'}, {'published_at': '2027-01-01'},
                       {'period_start': '2025-11-01'}, {'period_end': '2025-02-30'}):
            with self.subTest(kwargs=kwargs):
                self.assertFalse(self.build(research(report(**kwargs), report(2024), report(2023)))['comparisons'])

    def test_nonpositive_baseline_keeps_amount_difference_without_growth_rate(self):
        for baseline in (0, -100):
            value = research(report(net_income=50), report(2024, net_income=baseline))
            item = self.comparisons(self.build(value))['net_income']
            self.assertEqual(item['difference'], 50-baseline)
            self.assertIsNone(item['growth_pct'])
            self.assertIn('基期', item['note'])

    def test_bank_or_unknown_industry_has_no_generic_cashflow_change(self):
        for company in ({'name': '合成银行', 'sector': 'Financial Services'}, {}, {'is_reit': True}):
            value = self.pair(); value['company'] = company
            value['name'] = company.get('name', '合成公司')
            result = self.build(value)
            rows = self.comparisons(result)
            self.assertIn('revenue', rows)
            self.assertNotIn('operating_cash_flow', rows)

    def test_non_equity_does_not_receive_company_earnings_template(self):
        value = self.pair(); value['security_type'] = 'ETF'
        result = self.build(value)
        self.assertFalse(result['comparisons'])
        self.assertEqual(result['status'], 'not_applicable')

    def test_authoritative_field_evidence_cannot_inherit_new_row_proofs(self):
        a, b = evidence_row(report()), evidence_row(report(2024, revenue=800))
        for edit in ({'unit': None}, {'currency': 'USD'}, {'value': 1}, {'scope': 'parent'},
                     {'period_start': None}, {'published_at': '2027-01-01'}):
            current = copy.deepcopy(a)
            current['field_evidence']['revenue'].update(edit)
            with self.subTest(edit=edit):
                result = self.build(research(current, b))
                self.assertNotIn('revenue', self.comparisons(result))
                self.assertNotIn('net_margin', self.comparisons(result))

    def test_missing_publication_stays_null_with_historical_availability_gap(self):
        result = self.build(self.pair(published_at=None))
        self.assertIsNone(self.comparisons(result)['revenue']['current']['published_at'])
        self.assertTrue(any('历史时点' in gap for gap in result['gaps']))

    def test_field_evidence_different_sources_prevents_margin_mixing(self):
        a, b = evidence_row(report()), evidence_row(report(2024))
        for row in (a, b):
            row['field_evidence']['net_income']['source'] = '利润专属来源'
        result = self.build(research(a, b))
        self.assertIn('net_income', self.comparisons(result))
        self.assertNotIn('net_margin', self.comparisons(result))

    def test_same_period_revision_is_separate_from_yoy_and_does_not_call_it_restated(self):
        previous = research(report(revenue=900), report(2024, revenue=800))
        current = self.pair()
        result = self.build(current, previous, {'text': '我填写的长期理由'})
        self.assertEqual(self.comparisons(result)['revenue']['growth_pct'], 25)
        revised = [item for item in result['snapshot_changes'] if item['kind'] == 'same_period_revision']
        item = next(row for row in revised if row['metric'] == 'revenue')
        self.assertEqual(item['difference'], 100)
        self.assertIsNone(item['growth_pct'])
        self.assertTrue(result['thesis_review']['needs_review'])
        self.assertNotIn('restated', item)

    def test_new_period_is_a_review_cue_without_adjacent_period_growth(self):
        old = research(report(2024, revenue=800))
        result = self.build(self.pair(), old, {'text': '人写的理由'})
        newer = [item for item in result['snapshot_changes'] if item['kind'] == 'new_period']
        self.assertEqual(len(newer), 1)
        self.assertEqual(newer[0]['prior']['period_end'], '2024-12-31')
        self.assertNotIn('growth_pct', newer[0])

    def test_thesis_text_is_never_sentiment_classified_or_rewritten(self):
        text = '增长强劲，但也可能亏损；这只是我写的待核理由。'
        event = dict(id='e1', title='重大利好！', date='2026-11-01', symbol='600000.SS',
                     source='合成披露', url='https://example.invalid/event')
        value = self.pair(); value['events'] = [event]
        result = self.build(value, thesis={'text': text, 'review_date': '2026-11-12'})
        review = result['thesis_review']
        self.assertEqual(review['reason'], text)
        self.assertEqual(review['status'], 'needs_review')
        self.assertTrue(review['evidence'])
        for key in ('supported', 'refuted', 'buy', 'sell', 'rating', 'target_price', 'sentiment'):
            self.assertNotIn(key, review)

    def test_unchanged_evidence_does_not_create_a_new_review_cue(self):
        value = self.pair()
        result = self.build(value, value, {'text': '相同理由'})
        self.assertEqual(result['thesis_review']['status'], 'unchanged')
        self.assertFalse(result['thesis_review']['needs_review'])

    def test_structured_drivers_missing_never_become_placeholder_zero(self):
        result = self.build(self.pair())
        self.assertEqual(result['drivers'], [])
        self.assertTrue(any('经营分部' in gap for gap in result['gaps']))
        self.assertTrue(any('一致预期' in gap for gap in result['gaps']))

    def test_consensus_must_precede_release_and_match_period_and_basis(self):
        value = self.pair()
        record = dict(report(), metric='revenue', value=900, published_at='2026-03-19')
        value['consensus'] = [record]
        result = self.build(value)
        self.assertEqual(result['drivers'][0]['kind'], 'consensus')
        for update in ({'published_at': '2026-03-21'}, {'currency': 'USD'},
                       {'scope': 'parent'}, {'period_start': '2025-10-01'}):
            bad = copy.deepcopy(value); bad['consensus'][0].update(update)
            with self.subTest(update=update):
                self.assertFalse(self.build(bad)['drivers'])

    def test_extreme_and_malformed_values_are_json_safe_and_do_not_fill_gaps(self):
        for value in (None, True, float('nan'), float('inf'), 'bad'):
            current = self.pair(revenue=value)
            result = changes.build(current, as_of=AS_OF)
            json.dumps(result, allow_nan=False)
            self.assertNotIn('revenue', self.comparisons(result))
        extreme = research(report(revenue=1e308), report(2024, revenue=1e-308))
        result = self.build(extreme)
        self.assertNotIn('revenue', self.comparisons(result))

    def test_empty_input_keeps_explicit_gaps_and_no_results(self):
        result = self.build({})
        self.assertEqual(result['status'], 'insufficient')
        self.assertFalse(result['comparisons'])
        self.assertFalse(result['sources'])
        self.assertEqual(result['thesis_review']['status'], 'missing_reason')

    def test_other_security_snapshot_never_becomes_revision_or_new_period(self):
        previous = research(report(revenue=1)); previous['symbol'] = 'OTHER'
        result = self.build(self.pair(), previous)
        self.assertFalse(result['snapshot_changes'])
        self.assertTrue(any('证券身份' in gap for gap in result['gaps']))

    def test_malformed_report_type_is_a_gap_instead_of_an_exception(self):
        result = self.build(research(report(period_type={'annual': True})))
        self.assertFalse(result['comparisons'])
        self.assertTrue(result['gaps'])


if __name__ == '__main__':
    unittest.main()
