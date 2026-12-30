import copy
import unittest

import allocation_views
import provident_interest as interest


def position(ident='housing', **changes):
    value = dict(id=ident, name='住房公积金余额', account='个人公积金账户', asset_class='restricted',
                 exposure_group='restricted', currency='CNY', base_value=100000,
                 quote_date='2026-10-31', include_allocation=False, provider='manual')
    return {**value, **changes}


def state(total=1000000, **changes):
    value = dict(as_of='2026-11-09T12:00:00+08:00', exposure_allocation=dict(total=total), settings=dict(provident_reference=dict(rate=1.5,effective='2020-01-01')))
    return {**value, **changes}


class ProvidentInterestTests(unittest.TestCase):
    def test_known_cny_balance_is_nominal_interest_and_not_settled_income(self):
        result = interest.build(state(), [position()])
        self.assertTrue(result['available'])
        self.assertEqual(result['balance_cny'], 100000)
        self.assertEqual(result['annual_rate_percent'], 1.5)
        self.assertEqual(result['annual_static_interest_cny'], 1500)
        self.assertAlmostEqual(result['contribution_pp'], .15)
        self.assertIsNone(result['actual_interest_cny'])
        self.assertEqual(result['scenario_reference_percent'], 1.5)
        self.assertEqual(result['positions'][0]['balance_as_of'], '2026-10-31')
        self.assertIn('用户确认',result['method'])
        self.assertEqual(result['source']['reviewed_at'],'2020-01-01')

    def test_other_restricted_balances_do_not_inherit_housing_fund_rate(self):
        rows = [position(), position('other', name='其他冻结余额', account='受限账户', base_value=80000)]
        result = interest.build(state(), rows)
        self.assertTrue(result['available'])
        self.assertEqual(result['balance_cny'], 100000)
        self.assertEqual(result['unmatched_restricted_cny'], 80000)
        self.assertEqual(result['annual_static_interest_cny'], 1500)
        self.assertIsNone(result['scenario_reference_percent'])

    def test_currency_and_mpf_are_excluded_even_with_cny_converted_values(self):
        for changes in (dict(currency='HKD'), dict(name='强积金余额'), dict(name='强制性公积金'),
                        dict(account='MPF account'), dict(name='強積金'), dict(name='強制性公積金')):
            with self.subTest(changes=changes):
                result = interest.build(state(), [position(**changes)])
                self.assertFalse(result['available'])
                self.assertIsNone(result['annual_static_interest_cny'])
                self.assertIsNone(result['scenario_reference_percent'])
                self.assertEqual(result['unmatched_restricted_cny'], 100000)

    def test_generic_category_caption_is_not_holding_identity(self):
        for name in ('受限余额', '公积金等受限资产', '公积金／受限资产'):
            with self.subTest(name=name):
                result = interest.build(state(), [position(name=name, account='受限账户', exposure_label='公积金／受限资产')])
                self.assertFalse(result['available'])
                self.assertIsNone(result['annual_static_interest_cny'])
        result = interest.build(state(), [position(name='公积金等受限资产', account='公积金账户')])
        self.assertFalse(result['available'], 'an account caption cannot resolve a mixed holding balance')
        result = interest.build(state(), [position(name='账户余额', account='上海住房公积金')])
        self.assertTrue(result['available'])

    def test_explicit_restricted_type_is_required(self):
        result = interest.build(state(), [position(asset_class='cash', exposure_group='cash')])
        self.assertFalse(result['available'])
        self.assertEqual(result['unmatched_restricted_cny'], 0)

    def test_unknown_balances_are_not_assumed_to_be_zero(self):
        for value in (None, '', True, float('nan'), float('inf')):
            with self.subTest(value=value):
                result = interest.build(state(), [position(base_value=value)])
                self.assertFalse(result['available'])
                self.assertIsNone(result['balance_cny'])
                self.assertIsNone(result['annual_static_interest_cny'])
                self.assertIsNone(result['contribution_pp'])
                self.assertIsNone(result['scenario_reference_percent'])
                self.assertIsNone(result['positions'][0]['balance_cny'])
        result = interest.build(state(), [position(), position('unknown', name='其他受限', account='受限', base_value=None)])
        self.assertEqual(result['annual_static_interest_cny'], 1500)
        self.assertIsNone(result['unmatched_restricted_cny'])
        self.assertIsNone(result['scenario_reference_percent'])

    def test_no_locality_or_calendar_assumed(self):
        for reference in ({},dict(rate=1.5,effective='2099-01-01')):
            result=interest.build(state(settings=dict(provident_reference=reference)),[position()])
            self.assertFalse(result['available'])
            self.assertIsNone(result['cycle_start'])
            self.assertIsNone(result['annual_static_interest_cny'])
        self.assertIsNone(result['settlement_date'])

    def test_repeated_ids_and_nonpositive_balances_do_not_double_count(self):
        rows = [position(), position(), position('zero', base_value=0), position('negative', base_value=-20)]
        result = interest.build(state(), rows)
        self.assertEqual(result['balance_cny'], 100000)
        self.assertEqual(len(result['positions']), 1)
        self.assertEqual(result['scenario_reference_percent'], 1.5)

    def test_unknown_or_nonpositive_denominator_does_not_make_a_contribution(self):
        for total in (None, 0, -100, float('nan')):
            with self.subTest(total=total):
                result = interest.build(state(total=total), [position()])
                self.assertEqual(result['annual_static_interest_cny'], 1500)
                self.assertIsNone(result['contribution_pp'])

    def test_unreconciled_restricted_aggregate_cannot_get_one_reference_rate(self):
        result = interest.build(state(exposure_allocation={'total':1000000,'values':{'restricted':200000}}), [position()])
        self.assertIsNone(result['scenario_reference_percent'])

    def test_inputs_and_saved_zero_assumption_are_unchanged(self):
        snapshot = state(settings={'allocation_return_assumptions': {'restricted': 0}})
        rows = [position()]
        before_state, before_rows = copy.deepcopy(snapshot), copy.deepcopy(rows)
        result = interest.build(snapshot, rows)
        self.assertEqual(snapshot, before_state)
        self.assertEqual(rows, before_rows)
        self.assertEqual(snapshot['settings']['allocation_return_assumptions']['restricted'], 0)
        self.assertIsNone(result['annual_rate_percent'])

    def test_allocation_views_exposes_reference_only_for_its_covered_positions(self):
        rows = [position(), position('not-in-view', base_value=200000)]
        snapshot = state(positions=rows)
        snapshot['exposure_allocation'].update(
            groups=[{'key':'restricted','label':'公积金／受限资产','value':100000,'weight':.1,'positions':[{'id':'housing'}]}])
        before = copy.deepcopy(snapshot)
        result = allocation_views.build(snapshot)
        self.assertEqual(result['provident_interest']['balance_cny'], 100000)
        self.assertEqual(result['provident_interest']['annual_static_interest_cny'], 1500)
        self.assertEqual(result['provident_interest']['source']['title'],'用户确认')
        self.assertEqual(snapshot, before)


if __name__ == '__main__':
    unittest.main()
