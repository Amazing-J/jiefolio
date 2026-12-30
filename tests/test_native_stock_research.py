"""Only synthetic quote contexts; no real broker, account or network access."""
from contextlib import contextmanager
import copy
import json
from datetime import date
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import native_stock_research as n


def profile(code='KO', *, code_label='公司代码', name='合成公司', description='合成公司的业务介绍。'):
    return [{'name':code_label,'value':code,'field_type':0},
            {'name':'公司名称','value':name,'field_type':0},
            {'name':'公司简介','value':description,'field_type':2},
            {'name':'国家','value':'合成国家','field_type':0},
            {'name':'网址','value':'https://example.invalid/company','field_type':1}]


def news(related=None, **values):
    return dict(title='合成新闻',news_sub_type='NEWS',source='合成公开媒体',publish_time='2026/11/3',
                related_securities=['KO.US'] if related is None else related,
                url='https://news.example.invalid/one',**values)


class Frame:
    def __init__(self,rows):self.rows=rows
    def to_dict(self,orient):
        assert orient=='records'
        return copy.deepcopy(self.rows)


_DEFAULT = object()


class Quote:
    def __init__(self,company=_DEFAULT,events=_DEFAULT):
        self.company=(0,Frame(profile())) if company is _DEFAULT else company
        self.events=(0,Frame([news()])) if events is _DEFAULT else events
        self.calls=[];self.closed=0;self.close_error=False
    def get_company_profile(self,code):
        self.calls.append(('get_company_profile',code))
        if isinstance(self.company,Exception):raise self.company
        return self.company
    def get_search_news(self,code,*,max_count,news_sub_type):
        self.calls.append(('get_search_news',code,max_count,news_sub_type))
        if isinstance(self.events,Exception):raise self.events
        return self.events
    def close(self):
        self.closed+=1
        if self.close_error:raise ValueError('closing')
    def __getattr__(self,name):
        if name.startswith(('get_acc','position','get_position','place','unlock','subscribe','set_')):
            raise AssertionError('account/trade/config RPC must never be used: '+name)
        raise AttributeError(name)


class Store:
    def __init__(self,ctx=None,source='futu',allow=True):
        self.allow_local_broker=allow;self.settings={'stock_source':source,'unrelated_secret':'MUST_NOT_APPEAR'}
        self.ctx=ctx or Quote();self.connections=0;self.db_reads=0;self.integrations=self
    @contextmanager
    def db(self):
        self.db_reads+=1
        yield self
    def get_settings(self,db):
        assert db is self
        return self.settings
    def futu_context(self):
        self.connections+=1
        return self.ctx


class NativeResearchTests(unittest.TestCase):
    def setUp(self):
        for calls in n._CALLS.values():calls.clear()
        self.clock=patch.object(n,'_today',return_value=date(2026,11,9));self.clock.start()
        self.timestamp=patch.object(n,'_now',return_value='2026-11-09T20:10:00+08:00');self.timestamp.start()
    def tearDown(self):
        self.timestamp.stop();self.clock.stop()
        for calls in n._CALLS.values():calls.clear()
    def fetch(self,ctx=None,**kw):
        store=Store(ctx)
        return store,n.fetch_research(store,'KO','USD',**kw)

    def test_real_schema_company_and_exactly_bound_news_are_read_only(self):
        store,result=self.fetch()
        self.assertEqual(result['company']['name'],'合成公司')
        self.assertEqual(result['company']['description'],'合成公司的业务介绍。')
        self.assertIsNone(result['company']['as_of'])
        self.assertEqual(result['company']['fetched_at'],'2026-11-09T20:10:00+08:00')
        self.assertEqual(result['company']['metrics'],{})
        self.assertEqual(result['events'][0]['symbol'],'KO')
        self.assertEqual(result['events'][0]['date'],'2026-11-03')
        self.assertEqual(result['events'][0]['published_precision'],'day')
        self.assertEqual(store.ctx.calls,[('get_company_profile','US.KO'),('get_search_news','US.KO',10,'NEWS')])
        self.assertEqual(store.ctx.closed,1);self.assertEqual(store.connections,1)
        payload=json.dumps(result,allow_nan=False)
        self.assertNotIn('MUST_NOT_APPEAR',payload)
        self.assertNotIn('account',payload)

    def test_nonfutu_and_other_tenant_never_create_context_even_with_factory(self):
        for source,allow in [('yahoo',True),('schwab',True),('futu',False),('futu',None),('futu',1)]:
            with self.subTest(source=source,allow=allow):
                store=Store(source=source,allow=allow)
                def forbidden():raise AssertionError('factory must not run')
                result=n.fetch_research(store,'KO','USD',context_factory=forbidden)
                self.assertEqual(store.connections,0);self.assertFalse(store.ctx.calls)
                self.assertEqual(result['company'],{});self.assertEqual(result['events'],[])
                self.assertTrue(all(a['status']=='not_attempted' and a['fetched_at'] is None for a in result['source_attempts']))
                self.assertTrue(all(not calls for calls in n._CALLS.values()))

    def test_primary_store_without_flag_keeps_existing_owner_semantics(self):
        store=Store();del store.allow_local_broker
        result=n.fetch_research(store,'KO','USD',modules=('company',))
        self.assertTrue(result['coverage']['company']);self.assertEqual(store.connections,1)

    def test_requested_modules_only_and_duplicates_do_not_add_calls(self):
        store,result=self.fetch(modules=('company','company'))
        self.assertEqual(store.ctx.calls,[('get_company_profile','US.KO')])
        self.assertEqual(len(result['source_attempts']),1)
        ctx=Quote();store=Store(ctx)
        result=n.fetch_research(store,'KO','USD',modules='events')
        self.assertEqual(ctx.calls,[('get_search_news','US.KO',10,'NEWS')])
        self.assertEqual(result['company'],{})
        store=Store();result=n.fetch_research(store,'KO','USD',modules=())
        self.assertEqual(store.connections,0);self.assertEqual(result['source_attempts'],[])

    def test_invalid_code_currency_or_module_cannot_reach_context(self):
        for symbol,currency in [('600036.SS','USD'),('KO','HKD'),('../KO','USD'),('KO','EUR'),('^GSPC','USD'),('','USD')]:
            store=Store()
            with self.assertRaises(ValueError):n.fetch_research(store,symbol,currency)
            self.assertEqual(store.connections,0)
        for modules in [None,('trades',),({'company':True},),[[]]]:
            store=Store()
            with self.assertRaises(ValueError):n.fetch_research(store,'KO','USD',modules=modules)
            self.assertEqual(store.connections,0)

    def test_cny_dual_listing_uses_a_share_code_only(self):
        ctx=Quote(company=(0,Frame(profile('600036',code_label='A股证券代码',name='合成银行')+[
            {'name':'H股证券代码','value':'03968','field_type':0}])))
        store=Store(ctx);result=n.fetch_research(store,'600036.SS','CNY',modules=('company',))
        self.assertEqual(result['company']['symbol'],'600036.SS')
        self.assertEqual(result['company']['currency'],'CNY')
        self.assertEqual(ctx.calls,[('get_company_profile','SH.600036')])
        self.assertIsNone(result['source_attempts'][0]['data_as_of'])

    def test_hk_leading_zero_code_and_http_website_never_invent_dates_or_https(self):
        rows=profile('00941',name='合成港股');rows[-1]['value']='http://example.invalid/company'
        ctx=Quote(company=(0,Frame(rows)));store=Store(ctx)
        result=n.fetch_research(store,'0941.HK','HKD',modules=('company',))
        self.assertEqual(result['company']['symbol'],'0941.HK')
        self.assertIsNone(result['company']['as_of']);self.assertIsNone(result['company']['website'])
        self.assertEqual(ctx.calls,[('get_company_profile','HK.00941')])

    def test_wrong_profile_identity_missing_code_conflicts_and_partial_fields_abstain(self):
        examples=[profile('PEP'),profile()[1:],profile()+[{'name':'公司代码','value':'PEP'}],
                  [row for row in profile() if row['name']!='公司简介']]
        for rows in examples:
            with self.subTest(rows=rows):
                ctx=Quote(company=(0,Frame(rows)));store=Store(ctx)
                result=n.fetch_research(store,'KO','USD',modules=('company',))
                self.assertEqual(result['company'],{})
                self.assertFalse(result['coverage']['company'])
                self.assertEqual(result['source_attempts'][0]['status'],'error')
                self.assertEqual(ctx.closed,1)
        store,result=self.fetch(Quote(company=(0,Frame([]))),modules=('company',))
        self.assertEqual(result['source_attempts'][0]['status'],'missing')

    def test_news_search_without_related_security_is_partial_not_a_verified_article(self):
        ctx=Quote(events=(0,Frame([news([]),news(['PEP.US']),news(['KO'])])))
        store,result=self.fetch(ctx,modules=('events',))
        self.assertEqual(result['events'],[])
        self.assertEqual(result['source_attempts'][0]['status'],'partial')
        self.assertIn('搜索返回3条',result['source_attempts'][0]['detail'])
        self.assertIn('通过0条',result['source_attempts'][0]['detail'])
        self.assertIsNone(result['source_attempts'][0]['data_as_of'])
        self.assertFalse(result['coverage']['events'])

    def test_news_market_binding_accepts_documented_prefix_suffix_and_object_codes(self):
        for original in ['KO.US','US.KO',{'code':'KO.US'},{'symbol':'US.KO'}]:
            self.assertTrue(n._related([original],'KO','USD'))
        self.assertTrue(n._related(['HK.00941'],'0941.HK','HKD'))
        self.assertTrue(n._related(['00941.HK'],'0941.HK','HKD'))
        self.assertTrue(n._related(['SH.600036'],'600036.SS','CNY'))
        self.assertTrue(n._related(['600036.SH'],'600036.SS','CNY'))
        self.assertFalse(n._related(['03968.HK'],'600036.SS','CNY'))
        self.assertFalse(n._related('KO.US','KO','USD'))
        self.assertFalse(n._related(['KO'],'KO','USD'))

    def test_news_future_old_invalid_link_missing_publisher_or_wrong_subtype_are_not_events(self):
        rows=[]
        for change in [{'publish_time':'2026/11/10'},{'publish_time':'2020/01/01'},{'publish_time':'today'},
                       {'url':'javascript:alert(1)'},{'url':'https' + chr(58) + '//user:secret' + chr(64) + 'example.invalid/news'},
                       {'source':''},{'news_sub_type':'RATING'},{'publish_time':'2026/02/30'},
                       {'publish_time':'2026-11-03 99:65:00'}]:
            rows.append({**news(),**change})
        ctx=Quote(events=(0,Frame(rows)));store,result=self.fetch(ctx,modules=('events',))
        self.assertEqual(result['events'],[])
        self.assertEqual(result['source_attempts'][0]['status'],'partial')

    def test_news_dedup_and_latest_real_publication_date_are_retained(self):
        rows=[news(),news(),{**news(), 'url':'https://news.example.invalid/two','publish_time':'2026-11-09 14:05:00'}]
        store,result=self.fetch(Quote(events=(0,Frame(rows))),modules=('events',))
        self.assertEqual(len(result['events']),2)
        self.assertEqual(result['events'][0]['date'],'2026-11-09')
        self.assertEqual(result['source_attempts'][0]['data_as_of'],'2026-11-09')
        self.assertEqual(result['source_attempts'][0]['status'],'partial')

    def test_company_failure_is_independent_from_news_and_context_always_closes(self):
        ctx=Quote(company=(-1,'无此权限 permission denied'))
        store,result=self.fetch(ctx)
        self.assertEqual(result['source_attempts'][0]['status'],'blocked')
        self.assertEqual(len(result['events']),1);self.assertEqual(ctx.closed,1)
        ctx=Quote(events=ValueError('timeout'));store,result=self.fetch(ctx)
        self.assertTrue(result['coverage']['company'])
        self.assertEqual(result['source_attempts'][1]['status'],'error')
        self.assertEqual(ctx.closed,1)

    def test_context_creation_failure_does_not_read_account_or_expose_secret(self):
        store=Store()
        def broken():raise RuntimeError('connect https'+chr(58)+'//user:secret'+chr(64)+'example.invalid/path?token=abc password=SECRET')
        result=n.fetch_research(store,'KO','USD',context_factory=broken)
        self.assertTrue(all(a['status']=='error' and a['fetched_at'] is None for a in result['source_attempts']))
        payload=json.dumps(result)
        self.assertNotIn('SECRET',payload);self.assertNotIn('token=abc',payload);self.assertNotIn('user:secret',payload)
        self.assertFalse(store.ctx.calls)

    def test_context_close_error_does_not_discard_valid_company(self):
        ctx=Quote();ctx.close_error=True
        store,result=self.fetch(ctx,modules=('company',))
        self.assertTrue(result['coverage']['company']);self.assertEqual(ctx.closed,1)
        self.assertTrue(any('关闭异常' in error for error in result['errors']))

    def test_invalid_rpc_records_are_rejected_without_importing_the_sdk(self):
        for response in [(True,Frame(profile())),(0,{'data':profile()}),(0,[1]),(0,Frame([{}]*201)),None]:
            store,result=self.fetch(Quote(company=response),modules=('company',))
            self.assertEqual(result['company'],{});self.assertEqual(result['source_attempts'][0]['status'],'error')

    def test_profile_text_is_sanitized_and_duplicate_data_is_not_exported(self):
        rows=profile(description='<p>合成业务</p>\n 介绍')
        rows.append({'name':'无关字段','value':float('nan')})
        store,result=self.fetch(Quote(company=(0,Frame(rows))),modules=('company',))
        self.assertEqual(result['company']['description'],'合成业务 介绍')
        self.assertNotIn('无关字段',json.dumps(result,ensure_ascii=False,allow_nan=False))

    def test_module_limits_never_sleep_retry_or_create_extra_contexts(self):
        with patch.object(n.time,'monotonic',return_value=100),patch.object(n.time,'sleep',side_effect=AssertionError('no sleeps')):
            store=Store()
            for _ in range(30):n.fetch_research(store,'KO','USD',modules=('company',))
            rejected=n.fetch_research(store,'KO','USD',modules=('company',))
            self.assertEqual(store.connections,30)
            self.assertEqual(rejected['source_attempts'][0]['status'],'not_attempted')
            self.assertIsNone(rejected['source_attempts'][0]['fetched_at'])
            for _ in range(10):n.fetch_research(store,'KO','USD',modules=('events',))
            rejected=n.fetch_research(store,'KO','USD',modules=('events',))
            self.assertEqual(store.connections,40)
            self.assertEqual(rejected['source_attempts'][0]['status'],'not_attempted')
        with patch.object(n.time,'monotonic',return_value=130):
            resumed=n.fetch_research(store,'KO','USD',modules=('events',))
            self.assertTrue(resumed['coverage']['events']);self.assertEqual(store.connections,41)


    def test_real_application_store_uses_authorized_integration_boundary(self):
        from app import Store as ApplicationStore
        with tempfile.TemporaryDirectory() as directory:
            store=ApplicationStore(Path(directory)/'synthetic.sqlite3',seed=False)
            store.allow_local_broker=True
            with store.db() as db:store.put_setting(db,'stock_source','futu')
            quote=Quote()
            with patch.object(store.integrations,'futu_context',return_value=quote) as context:
                result=n.fetch_research(store,'KO','USD',modules=('company',))
            context.assert_called_once_with()
            self.assertTrue(result['coverage']['company'])
            self.assertEqual(quote.calls,[('get_company_profile','US.KO')])
            self.assertEqual(quote.closed,1)
            with store.db() as db:
                for table in ('accounts','positions','ledger','watchlist'):
                    self.assertEqual(db.execute('SELECT count(*) FROM '+table).fetchone()[0],0)


if __name__=='__main__':unittest.main()
