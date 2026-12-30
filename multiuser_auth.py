"""Multi-user identities and isolated ledgers; no tenant is selected from request input."""
import argparse
import getpass
import hashlib
import hmac
import json
import re
import secrets
import threading
import uuid
from pathlib import Path
from personal_auth import PersonalAuth,AuthError,password_hash,validate_password,validate_username,ABSOLUTE_SECONDS,IDLE_SECONDS

class MultiUserAuth(PersonalAuth):
    def __init__(self,path,clock=None):
        super().__init__(path,**({"clock":clock} if clock else {}))
        with self.db() as db:
            db.executescript("""
             CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY,username TEXT NOT NULL UNIQUE COLLATE NOCASE,salt TEXT NOT NULL,password_hash TEXT NOT NULL,role TEXT NOT NULL CHECK(role IN ('admin','user')),active INTEGER NOT NULL DEFAULT 1,created_at REAL NOT NULL,changed_at REAL NOT NULL);
             CREATE TABLE IF NOT EXISTS user_sessions(token_hash TEXT PRIMARY KEY,user_id TEXT NOT NULL,origin TEXT NOT NULL,created_at REAL NOT NULL,last_seen REAL NOT NULL,expires_at REAL NOT NULL);
             CREATE TABLE IF NOT EXISTS user_limits(key TEXT PRIMARY KEY,failures INTEGER NOT NULL,window_start REAL NOT NULL,blocked_until REAL NOT NULL);
             CREATE TABLE IF NOT EXISTS auth_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
             CREATE TABLE IF NOT EXISTS invite_codes(
                id TEXT PRIMARY KEY, code_hash TEXT NOT NULL UNIQUE, code_hint TEXT NOT NULL,
                note TEXT NOT NULL, created_by TEXT NOT NULL, created_at REAL NOT NULL,
                expires_at REAL NOT NULL, used_by TEXT, used_at REAL, revoked_at REAL);
            """)
            # Upgrade a previously configured single-owner account without changing its password.
            row=db.execute('SELECT * FROM owner WHERE id=1').fetchone()
            if row and not db.execute('SELECT 1 FROM users').fetchone():
                ident=uuid.uuid4().hex;t=self.clock()
                db.execute('INSERT INTO users VALUES(?,?,?,?,?,1,?,?)',(ident,row['username'].lower(),row['salt'],row['password_hash'],'admin',t,t))
                db.execute('INSERT OR REPLACE INTO auth_meta VALUES("primary_user_id",?)',(ident,))
                db.execute('DELETE FROM sessions')
    def initialized(self):
        with self.db() as db:return bool(db.execute('SELECT 1 FROM users').fetchone())
    def has_multiple_users(self):
        # A tab can outlive an account being disabled.
        with self.db() as db:return db.execute('SELECT 1 FROM users LIMIT 1 OFFSET 1').fetchone() is not None
    def primary_id(self):
        with self.db() as db:
            r=db.execute('SELECT value FROM auth_meta WHERE key="primary_user_id"').fetchone()
            return r[0] if r else None
    def registration_enabled(self):
        with self.db() as db:return self._registration_enabled(db)
    @staticmethod
    def _registration_enabled(db):
        r=db.execute('SELECT value FROM auth_meta WHERE key="registration_enabled"').fetchone()
        return bool(r and r[0]=='true' and db.execute('SELECT 1 FROM users').fetchone())
    def has_invites(self):
        with self.db() as db:
            return bool(db.execute("SELECT 1 FROM invite_codes WHERE used_at IS NULL AND revoked_at IS NULL AND expires_at>? LIMIT 1",(self.clock(),)).fetchone())
    def setup(self,username,password):
        return self.provision_primary(username,validate_password(password))
    def provision_primary(self,username,password):
        username=validate_username(username).lower()
        password=validate_password(password)
        with self.lock,self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM users').fetchone():raise AuthError('管理员已存在，未覆盖账号或密码',409)
            ident=uuid.uuid4().hex;salt=secrets.token_hex(16);t=self.clock()
            db.execute('INSERT INTO users VALUES(?,?,?,?,?,1,?,?)',(ident,username,salt,password_hash(password,salt),'admin',t,t))
            db.execute('INSERT INTO auth_meta VALUES("primary_user_id",?)',(ident,))
            return ident
    @staticmethod
    def _key(username):return hashlib.sha256(str(username).lower().encode()).hexdigest()
    def _check(self,db,key):
        r=db.execute('SELECT * FROM user_limits WHERE key=?',(key,)).fetchone();t=self.clock()
        if r and r['blocked_until']>t:raise AuthError('尝试次数较多，请稍后再试',429,max(1,int(r['blocked_until']-t)+1))
    def _fail(self,db,key,threshold=5,window=900):
        t=self.clock();r=db.execute('SELECT * FROM user_limits WHERE key=?',(key,)).fetchone()
        n=r['failures']+1 if r and t-r['window_start']<window else 1
        start=r['window_start'] if r and t-r['window_start']<window else t
        block=min(900,60*2**min(max(n-threshold,0),4)) if n>=threshold else 0
        db.execute('INSERT OR REPLACE INTO user_limits VALUES(?,?,?,?)',(key,n,start,t+block))
    def _insert_user(self,db,username,password):
        username=validate_username(username).lower()
        password=validate_password(password)
        if db.execute('SELECT 1 FROM users WHERE username=? COLLATE NOCASE',(username,)).fetchone():
            raise AuthError('此账号已被使用',409)
        ident=uuid.uuid4().hex
        salt=secrets.token_hex(16)
        t=self.clock()
        db.execute('INSERT INTO users VALUES(?,?,?,?,?,1,?,?)',(ident,username,salt,password_hash(password,salt),'user',t,t))
        return dict(id=ident,username=username,role='user',active=1,created_at=t)

    def register(self,username,password,invite_code=None):
        with self.lock,self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            invite=None
            if not self._registration_enabled(db):
                if invite_code is None or (isinstance(invite_code,str) and not invite_code.strip()):
                    raise AuthError('当前未开放注册',403)
                self._check(db,'invite')
                code=invite_code.strip() if isinstance(invite_code,str) else ''
                code_hash=self.digest(code.upper()) if code.isascii() else ''
                invite=db.execute('''SELECT id FROM invite_codes WHERE code_hash=? AND used_at IS NULL
                                     AND revoked_at IS NULL AND expires_at>?''',(code_hash,self.clock())).fetchone()
                if not invite:
                    self._fail(db,'invite')
                    db.commit()  # Preserve failed attempts across the AuthError rollback.
                    raise AuthError('邀请码无效或已失效',403)
            self._check(db,'registration')
            user=self._insert_user(db,username,password)
            if invite:
                db.execute('UPDATE invite_codes SET used_by=?,used_at=? WHERE id=?',
                           (user['id'],user['created_at'],invite['id']))
            self._fail(db,'registration',threshold=10,window=3600)
            return user['id']

    def create_user(self,token,origin,username,password):
        self.require_admin(token,origin)
        with self.lock,self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            return self._insert_user(db,username,password)

    def create_invite(self,token,origin,note='',expires_days=7):
        admin=self.require_admin(token,origin)
        if not isinstance(note,str) or len(note)>60:raise AuthError('备注最多60个字符')
        if type(expires_days) is not int or not 1<=expires_days<=30:raise AuthError('有效期请使用1至30的整数天数')
        alphabet='ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
        groups=[''.join(secrets.choice(alphabet) for _ in range(4)) for _ in range(5)]
        code='JF-'+'-'.join(groups)
        hint='JF-'+groups[0]+'-…'
        ident=uuid.uuid4().hex
        note=note.strip()
        created=self.clock()
        expires=created+expires_days*86400
        with self.lock,self.db() as db:
            db.execute('''INSERT INTO invite_codes(id,code_hash,code_hint,note,created_by,created_at,expires_at)
                          VALUES(?,?,?,?,?,?,?)''',(ident,self.digest(code),hint,note,admin['id'],created,expires))
        return dict(id=ident,code=code,code_hint=hint,note=note,created_at=created,expires_at=expires)

    def list_invites(self,token,origin):
        self.require_admin(token,origin)
        # Keep every revocable code accessible even after it leaves recent history.
        with self.db() as db:
            rows=db.execute('''
                SELECT i.id,i.code_hint,i.note,i.created_at,i.expires_at,u.username AS used_username,i.used_at,
                       CASE WHEN i.used_at IS NOT NULL THEN 'used'
                            WHEN i.revoked_at IS NOT NULL THEN 'revoked'
                            WHEN i.expires_at<=:now THEN 'expired' ELSE 'active' END AS status
                FROM invite_codes i LEFT JOIN users u ON u.id=i.used_by
                WHERE i.rowid IN (SELECT rowid FROM invite_codes ORDER BY rowid DESC LIMIT 100)
                   OR (i.used_at IS NULL AND i.revoked_at IS NULL AND i.expires_at>:now)
                ORDER BY i.rowid DESC''',{'now':self.clock()})
            return [dict(r) for r in rows]

    def revoke_invite(self,token,origin,invite_id):
        self.require_admin(token,origin)
        if not isinstance(invite_id,str) or not invite_id:raise AuthError('邀请码记录无效')
        with self.lock,self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            t=self.clock()
            changed=db.execute('''UPDATE invite_codes SET revoked_at=? WHERE id=? AND used_at IS NULL
                                  AND revoked_at IS NULL AND expires_at>?''',(t,invite_id,t))
            if not changed.rowcount:raise AuthError('邀请码不存在或已失效',409)

    def login(self,username,password,origin,previous=''):
        if not isinstance(username,str) or not isinstance(password,str) or len(username)>80 or len(password)>128:raise AuthError('账号或密码不正确',401)
        key=self._key(username)
        with self.lock,self.db() as db:
            db.execute('BEGIN IMMEDIATE');self._check(db,key);self._check(db,'global-login')
            row=db.execute('SELECT * FROM users WHERE username=? COLLATE NOCASE',(username,)).fetchone()
            if not self._matches(row,username.lower(),password) or not row['active']:
                self._fail(db,key);self._fail(db,'global-login',threshold=100);db.commit();raise AuthError('账号或密码不正确',401)
            db.execute('DELETE FROM user_limits WHERE key=?',(key,))
            if previous:db.execute('DELETE FROM user_sessions WHERE token_hash=?',(self.digest(previous),))
            t=self.clock();db.execute('DELETE FROM user_sessions WHERE expires_at<=? OR last_seen<=?',(t,t-IDLE_SECONDS))
            token=secrets.token_urlsafe(32)
            db.execute('INSERT INTO user_sessions VALUES(?,?,?,?,?,?)',(self.digest(token),row['id'],origin,t,t,t+ABSOLUTE_SECONDS))
            db.execute('DELETE FROM user_sessions WHERE user_id=? AND token_hash NOT IN (SELECT token_hash FROM user_sessions WHERE user_id=? ORDER BY created_at DESC LIMIT 10)',(row['id'],row['id']))
            return token
    def principal(self,token,origin,*,touch=True):
        if not token:return None
        with self.lock,self.db() as db:
            r=db.execute('SELECT s.*,u.username,u.role,u.active FROM user_sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=? AND s.origin=?',(self.digest(token),origin)).fetchone();t=self.clock()
            if not r:return None
            if not r['active'] or r['expires_at']<=t or r['last_seen']+IDLE_SECONDS<=t:
                if touch:db.execute('DELETE FROM user_sessions WHERE token_hash=?',(self.digest(token),))
                return None
            if touch:db.execute('UPDATE user_sessions SET last_seen=? WHERE token_hash=?',(t,self.digest(token)))
            return {'id':r['user_id'],'username':r['username'],'role':r['role']}
    def user(self,token,origin):
        p=self.principal(token,origin);return p['username'] if p else None
    def logout(self,token):
        with self.lock,self.db() as db:db.execute('DELETE FROM user_sessions WHERE token_hash=?',(self.digest(token),))
    def change(self,token,origin,current,new_password):
        new_password=validate_password(new_password);p=self.principal(token,origin)
        if not p:raise AuthError('请重新登录',401)
        if not isinstance(current,str) or len(current)>128:raise AuthError('当前密码不正确',401)
        key=self._key(p['username'])
        with self.lock,self.db() as db:
            db.execute('BEGIN IMMEDIATE');self._check(db,key)
            row=db.execute('SELECT * FROM users WHERE id=?',(p['id'],)).fetchone()
            if not self._matches(row,p['username'],current):
                self._fail(db,key);db.commit();raise AuthError('当前密码不正确',401)
            salt=secrets.token_hex(16);db.execute('UPDATE users SET salt=?,password_hash=?,changed_at=? WHERE id=?',(salt,password_hash(new_password,salt),self.clock(),p['id']))
            db.execute('DELETE FROM user_sessions WHERE user_id=?',(p['id'],));db.execute('DELETE FROM user_limits WHERE key=?',(key,))
    def reset(self,password,username=None):
        password=validate_password(password)
        with self.lock,self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT id,username FROM users WHERE username=? COLLATE NOCASE',(username,)).fetchone() if username else db.execute('SELECT id,username FROM users WHERE id=?',(self.primary_id(),)).fetchone()
            if not row:raise AuthError('账号不存在')
            salt=secrets.token_hex(16);db.execute('UPDATE users SET salt=?,password_hash=?,changed_at=? WHERE id=?',(salt,password_hash(password,salt),self.clock(),row['id']))
            db.execute('DELETE FROM user_sessions WHERE user_id=?',(row['id'],));db.execute('DELETE FROM user_limits WHERE key=?',(self._key(row['username']),))
    def require_admin(self,token,origin):
        p=self.principal(token,origin)
        if not p:raise AuthError('请重新登录',401)
        if p['role']!='admin':raise AuthError('仅管理员可管理用户',403)
        return p
    def list_users(self,token,origin):
        self.require_admin(token,origin)
        with self.db() as db:return [dict(r) for r in db.execute('SELECT id,username,role,active,created_at FROM users ORDER BY created_at')]
    def set_registration(self,token,origin,enabled):
        self.require_admin(token,origin)
        if not isinstance(enabled,bool):raise AuthError('注册开关无效')
        with self.lock,self.db() as db:db.execute('INSERT OR REPLACE INTO auth_meta VALUES("registration_enabled",?)',('true' if enabled else 'false',))
    def set_active(self,token,origin,user_id,active):
        p=self.require_admin(token,origin)
        if not isinstance(active,bool):raise AuthError('用户状态无效')
        if user_id==p['id'] or user_id==self.primary_id():raise AuthError('不能停用主管理员',403)
        with self.lock,self.db() as db:
            if not db.execute('SELECT 1 FROM users WHERE id=?',(user_id,)).fetchone():raise AuthError('用户不存在',404)
            db.execute('UPDATE users SET active=? WHERE id=?',(int(active),user_id))
            db.execute('DELETE FROM user_sessions WHERE user_id=?',(user_id,))

class TenantRegistry:
    def __init__(self,auth,primary_store,start_background=None):
        self.auth=auth;self.primary_store=primary_store;self.start_background=start_background;self.lock=threading.RLock();self.stores={}
        # Personal Portfolio is available only to the owner of the original ledger.
        primary_store.snaptrade_owner = lambda: auth.primary_id() if self.is_active(primary_store) else None
        self._background_started=set();self.startup_errors={}
    def _path(self,ident):
        return self.primary_store.path.parent/'users'/ident/'assets.sqlite3'
    def _active(self,ident):
        with self.auth.db() as db:
            row=db.execute('SELECT active FROM users WHERE id=?',(ident,)).fetchone()
        return bool(row and row['active'])
    def is_active(self,store):
        """Live background gate; disabling an account also pauses its next job."""
        if store is self.primary_store:
            ident=self.auth.primary_id()
            return self._active(ident) if ident else True
        with self.lock:
            ident=next((key for key,value in self.stores.items() if value is store),None)
        return bool(ident and self._active(ident))
    def _start_background(self,ident,store):
        if self.start_background and ident not in self._background_started:
            self._background_started.add(ident)
            try:self.start_background(store)
            except Exception:
                self._background_started.discard(ident)
                raise
    def _for_user(self,principal,existing_only=False,*,read_only=False):
        ident=principal.get('id') if isinstance(principal,dict) else None
        if not isinstance(ident,str) or not re.fullmatch(r'[a-f0-9]{32}',ident):raise AuthError('账本身份无效',403)
        if not self._active(ident):raise AuthError('用户不存在或已停用',403)
        if ident==self.auth.primary_id():return self.primary_store
        with self.lock:
            if read_only:
                # A simulation must never initialize, migrate or schedule a ledger.
                if ident not in self.stores:raise AuthError('请先打开账本再模拟',409)
                return self.stores[ident]
            if ident not in self.stores:
                from app import Store,today
                path=self._path(ident)
                if path.is_symlink() or path.parent.is_symlink() or path.parent.parent.is_symlink():
                    raise AuthError('账本路径无效',403)
                exists=path.is_file()
                if existing_only and not exists:return None
                store=Store(path,seed=False)
                store.allow_local_broker=False
                if not exists:
                    with store.db() as db:
                        store.put_setting(db,'initialized',True)
                        store.put_setting(db,'baseline_date',today())
                        db.execute('INSERT OR IGNORE INTO fx VALUES(?,?,?,?,?)',('CNY',1,today(),'人民币基准',''))
                self.stores[ident]=store
                store.background_allowed=lambda:self.is_active(store)
            store=self.stores[ident]
            self._start_background(ident,store)
            return store
    def for_user(self,principal,*,read_only=False):
        return self._for_user(principal,read_only=read_only)
    def startup_existing(self):
        """Resume existing active secondary ledgers without any login request.

        The application already owns the primary ledger's worker. Never create
        a ledger for an unused registration, nor restore disabled users.
        """
        with self.auth.db() as db:
            users=[dict(row) for row in db.execute('SELECT id,username,role FROM users WHERE active=1 ORDER BY id')]
        primary=self.auth.primary_id();restored=[];errors={}
        for principal in users:
            ident=principal['id']
            if ident==primary or not self._path(ident).is_file():continue
            try:
                store=self._for_user(principal,existing_only=True)
                if store is not None:restored.append(store)
            except Exception as exc:
                # One damaged ledger or failed worker launch must not prevent
                # the other active users from receiving their daily updates.
                errors[ident]=type(exc).__name__
        self.startup_errors=errors
        return restored
