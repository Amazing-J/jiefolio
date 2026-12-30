import secrets
SYNTHETIC_VALUE_1=secrets.token_urlsafe(24)
from tests import support
"""HTTP transport and identity checks use only isolated synthetic ledgers/assets."""
import gzip
import http.client
import io
import json
from contextlib import redirect_stderr
from pathlib import Path
import random
import tempfile
import threading
import unittest
from unittest.mock import patch

import app
from multiuser_auth import MultiUserAuth, TenantRegistry
from personal_auth import cookie_name


class ProbeHandler(app.Handler):
    def do_GET(self):
        if self.path.startswith('/api/transport-probe/'):
            if not self.allowed() or not self.auth_guard(self.path):
                return
            if self.path.endswith('/vary'):
                return self.reply({'synthetic': 'value'*500},extra={'Vary': 'Origin, accept-encoding, Cookie'})
            if self.path.endswith('/small'):
                return self.reply(b'x'*128,content_type='text/plain')
            if self.path.endswith('/incompressible'):
                return self.reply(random.Random(17).randbytes(2048),content_type='text/plain')
            if self.path.endswith('/private-image'):
                return self.reply(b'synthetic-private-image',content_type='image/png')
        return super().do_GET()


class ResponseTransportTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='jiefolio-transport-')
        self.root=Path(self.tmp.name)
        self.static=self.root/'static';self.static.mkdir()
        self.script=b'// synthetic-static-marker\n'+b'const fixture = "saved data";\n'*500
        (self.static/'app.js').write_bytes(self.script)
        (self.static/'style.css').write_bytes(b'.fixture{color:#123456}\n'*100)
        (self.static/'index.html').write_bytes(b'<!doctype html><title>synthetic</title>'+b'<p>private shell</p>'*200)
        (self.static/'app-icon.svg').write_bytes(b'<svg>'+b'<!-- synthetic icon -->'*100+b'</svg>')
        (self.static/'app-icon.png').write_bytes(b'\x89PNG\r\n'+b'synthetic image'*150)
        self.owner=app.Store(self.root/'owner.sqlite3',seed=False)
        self.auth=MultiUserAuth(self.root/'auth.sqlite3')
        self.owner_id=self.auth.provision_primary('owner',SYNTHETIC_VALUE_1)
        support.open_registration(self.auth)
        self.alice_id=self.auth.register('alice','synthetic-alice-password')
        self.registry=TenantRegistry(self.auth,self.owner)
        self.server=app.ThreadingHTTPServer(('127.0.0.1',0),ProbeHandler)
        self.server.store,self.server.auth,self.server.tenants=self.owner,self.auth,self.registry
        self.origin='http://127.0.0.1:'+str(self.server.server_port)
        self.owner_token=self.auth.login('owner',SYNTHETIC_VALUE_1,self.origin)
        self.alice_token=self.auth.login('alice','synthetic-alice-password',self.origin)
        self.owner_cookie=cookie_name(self.origin)+'='+self.owner_token
        self.alice_cookie=cookie_name(self.origin)+'='+self.alice_token
        self.root_patch=patch.object(app,'ROOT',self.root);self.root_patch.start()
        self.network_patch=patch.object(app,'fetch_json',side_effect=AssertionError('external data not allowed'));self.network_patch.start()
        self.thread=threading.Thread(target=lambda:self.server.serve_forever(poll_interval=.01),daemon=True);self.thread.start()

    def tearDown(self):
        self.server.shutdown();self.server.server_close();self.thread.join(timeout=2)
        self.network_patch.stop();self.root_patch.stop();self.tmp.cleanup()

    def get(self,path,headers=None,cookie=True):
        values={'Cookie':self.owner_cookie} if cookie is True else {'Cookie':cookie} if cookie else {}
        values.update(headers or {})
        connection=http.client.HTTPConnection('127.0.0.1',self.server.server_port,timeout=10)
        connection.request('GET',path,headers=values)
        response=connection.getresponse();raw=response.read()
        result=response.status,response.headers,raw
        connection.close();return result

    def post(self,path,payload,cookie,headers=None):
        values={'Origin':self.origin,'Content-Type':'application/json','X-JieFolio-App':'1','Cookie':cookie}
        values.update(headers or {})
        connection=http.client.HTTPConnection('127.0.0.1',self.server.server_port,timeout=10)
        try:
            connection.request('POST',path,json.dumps(payload),values)
            response=connection.getresponse()
            return response.status,response.headers,response.read()
        finally:
            connection.close()

    def test_stale_page_stops_before_tenant_selection_export_or_dispatch(self):
        stale={'Sec-Fetch-Mode':'cors','X-JieFolio-Viewer':self.owner_id}
        with patch.object(self.registry,'for_user',wraps=self.registry.for_user) as select, \
             patch('app.fund_discovery.start_refresh',return_value={}) as dispatch:
            calls=[self.get(path,stale,self.alice_cookie) for path in (
                '/api/state','/api/auth/status','/api/export','/api/collection')]
            calls.extend(self.post(path,data,self.alice_cookie,stale) for path,data in (
                ('/api/accounts',{'name':'合成旧页','currency':'CNY'}),
                ('/api/fund-discovery/refresh',{}),('/api/auth/admin/users',{}),
                ('/api/auth/logout',{})))
            for status,headers,raw in calls:
                self.assertEqual(status,409)
                self.assertEqual(headers['Cache-Control'],'no-store')
                self.assertNotIn('Content-Disposition',headers)
                result=json.loads(raw)
                self.assertEqual(set(result),{'code','error'})
                self.assertEqual(result['code'],'viewer_changed')
                self.assertIn('刷新',result['error'])
                for private in (self.alice_id,self.owner_id,'alice','owner','合成旧页'):
                    self.assertNotIn(private,raw.decode())
            select.assert_not_called()
            dispatch.assert_not_called()
        for cookie in (self.owner_cookie,self.alice_cookie):
            status,_,raw=self.get('/api/state',cookie=cookie)
            self.assertEqual(status,200)
            self.assertEqual(json.loads(raw)['accounts'],[])
        self.assertEqual(self.get('/api/export',stale,False)[0],401)

    def test_old_browser_requires_refresh_on_mutation_and_bare_export(self):
        browser={'Sec-Fetch-Mode':'cors','Sec-Fetch-Site':'same-origin'}
        account={'name':'合成账户','currency':'CNY'}
        for route in ('/api/state','/api/auth/status'):
            self.assertEqual(json.loads(self.get(route,browser)[2])['viewer_id'],self.owner_id)
        for status,headers,raw in (
            self.post('/api/accounts',account,self.owner_cookie,browser),
            self.get('/api/export',{'Sec-Fetch-Mode':'navigate','Sec-Fetch-Dest':'document'}),
            self.get('/api/collection',browser),
            self.post('/api/auth/admin/users',{},self.owner_cookie,browser)):
            self.assertEqual(status,409)
            self.assertEqual(json.loads(raw)['code'],'viewer_changed')
            self.assertNotIn('Content-Disposition',headers)
        self.assertEqual(self.owner.overview()['accounts'],[])
        self.assertEqual(self.get('/api/export')[0],200)
        self.assertEqual(self.post('/api/accounts',account,self.owner_cookie)[0],200)
        # Login, callback and unbound logout remain independent of a page bootstrap.
        with patch.object(self.owner.integrations,'ths_ledger_finish',return_value={'ok':True}) as finish:
            self.assertEqual(self.post('/api/connections/ths_ledger/finish',
                {'callback_url':'synthetic'},self.owner_cookie,browser)[0],200)
            finish.assert_called_once_with('synthetic')
        self.assertEqual(self.post('/api/auth/logout',{},self.owner_cookie,browser)[0],200)
        self.assertEqual(self.get('/api/state',browser)[0],401)
        self.assertEqual(self.post('/api/auth/login',dict(username='owner',password=SYNTHETIC_VALUE_1),
                                   '',browser)[0],200)

    def test_sole_owner_can_use_existing_page_until_a_second_account_exists(self):
        manager=MultiUserAuth(self.root/'solo.sqlite3')
        viewer=manager.provision_primary('solo',SYNTHETIC_VALUE_1)
        support.open_registration(manager)
        cookie=cookie_name(self.origin)+'='+manager.login('solo',SYNTHETIC_VALUE_1,self.origin)
        browser={'Sec-Fetch-Site':'same-origin'}
        with patch.object(self.server,'auth',manager), patch.object(self.server,'tenants',TenantRegistry(manager,self.owner)):
            self.assertEqual(self.get('/api/export',browser,cookie)[0],200)
            self.assertEqual(self.post('/api/accounts',dict(name='合成一户',currency='CNY'),cookie,browser)[0],200)
            manager.register('second','synthetic-other-password')
            self.assertEqual(self.get('/api/export',browser,cookie)[0],409)
            self.assertEqual(self.get('/api/export',{**browser,'X-JieFolio-Viewer':viewer},cookie)[0],200)

    def test_viewer_bound_export_contains_only_own_records_and_no_internal_receipts(self):
        with self.owner.db() as db:
            db.execute("INSERT INTO fx VALUES('CNY',1,?,'合成','')",(app.today(),))
        users=[(self.owner_cookie,self.owner_id,'合成甲'),(self.alice_cookie,self.alice_id,'合成乙')]
        for cookie,viewer,label in users:
            h={'Sec-Fetch-Mode':'cors','X-JieFolio-Viewer':viewer}
            payload=dict(account=label,name=label,currency='CNY',asset_class='cash',price=11,request_id='common-intent')
            status,_,raw=self.post('/api/positions',payload,cookie,h)
            self.assertEqual(status,200,raw)
            self.assertTrue(json.loads(raw)['committed'])
            status,_,raw=self.post('/api/collection',dict(action='notes',notes=label),cookie,h)
            self.assertEqual(status,200)
            self.assertTrue(json.loads(raw)['preview_digest'])
        for cookie,viewer,label in users:
            status,headers,raw=self.get('/api/export',{'Sec-Fetch-Mode':'cors','X-JieFolio-Viewer':viewer},cookie)
            self.assertEqual(status,200)
            self.assertIn('attachment',headers['Content-Disposition'])
            self.assertEqual(headers['Cache-Control'],'no-store')
            self.assertNotIn('ETag',headers)
            data=json.loads(raw)['data']
            self.assertEqual([p['name'] for p in data['positions']],[label])
            self.assertEqual(json.loads(data['collection_drafts'][0]['payload'])['notes'],label)
            self.assertFalse({'write_receipts','user_sessions','users','connections'} & data.keys())
            for value in (self.owner_token,self.alice_token,'common-intent',users[1 if cookie==self.owner_cookie else 0][2]):
                self.assertNotIn(value,raw.decode())

    def test_callback_query_never_reaches_logs_and_file_failures_hide_system_paths(self):
        (self.static/'ths-oauth-callback.html').write_bytes(b'<p>fixture</p>')
        log=io.StringIO()
        with redirect_stderr(log):
            status,headers,_=self.get('/ths-oauth-callback?code=synthetic-marker&state=synthetic-ticket',cookie=False)
            self.assertEqual(status,200)
            self.assertEqual(headers['Cache-Control'],'no-store')
            self.assertEqual(headers['Referrer-Policy'],'no-referrer')
            status,_,raw=self.get('/ths-oauth-callback.js',cookie=False)
        self.assertNotIn('synthetic-marker',log.getvalue())
        self.assertNotIn('synthetic-ticket',log.getvalue())
        self.assertGreaterEqual(status,400)
        self.assertNotIn(str(self.root),raw.decode())

    def test_callback_never_redirects_to_an_operator_site(self):
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        self.addCleanup(connection.close)
        connection.request('GET','/ths-oauth-callback?code=synthetic-marker')
        response=connection.getresponse()
        self.assertIsNone(response.getheader('Location'))
        self.assertNotIn(b'synthetic-marker',response.read())

    def test_private_json_gzip_preserves_no_store_and_security_headers(self):
        status,headers,body=self.get('/api/state',{'Accept-Encoding':'gzip'})
        self.assertEqual(status,200);self.assertEqual(headers['Content-Encoding'],'gzip')
        decoded=gzip.decompress(body);state=json.loads(decoded)
        self.assertEqual(state['viewer_id'],self.owner_id)
        self.assertEqual(headers['Cache-Control'],'no-store');self.assertIsNone(headers['ETag'])
        self.assertEqual(int(headers['Content-Length']),len(body));self.assertLess(len(body),len(decoded))
        self.assertEqual(headers['X-Frame-Options'],'DENY');self.assertEqual(headers['X-Content-Type-Options'],'nosniff')
        self.assertIn('Accept-Encoding',headers['Vary'])
        self.assertNotIn(self.owner_token,decoded.decode());self.assertEqual(state['positions'],[])

    def test_explicit_gzip_denial_wins_over_wildcard_and_header_case(self):
        for value in ('gzip;q=0','gzip;q=0, *;q=1','GZip ; Q=0','br, identity','gzip;q=invalid'):
            with self.subTest(value=value):
                status,headers,body=self.get('/app.js',{'Accept-Encoding':value})
                self.assertEqual(status,200);self.assertIsNone(headers['Content-Encoding'])
                self.assertEqual(body,self.script)

    def test_positive_quality_or_wildcard_allows_gzip_and_identity_without_header(self):
        for value in ('gzip','br, gzip;q=0.5','*;q=1','GZIP; Q=1.000'):
            with self.subTest(value=value):
                _,headers,body=self.get('/app.js',{'Accept-Encoding':value})
                self.assertEqual(headers['Content-Encoding'],'gzip');self.assertEqual(gzip.decompress(body),self.script)
        _,headers,body=self.get('/app.js')
        self.assertIsNone(headers['Content-Encoding']);self.assertEqual(body,self.script)

    def test_static_etag_revalidates_without_fake_body_length_and_auth_runs_first(self):
        _,headers,body=self.get('/app.js')
        etag=headers['ETag'];self.assertTrue(etag.startswith('W/"'))
        self.assertEqual(headers['Cache-Control'],'private, no-cache, must-revalidate')
        for match in (etag,etag[2:], '"unrelated", '+etag, '*'):
            with self.subTest(match=match):
                status,revalidated,empty=self.get('/app.js',{'If-None-Match':match,'Accept-Encoding':'gzip'})
                self.assertEqual(status,304);self.assertEqual(empty,b'')
                self.assertIsNone(revalidated['Content-Length']);self.assertIsNone(revalidated['Content-Encoding'])
                self.assertEqual(revalidated['ETag'],etag);self.assertIn('Accept-Encoding',revalidated['Vary'])
        status,denied,body=self.get('/app.js',{'If-None-Match':etag},cookie=False)
        self.assertEqual(status,401);self.assertIsNone(denied['ETag'])
        self.assertEqual(denied['Cache-Control'],'no-store');self.assertTrue(json.loads(body)['login_required'])

    def test_content_change_invalidates_etag_even_when_file_size_stays_identical(self):
        _,before,_=self.get('/app.js')
        replacement=self.script.replace(b'saved data',b'newer data')
        self.assertEqual(len(replacement),len(self.script));(self.static/'app.js').write_bytes(replacement)
        status,after,body=self.get('/app.js',{'If-None-Match':before['ETag']})
        self.assertEqual(status,200);self.assertNotEqual(before['ETag'],after['ETag']);self.assertEqual(body,replacement)

    def test_html_and_json_never_use_etag_and_private_images_are_not_static(self):
        for path in ('/','/api/state','/api/auth/status','/api/transport-probe/private-image'):
            with self.subTest(path=path):
                status,headers,body=self.get(path,{'If-None-Match':'*','Accept-Encoding':'gzip'})
                self.assertEqual(status,200);self.assertIsNone(headers['ETag']);self.assertEqual(headers['Cache-Control'],'no-store')

    def test_css_svg_and_binary_icons_revalidate_but_binary_is_not_gzipped(self):
        for path in ('/style.css','/app-icon.svg','/app-icon.png'):
            with self.subTest(path=path):
                _,headers,body=self.get(path,{'Accept-Encoding':'gzip'})
                self.assertIsNotNone(headers['ETag'])
                self.assertEqual(headers['Cache-Control'],'private, no-cache, must-revalidate')
                if path.endswith('.png'):self.assertIsNone(headers['Content-Encoding'])
                else:self.assertEqual(headers['Content-Encoding'],'gzip')

    def test_small_or_incompressible_text_is_not_expanded_and_vary_is_merged(self):
        for path in ('/api/transport-probe/small','/api/transport-probe/incompressible'):
            with self.subTest(path=path):
                _,headers,body=self.get(path,{'Accept-Encoding':'gzip'})
                self.assertIsNone(headers['Content-Encoding']);self.assertEqual(int(headers['Content-Length']),len(body))
        _,headers,body=self.get('/api/transport-probe/vary',{'Accept-Encoding':'gzip'})
        varies=[value.strip().lower() for value in headers['Vary'].split(',')]
        self.assertEqual(set(varies),{'origin','accept-encoding','cookie'});self.assertEqual(varies.count('accept-encoding'),1)
        self.assertEqual(len(headers.get_all('Vary')),1)

    def test_viewer_id_is_tenant_scoped_and_never_comes_from_request_parameters(self):
        for cookie,ident in ((self.owner_cookie,self.owner_id),(self.alice_cookie,self.alice_id)):
            for path in ('/api/state','/api/auth/status'):
                status,headers,body=self.get(path+'?viewer_id='+self.owner_id,cookie=cookie)
                self.assertEqual(status,200);self.assertEqual(json.loads(body)['viewer_id'],ident)
        _,_,body=self.get('/api/auth/status',cookie=False)
        anonymous=json.loads(body);self.assertFalse(anonymous['authenticated']);self.assertIsNone(anonymous['viewer_id'])
        self.server.auth=None
        code,_,body=self.get('/api/state',cookie=False)
        self.assertEqual(code,503)


if __name__=='__main__':unittest.main()

def setUpModule():
    import unittest
    from unittest.mock import patch
    import runtime_policy
    adapters=patch.object(runtime_policy,'_enabled',runtime_policy.LOCAL | runtime_policy.EXTERNAL)
    adapters.start()
    unittest.addModuleCleanup(adapters.stop)
