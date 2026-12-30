import copy
from datetime import date, timedelta
import json
import unittest

from portfolio_correlations import build


DAY = date(2026, 11, 13)


def dates(count=230, end=DAY-timedelta(days=1)):
    result = []
    while len(result) < count:
        if end.weekday() < 5:
            result.append(end.isoformat())
        end -= timedelta(days=1)
    return list(reversed(result))


def research(symbol, sign=1, *, currency='USD', constant=False, days=None):
    days = days or dates()
    value, history = 100.0, []
    for index, day in enumerate(days):
        if index:
            value *= 1+(0 if constant else sign*(.01 if index % 2 else -.007))
        history.append(dict(date=day, adjusted_close=value))
    return dict(symbol=symbol, currency=currency, history=history, history_meta=dict(
        source='Yahoo verified fixture', source_url='https://query1.finance.yahoo.com/v8/finance/chart/'+symbol,
        currency=currency, as_of=days[-1], adjustment='cash_and_split_adjusted'))


def state(*symbols, currency='USD'):
    return dict(as_of=DAY.isoformat(), positions=[dict(id=s, symbol=s, currency=currency,
                asset_class='equity', include_allocation=True, base_value=100) for s in symbols])


class CorrelationTests(unittest.TestCase):
    def test_known_positive_and_negative_pair_returns(self):
        s = state('A', 'B', 'C')
        source = {s: research(s, -1 if s == 'C' else 1) for s in ('A', 'B', 'C')}
        result = build(s, source)
        values = {tuple(p['symbols']): p['value'] for p in result['pairs']}
        self.assertAlmostEqual(values[('A', 'B')], 1)
        self.assertAlmostEqual(values[('A', 'C')], -1)
        self.assertEqual(result['pairs'][0]['observations'], 229)
        self.assertEqual(result['pairs'][0]['start'], dates()[0])
        self.assertEqual(result['pairs'][0]['end'], dates()[-1])

    def test_constant_returns_do_not_report_zero_correlation(self):
        result = build(state('A', 'B'), {'A': research('A'), 'B': research('B', constant=True)})
        self.assertIsNone(result['pairs'][0]['value'])
        self.assertIn('方差', result['pairs'][0]['reason'])

    def test_wrong_identity_missing_adjustment_and_raw_series_are_excluded(self):
        for change in (dict(symbol='WRONG'), dict(currency='HKD'), dict(history=[]),
                       dict(history=[dict(date=d, raw_close=100) for d in dates()])):
            source = research('B')
            source.update(change)
            result = build(state('A', 'B'), {'A': research('A'), 'B': source})
            self.assertEqual(result['coverage']['calculated_pairs'], 0)
            self.assertTrue(result['excluded'])
        source = research('B')
        source['history_meta'].pop('adjustment')
        self.assertEqual(build(state('A', 'B'), {'A': research('A'), 'B': source})['status'], 'missing')

    def test_other_currency_provider_or_raw_tencent_source_not_mixed(self):
        source = {'A': research('A'), 'B': research('B', currency='HKD')}
        s = state('A', 'B'); s['positions'][1]['currency'] = 'HKD'
        pair = build(s, source)['pairs'][0]
        self.assertIsNone(pair['value'])
        source['B'] = research('B'); source['B']['history_meta']['source'] = 'Other provider'
        self.assertIsNone(build(state('A', 'B'), source)['pairs'][0]['value'])
        source['B']['history_meta']['source_url'] = 'https://web.ifzq.gtimg.cn/appstock/app/fqkline/get'
        self.assertTrue(build(state('A', 'B'), source)['excluded'])

    def test_at_least_201_prices_and_200_matching_intervals(self):
        short = research('B', days=dates(200))
        result = build(state('A', 'B'), {'A': research('A'), 'B': short})
        self.assertEqual(result['coverage']['calculated_pairs'], 0)
        source = research('B')
        # Same endpoint dates do not imply matching holding periods.
        source['history'] = source['history'][::2]
        source['history_meta']['as_of'] = source['history'][-1]['date']
        self.assertTrue(build(state('A', 'B'), {'A': research('A'), 'B': source})['excluded'])

    def test_return_intervals_align_by_both_start_and_end(self):
        a = research('A', days=dates(410))
        b = research('B', days=dates(410)[::2])
        pair = build(state('A', 'B'), {'A': a, 'B': b})['pairs'][0]
        self.assertEqual(pair['observations'], 0)
        self.assertIsNone(pair['value'])

    def test_stale_history_large_gap_duplicates_and_future_are_rejected(self):
        sources = []
        sources.append(research('B', days=dates(end=DAY-timedelta(days=11))))
        gap = research('B', days=dates(270)); gap['history'] = gap['history'][:100]+gap['history'][120:]; sources.append(gap)
        duplicate = research('B'); duplicate['history'].append(dict(duplicate['history'][-1])); sources.append(duplicate)
        future = research('B'); future['history'][-1]['date'] = (DAY+timedelta(days=1)).isoformat(); sources.append(future)
        for source in sources:
            with self.subTest(source=source['history'][-1]):
                result = build(state('A', 'B'), {'A': research('A'), 'B': source})
                self.assertTrue(result['excluded'])
                self.assertEqual(result['coverage']['calculated_pairs'], 0)

    def test_disjoint_recent_histories_have_no_eligible_pair(self):
        b = research('B', days=dates(230, end=DAY-timedelta(days=400)))
        result = build(state('A', 'B'), {'A': research('A'), 'B': b})
        self.assertEqual(result['status'], 'missing')
        self.assertIn('尚无', result['reason'])

    def test_no_mutation_and_duplicate_account_positions_only_count_once(self):
        s = state('A', 'B'); s['positions'].append(dict(s['positions'][0], id='another account'))
        source = {'A': research('A'), 'B': research('B')}
        before = copy.deepcopy((s, source))
        result = build(s, source)
        self.assertEqual(result['coverage']['instruments'], 2)
        self.assertEqual(result['coverage']['calculated_pairs'], 1)
        self.assertEqual((s, source), before)
        json.dumps(result, allow_nan=False)


if __name__ == '__main__':
    unittest.main()
