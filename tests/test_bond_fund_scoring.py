import copy
import math
import unittest
from datetime import date, timedelta

import bond_fund_scoring as scoring
from bond_fund_scoring import METHOD, WEIGHTS_BY_CATEGORY, analyze_fund, rank_funds


END = date(2025, 11, 6)


def fixture(code="000001", growth=.0001, years=1, end=END, category="short_bond"):
    # Weekday NAVs also exercise weekend handling and actual calendar windows.
    start = end - timedelta(days=365 * years + 15)
    rows, day, nav = [], start, 1.0
    while day <= end:
        if day.weekday() < 5:
            nav *= 1 + growth + .00005 * math.sin(len(rows))
            rows.append(dict(date=day.isoformat(), nav=nav, cash_dividend=0))
        day += timedelta(days=1)
    return dict(code=code, name="测试纯债", category=category,
                classification_verified=True, currency="CNY",
                adjustment_verified=True, nav_history=rows)


class BondFundScoringTests(unittest.TestCase):
    def test_one_year_return_and_metrics_have_actual_calendar_window(self):
        fund = fixture()
        result = analyze_fund(fund, END)
        self.assertTrue(result["rankable"])
        m = result["metrics"]
        self.assertEqual(m["as_of"], END.isoformat())
        self.assertGreaterEqual(m["sample_count"], 250)
        self.assertLessEqual(date.fromisoformat(m["window_start"]), END.replace(year=2024))
        base = next(x for x in fund["nav_history"] if x["date"] == m["window_start"])
        self.assertAlmostEqual(m["return_1y"], fund["nav_history"][-1]["nav"] / base["nav"] - 1)
        self.assertEqual(m["max_drawdown"], 0)
        self.assertEqual(m["recovery_days"], 0)
        self.assertEqual(m["positive_rolling_ratio"], 1)
        self.assertIsNone(m["return_3y"])
        self.assertIsNone(result["quality_score"])

    def test_cash_dividend_reinvestment_not_unit_or_cumulative_nav_ratio(self):
        original = fixture(growth=0)
        fund = copy.deepcopy(original)
        # A 20% cash distribution causes the NAV to drop without an investor loss.
        index = len(fund["nav_history"]) // 2
        dividend = original["nav_history"][index]["nav"] * .2
        for row in fund["nav_history"][index:]:
            row["nav"] *= .8
        fund["nav_history"][index]["cash_dividend"] = dividend
        result = analyze_fund(fund, END)
        baseline = analyze_fund(original, END)
        self.assertTrue(result["rankable"])
        self.assertAlmostEqual(result["metrics"]["return_1y"], baseline["metrics"]["return_1y"])
        self.assertAlmostEqual(result["metrics"]["max_drawdown"], baseline["metrics"]["max_drawdown"])

    def test_drawdown_uses_window_initial_high_and_detects_unrecovered_loss(self):
        fund = fixture(growth=0)
        for row in fund["nav_history"]:
            row["nav"] = 1.0
        fund["nav_history"][-2]["nav"] = .99
        fund["nav_history"][-1]["nav"] = .98
        result = analyze_fund(fund, END)
        self.assertTrue(result["rankable"])
        self.assertAlmostEqual(result["metrics"]["max_drawdown"], .02)
        self.assertTrue(result["metrics"]["drawdown_ongoing"])
        self.assertIsNone(result["metrics"]["recovery_days"])
        self.assertEqual(result["metrics"]["underwater_days"], 2)

    def test_recovery_days_are_peak_to_recovery_calendar_days(self):
        fund = fixture(growth=0)
        for row in fund["nav_history"]:
            row["nav"] = 1.0
        fund["nav_history"][-3]["nav"] = .98
        fund["nav_history"][-2]["nav"] = .99
        result = analyze_fund(fund, END)
        self.assertFalse(result["metrics"]["drawdown_ongoing"])
        self.assertEqual(result["metrics"]["recovery_days"], 3)

    def test_three_year_return_is_total_not_annualized(self):
        result = analyze_fund(fixture(years=3), END)
        self.assertTrue(result["rankable"])
        self.assertGreater(result["metrics"]["return_3y"], result["metrics"]["return_1y"] * 2.5)

    def test_split_unknown_dividend_and_conflicting_duplicate_are_unranked(self):
        variants = []
        split = fixture(); split["nav_history"][-1]["split_factor"] = 2; variants.append(split)
        unknown = fixture(); unknown["adjustment_verified"] = False; variants.append(unknown)
        event = fixture(); event["nav_history"][-1]["event_verified"] = False; variants.append(event)
        conflict = fixture(); conflict["nav_history"].append(dict(conflict["nav_history"][-1], nav=2)); variants.append(conflict)
        for fund in variants:
            with self.subTest(fund=fund.get("adjustment_verified")):
                result = analyze_fund(fund, END)
                self.assertFalse(result["rankable"])
                self.assertTrue(result["rank_issues"])
                self.assertIsNone(result["score"])

    def test_bad_currency_unverified_classification_and_provider_error_are_excluded(self):
        for override in (dict(currency="USD"), dict(classification_verified=False),
                         dict(category="unknown"), dict(history_error="本次更新失败")):
            fund = fixture(); fund.update(override)
            self.assertFalse(analyze_fund(fund, END)["rankable"])

    def test_sparse_missing_year_and_nan_data_cannot_be_ranked(self):
        sparse = fixture(); sparse["nav_history"] = sparse["nav_history"][::2]
        gap = fixture(); gap["nav_history"] = gap["nav_history"][:50] + gap["nav_history"][70:]
        short = fixture(); short["nav_history"] = short["nav_history"][-240:]
        nan = fixture(); nan["nav_history"][-1]["nav"] = float("nan")
        zero = fixture(); zero["nav_history"][-1]["nav"] = 0
        for fund in (sparse, gap, short, nan, zero):
            self.assertFalse(analyze_fund(fund, END)["rankable"])

    def test_extreme_unexplained_nav_drop_is_not_a_bad_score_but_a_data_gap(self):
        fund = fixture(); fund["nav_history"][-1]["nav"] *= .8
        result = analyze_fund(fund, END)
        self.assertFalse(result["rankable"])
        self.assertIn("异常", "".join(result["rank_issues"]))

    def test_historical_cutoff_never_uses_later_observations(self):
        fund = fixture(years=3)
        cutoff = END - timedelta(days=60)
        before = analyze_fund(fund, cutoff)
        for row in fund["nav_history"]:
            if date.fromisoformat(row["date"]) > cutoff:
                row["nav"] *= 100
        after = analyze_fund(fund, cutoff)
        self.assertEqual(before["metrics"], after["metrics"])
        self.assertEqual(before["rankable"], after["rankable"])

    def test_rank_comparison_common_date_ignores_stale_fund_and_keeps_categories_separate(self):
        funds = [fixture("000001", growth=.0001),
                 fixture("000002", growth=.0002, end=END - timedelta(days=1)),
                 fixture("000003", growth=.0003),
                 fixture("000004", growth=.0004, end=END - timedelta(days=30)),
                 fixture("000005", category="intermediate_bond")]
        result = {x["code"]: x for x in rank_funds(funds, END)}
        for code in ("000001", "000002", "000003"):
            self.assertEqual(result[code]["metrics"]["as_of"], "2025-11-05")
            self.assertEqual(result[code]["peer_count"], 3)
            self.assertIsNotNone(result[code]["rank"])
        self.assertIsNone(result["000004"]["rank"])
        self.assertIsNone(result["000005"]["rank"])
        self.assertIn("至少", "".join(result["000005"]["rank_issues"]))

    def test_updated_failure_not_in_peer_percentiles(self):
        funds = [fixture(str(i), growth=.0001 * i) for i in range(1, 5)]
        funds[-1]["history_error"] = "更新失败"
        result = rank_funds(funds, END)
        self.assertEqual(sum(x["score"] is not None for x in result), 3)
        self.assertEqual(next(x for x in result if x["code"] == "4")["peer_count"], 0)

    def test_missing_anniversary_nav_uses_common_start_for_all_peers(self):
        funds = [fixture(str(i), growth=.0001 * i) for i in range(1, 4)]
        anniversary = END.replace(year=END.year - 1).isoformat()
        funds[1]["nav_history"] = [p for p in funds[1]["nav_history"] if p["date"] != anniversary]
        result = rank_funds(funds, END)
        self.assertEqual(len({x["metrics"]["window_start"] for x in result}), 1)
        self.assertEqual(result[0]["metrics"]["window_start"], "2024-11-05")
        self.assertTrue(all(x["rank"] is not None for x in result))

    def test_ties_are_equal_and_no_zero_volatility_division(self):
        funds = [fixture(str(i), growth=0) for i in range(3)]
        for fund in funds:
            for row in fund["nav_history"]:
                row["nav"] = 1
        before = copy.deepcopy(funds)
        result = rank_funds(funds, END)
        self.assertEqual(funds, before)
        self.assertEqual([x["rank"] for x in result], [1, 1, 1])
        self.assertEqual([x["score"] for x in result], [50, 50, 50])
        self.assertEqual(result[0]["metrics"]["risk_adjusted_return"], 0)
        self.assertEqual(len(result[0]["score_breakdown"]), 5)
        self.assertEqual(sum(x["weight"] for x in result[0]["score_breakdown"]), 100)

    def test_small_pool_does_not_invent_a_ranking(self):
        result = rank_funds([fixture("1"), fixture("2")], END)
        self.assertTrue(all(x["score"] is None and x["rank"] is None for x in result))

    def test_selected_three_and_five_year_windows_have_true_lengths_and_annualization(self):
        fund = fixture(years=5)
        for years in (1, 3, 5):
            with self.subTest(years=years):
                result = analyze_fund(fund, END, window_years=years)
                m = result['metrics']
                self.assertTrue(result['rankable'], result['rank_issues'])
                self.assertEqual(m['window_years'], years)
                self.assertTrue(m['window_complete'])
                self.assertGreaterEqual(m['sample_count'], years * 200)
                self.assertGreaterEqual(m['window_calendar_days'], years * 365)
                self.assertAlmostEqual(m['window_return'], m[f'return_{years}y'])
                self.assertAlmostEqual(m['window_max_drawdown'], m[f'max_drawdown_{years}y'])
                self.assertAlmostEqual(m['window_volatility'], m[f'volatility_{years}y'])
                expected = (1 + m['window_return']) ** (365.25 / m['window_calendar_days']) - 1
                self.assertAlmostEqual(m['window_annualized_return'], expected)
                self.assertEqual(result['model_version'], f'bond-history-v3:{years}y')
                self.assertEqual(result['eligibility']['status'], 'eligible')
        self.assertEqual(METHOD['version'], 'bond-history-v3')

    def test_short_history_is_not_substituted_for_selected_long_window(self):
        for years in (3, 5):
            result = analyze_fund(fixture(years=1), END, window_years=years)
            m = result['metrics']
            self.assertFalse(result['rankable'])
            self.assertIsNotNone(m['return_1y'])
            self.assertIsNone(m[f'return_{years}y'])
            self.assertIsNone(m[f'annualized_{years}y'])
            self.assertIsNone(m['window_return'])
            self.assertIsNone(m['window_max_drawdown'])
            self.assertIsNone(m['window_volatility'])
            self.assertFalse(m['window_complete'])
            self.assertIn(f'未满{years}年', ''.join(result['rank_issues']))
            self.assertEqual(result['eligibility']['stage'], 'history')

    def test_one_year_risk_fields_do_not_change_meaning_in_long_window(self):
        fund = fixture(years=5)
        drop = END - timedelta(days=700)
        for point in fund['nav_history']:
            if date.fromisoformat(point['date']) >= drop:
                point['nav'] *= .92
        result = analyze_fund(fund, END, window_years=3)
        m = result['metrics']
        self.assertTrue(result['rankable'])
        self.assertAlmostEqual(m['max_drawdown'], 0)
        self.assertGreater(m['window_max_drawdown'], .079)
        self.assertAlmostEqual(m['window_max_drawdown'], m['max_drawdown_3y'])
        self.assertEqual(m['max_drawdown'], m['max_drawdown_1y'])
        self.assertEqual(m['volatility'], m['volatility_1y'])
        self.assertLess(m['window_positive_rolling_ratio'], m['positive_rolling_ratio'])

    def test_long_window_ranking_uses_common_endpoints_and_freezes_factor_basis(self):
        for years in (3, 5):
            funds = [fixture(str(i), years=5, growth=.0001 * i) for i in range(1, 4)]
            target = END.replace(year=END.year-years).isoformat()
            funds[1]['nav_history'] = [p for p in funds[1]['nav_history'] if p['date'] != target]
            before = copy.deepcopy(funds)
            result = rank_funds(funds, END, window_years=years)
            self.assertEqual(funds, before)
            self.assertTrue(all(x['rank'] is not None for x in result))
            self.assertEqual(len({x['metrics']['window_start'] for x in result}), 1)
            self.assertEqual(len({x['metrics']['window_end'] for x in result}), 1)
            for row in result:
                basis = row['factor_basis']
                self.assertEqual(basis['peer_codes'], ['1', '2', '3'])
                self.assertEqual(basis['peer_count'], 3)
                self.assertEqual(basis['window_years'], years)
                self.assertEqual(basis['start'], row['metrics']['window_start'])
                self.assertEqual(basis['weights'], METHOD['weights'])
                self.assertEqual(row['eligibility']['status'], 'ranked')
                for factor in row['score_breakdown']:
                    self.assertEqual(factor['window_years'], years)
                    self.assertEqual(factor['value'], row['metrics'][factor['metric_key']])
            result[0]['factor_basis']['peer_codes'].append('mutated')
            self.assertEqual(result[1]['factor_basis']['peer_codes'], ['1', '2', '3'])

    def test_fixed_plus_is_a_separate_peer_pool_and_bond_index_observes_without_score(self):
        funds = [fixture(str(i), years=3, category='fixed_plus', growth=.0001 * i) for i in range(1, 4)]
        funds += [fixture('short', years=3), fixture('index', years=3, category='bond_index')]
        result = {x['code']: x for x in rank_funds(funds, END, window_years=3)}
        for code in ('1', '2', '3'):
            self.assertEqual(result[code]['peer_count'], 3)
            self.assertIsNotNone(result[code]['score'])
            self.assertEqual(result[code]['factor_basis']['category'], 'fixed_plus')
            self.assertEqual(result[code]['factor_basis']['peer_codes'], ['1', '2', '3'])
        self.assertIsNone(result['short']['score'])
        index = result['index']
        self.assertIsNotNone(index['metrics']['return_3y'])
        self.assertTrue(index['metrics']['window_complete'])
        self.assertIsNone(index['score'])
        self.assertIsNone(index['rank'])
        self.assertFalse(index['rankable'])
        self.assertEqual(index['eligibility']['status'], 'observation')
        self.assertIn('跟踪误差', ''.join(index['rank_issues']))

    def test_complete_calendar_year_returns_exclude_current_and_inception_partial_year(self):
        fund = fixture(years=5)
        m = analyze_fund(fund, END, window_years=5)['metrics']
        yearly = m['yearly_returns']
        self.assertEqual([x['year'] for x in yearly], [2024, 2023, 2022, 2021])
        for point in yearly:
            self.assertGreaterEqual(point['sample_count'], 200)
            self.assertLess(date.fromisoformat(point['start']), date(point['year'], 1, 1))
            self.assertGreaterEqual(date.fromisoformat(point['end']), date(point['year'], 12, 17))
            history = {x['date']: x['nav'] for x in fund['nav_history']}
            self.assertAlmostEqual(point['return'], history[point['end']] / history[point['start']] - 1)
        sparse = copy.deepcopy(fund)
        sparse['nav_history'] = [x for i, x in enumerate(sparse['nav_history'])
                                 if date.fromisoformat(x['date']).year != 2023 or i % 2 == 0]
        years = {x['year'] for x in analyze_fund(sparse, END)['metrics']['yearly_returns']}
        self.assertNotIn(2023, years)

    def test_long_windows_and_calendar_years_use_cash_dividend_reinvestment(self):
        original = fixture(years=5)
        fund = copy.deepcopy(original)
        index = len(fund['nav_history']) // 2
        cash = original['nav_history'][index]['nav'] * .2
        for point in fund['nav_history'][index:]:
            point['nav'] *= .8
        fund['nav_history'][index]['cash_dividend'] = cash
        m = analyze_fund(fund, END, window_years=5)['metrics']
        baseline = analyze_fund(original, END, window_years=5)['metrics']
        for key in ('return_1y', 'return_3y', 'return_5y', 'annualized_3y', 'annualized_5y',
                    'max_drawdown_3y', 'max_drawdown_5y', 'window_return'):
            self.assertAlmostEqual(m[key], baseline[key], msg=key)
        for observed, expected in zip(m['yearly_returns'], baseline['yearly_returns']):
            self.assertEqual(observed['year'], expected['year'])
            self.assertAlmostEqual(observed['return'], expected['return'])

    def test_sparse_long_window_and_future_observations_do_not_silently_rank(self):
        fund = fixture(years=5)
        fund['nav_history'] = fund['nav_history'][:200] + fund['nav_history'][225:]
        result = analyze_fund(fund, END, window_years=5)
        self.assertFalse(result['rankable'])
        self.assertIsNotNone(result['metrics']['return_1y'])
        self.assertIsNone(result['metrics']['return_5y'])
        self.assertIn('间隔', ''.join(result['rank_issues']))
        future = fixture(years=5)
        future['nav_history'].append(dict(date='2999-01-01', nav=1, cash_dividend=0))
        self.assertFalse(analyze_fund(future, END, window_years=5)['rankable'])

    def test_invalid_scoring_windows_are_rejected_in_both_public_interfaces(self):
        for value in (0, 2, 4, 6, True, 3.1, 'all', None):
            with self.subTest(window=value):
                with self.assertRaises(ValueError):
                    analyze_fund(fixture(), END, window_years=value)
                with self.assertRaises(ValueError):
                    rank_funds([], END, window_years=value)

    def test_dense_years_do_not_compensate_for_one_sparse_anniversary_segment(self):
        fund = fixture(years=3)
        start = END.replace(year=END.year-3) - timedelta(days=10)
        sparse_start = END.replace(year=END.year-2)
        sparse_end = END.replace(year=END.year-1)
        rows, day = [], start
        while day <= END:
            # Other years contain a NAV every calendar day; the middle year
            # only publishes weekly. Total count and 14-day gap gates pass.
            if not sparse_start < day <= sparse_end or day.weekday() == 0:
                rows.append(dict(date=day.isoformat(), nav=1.0, cash_dividend=0))
            day += timedelta(days=1)
        fund['nav_history'] = rows
        selected = [x for x in rows if x['date'] >= END.replace(year=END.year-3).isoformat()]
        self.assertGreaterEqual(len(selected), 600)
        self.assertTrue(all((date.fromisoformat(b['date'])-date.fromisoformat(a['date'])).days <= 14
                            for a, b in zip(selected, selected[1:])))
        self.assertTrue(analyze_fund(fund, END)['rankable'])
        result = analyze_fund(fund, END, window_years=3)
        self.assertFalse(result['rankable'])
        self.assertIsNone(result['metrics']['return_3y'])
        self.assertIn('周年段', ''.join(result['rank_issues']))
        self.assertEqual(result['eligibility']['stage'], 'history')

    def test_old_dated_unverified_event_only_blocks_windows_that_cover_it(self):
        fund = fixture(years=5)
        fund['history_issues'] = ['2021-06-01 分红或份额折算需核验']
        fund['adjustment_verified'] = False
        fund['dividend_adjustment_verified'] = False
        short = analyze_fund(fund, END)
        medium = analyze_fund(fund, END, window_years=3)
        long = analyze_fund(fund, END, window_years=5)
        self.assertTrue(short['rankable'], short['rank_issues'])
        self.assertTrue(medium['rankable'], medium['rank_issues'])
        self.assertIsNotNone(medium['metrics']['return_3y'])
        self.assertFalse(long['rankable'])
        self.assertIsNone(long['metrics']['return_5y'])
        self.assertIsNone(long['metrics']['max_drawdown_5y'])
        self.assertIsNone(long['metrics']['volatility_5y'])
        self.assertIsNone(long['metrics']['window_return'])
        self.assertNotIn(2021, {x['year'] for x in long['metrics']['yearly_returns']})
        peers = [fund, fixture('2', years=5), fixture('3', years=5)]
        self.assertTrue(all(x['score'] is not None for x in rank_funds(peers, END, window_years=3)))

    def test_recent_unverified_event_never_exposes_zero_dividend_based_window_metrics(self):
        fund = fixture(years=5)
        day = fund['nav_history'][-20]['date']
        fund['history_issues'] = [day + ' 分红金额未核验']
        fund['adjustment_verified'] = False
        fund['nav_history'][-20]['event_verified'] = False
        fund['nav_history'][-20]['cash_dividend'] = 0
        result = analyze_fund(fund, END)
        self.assertFalse(result['rankable'])
        for period in (1, 3, 5):
            for key in (f'return_{period}y', f'annualized_{period}y',
                        f'max_drawdown_{period}y', f'volatility_{period}y'):
                self.assertIsNone(result['metrics'][key], key)
        for key in ('max_drawdown', 'volatility', 'risk_adjusted_return',
                    'window_return', 'window_max_drawdown', 'window_volatility'):
            self.assertIsNone(result['metrics'][key], key)
        self.assertEqual(result['metrics']['windows'], {})
        self.assertEqual(result['eligibility']['stage'], 'data_quality')

    def test_point_level_split_and_extreme_jump_are_scoped_to_their_event_dates(self):
        for variant in ('split', 'jump', 'unverified'):
            fund = fixture(years=5)
            event = next(i for i, p in enumerate(fund['nav_history']) if p['date'] >= '2021-06-01')
            if variant == 'split':
                fund['nav_history'][event]['split_factor'] = 2
            elif variant == 'unverified':
                fund['nav_history'][event]['event_verified'] = False
            else:
                for point in fund['nav_history'][event:]:
                    point['nav'] *= .5
            with self.subTest(variant=variant):
                short = analyze_fund(fund, END, window_years=3)
                long = analyze_fund(fund, END, window_years=5)
                self.assertTrue(short['rankable'], short['rank_issues'])
                self.assertIsNone(long['metrics']['return_5y'])
                self.assertFalse(long['rankable'])
                self.assertIn('待核验', ''.join(long['rank_issues']))

    def test_undated_quality_failures_leave_all_window_returns_unknown(self):
        for override in ({'history_issues': ['分红口径待核验']},
                         {'adjustment_verified': False},
                         {'history_error': 'provider offline'}):
            fund = fixture(years=5)
            fund.update(override)
            with self.subTest(override=override):
                result = analyze_fund(fund, END)
                self.assertFalse(result['rankable'])
                self.assertIsNone(result['metrics']['return_1y'])
                self.assertIsNone(result['metrics']['return_3y'])
                self.assertIsNone(result['metrics']['return_5y'])
                self.assertEqual(result['metrics']['yearly_returns'], [])

    def test_historical_cutoff_ignores_later_dated_quality_issues(self):
        fund = fixture(years=5)
        cutoff = END.replace(year=END.year-1)
        fund['history_issues'] = [END.isoformat() + ' 分红口径待核验']
        fund['adjustment_verified'] = False
        historical = analyze_fund(fund, cutoff, window_years=3)
        self.assertTrue(historical['rankable'], historical['rank_issues'])
        self.assertIsNotNone(historical['metrics']['return_3y'])
        self.assertFalse(analyze_fund(fund, END, window_years=3)['rankable'])

    def test_v3_category_weights_are_distinct_complete_and_have_no_duplicate_return_factor(self):
        expected = {
            'short_bond': dict(annualized_return=20, max_drawdown=35, volatility=20,
                               max_underwater_days=15, quarter_consistency=10),
            'intermediate_bond': dict(annualized_return=30, max_drawdown=30, volatility=15,
                                      max_underwater_days=15, quarter_consistency=10),
            'fixed_plus': dict(calmar=30, max_drawdown=25, volatility=15,
                               max_underwater_days=15, quarter_consistency=15),
            'bond_index': {},
        }
        self.assertEqual(WEIGHTS_BY_CATEGORY, expected)
        self.assertEqual(METHOD['category_weights'], expected)
        self.assertEqual(METHOD['weights_by_category'], expected)
        for category in ('short_bond', 'intermediate_bond', 'fixed_plus'):
            peers = [fixture(str(i), years=3, category=category, growth=.0001*i) for i in range(1, 4)]
            for row in rank_funds(peers, END, window_years=3):
                parts = {x['key']: x for x in row['score_breakdown']}
                self.assertEqual(len(parts), 5)
                self.assertEqual({key: value['weight'] for key, value in parts.items()}, expected[category])
                self.assertEqual(sum(x['weight'] for x in parts.values()), 100)
                self.assertNotIn('risk_adjusted_return', parts)
                self.assertNotIn('positive_rolling_ratio', parts)
                self.assertEqual(row['factor_basis']['weights'], expected[category])
                self.assertEqual(row['factor_basis']['quarter_peer_codes'], ['1', '2', '3'])
                if category == 'fixed_plus':
                    self.assertNotIn('annualized_return', parts)
                    self.assertEqual(parts['calmar']['value'], row['metrics']['window_annualized_return'] /
                                     max(row['metrics']['window_max_drawdown'], .001))
                else:
                    self.assertNotIn('calmar', parts)

    def test_quarter_endpoints_are_the_intersection_and_not_each_funds_own_dates(self):
        peers = [fixture(str(i), growth=.0001*i) for i in range(1, 4)]
        peers[1]['nav_history'] = [x for x in peers[1]['nav_history']
                                   if x['date'] not in ('2025-03-31', '2025-06-30')]
        result = rank_funds(peers, END)
        all_dates = []
        by_code = {x['code']: x for x in peers}
        for row in result:
            self.assertIsNotNone(row['score'], row['rank_issues'])
            quarters = row['metrics']['window_quarters']
            self.assertEqual(row['metrics']['window_quarter_count'], 3)
            q2 = next(x for x in quarters if x['label'] == '2025Q2')
            self.assertEqual(q2['start'], '2025-03-28')
            self.assertEqual(q2['end'], '2025-06-27')
            raw = {x['date']: x['nav'] for x in by_code[row['code']]['nav_history']}
            self.assertAlmostEqual(q2['total_return'], raw[q2['end']] / raw[q2['start']] - 1)
            self.assertGreaterEqual(q2['sample_count'], 50)
            self.assertNotIn('2025Q4', {x['label'] for x in quarters})
            all_dates.append([(q['label'], q['start'], q['end']) for q in quarters])
        self.assertEqual(all_dates[0], all_dates[1])
        self.assertEqual(all_dates[1], all_dates[2])

    def test_quarter_rank_percentiles_use_reinvested_returns_and_ties_are_equal(self):
        peers = [fixture(str(i)) for i in range(3)]
        original = copy.deepcopy(peers[0])
        dividend = next(i for i, p in enumerate(peers[0]['nav_history']) if p['date'] >= '2025-05-01')
        cash = peers[0]['nav_history'][dividend]['nav'] * .2
        for point in peers[0]['nav_history'][dividend:]:
            point['nav'] *= .8
        peers[0]['nav_history'][dividend]['cash_dividend'] = cash
        result = rank_funds(peers, END)
        self.assertEqual([x['rank'] for x in result], [1, 1, 1])
        self.assertTrue(all(x['metrics']['window_quarter_consistency'] == 50 for x in result))
        q = next(x for x in result[0]['metrics']['window_quarters'] if x['label'] == '2025Q2')
        raw = {x['date']: x['nav'] for x in original['nav_history']}
        self.assertAlmostEqual(q['total_return'], raw[q['end']] / raw[q['start']] - 1)

    def test_quarter_consistency_does_not_mix_selected_windows_or_incomplete_quarters(self):
        peers = [fixture(str(i), years=5) for i in range(3)]
        counts = []
        for years in (1, 3, 5):
            result = rank_funds(peers, END, window_years=years)
            first = result[0]
            quarters = first['metrics']['window_quarters']
            counts.append(len(quarters))
            self.assertIsNotNone(first['score'])
            for quarter in quarters:
                self.assertGreaterEqual(quarter['start'], first['metrics']['window_start'])
                self.assertLessEqual(quarter['calendar_end'], END.isoformat())
                self.assertLessEqual(quarter['end'], first['metrics']['as_of'])
                self.assertNotEqual(quarter['label'], '2025Q4')
            self.assertEqual(first['factor_basis']['quarters'],
                             [{k: v for k, v in q.items() if k not in ('total_return', 'sample_count', 'percentile')}
                              for q in quarters])
            component = next(x for x in first['score_breakdown'] if x['key'] == 'quarter_consistency')
            self.assertEqual(component['metric_key'], 'window_quarter_consistency')
            self.assertEqual(component['window_years'], years)
        self.assertLess(counts[0], counts[1])
        self.assertLess(counts[1], counts[2])

    def test_one_sparse_peer_quarter_is_removed_for_every_peer_without_automatic_reweighting(self):
        peers = [fixture(str(i), growth=.0001*i) for i in range(1, 4)]
        rows, offsets = [], {}
        for point in peers[1]['nav_history']:
            dt = date.fromisoformat(point['date'])
            quarter = (dt.month-1)//3+1
            if dt.year == 2025 and quarter in (1, 2):
                position = offsets.get(quarter, 0)
                offsets[quarter] = position + 1
                if position < 60 and position % 3 == 0:
                    continue
            rows.append(point)
        peers[1]['nav_history'] = rows
        self.assertTrue(analyze_fund(peers[1], END)['rankable'])  # Annual density remains valid.
        result = rank_funds(peers, END)
        for row in result:
            self.assertIsNone(row['score'])
            self.assertEqual(row['score_breakdown'], [])
            self.assertEqual(row['metrics']['window_quarter_count'], 1)
            self.assertIsNone(row['metrics']['window_quarter_consistency'])
            self.assertEqual(row['metrics']['window_quarters'][0]['label'], '2025Q3')
            self.assertIn('未按缺失因子调权', ''.join(row['rank_issues']))
            self.assertEqual(row['eligibility']['stage'], 'performance')

    def test_unrecovered_drawdown_duration_is_positive_and_used_as_a_factor(self):
        peers = [fixture(str(i), years=3) for i in range(3)]
        for point in peers[0]['nav_history']:
            if point['date'] >= '2024-01-01':
                point['nav'] *= .92
        result = {x['code']: x for x in rank_funds(peers, END, window_years=3)}
        row = result['0']
        self.assertTrue(row['metrics']['window_drawdown_ongoing'])
        self.assertIsNone(row['metrics']['window_recovery_days'])
        self.assertGreater(row['metrics']['window_max_underwater_days'], 600)
        component = next(x for x in row['score_breakdown'] if x['key'] == 'max_underwater_days')
        self.assertEqual(component['value'], row['metrics']['window_max_underwater_days'])
        self.assertEqual(component['percentile'], 0)

    def test_weekend_gap_between_new_highs_is_not_an_underwater_period(self):
        rows = [(date.fromisoformat(day), price, 0) for day, price in
                [('2025-01-03', 100), ('2025-01-06', 101), ('2025-01-07', 100),
                 ('2025-01-08', 102), ('2025-01-10', 103), ('2025-01-13', 104)]]
        result = scoring._drawdown(rows, [x[1] for x in rows])
        self.assertEqual(result['max_underwater_days'], 2)
        self.assertEqual(result['recovery_days'], 2)

    def test_quarter_consistency_mean_is_not_ranked_a_second_time(self):
        peers = [fixture(str(i)) for i in range(3)]
        growths = ((.0003, .0002, .0002), (.0002, .0003, .0001), (.0001, .0001, .0003))
        for fund, rates in zip(peers, growths):
            nav = 1.0
            for point in fund['nav_history']:
                day = date.fromisoformat(point['date'])
                quarter = (day.month-1)//3 + 1
                nav *= 1 + (rates[quarter-1] if day.year == 2025 and quarter <= 3 else .0001)
                point['nav'] = nav
        result = {x['code']: x for x in rank_funds(peers, END)}
        for code, expected in (('0', 200/3), ('1', 50), ('2', 100/3)):
            row = result[code]
            self.assertAlmostEqual(row['metrics']['window_quarter_consistency'], expected)
            part = next(x for x in row['score_breakdown'] if x['key'] == 'quarter_consistency')
            self.assertAlmostEqual(part['value'], expected)
            self.assertAlmostEqual(part['percentile'], expected, places=2)
            self.assertAlmostEqual(part['points'], expected * part['weight'] / 100, places=3)

    def test_completed_quarters_stop_at_common_nav_day_not_later_request_date(self):
        common = date(2025, 9, 29)
        peers = [fixture(str(i), end=common, growth=.0001*i) for i in range(1, 4)]
        result = rank_funds(peers, as_of=date(2025, 10, 1))
        for row in result:
            self.assertIsNotNone(row['score'], row['rank_issues'])
            self.assertEqual(row['metrics']['as_of'], common.isoformat())
            self.assertEqual(row['metrics']['window_quarter_count'], 3)
            quarters = row['metrics']['window_quarters']
            self.assertNotIn('2025Q3', {q['label'] for q in quarters})
            self.assertTrue(all(q['calendar_end'] <= common.isoformat() for q in quarters))
            part = next(x for x in row['score_breakdown'] if x['key'] == 'max_underwater_days')
            self.assertEqual(part['label'], '回撤持续天数')


if __name__ == "__main__":
    unittest.main()
