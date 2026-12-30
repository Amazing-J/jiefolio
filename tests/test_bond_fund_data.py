import unittest
from datetime import datetime, timezone, timedelta
import json

import bond_fund_data as data


def script(name='示例短债A', events=None):
    start = int((datetime.now(timezone.utc)-timedelta(days=4)).timestamp()//86400)*86400000
    rows = [dict(x=start + i * 86400000, y=1 + i * .001,
                 unitMoney=(events or {}).get(i, '')) for i in range(3)]
    return 'var fS_name=' + json.dumps(name, ensure_ascii=False) + ';var fS_code="123456";var Data_netWorthTrend=' + json.dumps(rows, ensure_ascii=False) + ';var fund_sourceRate="0.30";'


def profile(kind='债券型-中短债', scope='本基金投资于国内依法发行的债券。'):
    return '<table><tr><th>基金类型</th><td>' + kind + '</td></tr></table><h4 class="t">投资范围</h4><p>' + scope + '</p><h4>投资策略</h4>'


class PublicFundTests(unittest.TestCase):
    def fetch(self, code='123456', js=None, html=None):
        values = {data.HISTORY_URL.format(code=code): js or script(),
                  data.PROFILE_URL.format(code=code): html or profile()}
        return data.fetch_fund(code, values.__getitem__)

    def test_discovery_is_candidate_only(self):
        rows = [['123456', 'a', '示例短债A', '债券型-中短债', 'a'],
                ['123457', 'b', '示例纯债A', '债券型-长债', 'b'],
                ['123458', 'c', '示例可转债A', '债券型-可转债', 'c'],
                ['123459', 'd', '海外债美元', 'QDII-纯债', 'd']]
        result = data.discover(lambda _: 'var r=' + json.dumps(rows) + ';')
        self.assertEqual([r['category'] for r in result], ['short_bond', 'intermediate_bond'])
        self.assertFalse(any(r['classification_verified'] for r in result))

    def test_cash_dividend_is_per_share_and_reinvestable(self):
        result = self.fetch(js=script(events={1: '每份派现金0.012元'}))
        self.assertTrue(result['classification_verified'])
        self.assertEqual(result['nav_history'][1]['cash_dividend'], .012)
        self.assertTrue(result['adjustment_verified'])
        self.assertEqual(result['fees']['purchase_rate_percent'], .3)
        self.assertIsNone(result['purchase_status'])

    def test_unsupported_event_blocks_scoring(self):
        for event in ['每10份派0.1元', '拆分：每份折算1.1份', '基金分红']:
            with self.subTest(event=event):
                result = self.fetch(js=script(events={1: event}))
                self.assertFalse(result['adjustment_verified'])
                self.assertTrue(result['history_issues'])
                self.assertFalse(result['nav_history'][1]['event_verified'])

    def test_generic_bond_type_and_name_alone_do_not_verify_pure_debt(self):
        result = self.fetch(js=script(name='示例纯债A'), html=profile('债券型'))
        self.assertEqual(result['category'], 'intermediate_bond')
        self.assertFalse(result['classification_verified'])

    def test_fine_long_bond_profile_type_is_verified(self):
        result = self.fetch(js=script(name='示例纯债A'), html=profile('债券型-长债'))
        self.assertTrue(result['classification_verified'])
        self.assertIn('实际久期', result['classification_evidence'])

    def test_real_scope_pure_component_followed_by_list_suffix_is_not_conflict(self):
        scope = '投资于债券(含公司债、可分离交易可转债的纯债部分等)、银行存款。本基金不参与可交换债券、可转换债券投资(可分离交易可转债的纯债部分除外)。'
        result = self.fetch(js=script(name='信用债A'), html=profile('债券型-长债', scope))
        self.assertTrue(result['classification_verified'])
        self.assertFalse(result['scope_conflict'])

    def test_scope_explicit_exclusions_verify_long_pure_debt(self):
        result = self.fetch(js=script(name='示例纯债A'), html=profile('债券型-长债',
            '本基金不投资股票，不投资可转换债券、可交换债券。'))
        self.assertTrue(result['classification_verified'])
        self.assertTrue(result['scope_verified'])
        self.assertFalse(result['scope_conflict'])

    def test_fine_type_with_missing_scope_is_only_third_party_classification(self):
        for scope in ('', '投资范围待核验', '本基金投资于国内依法发行的债券。'):
            with self.subTest(scope=scope):
                result = self.fetch(js=script(name='示例纯债A'), html=profile('债券型-长债', scope))
                self.assertTrue(result['classification_verified'])
                self.assertFalse(result['scope_verified'])
                self.assertFalse(result['scope_conflict'])
                self.assertIn('investment_scope_unverified', result['unknown_flags'])
                self.assertIn('第三方', result['classification_evidence'])
                self.assertTrue(any('合同投资范围待核验' in x for x in result['disclosures']))

    def test_explicit_positive_equity_or_convertible_scope_blocks_pure_bond_classification(self):
        scopes = ['本基金可投资股票、债券。',
                  '投资范围包括国债、金融债和可转换债券。',
                  '本基金投资于债券，可配置可交换债券。',
                  '本基金不投资股票，但可以投资可转债。',
                  '本基金不投资股票但可以投资可转换公司债券。',
                  '本基金股票投资比例不超过20%。']
        for kind in ('债券型-中短债', '债券型-长债'):
            for scope in scopes:
                with self.subTest(kind=kind, scope=scope):
                    result = self.fetch(html=profile(kind, scope))
                    self.assertFalse(result['classification_verified'])
                    self.assertFalse(result['scope_verified'])
                    self.assertTrue(result['scope_conflict'])
                    self.assertIn('classification_scope_conflict', result['unknown_flags'])
                    self.assertIn('classification_unverified', result['unknown_flags'])
                    self.assertIn('冲突', result['classification_evidence'])

    def test_explicit_negative_clauses_are_not_positive_scope_permissions(self):
        scopes = ['本基金不投资股票，不参与可转债、可交换债券投资。',
                  '投资范围不包括股票、可转换债券及可交换债券。',
                  '投资于各类债券（不含可转换债券、可交换债券），不参与股票投资。',
                  '本基金不能投资股票，禁止投资可转债及可交换债券。',
                  '本基金不允许投资股票，不可投资可转债及可交换债券。',
                  '本基金投资于国债等债券，可转换债券和可交换债券除外；不投资股票。']
        for scope in scopes:
            with self.subTest(scope=scope):
                result = self.fetch(html=profile('债券型-长债', scope))
                self.assertTrue(result['classification_verified'])
                self.assertTrue(result['scope_verified'])
                self.assertFalse(result['scope_conflict'])
                self.assertNotIn('investment_scope_unverified', result['unknown_flags'])

    def test_convertible_exclusion_and_its_separated_pure_debt_part_do_not_conflict(self):
        for scope in ('本基金投资于国内债券（可转债除外），不投资股票。',
                      '本基金可投资可分离交易可转债的纯债部分，不投资股票。',
                      '本基金可投资可分离交易可转债的纯债，不投资股票。'):
            with self.subTest(scope=scope):
                result = self.fetch(html=profile('债券型-长债', scope))
                self.assertTrue(result['classification_verified'])
                self.assertFalse(result['scope_conflict'])
                self.assertFalse(result['scope_verified'])  # Full three-group exclusions were not established.

    def test_real_scope_pure_debt_component_without_bufen_does_not_reject_fund(self):
        # Public 000037/000084 F10 wording observed during source acceptance.
        scopes = [
            '本基金投资于具有良好流动性的金融工具,包括国债、地方政府债、金融债、企业债、公司债、'
            '政策性金融债、央行票据、中期票据、短期融资券(包括超短期融资券)、可分离交易可转债的纯债、'
            '资产支持证券、次级债、债券回购、同业存单、银行存款。 '
            '基金不投资于股票,也不投资于可转换债券(可分离交易可转债的纯债部分除外)、可交换债券。',
            '本基金主要投资于短期融资券和超级短期融资券。本基金的投资范围为具有良好流动性的金融工具,'
            '包括国内依法发行上市的短期融资券、超级短期融资券、国家债券、金融债券、次级债券、'
            '中央银行票据、企业债券、公司债券、中期票据、可分离交易可转债的纯债、资产支持证券、'
            '回购和银行存款等金融工具以及法律法规或中国证监会允许基金投资的其他固定收益类证券。 '
            '本基金不直接从二级市场买入股票、权证等权益类证券,不参与一级市场的新股申购、增发新股、'
            '可转换债券以及可分离交易可转债(纯债部分除外),也不投资二级市场的可转换债券。'
        ]
        for scope in scopes:
            with self.subTest(scope=scope):
                result = self.fetch(html=profile('债券型-中短债', scope))
                self.assertTrue(result['classification_verified'], result['classification_evidence'])
                self.assertFalse(result['scope_conflict'])

    def test_permission_for_whole_convertible_or_non_debt_part_remains_a_conflict(self):
        for scope in ('本基金可投资可分离交易可转债。',
                      '本基金可投资可分离交易可转债的纯债以外部分。'):
            with self.subTest(scope=scope):
                result = self.fetch(html=profile('债券型-中短债', scope))
                self.assertFalse(result['classification_verified'])
                self.assertTrue(result['scope_conflict'])

    def test_excluding_only_one_risk_group_does_not_verify_the_whole_pure_scope(self):
        result = self.fetch(html=profile('债券型-长债', '本基金不投资股票。'))
        self.assertTrue(result['classification_verified'])
        self.assertFalse(result['scope_verified'])
        self.assertFalse(result['scope_conflict'])

    def test_fixed_plus_positive_equity_scope_is_not_a_classification_conflict(self):
        result = self.fetch(html=profile('债券型-混合二级', '本基金可投资股票及可转债。'))
        self.assertEqual(result['category'], 'fixed_plus')
        self.assertTrue(result['classification_verified'])
        self.assertFalse(result['scope_conflict'])
        self.assertFalse(result['scope_verified'])
        self.assertIn('investment_scope_unverified', result['unknown_flags'])

    def test_remote_script_is_not_executed(self):
        result = self.fetch(js=script() + ';globalThis.MALICIOUS=true;')
        self.assertEqual(result['code'], '123456')
        with self.assertRaisesRegex(ValueError, '格式无效'):
            self.fetch(js='var fS_name=run_remote_code();')

    def test_code_mismatch_and_conflicting_history_rejected(self):
        with self.assertRaisesRegex(ValueError, '代码'):
            self.fetch(js=script().replace('"123456"', '"000001"'))
        with self.assertRaisesRegex(ValueError, '冲突'):
            data._parse_history('var Data_netWorthTrend=[{"x":1704067200000,"y":1},{"x":1704067200000,"y":2}];')

    def test_missing_profile_stays_unverified(self):
        def source(url):
            if 'pingzhongdata' in url:
                return script()
            raise ValueError('unavailable')
        result = data.fetch_fund('123456', source)
        self.assertFalse(result['classification_verified'])
        self.assertEqual(result['category'], 'unknown')

    def test_real_fhsp_format_matches_ex_date_and_divides_ten(self):
        html = '<table><tr><th>年份</th><th>权益登记日</th><th>除息日</th><th>每10份分红</th><th>分红发放日</th></tr><tr><td>2026年</td><td>2026-10-22</td><td>2026-10-22</td><td>每10份派现金0.0800元</td><td>2026-10-23</td></tr></table>'
        self.assertEqual(data._parse_dividends(html), {'2026-10-22': .008})

    def test_blank_chart_amount_uses_exact_dividend_table(self):
        js = script(events={1: '分红：每10份派现金元'})
        plain, issues = data._parse_history(js)
        self.assertTrue(issues)
        day = plain[1]['date']
        rows, issues = data._parse_history(js, {day: .08})
        self.assertFalse(issues)
        self.assertEqual(rows[1]['cash_dividend'], .08)

    def test_dividend_conflict_remains_unverified(self):
        js = script(events={1: '每份派现金0.012元'})
        rows, _ = data._parse_history(js)
        _, issues = data._parse_history(js, {rows[1]['date']: .08})
        self.assertIn('金额冲突', issues[0])

    def test_old_split_does_not_block_a_later_window(self):
        rows = [dict(x=1262304000000, y=1, unitMoney='拆分：每份基金份额折算份'),
                dict(x=1704067200000, y=1.001, unitMoney='')]
        js = 'var Data_netWorthTrend=' + json.dumps(rows) + ';'
        kept, issues = data._parse_history(js, cutoff='2023-01-01')
        self.assertEqual(len(kept), 1)
        self.assertFalse(issues)
        _, issues = data._parse_history(js)
        self.assertTrue(issues)

    def test_annual_fees_nested_scope_and_holding_limit(self):
        html = profile() + '<table><tr><th>管理费率</th><td>0.30%（每年）</td><th>托管费率</th><td>0.05%（每年）</td><th>销售服务费率</th><td>0.00%（每年）</td></tr></table>'
        result = self.fetch(js=script(name='示例一年持有短债A'), html=html)
        self.assertEqual(result['fees']['management'], .003)
        self.assertEqual(result['fees']['custody'], .0005)
        self.assertEqual(result['fees']['sales_service'], 0)
        self.assertTrue(any('不能视作随时可赎' in s for s in result['disclosures']))
        self.assertEqual(data._section('<h4><label>投资范围</label><label></label></h4><p>国内债券</p><h4>投资策略</h4>', '投资范围'), '国内债券')

    def test_real_directory_fine_types_select_all_four_pools(self):
        rows = [[str(120000+i), 'a', name, kind, 'a'] for i, (name, kind) in enumerate([
            ('示例短债A', '债券型-中短债'), ('示例纯债A', '债券型-长债'),
            ('示例增强信用债券A', '债券型-混合一级'), ('示例增强债券A', '债券型-混合二级'),
            ('示例偏债混合A', '混合型-偏债'), ('示例国债指数A', '指数型-固收'),
            ('示例灵活混合A', '混合型-灵活'), ('示例海外债A', 'QDII-纯债')])]
        values = data.discover(lambda _: 'var r='+json.dumps(rows)+';')
        self.assertEqual([row['category'] for row in values],
                         ['short_bond', 'intermediate_bond', 'fixed_plus', 'fixed_plus', 'fixed_plus', 'bond_index'])
        self.assertFalse(any(row['classification_verified'] for row in values))

    def test_f10_fine_types_verify_fixed_plus_and_bond_index(self):
        for kind, category in [('债券型-混合一级', 'fixed_plus'), ('债券型-混合二级', 'fixed_plus'),
                               ('混合型-偏债', 'fixed_plus'), ('指数型-固收', 'bond_index')]:
            with self.subTest(kind=kind):
                result = self.fetch(js=script(name='示例产品A'), html=profile(kind))
                self.assertTrue(result['classification_verified'])
                self.assertEqual(result['category'], category)

    def test_name_scope_and_flat_prices_cannot_verify_generic_fund_type(self):
        for name, kind in [('示例低波纯债A', '债券型'), ('示例固收加A', '混合型-灵活'),
                           ('示例国债指数A', '债券型')]:
            with self.subTest(name=name):
                result = self.fetch(js=script(name=name), html=profile(kind,
                    '本基金不投资股票，不投资可转换债券、可交换债券。'))
                self.assertFalse(result['classification_verified'])

    def test_index_requires_explicit_bond_tracking_evidence_not_just_benchmark(self):
        benchmark = '<table><tr><th>业绩比较基准</th><td>中债-1-3年国开行债券指数收益率</td></tr></table>'
        result = self.fetch(js=script(name='示例国开指数A'), html=profile('债券型')+benchmark)
        self.assertFalse(result['classification_verified'])
        tracking = '<table><tr><th>跟踪标的</th><td>中债-1-3年国开行债券指数</td></tr></table>'
        result = self.fetch(js=script(name='示例国开指数A'), html=profile('债券型')+tracking)
        self.assertTrue(result['classification_verified'])
        self.assertEqual(result['category'], 'bond_index')
        self.assertEqual(result['tracking_index'], '中债-1-3年国开行债券指数')

    def test_equity_tracking_never_promotes_a_bond_candidate_to_bond_index(self):
        tracking = '<table><tr><th>跟踪标的</th><td>沪深300股票指数</td></tr></table>'
        result = self.fetch(js=script(name='示例指数A'), html=profile('债券型')+tracking)
        self.assertFalse(result['classification_verified'])

    def test_profile_metadata_keeps_scale_currency_date_and_manager_identity(self):
        html = profile() + ('<table><tr><th>净资产规模</th><td>8.69亿元（截止至：2026年09月30日）'
            '<th>份额规模</th><td>9.11亿份</td></tr><tr><th>成立日期/规模</th><td>2013年09月25日 / 3.133亿份</td>'
            '<th>基金经理人</th><td><a href="//fund.eastmoney.com/manager/123.html">张甲</a> '
            '<a href="//fund.eastmoney.com/manager/456.html">李乙</a></td></tr>'
            '<tr><th>跟踪标的</th><td>该基金无跟踪标的</td><th>申购状态</th><td>暂停申购</td></tr>'
            '<tr><th>基金管理人</th><td><a href="company.html">示例基金管理公司</a></td></tr></table>')
        result = self.fetch(html=html)
        self.assertEqual(result['asset_scale'], 869000000)
        self.assertEqual(result['scale_as_of'], '2026-09-30')
        self.assertEqual(result['inception_date'], '2013-09-25')
        self.assertEqual(result['manager'], '张甲、李乙')
        self.assertEqual(result['management_company'], '示例基金管理公司')
        self.assertEqual(result['managers'], [{'name': '张甲', 'id': '123'}, {'name': '李乙', 'id': '456'}])
        self.assertEqual(result['purchase_status'], '暂停申购')
        self.assertIsNone(result['tracking_index'])
        metadata = result['screening_metadata']
        self.assertEqual(metadata['asset_scale']['currency'], 'CNY')
        self.assertEqual(metadata['asset_scale']['unit'], '元')
        self.assertIsNone(metadata['managers']['as_of'])
        self.assertFalse(metadata['managers']['tenure_verified'])
        for field in metadata.values():
            self.assertIn('source_url', field)
            self.assertIn('as_of', field)
            self.assertIn('checked_at', field)

    def test_missing_metadata_is_null_and_navigation_is_not_purchase_evidence(self):
        result = self.fetch(html=profile()+'<a href="somewhere.html">开放申购</a>')
        for key in ('asset_scale', 'scale_as_of', 'inception_date', 'manager', 'managers', 'tracking_index', 'purchase_status'):
            self.assertIsNone(result[key])
        self.assertIsNone(result['screening_metadata']['asset_scale']['as_of'])

    def test_profile_currency_units_are_not_guessed_from_shares(self):
        self.assertEqual(data._profile_scale('12,345.6万元（截止至2026年09月30日）'), 123456000)
        self.assertEqual(data._profile_scale('1.2万亿元'), 1200000000000)
        self.assertIsNone(data._profile_scale('10.12亿份'))
        self.assertIsNone(data._profile_date('2999年01月01日'))

    def test_extended_history_retains_five_real_years_without_filling(self):
        now = datetime.now(timezone.utc)
        rows = [dict(x=int((now-timedelta(days=days)).timestamp()*1000), y=1, unitMoney='')
                for days in (2400, 2100, 1900, 1800, 1)]
        js = 'var fS_name="历史样本A";var fS_code="123456";var Data_netWorthTrend='+json.dumps(rows)+';'
        result = self.fetch(js=js)
        self.assertEqual(len(result['nav_history']), 4)
        self.assertLess(result['nav_history'][0]['date'], (now-timedelta(days=5*366)).date().isoformat())
        self.assertIn('2200', result['history_window_note'])

    def test_public_profile_code_mismatch_rejected(self):
        html = profile()+'<table><tr><th>基金代码</th><td>000001（前端）</td></tr></table>'
        with self.assertRaisesRegex(ValueError, '档案基金代码'):
            self.fetch(html=html)

    def test_specialized_debt_types_are_candidates_but_need_scope_evidence(self):
        rows = [['123450', 'a', '信用产品A', '债券型-信用债', 'a'],
                ['123451', 'b', '政策金融产品A', '债券型-利率债', 'b']]
        candidates = data.discover(lambda _: 'var r='+json.dumps(rows)+';')
        self.assertEqual([row['category'] for row in candidates], ['intermediate_bond']*2)
        for kind in data.SPECIALIZED_BOND_TYPES:
            with self.subTest(kind=kind):
                result = self.fetch(js=script(name='示例债券A'), html=profile(kind, ''))
                self.assertFalse(result['classification_verified'])
                self.assertEqual(result['category'], 'intermediate_bond')

    def test_specialized_type_and_actual_equity_exclusion_verify_pool_without_guessing_duration(self):
        for kind, scope in [('债券型-信用债', '本基金投资范围包括国债、企业债、可分离交易可转债的纯债部分。'
                '本基金不投资于股票、权证等资产,可转债仅投资可分离交易可转债的纯债部分。'),
                ('债券型-利率债', '本基金投资范围包括政策性金融债、国债、银行存款。本基金不参与股票资产的投资。')]:
            with self.subTest(kind=kind):
                result = self.fetch(js=script(name='示例债券A'), html=profile(kind, scope))
                self.assertTrue(result['classification_verified'])
                self.assertEqual(result['category'], 'intermediate_bond')
                self.assertIn('实际久期', result['classification_evidence'])
                self.assertFalse(result['scope_verified'])  # No fabricated complete three-asset exclusion.

    def test_new_pure_component_grammar_does_not_imply_whole_convertible_permission(self):
        for component in ('可分离交易的可转债中的纯债部分', '可分离交易可转债的纯债部分',
                          '分离交易可转换债券(纯债部分)', '可分离交易可转债的纯债部分等债券资产'):
            with self.subTest(component=component):
                scope = ('本基金投资于固定收益工具,包括国债、'+component+'、银行存款。'
                         '本基金不投资于股票、可转换债券、可交换债券。')
                result = self.fetch(html=profile('债券型-长债', scope))
                self.assertTrue(result['classification_verified'])
                self.assertFalse(result['scope_conflict'])

    def test_whole_convertible_and_exchangeable_permissions_still_conflict_after_component_removal(self):
        for kind in ('债券型-长债', '债券型-中短债', '债券型-信用债', '债券型-利率债'):
            for whole in ('可交换债券', '可转换债券(含可分离交易可转债)'):
                with self.subTest(kind=kind, whole=whole):
                    scope = ('本基金投资范围包括国债、分离交易可转换债券的纯债部分、'+whole+'。'
                             '本基金不投资股票。')
                    result = self.fetch(js=script(name='示例债券A'), html=profile(kind, scope))
                    self.assertFalse(result['classification_verified'])
                    self.assertTrue(result['scope_conflict'])

    def test_mixed_first_level_type_never_becomes_pure_due_to_name_or_equity_exclusion(self):
        scope = ('本基金投资范围包括债券、可转换债券、可交换债券。'
                 '本基金不投资股票,可转债转股形成的股票将在10个交易日内卖出。')
        result = self.fetch(js=script(name='示例信用纯债A'), html=profile('债券型-混合一级', scope))
        self.assertEqual(result['category'], 'fixed_plus')
        self.assertTrue(result['classification_verified'])


if __name__ == '__main__':
    unittest.main()
