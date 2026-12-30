import copy
import json
import math
import unittest

from portfolio_diversification import build


DAY = '2026-11-13'


def position(ident, value, symbol, *, strategy='direct', currency='USD', **extra):
    return dict(id=ident, name=symbol, symbol=symbol, currency=currency,
                base_value=value, asset_class='equity', strategy=strategy,
                include_allocation=True, **extra)


def state(*positions):
    return dict(as_of=DAY, positions=list(positions))


def snapshot(symbol, rows, *, complete=True, day=DAY, **extra):
    return dict(symbol=symbol, currency='USD', as_of=day, source='Official fixture',
                source_url='https://issuer.example.invalid/holdings', official=True,
                complete=complete, weight_basis='fund_net_assets', holdings=rows, **extra)


def holding(symbol, weight, **extra):
    return dict(symbol=symbol, currency='USD', name=symbol, weight=weight,
                security_type='equity', **extra)


class DiversificationTests(unittest.TestCase):
    def test_issuer_count_is_not_product_or_account_count(self):
        s = state(position('a', 100, 'AAPL'), position('b', 100, 'AAPL'), position('c', 200, 'MSFT'))
        r = build(s)['concentration']
        self.assertEqual(len(r['issuers']), 2)
        self.assertAlmostEqual(r['hhi'], .5)
        self.assertAlmostEqual(r['effective_n'], 2)
        self.assertEqual(r['coverage'], 1)

    def test_recorded_cross_market_issuer_merges_without_fx_share_math(self):
        s = state(position('a', 100, 'ORBT'), position('b', 300, '9990.HK', currency='HKD'), position('c', 100, 'AAPL'))
        s['steward'] = dict(issuers=[dict(name='星环虚构公司', positions=['a', 'b'])])
        r = build(s)['concentration']
        self.assertAlmostEqual(r['hhi'], .8**2+.2**2)
        row = next(row for row in r['issuers'] if row['name'] == '星环虚构公司')
        self.assertEqual(row['value'], 400)
        self.assertEqual(row['quote_currencies'], ['HKD', 'USD'])

    def test_unknown_direct_issuer_stays_in_denominator_and_gives_bounds(self):
        r = build(state(position('a', 100, 'AAPL'), position('unknown', 100, '')))['concentration']
        self.assertEqual(r['total'], 200)
        self.assertEqual(r['coverage'], .5)
        self.assertIsNone(r['hhi'])
        self.assertEqual(r['hhi_bounds'], dict(lower=.25, upper=1))
        self.assertEqual(r['effective_n_bounds']['lower'], 1)
        self.assertEqual(r['effective_n_bounds']['upper'], 4)

    def test_full_funds_and_direct_holdings_share_issuer_identity(self):
        s = state(position('a', 100, 'AAPL'), position('f', 100, 'FUND', strategy='index'))
        h = {'FUND': snapshot('FUND', [holding('AAPL', .5, issuer_id='APPLE'), holding('MSFT', .5)])}
        r = build(s, holdings=h)['concentration']
        self.assertEqual(r['coverage'], 1)
        self.assertEqual(len(r['issuers']), 2)
        self.assertAlmostEqual(r['hhi'], .75**2+.25**2)

    def test_partial_holdings_not_scaled_up_and_overlap_is_only_lower_bound(self):
        s = state(position('a', 100, 'F1', strategy='index'), position('b', 100, 'F2', strategy='index'))
        h = {'F1': snapshot('F1', [holding('AAPL', .3), holding('MSFT', .2)], complete=False),
             'F2': snapshot('F2', [holding('AAPL', .2), holding('NVDA', .3)], complete=False)}
        r = build(s, holdings=h)
        self.assertAlmostEqual(r['concentration']['coverage'], .5)
        pair = r['fund_overlap']['pairs'][0]
        self.assertEqual(pair['status'], 'lower_bound')
        self.assertIsNone(pair['overlap'])
        self.assertAlmostEqual(pair['lower_bound'], .2)

    def test_exact_overlap_and_date_mismatch(self):
        s = state(position('a', 100, 'F1', strategy='index'), position('b', 100, 'F2', strategy='index'))
        h = {'F1': snapshot('F1', [holding('AAPL', .8), holding('MSFT', .2)]),
             'F2': snapshot('F2', [holding('AAPL', .4), holding('NVDA', .6)])}
        pair = build(s, holdings=h)['fund_overlap']['pairs'][0]
        self.assertEqual(pair['status'], 'exact')
        self.assertAlmostEqual(pair['overlap'], .4)
        h['F2']['as_of'] = '2026-11-12'
        pair = build(s, holdings=h)['fund_overlap']['pairs'][0]
        self.assertEqual(pair['status'], 'different_dates')
        self.assertIsNone(pair['lower_bound'])
        self.assertEqual(pair['shared_count'], 1)
        self.assertEqual(pair['common_issuers'][0]['name'], 'AAPL')

    def test_nonofficial_wrong_fund_stale_or_wrong_basis_is_not_used(self):
        s = state(position('f', 100, 'FUND', strategy='index'))
        base = snapshot('FUND', [holding('AAPL', 1)])
        variants = [dict(official=False), dict(symbol='OTHER'), dict(currency='CNY'),
                    dict(as_of='2025-11-13'), dict(as_of='2026-11-14'), dict(weight_basis='equity_sleeve')]
        for change in variants:
            with self.subTest(change=change):
                r = build(s, holdings={'FUND': {**base, **change}})
                self.assertEqual(r['concentration']['coverage'], 0)
                self.assertIsNone(r['concentration']['hhi'])

    def test_fund_manager_never_treated_as_company_and_no_name_lookthrough(self):
        s = state(position('f', 100, 'FUND', strategy='active', issuer='Vanguard'))
        r = build(s)
        self.assertEqual(r['concentration']['issuers'], [])
        self.assertIsNone(r['concentration']['unknown_amount'])

    def test_source_identified_etf_does_not_become_one_corporate_issuer(self):
        s = state(position('f', 100, 'VOO', issuer='Fund manager'))
        r = build(s, research={('VOO', 'USD'): dict(symbol='VOO', currency='USD', security_type='ETF')})
        self.assertEqual(r['concentration']['issuers'], [])
        self.assertEqual(r['funds'][0]['symbol'], 'VOO')

    def test_signed_or_over_nav_exposure_retains_long_positions_without_hhi_bounds(self):
        s = state(position('f', 100, 'FUND', strategy='index'))
        for rows in ([holding('AAPL', 1.1)], [holding('AAPL', .8), holding('MSFT', .3)]):
            r = build(s, holdings={'FUND': snapshot('FUND', rows)})
            self.assertAlmostEqual(r['concentration']['covered_amount'], 110)
            self.assertIsNone(r['concentration']['unknown_amount'])
            self.assertEqual(r['concentration']['hhi_bounds'], dict(lower=None, upper=None))
            self.assertFalse(r['concentration']['net_exposure_supported'])
        r = build(s, holdings={'FUND': snapshot('FUND', [holding('AAPL', .5), holding('AAPL', .5)])})
        self.assertEqual(r['concentration']['coverage'], 0)
        rows = [holding('AAPL', .8), dict(symbol=None, currency='USD', weight=None, published_weight=-.1, kind='cash')]
        r = build(s, holdings={'FUND': snapshot('FUND', rows, complete=False)})
        self.assertEqual(r['concentration']['coverage'], .8)
        self.assertIsNone(r['concentration']['hhi'])
        self.assertIsNone(r['concentration']['hhi_bounds']['upper'])
        self.assertIsNone(r['concentration']['effective_n_bounds']['lower'])

    def test_signed_fund_overlap_is_observed_long_stock_lower_bound_only(self):
        s = state(position('a', 100, 'F1', strategy='index'), position('b', 100, 'F2', strategy='index'))
        rows = [holding('AAPL', .8), dict(weight=None, published_weight=-.1, kind='cash')]
        h = {name: snapshot(name, rows, complete=False) for name in ('F1', 'F2')}
        pair = build(s, holdings=h)['fund_overlap']['pairs'][0]
        self.assertEqual(pair['status'], 'lower_bound')
        self.assertAlmostEqual(pair['lower_bound'], .8)
        self.assertIsNone(pair['upper_bound'])
        self.assertFalse(pair['net_exposure_supported'])
        self.assertIn('正股票', pair['reason'])

    def test_us_class_punctuation_links_direct_and_official_holdings(self):
        s = state(position('a', 100, 'BRK-B'), position('b', 100, 'FUND', strategy='index'))
        h = {'FUND': snapshot('FUND', [holding('BRK.B', 1, issuer_id='CUSIP6:084670')])}
        r = build(s, holdings=h)['concentration']
        self.assertEqual(len(r['issuers']), 1)
        self.assertEqual(r['hhi'], 1)

    def test_derivative_or_unknown_kind_cannot_borrow_a_stock_symbol(self):
        s = state(position('f', 100, 'FUND', strategy='index'))
        for kind in ('derivative', 'unknown', 'bond', 'fund'):
            row = holding('AAPL', 1, kind=kind)
            r = build(s, holdings={'FUND': snapshot('FUND', [row])})
            self.assertEqual(r['concentration']['coverage'], 0, kind)

    def test_rounding_uncertainty_is_explicit_not_false_exact(self):
        s = state(position('f', 100, 'FUND', strategy='index'))
        rows = [holding('AAPL', .5, weight_error_bound=.00005), holding('MSFT', .5, weight_error_bound=.00005)]
        r = build(s, holdings={'FUND': snapshot('FUND', rows)})
        self.assertIsNone(r['concentration']['hhi'])
        self.assertLess(r['concentration']['coverage'], 1)
        self.assertTrue(r['funds'][0]['approximate'])
        self.assertLessEqual(r['concentration']['hhi_bounds']['lower'], .5)
        self.assertGreaterEqual(r['concentration']['hhi_bounds']['upper'], .5)

    def test_complete_rounded_universe_can_supply_conservative_bounds_above_100_percent(self):
        s = state(position('f', 100, 'FUND', strategy='index'))
        rows = [holding('AAPL', .50001, weight_error_bound=.00005),
                holding('MSFT', .50001, weight_error_bound=.00005)]
        source = snapshot('FUND', rows, verified_complete_universe=True,
                          published_weight_sum=1.00002, rounding_error_bound=.0001)
        r = build(s, holdings={'FUND': source})
        self.assertTrue(r['funds'][0]['usable'])
        self.assertLess(r['concentration']['coverage'], 1)
        self.assertIsNone(r['concentration']['hhi'])
        self.assertLessEqual(r['concentration']['hhi_bounds']['lower'], .5)
        self.assertGreaterEqual(r['concentration']['hhi_bounds']['upper'], .5)

    def test_explicit_unknown_sector_date_cannot_borrow_holdings_date(self):
        s = state(position('f', 100, 'FUND', strategy='index'))
        rows = [holding('AAPL', 1, sector='Technology', sector_as_of=None)]
        r = build(s, holdings={'FUND': snapshot('FUND', rows)})
        self.assertEqual(r['sectors']['coverage'], 0)

    def test_sector_coverage_requires_date_source_and_keeps_unknown(self):
        s = state(position('a', 100, 'AAPL'), position('b', 100, 'MSFT'))
        research = {('AAPL', 'USD'): dict(symbol='AAPL', currency='USD', company=dict(
            sector='Technology', source='Public company source', source_url='https://example.invalid/a', as_of=DAY)),
            ('MSFT', 'USD'): dict(company=dict(sector='Technology'))}
        r = build(s, research=research)['sectors']
        self.assertEqual(r['coverage'], .5)
        self.assertEqual(r['unknown_amount'], 100)
        self.assertEqual(r['items'][0]['sources'][0]['as_of'], DAY)

    def test_unknown_all_and_empty_never_divide_by_zero(self):
        for s in (state(), state(position('f', 100, 'FUND', strategy='index'))):
            r = build(s)
            json.dumps(r, allow_nan=False)
            self.assertIsNone(r['concentration']['effective_n'])
        bounds = build(state(position('unknown', 100, '')))['concentration']['effective_n_bounds']
        self.assertEqual(bounds['lower'], 1)
        self.assertTrue(bounds['upper_unbounded'])
        unknown_fund = build(state(position('f', 100, 'FUND', strategy='index')))['concentration']
        self.assertEqual(unknown_fund['hhi_bounds'], dict(lower=None, upper=None))
        self.assertFalse(unknown_fund['net_exposure_supported'])
        tiny = build(state(position('unknown', 1e-12, '', strategy='direct')))
        self.assertEqual(tiny['concentration']['status'], 'partial')
        self.assertIsNone(tiny['concentration']['hhi'])

    def test_same_benchmark_is_qualitative_not_composition(self):
        s = state(position('a', 100, 'VOO', strategy='index', exposure_group='sp500'),
                  position('b', 100, 'SPY', strategy='index', exposure_group='sp500'))
        r = build(s)
        self.assertEqual(r['benchmark_groups'][0]['symbols'], ['SPY', 'VOO'])
        self.assertEqual(r['concentration']['coverage'], 0)

    def test_distinct_nasdaq_benchmarks_do_not_merge_under_broad_exposure_group(self):
        s = state(position('a', 100, 'QQQ', strategy='index', exposure_group='nasdaq100', exposure_detail='纳斯达克100指数'),
                  position('b', 100, 'TECH', strategy='index', exposure_group='nasdaq100', exposure_detail='纳斯达克科技市值加权'))
        self.assertEqual(build(s)['benchmark_groups'], [])

    def test_ignores_cash_debt_excluded_invalid_and_does_not_mutate_inputs(self):
        s = state(position('a', 100, 'AAPL'), position('x', 500, 'MSFT'),
                  position('negative', -10, 'KO'), position('invalid', float('nan'), 'NVDA'))
        s['positions'][1]['include_allocation'] = False
        s['positions'].append(dict(id='cash', asset_class='cash', base_value=1000))
        before = copy.deepcopy(s)
        r = build(s, research={'AAPL': {'raw_history': [dict(date=DAY, raw_close=50)]}})
        self.assertEqual(r['equity_total'], 100)
        self.assertEqual(r['correlations']['status'], 'missing')
        self.assertEqual(s['positions'][:3], before['positions'][:3])
        self.assertTrue(math.isnan(s['positions'][3]['base_value']))
        json.dumps(r, allow_nan=False)


if __name__ == '__main__':
    unittest.main()
