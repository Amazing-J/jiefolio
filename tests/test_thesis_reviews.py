"""Real isolated Stores; review writes cannot touch accounts or original reasons."""
import copy
from datetime import date, timedelta
import json
from pathlib import Path
import tempfile
import unittest

from app import Store
from portfolio_tools import today
import thesis_reviews as reviews


def fixture(symbol='TEST', currency='USD'):
    day = date.fromisoformat(today())
    year = day.year-2
    report = dict(period_start=f'{year}-01-01', period_end=f'{year}-12-31',
        period_type='annual', published_at=f'{year+1}-03-20', currency='CNY',
        unit='currency_units', scope='consolidated', net_income_definition='total_net_income',
        source='合成财务来源', source_url=f'https://example.invalid/financials/{symbol}/{year}',
        revenue=1000, net_income=100, operating_cash_flow=150)
    report['field_evidence'] = {key: dict(report, value=report[key])
                               for key in ('revenue', 'net_income', 'operating_cash_flow')}
    return dict(symbol=symbol, currency=currency, security_type='EQUITY',
        quote=dict(date=(day-timedelta(days=1)).isoformat(), price=50, source='合成报价'),
        history=[dict(date=(day-timedelta(days=1)).isoformat(), close=50)],
        financials=dict(reports=[report]), events=[dict(id='notice1', symbol=symbol, currency=currency,
            kind='announcement_index', title='合成公告索引', date=(day-timedelta(days=1)).isoformat(),
            source='合成公告索引源', url='https://example.invalid/notices/'+symbol,
            original_url='https://example.invalid/documents/'+symbol+'.pdf', original_verified=False,
            pdf_verified=False, discovery_source='合成发现渠道')])


class ThesisReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name)/'one.sqlite3', seed=False)
        self.other = Store(Path(self.tmp.name)/'two.sqlite3', seed=False)
        self.research = fixture()
        with self.store.db() as db:
            reviews.init_schema(db)
            for currency, rate in (('CNY', 1), ('USD', 7), ('HKD', .9)):
                db.execute('INSERT INTO fx VALUES(?,?,?,?,?)', (currency, rate, today(), 'fixture', ''))
            aid = self.store.account(db, '隔离合成账户', 'USD')
        self.store.save_position(dict(account_id=aid, name='合成公司', symbol='TEST', quote_symbol='TEST',
            currency='USD', asset_class='equity', strategy='direct', provider='yahoo',
            quantity=10, price=50, cost_basis=400, quote_date=today()))
        self.cache(self.store, self.research)
        self.note(self.store, '我手工填写的原始理由')

    def tearDown(self):
        self.tmp.cleanup()

    def cache(self, store, research, symbol='TEST', currency='USD'):
        with store.db() as db:
            db.execute('INSERT OR REPLACE INTO stock_research_cache VALUES(?,?,?,?,?)',
                (symbol, currency, json.dumps(research, ensure_ascii=False), today()+'T10:00:00+08:00', ''))

    def note(self, store, reason, symbol='TEST', currency='USD'):
        with store.db() as db:
            db.execute('INSERT OR REPLACE INTO stock_research_notes VALUES(?,?,?,?,?,?)',
                (symbol, currency, reason, today(), json.dumps({'max_drawdown_percent': 20}), today()+'T09:00:00+08:00'))

    def data(self, **kwargs):
        options = reviews.evidence_options(self.research)
        result = dict(symbol='TEST', currency='USD', status='needs_review', note='我核对后认为仍需观察现金流。',
                      evidence_ids=[options[0]['id']])
        result.update(kwargs)
        return result

    def digest(self):
        names = ('accounts', 'positions', 'ledger', 'snapshots', 'portfolio_baseline', 'settings',
                 'monthly_archives', 'watchlist', 'market_profiles', 'stock_research_notes',
                 'stock_research_cache', 'stock_research_reports')
        with self.store.db() as db:
            return {name: [tuple(row) for row in db.execute('SELECT * FROM '+name)] for name in names}

    def test_citation_ids_are_deterministic_and_change_with_full_evidence(self):
        before = copy.deepcopy(self.research)
        one = reviews.evidence_options(self.research)
        two = reviews.evidence_options(json.loads(json.dumps(self.research)))
        self.assertEqual(one, two)
        self.assertEqual(self.research, before)
        self.assertTrue(all(item['id'].startswith('ev_') for item in one))
        self.assertEqual(len({item['id'] for item in one}), len(one))
        changed = copy.deepcopy(self.research)
        changed['events'][0]['original_verified'] = True
        changed_ids = {item['id'] for item in reviews.evidence_options(changed)}
        notice = next(item for item in one if item['kind'] == 'announcement_index')
        self.assertNotIn(notice['id'], changed_ids)
        changed = copy.deepcopy(self.research)
        changed['financials']['reports'][0]['revenue'] = 1100
        changed['financials']['reports'][0]['field_evidence']['revenue']['value'] = 1100
        old_report = next(item for item in one if item['kind'] == 'financial_report')
        self.assertNotIn(old_report['id'], {item['id'] for item in reviews.evidence_options(changed)})

    def test_options_require_actual_publication_and_exact_event_identity(self):
        value = copy.deepcopy(self.research)
        value['financials']['reports'][0].pop('published_at')
        for owner in value['financials']['reports'][0]['field_evidence'].values():
            owner.pop('published_at')
        for symbol in (None, 'OTHER'):
            value['events'][0]['symbol'] = symbol
            self.assertEqual(reviews.evidence_options(value), [])
        value['evidence'] = [dict(source='来源', source_url='https://example.invalid/proof', date=today())]
        self.assertEqual(reviews.evidence_options(value), [], 'a period/observation date is not publication proof')

    def test_unknown_invalid_and_future_sources_are_not_options(self):
        value = fixture()
        future = (date.fromisoformat(today())+timedelta(days=1)).isoformat()
        value['events'][0]['date'] = future
        value['financials']['reports'][0]['published_at'] = future
        for owner in value['financials']['reports'][0]['field_evidence'].values():
            owner['published_at'] = future
        self.assertFalse(reviews.evidence_options(value))
        value = fixture(); value['events'][0]['url'] = 'http://example.invalid/untrusted'
        self.assertFalse(any(item['kind'] == 'announcement_index' for item in reviews.evidence_options(value)))

    def test_save_freezes_user_choice_reason_selected_citations_and_dates(self):
        options = reviews.evidence_options(self.research)
        event = next(item for item in options if item['kind'] == 'announcement_index')
        metric = next(item for item in options if item.get('metric') == 'revenue')
        before = self.digest()
        payload = self.data(status='supported', note='这是我人工选择的支持判断。',
                            evidence_ids=[event['id'], metric['id']])
        original = copy.deepcopy(payload)
        saved = reviews.save(self.store, payload)
        self.assertTrue(saved['ok'])
        item = saved['review']
        self.assertEqual(item['status'], 'supported')
        self.assertEqual(item['judgment_source'], 'user')
        self.assertEqual(item['original_reason'], '我手工填写的原始理由')
        self.assertEqual(item['original_thesis']['conditions']['max_drawdown_percent'], 20)
        self.assertEqual(item['evidence'], [event, metric])
        self.assertFalse(item['evidence'][0]['original_verified'])
        self.assertFalse(item['evidence'][0]['pdf_verified'])
        self.assertEqual(item['data_context']['quote_date'], self.research['quote']['date'])
        self.assertEqual(item['data_context']['report_dates'], [self.research['financials']['reports'][0]['period_end']])
        self.assertEqual(payload, original)
        self.assertEqual(before, self.digest(), 'only the new manual-review table may change')

    def test_frozen_copy_survives_note_and_cache_changes_and_result_mutation(self):
        metric = next(item for item in reviews.evidence_options(self.research) if item.get('metric') == 'revenue')
        saved = reviews.save(self.store, self.data(evidence_ids=[metric['id']]))['review']
        saved['evidence'][0]['value'] = 999
        self.note(self.store, '后来改写的原始理由')
        changed = fixture(); changed['financials']['reports'][0]['revenue'] = 2000
        self.cache(self.store, changed)
        frozen = reviews.list_reviews(self.store, 'TEST', 'USD')[0]
        self.assertEqual(frozen['original_reason'], '我手工填写的原始理由')
        self.assertEqual(frozen['evidence'][0]['value'], 1000)
        frozen['note'] = '本地副本改动'
        self.assertNotEqual(reviews.list_reviews(self.store, 'TEST', 'USD')[0]['note'], '本地副本改动')

    def test_forged_or_stale_evidence_ids_are_rejected_without_writes(self):
        options = reviews.evidence_options(self.research)
        metric = next(item for item in options if item.get('metric') == 'revenue')
        changed = fixture(); changed['financials']['reports'][0]['revenue'] = 2000
        changed['financials']['reports'][0]['field_evidence']['revenue']['value'] = 2000
        self.cache(self.store, changed)
        for ids in (['ev_forged'], [metric['id']]):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                reviews.save(self.store, self.data(evidence_ids=ids))
        self.assertEqual(reviews.list_reviews(self.store, 'TEST', 'USD'), [])

    def test_another_store_has_no_access_to_this_stores_cache_reason_or_history(self):
        saved = reviews.save(self.store, self.data())['review']
        with self.assertRaises(ValueError):
            reviews.save(self.other, self.data())
        self.assertEqual(reviews.list_reviews(self.other, 'TEST', 'USD'), [])
        other_data = fixture(); other_data['events'][0]['source'] = '另一个用户取得的来源'
        self.cache(self.other, other_data)
        self.note(self.other, '另一个账本的理由')
        own_event = next(item for item in reviews.evidence_options(self.research) if item['kind'] == 'announcement_index')
        with self.assertRaises(ValueError):
            reviews.save(self.other, self.data(evidence_ids=[own_event['id']]))
        own_id = reviews.evidence_options(other_data)[0]['id']
        new = reviews.save(self.other, self.data(evidence_ids=[own_id]))['review']
        self.assertEqual(new['original_reason'], '另一个账本的理由')
        self.assertNotEqual(new['id'], saved['id'])

    def test_cache_row_and_embedded_identity_must_both_match_exactly(self):
        for update in ({'symbol': 'OTHER'}, {'currency': 'CNY'}):
            bad = copy.deepcopy(self.research); bad.update(update)
            self.cache(self.store, bad)
            with self.subTest(update=update), self.assertRaises(ValueError):
                reviews.save(self.store, self.data())
        with self.assertRaises(ValueError):
            reviews.save(self.store, self.data(symbol='TEST', currency='CNY'))

    def test_canonical_alias_resolves_to_exact_current_cache(self):
        value = fixture('600900.SS', 'CNY')
        self.cache(self.store, value, '600900.SS', 'CNY')
        self.note(self.store, '人民币来源的理由', '600900.SS', 'CNY')
        option = reviews.evidence_options(value)[0]
        item = reviews.save(self.store, self.data(symbol='SH.600900', currency='CNY',
                                                  evidence_ids=[option['id']]))['review']
        self.assertEqual(item['symbol'], '600900.SS')
        self.assertEqual(reviews.list_reviews(self.store, '600900.SH', 'CNY')[0]['id'], item['id'])

    def test_status_note_evidence_count_and_unknown_fields_are_strict(self):
        samples = [dict(status='buy'), dict(status=None), dict(note=''), dict(note='  '),
                   dict(note='a'*2001), dict(note=1), dict(evidence_ids=[]),
                   dict(evidence_ids='id'), dict(evidence_ids=[1]),
                   dict(evidence_ids=['x']*13), dict(evidence_ids=['x', 'x']),
                   dict(original_reason='伪造原理由'), dict(account_id='other')]
        for update in samples:
            with self.subTest(update=update), self.assertRaises(ValueError):
                reviews.save(self.store, self.data(**update))
        self.assertFalse(reviews.list_reviews(self.store, 'TEST', 'USD'))

    def test_list_is_newest_first_limited_and_validates_currency(self):
        ids = [reviews.save(self.store, self.data(status=status))['review']['id']
               for status in ('supported', 'needs_review', 'insufficient')]
        listed = reviews.list_reviews(self.store, 'TEST', 'USD', limit=2)
        self.assertEqual([item['id'] for item in listed], ids[::-1][:2])
        for limit in (0, 51, True, '10'):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                reviews.list_reviews(self.store, 'TEST', 'USD', limit)
        with self.assertRaises(ValueError):
            reviews.list_reviews(self.store, 'TEST', 'CNY')

    def test_no_original_note_is_frozen_as_empty_without_inventing_a_reason(self):
        with self.store.db() as db:
            db.execute('DELETE FROM stock_research_notes')
        item = reviews.save(self.store, self.data(status='insufficient'))['review']
        self.assertEqual(item['original_reason'], '')
        self.assertEqual(item['original_thesis']['conditions'], {})


if __name__ == '__main__':
    unittest.main()
