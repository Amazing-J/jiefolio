"""Invitation lifecycle, synthetic accounts and local HTTP authorization only."""
import secrets
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest

from app import Handler, Store, ThreadingHTTPServer, _start_background_job
from multiuser_auth import MultiUserAuth, TenantRegistry
from personal_auth import AuthError, cookie_name

PASSWORD = secrets.token_urlsafe(24)

ORIGIN = 'http://127.0.0.1:8080'


class InviteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = 1000000
        self.auth = MultiUserAuth(self.root/'auth.sqlite3', clock=lambda: self.now)
        self.owner = self.auth.provision_primary('owner', PASSWORD)
        self.token = self.auth.login('owner', PASSWORD, ORIGIN)
        self.auth.set_registration(self.token, ORIGIN, False)

    def rejected(self, status, fn, *args):
        with self.assertRaises(AuthError) as error:
            fn(*args)
        self.assertEqual(error.exception.status, status)
        return error.exception

    def test_closed_and_public_registration_and_failed_creation(self):
        error = self.rejected(403, self.auth.register, 'alice', PASSWORD)
        self.assertEqual(str(error), '当前未开放注册')
        invite = self.auth.create_invite(self.token, ORIGIN, '  synthetic  ')
        self.assertEqual(invite['expires_at'], self.now + 7*86400)
        self.assertEqual(invite['note'], 'synthetic')
        code = invite['code']
        with self.auth.db() as db:
            row = dict(db.execute('SELECT * FROM invite_codes').fetchone())
        self.assertEqual(row['code_hash'], self.auth.digest(code))
        self.assertEqual(row['created_by'], self.owner)
        self.assertNotIn(code, str(row))
        self.assertNotIn(code.encode(), self.auth.path.read_bytes())
        self.auth.set_registration(self.token, ORIGIN, True)
        self.auth.register('public', PASSWORD, code)
        self.auth.set_registration(self.token, ORIGIN, False)
        self.rejected(409, self.auth.register, 'PUBLIC', PASSWORD, code)
        self.rejected(400, self.auth.register, 'alice', 'short', code)
        uid = self.auth.register('Alice', PASSWORD, '  ' + code.lower() + ' ')
        self.assertEqual(self.auth.principal(self.auth.login('alice', PASSWORD, ORIGIN), ORIGIN),
                         dict(id=uid, username='alice', role='user'))
        self.rejected(403, self.auth.register, 'bob', PASSWORD, code)
        self.rejected(409, self.auth.revoke_invite, self.token, ORIGIN, invite['id'])
        listing, = self.auth.list_invites(self.token, ORIGIN)
        self.assertNotIn(code, str(listing))
        self.assertNotIn('code_hash', listing)
        self.assertEqual((listing['status'], listing['used_username'], listing['used_at']), ('used', 'alice', self.now))

    def test_independent_managers_cannot_spend_one_invite_twice(self):
        code = self.auth.create_invite(self.token, ORIGIN)['code']
        other = MultiUserAuth(self.auth.path, clock=lambda: self.now)
        ready = threading.Barrier(2, timeout=10)

        def register(auth, name):
            ready.wait()
            try:
                auth.register(name, PASSWORD, code)
                return 200
            except AuthError as exc:
                return exc.status

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(register, [self.auth, other], ['first', 'second']))
        self.assertCountEqual(results, [200, 403])
        with self.auth.db() as db:
            users = db.execute("SELECT id FROM users WHERE role='user'").fetchall()
            self.assertEqual(len(users), 1)
            self.assertEqual(db.execute('SELECT used_by FROM invite_codes').fetchone()[0], users[0][0])

    def test_invalid_revoked_and_expired_attempts_persist_and_throttle(self):
        revoked = self.auth.create_invite(self.token, ORIGIN)
        self.auth.revoke_invite(self.token, ORIGIN, revoked['id'])
        expired = self.auth.create_invite(self.token, ORIGIN, expires_days=1)
        self.now += 86400
        self.token = self.auth.login('owner', PASSWORD, ORIGIN)
        self.assertEqual([r['status'] for r in self.auth.list_invites(self.token, ORIGIN)], ['expired', 'revoked'])
        valid = self.auth.create_invite(self.token, ORIGIN)['code']
        for i, code in enumerate([revoked['code'], expired['code'], 'bad', 42, {'bad': True}]):
            error = self.rejected(403, self.auth.register, 'guest'+str(i), PASSWORD, code)
            self.assertEqual(str(error), '邀请码无效或已失效')
        other = MultiUserAuth(self.auth.path, clock=lambda: self.now)
        error = self.rejected(429, other.register, 'valid', PASSWORD, valid)
        self.assertGreater(error.retry, 0)
        self.now += error.retry
        self.assertTrue(other.register('valid', PASSWORD, valid))

    def test_validate_admin_input_and_skip_disabled_tenants(self):
        for days in (0, 31, '7', 1.5, True, None):
            self.rejected(400, self.auth.create_invite, self.token, ORIGIN, '', days)
        for note in (None, '名'*61):
            self.rejected(400, self.auth.create_invite, self.token, ORIGIN, note)
        for name, pw in (('<script>', PASSWORD), ('user', 'short')):
            self.rejected(400, self.auth.create_user, self.token, ORIGIN, name, pw)
        user = self.auth.create_user(self.token, ORIGIN, 'Direct', PASSWORD)
        self.assertEqual(user, dict(id=user['id'], role='user', username='direct', active=1, created_at=self.now))
        self.rejected(409, self.auth.create_user, self.token, ORIGIN, 'DIRECT', PASSWORD)
        token = self.auth.login('direct', PASSWORD, ORIGIN)
        self.rejected(403, self.auth.list_invites, token, ORIGIN)
        owner = Store(self.root/'assets.sqlite3', seed=False)
        tenant = TenantRegistry(self.auth, owner).for_user(self.auth.principal(token, ORIGIN))
        self.auth.set_active(self.token, ORIGIN, user['id'], False)
        self.assertIsNone(self.auth.principal(token, ORIGIN))
        self.rejected(401, self.auth.login, 'direct', PASSWORD, ORIGIN)
        self.assertFalse(_start_background_job(tenant, 'test', self.fail))
        self.assertEqual(TenantRegistry(self.auth, owner).startup_existing(), [])


class InviteHTTPTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.addCleanup(self.server.server_close)
        self.origin = 'http://127.0.0.1:' + str(self.server.server_port)
        auth = self.server.auth = MultiUserAuth(root/'auth.sqlite3')
        self.owner = auth.provision_primary('owner', PASSWORD)
        token = auth.login('owner', PASSWORD, self.origin)
        auth.set_registration(token, self.origin, False)
        self.cookie = cookie_name(self.origin)+'='+token
        self.server.store = Store(root/'assets.sqlite3', seed=False)
        self.server.tenants = TenantRegistry(auth, self.server.store)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)

    def request(self, endpoint, data=None, cookie='', **headers):
        h = {'Origin': self.origin, 'X-JieFolio-App': '1', 'Content-Type': 'application/json',
             'Cookie': cookie, 'Sec-Fetch-Site': 'same-origin', **headers}
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=10)
        try:
            conn.request('GET' if data is None else 'POST', '/api/auth/'+endpoint,
                         None if data is None else json.dumps(data), h)
            res = conn.getresponse()
            return res.status, json.loads(res.read()), dict(res.getheaders())
        finally:
            conn.close()

    def test_invite_and_direct_create_are_user_only_and_admin_routes_are_guarded(self):
        _, status, _ = self.request('status')
        self.assertFalse(status['registration_enabled'])
        self.assertFalse(status['invite_registration_enabled'])
        admin = {'X-JieFolio-Viewer': self.owner}
        note = '<img src=x onerror="alert(1)">'
        code, invite, headers = self.request('admin/invites', dict(note=note), self.cookie, **admin)
        self.assertEqual(code, 200)
        self.assertEqual(headers['Cache-Control'], 'no-store')
        data = dict(username='guest', password=PASSWORD, role='admin', active=0)
        self.assertEqual(self.request('register', data)[0], 403)
        code, _, headers = self.request('register', dict(data, invite_code=invite['code']))
        self.assertEqual(code, 200)
        guest = headers['Set-Cookie'].split(';')[0]
        _, status, _ = self.request('status', cookie=guest)
        self.assertEqual(status['role'], 'user')
        data['username'] = 'direct'
        routes = [('admin/users', {}), ('admin/invites', {}), ('admin/members/create', data),
                  ('admin/invites/revoke', dict(invite_id=invite['id']))]
        for route, payload in routes:
            with self.subTest(route=route):
                self.assertEqual(self.request(route, payload)[0], 401)
                self.assertEqual(self.request(route, payload, guest, **{'X-JieFolio-Viewer': status['viewer_id']})[0], 403)
                for bad in ({'Origin': 'https://other.example.invalid'}, {'X-JieFolio-App': '0'}):
                    self.assertEqual(self.request(route, payload, self.cookie, **admin, **bad)[0], 403)
                for stale in ({}, {'X-JieFolio-Viewer': status['viewer_id']}):
                    self.assertEqual(self.request(route, payload, self.cookie, **stale)[0], 409)
        code, user, _ = self.request('admin/members/create', data, self.cookie, **admin)
        self.assertEqual(code, 200)
        self.assertEqual((user['role'], user['active']), ('user', 1))
        self.assertNotIn('password', str(user))
        _, listing, _ = self.request('admin/users', {}, self.cookie, **admin)
        self.assertEqual(listing['invites'][0]['note'], note)
        self.assertNotIn(invite['code'], str(listing))
        self.assertNotIn('code_hash', str(listing))
        _, fresh, _ = self.request('admin/invites', {}, self.cookie, **admin)
        self.assertEqual(self.request('admin/invites/revoke', dict(invite_id=fresh['id']), self.cookie, **admin)[0], 200)
        self.assertEqual(self.request('register', dict(data, invite_code=fresh['code']))[0], 403)
