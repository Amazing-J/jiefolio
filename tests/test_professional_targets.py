import copy
from datetime import date,timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import professional_targets as p


AS_OF=date(2026,11,9)


def report(ident='a',institution='one',days=5,target=50,**values):
    result=dict(id=ident,symbol='600036.SS',currency='CNY',institution_id=institution,institution=institution,
                report_date=(AS_OF-timedelta(days=days)).isoformat(),target_kind='target_price',target_value=target,
                horizon=dict(kind='months',months=12),basis_period='FY2026',method='1.0倍2026E PB',
                assumptions=['原文预测假设'],risks=['原文风险'],source_url='https://research.example.invalid/'+ident+'.pdf',page=1,
                sha256=(ident.encode().hex()+'0'*64)[:64],verified_at=AS_OF.isoformat(),primary_verified=True)
    result.update(values)
    return result


def build(records,**kw):
    return p.build_reference('600036.SS','CNY',records=records,as_of=AS_OF,**kw)


class ProfessionalTargetsTests(unittest.TestCase):
    def test_compatible_independent_points_have_transparent_statistics(self):
        rows=[report('a','one',target=50),report('b','two',target=60)]
        before=copy.deepcopy(rows)
        value=build(rows)
        self.assertEqual(value['status'],'available')
        self.assertEqual((value['summary']['low'],value['summary']['high'],value['summary']['median']),(50,60,55))
        self.assertEqual(value['summary']['institutions'],2)
        self.assertTrue(all(item['can_copy'] for item in value['items']))
        self.assertEqual(rows,before)

    def test_latest_institution_report_and_duplicate_mirror_vote_once(self):
        old=report('a','one',days=20,target=40)
        latest=report('b','one',days=2,target=50)
        other=report('c','two',target=60)
        result=build([old,latest,copy.deepcopy(latest),other])
        self.assertEqual(len(result['items']),3)
        self.assertEqual(result['summary']['median'],55)
        self.assertEqual(next(item for item in result['items'] if item['id']=='a')['status'],'superseded')

    def test_verified_no_target_replaces_older_target(self):
        result=build([report('a',days=20),report('b',days=1,target=None,target_kind='none'),report('c','two')])
        self.assertEqual(next(item for item in result['items'] if item['id']=='b')['status'],'no_target')
        self.assertEqual(next(item for item in result['items'] if item['id']=='a')['status'],'superseded')
        self.assertIsNone(result['summary']['median'])

    def test_same_pdf_cannot_vote_as_two_independent_institutions(self):
        original=report('a','one')
        mirror=report('b','two',sha256=original['sha256'])
        result=build([original,mirror])
        self.assertEqual(len(result['items']),1)
        self.assertEqual(result['items'][0]['status'],'invalid')
        self.assertIsNone(result['summary']['median'])

    def test_same_institution_same_day_conflict_does_not_pick_id_order(self):
        result=build([report('a',target=50),report('z',target=70)])
        self.assertTrue(all(item['status']=='conflicting' for item in result['items']))
        self.assertTrue(all(not item['can_copy'] for item in result['items']))
        self.assertEqual(result['status'],'blocked')

    def test_unknown_horizon_can_copy_original_but_is_not_aggregated(self):
        result=build([report('a',horizon=None),report('b','two',horizon=None)])
        self.assertTrue(all(item['can_copy'] for item in result['items']))
        self.assertIsNone(result['summary']['median'])

    def test_estimate_basis_kind_and_horizon_are_not_interchangeable(self):
        variants=[dict(basis_period='FY2027'),dict(target_kind='fair_value'),dict(horizon=dict(kind='months',months=6)),dict(horizon=dict(kind='date',date='2027-12-31')),dict(basis_period=None)]
        for variant in variants:
            with self.subTest(variant=variant):
                self.assertIsNone(build([report('a'),report('b','two',**variant)])['summary']['median'])

    def test_ranges_are_not_converted_to_midpoints(self):
        result=build([report('a',target=None,target_low=40,target_high=60),report('b','two',target=None,target_low=45,target_high=65)])
        self.assertIsNone(result['summary']['median'])
        self.assertTrue(all(item['shape']=='interval' and not item['can_copy'] for item in result['items']))

    def test_date_bands_are_inclusive_and_not_refreshed_by_verification(self):
        for age,status in [(90,'current'),(91,'review'),(180,'review'),(181,'historical')]:
            with self.subTest(age=age):
                item=build([report(days=age)])['items'][0]
                self.assertEqual(item['status'],status)
                self.assertEqual(item['can_copy'],age==90)

    def test_horizon_expired_and_far_apart_rolling_reports_do_not_aggregate(self):
        self.assertEqual(build([report(horizon=dict(kind='date',date='2026-11-01'))])['items'][0]['status'],'review')
        self.assertEqual(build([report(days=61,horizon=dict(kind='months',months=1))])['items'][0]['status'],'review')
        self.assertIsNone(build([report('a',days=1),report('b','two',days=40)])['summary']['median'])

    def test_bad_integrity_is_not_used_and_future_report_cannot_supersede(self):
        for fields in [dict(primary_verified=False),dict(page=0),dict(page=True),dict(sha256='bad'),dict(source_url='javascript:alert(1)'),dict(verified_at='2026-11-10'),dict(report_date='2026-11-10')]:
            with self.subTest(fields=fields):
                item=build([report(**fields)])['items'][0]
                self.assertEqual(item['status'],'invalid')
                self.assertFalse(item['can_copy'])
        value=build([report('a',days=10),report('b',report_date='2026-11-10')])
        self.assertEqual(next(item for item in value['items'] if item['id']=='a')['status'],'current')

    def test_currency_security_values_and_missing_method_fail_closed(self):
        self.assertEqual(build([report(currency='HKD')])['items'],[])
        self.assertEqual(build([report(symbol='3968.HK',currency='HKD')])['items'],[])
        for bad in [0,-1,True,float('inf'),float('nan')]:
            with self.subTest(bad=bad):
                item=build([report(target=bad)])['items'][0]
                self.assertEqual(item['status'],'incomplete')
                self.assertFalse(item['can_copy'])
        self.assertFalse(build([report(method='')])['items'][0]['can_copy'])

    def test_post_report_unit_actions_block_without_target_basis_verification(self):
        actions=[dict(date='2026-11-08',kind='split',ratio=2,basis_verified=True)]
        item=build([report()],history_splits=actions)['items'][0]
        self.assertEqual(item['status'],'blocked')
        self.assertFalse(item['can_copy'])
        actions[0]['target_basis_verified']=True
        self.assertTrue(build([report()],history_splits=actions)['items'][0]['can_copy'])

    def test_cash_dividend_and_pre_report_actions_do_not_adjust_original_value(self):
        actions=[dict(date='2026-11-08',kind='cash_dividend',amount=1),dict(date='2020-01-01',kind='split',ratio=2)]
        item=build([report()],history_splits=actions)['items'][0]
        self.assertEqual(item['target_value'],50)
        self.assertTrue(item['can_copy'])

    def test_consensus_is_separate_and_rating_count_is_not_institution_count(self):
        consensus=dict(symbol='600036.SS',currency='CNY',market_binding_verified=True,
                       lowest=50,average=54.36,highest=61.1,total=26,update_time_str=AS_OF.isoformat())
        value=build([report()],consensus=consensus)
        self.assertEqual(value['consensus']['status'],'available')
        self.assertEqual(value['consensus']['analyst_count'],26)
        self.assertEqual(value['summary']['institutions'],0)
        self.assertIsNone(value['summary']['median'])
        self.assertEqual(build([],consensus={**consensus,'total':26.0})['consensus']['analyst_count'],26)
        for fields in [dict(currency=None),dict(market_binding_verified=False),dict(total=True),dict(total=0),dict(total=26.5),dict(total=float('inf')),dict(total=10**1000),dict(average=99),dict(update_time_str='2026-11-10'),dict(update_time_str='2026-10-01')]:
            with self.subTest(fields=fields):
                self.assertEqual(build([],consensus={**consensus,**fields})['consensus']['status'],'unavailable')

    def test_default_file_loading_does_not_write_and_bad_file_is_visible(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'sources.json'
            path.write_text(json.dumps(dict(reports=[report()])))
            original=path.read_bytes()
            with patch.object(p,'REPORTS_PATH',path):
                self.assertEqual(p.build_reference('600036.SS','CNY',as_of=AS_OF)['status'],'available')
            self.assertEqual(path.read_bytes(),original)
            path.write_text('bad json')
            with patch.object(p,'REPORTS_PATH',path):
                self.assertEqual(p.build_reference('600036.SS','CNY',as_of=AS_OF)['status'],'unavailable')

    def test_equal_sized_incomparable_groups_do_not_choose_optimistic_group(self):
        rows=[report('a','one'),report('b','two'),report('c','three',basis_period='FY2027',target=70),report('d','four',basis_period='FY2027',target=80)]
        value=build(rows)
        self.assertEqual(value['summary']['status'],'incomparable')
        self.assertIsNone(value['summary']['median'])
        self.assertEqual(len(value['summary']['groups']),2)


if __name__=='__main__':
    unittest.main()
