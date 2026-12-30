import copy
from datetime import date, datetime
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools import compare_fund_rankings as audit


def baseline():
    return dict(asof='2026-11-06', model_version='external-test', funds=[
        dict(code='123451', name='甲基金A', base='甲基金', category='long_bond', rank=1, score=90,
             metrics={'mdd_5y': .02}, fund_info={'fee_total': .003}),
        dict(code='123452', name='乙基金A', base='乙基金', category='long_bond', rank=2, score=89),
        dict(code='123453', name='丙基金A', base='丙基金', category='long_bond', rank=3, score=88)])


class RankComparisonTests(unittest.TestCase):
    def test_reported_growth_replay_is_json_only_and_first_window_return_cancels(self):
        rows = [dict(x=int(datetime(2026, 11, day, tzinfo=audit.bond_fund_data.TZ).timestamp()*1000), equityReturn=rate)
                for day, rate in [(4, 10), (5, 1), (6, 2)]]
        script = 'var Data_netWorthTrend='+json.dumps(rows)+';throw new Error("never execute");'
        replay = audit.audit_replay_reported_growth(script, '2026-11-06')
        self.assertTrue(replay['available'])
        self.assertAlmostEqual(replay['source_formula_ann'], (1.01*1.02)**(365/2)-1)
        self.assertEqual(replay['window_start'], '2026-11-04')
        self.assertEqual(replay['window_end'], '2026-11-06')
        self.assertEqual(replay['neutralized_anomaly_count'], 0)
        bad = audit.audit_replay_reported_growth('var Data_netWorthTrend=execute_remote_code();', '2026-11-06')
        self.assertFalse(bad['available'])
        self.assertIsNone(bad['source_formula_ann'])

    def test_reported_growth_missing_or_nonfinite_is_rejected_not_zero_filled(self):
        for value in (None, float('nan'), float('inf')):
            rows = [dict(x=int(datetime(2026, 11, day, tzinfo=audit.bond_fund_data.TZ).timestamp()*1000), equityReturn=rate)
                    for day, rate in [(4, 0), (5, value), (6, .01)]]
            replay = audit.audit_replay_reported_growth('Data_netWorthTrend='+json.dumps(rows), '2026-11-06')
            with self.subTest(value=value):
                self.assertFalse(replay['available'])
                self.assertIsNone(replay['source_formula_ann'])
                self.assertIn('未补0', replay['error'])

    def test_reported_growth_diagnostic_counts_source_neutralization_and_cutoff(self):
        rows = [dict(x=int(datetime(2026, 11, day, tzinfo=audit.bond_fund_data.TZ).timestamp()*1000), equityReturn=rate)
                for day, rate in [(4, 0), (5, 21), (6, 1), (7, 20)]]
        script = 'Data_netWorthTrend='+json.dumps(rows)
        replay = audit.audit_replay_reported_growth(script, '2026-11-06')
        self.assertTrue(replay['available'])
        self.assertEqual(replay['neutralized_anomaly_count'], 1)
        self.assertEqual(replay['sample_count'], 3)
        self.assertAlmostEqual(replay['source_formula_ann'], 1.01**(365/2)-1)
        self.assertEqual(rows[1]['equityReturn'], 21)  # Diagnostics never mutate originals.

    def test_real_rank_displacement_and_spearman_are_not_score_subtraction(self):
        selected, _ = audit.observation_set(baseline())
        ranked = [dict(code=code, rank=rank, score=score, metrics={'window_return': .1, 'window_max_drawdown': .03,
                    'window_volatility': .01}, score_breakdown=[dict(key='return', label='收益', percentile=80,
                    points=24)], model_version='own-test')
                  for code, rank, score in [('123451', 3, 10), ('123452', 2, 20), ('123453', 1, 30)]]
        rows = audit.compare_rows(selected, ranked)
        stats = audit.pool_statistics(rows)
        self.assertEqual([row['delta'] for row in rows], [-2, 0, 2])
        self.assertEqual(stats['spearman_common'], -1)
        self.assertAlmostEqual(stats['mean_abs_rank_difference'], 4/3)
        self.assertEqual(rows[0]['local_score'], 10)
        self.assertEqual(rows[0]['external_score'], 90)
        self.assertAlmostEqual(rows[0]['attribution']['numeric_metric_audit'][2]['local_minus_external'], .01)

    def test_spearman_reranks_only_joint_valid_set_and_handles_ties(self):
        self.assertEqual(audit.average_ranks([1, 1, 4]), [1.5, 1.5, 3])
        self.assertEqual(audit.spearman([1, 1, 20], [2, 2, 9]), 1)
        self.assertEqual(audit.spearman([1, 2, 20], [9, 8, 1]), -1)
        self.assertIsNone(audit.spearman([1], [1]))
        self.assertIsNone(audit.spearman([1, 1], [2, 3]))
        selected, _ = audit.observation_set(baseline())
        rows = audit.compare_rows(selected, [dict(code='123451', rank=1, score=80), dict(code='123453', rank=2, score=70)])
        stats = audit.pool_statistics(rows)
        self.assertEqual(stats['common_valid_count'], 2)
        self.assertEqual(stats['spearman_common'], 1)
        self.assertEqual(rows[2]['common_subset_comparison']['external_rank'], 2)

    def test_observation_scope_uses_top_twenty_deduplicated_mothers_and_excludes_index(self):
        source = baseline()
        source['funds'] += [dict(code='123454', name='甲基金C', base='甲基金', category='long_bond', rank=4),
                            dict(code='123455', name='超出二十', category='long_bond', rank=21),
                            dict(code='123456', name='债券指数A', category='index', rank=1, is_index=True)]
        selected, issues = audit.observation_set(source)
        self.assertEqual(len(selected), 3)
        self.assertTrue(all(row['category']=='intermediate_bond' for row in selected))
        self.assertTrue(any('重复份额' in item['reason'] for item in issues))
        self.assertTrue(any('完整评分分母' in text or '完整筛选池' in text for text in audit.LIMITATIONS))

    def test_default_cache_misses_never_call_network_and_keep_each_fund_reason(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path/'baseline.json').write_text(json.dumps(baseline()))
            with patch.object(audit.bond_fund_data, 'fetch_text', side_effect=AssertionError('no network')):
                result = audit.run(path/'baseline.json', path/'missing', path/'output')
            rows = result['pools']['intermediate_bond']['rows']
            self.assertEqual(len(rows), 3)
            self.assertTrue(all(row['local_rank'] is None for row in rows))
            self.assertTrue(all('--fetch-missing' in row['noncomparable_reasons'][0] for row in rows))
            self.assertEqual(result['pools']['intermediate_bond']['statistics']['coverage'], 0)
            for name in ('comparison.json', 'comparison.md', 'comparison.csv'):
                self.assertTrue((path/'output'/name).is_file())
            report = (path/'output'/'comparison.md').read_text()
            self.assertIn('不能认定任何一套方法未来更优', report)

    def test_original_raw_cache_is_read_only_and_new_download_goes_under_audit_output(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            url = 'https://fund.eastmoney.com/pingzhongdata/123451.js'
            raw = path/'original';raw.mkdir()
            name = hashlib.sha256(url.encode()).hexdigest()[:18]+'.txt'
            (raw/name).write_text('cached original')
            reader = audit.RawCache(raw, path/'output'/'raw-cache', True, lambda _: 'new raw')
            self.assertEqual(reader(url), 'cached original')
            second = 'https://fundf10.eastmoney.com/jbgk_123451.html'
            self.assertEqual(reader(second), 'new raw')
            self.assertEqual(list(raw.iterdir()), [raw/name])
            self.assertTrue((path/'output'/'raw-cache'/(hashlib.sha256(second.encode()).hexdigest()[:18]+'.txt')).is_file())
            with self.assertRaises(ValueError):
                reader('https://arbitrary.example.invalid/file.js')

    def test_raw_cache_uses_adapter_without_executing_javascript_and_does_not_inject_baseline_metrics(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory);raw = path/'raw';raw.mkdir()
            source = baseline();source['funds'] = source['funds'][:1]
            (path/'baseline.json').write_text(json.dumps(source))
            script = 'var fS_name="甲基金A";var fS_code="123451";var Data_netWorthTrend=[{"x":1793836800000,"y":1,"unitMoney":""}];throw new Error("never execute");'
            profile = '<table><tr><th>基金类型</th><td>债券型-长债</td></tr></table>'
            for url, text in [(audit.bond_fund_data.HISTORY_URL.format(code='123451'), script),
                              (audit.bond_fund_data.PROFILE_URL.format(code='123451'), profile)]:
                (raw/(hashlib.sha256(url.encode()).hexdigest()[:18]+'.txt')).write_text(text)
            with patch.object(audit.bond_fund_scoring, 'rank_funds', return_value=[]) as scoring:
                result = audit.run(path/'baseline.json', raw, path/'output')
            args, kwargs = scoring.call_args
            self.assertEqual(kwargs, {'as_of': '2026-11-06', 'window_years': 5})
            self.assertEqual(args[0][0]['code'], '123451')
            self.assertNotIn('metrics', args[0][0])
            self.assertNotIn('score', args[0][0])
            self.assertEqual(result['pools']['intermediate_bond']['rows'][0]['external_score'], 90)

    def test_top5_overlap_reports_actual_sets_and_incomplete_coverage(self):
        selected, _ = audit.observation_set(baseline())
        rows = audit.compare_rows(selected, [dict(code='123451', rank=1, score=10)])
        stats = audit.pool_statistics(rows)
        self.assertEqual(stats['top5']['external_count'], 3)
        self.assertEqual(stats['top5']['local_count'], 1)
        self.assertEqual(stats['top5']['overlap_count'], 1)
        self.assertAlmostEqual(stats['coverage'], 1/3)
        self.assertIn('覆盖不足', stats['top5']['note'])

    def test_explicit_fetch_failure_is_retained_per_code_without_aborting_batch(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path/'baseline.json').write_text(json.dumps(baseline()))
            calls = []
            def fail(url):
                calls.append(url)
                raise OSError('provider temporary failure')
            result = audit.run(path/'baseline.json', path/'raw', path/'output', fetch_missing=True, fetcher=fail)
            self.assertEqual(len(calls), 3)
            self.assertEqual(len(result['pools']['intermediate_bond']['rows']), 3)
            self.assertEqual(len(result['load_errors']), 3)
            self.assertTrue(all(event['status']=='failed' for event in result['raw_sources']))
            self.assertTrue(all('provider temporary failure' in row['noncomparable_reasons'][0]
                                for row in result['pools']['intermediate_bond']['rows']))


if __name__ == '__main__':
    unittest.main()
