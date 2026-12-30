import secrets
from tests import support
import http.client,json,tempfile,threading,unittest
from pathlib import Path
from unittest.mock import patch
from app import Handler,ThreadingHTTPServer,today
from tests.synthetic_ledger import synthetic_store
from personal_auth import AuthError,PersonalAuth
from multiuser_auth import MultiUserAuth,TenantRegistry
from remote_access import validate_public_origin,authorize
from email.message import Message
PASSWORD=secrets.token_urlsafe(24)

OWNER='test-owner'
OWNER_PASSWORD=support.PASSWORD
ORIGIN='https://192.0.2.1'

class MultiUserTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.auth=MultiUserAuth(self.root/'auth.db')
  self.admin_id=self.auth.provision_primary(OWNER,OWNER_PASSWORD);self.store=synthetic_store(self.root/'assets.db',today());self.registry=TenantRegistry(self.auth,self.store)
  support.open_registration(self.auth)
 def tearDown(self):self.tmp.cleanup()
 def test_admin_retains_original_assets_new_user_is_empty(self):
  original=self.store.overview()['total'];token=self.auth.login(OWNER,OWNER_PASSWORD,ORIGIN)
  self.assertAlmostEqual(original,14881.6785,places=6)
  admin=self.auth.principal(token,ORIGIN);self.assertEqual(admin['role'],'admin');self.assertIs(self.registry.for_user(admin),self.store)
  ident=self.auth.register('alice',PASSWORD);a=self.auth.login('alice',PASSWORD,ORIGIN);p=self.auth.principal(a,ORIGIN)
  isolated=self.registry.for_user(p);s=isolated.overview();self.assertEqual(s['total'],0);self.assertEqual(s['positions'],[]);self.assertEqual(s['accounts'],[]);self.assertEqual(s['ledger'],[])
  self.assertFalse(isolated.allow_local_broker)
  with self.assertRaises(Exception):isolated.integrations.futu_context(True)
  self.assertNotEqual(isolated.path,self.store.path);self.assertNotIn('email_notifications',s['settings']);self.assertEqual(self.store.overview()['total'],original)
 def test_registration_cannot_claim_admin_case_or_existing_account(self):
  self.auth.register('alice',PASSWORD)
  with self.assertRaises(AuthError):self.auth.register('ALICE',PASSWORD)
  with self.assertRaises(AuthError):self.auth.provision_primary('another',PASSWORD)
  p=self.auth.principal(self.auth.login('ALICE',PASSWORD,ORIGIN),ORIGIN);self.assertEqual(p['role'],'user')
 def test_sessions_and_password_changes_are_per_user(self):
  self.auth.register('alice',PASSWORD);a=self.auth.login('alice',PASSWORD,ORIGIN);b=self.auth.login(OWNER,OWNER_PASSWORD,ORIGIN)
  self.auth.change(a,ORIGIN,PASSWORD,'new-long-password-2026')
  self.assertIsNone(self.auth.principal(a,ORIGIN));self.assertEqual(self.auth.user(b,ORIGIN),OWNER)
 def test_only_admin_controls_registration_and_disabling_revokes_user(self):
  uid=self.auth.register('alice',PASSWORD);a=self.auth.login('alice',PASSWORD,ORIGIN);b=self.auth.login(OWNER,OWNER_PASSWORD,ORIGIN)
  with self.assertRaises(AuthError):self.auth.list_users(a,ORIGIN)
  self.auth.set_registration(b,ORIGIN,False)
  with self.assertRaises(AuthError):self.auth.register('bob',PASSWORD)
  self.auth.set_registration(b,ORIGIN,True);self.auth.set_active(b,ORIGIN,uid,False);self.assertIsNone(self.auth.principal(a,ORIGIN))
  with self.assertRaises(AuthError):self.auth.login('alice',PASSWORD,ORIGIN)
  with self.assertRaises(AuthError):self.auth.set_active(b,ORIGIN,self.admin_id,False)
 def test_single_owner_upgrade_preserves_password_and_primary_mapping(self):
  path=self.root/'old-auth.db';old=PersonalAuth(path);old.setup('old-owner',PASSWORD)
  migrated=MultiUserAuth(path);token=migrated.login('old-owner',PASSWORD,ORIGIN);self.assertEqual(migrated.principal(token,ORIGIN)['id'],migrated.primary_id())
 def test_unknown_user_and_cross_origin_sessions_do_not_authenticate(self):
  with self.assertRaises(AuthError):self.auth.login('not-a-user',PASSWORD,ORIGIN)
  token=self.auth.login(OWNER,OWNER_PASSWORD,ORIGIN);self.assertIsNone(self.auth.principal(token,'https://other.example.invalid'))
 def test_tenant_id_is_not_a_path(self):
  with self.assertRaises(AuthError):self.registry.for_user({'id':'../../assets.db'})

class MultiHTTPTests(unittest.TestCase):
 @classmethod
 def setUpClass(cls):
  cls.tmp=tempfile.TemporaryDirectory();root=Path(cls.tmp.name);cls.server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
  cls.server.store=synthetic_store(root/'assets.db',today());cls.server.auth=MultiUserAuth(root/'auth.db');cls.server.auth.provision_primary(OWNER,OWNER_PASSWORD)
  support.open_registration(cls.server.auth)
  cls.server.tenants=TenantRegistry(cls.server.auth,cls.server.store);cls.server.public_origin=ORIGIN
  cls.origin='http://127.0.0.1:'+str(cls.server.server_port)
  threading.Thread(target=cls.server.serve_forever,daemon=True).start()
 @classmethod
 def tearDownClass(cls):cls.server.shutdown();cls.server.server_close();cls.tmp.cleanup()
 def req(self,path,body=None,cookie='',public=False):
  self.server.public_origin=ORIGIN if public else None
  self.server.transport='proxy' if public else 'local'
  origin=ORIGIN if public else self.origin;h={'Host':origin.split('://')[1]}
  if body is not None:h.update({'Origin':origin,'Content-Type':'application/json','X-JieFolio-App':'1'})
  if cookie:h['Cookie']=cookie
  con=http.client.HTTPConnection('127.0.0.1',self.server.server_port,timeout=15);con.request('POST' if body is not None else 'GET',path,json.dumps(body) if body is not None else None,h)
  res=con.getresponse();raw=res.read();out=(res.status,dict(res.getheaders()),json.loads(raw) if raw else None);con.close();return out
 def login(self,user=OWNER,password=OWNER_PASSWORD,public=False):
  code,h,d=self.req('/api/auth/login',{'username':user,'password':password},public=public);self.assertEqual(code,200,d);return h['Set-Cookie'].split(';')[0]
 def test_public_origin_has_login_and_secure_cookie(self):
  self.assertEqual(self.req('/api/state',public=True)[0],401)
  cookie=self.login(public=True);self.assertTrue(cookie.startswith('__Host-jiefolio_session='));self.assertEqual(self.req('/api/state',cookie=cookie,public=True)[0],200)
  self.assertEqual(self.req('/api/access',cookie=cookie,public=True)[2]['mode'],'proxy')
 def test_registered_user_cannot_read_modify_or_export_admin_data(self):
  code,h,d=self.req('/api/auth/register',{'username':'isolation-user','password':PASSWORD,'role':'admin','user_id':self.server.auth.primary_id()});self.assertEqual(code,200,d)
  cookie=h['Set-Cookie'].split(';')[0];own=self.req('/api/state',cookie=cookie)[2]
  self.assertEqual(own['total'],0);self.assertEqual(own['positions'],[])
  status=self.req('/api/auth/status',cookie=cookie)[2];self.assertEqual(status['role'],'user')
  self.assertEqual(self.req('/api/auth/admin/users',{},cookie)[0],403)
  admin=self.login();original=self.req('/api/state',cookie=admin)[2];position=original['positions'][0]
  self.assertAlmostEqual(original['total'],14881.6785,places=6)
  self.assertNotEqual(self.req('/api/positions/'+position['id'],{'action':'remove'},cookie)[0],200)
  self.assertEqual(self.req('/api/state?user_id='+self.server.auth.primary_id(),cookie=cookie)[2]['total'],0)
  self.assertEqual(self.req('/api/state',cookie=admin)[2]['total'],original['total'])
  exported=self.req('/api/export',cookie=cookie)[2]['data'];self.assertEqual(exported['positions'],[]);self.assertEqual(exported['monthly_archives'],[])
 def test_admin_users_api_and_registration_toggle(self):
  cookie=self.login();code,_,d=self.req('/api/auth/admin/users',{},cookie);self.assertEqual(code,200);self.assertNotIn('password_hash',str(d));self.assertNotIn('salt',str(d))
  self.assertEqual(self.req('/api/auth/admin/registration',{'enabled':False},cookie)[0],200)
  try:self.assertEqual(self.req('/api/auth/register',{'username':'closed-registration','password':PASSWORD})[0],403)
  finally:self.req('/api/auth/admin/registration',{'enabled':True},cookie)
 def test_monthly_archive_requires_complete_collection(self):
  admin=self.login();code,_,body=self.req('/api/monthly/archive',{'confirmed':True},admin)
  self.assertNotEqual(code,200);self.assertIn('尚未完成',body['error'])
  self.req('/api/auth/register',{'username':'collection-isolated','password':PASSWORD})
  user=self.login('collection-isolated',PASSWORD)
  collection=self.req('/api/collection',cookie=user)[2]
  self.assertEqual(collection['accounts'],[]);self.assertEqual(collection['baseline']['source'],'首次建账')
  self.assertFalse(collection['ready'])
 def test_remote_setup_cannot_replace_admin(self):
  self.assertEqual(self.req('/api/auth/setup',{'username':'attacker','password':PASSWORD},public=True)[0],403)

def headers(**kwargs):
 m=Message()
 for k,v in kwargs.items():m[k.replace('_','-')]=v
 return m

class PublicOriginTests(unittest.TestCase):
 def test_exact_https_origin_and_no_cross_origin_write(self):
  self.assertEqual(validate_public_origin(ORIGIN),ORIGIN)
  self.assertTrue(authorize(headers(Host=ORIGIN.split('://')[1]),public_origin=ORIGIN)[0])
  self.assertFalse(authorize(headers(Host='192.0.2.1',Origin='https://evil.example.invalid',X_Asset_App='1'),write=True,public_origin=ORIGIN)[0])
  for s in ('http://192.0.2.1','https://192.0.2.1/path','https' + chr(58) + '//user' + chr(64) + '192.0.2.1','https://192.0.2.1?x=1'):
   with self.assertRaises(ValueError):validate_public_origin(s)
