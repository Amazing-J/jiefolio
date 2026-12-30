"""Synthetic collection checks only. No client, token, provider or network access."""
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import app
import collection_workflow as workflow
import connectors
import desktop_observations
import portfolio_tools
import schwab_integration as schwab
import snaptrade_readonly


class CollectionBrokerEvidence(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.at = datetime.fromisoformat('2026-12-21T08:00:00+08:00')

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return self.at.astimezone(tz)

        for module in (app, connectors, portfolio_tools, desktop_observations):
            clock = patch.object(module, 'datetime', Clock)
            clock.start()
            self.addCleanup(clock.stop)
        self.store = app.Store(Path(tmp.name)/'synthetic.db', seed=False)
        self.manager = self.store.integrations
        with self.store.db() as db:
            db.executemany("INSERT INTO fx VALUES(?,?,?,'fixture','')",
                           [(c, r, app.today()) for c, r in [('USD', 7), ('CNY', 1), ('HKD', .9)]])
            self.aid = self.store.account(db, '测试账户', 'USD')

    def read(self, month=None):
        return workflow.load(self.store,month)

    def update(self, action, **kwargs):
        return workflow.update(self.store, dict(action=action, confirmed=True, **kwargs), interactive=True)

    def confirm(self, method='automatic'):
        account = self.read()['accounts'][0]
        return self.update('account', method=method, account_id=self.aid, signature=account['signature'])

    def ready(self):
        return self.update('flows', signature=self.confirm()['flow_signature'])

    def test_snaptrade_premarket_verification_replays_both_books(self):
        at = self.at.replace(hour=18)
        day = at.date().isoformat()
        stamp = (at - timedelta(seconds=3)).isoformat()
        rows = [connectors.position('DEMO', 2, 5015, 'USD', day), connectors.cash_position(10, 'USD', day)]
        rows[0]['quote_source'] = snaptrade_readonly.PRICE_SOURCE
        live = [dict(row, id=i, account_sync_provider='snaptrade') for i, row in enumerate(rows)]
        live[-1]['quote_source'] = schwab.CASH_SOURCE
        owners = {row['key']: row['id'] for row in live}
        link = dict(provider='snaptrade', external_id='fixture', managed_link='bound', as_of=stamp)
        for gap, expected in ((40, True), (250, False)):
            payload = dict(source='snaptrade', positions=rows, complete=True, effective_freshness='delayed',
                           external_id='fixture', managed_link='bound', positions_as_of=stamp, as_of=stamp,
                           balances_as_of=at.isoformat(), same_batch=None, report_currency='USD',
                           reported_total=10040-gap, broker_valuation_total=10040, reconciliation_difference_native=gap)
            leg = dict(scope='fixture', positions_at=stamp, balances_at=at.isoformat(), started_at=at.isoformat(),
                       read_at=at.isoformat(), holdings='a'*64, difference=gap, marks=schwab.policy.marks(payload),
                       book=schwab.policy.schwab_fingerprint(payload))
            payload['daily_recheck'] = [dict(leg), dict(leg)]
            def verified():
                applied = dict(link, payload=json.dumps(payload), fingerprint=schwab._digest(payload))
                return workflow._applied_snapshot(applied, live, owners, at, lambda c: 7,
                    daily_check=dict(daily_recheck=True, read_at=at.isoformat(), reconciliation_difference_native=gap))
            self.assertEqual(bool(verified()), expected)
            with patch.dict(payload['daily_recheck'][1], read_at=(at+timedelta(hours=1)).isoformat()):
                self.assertFalse(verified())
            first = payload['daily_recheck'][0]
            for fault in (dict(holdings='b'*64), dict(positions_at=(at-timedelta(seconds=301)).isoformat()),
                          dict(positions_at=(at-timedelta(days=1)).isoformat()), dict(marks=None)):
                with patch.dict(first, fault):
                    self.assertFalse(verified())
            del payload['daily_recheck']
            self.assertFalse(verified())

    def apply(self, provider='futu', external='private-account', upload=None, cash=10, qty=2, stage=False):
        curr = 'CNY' if provider == 'ths_ledger' else 'USD'
        sym = '600000.SS' if curr == 'CNY' else 'DEMO'
        rows = [connectors.position(sym, qty, 50, curr, app.today()), connectors.cash_position(cash, curr, app.today())]
        payload = dict(external_id=external, label='private-label', as_of=app.now(), complete=True,
                       verified_book=external, uploaded_at=upload, positions=rows, activity=[],
                       total_market_value=qty*50, report_currency=curr, reported_total=qty*50+cash,
                       broker_valuation_total=qty*50+cash, warnings=['private-message'])
        ident = self.manager.stage(provider, payload)
        if not stage:
            self.manager.apply(ident, self.aid, confirmed=True, auto_apply=True)
        return ident

    def interrupted_close(self, provider="futu", *, repair=False, formal=False):
        self.at = self.at.replace(day=31,hour=18)
        self.apply(provider,upload="2026-12-31 15:00:00" if provider=="ths_ledger" else None)
        old = self.ready()
        if formal:
            self.update("freeze",preview_digest=old["preview_digest"])
            first = self.store.tools.archive_list()[0]["id"]
            history = self.store.tools.monthly_report("2026-12",first)
        self.at += timedelta(minutes=1)
        with patch.object(self.store,"capture_after_update",side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                self.apply(provider,qty=3,upload="2026-12-31 15:01:00" if provider=="ths_ledger" else None)
        self.store = app.Store(self.store.path,seed=False)
        self.assertTrue(self.read()["accounts"][0]["automatic_allowed"])
        new = self.store.overview()["total"]
        self.assertNotEqual(new,self.store.snapshots()[-1]["total"])
        with self.assertRaises(workflow.PreviewStale):
            self.update("freeze",preview_digest=old["preview_digest"])
        if repair:
            self.store.capture()
        self.at += timedelta(days=1)
        self.store.capture()
        december, = self.store.tools.archive_list()
        report = self.store.tools.monthly_report("2026-12",december["id"])
        if formal:
            self.assertEqual(report,history)
        else:
            self.assertEqual(report["month_end_missing"],not repair)
            if not repair:
                self.assertFalse(report["verified"])
                self.assertIsNone(report["period_return"])
        opening = self.store.tools.monthly_report("2027-01")
        self.assertEqual(opening["incomplete"],not repair)
        self.assertEqual(opening["baseline_date"],"2026-12-31" if repair else "2027-01-01")
        self.assertEqual(opening["baseline_total"],new)

    def test_interrupted_close_retains_receipt_not_a_complete_opening(self):
        self.interrupted_close()

    def test_interrupted_phone_close_preserves_formal_history(self):
        self.interrupted_close("ths_ledger",formal=True)

    def test_same_day_capture_repairs_interrupted_close(self):
        self.interrupted_close(repair=True)

    def test_new_mark_after_recovery_requires_another_capture(self):
        self.at = self.at.replace(day=31,hour=18)
        self.apply()
        first = self.ready()
        for price in (51,52):
            self.at += timedelta(minutes=1)
            mark, = self.store.tools.refresh_marks({("yahoo","DEMO","USD"):dict(name="test")},
                lambda symbol:(price,"2026-12-30","USD","Yahoo Finance"))
            self.assertTrue(mark["quote_updated"])
            self.assertEqual(self.store.overview()["total"],(price*2+10)*7)
            if price == 51:
                self.store.capture()
        self.store = app.Store(self.store.path,seed=False)
        with self.assertRaises(workflow.PreviewStale):
            self.update("freeze",preview_digest=first["preview_digest"])
        self.at += timedelta(days=1)
        self.store.capture()
        december, = self.store.tools.archive_list()
        report = self.store.tools.monthly_report("2026-12",december["id"])
        self.assertEqual(report["end_total"],784)
        self.assertTrue(report["month_end_missing"])
        self.assertTrue(self.store.tools.monthly_report("2027-01")["incomplete"])
        with self.assertRaises(app.MissingValuation):
            self.store.capture("2026-12-31")
        self.assertEqual(self.store.snapshots()[0]["total"],784)

    def watch_at_close(self, *, paused=False):
        self.at = self.at.replace(day=31,hour=23)
        sid = self.apply()
        if paused:
            self.manager.apply(sid,self.aid,confirmed=True,auto_apply=False)
        self.store.tools.save_watch(dict(name="test",symbol="DEMO",currency="USD",provider="yahoo",
            asset_class="equity",strategy="direct",region="US",target_price=40))
        self.store.settings(dict(cashflows_verified=True))
        self.store.capture()

    def quote(self, price, day="2026-12-31"):
        mark, = self.store.tools.refresh_marks({("yahoo","DEMO","USD"):dict(name="test")},
            lambda symbol:(price,day,"USD","Yahoo Finance"))
        return mark

    def has_gap(self):
        with self.store.db() as db:
            return bool(db.execute("SELECT 1 FROM settings WHERE key='pending_month_close:2026-12-31'").fetchone())

    def check_incomplete_opening(self, total):
        self.at += timedelta(hours=1)
        self.store = app.Store(self.store.path,seed=False)
        self.store.capture()
        january = self.store.tools.monthly_report("2027-01")
        self.assertTrue(january["incomplete"])
        self.assertEqual(january["baseline_total"],total)
        self.assertIsNone(january["period_return"])
        import wealth_reports
        params = dict(mode="month",month="2027-01")
        report = wealth_reports.review(self.store,params)
        for item in (report["primary"],report["months"][0]["report"],report["comparison"]):
            self.assertFalse(item["verified"])
            self.assertIsNone(item["period_return"])
            self.assertIn("月末更新后缺少完整日快照","".join(item["rate_reasons"]))
        self.assertEqual(report["primary"]["start_total"],total)
        self.assertTrue(report["primary"]["incomplete_start"])
        ident = wealth_reports.archive(self.store,params)
        with self.store.db() as db:
            row = db.execute("SELECT payload FROM review_archives WHERE id=?",(ident,)).fetchone()
        self.assertEqual(json.loads(row[0])["primary"],report["primary"])



    def test_failed_receipt_switching_the_winner_invalidates_the_close(self):
        self.watch_at_close()
        self.quote(51,"2026-12-30")
        self.store.capture()
        self.assertEqual(self.store.snapshots()[-1]["total"],770)
        with self.store.db() as db:
            self.manager._save_account_update(db,"futu",self.aid,"failed","synthetic")
        self.assertFalse(self.read()["accounts"][0]["automatic_allowed"])
        self.assertEqual(self.store.overview()["total"],784)
        self.assertTrue(self.has_gap())
        self.check_incomplete_opening(784)

    def test_repeated_or_failed_quote_without_price_change_preserves_the_close(self):
        self.watch_at_close()
        self.quote(51)
        self.store.capture()
        self.at += timedelta(minutes=1)
        self.assertTrue(self.quote(51)["ok"])
        self.assertFalse(self.has_gap())
        self.assertFalse(self.quote(-1)["ok"])
        with self.store.db() as db:
            self.manager._save_account_update(db,"futu",self.aid,"failed","synthetic")
        self.assertEqual(self.store.overview()["total"],784)
        self.assertFalse(self.has_gap())

    def test_review_cannot_verify_a_missing_close_after_a_new_quote(self):
        self.watch_at_close()
        self.quote(51)
        self.check_incomplete_opening(784)


    def test_same_effective_price_after_new_broker_read_keeps_captured_close(self):
        self.watch_at_close()
        self.quote(51)
        self.store.capture()
        self.at += timedelta(minutes=1)
        with patch.object(self.store,"capture_after_update",side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                self.apply()
        self.assertEqual(self.store.overview()["total"],784)
        self.assertFalse(self.has_gap())


    def test_shared_failure_and_recovery_change_both_prices_under_the_same_lock(self):
        self.watch_at_close(paused=True)
        with self.store.db() as db:
            account = self.store.account(db,"second","USD")
        self.at += timedelta(minutes=1)
        row = connectors.position("DEMO",2,51,"USD",app.today())
        item = dict(external_id="peer",label="test",as_of=app.now(),complete=True,
                    positions=[row,connectors.cash_position(10,"USD",app.today())],
                    reported_total=112,report_currency="USD")
        sid = self.manager.stage("futu",item)
        self.manager.apply(sid,account,confirmed=True,auto_apply=True)
        def record(error):
            with self.store.db() as db:
                self.manager._save_account_update(db,"futu",account,"failed" if error else "unchanged",
                                                  error,as_of=item["as_of"])
        self.assertEqual(self.store.overview()["total"],1568)
        with self.store.db() as db:
            db.execute("""CREATE TRIGGER stop_mark AFTER INSERT ON settings WHEN new.key LIKE 'pending_month_close:%'
                BEGIN SELECT RAISE(ABORT,'synthetic interruption'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            record("fixture")
        self.assertEqual(self.store.overview()["total"],1568)
        with self.store.db() as db:
            db.execute("DROP TRIGGER stop_mark")
        record("fixture")
        self.assertTrue(self.has_gap())
        self.assertEqual(self.store.overview()["total"],1540)
        self.store.capture()
        record("fixture")
        self.assertFalse(self.has_gap())
        record("")
        self.assertTrue(self.has_gap())
        self.assertEqual(self.store.overview()["total"],1568)

    def test_fx_observation_without_a_rate_change_is_not_a_new_valuation(self):
        self.watch_at_close()
        class Stop(BaseException):
            pass
        for rate,expected in ((7,False),(7.1,True)):
            with patch.object(app,"fetch_fx_rates",return_value=(app.today(),{"USD":rate},"new source")), \
                    patch.object(self.manager,"public_quote_rows",side_effect=Stop):
                with self.assertRaises(Stop):
                    app.sync_quotes(self.store)
            self.assertEqual(self.has_gap(),expected)
        self.check_incomplete_opening(781)

    def test_product_reuse_does_not_count_an_independent_market_refresh(self):
        self.watch_at_close()
        self.quote(51)
        self.store.capture()
        self.at += timedelta(minutes=10)
        mark, = self.store.tools.refresh_marks({("yahoo","DEMO","USD"):dict(name="test")},
            lambda symbol:self.manager.broker_stock_quote(symbol,"USD",current_only=True))
        self.assertTrue(mark["ok"])
        self.assertFalse(mark.get("quote_updated"))
        self.assertEqual(self.store.overview()["total"],784)
        self.assertFalse(self.has_gap())

    def test_unrelated_mark_and_preview_leave_the_close_intact(self):
        self.at = self.at.replace(day=31,hour=18)
        self.apply()
        self.at += timedelta(minutes=1)
        self.apply(qty=3,stage=True)
        mark, = self.store.tools.refresh_marks({("yahoo","OTHER","USD"):dict(name="watch")},
            lambda symbol:(51,"2026-12-30","USD","Yahoo Finance"))
        self.assertTrue(mark["quote_updated"])
        self.at += timedelta(days=1)
        self.store.capture()
        self.assertFalse(self.store.tools.monthly_report("2027-01")["incomplete"])

    def test_failed_capture_does_not_clear_a_pending_close(self):
        self.at = self.at.replace(day=31,hour=18)
        self.apply()
        self.at += timedelta(minutes=1)
        with self.store.db() as db:
            db.execute("""CREATE TRIGGER fail_snapshot BEFORE INSERT ON snapshots
                BEGIN SELECT RAISE(ABORT,'synthetic interruption'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError,"synthetic interruption"):
            self.apply(qty=3)
        self.store = app.Store(self.store.path,seed=False)
        with self.store.db() as db:
            db.execute("DROP TRIGGER fail_snapshot")
        self.at += timedelta(days=1)
        self.store.capture()
        self.assertTrue(self.store.tools.monthly_report("2027-01")["incomplete"])

    def freeze_native(self, provider):
        self.apply(provider,upload='2026-12-18 15:30:00' if provider=='ths_ledger' else None)
        ready = self.ready()
        self.update('freeze',preview_digest=ready['preview_digest'])
        self.at += timedelta(days=15)
        with self.store.db() as db:
            db.execute('UPDATE positions SET quantity=quantity+1')
            db.execute('DELETE FROM account_links')
            original = db.execute('SELECT payload FROM collection_drafts').fetchone()[0]
        history = self.read('2026-12')
        self.assertTrue(history['flow_checked'] and history['ready'])
        self.assertEqual(history['flow_signature'],ready['flow_signature'])
        with self.store.db() as db:
            self.assertEqual(original,db.execute('SELECT payload FROM collection_drafts').fetchone()[0])
            draft = json.loads(original)
            saved = draft['saves'][-1]
            saved['flows']['signature'] = workflow.digest(saved['state']['ledger'])
            db.execute('UPDATE collection_drafts SET payload=?',(json.dumps(draft),))
        self.assertFalse(self.read('2026-12')['flow_checked'])
        with self.store.db() as db:
            del saved['native_flows']
            db.execute('UPDATE collection_drafts SET payload=?',(json.dumps(draft),))
        self.assertTrue(self.read('2026-12')['flow_checked'])

    def test_frozen_flow_signature_replays_only_saved_futu_quantities(self):
        self.freeze_native('futu')

    def test_frozen_flow_signature_replays_only_saved_phone_quantities(self):
        self.freeze_native('ths_ledger')

    def test_recent_verified_precheck_is_revocable_and_expires(self):
        # Friday to Monday keeps the market quote current for the full 72 hours.
        self.at = self.at.replace(day=25)
        self.apply()
        self.assertTrue(self.read()['accounts'][0]['prechecked'])
        self.at += timedelta(days=3)
        self.assertTrue(self.read()['accounts'][0]['confirmed'])
        self.at += timedelta(seconds=1)
        self.assertFalse(self.read()['accounts'][0]['confirmed'])
        self.apply()
        self.assertTrue(self.read()['accounts'][0]['confirmed'])
        workflow.update(self.store, dict(action='account', account_id=self.aid, confirmed=False))
        self.assertFalse(self.read()['accounts'][0]['confirmed'])

    def test_broker_cash_rollover_keeps_structure_but_requires_new_final_preview(self):
        self.apply()
        first = self.ready()
        self.assertTrue(first['ready'])
        saved = self.update('freeze', preview_digest=first['preview_digest'])
        original = saved['saves'][0]
        self.at += timedelta(days=1)
        self.apply()
        later = self.read()
        self.assertTrue(later['ready'])
        self.assertEqual(later['accounts'][0]['confirmed_at'], first['accounts'][0]['confirmed_at'])
        self.assertEqual(later['saves'], [original])
        self.assertNotEqual(first['preview_digest'], later['preview_digest'])
        self.assertEqual(later['preview_digest'], workflow.monthly_preview(self.store, '2026-12')['preview_digest'])
        with self.assertRaises(workflow.PreviewStale):
            self.update('freeze', preview_digest=first['preview_digest'])
        self.assertEqual(len(self.store.tools.archive_list()), 1)
        self.assertEqual(len(self.update('freeze', preview_digest=later['preview_digest'])['saves']), 2)
        self.at += timedelta(days=12)
        self.assertFalse(self.read()['accounts'][0]['confirmed'])
        self.assertTrue(self.read('2026-12')['accounts'][0]['confirmed'])

    def test_broker_balance_quantity_currency_ownership_and_removal_are_material(self):
        self.apply()
        self.ready()
        self.at += timedelta(days=1)
        self.apply(cash=11)
        changed = self.read()
        self.assertEqual(changed['completed'], 0)
        self.assertFalse(changed['flow_checked'])
        self.ready()
        self.apply(cash=11, qty=3)
        self.assertFalse(self.read()['accounts'][0]['confirmed'])
        self.ready()
        for change in ("currency='HKD'", "active=0", "quote_date='2026-12-21'"):
            with self.subTest(change=change), self.store.db() as db:
                db.execute("UPDATE positions SET "+change+" WHERE asset_class='cash'")
            self.assertFalse(self.read()['accounts'][0]['confirmed'])
            with self.store.db() as db:
                db.execute("UPDATE positions SET currency='USD',active=1,quote_date=? WHERE asset_class='cash'", (app.today(),))
        self.assertTrue(self.read()['ready'])
        with self.store.db() as db:
            self.store.put_setting(db, 'employer_grant_accounts', [self.aid])
        self.assertFalse(self.read()['accounts'][0]['confirmed'])
        self.ready()
        self.manager.unlink('futu', 'private-account')
        self.assertFalse(self.read()['accounts'][0]['confirmed'])
        self.apply(external='other-owner', cash=11, qty=3)
        self.assertFalse(self.read()['accounts'][0]['confirmed'])

    def test_manual_and_unmanaged_cash_keep_real_valuation_dates(self):
        self.store.save_position(dict(account_id=self.aid, name='自管现金', price=2, currency='USD', asset_class='cash'))
        for source in ('manual','ths_ledger'):
            with self.subTest(source=source):
                if source=='ths_ledger':
                    self.apply(source, upload='2026-12-21 07:30:00')
                with self.assertRaises(ValueError):
                    self.confirm()
                self.confirm('updated')
                self.at += timedelta(days=1)
                with self.store.db() as db:
                    db.execute("UPDATE positions SET quote_date=? WHERE name='自管现金'", (app.today(),))
                self.assertFalse(self.read()['accounts'][0]['confirmed'])

    def test_old_signature_not_migrated_by_reads_and_archive_keeps_its_original_checks(self):
        self.apply()
        a = self.read()['accounts'][0]
        fields = ('id','quantity','currency','cost_basis','asset_class','name','provider','quote_status','sync_error')
        rows = [{k:p.get(k) for k in fields} | (dict(price=p['price'], date=p['quote_date'])
                if p['provider']=='manual' else {}) for p in sorted(a['positions'], key=lambda p:p['id'])]
        old = workflow.digest(dict(currency=a['currency'], positions=rows, removed=[]))
        self.update('freeze', preview_digest=self.ready()['preview_digest'])
        with self.store.db() as db:
            draft = json.loads(db.execute("SELECT payload FROM collection_drafts").fetchone()[0])
            draft['accounts'][self.aid]['signature'] = old
            draft['saves'][0]['accounts'][self.aid]['signature'] = old
            raw = json.dumps(draft)
            db.execute("UPDATE collection_drafts SET payload=?", (raw,))
        self.assertNotEqual(old, a['signature'])
        self.assertFalse(self.read()['ready'])
        with self.assertRaises(ValueError):
            self.update('account', method='automatic', account_id=self.aid, signature=old)
        self.at += timedelta(days=12)
        history = self.read('2026-12')['accounts'][0]
        self.assertTrue(history['confirmed'])
        self.assertEqual(history['signature'], old)
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT payload FROM collection_drafts").fetchone()[0], raw)

    def test_broker_mutations_blocked_but_metadata_preserves_applied_evidence(self):
        self.apply()
        a=self.read()['accounts'][0]
        cash=next(p for p in a['positions'] if p['asset_class']=='cash')
        pid=cash['id']
        before=self.store.overview()
        for patch in (dict(price=1000),dict(quantity=12),dict(active=0),dict(account_id='foreign')):
            with self.assertRaisesRegex(ValueError,'券商同步'):
                self.store.save_position(patch,pid)
        with self.assertRaisesRegex(ValueError,'券商同步'):
            self.store.remove_position(pid)
        self.store.save_position(dict(note='合成备注',maturity_date=app.today()),pid)
        after=self.store.overview()
        self.assertEqual(next(p for p in after['positions'] if p['id']==pid)['note'],'合成备注')
        for key in ('total','ledger','performance'):
            self.assertEqual(after[key],before[key])
        self.assertTrue(self.read()['accounts'][0]['prechecked'])

    def test_phone_precheck_age_and_unowned_mixed_account_quick_amount(self):
        self.apply('ths_ledger',upload='2026-12-18 07:59:59')
        a=self.read()['accounts'][0]
        self.assertTrue(a['automatic_allowed'])
        self.assertEqual(a['precheck_reason'],'upload_stale')
        self.assertEqual(a['precheck_ages_seconds']['uploaded_at'],259201)
        self.assertEqual(a['last_verified_at'],app.now())
        self.at+=timedelta(minutes=1)
        self.apply('ths_ledger',upload='2026-12-21 08:00:00')
        pid=self.store.save_position(dict(account_id=self.aid,name='自管现金',price=2,currency='USD',asset_class='cash'))
        a=self.read()['accounts'][0]
        self.assertEqual(a['precheck_reason'],'mixed_manual')
        self.assertEqual([p['id'] for p in a['positions'] if p['quick_editable']],[pid])
        managed=next(p['id'] for p in a['positions'] if p.get('account_sync_provider'))
        for ident,sig in [(managed,a['signature']),(pid,'stale')]:
            with self.assertRaises(ValueError):
                self.update('quick_amounts',amounts={ident:3},signatures={self.aid:sig})
        result=self.update('quick_amounts',amounts={pid:3},signatures={self.aid:a['signature']})
        updated=result['accounts'][0]
        self.assertFalse(updated['confirmed'])
        self.assertEqual(updated['broker_status']['outcome'],'verified')
        self.assertEqual(next(p['price'] for p in updated['positions'] if p['id']==pid),3)
        with self.assertRaises(ValueError):self.confirm()
        self.assertTrue(self.confirm('updated')['accounts'][0]['confirmed'])

    def test_ths_read_and_upload_only_from_matching_applied_snapshot(self):
        actual = self.apply('ths_ledger', upload='2026-12-18 15:30:00')
        first = self.ready()
        self.at += timedelta(hours=1)
        preview = self.apply('ths_ledger', upload='2026-12-21 08:30:00', stage=True)
        other = self.apply('ths_ledger', external='private-other', upload='2026-12-21 08:40:00', stage=True)
        data = self.read()
        status = data['accounts'][0]['broker_status']
        self.assertEqual(status['outcome'], 'verified')
        self.assertEqual(status['uploaded_at'], '2026-12-18T15:30:00+08:00')
        self.assertEqual(status['read_at'], '2026-12-21T08:00:00+08:00')
        self.assertEqual(first['preview_digest'], data['preview_digest'])
        for token in ('private-', actual, preview, other):
            self.assertNotIn(token, json.dumps(data))
        self.manager.apply(preview, self.aid, confirmed=True, auto_apply=True)
        newest = self.read()
        self.assertTrue(newest['ready'])
        self.assertNotEqual(first['preview_digest'], newest['preview_digest'])
        self.at += timedelta(days=1)
        self.apply('ths_ledger', upload='2026-12-22 08:30:00')
        self.assertTrue(self.read()['ready'])
        with self.store.db() as db:
            db.execute('UPDATE account_links SET last_snapshot=?', (other,))
        account = self.read()['accounts'][0]
        self.assertFalse(account['confirmed'])
        self.assertNotIn('uploaded_at', account['broker_status'])
        with self.assertRaises(ValueError):
            self.confirm()
        self.confirm('unchanged')

    def test_ths_no_or_bad_upload_never_verified(self):
        applied = self.apply('ths_ledger', upload='2026-12-20 15:30:00')
        for value in (None, 'private-message', '2026-12-22 15:30:00'):
            with self.subTest(upload=value):
                self.at += timedelta(seconds=1)
                with self.assertRaises(connectors.ConnectorError):
                    self.apply('ths_ledger', upload=value)
                # Historical snapshots could already have a missing or invalid phone clock.
                with self.store.db() as db:
                    payload = json.loads(db.execute('SELECT payload FROM external_snapshots WHERE id=?',(applied,)).fetchone()[0])
                    payload['uploaded_at'] = value
                    db.execute('UPDATE external_snapshots SET payload=? WHERE id=?',(json.dumps(payload),applied))
                status = self.read()['accounts'][0]['broker_status']
                self.assertNotIn('uploaded_at', status)
                self.assertEqual(status['outcome'], 'unverified')
                with self.assertRaises(ValueError):
                    self.confirm()
                self.confirm('updated')

    def test_empty_missing_account_requires_explicit_manual_check(self):
        self.manager.save('futu', {})
        with self.store.db() as db:
            db.execute("INSERT INTO account_links VALUES('futu','private-account',?,1,NULL)", (self.aid,))
        with self.assertRaises(ValueError):
            self.confirm()
        self.confirm('unchanged')
        with patch.object(self.manager, 'fetch_futu', return_value=[]):
            self.manager.automatic()
        a = self.read()['accounts'][0]
        self.assertFalse(a['confirmed'])
        self.assertEqual(a['broker_status']['outcome'], 'missing')
        self.assertFalse(a['positions'])
        self.assertIsNone(a['value'])
        with self.assertRaises(ValueError):
            self.confirm()
        self.confirm('updated')

    def test_frozen_missing_balance_survives_current_recovery_rename_unlink_and_closure(self):
        with self.store.db() as db:
            db.execute("INSERT INTO account_links VALUES('futu','private-account',?,1,NULL)", (self.aid,))
            self.manager._save_account_update(db, 'futu', self.aid, 'missing', '未回')
        first = self.read()['accounts'][0]
        self.assertEqual(first['previous_value_status'], 'first')
        self.assertIsNone(first['value'])
        ready = self.update('flows', signature=self.confirm('unchanged')['flow_signature'])
        saved = self.update('freeze', preview_digest=ready['preview_digest'])
        self.at += timedelta(days=12)

        def check(state, amount):
            row = next(a for a in state['accounts'] if a['id'] == self.aid)
            self.assertEqual(row['value'], amount)
            self.assertIsNone(row['previous_value'])
            self.assertEqual(row['previous_value_status'], 'unverified')
            return row

        check(self.update('start'), None)
        self.apply()
        check(self.read(), 770)
        self.manager.unlink('futu', 'private-account')
        with self.store.db() as db:
            db.execute("UPDATE accounts SET name='新名称' WHERE id=?", (self.aid,))
            other = self.store.account(db, '测试账户', 'USD')
        current = self.read()
        row = check(current, 770)
        new = next(a for a in current['accounts'] if a['id'] == other)
        self.assertEqual(new['previous_value_status'], 'absent')
        self.assertIsNone(new['previous_value'])
        self.store.remove_position(next(p['id'] for p in row['positions'] if not p['symbol']))
        row = check(self.read(), 700)
        closed = self.update('close_position', account_id=self.aid, signature=row['signature'],
                             position_id=row['positions'][0]['id'])
        check(closed, 0)
        history = self.read('2026-12')['accounts'][0]
        self.assertIsNone(history['value'])
        self.assertTrue(history['confirmed'])
        self.assertEqual(history['signature'], saved['accounts'][0]['signature'])

    def test_previous_balances_use_only_the_selected_template_without_changing_checks(self):
        self.apply()
        ready = self.ready()
        baseline = dict(date='2026-11-30', month='2026-11', accounts=[dict(id=self.aid)],
                        positions=[], total=0)
        # A legacy account list can contain a manual empty account without broker metadata.
        cases = [
            (baseline, 0, 'known'),
            (dict(baseline, broker_status={'other':dict(outcome='missing')}), 0, 'known'),
            (dict(baseline, broker_status={self.aid:dict(outcome='verified')}), 0, 'known'),
            (dict(baseline, accounts=[]), None, 'absent'),
        ]
        for outcome in ('missing','failed','requested','unverified'):
            cases.append((dict(baseline, broker_status={self.aid:dict(outcome=outcome)}), None, 'unverified'))
        summary = dict(id='xlsx-summary', account_id=self.aid, legacy_summary=True, base_value=90)
        old = dict(baseline, broker_status={self.aid:dict(outcome='failed')}, positions=[summary])
        cases.append((old, 90, 'known'))
        for extra in ({}, {'base_value':None}):
            partial = dict(id='xlsx-extra', account_id=self.aid, legacy_summary=True, **extra)
            cases.append((dict(old, positions=[summary,partial]), None, 'incomplete'))
        for template, expected, status in cases:
            with self.subTest(template=template):
                # Reuse an explicit template to exercise an existing in-progress draft.
                with self.store.db() as db:
                    payload = json.loads(db.execute("SELECT payload FROM collection_drafts").fetchone()[0])
                    payload['template'] = template
                    db.execute("UPDATE collection_drafts SET payload=?", (json.dumps(payload),))
                state = self.read()
                a = state['accounts'][0]
                self.assertEqual((a['previous_value'], a['previous_value_status']), (expected, status))
                self.assertEqual(a['signature'], ready['accounts'][0]['signature'])
                self.assertEqual(state['preview_digest'], ready['preview_digest'])
                self.assertTrue(state['ready'])

    def test_legacy_summary_with_missing_amount_is_not_a_zero_or_partial_balance(self):
        row = dict(id='xlsx-1', account_id=self.aid, name='汇总', currency='USD', quantity=1,
                   asset_class='cash', price=2, base_value=14)
        other = dict(row, id='xlsx-2')
        del other['base_value']
        report = dict(snapshot_date='2026-11-30', end_details=dict(positions=[row, other]))
        with self.store.db() as db:
            db.execute("INSERT INTO monthly_archives VALUES(?,?,?,?,?,?,?,?)",
                       ('old', '2026-11', 1, report['snapshot_date'], json.dumps(report), '汇总', app.today(), 'old'))
        self.assertIsNone(self.read('2026-11')['accounts'][0]['value'])
        account = self.read()['accounts'][0]
        self.assertTrue(account['summary_only'])
        self.assertIsNone(account['previous_value'])
        self.assertEqual(account['previous_value_status'], 'incomplete')

    def test_live_error_and_stale_success_do_not_expose_raw_messages_or_confirm(self):
        self.apply()
        self.ready()
        with self.store.db() as db:
            self.manager._save_account_update(db,'futu',self.aid,'failed','private-error')
        self.store.sync_state['results'] = [dict(provider='futu', error='private-error')]
        current = self.read()
        self.assertNotIn('private-', json.dumps(current))
        self.assertEqual(self.store.sync_state['results'][0]['error'], 'private-error')
        self.assertFalse(current['ready'])
        with self.store.db() as db:
            self.manager._save_account_update(db,'futu',self.aid,'updated',as_of='2026-12-20T08:00:00+08:00')
        self.assertEqual(self.read()['accounts'][0]['broker_status']['outcome'], 'unverified')
        with self.assertRaises(ValueError):
            self.confirm()

    def test_broker_errors_stay_private_across_archives_templates_and_closure(self):
        self.apply('ths_ledger', upload='2026-12-20 15:00:00')
        error = '未找到指定同花顺账本，可选模拟账户(fund_key:private-book)'
        safe = '账户同步异常，请核对关联账户'

        def fail(message):
            with self.store.db() as db:
                self.manager._save_account_update(db, 'ths_ledger', self.aid, 'failed', message)

        def draft(month):
            with self.store.db() as db:
                return db.execute('SELECT payload FROM collection_drafts WHERE month=?', (month,)).fetchone()[0]

        def public(result):
            self.assertNotIn('private-book', json.dumps(result))
            return result

        fail(error)
        first = public(self.read())
        account = first['accounts'][0]
        self.assertFalse(account['automatic_allowed'])
        self.assertEqual(account['positions'][0]['sync_error'], safe)
        fail(error + '-changed')
        changed = public(self.read())
        self.assertNotEqual(changed['accounts'][0]['signature'], account['signature'])
        self.assertNotEqual(changed['preview_digest'], first['preview_digest'])
        with self.assertRaises(ValueError):
            self.update('account', account_id=self.aid, method='updated', signature=account['signature'])
        fail(error)
        checked = self.update('account', account_id=self.aid, method='updated', signature=account['signature'])
        ready = self.update('flows', signature=checked['flow_signature'])
        report = public(workflow.monthly_preview(self.store, '2026-12'))
        self.assertEqual(report['preview_digest'], ready['preview_digest'])
        self.assertEqual(report['end_details']['positions'][0]['sync_error'], safe)
        frozen = public(self.update('freeze', preview_digest=ready['preview_digest']))
        ident = frozen['saves'][0]['id']
        original = draft('2026-12')
        self.assertEqual(json.loads(original)['saves'][0]['state']['positions'][0]['sync_error'], error)
        raw_report = self.store.tools.monthly_report('2026-12', ident)
        self.assertEqual(raw_report['end_details']['positions'][0]['sync_error'], error)
        self.assertEqual(self.update('freeze', preview_digest=ready['preview_digest'])['saves'], frozen['saves'])

        self.at += timedelta(days=12)
        history = public(self.read('2026-12'))['accounts'][0]
        self.assertTrue(history['confirmed'])
        self.assertEqual(history['signature'], account['signature'])
        self.assertEqual(history['positions'][0]['sync_error'], safe)
        public(workflow.monthly_preview(self.store, '2026-12', ident))
        public(workflow.monthly_preview(self.store, '2026-12'))
        self.manager.unlink('ths_ledger', 'private-account')
        before = self.read()
        started = self.update('start')
        reread = self.read()
        for state in (before, started, reread):
            self.assertEqual(public(state)['baseline']['positions'][0]['sync_error'], safe)
            for p in state['accounts'][0]['positions']:
                self.assertEqual(p['previous']['sync_error'], safe)
        self.assertEqual(json.loads(draft('2027-01'))['template']['positions'][0]['sync_error'], error)
        positions = reread['accounts'][0]['positions']
        self.store.remove_position(next(p['id'] for p in positions if not p['symbol']))
        current = public(self.read())['accounts'][0]
        closed = public(self.update('close_position', account_id=self.aid, signature=current['signature'],
                                    position_id=current['positions'][0]['id']))
        removed = closed['accounts'][0]['removed']
        self.assertEqual(len(removed), 2)
        self.assertTrue(all(p['sync_error'] == safe for p in removed))
        self.assertEqual(next(p for p in removed if p.get('closed_at'))['previous']['sync_error'], safe)
        self.assertEqual(draft('2026-12'), original)
        self.assertEqual(self.store.tools.monthly_report('2026-12', ident), raw_report)

    def test_legacy_monthly_archive_without_collection_draft_uses_same_redaction(self):
        self.apply()
        with self.store.db() as db:
            self.manager._save_account_update(db, 'futu', self.aid, 'failed', 'private-error')
        ident = self.store.tools.archive('2026-12')
        original = self.store.tools.monthly_report('2026-12', ident)
        self.assertIn('private-error', json.dumps(original))
        self.at += timedelta(days=12)
        history = self.read('2026-12')
        current = self.read()
        self.assertNotIn('private-error', json.dumps([history, current]))
        self.assertFalse(history['accounts'][0]['confirmed'])
        self.assertEqual(current['baseline']['positions'][0]['sync_error'], '账户同步异常，请核对关联账户')
        self.assertEqual(self.store.tools.monthly_report('2026-12', ident), original)

    def test_missing_fx_and_unmanaged_diagnostics_survive_broker_redaction(self):
        self.apply()
        with self.store.db() as db:
            self.manager._save_account_update(db, 'futu', self.aid, 'failed', 'private-error')
            db.execute("DELETE FROM fx WHERE currency='USD'")
        state = self.read()
        self.assertNotIn('private-error', json.dumps(state))
        self.assertIsNone(state['preview_digest'])
        for p in state['accounts'][0]['positions']:
            self.assertTrue(p['missing_fx'])
            self.assertIn('USD 估值汇率', p['sync_error'])
        self.manager.unlink('futu', 'private-account')
        with self.store.db() as db:
            db.execute("INSERT INTO fx VALUES('USD',7,?,'fixture','')", (app.today(),))
            db.execute("UPDATE positions SET sync_error='模拟行情失败'")
        self.assertTrue(all(p['sync_error'] == '模拟行情失败' for p in self.read()['accounts'][0]['positions']))
