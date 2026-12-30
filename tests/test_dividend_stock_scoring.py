import copy
import math
import statistics
import unittest
from datetime import date, timedelta

from dividend_stock_scoring import METHOD, MODEL_VERSION, WEIGHTS, analyze_stock, rank_stocks


END = date(2025, 11, 6)


def fixture(symbol='AAA', currency='USD', end=END, annual_cash=4, growth=.0001, noise=.001):
    start = date(end.year-6, 1, 1)
    history, day, price = [], start, 100.0
    while day <= end:
        if day.weekday() < 5:
            price *= 1+growth+noise*math.sin(len(history))
            history.append(dict(date=day.isoformat(), adjusted_close=price, raw_close=100.0))
        day += timedelta(days=1)
    dividends = [dict(date=f'{year}-06-15', ex_date=f'{year}-06-15', amount=annual_cash,
                      currency=currency, kind='unknown', currency_basis='provider_chart_quote_currency')
                 for year in range(end.year-5, end.year+1)]
    reports = [dict(period_end=f'{year}-12-31', period_type='annual', currency='USD', net_income=100)
               for year in range(end.year-3, end.year)]
    return dict(symbol=symbol, name=symbol+'测试公司', currency=currency,
                market={'USD': 'US', 'HKD': 'HK', 'CNY': 'CN'}[currency], security_type='EQUITY',
                issuer_id=symbol, is_reit=None, history=history, dividends=dividends,
                splits=[], split_basis_verified=True,
                dividend_coverage=dict(start=start.isoformat(), end=end.isoformat(), complete=True),
                financials=dict(reports=reports), quote=dict(price=5, date=end.isoformat()))


def component(result, key):
    return next(item for item in result['score_components'] if item['key'] == key)


class DividendStockScoringTests(unittest.TestCase):
    def test_absolute_five_factor_model_is_explained_and_read_only(self):
        stock = fixture()
        before = copy.deepcopy(stock)
        result = analyze_stock(stock, END)
        self.assertTrue(result['rankable'], result['issues'])
        self.assertEqual(result['model_version'], MODEL_VERSION)
        self.assertEqual(METHOD['name'], '现金派息历史粗筛分')
        self.assertEqual(sum(WEIGHTS.values()), 100)
        self.assertEqual(len(result['score_components']), 5)
        self.assertEqual(result['score_components'], result['score_breakdown'])
        self.assertAlmostEqual(component(result, 'cash_yield_ttm')['score'], 100*4/100/.06)
        self.assertEqual(component(result, 'dividend_record')['score'], 100)
        self.assertEqual(component(result, 'earnings_stability')['score'], 100)
        self.assertEqual(result['score'], round(sum(x['points'] for x in result['score_components']), 1))
        self.assertEqual(result['factor_basis']['weights'], WEIGHTS)
        self.assertEqual(result['eligibility']['stage'], 'scored')
        self.assertIn('未经预测性回测', METHOD['note'])
        self.assertEqual(stock, before)

    def test_ttm_uses_raw_close_not_adjusted_or_intraday_quote(self):
        stock = fixture()
        stock['quote']['price'] = 1
        stock['history'][-1]['adjusted_close'] = 200
        stock['history'][-1]['raw_close'] = 80
        result = analyze_stock(stock, END)
        self.assertTrue(result['rankable'], result['issues'])
        self.assertAlmostEqual(result['metrics']['cash_yield_ttm'], .05)
        self.assertEqual(result['metrics']['ttm_cash_per_share'], 4)
        self.assertEqual(result['metrics']['price'], 80)
        self.assertEqual(result['factor_basis']['price_basis'], '共同末日raw_close')

    def test_six_percent_yield_cap_and_twelve_percent_warning_are_not_forecasts(self):
        six = analyze_stock(fixture(annual_cash=6), END)
        twelve = analyze_stock(fixture(annual_cash=12), END)
        self.assertEqual(component(six, 'cash_yield_ttm')['score'], 100)
        self.assertEqual(component(twelve, 'cash_yield_ttm')['score'], 100)
        self.assertEqual(six['score'], twelve['score'])
        self.assertTrue(twelve['rankable'])
        self.assertIn('12%', ''.join(twelve['risks']))
        self.assertIn('不是安全', ''.join(twelve['risks']))

    def test_only_five_complete_calendar_years_score_and_cash_decline_is_not_regular_cut(self):
        stock = fixture()
        totals = [4, 3.4, 2.8, 2.8, 4]
        for row in stock['dividends']:
            year = date.fromisoformat(row['date']).year
            if year < END.year:
                row['amount'] = totals[year-(END.year-5)]
            else:
                row['amount'] = 50  # Current incomplete year is not annual-record input.
        result = analyze_stock(stock, END)
        self.assertEqual([x['year'] for x in result['metrics']['dividend_years']], [2020, 2021, 2022, 2023, 2024])
        self.assertEqual(result['metrics']['cash_drop_years'], 1)  # Exactly 15% does not count.
        self.assertEqual(component(result, 'dividend_record')['score'], 95)
        self.assertIn('年度总现金下降', ''.join(result['risks']))
        self.assertIn('不等于常规股息削减', ''.join(result['risks']))

    def test_paid_year_count_and_record_formula_do_not_require_all_years_positive(self):
        stock = fixture()
        for row in stock['dividends']:
            if row['date'][:4] in ('2020', '2022'):
                row['amount'] = 0
        result = analyze_stock(stock, END)
        self.assertTrue(result['rankable'], result['issues'])
        self.assertEqual(result['metrics']['paid_years'], 3)
        self.assertEqual(result['metrics']['cash_drop_years'], 1)
        self.assertEqual(component(result, 'dividend_record')['score'], 63)

    def test_missing_cash_coverage_is_not_zero_cash_or_rescaled_score(self):
        for override in ({'complete': False}, {'start': '2020-01-01'}, {'end': '2024-12-31'}):
            stock = fixture()
            stock['dividend_coverage'].update(override)
            result = analyze_stock(stock, END)
            self.assertIsNone(result['score'])
            self.assertIsNone(result['metrics']['paid_years'])
            self.assertIsNone(result['metrics']['cash_drop_years'])
            self.assertIsNone(result['metrics']['ttm_cash_per_share'])
            self.assertTrue(all(row['amount'] is None for row in result['metrics']['dividend_years']))
            self.assertIsNone(component(result, 'dividend_record')['points'])
            self.assertEqual(sum(x['weight'] for x in result['score_components']), 100)

    def test_zero_or_insufficient_cash_history_and_no_current_cash_are_ineligible(self):
        variants = []
        few = fixture(); few['dividends'] = few['dividends'][-2:]; variants.append(few)
        no_last = fixture(); no_last['dividends'] = [x for x in no_last['dividends'] if x['date'][:4] != '2024']; variants.append(no_last)
        no_ttm = fixture(); no_ttm['dividends'] = [x for x in no_ttm['dividends'] if x['date'][:4] != '2025']; variants.append(no_ttm)
        for stock in variants:
            with self.subTest(events=len(stock['dividends'])):
                result = analyze_stock(stock, END)
                self.assertFalse(result['rankable'])
                self.assertIsNone(result['score'])
                self.assertTrue(result['issues'])

    def test_uncovered_absent_year_is_unknown_not_a_known_no_payment_year(self):
        stock = fixture()
        stock['dividend_coverage']['complete'] = False
        stock['dividends'] = stock['dividends'][1:]
        result = analyze_stock(stock, END)
        self.assertIsNone(result['metrics']['dividend_years'][0]['paid'])
        self.assertIsNone(result['metrics']['dividend_years'][0]['amount'])
        self.assertTrue(result['metrics']['dividend_years'][1]['paid'])

    def test_ttm_event_bounds_ex_date_and_deduplication(self):
        stock = fixture()
        start = END-timedelta(days=365)
        stock['dividends'] += [dict(date=END.isoformat(), ex_date=start.isoformat(), amount=100, currency='USD'),
                               dict(date=END.isoformat(), ex_date=(start+timedelta(days=1)).isoformat(), amount=2, currency='USD')]
        stock['dividends'].append(copy.deepcopy(stock['dividends'][-1]))
        result = analyze_stock(stock, END)
        self.assertEqual(result['metrics']['ttm_cash_per_share'], 6)

    def test_unverified_split_preserves_paid_presence_but_not_amount_stability(self):
        stock = fixture()
        stock.update(splits=[dict(date='2022-01-10', ratio=2)], split_basis_verified=False)
        result = analyze_stock(stock, END)
        self.assertFalse(result['rankable'])
        self.assertIsNone(result['score'])
        self.assertEqual(result['metrics']['paid_years'], 5)
        self.assertTrue(all(x['paid'] and x['amount'] is None for x in result['metrics']['dividend_years']))
        self.assertIsNone(result['metrics']['cash_drop_years'])
        self.assertIsNone(component(result, 'dividend_record')['score'])
        self.assertEqual(result['metrics']['ttm_cash_per_share'], 4)
        self.assertIsNotNone(result['metrics']['max_drawdown_3y'])

    def test_current_or_unlocatable_split_also_hides_ttm_cash_yield(self):
        for splits in ([dict(date='2025-08-15', ratio=2)], []):
            stock = fixture(); stock.update(splits=splits, split_basis_verified=False)
            result = analyze_stock(stock, END)
            self.assertFalse(result['rankable'])
            self.assertIsNone(result['metrics']['ttm_cash_per_share'])
            self.assertIsNone(result['metrics']['cash_yield_ttm'])

    def test_verified_splits_and_splits_before_relevant_years_do_not_block(self):
        for split_day, verified in [('2022-01-10', True), ('2019-06-10', True)]:
            stock = fixture(); stock.update(splits=[dict(date=split_day, ratio=2)], split_basis_verified=verified)
            result = analyze_stock(stock, END)
            self.assertTrue(result['rankable'], result['issues'])

    def test_earnings_stability_uses_own_annual_currency_and_median(self):
        stock = fixture(currency='HKD')
        for report, value in zip(stock['financials']['reports'], [-10, 200, 100]):
            report.update(net_income=value, currency='CNY')
        # A cash-flow-only different-currency row is not net income.
        stock['financials']['reports'].append(dict(period_end='2024-12-31', period_type='annual', currency='USD', operating_cash_flow=9999))
        result = analyze_stock(stock, END)
        self.assertTrue(result['rankable'], result['issues'])
        self.assertEqual(result['metrics']['positive_profit_years'], 2)
        self.assertAlmostEqual(result['metrics']['earnings_stability'], 40+40*100/150)
        self.assertEqual(result['factor_basis']['financial_currency'], 'CNY')
        self.assertIn('不是DPS/EPS', component(result, 'earnings_stability')['basis'])

    def test_latest_loss_missing_or_mixed_currency_earnings_do_not_rank(self):
        variants = []
        loss = fixture(); loss['financials']['reports'][-1]['net_income'] = -1; variants.append(loss)
        zero = fixture(); zero['financials']['reports'][-1]['net_income'] = 0; variants.append(zero)
        missing = fixture(); missing['financials']['reports'].pop(); variants.append(missing)
        mixed = fixture(); mixed['financials']['reports'][0]['currency'] = 'HKD'; variants.append(mixed)
        conflict = fixture(); conflict['financials']['reports'].append(dict(conflict['financials']['reports'][-1], net_income=500)); variants.append(conflict)
        for stock in variants:
            result = analyze_stock(stock, END)
            self.assertFalse(result['rankable'])
            self.assertIsNone(result['score'])

    def test_fiscal_year_need_not_be_calendar_year_but_must_be_continuous_and_fresh(self):
        stock = fixture()
        for report in stock['financials']['reports']:
            report['period_end'] = report['period_end'][:4]+'-06-30'
        result = analyze_stock(stock, END)
        self.assertTrue(result['rankable'], result['issues'])
        stock['financials']['reports'][1]['period_end'] = '2023-03-01'
        self.assertFalse(analyze_stock(stock, END)['rankable'])
        old = fixture()
        for report in old['financials']['reports']:
            report['period_end'] = str(int(report['period_end'][:4])-1)+'-12-31'
        self.assertIn('550日', ''.join(analyze_stock(old, END)['issues']))

    def test_adjusted_returns_include_dividends_once_and_starting_peak(self):
        stock = fixture(growth=0, noise=0)
        for row in stock['history']:
            row['adjusted_close'] = 100
            row['raw_close'] = 80
        stock['history'][-2]['adjusted_close'] = 90
        stock['history'][-1]['adjusted_close'] = 80
        result = analyze_stock(stock, END)
        self.assertTrue(result['rankable'], result['issues'])
        self.assertAlmostEqual(result['metrics']['return_3y'], -.2)
        self.assertAlmostEqual(result['metrics']['max_drawdown_3y'], .2)
        self.assertAlmostEqual(component(result, 'max_drawdown_3y')['score'], 100*(1-.2/.6))
        selected = [x for x in stock['history'] if result['metrics']['start'] <= x['date'] <= END.isoformat()]
        returns = [b['adjusted_close']/a['adjusted_close']-1 for a, b in zip(selected, selected[1:])]
        self.assertAlmostEqual(result['metrics']['volatility_3y'], statistics.stdev(returns)*math.sqrt(252))
        self.assertEqual(result['metrics']['sample_count'], len(selected))

    def test_true_three_year_window_cannot_be_replaced_with_short_ipo_history(self):
        stock = fixture()
        stock['history'] = [row for row in stock['history'] if row['date'] >= '2023-01-01']
        result = analyze_stock(stock, END)
        self.assertFalse(result['rankable'])
        self.assertIsNone(result['metrics']['return_3y'])
        self.assertIsNone(result['metrics']['max_drawdown_3y'])

    def test_each_anniversary_requires_density_and_maximum_gap_is_enforced(self):
        sparse = fixture()
        sparse['history'] = [row for i, row in enumerate(sparse['history'])
                             if not ('2023-11-06' < row['date'] <= '2024-11-06') or i % 2 == 0]
        gap = fixture()
        gap['history'] = [row for row in gap['history'] if not '2024-03-01' <= row['date'] <= '2024-03-31']
        for stock, needle in [(sparse, '200'), (gap, '14日')]:
            result = analyze_stock(stock, END)
            self.assertIsNone(result['score'])
            self.assertIn(needle, ''.join(result['issues']))

    def test_invalid_history_and_missing_raw_price_cannot_generate_complete_score(self):
        variants = []
        duplicate = fixture(); duplicate['history'].append(dict(duplicate['history'][-1], adjusted_close=999)); variants.append(duplicate)
        nan = fixture(); nan['history'][-1]['adjusted_close'] = float('nan'); variants.append(nan)
        future = fixture(); future['history'].append(dict(date='2099-01-01', adjusted_close=1, raw_close=1)); variants.append(future)
        raw = fixture(); raw['history'][-1].pop('raw_close'); variants.append(raw)
        adjustment = fixture(); adjustment['adjustment_verified'] = False; variants.append(adjustment)
        for stock in variants:
            result = analyze_stock(stock, END)
            self.assertFalse(result['rankable'])
            self.assertIsNone(result['score'])

    def test_non_equity_reits_and_unsupported_currency_are_observation_only(self):
        for override in [dict(security_type='ETF'), dict(security_type=None), dict(is_reit=True),
                         dict(company={'is_reit': True}), dict(security_type='REIT'), dict(currency='EUR')]:
            stock = fixture(); stock.update(override)
            result = analyze_stock(stock, END)
            self.assertFalse(result['rankable'])
            self.assertIsNone(result['score'])
            self.assertTrue(result['issues'])
            self.assertEqual(result['eligibility']['status'], 'pending' if override == dict(security_type=None) else 'excluded')

    def test_failed_refresh_keeps_observations_but_cannot_rank_from_old_cache(self):
        failed = fixture('FAILED'); failed['history_error'] = '本次更新失败，保留旧资料及日期'
        result = analyze_stock(failed, END)
        self.assertIsNotNone(result['metrics']['return_3y'])
        self.assertIsNone(result['score'])
        self.assertFalse(result['rankable'])
        rows = rank_stocks([fixture('A'), fixture('B'), fixture('C'), failed], END)
        self.assertEqual({r['peer_count'] for r in rows if r['rankable']}, {3})
        self.assertIsNone(next(r for r in rows if r['symbol'] == 'FAILED')['rank'])

    def test_banks_and_insurers_never_score_cash_flow_coverage(self):
        stock = fixture(); stock['sector'] = 'Banking and Insurance'
        for report in stock['financials']['reports']:
            report.update(operating_cash_flow=-10**15, capital_expenditure=10**15)
        result = analyze_stock(stock, END)
        self.assertTrue(result['rankable'], result['issues'])
        self.assertIn('资本充足', ''.join(result['risks']))
        self.assertIn('不按经营现金流减资本开支', ''.join(result['risks']))
        self.assertEqual(len(result['score_components']), 5)
        self.assertIn('盈利覆盖未完整核验', ''.join(result['gaps']))

    def test_rank_is_per_currency_and_small_samples_keep_absolute_score(self):
        rows = rank_stocks([fixture('A'), fixture('B', annual_cash=6), fixture('C', annual_cash=2),
                            fixture('HK1', 'HKD'), fixture('HK2', 'HKD')], END)
        usd = {row['symbol']: row for row in rows if row['currency'] == 'USD'}
        self.assertEqual([usd[s]['rank'] for s in ['B', 'A', 'C']], [1, 2, 3])
        for row in rows:
            if row['currency'] == 'HKD':
                self.assertIsNone(row['rank'])
                self.assertIsNotNone(row['score'])
                self.assertFalse(row['rankable'])
                self.assertEqual(row['eligibility']['stage'], 'peer_sample')
                self.assertTrue(row['eligibility']['scored'])

    def test_same_issuer_market_has_one_deterministic_vote_and_ties_share_rank(self):
        a, b, c, duplicate = fixture('A'), fixture('B'), fixture('C'), fixture('Z')
        duplicate['issuer_id'] = a['issuer_id']
        rows = rank_stocks([duplicate, c, b, a], END)
        self.assertEqual(len(rows), 3)
        self.assertEqual({row['rank'] for row in rows}, {1})
        first = next(row for row in rows if row['symbol'] == 'A')
        self.assertEqual([p['symbol'] for p in first['share_listings']], ['A', 'Z'])
        self.assertEqual(first['peer_count'], 3)
        self.assertEqual(first['factor_basis']['peer_symbols'], ['A', 'B', 'C'])
        self.assertEqual([row['symbol'] for row in rank_stocks([a, b, duplicate, c], END)], ['A', 'B', 'C'])

    def test_unknown_issuer_falls_back_to_symbol_not_single_unknown_family(self):
        stocks = [fixture(s) for s in ['A', 'B', 'C']]
        for stock in stocks:
            stock['issuer_id'] = None
        self.assertEqual(len(rank_stocks(stocks, END)), 3)

    def test_ranks_use_latest_shared_end_and_shared_anniversary_baseline(self):
        stocks = [fixture(s) for s in ['A', 'B', 'C']]
        stocks[1]['history'] = stocks[1]['history'][:-1]
        # The shortest series ends Nov5, but A has no Nov5: shared end is Nov4.
        stocks[0]['history'] = [row for row in stocks[0]['history'] if row['date'] != '2025-11-05']
        # Nov4 2022 exists for all except C; shared baseline becomes Nov3.
        stocks[2]['history'] = [row for row in stocks[2]['history'] if row['date'] != '2022-11-04']
        stocks[0]['history'][-2]['raw_close'] = 50  # Nov4, not its latest Nov6 close.
        rows = rank_stocks(stocks, END)
        self.assertTrue(all(row['rankable'] for row in rows), [r['issues'] for r in rows])
        self.assertEqual({row['metrics']['as_of'] for row in rows}, {'2025-11-04'})
        self.assertEqual({row['metrics']['start'] for row in rows}, {'2022-11-03'})
        a = next(row for row in rows if row['symbol'] == 'A')
        self.assertAlmostEqual(a['metrics']['cash_yield_ttm'], .08)
        self.assertEqual(a['factor_basis']['end'], '2025-11-04')

    def test_missing_data_peer_is_not_in_denominator_and_no_ranking_without_common_baseline(self):
        bad = fixture('BAD'); bad['financials']['reports'] = []
        rows = rank_stocks([fixture('A'), fixture('B'), fixture('C'), bad], END)
        self.assertEqual({r['peer_count'] for r in rows if r['rankable']}, {3})
        self.assertFalse(next(r for r in rows if r['symbol'] == 'BAD')['rankable'])
        stocks = [fixture(s) for s in ['A', 'B', 'C']]
        for index, stock in enumerate(stocks):
            stock['history'] = [row for i, row in enumerate(stock['history'])
                                if not '2022-10-23' <= row['date'] <= '2022-11-06' or i % 3 != index]
        rows = rank_stocks(stocks, END)
        self.assertTrue(all(r['rank'] is None for r in rows))
        self.assertTrue(all('共同三年起点' in ''.join(r['issues']) for r in rows))

    def test_wrong_cash_currency_never_converts_or_scores(self):
        stock = fixture(); stock['dividends'][-1]['currency'] = 'HKD'
        result = analyze_stock(stock, END)
        self.assertIsNone(result['score'])
        self.assertIn('币种不一致', ''.join(result['issues']))


if __name__ == '__main__':
    unittest.main()
