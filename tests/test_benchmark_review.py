"""Synthetic fixtures only: no account files, network, or public-data fetching."""
from copy import deepcopy
from datetime import date, timedelta
import json
import math
import unittest

from benchmark_review import build_comparison
from wealth_reports import period


def position(ident, account, value, cls='cash', currency='CNY'):
    return dict(id=ident, name=ident, account_id=account, asset_class=cls,
                currency=currency, base_value=value, quantity=1, price=abs(value))


def snapshot(dt, positions, ids=(), verified=True):
    return dict(date=dt, total=sum(p['base_value'] for p in positions),
                details=json.dumps(dict(positions=positions, fx={}, ledger_ids=list(ids),
                                        cashflows_verified=verified)))


def ledger(ident, dt, kind, flow, account='trade', target=None, **extra):
    result = dict(id=ident, date=dt, kind=kind, account_id=account,
                  target_account_id=target, base_flow=flow,
                  amount=abs(flow), currency='CNY')
    result.update(extra)
    return result


def bundle(start='2025-01-03', end='2025-01-10', values=None):
    values = values or {}
    dt, last = date.fromisoformat(start), date.fromisoformat(end)
    points = []
    while dt <= last:
        if dt.weekday() < 5:
            points.append(dict(date=dt.isoformat(), value_cny=values.get(dt.isoformat(), 100)))
        dt += timedelta(days=1)
    return dict(id='hs300', name='合成含息基准', currency='CNY', native_currency='CNY',
                value_currency='CNY', asset_class='equity', source='测试资料',
                source_url='https://example.invalid/total-return', basis='dividend reinvestment',
                as_of=end, fetched_at='2026-11-15T00:00:00+08:00', points=points)


def fixture(start='2025-01-03', end='2025-01-10', start_positions=None,
            end_positions=None, entries=(), extra_snapshots=(), verified=True):
    start_positions = start_positions if start_positions is not None else [position('cash', 'trade', 1000)]
    end_positions = end_positions if end_positions is not None else [position('cash', 'trade', 1100)]
    first = snapshot(start, start_positions)
    last = snapshot(end, end_positions, [e['id'] for e in entries], verified)
    data = dict(snaps=[first, *extra_snapshots, last], baseline=first,
                entries=list(entries), state=dict(as_of=end + 'T20:00:00+08:00',
                    accounts=[dict(id='trade', name='合成可用账户')], positions=deepcopy(end_positions)))
    primary = period(data, start, end)
    return data, primary


def compare(data, primary, public=None):
    return build_comparison(data, primary, 'hs300', public if public is not None else bundle())


class BenchmarkReview(unittest.TestCase):
    def assertAvailable(self, result):
        self.assertEqual(result['status'], 'available', result['reason'])
        json.dumps(result, allow_nan=False)

    def assertBlocked(self, result, reason=None):
        self.assertEqual(result['status'], 'blocked', result['reason'])
        self.assertIsNone(result['benchmark_end'])
        if reason:
            self.assertIn(reason, result['reason'])
        json.dumps(result, allow_nan=False)

    def test_none_is_explicit_and_does_not_compute(self):
        result = build_comparison({}, {}, 'none', None)
        self.assertEqual(result['status'], 'unavailable')
        self.assertIsNone(result['difference'])
        self.assertEqual(result['series'], [])

    def test_dividend_is_not_repeated_as_contribution(self):
        rows = [ledger('div', '2025-01-08', 'dividend', 0, base_amount=100, amount=100)]
        data, primary = fixture(entries=rows)
        result = compare(data, primary, bundle(values={'2025-01-10': 110}))
        self.assertAvailable(result)
        self.assertEqual(result['flow_summary']['net'], 0)
        self.assertAlmostEqual(result['benchmark_end'], 1100)
        self.assertAlmostEqual(result['actual_return'], .1)
        self.assertAlmostEqual(result['benchmark_return'], .1)

    def test_income_is_principal_and_uses_matching_dietz_dates(self):
        rows = [ledger('in', '2025-01-08', 'income', 1000, base_amount=1000)]
        data, primary = fixture(entries=rows, end_positions=[position('cash', 'trade', 2250)])
        result = compare(data, primary, bundle(values={'2025-01-10': 110}))
        self.assertAvailable(result)
        self.assertAlmostEqual(result['benchmark_end'], 2200)
        self.assertAlmostEqual(result['actual_gain'], 250)
        self.assertAlmostEqual(result['benchmark_gain'], 200)
        self.assertAlmostEqual(result['difference'], 50)
        denominator = 1000 + 1000 * 2 / 7
        self.assertAlmostEqual(result['actual_return'], 250 / denominator)
        self.assertAlmostEqual(result['benchmark_return'], 200 / denominator)
        self.assertIsNone(result['actual_xirr'])
        self.assertIsNone(result['benchmark_xirr'])

    def test_outflow_redeems_at_execution_close(self):
        rows = [ledger('out', '2025-01-08', 'expense', -400, base_amount=400)]
        data, primary = fixture(entries=rows, end_positions=[position('cash', 'trade', 770)])
        result = compare(data, primary, bundle(values={'2025-01-08': 110, '2025-01-09': 110, '2025-01-10': 121}))
        self.assertAvailable(result)
        self.assertAlmostEqual(result['benchmark_end'], 770)
        self.assertEqual(result['flow_summary']['outflows'], 400)
        self.assertEqual(result['flow_summary']['net'], -400)

    def test_weekend_deposit_does_not_buy_at_previous_close(self):
        rows = [ledger('sat', '2025-01-04', 'income', 1000)]
        data, primary = fixture(entries=rows, end_positions=[position('cash', 'trade', 2310)])
        values = {f'2025-01-{d:02d}': 110 for d in range(6, 10)}
        values['2025-01-10'] = 121
        result = compare(data, primary, bundle(values=values))
        self.assertAvailable(result)
        self.assertAlmostEqual(result['benchmark_end'], 2310)
        self.assertEqual(result['flows'][0]['execution_date'], '2025-01-06')
        self.assertEqual(result['flows'][0]['execution_lag_days'], 2)

    def test_later_weekend_deposit_does_not_fund_earlier_overdraw(self):
        rows = [ledger('out', '2025-01-04', 'expense', -2000),
                ledger('in', '2025-01-05', 'income', 3000)]
        data, primary = fixture(entries=rows, end_positions=[position('cash', 'trade', 2000)])
        self.assertBlocked(compare(data, primary), '不能假设借款')
        # Depositing before the withdrawal makes this sequence feasible.
        data['entries'][0]['date'], data['entries'][1]['date'] = '2025-01-05', '2025-01-04'
        self.assertAvailable(compare(data, primary))

    def test_bad_primary_values_are_json_safe_even_when_blocked(self):
        data, primary = fixture()
        for value in (float('nan'), float('inf'), ['bad']):
            with self.subTest(value=value):
                bad = dict(primary, start_date=value)
                self.assertBlocked(compare(data, bad))
                result = build_comparison(data, primary, value, bundle())
                self.assertBlocked(result)
                self.assertIsNone(result['benchmark_id'])

    def test_end_weekend_deposit_stays_cash(self):
        rows = [ledger('last', '2025-01-11', 'income', 1000)]
        data, primary = fixture(end='2025-01-11', entries=rows,
                                end_positions=[position('cash', 'trade', 2100)])
        result = compare(data, primary, bundle(end='2025-01-13', values={'2025-01-10': 110, '2025-01-13': 200}))
        self.assertAvailable(result)
        self.assertAlmostEqual(result['benchmark_end'], 2100)
        self.assertEqual(result['flow_summary']['pending_cash'], 1000)
        self.assertIsNone(result['flows'][0]['execution_date'])
        self.assertEqual(result['source']['end_close_date'], '2025-01-10')

    def test_end_weekend_withdrawal_cannot_sell_on_friday(self):
        rows = [ledger('last', '2025-01-11', 'expense', -100)]
        data, primary = fixture(end='2025-01-11', entries=rows)
        result = compare(data, primary, bundle(end='2025-01-13'))
        self.assertBlocked(result, '不能倒用前一收盘')

    def test_pending_withdrawal_can_only_use_existing_cash(self):
        rows = [ledger('in', '2025-01-11', 'income', 300), ledger('out', '2025-01-12', 'expense', -200)]
        data, primary = fixture(end='2025-01-12', entries=rows,
                                end_positions=[position('cash', 'trade', 1200)])
        result = compare(data, primary, bundle(end='2025-01-13', values={'2025-01-10': 110}))
        self.assertAvailable(result)
        self.assertAlmostEqual(result['benchmark_end'], 1200)
        self.assertEqual(result['flow_summary']['pending_cash'], 100)
        # Reversing dates would require cash before the contribution exists.
        data['entries'][0]['date'], data['entries'][1]['date'] = '2025-01-12', '2025-01-11'
        self.assertBlocked(compare(data, primary, bundle(end='2025-01-13')), '待投现金不足')

    def test_end_trade_day_flow_executes_at_that_close(self):
        rows = [ledger('last', '2025-01-10', 'income', 1000)]
        data, primary = fixture(entries=rows, end_positions=[position('cash', 'trade', 2100)])
        result = compare(data, primary, bundle(values={'2025-01-10': 110}))
        self.assertAvailable(result)
        self.assertEqual(result['flows'][0]['execution_date'], '2025-01-10')
        self.assertAlmostEqual(result['benchmark_end'], 2100)
        self.assertEqual(result['flow_summary']['pending_cash'], 0)

    def test_restricted_balances_and_their_income_are_excluded(self):
        old = [position('cash', 'trade', 1000), position('fund', 'housing', 500, 'restricted')]
        new = [position('cash', 'trade', 1100), position('fund', 'housing', 1200, 'restricted')]
        rows = [ledger('housing-in', '2025-01-08', 'income', 700, account='housing')]
        data, primary = fixture(start_positions=old, end_positions=new, entries=rows)
        result = compare(data, primary, bundle(values={'2025-01-10': 110}))
        self.assertAvailable(result)
        self.assertEqual(result['actual_start'], 1000)
        self.assertEqual(result['actual_end'], 1100)
        self.assertEqual(result['scope']['start_restricted'], 500)
        self.assertEqual(result['scope']['end_restricted'], 1200)
        self.assertEqual(result['flow_summary']['net'], 0)
        self.assertEqual(result['flow_summary']['excluded_count'], 1)
        self.assertEqual(result['scope']['excluded_start_positions'][0]['amount_cny'], 500)

    def test_transfer_across_restriction_boundary_is_a_scoped_flow(self):
        old = [position('cash', 'trade', 1000), position('fund', 'housing', 500, 'restricted')]
        for source, target, value, expected in [('housing', 'trade', 1320, 200), ('trade', 'housing', 880, -200)]:
            with self.subTest(source=source):
                new = [position('cash', 'trade', value), position('fund', 'housing', 500 - expected, 'restricted')]
                rows = [ledger('cross', '2025-01-08', 'transfer', 0, account=source, target=target, amount=200, base_amount=200)]
                data, primary = fixture(start_positions=old, end_positions=new, entries=rows)
                result = compare(data, primary, bundle(values={'2025-01-10': 110}))
                self.assertAvailable(result)
                self.assertEqual(result['flow_summary']['net'], expected)
                self.assertEqual(len(result['flow_summary']['cross_boundary_flows']), 1)
                self.assertAlmostEqual(result['benchmark_end'], value)
                del data['entries'][0]['base_amount']
                self.assertBlocked(compare(data, primary), '历史折人民币金额')

    def test_ordinary_internal_transfer_is_not_a_contribution(self):
        old = [position('cash', 'trade', 1000), position('bank', 'bank', 100)]
        new = [position('cash', 'trade', 800), position('bank', 'bank', 410)]
        rows = [ledger('move', '2025-01-08', 'transfer', 0, target='bank', amount=300)]
        data, primary = fixture(start_positions=old, end_positions=new, entries=rows)
        result = compare(data, primary, bundle(values={'2025-01-10': 110}))
        self.assertAvailable(result)
        self.assertEqual(result['flow_summary']['net'], 0)
        self.assertAlmostEqual(result['benchmark_end'], 1210)

    def test_debt_is_retained_as_net_effect_without_copying_leverage(self):
        old = [position('cash', 'trade', 1300), position('debt', 'margin', -300, 'liability')]
        new = [position('cash', 'trade', 1450), position('debt', 'margin', -350, 'liability')]
        data, primary = fixture(start_positions=old, end_positions=new)
        result = compare(data, primary, bundle(values={'2025-01-10': 110}))
        self.assertAvailable(result)
        self.assertEqual(result['actual_start'], 1000)
        self.assertEqual(result['scope']['start_liabilities'], -300)
        self.assertFalse(result['scope']['leverage_replicated'])
        self.assertAlmostEqual(result['benchmark_end'], 1100)

    def test_unknown_mixed_or_historically_changed_account_is_blocked(self):
        rows = [ledger('in', '2025-01-08', 'income', 100)]
        for mode in ('unknown', 'mixed', 'changed'):
            with self.subTest(mode=mode):
                data, primary = fixture(entries=rows)
                if mode == 'unknown':
                    data['entries'][0]['account_id'] = 'missing'
                elif mode == 'mixed':
                    data['state']['positions'].append(position('fund', 'trade', 100, 'restricted'))
                else:
                    data['state']['positions'][0]['asset_class'] = 'restricted'
                self.assertBlocked(compare(data, primary), '无法唯一归因')

    def test_unverified_and_unlinked_historical_flows_are_blocked(self):
        data, primary = fixture(verified=False)
        self.assertBlocked(compare(data, primary), '尚未完整核对')
        rows = [ledger('in', '2025-01-08', 'income', 100)]
        data, primary = fixture(entries=rows)
        details = json.loads(data['snaps'][-1]['details'])
        details.pop('ledger_ids')
        data['snaps'][-1]['details'] = json.dumps(details)
        self.assertBlocked(compare(data, primary), '流水关联')
        data, primary = fixture(entries=rows)
        data['entries'] = []
        self.assertBlocked(compare(data, primary), '关联流水缺失')
        data, primary = fixture()
        data['entries'].append(rows[0])
        self.assertBlocked(compare(data, primary), '未关联至历史期末')

    def test_nonrestricted_adjustment_blocks_but_identified_restricted_does_not(self):
        for cls, expected in [('cash', 'blocked'), ('restricted', 'available')]:
            with self.subTest(cls=cls):
                old = [position('cash', 'trade', 1000), position('fund', 'housing', 500, 'restricted')]
                new = [position('cash', 'trade', 1100), position('fund', 'housing', 600, 'restricted')]
                rows = [ledger('fix', '2025-01-08', 'adjustment', 100, account=None,
                               position_id='cash' if cls == 'cash' else 'fund')]
                data, primary = fixture(start_positions=old, end_positions=new, entries=rows)
                # wealth_reports.verified is false for any adjustment. The scoped
                # engine must independently permit the identified restricted one.
                self.assertFalse(primary['verified'])
                result = compare(data, primary, bundle(values={'2025-01-10': 110}))
                self.assertEqual(result['status'], expected, result['reason'])
                if expected == 'available':
                    self.assertEqual(result['flow_summary']['excluded_count'], 1)
                    self.assertAlmostEqual(result['actual_return'], .1)
        data['entries'][0]['position_id'] = 'deleted-and-unidentifiable'
        self.assertBlocked(compare(data, primary), '无法唯一归因')

    def test_cashflow_must_not_require_borrowing_or_negative_shares(self):
        rows = [ledger('out', '2025-01-08', 'expense', -1100)]
        data, primary = fixture(entries=rows, end_positions=[position('cash', 'trade', 100)])
        self.assertBlocked(compare(data, primary), '不能假设借款')
        old = [position('cash', 'trade', 300), position('debt', 'margin', -300, 'liability')]
        data, primary = fixture(start_positions=old)
        self.assertBlocked(compare(data, primary), '期初净资产非正')

    def test_missing_historical_positions_fx_and_mismatched_total_are_blocked(self):
        for mode in ('positions', 'fx', 'total'):
            with self.subTest(mode=mode):
                data, primary = fixture()
                details = json.loads(data['snaps'][0]['details'])
                if mode == 'positions':
                    details.pop('positions')
                elif mode == 'fx':
                    details['positions'][0].pop('base_value')
                    details['positions'][0]['currency'] = 'USD'
                else:
                    details['positions'][0]['base_value'] = 900
                data['snaps'][0]['details'] = json.dumps(details)
                self.assertBlocked(compare(data, primary))

    def test_historical_fx_is_used_without_live_fx_backfill(self):
        data, primary = fixture()
        for snap in data['snaps']:
            details = json.loads(snap['details'])
            p = details['positions'][0]
            value = p.pop('base_value')
            p.update(currency='USD', quantity=1, price=value / 7)
            details['fx'] = {'USD': dict(rate=7, as_of=snap['date'])}
            snap['details'] = json.dumps(details)
        data['state']['fx'] = {'USD': {'rate': 99}}
        result = compare(data, primary)
        self.assertAvailable(result)
        self.assertEqual(result['actual_start'], 1000)

    def test_missing_stale_and_gapped_benchmark_data(self):
        data, primary = fixture()
        for public, status, reason in [
            (dict(bundle(), points=[], as_of=None, fetched_at=None), 'unavailable', '缺少真实历史'),
            (bundle(start='2025-01-06'), 'unavailable', '不晚于实际边界'),
            (bundle(start='2024-12-23', end='2024-12-24'), 'unavailable', '超过7天'),
            (dict(bundle(end='2025-02-03'), points=[dict(date='2025-01-03', value_cny=100), dict(date='2025-02-03', value_cny=110)]), 'blocked', '超过14天')]:
            with self.subTest(reason=reason):
                result = compare(data, primary, public)
                self.assertEqual(result['status'], status, result['reason'])
                self.assertIn(reason, result['reason'])
                self.assertIsNone(result['benchmark_end'])

    def test_wrong_currency_conflicting_duplicates_and_future_data(self):
        data, primary = fixture()
        for mode in ('currency', 'duplicate', 'future', 'value_currency'):
            with self.subTest(mode=mode):
                public = bundle()
                if mode == 'currency':
                    public['currency'] = 'USD'
                elif mode == 'duplicate':
                    public['points'].append(dict(public['points'][0], value_cny=101))
                elif mode == 'future':
                    public['as_of'] = '2099-01-01'
                else:
                    public['value_currency'] = 'USD'
                self.assertBlocked(compare(data, primary, public))
        public = bundle()
        public['points'].append(dict(public['points'][0]))
        self.assertAvailable(compare(data, primary, public))

    def test_nonfinite_or_nonpositive_indices_and_cashflows_never_escape_json(self):
        data, primary = fixture()
        for value in (float('nan'), float('inf'), float('-inf'), 0, -1, True, '100'):
            with self.subTest(value=value):
                public = bundle()
                public['points'][1]['value_cny'] = value
                self.assertBlocked(compare(data, primary, public))
        for value in (float('nan'), float('inf')):
            rows = [ledger('evil', '2025-01-08', 'income', value)]
            # Build primary using clean inputs; then inject malicious provider data.
            data, primary = fixture(entries=[ledger('evil', '2025-01-08', 'income', 100)])
            data['entries'] = rows
            self.assertBlocked(compare(data, primary))

    def test_finite_inputs_that_overflow_arithmetic_remain_blocked_json(self):
        rows = [ledger('huge-a', '2025-01-08', 'income', 100),
                ledger('huge-b', '2025-01-08', 'income', 100)]
        data, primary = fixture(entries=rows)
        for entry in data['entries']:
            entry['base_flow'] = 1e308
        self.assertBlocked(compare(data, primary))

    def test_us_proxy_requires_reproducible_historical_fx(self):
        data, primary = fixture()
        public = bundle()
        public.update(id='sp500', currency='USD', native_currency='USD')
        for point in public['points']:
            point.update(native_value=point['value_cny'] / 7, fx_rate=7, fx_date=point['date'])
        result = build_comparison(data, primary, 'sp500', public)
        self.assertAvailable(result)
        self.assertEqual(result['source']['value_currency'], 'CNY')
        self.assertEqual(result['source']['native_currency'], 'USD')
        for mutation in ('missing_fx', 'future_fx', 'mismatch'):
            bad = deepcopy(public)
            if mutation == 'missing_fx':
                bad['points'][0].pop('fx_rate')
            elif mutation == 'future_fx':
                bad['points'][0]['fx_date'] = '2025-01-06'
            else:
                bad['points'][0]['value_cny'] = 500
            self.assertBlocked(build_comparison(data, primary, 'sp500', bad))

    def test_xirr_requires_365_days_and_provable_unique_root(self):
        for end, shown in [('2025-12-31', False), ('2026-01-01', True)]:
            with self.subTest(end=end):
                data, primary = fixture(start='2025-01-01', end=end)
                public = bundle(start='2025-01-01', end=end)
                public['points'][-1]['value_cny'] = 110
                result = compare(data, primary, public)
                self.assertAvailable(result)
                if shown:
                    self.assertAlmostEqual(result['actual_xirr'], .1)
                    self.assertAlmostEqual(result['benchmark_xirr'], .1)
                else:
                    self.assertIsNone(result['actual_xirr'])
        # -100 initial, +230 withdrawal at t=1y, -132 ending: multiple
        # sign changes mean uniqueness cannot be certified, so leave XIRR null.
        rows = [ledger('out', '2024-01-01', 'expense', -230), ledger('in', '2024-12-30', 'income', 200)]
        data, primary = fixture(start='2023-01-01', end='2024-12-31', start_positions=[position('cash', 'trade', 100)],
                                end_positions=[position('cash', 'trade', 68)], entries=rows)
        public = bundle(start='2022-12-30', end='2024-12-31')
        for point in public['points']:
            if point['date'] >= '2024-01-01':
                point['value_cny'] = 300
        result = compare(data, primary, public)
        self.assertAvailable(result)
        self.assertIsNone(result['actual_xirr'])
        self.assertTrue(any('唯一' in item['reason'] for item in result['xirr_reasons']))

    def test_same_day_xirr_cashflows_are_merged_before_sign_test(self):
        rows = [ledger('out', '2025-06-02', 'expense', -100), ledger('in', '2025-06-02', 'income', 100)]
        data, primary = fixture(start='2025-01-01', end='2026-01-01', entries=rows)
        result = compare(data, primary, bundle(start='2025-01-01', end='2026-01-01'))
        self.assertAvailable(result)
        self.assertAlmostEqual(result['actual_xirr'], .1)
        self.assertAlmostEqual(result['benchmark_xirr'], 0)


if __name__ == '__main__':
    unittest.main()
