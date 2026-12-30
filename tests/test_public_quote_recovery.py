from tests import support
"""Synthetic stock quotes, verified public originals and temporary tenant ledgers."""
from datetime import date, datetime, time, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

import app
import dividend_public_cache as public
from multiuser_auth import MultiUserAuth, TenantRegistry


def day(age):
    return (date.fromisoformat(app.today()) - timedelta(days=age)).isoformat()


def chart(symbol='SYNQ', age=2, price=117):
    currency, name = ('HKD', 'Asia/Hong_Kong') if symbol.endswith('.HK') else ('USD', 'America/New_York')
    local = datetime.combine(date.fromisoformat(day(age)), time(16), ZoneInfo(name))
    stamp = int(local.timestamp())
    meta = dict(symbol=symbol, currency=currency, instrumentType='EQUITY', exchangeTimezoneName=name,
                regularMarketTime=stamp, regularMarketPrice=price, gmtoffset=int(local.utcoffset().total_seconds()))
    return dict(chart=dict(result=[dict(meta=meta, timestamp=[stamp],
        indicators=dict(adjclose=[dict(adjclose=[3])], quote=[dict(close=[4])]))]))


def denied(url):
    raise HTTPError(url, 403, 'Forbidden', {}, None)


class PublicQuoteTests(unittest.TestCase):
    def setUp(self):
        # Ages 2 through 5 must be exchange weekdays, regardless of the host clock.
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 12, 26, 9, 5, tzinfo=app.TZ).astimezone(tz)
        for module in ('app', 'connectors', 'portfolio_tools', 'stock_research_data', 'dividend_public_cache'):
            self.stub(module+'.datetime', Clock)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = support.ScheduledStore(self.root/'owner.db', seed=False)
        self.manager = self.store.integrations
        self.manager.save('futu', {})
        with self.store.db() as db:
            db.executemany("INSERT INTO fx VALUES(?,?,?,'合成','')",
                           [(c, r, day(0)) for c, r in [('CNY', 1), ('USD', 7), ('HKD', .9)]])
        self.fetch = self.stub('app.fetch_json', side_effect=denied)
        self.stub('app.YAHOO_DIRECT_ENABLED', True)
        self.stub('app.fetch_fx_rates', return_value=(day(0), {'USD':7, 'HKD':.9}, '合成'))
        self.stub('app.market_radar.refresh', return_value=[])
        self.stub('connectors.Integrations.automatic', return_value={'status':'ok', 'results':[]})
        self.profiles = self.stub('portfolio_tools.PortfolioTools.refresh_market', return_value=[])
        self.stub('dividend_public_cache.DEFAULT_ROOT', self.root/'public')
        self.stub('dividend_public_cache._enqueue', side_effect=AssertionError('no new public requests'))
        self.connect = self.stub('connectors.socket.create_connection', side_effect=AssertionError('no OpenD'))

    def stub(self, *args, **kwargs):
        p = patch(*args, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def add(self, symbol='SYNQ', *, account='public', age=8, price=31, store=None):
        return (store or self.store).save_position(dict(account=account, name='模拟证券', symbol=symbol,
            currency='HKD' if symbol.endswith('.HK') else 'USD', provider='yahoo', quantity=7, price=price,
            asset_class='equity', cost_basis=42, quote_date=day(age),
            _resolved_quote_source='富途 OpenAPI · 权限内最新行情'))

    def row(self, pid, store=None):
        with (store or self.store).db() as db:
            return dict(db.execute('SELECT * FROM positions WHERE id=?', (pid,)).fetchone())

    def save(self, symbol='SYNQ', *, payload=None, fetched=None):
        url = (f'https://query2.finance.yahoo.com/v8/finance/chart/{symbol}'
               '?interval=1d&events=div,splits&period1=1600000000&period2=1800000000')
        return public.write_payload(url, payload or chart(symbol), fetched_at=fetched)

    def assert_preserved(self, before, message=None, store=None):
        after = self.row(before['id'], store)
        self.assertTrue(after['sync_error'])
        if message:
            self.assertIn(message, after['sync_error'])
        self.assertEqual(dict(after, sync_error=before['sync_error']), before)

    def test_403_never_implies_open_d_or_permission_to_copy_a_broker_position(self):
        managed = self.add(account='managed', age=1, price=888)
        with self.store.db() as db:
            db.execute("INSERT INTO account_links SELECT 'futu','demo',account_id,1,NULL FROM positions WHERE id=?", (managed,))
        rows = [self.row(pid) for pid in (self.add(), self.add(account='another'), self.add('87654.HK'))]
        broker = self.row(managed)
        def profile_pass(fetch, stock_quote, *args, **kwargs):
            try:
                stock_quote('SYNQ')
            except ValueError as exc:
                return [dict(ok=False, error=str(exc))]
            return []
        self.profiles.side_effect = profile_pass
        app.sync_quotes(self.store)
        self.assertEqual(self.fetch.call_count, 4)
        self.connect.assert_not_called()
        self.assertFalse(public.DEFAULT_ROOT.exists())
        for before in rows:
            self.assert_preserved(before, '403')
        self.assertEqual(self.row(managed), broker)
        self.assertEqual(self.store.overview()['health']['errors'], 3)
        self.assertIn('403', self.store.sync_state['results'][-1]['error'])

    def test_selected_broker_denial_is_never_translated_to_a_public_quote(self):
        before = self.row(self.add())
        self.manager.sources({'stock_source':'futu'})
        self.save()
        with patch.object(self.manager, 'futu_context') as context:
            snapshot = context.return_value.get_market_snapshot
            snapshot.return_value = (1, 'synthetic denied')
            app.sync_quotes(self.store)
        self.assertEqual(snapshot.call_count, 2)  # one batch and one per-symbol read
        self.assert_preserved(before, '权限')
        self.fetch.assert_not_called()
        self.assertFalse(self.manager.cache)

    def test_narrow_feed_public_route_recovers_only_newer_dated_raw_observations(self):
        with self.store.db() as db:
            self.store.put_setting(db, 'stock_source', 'hithink')
        recovered = [self.add(), self.add('87654.HK')]
        protected = [self.row(self.add(account=str(age), age=age)) for age in (1, 2)]
        ledger = self.store.overview()['ledger']
        files = [self.save(), self.save('87654.HK')]
        originals = [f.read_bytes() for f in files]
        results = app.sync_quotes(self.store)
        self.assertEqual(self.fetch.call_count, 4)
        self.assertEqual([f.read_bytes() for f in files], originals)
        self.assertEqual(self.store.overview()['ledger'], ledger)
        self.assertEqual(sum(r.get('outcome') == 'cached' and '403' in r['warning'] for r in results), 2)
        for pid in recovered:
            row = self.row(pid)
            self.assertEqual((row['price'], row['quote_date'], row['sync_error']), (117, day(2), ''))
            self.assertEqual((row['cost_basis'], row['quantity']), (42, 7))
            self.assertIn('公开缓存', row['quote_source'])
            self.assertIn('采集于', row['quote_source'])
        for before in protected:
            self.assert_preserved(before, '403')
        self.connect.assert_not_called()

    def test_direct_response_requires_unique_symbol_currency_price_and_time(self):
        before = self.row(self.add())
        self.save()
        for changes in (dict(symbol='OTHER'), dict(currency='HKD'), dict(regularMarketPrice=True),
                        dict(regularMarketPrice=float('nan')), dict(regularMarketTime=4102444800),
                        dict(regularMarketTime=True), dict(symbol=None), dict(regularMarketPrice=-1)):
            with self.subTest(changes=changes):
                payload = chart()
                payload['chart']['result'][0]['meta'].update(changes)
                self.fetch.side_effect = lambda url: payload
                app.sync_quotes(self.store)
                self.assert_preserved(before)
        multiple = chart()
        multiple['chart']['result'] *= 2
        self.fetch.side_effect = lambda url: multiple
        app.sync_quotes(self.store)
        self.assert_preserved(before, '唯一')

    def test_missing_instrument_and_nonmatching_holding_do_not_inherit_cache(self):
        before = self.row(self.add())
        self.save()
        self.fetch.side_effect = HTTPError('synthetic', 404, 'Not Found', {}, None)
        app.sync_quotes(self.store)
        self.assert_preserved(before, '404')
        self.fetch.side_effect = denied
        with self.store.db() as db:
            db.execute("UPDATE positions SET symbol='OTHER' WHERE id=?", (before['id'],))
        changed = self.row(before['id'])
        app.sync_quotes(self.store)
        self.assert_preserved(changed, '代码一致')

    def test_expired_corrupt_inconsistent_and_adjusted_only_cache_are_rejected(self):
        before = self.row(self.add())
        self.save(fetched=public._now()-timedelta(hours=49))
        app.sync_quotes(self.store)
        self.assert_preserved(before, '403')
        path = self.save()
        envelope = json.loads(path.read_text())
        envelope['payload']['chart']['result'][0]['meta']['regularMarketPrice'] = 888
        path.write_text(json.dumps(envelope))
        app.sync_quotes(self.store)
        self.assert_preserved(before, '403')
        for field, value in [('instrumentType', 'FUTURE'), ('regularMarketPrice', None),
                             ('regularMarketTime', 4102444800), ('exchangeTimezoneName','Asia/Hong_Kong')]:
            with self.subTest(field=field):
                # With a wrong HK time zone the NY close looks one day later.
                # Keep the synthetic bar completed even just after midnight.
                payload = chart(age=3)
                payload['chart']['result'][0]['meta'][field] = value
                self.save(payload=payload)
                app.sync_quotes(self.store)
                self.assert_preserved(before, '403')
                summary = self.store.overview()['asset_update_summary']
                self.assertEqual(summary['status'], 'error')
                self.assertNotIn('quote_notice', summary)
        self.save(payload=chart(age=5))
        app.sync_quotes(self.store)
        self.assert_preserved(before, '交易日')

    def test_no_cache_quote_after_its_own_collection_time_even_on_the_same_date(self):
        before = self.row(self.add())
        payload = chart()
        fetched = public._now() - timedelta(hours=2)
        payload['chart']['result'][0]['meta']['regularMarketTime'] = int(fetched.timestamp()) + 1
        self.save(payload=payload, fetched=fetched)
        app.sync_quotes(self.store)
        self.assert_preserved(before, '403')

    def test_cache_read_raced_by_source_change_or_manual_edit_is_superseded(self):
        pid = self.add()
        self.save()
        other = support.ScheduledStore(self.store.path, seed=False)
        read = public.read_chart
        for action in ('source', 'edit', 'ownership'):
            def late(symbol):
                with other.db() as db:
                    if action == 'source':
                        other.put_setting(db, 'stock_source', 'yahoo')
                    elif action == 'edit':
                        db.execute("UPDATE positions SET price=142,sync_error='新错误' WHERE id=?", (pid,))
                    else:
                        db.execute("INSERT INTO account_links SELECT 'futu','test',account_id,1,NULL FROM positions WHERE id=?", (pid,))
                return read(symbol)
            with self.subTest(action=action), patch.object(public, 'read_chart', side_effect=late):
                result = app.sync_quotes(self.store)[-1]
                self.assertEqual(result['outcome'], 'superseded')
                self.assertNotIn('price', result)
                self.assertEqual(self.row(pid)['price'], 31 if action == 'source' else 142)

    def test_secondary_tenant_cannot_use_owner_open_d_or_replace_an_explicit_provider_error(self):
        auth = MultiUserAuth(self.root/'auth.db')
        auth.provision_primary('alpha', support.PASSWORD)
        support.open_registration(auth)
        tenant = TenantRegistry(auth, self.store).for_user(dict(id=auth.register('bravo', 'test-password')))
        with tenant.db() as db:
            db.execute("INSERT INTO fx VALUES('USD',7,'2026-01-01','synthetic','')")
        owner = self.row(self.add(price=999))
        other = self.row(self.add(store=tenant), tenant)
        tenant.integrations.save('futu', {})
        tenant.integrations.sources({'stock_source':'futu'})
        self.save()
        app.sync_quotes(tenant)
        self.assert_preserved(other, 'OpenD', tenant)
        self.assertEqual(self.row(owner['id']), owner)
        self.connect.assert_not_called()
        self.fetch.assert_not_called()
        self.assertFalse(tenant.integrations.cache)
        self.assertFalse(self.manager.cache)

    def test_cached_quote_retries_once_across_restarts_then_direct_recovers(self):
        pid = self.add()
        self.save()
        at = datetime(2026, 12, 26, 9, 5, tzinfo=app.TZ)  # Saturday, following a holiday
        self.assertTrue(app.daily_update(self.store, at))
        first = self.row(pid)
        self.assertEqual(first['quote_date'], day(2))
        with self.store.db() as db:
            status = self.store.get_settings(db)['daily_update_status']
        self.assertEqual(status['outcome'], 'partial')
        self.assertIsNone(status['last_success_at'])
        restarted = support.ScheduledStore(self.store.path, seed=False)
        self.assertFalse(app.daily_update(restarted, at + timedelta(minutes=59)))
        self.assertTrue(app.daily_update(restarted, at + timedelta(minutes=60)))
        self.assertEqual(self.row(pid), first)
        self.assertFalse(app.daily_update(restarted, at + timedelta(hours=2)))
        self.assertEqual(self.fetch.call_count, 4)
        self.fetch.side_effect = lambda url: chart(price=118)
        self.assertTrue(app.daily_update(restarted, at.replace(hour=16, minute=30)))
        self.assertNotIn('缓存', self.row(pid)['quote_source'])
        self.assertEqual(self.row(pid)['quote_date'], day(2))
        self.assertEqual(self.row(pid)['price'], 118)
        self.assertEqual(self.fetch.call_count, 5)

    def test_delayed_direct_quote_waits_for_retry_and_accepts_two_session_boundary(self):
        before = self.row(self.add())
        at = datetime(2026, 12, 26, 9, 5, tzinfo=app.TZ)
        self.fetch.side_effect = lambda url: chart(age=5)
        self.assertTrue(app.daily_update(self.store, at))
        self.assert_preserved(before, '交易日')
        self.fetch.side_effect = lambda url: chart(age=4)
        self.assertTrue(app.daily_update(self.store, at + timedelta(minutes=60)))
        row = self.row(before['id'])
        self.assertEqual((row['quote_date'], row['sync_error']), (day(4), ''))
        self.assertFalse(app.daily_update(self.store, at + timedelta(hours=2)))
