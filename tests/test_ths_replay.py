from tests import support
"""Synthetic phone snapshots only. Replace the tool call or the entire HTTP transport."""
from contextlib import contextmanager
from datetime import datetime, timedelta
import hashlib
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

import app
import collection_workflow
import connectors
import portfolio_tools


A = dict(stockCode='600000', holdQuantity=100, currentPrice=10, costPrice=9, marketValue=1000)
HK = dict(stockCode='00941', holdQuantity=100, currentPrice=12.5, costPrice=10, holdRate=.25, marketValue=1000)
PHONE = '2026-12-18 15:30:00'


def book(rows=(A, HK), cash=500, **changes):
    mv = sum(row['marketValue'] for row in rows)
    data = dict(currency='CNY', holdings=list(rows), availableFunds=cash,
                totalAsset=mv+cash, totalMarketValue=mv, totalLiability=0)
    data.update(changes)
    return data


class ReplayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/'synthetic.db'
        self.at = datetime.fromisoformat('2026-12-18T18:00:00+08:00')

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return self.at.astimezone(tz)

        for module in (app, connectors, portfolio_tools):
            clock = patch.object(module, 'datetime', Clock)
            clock.start()
            self.addCleanup(clock.stop)
        self.books = [dict(id='one', name='模拟一', lastSyncTime=PHONE)]
        self.responses = {'one': book()}
        self.restart()
        with self.store.db() as db:
            db.executemany("INSERT INTO fx VALUES(?,?,?,'fixture','')",
                           [(c, r, app.today()) for c, r in [('USD', 7), ('CNY', 1), ('HKD', .85)]])
            self.aid = self.store.account(db, '本地一', 'CNY')
        self.manager.save('ths_ledger', {})

    def restart(self):
        self.store = support.ScheduledStore(self.path, seed=False)
        self.manager = self.store.integrations
        boundary = patch.object(self.manager, 'ths_mcp_call', side_effect=lambda load: load(self.tool))
        boundary.start()
        self.addCleanup(boundary.stop)

    def tool(self, name, args):
        if name == 'promptAccountSelection':
            return {'fund_key': self.books}
        self.assertEqual(name, 'queryStockPosition')
        return self.responses[args['fundKey']]

    def fetch(self):
        return self.manager.fetch('ths_ledger')['snapshots'][0]

    def seed(self):
        initial = self.fetch()
        self.manager.apply(initial['id'], self.aid, confirmed=True, auto_apply=True)
        return initial

    def update(self):
        with self.store.db() as db:
            return self.manager._account_updates(db)[self.aid]

    def saved(self, include_previews=False):
        tables = ['positions', 'position_links', 'account_links', 'ledger', 'snapshots', 'portfolio_baseline',
                  'monthly_archives', 'external_activity']
        if include_previews:
            tables.append('external_snapshots')
        with self.store.db() as db:
            return {table: list(map(tuple, db.execute('SELECT * FROM '+table))) for table in tables}

    def http_api(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), app.Handler)
        server.store, server.auth = self.store, support.SignedIn()
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def call(path, data=None, status=200):
            http = HTTPConnection('127.0.0.1', server.server_port, timeout=5)
            try:
                http.request('GET' if data is None else 'POST', '/api/'+path,
                             None if data is None else json.dumps(data),
                             {'Origin': 'http://127.0.0.1:'+str(server.server_port),
                              'Content-Type': 'application/json', 'X-JieFolio-App': '1'})
                reply = http.getresponse()
                body = json.load(reply)
                self.assertEqual(reply.status, status, body)
                return body
            finally:
                http.close()

        return call

    def test_repeat_through_handler_preserves_confirmation_and_dates(self):
        call = self.http_api()
        def read():
            return call('connections/fetch', dict(provider='ths_ledger'))['snapshots'][0]

        first = read()
        args = dict(snapshot_id=first['id'], account_id=self.aid, confirmed=True, auto_apply=True)
        self.assertTrue(call('connections/apply', args)['ok'])
        account = call('collection')['accounts'][0]
        self.assertTrue(account['automatic_allowed'])
        confirmed = call('collection', dict(action='account', account_id=self.aid, confirmed=True,
                                            method='automatic', signature=account['signature']))['accounts'][0]
        before = self.saved()
        self.at += timedelta(days=1)
        self.books[0].update(lastSyncTime='2026-12-18T07:30:00Z', name='显示名变化')
        self.responses['one'] = book([dict(HK, costPrice='10.00', holdRate='0.250'), A])
        next_read = read()
        args['snapshot_id'] = next_read['id']
        preview = call('connections/preview', args)
        self.assertTrue(preview['no_new_upload'])
        self.assertEqual(preview['as_of'], first['as_of'])
        self.assertEqual(preview['checked_at'], app.now())
        self.assertEqual(preview['positions'], first['positions'])
        call('connections/apply', dict(args, confirmed=False), 400)
        applied = call('connections/apply', args)
        self.assertTrue(applied['unchanged'] and applied['no_new_upload'])
        self.assertEqual(self.saved(), before)
        current = call('collection')['accounts'][0]
        self.assertTrue(current['confirmed'])
        self.assertEqual(current['confirmed_at'], confirmed['confirmed_at'])
        self.assertEqual(current['signature'], confirmed['signature'])
        self.assertEqual(current['broker_status'], account['broker_status'])
        self.responses['one'] = book(cash=501, totalAsset=2500)
        rejected = read()
        self.assertTrue(rejected['blocked'])
        call('connections/apply', dict(args, snapshot_id=rejected['id']), 400)
        self.assertEqual(self.saved(), before)
        self.responses['one'] = book(cash=501)
        changed = read()
        self.assertFalse(changed['blocked'])
        self.assertNotIn('no_new_upload', changed)
        self.assertEqual(self.saved(), before)
        confirm = dict(args, snapshot_id=changed['id'])
        call('connections/apply', dict(confirm, confirmed=False), 400)
        self.assertEqual(self.saved(), before)
        self.assertTrue(call('connections/apply', confirm)['committed'])
        self.assertEqual(self.update()['outcome'], 'updated')

    def legacy_rejection(self, *, with_values=False):
        # Stage the historical payload without adding evidence to a signed snapshot.
        payload, = self.manager.fetch_ths_ledger()
        if not with_values:
            del payload['ths_values']
        ident = self.manager.stage('ths_ledger', payload)
        self.manager.apply(ident, self.aid, confirmed=True, auto_apply=True)
        old = self.update()
        self.at += timedelta(days=1)
        with self.store.db() as db:
            updates = self.manager._account_updates(db)
            updates[self.aid].pop('ths_binding')
            updates[self.aid].pop('ths_observation', None)
            self.store.put_setting(db, 'broker_account_updates', updates)
            self.manager._save_account_update(db, 'ths_ledger', self.aid, 'unverified',
                                              '同花顺账本上传时间未更新或早于已接管快照，请刷新后重试')
        self.assertEqual(collection_workflow.load(self.store)['accounts'][0]['broker_status']['outcome'], 'unverified')
        return payload, old

    def test_legacy_rejection_recovers_on_next_poll_without_refreshing_history(self):
        # A missing binding can be rechecked when the row evidence survives.
        first, old = self.legacy_rejection(with_values=True)
        before = self.saved(True)
        self.restart()
        for days in (1, 3):
            self.at += timedelta(days=days)
            result = self.manager.automatic()['results'][0]
            self.assertTrue(result['ok'] and result['no_new_upload'])
            self.assertNotIn('ths_binding', result)
            self.assertEqual(result['outcome'], 'unchanged')
            self.assertEqual(result['as_of'], first['as_of'])
            self.assertEqual(result['last_success_at'], old['last_success_at'])
            self.assertEqual(result['last_attempt_at'], app.now())
            self.assertEqual(self.saved(True), before)
        self.restart()
        account = collection_workflow.load(self.store)['accounts'][0]
        self.assertEqual(account['broker_status']['outcome'], 'verified')
        self.assertEqual(account['broker_status']['uploaded_at'], '2026-12-18T15:30:00+08:00')
        self.assertEqual(account['broker_status']['read_at'], first['as_of'])
        self.assertFalse(account['automatic_allowed'])
        self.assertIn('stale', {p['quote_status'] for p in self.store.overview()['positions']})

    def test_legacy_securities_need_a_new_upload_when_row_evidence_was_lost(self):
        first, old = self.legacy_rejection()
        before = self.saved(True)
        self.restart()
        for rows in ([A, HK], [A, dict(HK, holdRate=.24)]):
            self.at += timedelta(minutes=1)
            self.responses['one'] = book(rows)
            result, = self.manager.automatic()['results']
            self.assertEqual((result['ok'], result['outcome']), (False, 'unverified'))
            self.assertNotIn('no_new_upload', result)
            self.assertEqual(result['as_of'], first['as_of'])
            self.assertEqual(result['last_success_at'], old['last_success_at'])
            self.assertEqual(self.saved(True), before)
        self.assertFalse(collection_workflow.load(self.store)['accounts'][0]['automatic_allowed'])
        self.assertTrue(self.fetch()['blocked'])
        self.at += timedelta(minutes=1)
        self.books[0]['lastSyncTime'] = '2026-12-19 17:00:00'
        fresh, = self.manager.automatic()['results']
        self.assertEqual(fresh['outcome'], 'updated')
        self.assertNotIn('no_new_upload', fresh)
        self.assertEqual(fresh['as_of'], app.now())
        self.assertIn(before['external_snapshots'][0], self.saved(True)['external_snapshots'])
        self.at += timedelta(days=1)
        self.assertTrue(self.manager.automatic()['results'][0]['no_new_upload'])

    def test_legacy_offsetting_hk_values_cannot_prove_a_repeat(self):
        other = dict(HK, stockCode='00700')
        self.responses['one'] = book([HK, other])
        self.legacy_rejection()
        before = self.saved()
        self.responses['one'] = book([dict(HK, marketValue=990), dict(other, marketValue=1010)])
        result, = self.manager.automatic()['results']
        self.assertEqual(result['outcome'], 'unverified')
        self.assertNotIn('no_new_upload', result)
        preview = self.fetch()
        self.assertTrue(preview['blocked'])
        with self.assertRaises(connectors.ConnectorError):
            self.manager.apply(preview['id'], self.aid, confirmed=True, auto_apply=True)
        self.assertEqual(self.saved(), before)

    def test_legacy_verified_cash_only_has_no_security_evidence_to_lose(self):
        self.responses['one'] = book([])
        first, old = self.legacy_rejection()
        self.at += timedelta(minutes=1)
        before = self.saved(True)
        result, = self.manager.automatic()['results']
        self.assertTrue(result['ok'] and result['no_new_upload'])
        self.assertEqual((result['as_of'], result['last_success_at']), (first['as_of'], old['last_success_at']))
        self.responses_in_order(book([], cash=501), book([], cash=500))
        self.assertEqual(self.manager.automatic()['results'][0]['outcome'], 'unverified')
        self.assertEqual(self.saved(True), before)
        self.responses_in_order(book([], cash=501), book([], cash=501))
        result, = self.manager.automatic()['results']
        self.assertEqual(result['outcome'], 'updated')
        self.assertNotIn('no_new_upload', result)

    def test_invalid_clocks_partial_or_conflicting_non_sales_and_sales_never_change_assets(self):
        self.seed()
        before = self.saved()
        self.at += timedelta(days=1)
        recent = '2026-12-19 15:30:00'
        cases = [(stamp, book()) for stamp in (None, '', 'invalid', '2026-12-18', '2026-12-18 15:29:59',
                                              '2026-12-19 18:00:01', '2026-12-19T11:00:00Z')]
        cases += [(PHONE, data) for data in (
            book([A]), book([]), book([], 400), book([HK], 400), book([A], 1500, truncated=True),
            book(totalAsset=2499), book(totalLiability=None), book(totalMarketValue=None), book(isComplete=False),
            book(hasMore=True), book(totalCount=3), book(fundKey='other'), book(lastSyncTime=recent))]
        cases += [(recent, book(totalLiability=None)), (recent, book([dict(A, currentPrice=99), HK])),
                  ('2026-12-18 17:00:00', book([A], 1500, partial=True)), (recent, book([]))]
        for stamp, data in cases:
            with self.subTest(stamp=stamp, data=data):
                self.at += timedelta(milliseconds=1)
                self.books[0]['lastSyncTime'], self.responses['one'] = stamp, data
                result = self.manager.automatic()['results'][0]
                self.assertIs(result['ok'], False)
                self.assertIn(result['outcome'], ('failed', 'unverified'))
                self.assertNotIn('no_new_upload', result)
                self.assertEqual(self.saved(), before)
        self.books[0]['lastSyncTime'], self.responses['one'] = recent, book([A], 1500)
        self.assertEqual(self.manager.automatic()['results'][0]['outcome'], 'updated')
        sold = self.saved(True)
        self.assertNotEqual(before['positions'], sold['positions'])
        self.at += timedelta(days=1)
        self.assertEqual(self.manager.automatic()['results'][0]['outcome'], 'unchanged')
        self.assertEqual(self.saved(True), sold)

    def test_other_book_missing_and_auth_failure_survive_restart(self):
        self.books.append(dict(id='two', name='模拟二', lastSyncTime=PHONE))
        self.responses['two'] = book(cash=200)
        with self.store.db() as db:
            other = self.store.account(db, '本地二', 'CNY')
        first, second = self.manager.fetch('ths_ledger')['snapshots']
        for target, snapshot in ((self.aid, first), (other, second)):
            self.manager.apply(snapshot['id'], target, confirmed=True, auto_apply=True)
        before = self.saved(True)
        self.responses['two'] = book(cash=200, partial=True)
        self.at += timedelta(days=1)
        batch = self.manager.automatic()
        self.assertEqual(batch['status'], 'partial')
        self.assertEqual({r['account_id']: r['outcome'] for r in batch['results']},
                         {self.aid: 'unchanged', other: 'unverified'})
        self.books.pop()
        self.at += timedelta(minutes=1)
        batch = self.manager.automatic()
        self.assertEqual(batch['status'], 'partial')
        self.assertEqual({r['account_id']: r['outcome'] for r in batch['results']},
                         {self.aid: 'unchanged', other: 'missing'})
        with self.store.db() as db:
            self.assertTrue(db.execute("SELECT error FROM connections WHERE provider='ths_ledger'").fetchone()[0])
        self.restart()
        accounts = collection_workflow.load(self.store)['accounts']
        self.assertEqual({a['id']: a['broker_status']['outcome'] for a in accounts},
                         {self.aid: 'verified', other: 'missing'})
        with patch.object(self.manager, 'ths_mcp_call', side_effect=connectors.ConnectorError('模拟授权过期')):
            self.assertEqual(self.manager.automatic()['status'], 'failed')
        self.restart()
        self.assertEqual({a['broker_status']['outcome'] for a in collection_workflow.load(self.store)['accounts']},
                         {'failed'})
        self.assertEqual(self.saved(True), before)

    def responses_in_order(self, *responses):
        remaining = iter(responses)
        queries = []

        def respond(name, args):
            if name == 'promptAccountSelection':
                return self.tool(name, args)
            self.assertEqual(name, 'queryStockPosition')
            queries.append(args.copy())
            return next(remaining)

        self.manager.ths_mcp_call.side_effect = lambda load: load(respond)
        return queries

    def test_balanced_changes_need_consistent_evidence_even_if_the_total_is_unchanged(self):
        self.seed()
        before = self.saved(True)
        self.at += timedelta(days=1)
        for observed in (book(cash=499), book([dict(A, costPrice=8), HK]),
                         book([dict(A, holdQuantity=50, currentPrice=20), HK]), book([A], 1500),
                         book([A, dict(HK, marketValue=1000.01)], 499.99), book([dict(A, stockCode='600001'), HK])):
            self.at += timedelta(seconds=1)
            calls = self.responses_in_order(observed, book())
            result, = self.manager.automatic()['results']
            self.assertEqual((result['outcome'], len(calls)), ('unverified', 2))
            self.assertNotIn('no_new_upload', result)
            self.assertEqual(self.saved(True), before)
        self.responses_in_order(book([A, dict(HK, currentPrice=12.4)]))
        self.assertEqual(self.manager.automatic()['results'][0]['outcome'], 'updated')
        # A later, prior-day upload also needs corroboration for a sale.
        self.books[0]['lastSyncTime'] = '2026-12-18 17:00:00'
        self.responses_in_order(book([A], 1500), book())
        self.assertEqual(self.manager.automatic()['results'][0]['outcome'], 'unverified')
        self.responses_in_order(book([A], 1500), book([A], 1500))
        self.assertEqual(self.manager.automatic()['results'][0]['outcome'], 'updated')

    def test_raw_closed_identifiers_aliases_cost_and_missing_share_guard(self):
        self.seed()
        self.at += timedelta(days=1)
        before = self.saved(True)
        closed = dict(A,stockCode="600000.SH",holdQuantity=0,marketValue=0)
        half = dict(A,holdQuantity=50,marketValue=500)
        for rows in ([closed,half,HK], [half,closed,HK], [dict(closed,stockCode="")],
                     [dict(closed,code="600000.SZ")], [dict(closed,stockCode="00000")],
                     [dict(closed,price=8)], [dict(A,costCurrency="USD",costPrice=1),HK],
                     [dict(A,costCurrency="CNY",costPriceCurrency="USD"),HK],
                     [dict(A,currentPrice=11,price=12,marketValue=1100),HK],
                     [dict(A,currentPrice=11,costPrice=1,cost=99,marketValue=1100),HK]):
            with self.subTest(rows=rows), self.raw_phone({"one":json.dumps(book(rows,1000,complete=True,
                    totalCount=len(rows)))},sse=True,nested=True) as manager:
                self.assertEqual(manager.automatic()["results"][0]["outcome"],"unverified")
                self.assertEqual(before,self.saved(True))
        ledger = self.saved()
        for total in (2501,1501):
            item = book([A],501,totalAsset=total,totalCount=1,complete=True)
            with self.raw_phone({"one":json.dumps(item)},sse=True,nested=True) as manager:
                self.assertEqual(manager.automatic()["results"][0]["outcome"],"unverified")
                self.assertEqual(self.saved(),ledger)
                self.assertTrue(self.manager.previews()[0]["blocked"])
        valid = book([dict(A,price="10.00",cost="9.0",code="600000.SH"),HK])
        with self.raw_phone({"one":json.dumps(valid)}) as manager:
            self.assertTrue(manager.automatic()["results"][0]["no_new_upload"])

    def test_legacy_disposal_needs_actual_proceeds_or_acquired_shares(self):
        etf = dict(A,stockCode="510300",holdQuantity=2,currentPrice=5,costPrice=4,marketValue=10)
        self.responses["one"] = book([A,etf])
        initial, = self.manager.fetch_ths_ledger()
        # 7d09 retained a digest, not each position's CNY market value.
        old = {k:initial[k] for k in ("external_id","label","as_of","ths_values","uploaded_at",
               "verified_book","total_market_value","positions","complete","verified_cash_only",
               "warnings","reported_total","broker_valuation_total","report_currency","activity")}
        self.manager.apply(self.manager.stage("ths_ledger",old),self.aid,confirmed=True,auto_apply=True)
        self.restart()
        before = self.saved()
        self.at += timedelta(minutes=2)
        self.books[0]["lastSyncTime"] = "2026-12-18 17:59:50"
        for price in (10,10.11,11):
            marked = dict(A,currentPrice=price,marketValue=100*price)
            self.responses["one"] = book([marked],501,complete=True,totalCount=1)
            self.assertEqual(self.manager.automatic()["results"][0]["outcome"],"unverified")
            self.assertEqual(before,self.saved())
        # One retained share was sold for 10. Its proceeds do not also
        # explain the missing ETF worth another 10.
        self.responses["one"] = book([dict(A,holdQuantity=99,marketValue=990)],510,complete=True,totalCount=1)
        self.assertEqual(self.manager.automatic()["results"][0]["outcome"],"unverified")
        self.assertEqual(before,self.saved())
        self.responses["one"] = book([dict(A,holdQuantity=101,marketValue=1010)],500,complete=True,totalCount=1)
        self.assertEqual(self.manager.automatic()["results"][0]["outcome"],"updated")
        self.assertEqual(self.saved()["ledger"],before["ledger"])

    def test_same_upload_recheck_can_close_price_or_nav_gap_only(self):
        self.responses["one"] = book([A])
        self.seed()
        def payload(qty,price,nav,cash=600,**kwargs):
            return book([dict(A,holdQuantity=qty,currentPrice=price,marketValue=qty*price,**kwargs)],
                        cash,complete=True,totalCount=1,totalAsset=nav)
        for qty,price_lags in ((90,True),(91,False)):
            self.at += timedelta(minutes=1)
            nav = 600+10.01*qty
            current = payload(qty,10.01,nav)
            first = payload(qty,10,nav) if price_lags else payload(qty,10.01,600+10*qty)
            before = self.saved()
            for bad in (first,dict(current,totalAsset=nav+.1),dict(current,totalCount=2),
                        payload(qty,10.01,nav+1,601),payload(qty,10.01,nav,costPrice=8),
                        payload(qty+1,10.01,nav+10.01),dict(current,fundKey="two")):
                with self.raw_phone({"one":iter(map(json.dumps,(first,bad)))},sse=True,nested=True) as manager:
                    self.assertEqual(manager.automatic()["results"][0]["outcome"],"unverified", (first,bad))
                self.assertEqual(before,self.saved())
                if bad is first:
                    self.assertTrue(self.manager.previews()[0]["blocked"])
            with self.raw_phone({"one":iter(map(json.dumps,(first,current)))},sse=True,nested=True) as manager:
                self.assertEqual(manager.automatic()["results"][0]["outcome"],"updated")
            p = next(p for p in self.store.overview()["positions"] if p["symbol"])
            self.assertEqual((p["quantity"],p["price"],p["cost_basis"]),(qty,10.01,9*qty))
            self.assertEqual(self.saved()["ledger"],before["ledger"])

    def test_recheck_closing_price_without_quantity_change_is_valuation_only(self):
        self.responses["one"] = book([A])
        self.seed()
        self.at += timedelta(minutes=1)
        first = book([A],complete=True,totalCount=1,totalAsset=1501)
        tick = book([dict(A,currentPrice=10.01,marketValue=1001)],complete=True,totalCount=1)
        calls = self.responses_in_order(first,tick)
        result, = self.manager.automatic()["results"]
        self.assertTrue(result["ok"] and result["valuation_only"])
        self.assertEqual(len(calls),2)

    def test_explicit_market_and_price_currency_must_agree_with_listing(self):
        self.seed()
        before = self.saved(True)
        for bad in (dict(A,market="SZ"),dict(A,priceCurrency="USD"),dict(A,currency="HKD"),
                    dict(A,market="HK",holdQuantity=0,marketValue=0)):
            self.responses["one"] = book([bad,HK],600)
            self.assertEqual(self.manager.automatic()["results"][0]["outcome"],"unverified")
            self.assertEqual(before,self.saved(True))
        self.responses["one"] = book([dict(A,market="SH",priceCurrency="CNY"),
                                      dict(HK,market="HK",priceCurrency="HKD")])
        self.assertTrue(self.manager.automatic()["results"][0]["no_new_upload"])

    def test_recheck_price_may_move_without_authorizing_changed_cost_or_amount_conflict(self):
        self.responses["one"] = book([A])
        self.seed()
        self.at += timedelta(minutes=1)
        initial = self.saved(True)
        first = book([dict(A,holdQuantity=90,marketValue=900)],600,complete=True,totalCount=1)
        marked = dict(A,holdQuantity=90,currentPrice=10.01,marketValue=900.9)
        final = book([marked],600,complete=True,totalCount=1)
        for bad in (book([dict(marked,costPrice=1)],600,complete=True,totalCount=1),
                    dict(final,totalAsset=1501),dict(final,availableFunds=601,totalAsset=1501.9)):
            self.responses_in_order(first,bad)
            self.assertFalse(self.manager.automatic()["results"][0]["ok"])
            self.assertEqual(initial,self.saved(True))
        calls = self.responses_in_order(first,final)
        self.assertTrue(self.manager.automatic()["results"][0]["ok"])
        self.assertEqual(len(calls),2)
        saved = self.saved(True)
        changed = book([dict(marked,costPrice=1,currentPrice=11,marketValue=990)],600)
        calls = self.responses_in_order(changed, final)
        self.assertFalse(self.manager.automatic()["results"][0]["ok"])
        self.assertEqual(len(calls),2)
        self.assertEqual(saved,self.saved(True))

    def test_first_confirmation_must_use_latest_preview_and_automatic_error_is_redacted(self):
        self.manager.save("ths_ledger",dict(book_id="one"))
        self.responses["one"] = book([A])
        old = self.fetch()
        self.at += timedelta(minutes=1)
        self.responses["one"] = book([A,HK])
        fresh = self.fetch()
        with self.assertRaisesRegex(connectors.ConnectorError,"较新预览"):
            self.manager.apply(old["id"],self.aid,confirmed=True,auto_apply=True)
        self.manager.apply(fresh["id"],self.aid,confirmed=True,auto_apply=True)
        self.books[0].update(id="fixture-secret-other",name="fixture-secret-label")
        self.at += timedelta(minutes=1)
        self.assertFalse(self.manager.automatic()["results"][0]["ok"])
        state = self.store.overview()
        for part in (state["asset_update_summary"],state["settings"]["broker_account_updates"]):
            self.assertNotIn("fixture-secret-",json.dumps(part))

    def test_same_phone_time_market_refresh_is_a_single_real_read_and_write(self):
        self.seed()
        initial = self.saved(True)
        self.at += timedelta(hours=14)
        for rows in ([dict(A, currentPrice=11, marketValue=1100), HK],
                     [dict(A, currentPrice=11, marketValue=1100), dict(HK, marketValue=1020)],
                     [dict(A, currentPrice=11, marketValue=1100), dict(HK, currentPrice=13, marketValue=1020)]):
            self.at += timedelta(minutes=1)
            response = book(rows)
            calls = self.responses_in_order(response)
            result, = self.manager.automatic()['results']
            self.assertEqual(len(calls), 1)
            self.assertEqual((result['ok'], result['outcome'], result['as_of']), (True, 'updated', app.now()))
            self.assertNotIn('no_new_upload', result)
            with self.store.db() as db:
                saved = json.loads(db.execute("""SELECT payload FROM external_snapshots
                    JOIN account_links ON id=last_snapshot""").fetchone()[0])
                self.assertEqual(saved['uploaded_at'], PHONE)
                self.assertEqual(saved['as_of'], app.now())
                self.assertEqual(saved['total_market_value'], response['totalMarketValue'])
                self.assertEqual(dict(db.execute("SELECT symbol,price FROM positions WHERE symbol!='' AND active=1")),
                                 {'600000.SS': 11, '0941.HK': rows[1]['currentPrice']})
            after = self.saved(True)
            self.assertEqual(after['ledger'], initial['ledger'])
            self.assertEqual(len(after['external_snapshots']), len(initial['external_snapshots'])+1)
            self.at += timedelta(minutes=1)
            self.responses_in_order(book(rows[::-1]))
            same, = self.manager.automatic()['results']
            self.assertTrue(same['ok'] and same['no_new_upload'])
            self.assertEqual(same['last_success_at'], result['last_success_at'])
            self.assertEqual(same['last_attempt_at'], app.now())
            self.assertEqual(self.saved(True), after)
            initial = after

    def test_same_phone_time_cash_quantity_and_exit_need_two_matching_reads(self):
        self.responses['one'] = book([A])
        self.seed()
        self.at += timedelta(hours=14)
        for rows, cash in (([A], 600), ([dict(A, holdQuantity=120, marketValue=1200)], 400),
                           ([dict(A, holdQuantity=50, marketValue=500)], 1100), ([], 1600)):
            self.at += timedelta(minutes=1)
            before = self.saved(True)
            changed = book(rows, cash)
            calls = self.responses_in_order(changed, book(rows[::-1], cash))
            result, = self.manager.automatic()['results']
            self.assertEqual([q['fundKey'] for q in calls], ['one', 'one'])
            self.assertEqual(result['outcome'], 'updated')
            self.assertNotIn('no_new_upload', result)
            with self.store.db() as db:
                current = list(map(tuple, db.execute("SELECT symbol,quantity,price FROM positions WHERE active=1 ORDER BY symbol")))
            self.assertEqual(current, [('', 1, cash)] + [('600000.SS', r['holdQuantity'], 10) for r in rows])
            after = self.saved(True)
            self.assertEqual(len(after['external_snapshots']), len(before['external_snapshots'])+1)
            self.at += timedelta(minutes=1)
            self.responses_in_order(changed)
            repeated, = self.manager.automatic()['results']
            self.assertTrue(repeated['ok'] and repeated['no_new_upload'])
            self.assertEqual(after, self.saved(True))

    def test_price_and_fx_revalue_the_same_units_without_changing_cash_or_booking_the_gap(self):
        etf = dict(A, stockCode='510300', stockName='模拟ETF')
        self.responses['one'] = book([etf, HK])
        self.seed()
        with self.store.db() as db:
            other = self.store.account(db, '持有同一上市证券', 'CNY')
            for sym, curr, price in [('510300.SS', 'CNY', 8), ('0941.HK', 'HKD', 9), ('CHL', 'USD', 42)]:
                p = connectors.position(sym, 3, price, curr, '2026-12-17')
                self.store.insert_position(db, dict(p, account_id=other, quote_symbol=sym, quote_source='fixture'))
        before = self.saved(True)
        self.at += timedelta(hours=14)  # Saturday morning. No new trade date.
        self.responses['one'] = book([dict(etf, currentPrice=11, marketValue=1100),
                                      dict(HK, currentPrice=13, marketValue=1020)])
        result, = self.manager.automatic()['results']
        self.assertEqual(result['outcome'], 'updated')
        self.assertTrue(result.get('valuation_only'))
        self.assertNotIn('no_new_upload', result)
        self.assertEqual(result['as_of'], app.now())
        with self.store.db() as db:
            self.assertEqual({r[0] for r in db.execute("SELECT quote_date FROM positions WHERE symbol!='' AND account_id=?",
                                                       (self.aid,))}, {'2026-12-18'})
            self.assertEqual(db.execute("SELECT price FROM positions WHERE symbol=''").fetchone()[0], 500)
        after = self.saved(True)
        self.assertEqual(before['ledger'], after['ledger'])
        for fx in (.85, .92):
            with self.store.db() as db:
                db.execute("UPDATE fx SET rate=? WHERE currency='HKD'", (fx,))
            live = self.store.overview()['positions']
            for sym, price, rate in (('510300.SS', 11, 1), ('0941.HK', 13, fx)):
                rows = [p for p in live if p['symbol']==sym]
                self.assertEqual(len(rows), 2)
                self.assertEqual({p['quantity'] for p in rows}, {3, 100})
                for row in rows:
                    self.assertEqual((row['price'], row['quote_date']), (price, '2026-12-18'))
                    self.assertAlmostEqual(row['base_value'], row['quantity']*price*rate)
            self.assertEqual(next(p['price'] for p in live if p['symbol']=='CHL'), 42)
            self.assertTrue(self.manager.automatic()['results'][0]['no_new_upload'])
            self.assertEqual(after, self.saved(True))
        # A sale settles 1,020 CNY. The project's HKD valuation is 1,196 CNY.
        self.responses['one'] = book([dict(etf, currentPrice=11, marketValue=1100)], cash=1520)
        changed, = self.manager.automatic()['results']
        self.assertEqual(changed['outcome'], 'updated')
        self.assertNotIn('valuation_only', changed)
        self.assertEqual(before['ledger'], self.saved()['ledger'])
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT price FROM positions WHERE symbol=''").fetchone()[0], 1520)

    def test_missing_project_fx_keeps_verified_units_and_native_cash_until_valuation_recovers(self):
        self.seed()
        self.at += timedelta(hours=14)
        before = self.saved(True)
        with self.store.db() as db:
            db.execute("DELETE FROM fx WHERE currency='HKD'")
        self.responses['one'] = book([A, dict(HK, holdQuantity=50, marketValue=500)], 1000)
        result, = self.manager.automatic()['results']
        self.assertEqual((result['outcome'], result.get('snapshot_status')), ('updated', 'pending'))
        self.assertIsNone(self.store.overview()['total'])
        with self.store.db() as db:
            self.assertEqual(dict(db.execute("SELECT symbol,quantity FROM positions WHERE active=1"))['0941.HK'], 50)
            self.assertEqual(db.execute("SELECT price FROM positions WHERE symbol=''").fetchone()[0], 1000)
        after = self.saved(True)
        self.assertEqual(before['snapshots'], after['snapshots'])
        self.assertEqual(before['ledger'], after['ledger'])
        self.assertTrue(self.manager.automatic()['results'][0]['no_new_upload'])
        with self.store.db() as db:
            db.execute("INSERT INTO fx VALUES('HKD',.9,?,'fixture','')", (app.today(),))
        self.assertAlmostEqual(self.store.overview()['total'], 2562.5)
        self.assertEqual(self.saved(True), after)

    def test_sale_settlement_is_not_an_external_flow_at_project_fx(self):
        self.seed()
        before = self.saved()['ledger']
        self.at += timedelta(hours=14)
        self.responses['one'] = book([A], 1500)
        self.assertEqual(self.manager.automatic()['results'][0]['outcome'], 'updated')
        self.assertEqual(self.saved()['ledger'], before)

    def test_explicit_listing_is_not_replaced_by_a_code_prefix_guess(self):
        sh = dict(A, stockCode='510300.SH')
        sz = dict(A, stockCode='159915.SZ', currentPrice=9, marketValue=900)
        self.responses['one'] = book([sh, sz])
        self.seed()
        self.store.save_position(dict(account_id=self.aid, provider='yahoo', symbol='510300.SZ',
                                      asset_class='equity', quantity=5, price=8, currency='CNY', name='异地同码'))
        self.at += timedelta(hours=14)
        self.responses['one'] = book([dict(sh, currentPrice=11, marketValue=1100), sz])
        result, = self.manager.automatic()['results']
        self.assertTrue(result.get('valuation_only'))
        self.assertEqual({p['symbol']:p['price'] for p in self.store.overview()['positions'] if p['symbol']},
                         {'510300.SS': 11, '510300.SZ': 8, '159915.SZ': 9})
        original = self.saved()
        for bad in ('510300.HK', '510300.SZ', '000001.SH', '600000.HK'):
            self.responses['one'] = book([dict(sh, stockCode=bad), sz])
            self.assertFalse(self.manager.automatic()['results'][0]['ok'])
            self.assertEqual(self.saved(), original)

    def test_first_takeover_price_is_not_cashflow_and_cannot_absorb_manual_products(self):
        def manual(symbol, qty, price, cls, provider, **extra):
            return self.store.save_position(dict(account_id=self.aid, name='模拟持有', currency='CNY',
                asset_class=cls, symbol=symbol, quantity=qty, price=price, provider=provider,
                quote_date='2026-12-17', **extra))
        pid = manual('600000', 100, 9, 'equity', 'yahoo', cost_basis=900)
        manual('', 1, 500, 'cash', 'manual')
        separate = manual('MONEY01', 1, 880, 'wealth', 'manual', amount_only=True)
        with self.store.db() as db:
            fund = self.store.insert_position(db, dict(account_id=self.aid, name='场外', currency='CNY',
                asset_class='other', symbol='110011', quote_symbol='110011', quantity=100, price=1.2,
                provider='fund_nav', strategy='other', region='CN', quote_date='2026-12-17'))
        self.store.capture()
        before = self.saved()
        self.responses['one'] = book([A])
        preview = self.manager.preview(self.fetch()['id'], self.aid)
        self.assertEqual(preview['preserved_count'], 2)
        self.manager.apply(preview['id'], self.aid, confirmed=True, auto_apply=True)
        self.assertEqual(before['ledger'], self.saved()['ledger'])
        live = {p['id']:p for p in self.store.overview()['positions']}
        self.assertEqual((live[pid]['cost_basis'],live[pid]['quantity'],live[pid]['price']), (900,100,10))
        self.assertEqual((live[separate]['base_value'], live[fund]['base_value']), (880,120))

    def test_sole_listing_uses_project_quote_without_mutating_accepted_evidence(self):
        self.responses['one'] = book([A])
        self.books[0]['lastSyncTime'] = '2026-12-16 15:00:00'
        first = self.seed()
        before = self.saved(True)
        with patch.object(self.manager, 'profile', return_value={'currency':'CNY'}):
            self.store.tools.refresh_market(lambda _:None, lambda _:(14,app.today(),'CNY','腾讯财经公开行情'),
                                            lambda _:None)
        live = self.store.overview()
        self.assertEqual(live['total'], 1900)
        preview = self.manager.preview(first['id'])
        self.assertEqual((preview['total_cny'], preview['existing_total'], preview['valuation_difference_cny']),
                         (1900, 1900, 400))
        self.assertEqual(preview['positions'][0]['price'], 14)
        self.assertEqual(preview['reconciliation_difference_native'], 0)
        self.assertEqual(preview['reported_total'], 1500)
        self.assertEqual(self.saved(True), before)
        self.assertTrue(self.manager.automatic()['results'][0]['no_new_upload'])
        self.assertEqual(self.saved(True), before)
        self.store.capture()
        self.assertEqual(self.store.snapshots()[-1]['total'], 1900)
        self.assertEqual(collection_workflow.broker_status(self.store, live)[0][self.aid]['outcome'], 'verified')
        with self.store.db() as db:
            db.execute("UPDATE market_profiles SET error='fixture'")
        self.assertEqual(self.store.overview()['total'], 1900)

    def test_preview_and_overview_share_newer_listing_without_treating_market_gain_as_cash(self):
        self.responses['one'] = book([A])
        self.books[0]['lastSyncTime'] = '2026-12-17 15:00:00'
        first = self.seed()
        with self.store.db() as db:
            aid = self.store.account(db, '同市场另一户', 'CNY')
        self.store.save_position(dict(account_id=aid, name='同一挂牌', symbol='SH.600000', currency='CNY',
                                      asset_class='equity', quantity=5, provider='yahoo', price=12, quote_date=app.today()))
        before = self.saved(True)
        self.assertEqual(self.store.overview()['total'], 1760)
        self.assertEqual(self.manager.preview(first['id'])['total_cny'], 1700)
        self.assertEqual(self.saved(True), before)
        self.responses['one'] = book([dict(A, holdQuantity=110, marketValue=1100)], 400)
        pending = self.fetch()
        self.assertEqual((pending['total_cny'], pending['existing_total']), (1720,1700))
        self.manager.apply(pending['id'],self.aid,confirmed=True,auto_apply=True)
        self.assertEqual(self.store.overview()['total'], 1780)
        self.assertEqual(self.saved()['ledger'], before['ledger'])

    def test_disabled_automatic_does_not_allow_public_quote_to_overwrite_accepted_book(self):
        self.responses['one'] = book([A])
        with self.store.db() as db:
            row = self.store.insert_position(db, dict(connectors.position('600000.SS',100,10,'CNY',app.today()),
                    account_id=self.aid,quote_symbol='600000.SS'))
            old = next(p for p in self.manager.public_quote_rows(db) if p['id']==row)
        self.manager.apply(self.fetch()['id'], self.aid, confirmed=True, auto_apply=False)
        self.assertFalse(self.manager.write_public_quote(old,quote=(13,app.today(),'CNY','fixture')))
        with self.store.db() as db:
            self.assertNotIn(row, {p['id'] for p in self.manager.public_quote_rows(db)})
        self.books[0]['lastSyncTime']='2026-12-18 17:30:00'
        self.responses['one']=book([dict(A,holdQuantity=101,currentPrice=11,marketValue=1111)])
        self.assertFalse(self.fetch()['blocked'])

    def test_exact_five_cent_boundary_is_independent_of_scale(self):
        for px in (2, 10):
            stock = dict(A, currentPrice=px, marketValue=100*px)
            for add in (.05, .0501):
                for data in (book([dict(stock, marketValue=100*px+add)], cash=0),
                             book([stock], cash=0, totalMarketValue=100*px+add),
                             book([stock], cash=0, totalAsset=100*px+add)):
                    self.responses['one'] = data
                    self.assertEqual(self.fetch()['blocked'], add > .05)

    def test_explicit_complete_source_allows_reference_gap_but_not_a_missing_balance_or_row(self):
        self.responses['one'] = book([A])
        self.seed()
        self.at += timedelta(hours=14)
        revised = dict(A, holdQuantity=110, marketValue=1100)
        data = book([revised], 400, complete=True, totalCount=1, fundKey='one', totalAsset=1510)
        self.responses['one'] = data
        # A non-closing recheck cannot attest to a same-upload quantity
        # change. A new upload with complete lines can still report a NAV gap.
        before = self.saved()
        self.assertEqual(self.manager.automatic()['results'][0]['outcome'], 'unverified')
        self.assertEqual(self.saved(), before)
        self.books[0]['lastSyncTime'] = '2026-12-19 07:50:00'
        preview = self.fetch()
        self.assertFalse(preview['blocked'])
        self.assertEqual((preview['reported_total'], preview['total_cny'], preview['reconciliation_difference_native']),
                         (1510, 1500, -10))
        self.assertEqual(self.manager.automatic()['results'][0]['outcome'], 'updated')
        before = self.saved()
        for bad in (dict(data,holdings=[]), dict(data,availableFunds=None), dict(data,totalLiability=1),
                    dict(data,totalCount=2), dict(data,partial=True), dict(data,complete=False),
                    dict(data,totalMarketValue=1250), dict(data,fundKey='other'),
                    book([],1500,complete=True,totalCount=0,totalAsset=1510)):
            self.responses['one'] = bad
            result, = self.manager.automatic()['results']
            self.assertFalse(result['ok'])
            self.assertNotIn('no_new_upload', result)
            self.assertEqual(self.saved(), before)

    def test_unpriced_first_write_and_migration_rollback_together(self):
        self.responses["one"]=book([A])
        self.seed()
        self.at+=timedelta(minutes=3)
        with self.store.db() as db:
            db.execute("CREATE INDEX synthetic_listing ON positions(symbol)")
            db.execute("CREATE TRIGGER synthetic_watch BEFORE INSERT ON positions BEGIN SELECT 1; END")
        def schema():
            with self.store.db() as db:
                return list(map(tuple,db.execute("SELECT name,sql FROM sqlite_master WHERE tbl_name='positions' ORDER BY name")))
        before = schema(),self.saved()
        self.responses["one"]=book([A,dict(HK,currentPrice=None)],500,complete=True,totalCount=2)
        item=self.fetch()
        with patch.object(self.manager,"_save_account_update",side_effect=RuntimeError("interrupt")):
            with self.assertRaisesRegex(RuntimeError,"interrupt"):
                self.manager.apply(item["id"],self.aid,confirmed=True,auto_apply=True)
        self.assertEqual((schema(),self.saved()),before)
        self.assertTrue(self.manager.apply(item["id"],self.aid,confirmed=True,auto_apply=True)["ok"])
        self.assertEqual([r for r in schema() if r[0]!="positions"],[r for r in before[0] if r[0]!="positions"])
        with self.store.db() as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0],"ok")
            self.assertEqual(tuple(db.execute("SELECT quantity,price,quote_date FROM positions WHERE currency='HKD'").fetchone()),(100,None,None))

    def test_relink_after_unpriced_read_does_not_use_a_borrowed_mark_as_cash_basis(self):
        self.responses["one"] = book([A, dict(HK, currentPrice=None)], complete=True, totalCount=2)
        initial = self.seed()
        self.manager.unlink("ths_ledger", initial["external_id"])
        with self.store.db() as db:
            aid = self.store.account(db, "同市场另一户", "HKD")
            self.store.insert_position(db, dict(connectors.position("0941.HK",1,12.5,"HKD",app.today()),
                                                 account_id=aid, quote_symbol="0941.HK"))
        self.at += timedelta(minutes=3)
        self.responses["one"] = book([dict(A,holdQuantity=101,marketValue=1010),HK],490)
        preview = self.manager.preview(self.fetch()["id"], self.aid)
        self.assertEqual(preview["existing_total"], 2562.5)
        ledger = self.saved()["ledger"]
        self.assertTrue(self.manager.apply(preview["id"],self.aid,confirmed=True,auto_apply=True)["ok"])
        self.assertEqual(self.saved()["ledger"], ledger)
        self.assertEqual(self.store.overview()["total"], 2562.5 + .85*12.5)

    def test_new_security_on_failed_account_retry_gets_its_own_market_check(self):
        self.responses["one"]=book([A])
        self.seed()
        self.at+=timedelta(minutes=2)
        self.responses["one"]=book([A],partial=True)
        with patch.object(app,"fetch_fx_rates",return_value=(app.today(),{"USD":7,"HKD":.85},"fixture")) as fx, \
             patch.object(app.market_radar,"refresh",return_value=[]), \
             patch.object(portfolio_tools.PortfolioTools,"refresh_market",return_value=[]), \
             patch.object(connectors.Integrations,"prime_stock_quotes"):
            self.assertTrue(app.daily_update(self.store,self.at))
            self.restart()
            self.at+=timedelta(hours=1)
            etf=dict(A,stockCode="510300",costPrice=.9,currentPrice=None,marketValue=100)
            self.responses["one"]=book([dict(A,holdQuantity=101,marketValue=1010),etf],390,complete=True,totalCount=2)
            with patch.object(self.manager,"quote",return_value=(1,app.today(),"CNY","腾讯财经公开行情")) as quote:
                self.assertTrue(app.daily_update(self.store,self.at))
                quote.assert_called_once()
                self.assertEqual(quote.call_args.args[:2],("stock","510300.SS"))
            fx.assert_called_once()
        state = self.store.overview()
        batch = state["settings"]["daily_update_status"]
        self.assertEqual([r["outcome"] for r in batch["account_checks"]],["unverified","updated"])
        self.assertEqual((batch["market_checks"][-1]["refreshed"],batch["market_checks"][-1]["fx_ok"]),(1,None))
        self.assertEqual(state["total"],1500)
        self.assertEqual({r["symbol"]:r["native_value"] for r in state["positions"]},
                         {"":390,"600000.SS":1010,"510300.SS":100})

    def test_first_takeover_older_market_day_uses_other_public_price_with_or_without_source_price(self):
        self.books[0]["lastSyncTime"]="2026-12-16 15:30:00"
        with self.store.db() as db:
            peer=self.store.account(db,"公开行情","CNY")
        for aid,qty,px,dt in ((self.aid,100,12,"2026-12-17"),(peer,5,13,"2026-12-18")):
            self.store.save_position(dict(account_id=aid,name="合成",symbol="600000.SS",currency="CNY",
                                          asset_class="equity",quantity=qty,price=px,quote_date=dt,provider="yahoo"))
        for px in (10,None):
            self.at+=timedelta(minutes=1)
            self.responses["one"]=book([dict(A,currentPrice=px,holdQuantity=110,marketValue=1100)],
                                        cash=400,complete=True,totalCount=1)
            item=self.fetch()
            view=self.manager.preview(item["id"],self.aid)
            self.assertFalse(view["blocked"])
            self.assertEqual(view["total_cny"],1830)
        self.manager.apply(item["id"],self.aid,confirmed=True,auto_apply=True)
        self.assertEqual(self.store.overview()["total"],1895)

    def test_missing_price_keeps_dated_reference_and_updates_proven_units_without_fresh_quote_claim(self):
        self.seed()
        self.at += timedelta(days=3)
        self.books[0]['lastSyncTime'] = '2026-12-21 15:30:00'
        self.responses['one'] = book([dict(A,currentPrice=None, holdQuantity=110,marketValue=1100),
                                      dict(HK,currentPrice=None)], 400, complete=True, totalCount=2)
        result, = self.manager.automatic()['results']
        self.assertEqual(result['outcome'], 'updated')
        rows = {p['symbol']:p for p in self.store.overview()['positions']}
        self.assertEqual((rows['600000.SS']['quantity'], rows['']['price']), (110,400))
        for symbol, price in (('600000.SS',10), ('0941.HK',12.5)):
            self.assertEqual((rows[symbol]['price'], rows[symbol]['quote_date']), (price,'2026-12-18'))
            self.assertEqual(rows[symbol]['quote_status'], 'stale')
        self.assertEqual(rows['0941.HK']['cost_basis'], 1000)
        self.assertTrue(self.manager.automatic()['results'][0]['no_new_upload'])

    def test_independent_quote_and_failure_do_not_create_another_phone_observation(self):
        self.responses['one'] = book([A])
        self.seed()
        self.at += timedelta(days=3)
        self.books[0]['lastSyncTime'] = '2026-12-21 15:30:00'
        self.responses['one'] = book([dict(A,currentPrice=None)],500,complete=True,totalCount=1)
        self.assertTrue(self.manager.automatic()['results'][0]['ok'])
        before = self.saved(True)
        with patch.object(self.manager, 'profile', return_value={'currency':'CNY'}):
            self.store.tools.refresh_market(lambda _:None, lambda _:(14,app.today(),'CNY','腾讯财经公开行情'),
                                            lambda _:None)
            self.at += timedelta(minutes=1)
            checked, = self.manager.automatic()['results']
            self.assertEqual((checked['outcome'],checked['no_new_upload']),('unchanged',True))
            self.assertEqual(before,self.saved(True))
            self.store.tools.refresh_market(lambda _:None, lambda _:(0,app.today(),'CNY','腾讯财经公开行情'),
                                            lambda _:None,force=True)
        state = self.store.overview()
        row = next(r for r in state['positions'] if r['symbol'])
        self.assertEqual((row['price'],row['quote_status'],row['quote_date']),(14,'stale','2026-12-21'))
        summary = next(r for r in state['asset_update_summary']['sources'] if r.get('account_id') == self.aid)
        self.assertEqual(summary['verified_at'], app.now())
        self.assertTrue(summary['no_new_upload'])
        self.assertLess(summary['market_checked_at'],summary['verified_at'])
        self.assertEqual(before,self.saved(True))

    def test_unpriced_positive_cost_across_watch_review_month_and_recovery(self):
        self.responses["one"] = book([A])
        self.seed()
        self.at += timedelta(minutes=1)
        etf = dict(A,stockName="模拟ETF",stockCode="510300",costPrice=.9,currentPrice=None,marketValue=100)
        self.responses["one"] = book([A,etf],400,complete=True,totalCount=2)
        result, = self.manager.automatic()["results"]
        self.assertEqual(result["snapshot_status"],"pending")
        self.restart()
        call = self.http_api()
        before = self.saved(True)
        live = call("state")
        self.assertEqual((live["total"],live["known_total"]),(None,1400))
        self.assertIsNone(live["performance"]["estimated_profit"])
        self.assertIsNone(live["performance"]["period_return"])
        rows = {p["symbol"]:p for p in live["positions"]}
        pending = "product?source=position&id="+rows["510300.SS"]["id"]
        other = "product?source=position&id="+rows["600000.SS"]["id"]
        position, = call(pending)["positions"]
        self.assertEqual((position["quantity"],position["cost_basis"]),(100,90))
        self.assertTrue(position["missing_price"])
        for field in ("native_value","base_value","cost_profit","price_return"):
            self.assertIsNone(position[field])
        def watch(symbol):
            status = call("watchlist",dict(name=symbol,symbol=symbol,asset_class="equity",
                                           currency="CNY",provider="yahoo"))
            self.assertEqual(status["snapshot_status"],"pending")
            self.assertIn("报价",status["warning"])
            return "product?source=watch&id="+status["id"]
        unrelated = watch("600000.SS")
        watched = watch("510300.SS")
        self.assertEqual(len(call("watchlist")["items"]),2)
        self.assertIsNone(call(watched)["positions"][0]["price_return"])
        for route in (other,unrelated):
            self.assertAlmostEqual(call(route)["positions"][0]["price_return"],1000/900-1)
        review = call("review")
        item = next(p for p in review["positions"] if p["name"]=="模拟ETF")
        self.assertEqual((item["value"],item["cost_return"],item["unrealized_cny"]),(None,None,None))
        self.assertIn("报价",item["reason"])
        self.assertFalse(review["primary"]["available"])
        monthly = call("monthly")
        for block in (review["primary"],monthly):
            self.assertIn("报价",block["reason"])
            self.assertNotIn("汇率",block["reason"])
        self.assertFalse(monthly["available"])
        self.assertIsNone(monthly["preview_digest"])
        self.assertIsNone(monthly["end_total"])
        self.assertFalse(call("collection")["ready"])
        call("review/archive",{},400)
        call("monthly/archive",dict(confirmed=True),409)
        self.assertEqual(before,self.saved(True))

        def tick(symbol):
            return (1 if symbol=="510300.SS" else 10,app.today(),"CNY","腾讯财经公开行情")
        def offline(symbol):
            raise ValueError("offline")
        for quote in (tick,offline):
            self.store.tools.refresh_market(None,quote,None)
            self.assertEqual(call("state")["total"],1500)
            product = call(watched)
            self.assertEqual((product["profile"]["price"],product["profile"]["quote_date"]),(1,app.today()))
            self.assertAlmostEqual(product["positions"][0]["price_return"],100/90-1)
            self.assertEqual(call("monthly")["end_total"],1500)
            item = next(p for p in call("review")["positions"] if p["name"]=="模拟ETF")
            self.assertEqual(item["unrealized_cny"],10)
            self.assertAlmostEqual(item["cost_return"],100/90-1)
            self.assertEqual(before,self.saved(True))

    def test_missing_fx_is_not_a_missing_security_quote(self):
        self.seed()
        with self.store.db() as db:
            db.execute("DELETE FROM fx WHERE currency='HKD'")
        call = self.http_api()
        review = call("review")
        for block in (review["primary"],call("monthly")):
            self.assertIn("汇率",block["reason"])
            self.assertNotIn("报价",block["reason"])
        detail = next(p for p in review["positions"] if p["value"] is None)
        self.assertIn("汇率",detail["reason"])
        self.assertIsNone(detail["unrealized_cny"])
        self.assertFalse(call("collection")["ready"])

    def test_new_unpriced_listing_waits_for_valid_quote_without_fabricating_numbers(self):
        self.responses['one'] = book([A])
        self.seed()
        before = self.saved()
        self.at += timedelta(hours=14)
        self.responses['one'] = book([A,dict(HK,currentPrice=None)], 500, complete=True,totalCount=2)
        result, = self.manager.automatic()['results']
        self.assertEqual((result['ok'],result['outcome'],result['snapshot_status']), (True,'updated','pending'))
        self.assertNotIn('no_new_upload',result)
        self.assertEqual(before['ledger'],self.saved()['ledger'])
        self.restart()
        state = self.store.overview()
        self.assertEqual((state['total'],state['known_total'],state['missing_fx']),(None,1500,[]))
        self.assertFalse(state['valuation_complete'])
        unknown = next(p for p in state['positions'] if p['currency']=='HKD')
        self.assertEqual((unknown['quantity'],unknown['price'],unknown['quote_date']), (100,None,None))
        self.assertEqual((unknown['base_value'],unknown['native_value'],unknown['quote_status']), (None,None,'unpriced'))
        self.assertFalse(collection_workflow.load(self.store)['ready'])
        preview = self.fetch()
        self.assertTrue(not preview['blocked'] and preview['valuation_pending'])
        unchanged=self.saved()
        with self.assertRaises(connectors.ConnectorError):
            self.manager.apply(preview['id'],self.aid,auto_apply=True)
        self.assertEqual(unchanged,self.saved())
        self.assertTrue(self.manager.apply(preview['id'], self.aid, confirmed=True, auto_apply=True)['unchanged'])
        with patch.object(self.manager,'profile',side_effect=ValueError('offline')):
            self.store.tools.refresh_market(lambda _:None,
                lambda s:(12.5,'2026-12-18','HKD','Yahoo Finance') if s.endswith('.HK') else
                          (10,'2026-12-18','CNY','腾讯财经公开行情'),lambda _:None)
        self.assertEqual(self.store.overview()['total'],2562.5)
        self.assertEqual(unchanged,self.saved())
        self.assertTrue(self.manager.automatic()['results'][0]['no_new_upload'])
        self.at += timedelta(seconds=1)
        self.responses['one'] = book([A,HK])
        self.assertEqual(self.manager.automatic()['results'][0]['outcome'], 'updated')

    def test_linked_amount_only_and_unavailable_stock_price_do_not_disappear(self):
        with self.store.db() as db:
            manual = connectors.position('', 1, 78, 'CNY', app.today(), cls='cash')
            ident = self.store.insert_position(db, dict(manual, account_id=self.aid, asset_class='wealth',
                                                        quote_symbol='', name='手工金额'))
            self.store.put_setting(db, 'amount_only_positions', [ident])
        self.seed()
        before = self.saved(True)
        self.at += timedelta(hours=14)
        self.responses['one'] = book([dict(A, currentPrice=None), HK], 501)
        result, = self.manager.automatic()['results']
        self.assertEqual(result['outcome'], 'unverified')
        self.assertEqual(before, self.saved(True))
        self.responses['one'] = book([A, HK], -100)
        self.assertEqual(self.manager.automatic()['results'][0]['outcome'], 'updated')
        live = self.store.overview()['positions']
        self.assertEqual([(p['quantity'], p['price']) for p in live if p['id']==ident], [(1, 78)])
        self.assertEqual([(p['currency'], p['base_value']) for p in live if p['asset_class']=='liability'], [('CNY', -100)])

    def test_same_phone_time_bad_second_read_never_writes_or_retries_again(self):
        self.responses['one'] = book([A])
        initial = self.seed()
        before = self.saved(True)
        self.at += timedelta(hours=14)
        sale = book([], 1500)
        for second in (book([], 1499), book([A]), dict(sale, partial=True), dict(sale, totalAsset=1),
                       book([dict(A, holdQuantity=0, marketValue=0)], 1500),
                       dict(sale, fundKey='other'), dict(sale, lastSyncTime='2026-12-18 15:29:59')):
            self.at += timedelta(seconds=1)
            calls = self.responses_in_order(sale, second)
            result, = self.manager.automatic()['results']
            self.assertEqual(len(calls), 2)
            self.assertEqual((result['ok'], result['outcome']), (False, 'unverified'))
            self.assertNotIn('no_new_upload', result)
            self.assertEqual(result['as_of'], initial['as_of'])
            self.assertEqual(self.saved(True), before)

    def test_same_phone_time_manual_preview_does_not_win_over_a_later_read(self):
        self.responses['one'] = book([A])
        self.seed()
        self.at += timedelta(hours=14)
        before = self.saved()
        self.responses['one'] = book([dict(A, currentPrice=11, marketValue=1100)])
        first = self.fetch()
        self.assertFalse(first['blocked'])
        self.assertEqual(before, self.saved())
        self.responses['one'] = book([dict(A, currentPrice=12, marketValue=1200)])
        second = self.fetch()
        self.assertFalse(second['blocked'])
        with self.assertRaises(connectors.ConnectorError):
            self.manager.apply(first['id'], self.aid, confirmed=True, auto_apply=True)
        with self.assertRaises(connectors.ConnectorError):
            self.manager.apply(second['id'], self.aid, auto_apply=True)
        self.assertEqual(before, self.saved())
        self.at += timedelta(minutes=5)
        self.assertTrue(self.manager.apply(second['id'], self.aid, confirmed=True, auto_apply=True)['committed'])
        self.assertEqual(self.update()['as_of'], second['as_of'])
        self.assertEqual(self.update()['last_success_at'], app.now())
        self.responses['one'] = book([dict(A, currentPrice=13, marketValue=1300)])
        pending = self.fetch()
        self.responses['one'] = book([dict(A, currentPrice=14, marketValue=1400)])
        self.assertEqual(self.manager.automatic()['results'][0]['outcome'], 'updated')
        with self.store.db() as db:
            self.assertNotEqual(db.execute('SELECT last_snapshot FROM account_links').fetchone()[0], pending['id'])
            self.assertEqual(db.execute("SELECT price FROM positions WHERE symbol='600000.SS'").fetchone()[0], 14)
        with self.assertRaises(connectors.ConnectorError):
            self.manager.apply(pending['id'], self.aid, confirmed=True, auto_apply=True)

    def test_same_second_recheck_invalidates_pending_change_and_keeps_internal_evidence_private(self):
        self.seed()
        self.at += timedelta(hours=14)
        self.assertTrue(self.manager.automatic()['results'][0]['no_new_upload'])
        self.responses['one'] = book(cash=501)
        pending = self.fetch()
        self.responses['one'] = book()
        current, = self.manager.automatic()['results']
        self.assertTrue(current['ok'] and current['no_new_upload'])
        self.assertNotIn('ths_observation', current)
        self.assertNotIn('ths_observation', json.dumps(self.store.overview()['settings']))
        with patch.object(self.manager.vault, 'read', return_value={}):
            self.assertNotIn('ths_observation', json.dumps(self.manager.state()))
        before = self.saved(True)
        with self.assertRaises(connectors.ConnectorError):
            self.manager.apply(pending['id'], self.aid, confirmed=True, auto_apply=True)
        self.assertEqual(self.saved(True), before)
        self.books[0]['lastSyncTime'] = '2026-12-19 07:50:00'
        self.responses['one'] = book(cash=501)
        later_upload = self.fetch()
        self.books[0]['lastSyncTime'] = PHONE
        self.responses['one'] = book()
        self.assertTrue(self.manager.automatic()['results'][0]['no_new_upload'])
        with self.assertRaises(connectors.ConnectorError):
            self.manager.apply(later_upload['id'], self.aid, confirmed=True, auto_apply=True)

    def test_read_day_legacy_position_migrates_only_with_a_real_change(self):
        self.at += timedelta(hours=14)
        old, = self.manager.fetch_ths_ledger()
        del old['ths_price_basis']
        for p in old['positions']:
            p['quote_date'] = app.today()
        self.manager.apply(self.manager.stage('ths_ledger', old), self.aid, confirmed=True, auto_apply=True)
        before = self.saved(True)
        self.assertTrue(self.manager.automatic()['results'][0]['no_new_upload'])
        self.assertEqual(before, self.saved(True))
        self.responses['one'] = book([dict(A, currentPrice=11, marketValue=1100), HK])
        result, = self.manager.automatic()['results']
        self.assertTrue(result['ok'] and result['valuation_only'])
        self.assertIn(before['external_snapshots'][0], self.saved(True)['external_snapshots'])
        with self.store.db() as db:
            self.assertEqual({p[0] for p in db.execute("SELECT quote_date FROM positions WHERE symbol!=''")}, {'2026-12-18'})

    def test_late_same_upload_change_cannot_replace_a_faster_read_or_preview(self):
        self.responses['one'] = book([A])
        self.seed()
        self.at += timedelta(hours=14)
        other = support.ScheduledStore(self.path, seed=False).integrations
        self.responses['one'] = book([dict(A, currentPrice=11, marketValue=1100)])
        latest = book([dict(A, currentPrice=12, marketValue=1200)])

        def fast(name, args):
            return self.tool(name, args) if name == 'promptAccountSelection' else latest

        def delayed(name, args):
            if name == 'queryStockPosition':
                with patch.object(other, 'ths_mcp_call', side_effect=lambda load: load(fast)):
                    winners.append(other.automatic()['results'][0] if automatic else other.fetch('ths_ledger')['snapshots'][0])
            return self.tool(name, args)

        self.manager.ths_mcp_call.side_effect = lambda load: load(delayed)
        winners = []
        automatic = False
        with self.assertRaisesRegex(connectors.ConnectorError, '较新预览'):
            self.fetch()
        self.assertEqual(self.manager.previews()[0]['id'], winners[0]['id'])
        automatic = True
        slow, = self.manager.automatic()['results']
        self.assertEqual(slow['outcome'], 'superseded')
        self.assertEqual(winners[1]['outcome'], 'updated')
        self.assertEqual(self.update()['outcome'], 'updated')
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT price FROM positions WHERE symbol='600000.SS'").fetchone()[0], 12)
        with self.assertRaises(connectors.ConnectorError):
            self.manager.apply(winners[0]['id'], self.aid, confirmed=True, auto_apply=True)

    def test_forged_or_unproved_change_cannot_be_confirmed(self):
        self.seed()
        self.at += timedelta(hours=14)
        self.responses['one'] = book([], 2500, ths_refresh={'reads': 1})
        payload, = self.manager.fetch_ths_ledger()
        self.assertEqual(payload['ths_refresh']['reads'], 2)
        before = self.saved()
        for proof in (None, dict(payload['ths_refresh'], reads=1)):
            ident = self.manager.stage('ths_ledger', dict(payload, ths_refresh=proof))
            with self.assertRaises(connectors.ConnectorError):
                self.manager.apply(ident, self.aid, confirmed=True, auto_apply=True)
            self.assertEqual(self.saved(), before)
        with self.store.db() as db:
            row = db.execute('SELECT id,payload FROM external_snapshots JOIN account_links ON id=last_snapshot').fetchone()
            tampered = dict(json.loads(row['payload']), ths_values='a'*64)
            digest = hashlib.sha256(json.dumps(tampered, sort_keys=True).encode()).hexdigest()
            db.execute('UPDATE external_snapshots SET payload=?,fingerprint=? WHERE id=?',
                       (json.dumps(tampered), digest, row['id']))
        for data in (book(), book([], 2500), book([dict(A, currentPrice=11, marketValue=1100), HK])):
            self.responses['one'] = data
            result, = self.manager.automatic()['results']
            self.assertEqual((result['ok'], result['outcome']), (False, 'unverified'))
            self.assertNotIn('no_new_upload', result)
            self.assertEqual(self.saved(), before)

    def test_same_phone_time_restart_retry_confirms_only_the_failed_book(self):
        other = self.seed_two_books()
        self.at = self.at.replace(hour=9, minute=5)
        sale = book([], 1500)
        calls = self.responses_in_order(sale, book([A]), self.responses['two'])
        with patch.object(app, 'fetch_fx_rates', return_value=(app.today(), {'USD':7, 'HKD':.9}, 'fixture')), \
             patch.object(app.market_radar, 'refresh', return_value=[]), \
             patch.object(portfolio_tools.PortfolioTools, 'refresh_market', return_value=[]), \
             patch.object(connectors.Integrations, 'prime_stock_quotes'):
            self.assertTrue(app.daily_update(self.store, self.at))
            self.assertEqual([q['fundKey'] for q in calls], ['one', 'one', 'two'])
            with self.store.db() as db:
                status = self.store.get_settings(db)['daily_update_status']
                self.assertEqual(set(status['retry_providers']['ths_ledger']), {self.aid})
                prior = self.manager._account_updates(db)[other]
            self.restart()
            self.assertFalse(app.daily_update(self.store, self.at + timedelta(minutes=59)))
            self.at += timedelta(hours=1)
            calls = self.responses_in_order(sale, sale, self.responses['two'])
            self.assertTrue(app.daily_update(self.store, self.at))
            self.assertEqual(self.update()['outcome'], 'updated')
            self.assertEqual([q['fundKey'] for q in calls], ['one', 'one', 'two'])
            self.assertFalse(app.daily_update(self.store, self.at + timedelta(hours=1)))
            with self.store.db() as db:
                self.assertEqual(self.store.get_settings(db)['daily_update_status']['outcome'], 'success')
                self.assertEqual(self.manager._account_updates(db)[other], prior)

    def test_status_changed_during_fetch_cannot_be_cleared_by_an_older_poll(self):
        self.seed()
        before = self.saved(True)
        self.at += timedelta(days=1)
        other = support.ScheduledStore(self.path, seed=False)
        original = self.manager.fetch_ths_ledger

        def race(**kwargs):
            data = original(**kwargs)
            with other.db() as db:
                other.integrations._save_account_update(db, 'ths_ledger', self.aid, 'failed', '模拟较新失败')
            return data

        with patch.object(self.manager, 'fetch_ths_ledger', side_effect=race):
            self.assertEqual(self.manager.automatic()['results'][0]['outcome'], 'superseded')
        self.assertEqual(self.update()['outcome'], 'failed')
        self.assertEqual(self.saved(True), before)

    def test_old_manual_preview_cannot_erase_a_same_second_failure_or_newer_preview(self):
        self.seed()
        self.at += timedelta(days=1)
        stale = self.fetch()
        before = self.saved()
        with patch.object(self.manager, 'ths_mcp_call', side_effect=connectors.ConnectorError('模拟授权失败')):
            self.assertEqual(self.manager.automatic()['status'], 'failed')
        with self.assertRaises(connectors.ConnectorError):
            self.manager.apply(stale['id'], self.aid, confirmed=True, auto_apply=True)
        self.assertEqual(self.update()['outcome'], 'failed')
        self.at += timedelta(seconds=1)
        preview = self.fetch()
        self.responses['one'] = book(cash=501, totalAsset=2500)
        self.assertTrue(self.fetch()['blocked'])
        with self.assertRaises(connectors.ConnectorError):
            self.manager.apply(preview['id'], self.aid, confirmed=True, auto_apply=True)
        self.assertEqual(self.saved(), before)
        self.assertEqual(self.update()['outcome'], 'failed')

    def test_retained_cost_and_offsetting_hk_values_are_not_read_metadata(self):
        hk = dict(HK, holdRate=None)
        second = dict(hk, stockCode='00700')
        self.responses['one'] = book([hk, second])
        self.seed()
        self.at += timedelta(days=1)
        before = self.saved()
        for rows in ([dict(hk, costPrice=9), second],
                     [dict(hk, marketValue=990), dict(second, marketValue=1010)]):
            self.responses_in_order(book(rows), book([hk, second]))
            self.assertEqual(self.manager.automatic()['results'][0]['outcome'], 'unverified')
            self.assertEqual(self.saved(), before)
        self.responses_in_order(book(rows), book(rows[::-1]))
        result, = self.manager.automatic()['results']
        self.assertEqual(result['outcome'], 'updated')
        self.assertNotIn('no_new_upload', result)
        self.responses_in_order(book(rows))
        with self.store.db() as db:
            db.execute("UPDATE positions SET cost_basis=700 WHERE currency='HKD'")
        before = self.saved()
        self.assertEqual(self.manager.automatic()['results'][0]['outcome'], 'unverified')
        self.assertEqual(self.saved(), before)

    def test_morning_retry_verifies_numeric_zero_only_after_full_reread(self):
        flat = dict(HK, costPrice=12.5, holdRate=0)
        self.responses['one'] = book([A, flat])
        first = self.seed()
        prior = self.update()
        saved = self.saved(True)
        self.at += timedelta(hours=15, minutes=5)
        # A changed rate is still evidence, even when it yields the same HKD cost.
        self.responses_in_order(book([A, dict(flat, holdRate=.001)]), book([A, flat]))
        with patch.object(app, 'fetch_fx_rates', return_value=(app.today(), {'USD':7, 'HKD':.91}, 'fixture')), \
             patch.object(app.market_radar, 'refresh', return_value=[]), \
             patch.object(self.store.tools, 'refresh_market', return_value=[]), \
             patch.object(self.manager, 'prime_stock_quotes'):
            self.assertTrue(app.daily_update(self.store, self.at))
            failed, = [r for r in self.store.sync_state['results'] if r.get('scope') == 'account']
            self.assertEqual((failed['ok'], failed['outcome']), (False, 'unverified'))
            self.assertNotIn('no_new_upload', failed)
            self.assertEqual(failed['last_success_at'], prior['last_success_at'])
            self.assertFalse(app.daily_update(self.store, self.at + timedelta(minutes=59)))
            self.responses_in_order(book([dict(flat, holdRate='-0.0000'), A]))
            self.at += timedelta(hours=1)
            self.assertTrue(app.daily_update(self.store, self.at))
            self.assertFalse(app.daily_update(self.store, self.at + timedelta(hours=1)))
        result, = self.store.sync_state['results']
        self.assertEqual((result['ok'], result['outcome']), (True, 'unchanged'))
        self.assertTrue(result['no_new_upload'])
        self.assertEqual(result['as_of'], first['as_of'])
        self.assertEqual(result['last_attempt_at'], app.now())
        self.assertEqual(result['last_success_at'], prior['last_success_at'])
        self.assertTrue(self.update()['no_new_upload'])
        self.assertEqual(collection_workflow.load(self.store)['accounts'][0]['broker_status']['outcome'], 'verified')
        # Daily valuation snapshots can change with FX. The account must not.
        after = self.saved(True)
        for table in saved.keys() - {'snapshots'}:
            self.assertEqual(after[table], saved[table], table)

    def test_signed_zero_repeat_and_nonzero_or_missing_values(self):
        flat = dict(A, costPrice=10, holdRate='-0.00')
        self.responses['one'] = book([flat, HK])
        self.seed()
        saved = self.saved(True)
        self.at += timedelta(days=1)
        for rate, expected in ((0.0, 'unchanged'), (None, 'unverified'), (-.00001, 'unverified'),
                               ('-1e-400', 'unverified'), ('1e-400', 'unverified')):
            with self.subTest(rate=rate):
                self.responses_in_order(book([dict(flat, holdRate=rate), HK]), book([flat, HK]))
                result, = self.manager.automatic()['results']
                self.assertEqual(result['outcome'], expected)
                self.assertEqual(self.saved(True), saved)

    @contextmanager
    def raw_phone(self, raw, sse=False, nested=False, *, listing=None, rewrite=None):
        manager = connectors.Integrations(self.store)

        def response(request, timeout):
            rpc = json.loads(request.data)
            if rpc['method'] == 'tools/call':
                if rpc['params']['name'] == 'promptAccountSelection':
                    content = listing if listing is not None else json.dumps({'fund_key': self.books})
                else:
                    self.assertEqual(rpc['params']['name'], 'queryStockPosition')
                    content = raw[rpc['params']['arguments']['fundKey']]
                    if not isinstance(content, str):
                        content = next(content)
                result = (json.dumps({'content': [{'type': 'text', 'text': content}]}) if nested
                          else '{"structuredContent":' + content + '}')
            else:
                result = '{}'
            text = '{"id":' + json.dumps(rpc.get('id')) + ',"result":' + result + '}'
            if rewrite and rpc['method'] == 'tools/call' and rpc['params']['name'] == 'queryStockPosition':
                text = rewrite(text)
            stream = BytesIO(('data: ' + text + '\n\n' if sse else text).encode())
            stream.headers = {'Content-Type': 'text/event-stream' if sse else 'application/json'}
            return stream

        with patch.object(self.store, 'integrations', manager), \
             patch.object(manager, '_ths_access_token', return_value='fixture'), \
             patch.object(connectors, '_ssl_opener') as opener:
            opener.return_value.open.side_effect = response
            yield manager

    @staticmethod
    def raw_sale(fields):
        # These are literal wire members. A dict would already have lost duplicates.
        return ('{"currency":"CNY","holdings":[{"stockCode":"600000",' + fields + '}],'
                '"availableFunds":1500,"totalAsset":1500,"totalMarketValue":0,"totalLiability":0}')

    def seed_two_books(self):
        self.responses['one'] = book([A])
        self.books.append(dict(id='two', name='模拟二', lastSyncTime=PHONE))
        self.responses['two'] = book([HK])
        with self.store.db() as db:
            other = self.store.account(db, '本地二', 'CNY')
        for snapshot, aid in zip(self.manager.fetch('ths_ledger')['snapshots'], (self.aid, other)):
            self.manager.apply(snapshot['id'], aid, confirmed=True, auto_apply=True)
        self.at += timedelta(hours=14)
        return other

    def test_duplicate_wire_members_never_prove_a_sale_or_repeat(self):
        other = self.seed_two_books()
        before = self.saved(True)
        prior = self.update()
        valid = '"holdQuantity":0,"marketValue":0'
        cases = [self.raw_sale(valid + r',"extra":[{"k":1,"\u006b":2}]'),
                 self.raw_sale(valid).replace('"holdings":', '"holdings":[],"holdings":'),
                 self.raw_sale(valid).replace('"totalAsset":', '"totalAsset":0,"totalAsset":'),
                 self.raw_sale(valid + ',"ths_rows_checked":true,"holdQuantity":0')]
        for field, escaped, value, rest in (
            ('holdQuantity', r'hold\u0051uantity', 100, '"marketValue":0'),
            ('count', r'c\u006funt', 100, '"value":0'),
            ('marketValue', r'market\u0056alue', 1000, '"holdQuantity":0'),
            ('value', r'\u0076alue', 1000, '"count":0'),
        ):
            for key in (field, escaped):
                for first, last in ((value, 0), (0, value)):
                    cases.append(self.raw_sale(f'"{key}":{first},"{field}":{last},' + rest))
        repeat = json.dumps(book([A])).replace('"holdQuantity":', '"holdQuantity":0,"holdQuantity":')
        raw = {'two': json.dumps(book([HK]))}
        for sse, nested in ((False, False), (True, False), (False, True), (True, True)):
            with self.raw_phone(raw, sse, nested) as manager:
                for body in [repeat, *cases]:
                    with self.subTest(sse=sse, nested=nested, body=body):
                        raw['one'] = body
                        self.books[0]['lastSyncTime'] = PHONE if body == repeat else '2026-12-19 07:50:00'
                        self.at += timedelta(seconds=1)
                        results = {r['account_id']: r for r in manager.automatic()['results']}
                        bad, good = results[self.aid], results[other]
                        self.assertEqual((bad['ok'], bad['outcome']), (False, 'unverified'))
                        self.assertNotIn('no_new_upload', bad)
                        for key in ('as_of', 'last_success_at'):
                            self.assertEqual(bad[key], prior[key])
                        self.assertTrue(good['ok'] and good['no_new_upload'])
                        with self.assertRaises(connectors.ConnectorError):
                            manager.fetch('ths_ledger')
                        self.assertEqual(before, self.saved(True))
        self.books[1]['lastSyncTime'] = '2026-12-19 07:55:00'
        self.books.reverse()
        raw['two'] = json.dumps(book([HK], cash=600))
        with self.raw_phone(raw, sse=True, nested=True) as manager:
            results = {r['account_id']: r for r in manager.automatic()['results']}
            self.assertEqual((results[self.aid]['outcome'], results[other]['outcome']), ('unverified', 'updated'))

    def test_duplicate_list_identity_or_rpc_route_blocks_the_group(self):
        self.seed_two_books()
        before = self.saved(True)
        self.books[0]['lastSyncTime'] = '2026-12-19 07:50:00'
        raw = {'one': self.raw_sale('"holdQuantity":0,"marketValue":0'), 'two': json.dumps(book([HK]))}
        listing = json.dumps({'fund_key': self.books}).replace('"id":', r'"i\u0064":"other","id":', 1)
        for sse, nested in ((False, False), (True, False), (False, True), (True, True)):
            route = 'content' if nested else 'structuredContent'
            for options in (dict(listing=listing),
                            dict(rewrite=lambda t: t.replace('"id":', r'"i\u0064":0,"id":', 1)),
                            dict(rewrite=lambda t: t.replace('"result":', '"result":{},"result":', 1)),
                            dict(rewrite=lambda t: t.replace(f'"{route}"', f'"{route}":null,"{route}"', 1))):
                with self.raw_phone(raw, sse, nested, **options) as manager:
                    self.at += timedelta(seconds=1)
                    result = manager.automatic()
                    self.assertEqual(result['status'], 'failed')
                    self.assertEqual(len(result['results']), 2)
                    for item in result['results']:
                        self.assertFalse(item['ok'])
                        self.assertNotIn('no_new_upload', item)
                    with self.assertRaises(connectors.ConnectorError):
                        manager.fetch('ths_ledger')
                    self.assertEqual(before, self.saved(True))

    def test_same_time_reread_also_rejects_raw_duplicate_members_without_hurting_peer(self):
        other = self.seed_two_books()
        sale = self.raw_sale('"holdQuantity":0,"marketValue":0')
        bad = self.raw_sale(r'"holdQuantity":100,"hold\u0051uantity":0,"marketValue":0')
        before = self.saved(True)
        for sse, nested in ((False, False), (True, False), (False, True), (True, True)):
            raw = {'one': iter([sale, bad, sale, bad]), 'two': json.dumps(book([HK]))}
            with self.raw_phone(raw, sse, nested) as manager:
                results = {r['account_id']: r for r in manager.automatic()['results']}
                self.assertEqual(results[self.aid]['outcome'], 'unverified')
                self.assertNotIn('no_new_upload', results[self.aid])
                self.assertTrue(results[other]['no_new_upload'])
                with self.assertRaisesRegex(connectors.ConnectorError, '重复'):
                    manager.fetch('ths_ledger')
                self.assertEqual(self.saved(True), before)
        raw = {'one': iter([sale, sale, sale]), 'two': json.dumps(book([HK]))}
        with self.raw_phone(raw, True, True) as manager:
            results = {r['account_id']: r for r in manager.automatic()['results']}
            self.assertEqual(results[self.aid]['outcome'], 'updated')
            self.assertTrue(all(r['no_new_upload'] for r in manager.automatic()['results']))

    def test_duplicate_json_daily_retry_requires_a_clean_read(self):
        self.responses['one'] = book([A])
        self.seed()
        prior = self.update()
        self.at += timedelta(hours=14)
        self.books[0]['lastSyncTime'] = '2026-12-19 07:50:00'
        bad = self.raw_sale('"holdQuantity":100,"holdQuantity":0,"marketValue":0')
        sale = self.raw_sale('"holdQuantity":0,"marketValue":0')
        with patch.object(app, 'fetch_fx_rates', return_value=(app.today(), {'USD':7}, 'fixture')), \
             patch.object(app.market_radar, 'refresh', return_value=[]), \
             patch.object(portfolio_tools.PortfolioTools, 'refresh_market', return_value=[]), \
             patch.object(connectors.Integrations, 'prime_stock_quotes'):
            for recovered in (False, True):
                self.at = self.at.replace(day=20 if recovered else 19, hour=9, minute=5)
                self.books[0]['lastSyncTime'] = self.at.strftime('%Y-%m-%d 07:50:00')
                before = self.saved(True)
                with self.raw_phone({'one': bad}):
                    self.assertTrue(app.daily_update(self.store, self.at))
                self.assertEqual(self.update()['outcome'], 'unverified')
                self.assertEqual(self.update()['last_success_at'], prior['last_success_at'])
                self.restart()
                self.assertFalse(app.daily_update(self.store, self.at + timedelta(minutes=59)))
                self.at += timedelta(hours=1)
                with self.raw_phone({'one': sale if recovered else bad}, sse=True, nested=True):
                    self.assertTrue(app.daily_update(self.store, self.at))
                self.assertEqual(self.update()['outcome'], 'updated' if recovered else 'unverified')
                status = self.store.overview()['settings']['daily_update_status']
                first, second = status['account_checks']
                self.assertEqual((first['attempt'], first['ok'], first['outcome']), (1, False, 'unverified'))
                self.assertEqual((second['attempt'],second['ok']), (2,recovered))
                self.assertNotIn('verified_at',first)
                if recovered:
                    self.assertEqual(second['uploaded_at'], self.books[0]['lastSyncTime'])
                    self.assertEqual(second['verified_at'], app.now())
                    self.assertEqual(second['applied_at'], app.now())
                self.assertNotIn('no_new_upload', self.update())
                self.assertFalse(app.daily_update(self.store, self.at + timedelta(hours=1)))
                if not recovered:
                    after = self.saved(True)
                    for key in before.keys() - {'snapshots'}:
                        self.assertEqual(before[key], after[key])
        with self.raw_phone({'one': sale}) as manager:
            self.assertTrue(manager.automatic()['results'][0]['no_new_upload'])

    def test_pending_sale_from_last_wins_decoder_needs_a_new_read(self):
        self.responses['one'] = book([A])
        self.seed()
        self.at += timedelta(hours=14)
        self.books[0]['lastSyncTime'] = '2026-12-19 07:50:00'
        # The earlier decoder could already have discarded the nonzero member.
        self.responses['one'] = book([], cash=1500)
        pending, = self.manager.fetch_ths_ledger()
        pending['ths_rows_checked'] = True
        ident = self.manager.stage('ths_ledger', pending)
        self.restart()
        before = self.saved(True)
        self.assertTrue(self.manager.preview(ident, self.aid)['blocked'])
        with self.assertRaisesRegex(connectors.ConnectorError, '重新'):
            self.manager.apply(ident, self.aid, confirmed=True, auto_apply=True)
        self.assertEqual(before, self.saved(True))
        with self.raw_phone({'one': self.raw_sale('"holdQuantity":0,"marketValue":0')}) as manager:
            fresh, = manager.fetch('ths_ledger')['snapshots']
            self.assertFalse(fresh['blocked'])
            self.assertNotEqual(fresh['id'], ident)
            with self.assertRaises(connectors.ConnectorError):
                manager.apply(fresh['id'], self.aid, confirmed=False, auto_apply=True)
            self.assertTrue(manager.apply(fresh['id'], self.aid, confirmed=True, auto_apply=True)['committed'])

    def test_raw_json_underflow_is_not_zero_in_any_phone_envelope(self):
        flat = dict(A, holdRate=0, costPrice=0)
        self.responses['one'] = book([flat], cash=0)
        self.seed()
        before = self.saved(True)
        self.at += timedelta(days=1)
        raw = {}
        for sse, nested in ((False, False), (True, False), (False, True), (True, True)):
            with self.raw_phone(raw, sse, nested) as manager:
                for field in ('holdRate', 'costPrice', 'totalLiability', 'availableFunds'):
                    for literal in ('1e-400', '-1e-400', '"1e-400"', '"-1e-400"', '-0.0', '"-0.00"'):
                        with self.subTest(sse=sse, nested=nested, field=field, literal=literal):
                            data = book([flat.copy()], cash=0)
                            target = data if field in data else data['holdings'][0]
                            target[field] = 'NUMBER'
                            raw['one'] = json.dumps(data).replace('"NUMBER"', literal)
                            self.at += timedelta(seconds=1)
                            result, = manager.automatic()['results']
                            if '1e-' in literal:
                                self.assertEqual((result['ok'], result['outcome']), (False, 'unverified'))
                                self.assertNotIn('no_new_upload', result)
                            else:
                                self.assertTrue(result['ok'] and result['no_new_upload'])
                            self.assertEqual(self.saved(True), before)

    def test_conflicting_aliases_cannot_confirm_a_repeat_or_sale(self):
        self.responses['one'] = book([A])
        first = self.seed()
        before = self.saved(True)
        self.at += timedelta(hours=14)
        closed = dict(A, holdQuantity=0, marketValue=0, count=0, value=0)
        raw = {}
        for sse, nested in ((False, False), (True, False), (False, True), (True, True)):
            with self.raw_phone(raw, sse, nested) as manager:
                for primary, alias, number in (('holdQuantity', 'count', '100'), ('marketValue', 'value', '1000')):
                    cases = [(A, alias, number+'.000000000000000001'), (A, alias, '0')]
                    cases.extend((closed, alias, v) for v in (number, '1e-400', '"-1e-400"', 'true', 'null', '""'))
                    cases.extend((closed, primary, v) for v in ('null', '"1e-400"', '-1e-400'))
                    for row, field, literal in cases:
                        with self.subTest(sse=sse, nested=nested, field=field, literal=literal):
                            sale = row is closed
                            self.books[0]['lastSyncTime'] = '2026-12-19 07:50:00' if sale else PHONE
                            data = book([row.copy()], cash=1500 if sale else 500)
                            data['holdings'][0][field] = 'NUMBER'
                            raw['one'] = json.dumps(data).replace('"NUMBER"', literal)
                            self.at += timedelta(seconds=1)
                            result, = manager.automatic()['results']
                            self.assertEqual((result['ok'], result['outcome']), (False, 'unverified'))
                            self.assertNotIn('no_new_upload', result)
                            self.assertEqual(result['as_of'], first['as_of'])
                            with self.assertRaises(connectors.ConnectorError):
                                manager.fetch('ths_ledger')
                            self.assertEqual(before, self.saved(True))

    def test_primary_fallback_and_equivalent_aliases_allow_repeat_and_real_sale(self):
        self.responses['one'] = book([A])
        self.seed()
        self.at += timedelta(hours=14)
        for sale in (False, True):
            if sale:
                self.books[0]['lastSyncTime'] = '2026-12-19 07:50:00'
            qty, mv = (0, 0) if sale else (100, 1000)
            for mode in ('fallback', 'both', 'primary'):
                row = dict(A, holdQuantity=qty, marketValue=mv)
                data = book([row], cash=1500 if sale else 500)
                if mode != 'primary':
                    row.update(count='-0.00' if sale else '1e2', value=str(mv)+'.00')
                if mode == 'fallback':
                    del row['holdQuantity'], row['marketValue']
                self.at += timedelta(seconds=1)
                with self.raw_phone({'one': json.dumps(data)}) as manager:
                    result, = manager.automatic()['results']
                changed = sale and mode == 'fallback'
                self.assertEqual(result['outcome'], 'updated' if changed else 'unchanged')
                self.assertEqual(bool(result.get('no_new_upload')), not changed)
        with self.store.db() as db:
            self.assertEqual(list(map(tuple, db.execute("SELECT symbol,price FROM positions WHERE active=1"))),
                             [('', 1500)])

    def test_alias_sale_daily_retry_requires_a_valid_reread(self):
        self.responses['one'] = book([A])
        self.seed()
        prior = self.update()
        before = self.saved(True)
        self.at += timedelta(hours=14)
        closed = dict(A, holdQuantity=0, marketValue=0, count=0, value=0)
        with patch.object(app, 'fetch_fx_rates', return_value=(app.today(), {'USD':7}, 'fixture')), \
             patch.object(app.market_radar, 'refresh', return_value=[]), \
             patch.object(portfolio_tools.PortfolioTools, 'refresh_market', return_value=[]), \
             patch.object(connectors.Integrations, 'prime_stock_quotes'):
            for day, valid_retry in enumerate((False, True)):
                self.at = self.at.replace(day=19+day, hour=9, minute=5)
                self.books[0]['lastSyncTime'] = self.at.strftime('%Y-%m-%d 07:50:00')
                raw = json.dumps(book([dict(closed, count=100)], cash=1500))
                with self.raw_phone({'one': raw}):
                    self.assertTrue(app.daily_update(self.store, self.at))
                self.assertEqual(self.update()['outcome'], 'unverified')
                self.assertNotIn('no_new_upload', self.update())
                self.assertEqual(self.update()['last_success_at'], prior['last_success_at'])
                self.restart()
                self.assertFalse(app.daily_update(self.store, self.at + timedelta(minutes=59)))
                self.at += timedelta(hours=1)
                row = closed if valid_retry else dict(closed, value=1000)
                with self.raw_phone({'one': json.dumps(book([row], cash=1500))}, sse=True, nested=True):
                    self.assertTrue(app.daily_update(self.store, self.at))
                self.assertEqual(self.update()['outcome'], 'updated' if valid_retry else 'unverified')
                self.assertNotIn('no_new_upload', self.update())
                self.assertFalse(app.daily_update(self.store, self.at + timedelta(hours=1)))
                if not valid_retry:
                    for table in before.keys() - {'snapshots'}:
                        self.assertEqual(before[table], self.saved(True)[table])

    def test_raw_arithmetic_and_alias_errors_are_local_to_one_book(self):
        self.books.append(dict(id='two', name='模拟二', lastSyncTime=PHONE))
        self.responses['two'] = book([A])
        with self.store.db() as db:
            other = self.store.account(db, '本地二', 'CNY')
        first, second = self.manager.fetch('ths_ledger')['snapshots']
        for target, snapshot in ((self.aid, first), (other, second)):
            self.manager.apply(snapshot['id'], target, confirmed=True, auto_apply=True)
        self.at += timedelta(hours=14)
        self.books[1]['lastSyncTime'] = '2026-12-19 07:50:00'
        before = self.saved(True)
        raw = {'one': json.dumps(book())}
        with self.raw_phone(raw, sse=True) as manager:
            for data, number in ((book([dict(HK, holdQuantity='X', currentPrice=.01, marketValue=.01)]), '5e-324'),
                                 (book([dict(A, holdQuantity='X', currentPrice=.01, marketValue=.01)]), '5e-324'),
                                 (book([A], totalAsset='X'), '1'+'0'*400),
                                 (book([A], totalAsset='X'), '1'+'0'*4700),
                                 (book([dict(A, costPrice='X')]), '1'+'0'*400),
                                 (book([dict(A, holdRate='X')]), '1'+'0'*400),
                                 (book([dict(A, holdQuantity=0, marketValue=0, count='X')], 1500), '100')):
                raw['two'] = json.dumps(data).replace('"X"', number)
                self.books.reverse()
                self.at += timedelta(seconds=1)
                results = {r['account_id']: r for r in manager.automatic()['results']}
                self.assertEqual(results[other]['outcome'], 'unverified')
                self.assertNotIn('no_new_upload', results[other])
                self.assertTrue(results[self.aid]['ok'] and results[self.aid]['no_new_upload'])
                self.assertEqual(self.saved(True), before)
                with self.assertRaises(connectors.ConnectorError):
                    manager.fetch('ths_ledger')
            self.books.sort(key=lambda b: b['id'])
            self.books[0]['lastSyncTime'] = '2026-12-19 07:55:00'
            raw['one'] = json.dumps(book(cash=600))
            results = {r['account_id']: r for r in manager.automatic()['results']}
            self.assertEqual((results[self.aid]['outcome'], results[other]['outcome']), ('updated', 'unverified'))

    def test_old_pending_reduction_needs_new_read_even_with_confirmation(self):
        # Model an older parser's signed, normalized snapshots. No raw rows survive staging.
        initial, = self.manager.fetch_ths_ledger()
        initial.pop('ths_rows_checked', None)
        anchor = self.manager.stage('ths_ledger', initial)
        self.manager.apply(anchor, self.aid, confirmed=True, auto_apply=True)
        self.at += timedelta(hours=14)
        self.assertTrue(self.manager.automatic()['results'][0]['no_new_upload'])
        self.books[0]['lastSyncTime'] = '2026-12-19 07:50:00'
        for rows, cash in (([A], 1500), ([dict(A, holdQuantity=50, marketValue=500), HK], 1000), ([], 2500)):
            self.responses['one'] = book(rows, cash)
            pending, = self.manager.fetch_ths_ledger()
            pending.pop('ths_rows_checked', None)
            ident = self.manager.stage('ths_ledger', pending)
            self.restart()
            before = self.saved(True)
            with patch.object(self.manager, 'ths_mcp_call') as read:
                preview, = self.manager.previews()
                self.assertEqual(preview['id'], ident)
                self.assertTrue(preview['blocked'])
                self.assertRegex(preview['error'], '重新')
                with self.assertRaisesRegex(connectors.ConnectorError, '重新'):
                    self.manager.apply(ident, self.aid, confirmed=True, auto_apply=True)
                # Revalidate in the write transaction even if the preview was cached before upgrade.
                with patch.object(self.manager, 'preview', return_value=dict(preview, blocked=False)):
                    with self.assertRaisesRegex(connectors.ConnectorError, '重新'):
                        self.manager.apply(ident, self.aid, confirmed=True, auto_apply=True)
                read.assert_not_called()
            self.assertEqual(self.saved(True), before)
        fresh = self.fetch()
        self.assertNotEqual(ident, fresh['id'])
        self.assertFalse(fresh['blocked'])
        self.assertTrue(self.manager.apply(fresh['id'], self.aid, confirmed=True, auto_apply=True)['committed'])
        self.assertTrue(self.manager.automatic()['results'][0]['no_new_upload'])

    def test_unlinked_old_preview_cannot_reduce_the_selected_account(self):
        initial = self.seed()
        self.manager.unlink('ths_ledger', initial['external_id'])
        self.responses['one'] = book([dict(A, holdQuantity=50, marketValue=500)], cash=2000)
        pending, = self.manager.fetch_ths_ledger()
        pending.pop('ths_rows_checked', None)
        ident = self.manager.stage('ths_ledger', pending)
        before = self.saved(True)
        self.assertTrue(self.manager.preview(ident, self.aid)['blocked'])
        with self.assertRaisesRegex(connectors.ConnectorError, '重新'):
            self.manager.apply(ident, self.aid, confirmed=True)
        self.assertEqual(self.saved(True), before)
        fresh = self.fetch()
        self.assertTrue(self.manager.apply(fresh['id'], self.aid, confirmed=True)['committed'])

    def test_non_phone_json_uses_normal_json_numbers(self):
        raw = b'{"price":1.23,"tiny":-1e-400,"label":"-1e-400"}'
        with patch.object(connectors, '_ssl_opener') as opener:
            opener.return_value.open.return_value = BytesIO(raw)
            result = connectors.request_json('https://api.tushare.pro/')
        self.assertEqual(result, json.loads(raw))
        self.assertIs(type(result['tiny']), float)

    def test_new_upload_cannot_turn_an_underflowing_quantity_into_a_sale(self):
        self.responses['one'] = book([A])
        self.seed()
        before = self.saved(True)
        self.at += timedelta(days=1)
        self.books[0]['lastSyncTime'] = '2026-12-19 17:30:00'
        self.responses['one'] = book([dict(A, holdQuantity='1e-400', marketValue=0)], cash=1500)
        result, = self.manager.automatic()['results']
        self.assertEqual((result['ok'], result['outcome']), (False, 'unverified'))
        self.assertNotIn('no_new_upload', result)
        with self.assertRaises(connectors.ConnectorError):
            self.fetch()
        self.assertEqual(self.saved(True), before)
        self.at += timedelta(minutes=1)
        self.responses['one'] = book([], cash=1500)
        self.assertEqual(self.manager.automatic()['results'][0]['outcome'], 'updated')

    def test_exact_legacy_negative_zero_witness_still_matches(self):
        flat = dict(A, costPrice=10, holdRate='-0.00')
        self.responses['one'] = book([flat])
        payload, = self.manager.fetch_ths_ledger()
        legacy = {'600000.SS:CNY': [1000.0, 10.0, 10.0, -0.0, '', '']}
        payload['ths_values'] = hashlib.sha256(json.dumps(legacy, sort_keys=True).encode()).hexdigest()
        self.manager.apply(self.manager.stage('ths_ledger', payload), self.aid, confirmed=True, auto_apply=True)
        saved = self.saved(True)
        self.at += timedelta(days=1)
        self.assertTrue(self.manager.automatic()['results'][0]['no_new_upload'])
        self.responses_in_order(book([dict(flat, holdRate=-.001)]), book([flat]))
        self.assertEqual(self.manager.automatic()['results'][0]['outcome'], 'unverified')
        self.assertEqual(self.saved(True), saved)

    def test_same_upload_market_value_sum_is_independent_of_row_order(self):
        one = dict(HK, stockCode='00700', marketValue=1099.10105)
        two = dict(HK, marketValue=1022.11)
        totals = dict(totalMarketValue=3121.21, totalAsset=3621.21)
        self.responses['one'] = book([one, two, A], **totals)
        self.seed()
        saved = self.saved(True)
        self.at += timedelta(days=1)
        # The old sequential float sums fell on opposite sides of a 4-place rounding tie.
        self.responses['one'] = book([one, A, two], **totals)
        result, = self.manager.automatic()['results']
        self.assertEqual(result['outcome'], 'unchanged')
        self.assertTrue(result['no_new_upload'])
        self.responses_in_order(book([dict(one, marketValue=1099.10104), A, two], **totals),
                                book([one, A, two], **totals))
        result, = self.manager.automatic()['results']
        self.assertEqual(result['outcome'], 'unverified')
        self.assertNotIn('no_new_upload', result)
        self.assertEqual(self.saved(True), saved)

    def check_reordered_boundary(self, x, y, mv, asset):
        one, two = dict(HK, stockCode='00700', marketValue=x), dict(HK, marketValue=y)
        totals = dict(totalMarketValue=mv, totalAsset=asset)
        self.responses['one'] = book([one, two, A], **totals)
        first = self.seed()
        prior = self.update()
        original = self.saved()
        self.at += timedelta(hours=15, minutes=5)
        reordered = book([one, A, two], **totals)
        self.responses['one'] = reordered
        with patch.object(app, 'fetch_fx_rates', side_effect=lambda _: (app.today(), {'USD':7, 'HKD':.9}, 'fixture')), \
             patch.object(app.market_radar, 'refresh', return_value=[]), \
             patch.object(portfolio_tools.PortfolioTools, 'refresh_market', return_value=[]), \
             patch.object(connectors.Integrations, 'prime_stock_quotes'):
            self.assertTrue(app.daily_update(self.store, self.at))
            self.assertEqual(self.update()['outcome'], 'unchanged')
            self.assertTrue(self.update()['no_new_upload'])
            preview = self.fetch()
            self.assertFalse(preview['blocked'])
            self.assertTrue(preview['no_new_upload'])
            self.assertEqual(preview['positions'], first['positions'])
            self.assertTrue(self.manager.apply(preview['id'], self.aid, confirmed=True, auto_apply=True)['no_new_upload'])
            self.at += timedelta(days=1)
            self.responses['one'] = dict(reordered, availableFunds=501)
            self.assertTrue(app.daily_update(self.store, self.at))
            self.assertEqual(self.update()['outcome'], 'unverified')
            self.assertNotIn('no_new_upload', self.update())
            self.restart()
            self.responses['one'] = reordered
            self.assertFalse(app.daily_update(self.store, self.at + timedelta(minutes=59)))
            self.at += timedelta(hours=1)
            self.assertTrue(app.daily_update(self.store, self.at))
            result, = self.store.sync_state['results']
            self.assertTrue(result['ok'] and result['no_new_upload'])
            self.assertEqual(result['as_of'], first['as_of'])
            self.assertEqual(result['last_success_at'], prior['last_success_at'])
            self.assertFalse(app.daily_update(self.store, self.at + timedelta(hours=1)))
        for change in (dict(totalMarketValue=mv-.1), dict(totalAsset=asset-.1), dict(totalLiability=None)):
            self.responses['one'] = dict(reordered, **change)
            result, = self.manager.automatic()['results']
            self.assertEqual(result['outcome'], 'unverified')
            self.assertNotIn('no_new_upload', result)
            self.assertTrue(self.fetch()['blocked'])
        offset = dict(reordered, holdings=[dict(one, marketValue=x-.01), A, dict(two, marketValue=y+.01)])
        self.responses_in_order(offset, reordered)
        result, = self.manager.automatic()['results']
        self.assertEqual(result['outcome'], 'unverified')
        self.assertNotIn('no_new_upload', result)
        self.responses_in_order(offset, reordered)
        try:
            self.assertTrue(self.fetch()['blocked'])
        except connectors.ConnectorError as exc:
            self.assertIn('不一致', str(exc))
        after = self.saved()
        for table in original.keys() - {'snapshots'}:
            self.assertEqual(after[table], original[table], table)

    def test_reorder_at_market_value_threshold(self):
        self.check_reordered_boundary(1000.07, 1020.99, 3021.01, 3521.03)

    def test_reorder_at_asset_rounding_threshold(self):
        self.check_reordered_boundary(1000.003, 1021.15705, 3021.16, 3521.11)

    def test_invalid_generated_date_or_changed_mapping_cannot_be_ignored(self):
        self.seed()
        self.at += timedelta(days=1)
        response = self.manager.fetch_ths_ledger()[0]
        response['positions'][0]['quote_date'] = '2026-12-17'
        bad = self.manager.stage('ths_ledger', response)
        self.assertTrue(self.manager.preview(bad)['blocked'])
        before = self.saved(True)
        with self.assertRaises(connectors.ConnectorError):
            self.manager.apply(bad, self.aid, confirmed=True, auto_apply=True)
        self.assertEqual(self.saved(True), before)
        with self.store.db() as db:
            old = dict(db.execute("SELECT * FROM positions WHERE currency='HKD'").fetchone())
            db.execute("UPDATE positions SET active=0 WHERE id=?", (old.pop('id'),))
            identical = self.store.insert_position(db, old)
            db.execute("UPDATE position_links SET position_id=? WHERE instrument_key='0941.HK:HKD'", (identical,))
        before = self.saved(True)
        self.assertEqual(self.manager.automatic()['results'][0]['outcome'], 'unverified')
        self.assertEqual(self.saved(True), before)

    def test_unlinked_manual_preview_requires_a_new_fetch_and_confirmation(self):
        self.seed()
        self.at += timedelta(days=1)
        stale = self.fetch()
        self.assertTrue(stale['no_new_upload'])
        self.manager.unlink('ths_ledger', stale['external_id'])
        before = self.saved(True)
        self.assertTrue(self.manager.preview(stale['id'], self.aid)['blocked'])
        with self.assertRaises(connectors.ConnectorError):
            self.manager.apply(stale['id'], self.aid, confirmed=True, auto_apply=True)
        self.assertEqual(self.saved(True), before)
        fresh = self.fetch()
        self.assertFalse(fresh['blocked'])
        with self.assertRaises(connectors.ConnectorError):
            self.manager.apply(fresh['id'], self.aid, auto_apply=True)

    def test_complete_new_upload_with_same_values_advances_only_the_real_snapshot(self):
        self.seed()
        old = self.saved()
        self.at += timedelta(days=1)
        self.books[0]['lastSyncTime'] = '2026-12-19 17:30:00'
        actual = self.manager.automatic()['results'][0]
        self.assertEqual(actual['outcome'], 'updated')
        self.assertNotIn('no_new_upload', actual)
        self.assertEqual(actual['as_of'], app.now())
        self.assertNotEqual(old['account_links'], self.saved()['account_links'])
        self.assertEqual(old['ledger'], self.saved()['ledger'])
        before = self.saved(True)
        self.at += timedelta(minutes=5)
        self.assertTrue(self.manager.automatic()['results'][0]['no_new_upload'])
        self.assertEqual(before, self.saved(True))

    def test_manual_edit_during_preview_and_missing_mapping_block_repeat(self):
        self.seed()
        self.at += timedelta(days=1)
        snapshot = self.fetch()
        preview = self.manager.preview
        other = support.ScheduledStore(self.path, seed=False)

        def edit(*args):
            result = preview(*args)
            self.assertFalse(result['blocked'])
            with other.db() as db:
                db.execute("UPDATE positions SET cost_basis=1 WHERE currency='HKD'")
            return result

        with patch.object(self.manager, 'preview', side_effect=edit), self.assertRaises(connectors.ConnectorError):
            self.manager.apply(snapshot['id'], self.aid, confirmed=True, auto_apply=True)
        before = self.saved()
        for stamp in (PHONE, '2026-12-19 17:30:00'):
            self.books[0]['lastSyncTime'] = stamp
            self.assertEqual(self.manager.automatic()['results'][0]['outcome'], 'unverified')
            self.assertEqual(self.saved(), before)
        with other.db() as db:
            db.execute("UPDATE positions SET cost_basis=1000 WHERE currency='HKD'")
            db.execute("DELETE FROM position_links WHERE instrument_key='0941.HK:HKD'")
        before = self.saved()
        self.assertEqual(self.manager.automatic()['results'][0]['outcome'], 'unverified')
        self.assertEqual(self.saved(), before)

    def test_owned_ths_cash_in_amount_only_positions_succeeds_while_unbound_manual_overlap_blocks(self):
        hk2 = dict(HK, stockCode='00700', stockName='模拟腾讯', holdQuantity=50, currentPrice=20, costPrice=18, marketValue=850)
        self.responses['one'] = book([HK, hk2], 500)
        self.seed()
        with self.store.db() as db:
            cash_pid = db.execute(
                "SELECT position_id FROM position_links WHERE provider='ths_ledger' AND instrument_key='cash:CNY'"
            ).fetchone()[0]
            unrelated = self.store.insert_position(db, dict(
                connectors.position('', 1, 88, 'CNY', app.today(), cls='cash'),
                account_id=self.aid, asset_class='wealth', quote_symbol='', name='独立手工理财'))
            self.store.put_setting(db, 'amount_only_positions', [cash_pid, unrelated])

        # Same upload: owned THS cash marked amount_only must not be misclassified as manual overlap.
        self.at += timedelta(hours=14)
        repeat = self.manager.automatic()['results'][0]
        self.assertEqual((repeat['ok'], repeat['outcome'], repeat.get('no_new_upload')), (True, 'unchanged', True))

        # Newer upload updating owned cash and liability still succeeds and preserves unrelated manual wealth.
        self.at += timedelta(minutes=5)
        self.books[0]['lastSyncTime'] = '2026-12-19 08:00:00'
        self.responses['one'] = book([HK, hk2], 620)
        updated = self.manager.automatic()['results'][0]
        self.assertEqual((updated['ok'], updated['outcome']), (True, 'updated'))
        live = {p['id']: p for p in self.store.overview()['positions']}
        self.assertEqual((live[cash_pid]['price'], live[cash_pid]['asset_class']), (620, 'cash'))
        self.assertEqual(live[unrelated]['base_value'], 88)

        self.at += timedelta(minutes=5)
        self.books[0]['lastSyncTime'] = '2026-12-19 08:05:00'
        self.responses['one'] = book([HK, hk2], -120)
        neg = self.manager.automatic()['results'][0]
        self.assertEqual((neg['ok'], neg['outcome']), (True, 'updated'))
        live = {p['id']: p for p in self.store.overview()['positions']}
        self.assertEqual((live[cash_pid]['price'], live[cash_pid]['asset_class']), (120, 'liability'))

        # Strict guards still hold: missing stock without proceeds is rejected even with owned cash in amount_only.
        self.at += timedelta(minutes=5)
        self.books[0]['lastSyncTime'] = '2026-12-19 08:10:00'
        self.responses['one'] = book([HK], 620)
        before = self.saved()
        missing = self.manager.automatic()['results'][0]
        self.assertEqual((missing['ok'], missing['outcome']), (False, 'unverified'))
        self.assertEqual(self.saved(), before)

        # Truly unbound manual cash in amount_only_positions must still be blocked as overlap.
        self.responses['one'] = book([HK, hk2], 650)
        with self.store.db() as db:
            extra_cash = self.store.insert_position(db, dict(
                connectors.position('', 1, 99, 'CNY', app.today(), cls='cash'),
                account_id=self.aid, quote_symbol='', name='手工现金'))
            self.store.put_setting(db, 'amount_only_positions', [cash_pid, unrelated, extra_cash])
        before = self.saved()
        overlap = self.manager.automatic()['results'][0]
        self.assertEqual((overlap['ok'], overlap['outcome']), (False, 'unverified'))
        self.assertIn('手工金额记录重叠', overlap['error'])
        self.assertEqual(self.saved(), before)

        # Unbound manual stock in amount_only_positions overlapping an incoming security must still be blocked.
        with self.store.db() as db:
            db.execute("UPDATE positions SET active=0 WHERE id=?", (extra_cash,))
            overlap_stock = self.store.insert_position(db, dict(
                connectors.position('0941.HK', 1, 1250, 'HKD', app.today(), name='手工港股'),
                account_id=self.aid, provider='manual', quote_symbol='0941.HK'))
            self.store.put_setting(db, 'amount_only_positions', [cash_pid, unrelated, overlap_stock])
        before = self.saved()
        overlap2 = self.manager.automatic()['results'][0]
        self.assertEqual((overlap2['ok'], overlap2['outcome']), (False, 'unverified'))
        self.assertIn('手工金额记录重叠', overlap2['error'])
        self.assertEqual(self.saved(), before)

        # A snapshot-flagged owned cash row in amount_only_positions must still be blocked.
        with self.store.db() as db:
            db.execute("UPDATE positions SET active=0 WHERE id=?", (overlap_stock,))
            db.execute("UPDATE positions SET is_snapshot=1 WHERE id=?", (cash_pid,))
            self.store.put_setting(db, 'amount_only_positions', [cash_pid, unrelated])
        before = self.saved()
        snap_err = self.manager.automatic()['results'][0]
        self.assertEqual((snap_err['ok'], snap_err['outcome']), (False, 'unverified'))
        self.assertIn('手工金额记录重叠', snap_err['error'])
        self.assertEqual(self.saved(), before)

        # Legacy receipt without ths_binding plus stray cash:HKD link to an amount_only manual HKD cash row
        # must be rejected rather than deactivating the HKD cash row on a newer CNY upload.
        with self.store.db() as db:
            db.execute("UPDATE positions SET is_snapshot=0 WHERE id=?", (cash_pid,))
            ext_id = db.execute(
                "SELECT external_id FROM account_links WHERE account_id=? AND provider='ths_ledger'",
                (self.aid,)).fetchone()[0]
            hkd_cash = self.store.insert_position(db, dict(
                connectors.position('', 1, 300, 'HKD', app.today(), cls='cash'),
                account_id=self.aid, quote_symbol='', name='手工港币现金'))
            db.execute("INSERT INTO position_links VALUES('ths_ledger',?,'cash:HKD',?)", (ext_id, hkd_cash))
            updates = self.manager._account_updates(db)
            updates[self.aid].pop('ths_binding', None)
            self.manager.save_account_updates(db, updates)
            self.store.put_setting(db, 'amount_only_positions', [cash_pid, unrelated, hkd_cash])
        self.at += timedelta(minutes=5)
        self.books[0]['lastSyncTime'] = '2026-12-19 08:15:00'
        self.responses['one'] = book([HK, hk2], 680)
        before = self.saved()
        hkd_err = self.manager.automatic()['results'][0]
        self.assertEqual((hkd_err['ok'], hkd_err['outcome']), (False, 'unverified'))
        self.assertIn('手工金额记录重叠', hkd_err['error'])
        self.assertEqual(self.saved(), before)
        with self.store.db() as db:
            row = db.execute("SELECT active, price FROM positions WHERE id=?", (hkd_cash,)).fetchone()
            self.assertEqual(tuple(row), (1, 300))

def setUpModule():
    import unittest
    from unittest.mock import patch
    import runtime_policy
    adapters=patch.object(runtime_policy,'_enabled',runtime_policy.LOCAL | runtime_policy.EXTERNAL)
    adapters.start()
    unittest.addModuleCleanup(adapters.stop)
