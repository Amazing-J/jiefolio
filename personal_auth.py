"""Single-owner password authentication; credentials are separate from financial exports."""
import argparse
import getpass
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from http.cookies import SimpleCookie, CookieError
from pathlib import Path

COOKIE_LOCAL="jiefolio_session"
COOKIE_SECURE="__Host-jiefolio_session"
ABSOLUTE_SECONDS=12*3600
IDLE_SECONDS=2*3600
N,R,P=32768,8,3

class AuthError(Exception):
    def __init__(self,message,status=400,retry=0):
        super().__init__(message);self.status=status;self.retry=retry

def password_hash(password,salt):
    return hashlib.scrypt(password.encode("utf-8"),salt=bytes.fromhex(salt),n=N,r=R,p=P,maxmem=128*1024*1024,dklen=32).hex()

def validate_password(value):
    if not isinstance(value,str) or not 12<=len(value)<=128:raise AuthError("密码请使用12至128个字符，可使用长口令")
    return value

def validate_username(value):
    if not isinstance(value,str) or not re.fullmatch(r"[A-Za-z0-9_.@-]{3,80}",value):raise AuthError("账号请用3至80位字母、数字或 _ . @ -")
    return value

def cookie_name(origin):return COOKIE_SECURE if origin.startswith("https://") else COOKIE_LOCAL

def session_token(headers,origin):
    try:
        values=headers.get_all("Cookie",[]) if hasattr(headers,"get_all") else [headers.get("Cookie","")]
        if len(values)!=1:return ""
        raw=values[0];name=cookie_name(origin)
        # Duplicate session cookies are ambiguous; reject instead of selecting one.
        if sum(part.strip().startswith(name+"=") for part in raw.split(";"))!=1:return ""
        c=SimpleCookie();c.load(raw);value=c[name].value if name in c else ""
        return value if re.fullmatch(r"[A-Za-z0-9_-]{43}",value) else ""
    except (CookieError,ValueError):return ""

def set_cookie(origin,token="",clear=False):
    value=f"{cookie_name(origin)}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={0 if clear else ABSOLUTE_SECONDS}"
    if origin.startswith("https://"):value+="; Secure"
    return value

class PersonalAuth:
    def __init__(self,path,clock=time.time):
        from storage import private_file
        self.path=private_file(path);self.clock=clock;self.lock=threading.RLock()
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS owner(id INTEGER PRIMARY KEY CHECK(id=1),username TEXT NOT NULL,salt TEXT NOT NULL,password_hash TEXT NOT NULL,changed_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY,origin TEXT NOT NULL,created_at REAL NOT NULL,last_seen REAL NOT NULL,expires_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS login_limit(id INTEGER PRIMARY KEY CHECK(id=1),failures INTEGER NOT NULL,window_start REAL NOT NULL,blocked_until REAL NOT NULL);
            """)
    @contextmanager
    def db(self):
        db=sqlite3.connect(self.path,timeout=15);db.row_factory=sqlite3.Row
        try:
            with db:yield db
        finally:db.close()
    def initialized(self):
        with self.db() as db:return bool(db.execute("SELECT 1 FROM owner WHERE id=1").fetchone())
    def setup(self,username,password):
        username=validate_username(username);password=validate_password(password)
        with self.lock,self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM owner").fetchone():raise AuthError("个人账号已设置，请直接登录",409)
            salt=secrets.token_hex(16)
            db.execute("INSERT INTO owner VALUES(1,?,?,?,?)",(username,salt,password_hash(password,salt),self.clock()))
    def _limit(self,db):
        t=self.clock();r=db.execute("SELECT * FROM login_limit WHERE id=1").fetchone()
        if r and r["blocked_until"]>t:raise AuthError("尝试次数较多，请稍后再试",429,max(1,int(r["blocked_until"]-t)+1))
        return r
    def _failure(self,db):
        t=self.clock();r=db.execute("SELECT * FROM login_limit WHERE id=1").fetchone()
        count=r["failures"]+1 if r and t-r["window_start"]<900 else 1
        start=r["window_start"] if r and t-r["window_start"]<900 else t
        cooldown=min(900,60*2**min(max(count-5,0),4)) if count>=5 else 0
        db.execute("INSERT OR REPLACE INTO login_limit VALUES(1,?,?,?)",(count,start,t+cooldown))
    @staticmethod
    def _matches(row,username,password):
        salt=row["salt"] if row else "00"*16
        actual=password_hash(password,salt)
        expected=row["password_hash"] if row else "0"*64
        matched=hmac.compare_digest(actual,expected)
        return bool(row) and hmac.compare_digest(username.encode(),row["username"].encode()) and matched
    def login(self,username,password,origin,previous=""):
        # Bound input before expensive hashing, and serialize attempts for one owner.
        if not isinstance(username,str) or not isinstance(password,str) or len(username)>80 or len(password)>128:
            raise AuthError("账号或密码不正确",401)
        with self.lock,self.db() as db:
            db.execute("BEGIN IMMEDIATE");self._limit(db)
            row=db.execute("SELECT * FROM owner WHERE id=1").fetchone()
            if not self._matches(row,username,password):
                self._failure(db);db.commit();raise AuthError("账号或密码不正确",401)
            db.execute("DELETE FROM login_limit")
            if previous:db.execute("DELETE FROM sessions WHERE token_hash=?",(self.digest(previous),))
            t=self.clock();db.execute("DELETE FROM sessions WHERE expires_at<=? OR last_seen<=?",(t,t-IDLE_SECONDS))
            token=secrets.token_urlsafe(32)
            db.execute("INSERT INTO sessions VALUES(?,?,?,?,?)",(self.digest(token),origin,t,t,t+ABSOLUTE_SECONDS))
            db.execute("DELETE FROM sessions WHERE token_hash NOT IN (SELECT token_hash FROM sessions ORDER BY created_at DESC LIMIT 10)")
            return token
    @staticmethod
    def digest(token):return hashlib.sha256(token.encode()).hexdigest()
    def user(self,token,origin):
        if not token:return None
        with self.lock,self.db() as db:
            r=db.execute("SELECT * FROM sessions WHERE token_hash=? AND origin=?",(self.digest(token),origin)).fetchone();t=self.clock()
            if not r:return None
            if r["expires_at"]<=t or r["last_seen"]+IDLE_SECONDS<=t:
                db.execute("DELETE FROM sessions WHERE token_hash=?",(self.digest(token),));return None
            db.execute("UPDATE sessions SET last_seen=? WHERE token_hash=?",(t,self.digest(token)))
            owner=db.execute("SELECT username FROM owner WHERE id=1").fetchone()
            return owner["username"] if owner else None
    def logout(self,token):
        with self.lock,self.db() as db:db.execute("DELETE FROM sessions WHERE token_hash=?",(self.digest(token),))
    def change(self,token,origin,current,new_password):
        new_password=validate_password(new_password)
        if not isinstance(current,str) or len(current)>128:raise AuthError("当前密码不正确",401)
        with self.lock,self.db() as db:
            db.execute("BEGIN IMMEDIATE");self._limit(db)
            session=db.execute("SELECT * FROM sessions WHERE token_hash=? AND origin=?",(self.digest(token),origin)).fetchone();t=self.clock()
            if not session or session["expires_at"]<=t or session["last_seen"]+IDLE_SECONDS<=t:raise AuthError("请重新登录",401)
            row=db.execute("SELECT * FROM owner WHERE id=1").fetchone()
            if not self._matches(row,row["username"],current):
                self._failure(db);db.commit();raise AuthError("当前密码不正确",401)
            salt=secrets.token_hex(16);db.execute("UPDATE owner SET salt=?,password_hash=?,changed_at=? WHERE id=1",(salt,password_hash(new_password,salt),t))
            db.execute("DELETE FROM sessions");db.execute("DELETE FROM login_limit")
    def reset(self,password):
        password=validate_password(password)
        with self.lock,self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM owner").fetchone():raise AuthError("请先设置个人账号")
            salt=secrets.token_hex(16);db.execute("UPDATE owner SET salt=?,password_hash=?,changed_at=? WHERE id=1",(salt,password_hash(password,salt),self.clock()))
            db.execute("DELETE FROM sessions");db.execute("DELETE FROM login_limit")
