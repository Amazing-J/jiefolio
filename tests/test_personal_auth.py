import secrets
import http.client
import json
import os
import tempfile
import threading
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from app import Handler, Store, ThreadingHTTPServer
from personal_auth import PersonalAuth, AuthError, ABSOLUTE_SECONDS, IDLE_SECONDS, set_cookie, session_token

USER='test-owner'
PASSWORD=secrets.token_urlsafe(24)

NEW_PASSWORD=secrets.token_urlsafe(24)

REMOTE='https://device.example.invalid'
PREVIEW='https://preview.example.invalid'

class AuthManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.tick=1000000
        self.auth=PersonalAuth(Path(self.tmp.name)/'auth.db',clock=lambda:self.tick)
    def tearDown(self):self.tmp.cleanup()
    def create(self):self.auth.setup(USER,PASSWORD)
    def test_password_is_salted_hashed_and_file_private(self):
        self.create()
        with self.auth.db() as db:row=dict(db.execute('SELECT * FROM owner').fetchone())
        self.assertNotIn(PASSWORD,str(row));self.assertEqual(len(row['password_hash']),64);self.assertEqual(len(row['salt']),32)
        self.assertEqual(self.auth.path.stat().st_mode&0o777,0o600)
    def test_no_second_owner_and_password_validation(self):
        for pw in ('short','x'*129,None):
            with self.assertRaises(AuthError):self.auth.setup(USER,pw)
        self.create()
        with self.assertRaises(AuthError) as cm:self.auth.setup('other-user',PASSWORD)
        self.assertEqual(cm.exception.status,409)
    def test_session_secret_hashed_and_bound_to_origin(self):
        self.create();token=self.auth.login(USER,PASSWORD,'http://localhost:8765')
        self.assertEqual(self.auth.user(token,'http://localhost:8765'),USER)
        self.assertIsNone(self.auth.user(token,REMOTE))
        with self.auth.db() as db:row=dict(db.execute('SELECT * FROM sessions').fetchone())
        self.assertNotIn(token,str(row))
    def test_idle_expiration_and_absolute_limit(self):
        self.create();token=self.auth.login(USER,PASSWORD,REMOTE)
        self.tick+=IDLE_SECONDS;self.assertIsNone(self.auth.user(token,REMOTE))
        token=self.auth.login(USER,PASSWORD,REMOTE)
        for _ in range(12):self.tick+=3600;user=self.auth.user(token,REMOTE)
        self.assertIsNone(user)
    def test_logout_and_password_change_revoke_all_sessions(self):
        self.create();a=self.auth.login(USER,PASSWORD,REMOTE);b=self.auth.login(USER,PASSWORD,REMOTE)
        self.auth.logout(a);self.assertIsNone(self.auth.user(a,REMOTE));self.assertEqual(self.auth.user(b,REMOTE),USER)
        self.auth.change(b,REMOTE,PASSWORD,NEW_PASSWORD)
        self.assertIsNone(self.auth.user(b,REMOTE));self.assertTrue(self.auth.login(USER,NEW_PASSWORD,REMOTE))
        with self.assertRaises(AuthError):self.auth.login(USER,PASSWORD,REMOTE)
    def test_failed_attempts_persist_across_manager_restart(self):
        self.create()
        for _ in range(5):
            with self.assertRaises(AuthError):self.auth.login(USER,'wrong',REMOTE)
        other=PersonalAuth(self.auth.path,clock=lambda:self.tick)
        with self.assertRaises(AuthError) as cm:other.login(USER,PASSWORD,REMOTE)
        self.assertEqual(cm.exception.status,429);self.assertGreater(cm.exception.retry,0)
        self.tick+=61;self.assertTrue(other.login(USER,PASSWORD,REMOTE))
    def test_reset_revokes_sessions_and_login_limit(self):
        self.create();token=self.auth.login(USER,PASSWORD,REMOTE)
        self.auth.reset(NEW_PASSWORD);self.assertIsNone(self.auth.user(token,REMOTE));self.assertTrue(self.auth.login(USER,NEW_PASSWORD,REMOTE))
    def test_no_session_fixation_and_persists_restart(self):
        self.create();a=self.auth.login(USER,PASSWORD,REMOTE);b=self.auth.login(USER,PASSWORD,REMOTE,a)
        self.assertNotEqual(a,b);self.assertIsNone(self.auth.user(a,REMOTE))
        other=PersonalAuth(self.auth.path,clock=lambda:self.tick);self.assertEqual(other.user(b,REMOTE),USER)
    def test_cookie_flags_and_duplicate_rejection(self):
        h=Message();h['Cookie']='__Host-jiefolio_session='+'a'*43
        self.assertEqual(session_token(h,REMOTE),'a'*43);self.assertEqual(session_token(h,'http://localhost'),'')
        h.replace_header('Cookie','__Host-jiefolio_session='+'a'*43+'; __Host-jiefolio_session='+'b'*43)
        self.assertEqual(session_token(h,REMOTE),'')
        c=set_cookie(REMOTE,'a'*43);self.assertIn('Secure',c);self.assertIn('HttpOnly',c);self.assertIn('SameSite=Strict',c)
        self.assertNotIn('; Secure',set_cookie('http://localhost','a'*43));self.assertIn('Max-Age=0',set_cookie(REMOTE,clear=True))

class AuthHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp=tempfile.TemporaryDirectory();cls.server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        cls.server.store=Store(Path(cls.tmp.name)/'assets.db');cls.server.auth=PersonalAuth(Path(cls.tmp.name)/'auth.db');cls.server.auth.setup(USER,PASSWORD)
        cls.server.remote_access={'origin':REMOTE,'host':REMOTE[8:],'login':'owner@example.invalid'}
        cls.origin=f'http://127.0.0.1:{cls.server.server_port}'
        threading.Thread(target=cls.server.serve_forever,daemon=True).start()
    @classmethod
    def tearDownClass(cls):cls.server.shutdown();cls.server.server_close();cls.tmp.cleanup()
    def setUp(self):
        with self.server.auth.db() as db:db.execute('DELETE FROM sessions');db.execute('DELETE FROM login_limit')
    def req(self,path='/',body=None,cookie='',remote=False,headers=None):
        origin=REMOTE if remote else self.origin
        h={'Host':origin.split('://')[1]}
        self.server.public_origin=REMOTE if remote else None
        if body is not None:h.update({'Content-Type':'application/json','Origin':origin,'X-JieFolio-App':'1'})
        if cookie:h['Cookie']=cookie
        h.update(headers or {})
        con=http.client.HTTPConnection('127.0.0.1',self.server.server_port,timeout=10)
        con.request('POST' if body is not None else 'GET',path,json.dumps(body).encode() if body is not None else None,h)
        r=con.getresponse();raw=r.read();out=(r.status,dict(r.getheaders()),raw);con.close();return out
    def login(self,remote=False):
        code,h,b=self.req('/api/auth/login',{'username':USER,'password':PASSWORD},remote=remote)
        self.assertEqual(code,200,b);return h['Set-Cookie'].split(';')[0]
    def test_every_financial_read_and_write_requires_login(self):
        for path in ('/api/state','/api/export','/api/connections','/api/collection/image/not-real','/api/review','/api/access','/app.js'):
            self.assertEqual(self.req(path)[0],401,path)
        self.assertEqual(self.req('/api/plan',{'budget':0})[0],401)
        code,h,_=self.req();self.assertEqual(code,302);self.assertEqual(h['Location'],'/login')
    def test_login_page_and_minimal_status_are_public(self):
        for path in ('/login','/login.js','/login.css','/app-icon.png','/favicon.ico','/manifest.webmanifest','/ths-oauth-callback','/ths-oauth-callback.js','/api/health'):
            self.assertEqual(self.req(path)[0],200,path)
        data=json.loads(self.req('/api/auth/status')[2]);self.assertTrue(data['initialized']);self.assertFalse(data['authenticated']);self.assertIsNone(data['username'])
    def test_login_restores_assets_without_changing_balances(self):
        before=self.server.store.overview()['total'];cookie=self.login()
        code,_,raw=self.req('/api/state',cookie=cookie);self.assertEqual(code,200);self.assertEqual(json.loads(raw)['total'],before)
        self.assertEqual(self.req('/',cookie=cookie)[0],200)
        data=json.loads(self.req('/api/export',cookie=cookie)[2]);self.assertNotIn('sessions',data['data']);self.assertNotIn('owner',data['data'])
    def test_logout_invalidates_api_and_clears_cookie(self):
        cookie=self.login();code,h,_=self.req('/api/auth/logout',{},cookie)
        self.assertEqual(code,200);self.assertIn('Max-Age=0',h['Set-Cookie']);self.assertEqual(self.req('/api/state',cookie=cookie)[0],401)
    def test_login_and_logout_require_origin_not_just_custom_header(self):
        for origin in ('','https://evil.example.invalid'):
            self.assertEqual(self.req('/api/auth/login',{'username':USER,'password':PASSWORD},headers={'Origin':origin})[0],403)
        cookie=self.login();self.assertEqual(self.req('/api/auth/logout',{},cookie,headers={'Origin':'https://evil.example.invalid'})[0],403)
        self.assertEqual(self.req('/api/state',cookie=cookie)[0],200)
    def test_proxy_also_requires_password_and_secure_cookie(self):
        self.assertEqual(self.req('/api/state',remote=True)[0],401)
        cookie=self.login(remote=True);self.assertTrue(cookie.startswith('__Host-jiefolio_session='))
        self.assertEqual(self.req('/api/state',cookie=cookie,remote=True)[0],200)
        self.assertEqual(self.req('/api/state',cookie=cookie)[0],401)
    def test_remote_cannot_claim_initial_owner(self):
        temp=PersonalAuth(Path(self.tmp.name)/'fresh.db');original=self.server.auth;self.server.auth=temp
        try:
            data=json.loads(self.req('/api/auth/status',remote=True)[2]);self.assertFalse(data['setup_allowed'])
            self.assertEqual(self.req('/api/auth/setup',{'username':USER,'password':PASSWORD},remote=True)[0],403)
            self.assertFalse(temp.initialized())
            code,h,_=self.req('/api/auth/setup',{'username':USER,'password':PASSWORD});self.assertEqual(code,200)
            self.assertEqual(self.req('/api/state',cookie=h['Set-Cookie'].split(';')[0])[0],200)
            self.assertEqual(self.req('/api/auth/setup',{'username':USER,'password':PASSWORD})[0],409)
        finally:self.server.auth=original
    def test_wrong_current_password_does_not_end_valid_session(self):
        cookie=self.login()
        code,_,raw=self.req('/api/auth/password',{'current_password':'wrong','new_password':NEW_PASSWORD},cookie)
        self.assertEqual(code,401);self.assertIn('当前密码',json.loads(raw)['error'])
        self.assertEqual(self.req('/api/state',cookie=cookie)[0],200)
    def test_http_password_change_clears_cookie_and_revokes_other_devices(self):
        temp=PersonalAuth(Path(self.tmp.name)/'change-test.db');temp.setup(USER,PASSWORD)
        original=self.server.auth;self.server.auth=temp
        try:
            one=self.login();two=self.login(remote=True)
            code,h,_=self.req('/api/auth/password',{'current_password':PASSWORD,'new_password':NEW_PASSWORD},one)
            self.assertEqual(code,200);self.assertIn('Max-Age=0',h['Set-Cookie'])
            self.assertEqual(self.req('/api/state',cookie=one)[0],401)
            self.assertEqual(self.req('/api/state',cookie=two,remote=True)[0],401)
            self.assertEqual(self.req('/api/auth/login',{'username':USER,'password':NEW_PASSWORD})[0],200)
        finally:self.server.auth=original
