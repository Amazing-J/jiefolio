import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import Store
from wealth_steward import asset_update_summary


AS_OF = '2026-11-09T15:00:00+08:00'


def position(ident='p', provider='yahoo', **changes):
    result = dict(id=ident, account_id='a', account='测试账户', provider=provider,
                account_sync_provider=None, quote_date='2026-11-06',
                updated_at='2026-11-08T10:00:00+08:00', is_snapshot=False,
                amount_only=False, sync_error='', asset_class='equity')
    return {**result, **changes}


def state(positions=(), **changes):
    result = dict(as_of=AS_OF, positions=list(positions), settings={},
                  accounts=[{'id': 'a', 'name': '测试账户'}], sync={})
    return {**result, **changes}


class AssetUpdateSummaryTests(unittest.TestCase):
    def test_response_clock_is_never_a_record_or_success_time(self):
        data = state([position(), position('manual', 'manual',
                     quote_date='2026-10-31', updated_at='2026-11-07T10:00:00+08:00')])
        before = copy.deepcopy(data)
        result = asset_update_summary(data)
        self.assertEqual(result['last_record_update_at'], '2026-11-08T10:00:00+08:00')
        self.assertIsNone(result['last_successful_sync_at'])
        self.assertEqual(result['quote_date_min'], '2026-11-06')
        self.assertEqual(result['manual_date_min'], '2026-10-31')
        self.assertEqual(result['coverage']['automatic'], 1)
        self.assertEqual(result['coverage']['manual'], 1)
        self.assertEqual(data, before)

    def test_finished_failed_sync_does_not_invent_success(self):
        data = state([position()])
        data['sync'] = dict(running=False, started_at='2026-11-09T14:00:00+08:00',
                            finished_at='2026-11-09T14:02:00+08:00',
                            results=[{'ok': False, 'error': 'offline'}])
        result = asset_update_summary(data)
        self.assertEqual(result['last_sync_attempt_at'], data['sync']['started_at'])
        self.assertEqual(result['last_sync_finished_at'], data['sync']['finished_at'])
        self.assertIsNone(result['last_successful_sync_at'])
        self.assertEqual(result['status'], 'error')
        self.assertEqual(result['sync_result_counts'], {'succeeded': 0, 'failed': 1})

    def test_connection_check_and_broker_snapshot_are_not_market_or_success_dates(self):
        p = position(account_sync_provider='futu', quote_date='2026-11-08')
        result = asset_update_summary(state([p]), [{'provider': 'futu', 'last_sync': '2026-11-09T14:00:00+08:00'}])
        self.assertIsNone(result['quote_date_min'])
        self.assertEqual(result['broker_snapshot_date_min'], '2026-11-08')
        self.assertEqual(result['sources'][0]['last_connection_check_at'], '2026-11-09T14:00:00+08:00')
        self.assertIsNone(result['last_successful_sync_at'])

    def test_desktop_observation_ignores_retired_cache_errors_and_pending_reads(self):
        data = state([position(account_sync_provider='tos')])
        data['settings'] = {
            'legacy_binding_tos': dict(account_id='a', enabled=True,
                last_success='2026-11-08T16:32:05+08:00',
                last_observed_at='2026-11-08T08:31:30+00:00',
                last_attempt='2026-11-09T14:00:00+08:00', last_error='客户端离线'),
            'legacy_binding_richeasy': dict(account_id='a', enabled=True,
                last_error='富易未运行',request_id='old',completed_request_id='older',
                last_success='2026-11-09T14:30:00+08:00',
                last_read_at='2026-11-09T14:29:00+08:00',
                last_observation={'cache_modified_at': '2026-11-07T12:18:39+08:00'})}
        result = asset_update_summary(data)
        sources = {s['provider']: s for s in result['sources']}
        self.assertEqual(result['last_successful_sync_at'], '2026-11-08T16:32:05+08:00')
        self.assertEqual(result['quote_date_min'], '2026-11-06')
        self.assertEqual(sources['tos']['last_observed_at'], '2026-11-08T16:31:30+08:00')
        self.assertEqual(sources['tos']['status'], 'error')
        self.assertNotIn('richeasy',sources)
        self.assertEqual(result['source_errors'],1)
        del data['settings']['legacy_binding_tos']
        result = asset_update_summary(data,[{'provider':'richeasy','last_sync':AS_OF}])
        self.assertEqual(result['source_errors'],0)
        self.assertEqual(result['status'],'ready')
        self.assertIsNone(result['last_successful_sync_at'])
        self.assertFalse(any(s['pending'] for s in result['sources']))

    def test_future_invalid_and_timezone_ambiguous_values_are_excluded(self):
        data = state([position(quote_date='2026-11-10', updated_at='2026-11-10T00:00:00+08:00'),
                      position('bad', 'manual', quote_date='broken', updated_at='2026-11-09T13:00:00')])
        data['sync'] = {'started_at': 'not-a-date', 'finished_at': '2026-11-10T10:00:00+08:00'}
        result = asset_update_summary(data)
        self.assertIsNone(result['last_record_update_at'])
        self.assertIsNone(result['last_sync_attempt_at'])
        self.assertIsNone(result['last_sync_finished_at'])
        self.assertIsNone(result['quote_date_max'])
        self.assertIsNone(result['manual_date_max'])
        self.assertEqual(result['coverage']['missing_dates'], 2)
        self.assertEqual(result['status'], 'partial')

    def test_timestamp_order_is_compared_in_one_timezone(self):
        data = state([position(), position('utc', updated_at='2026-11-08T03:00:00+00:00')])
        self.assertEqual(asset_update_summary(data)['last_record_update_at'], '2026-11-08T11:00:00+08:00')

    def test_tos_cash_snapshot_does_not_move_stock_quote_session_date(self):
        data = state([position(account_sync_provider='tos'),
                      position('cash', account_sync_provider='tos', asset_class='cash', quote_date='2026-11-08')])
        result = asset_update_summary(data)
        self.assertEqual(result['quote_date_min'], '2026-11-06')
        self.assertEqual(result['quote_date_max'], '2026-11-06')
        self.assertEqual(result['broker_snapshot_date_max'], '2026-11-08')
        self.assertEqual(result['coverage']['valid_quote_dates'], 1)
        self.assertEqual(result['coverage']['valid_broker_snapshot_dates'], 1)

    def test_tos_client_stock_read_date_is_separate_from_independent_fallback_quote(self):
        data = state([position(account_sync_provider='tos', quote_date='2026-11-09',
                               quote_source='嘉信 · Mac 客户端 · 最新持仓价'),
                      position('fallback', account_sync_provider='tos', quote_source='prior quote')])
        result = asset_update_summary(data)
        self.assertEqual(result['quote_date_max'], '2026-11-06')
        self.assertEqual(result['broker_snapshot_date_min'], '2026-11-09')
        self.assertEqual(result['coverage']['valid_quote_dates'], 1)
        self.assertEqual(result['coverage']['valid_broker_snapshot_dates'], 1)

    def test_bad_rich_cache_metadata_is_graceful_and_never_claims_ready_assets(self):
        data = state(settings={'legacy_binding_richeasy': {
            'account_id': 'a', 'enabled': True, 'last_observation': 'corrupt',
            'last_success': '2026-11-09T14:00:00+08:00'}})
        result = asset_update_summary(data)
        self.assertIsNone(result['last_successful_sync_at'])
        self.assertEqual(result['status'], 'empty')
        self.assertEqual(result['sources'], [])

    def test_fx_reference_day_is_separate_and_cannot_create_capture_time(self):
        data = state([position()], fx={
            'CNY': {'as_of': '2026-11-09'}, 'USD': {'as_of': '2026-11-06'},
            'HKD': {'as_of': '2026-11-10'}, 'bad': {'as_of': 'invalid'}})
        result = asset_update_summary(data)
        self.assertEqual(result['fx_date_min'], '2026-11-06')
        self.assertEqual(result['fx_date_max'], '2026-11-06')
        fx = [s for s in result['sources'] if s['mode'] == 'reference_fx']
        self.assertEqual(len(fx), 3)
        self.assertTrue(all(s['last_record_update_at'] is None for s in fx))
        self.assertTrue(all(s['last_successful_sync_at'] is None for s in fx))

    def test_empty_store_does_not_claim_current_assets(self):
        result = asset_update_summary(state())
        self.assertEqual(result['status'], 'empty')
        self.assertIsNone(result['last_record_update_at'])
        self.assertEqual(result['sources'], [])

    def test_persisted_fx_error_is_visible_after_sync_memory_is_reset(self):
        data = state([position()], sync={}, fx={
            'USD': {'as_of': '2026-11-06', 'error': '汇率更新失败，保留旧值'}})
        result = asset_update_summary(data)
        self.assertEqual(result['coverage']['errors'], 0)
        self.assertEqual(result['sync_result_counts']['failed'], 0)
        self.assertEqual(result['source_errors'], 1)
        self.assertEqual(result['status'], 'error')
        self.assertEqual(result['fx_date_min'], '2026-11-06')

    def test_synthetic_store_summary_is_read_only_tenant_scoped_and_tracks_removal(self):
        with tempfile.TemporaryDirectory() as tmp:
            stores = [Store(Path(tmp)/name, seed=False) for name in ['one.db', 'two.db']]
            own, other = stores
            with own.db() as db:
                db.execute("INSERT INTO fx VALUES('CNY',1,'2026-11-09','test','')")
            pid = own.save_position(dict(account='独立测试账户', name='测试现金', currency='CNY',
                       quantity=1, price=100, asset_class='cash', provider='manual', quote_date='2026-11-01'))
            removed = own.save_position(dict(account='独立测试账户', name='已删除记录', currency='CNY',
                       quantity=1, price=50, asset_class='cash', provider='manual', quote_date='2026-11-01'))
            with own.db() as db:
                db.execute('UPDATE positions SET updated_at=?,quote_date=? WHERE id=?',
                           ('2026-11-07T12:00:00+08:00', 'broken', pid))
                db.execute('UPDATE positions SET active=0,updated_at=? WHERE id=?',
                           ('2026-11-08T12:00:00+08:00', removed))
                before = {table: [tuple(r) for r in db.execute('SELECT * FROM '+table)]
                          for table in ['positions', 'ledger', 'settings']}
            with patch('app.now', return_value=AS_OF):
                result = own.overview()
            self.assertEqual(result['total'], 100)
            self.assertEqual(result['asset_update_summary']['last_record_update_at'], '2026-11-08T12:00:00+08:00')
            self.assertEqual(result['asset_update_summary']['coverage']['missing_dates'], 1)
            self.assertIsNone(result['steward']['oldest_valuation'])
            self.assertEqual(other.overview()['asset_update_summary']['coverage']['total'], 0)
            with own.db() as db:
                after = {table: [tuple(r) for r in db.execute('SELECT * FROM '+table)] for table in before}
            self.assertEqual(before, after)

    def test_removing_an_asset_records_the_actual_change_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp)/'isolated.db', seed=False)
            with store.db() as db:
                db.execute("INSERT INTO fx VALUES('CNY',1,'2026-11-09','test','')")
            with patch('app.now', return_value='2026-11-07T12:00:00+08:00'):
                ident = store.save_position(dict(account='测试账户', name='测试现金', currency='CNY',
                    quantity=1, price=100, asset_class='cash', provider='manual', quote_date='2026-11-01'))
            with patch('app.now', return_value=AS_OF):
                store.remove_position(ident)
                result = store.overview()
            self.assertEqual(result['total'], 0)
            self.assertEqual(result['asset_update_summary']['last_record_update_at'], AS_OF)
            self.assertEqual(result['asset_update_summary']['coverage']['total'], 0)


if __name__ == '__main__':
    unittest.main()
