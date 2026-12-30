from tests import support
"""Loopback-only HTTP, synthetic tenant sessions and fake HTTPS transport."""
from contextlib import redirect_stderr
from copy import deepcopy
from datetime import datetime, timedelta
from http.client import HTTPConnection, HTTPSConnection
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

import app
import collection_workflow
import connectors
import multiuser_auth
import personal_auth
import portfolio_tools
import schwab_integration as dual
import snaptrade_portfolio as transport
import snaptrade_readonly as reader
from tests import test_snaptrade_portfolio as wire
from tests.test_snaptrade_readonly import portfolio

BASE = "/api/connections/snaptrade/"
CODE = "synthetic-code-sentinel"
TOKEN = "synthetic-access-sentinel"
REFRESH = "synthetic-refresh-sentinel"
ORIGIN = "JIEFOLIO_SNAPTRADE_ORIGIN"
READ = [wire.LINKS, wire.DETAILS, wire.POSITIONS, wire.BALANCES]
SSL_OPENER = connectors._ssl_opener


class Replies:
    def __init__(self, raw):
        self.raw, self.calls, self.grants = raw, [], []
        self.fault = None
        self.before_read = None
        self.positions_as_text = False
        self.number_wire = None
        self.timeouts = []
        self.on_tool = None

    def open(self, request, *, timeout):
        url = request.full_url
        if url == wire.REGISTER:
            return wire.Response(dict(client_id="fixture"), url, status=201)
        if url == wire.TOKEN:
            fields = parse_qs(request.data.decode())
            self.grants.append(fields["grant_type"][0])
            if self.fault == "timeout":
                raise TimeoutError(CODE)
            if self.fault == "error":
                return wire.Response(dict(error=CODE), url, status=500)
            return wire.Response(dict(wire.GRANT, access_token=TOKEN, refresh_token=REFRESH), url)
        assert url == transport.RESOURCE
        message = json.loads(request.data)
        method = message["method"]
        if method == "initialize":
            return wire.handshake()[0]
        if method == "notifications/initialized":
            return wire.handshake()[1]
        if method == "tools/list":
            catalog = [wire.tool(wire.POSITIONS, "accountId") if t["name"] == wire.POSITIONS else t
                       for t in wire.tools()]
            return wire.handshake(catalog=catalog)[2]
        assert method == "tools/call"
        name = message["params"]["name"]
        self.calls.append(name)
        self.timeouts.append(timeout)
        if self.on_tool:
            self.on_tool(name)
        if self.before_read and name == wire.POSITIONS:
            self.before_read()
        if self.fault:
            raise TimeoutError(TOKEN)
        data = [self.raw[wire.DETAILS]] if name == wire.ACCOUNTS else self.raw[name]
        if self.number_wire and name in (wire.POSITIONS, wire.BALANCES):
            # Insert unquoted JSON tokens directly. Going through float here
            # would erase exactly the differences the transport must protect.
            raw = re.sub(r'("(?:price|amount|units|cost_basis)": )"([^"]+)"', r'\1\2', json.dumps(data))
            if self.number_wire == "text":
                return wire.rpc(message["id"], dict(content=[dict(type="text", text=raw)]))
            response = wire.rpc(message["id"], dict(structuredContent="BOOK"), sse=self.number_wire=="sse")
            return wire.Response(response.getvalue().replace(b'"BOOK"', raw.encode()),
                                 media=response.headers["Content-Type"])
        if name == wire.POSITIONS:
            assert message["params"]["arguments"] == {"accountId": self.raw[wire.DETAILS]["id"]}
            if self.positions_as_text:
                return wire.rpc(message["id"], dict(content=[dict(type="text", text=json.dumps(data))]))
            return wire.rpc(message["id"], dict(structuredContent=data))
        return wire.rpc(message["id"], dict(structuredContent={"result":data}))


class Integration(unittest.TestCase):
    def setUp(self):
        self.at = datetime(2026, 12, 25, 1, 55, tzinfo=app.TZ)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return self.at.astimezone(tz)

        for module in (app, connectors, portfolio_tools, dual, reader):
            self.start(patch.object(module, "datetime", Clock))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.auth = multiuser_auth.MultiUserAuth(self.root/"auth.db")
        owner = self.auth.provision_primary("fixture", support.PASSWORD)
        support.open_registration(self.auth)
        self.user = dict(id=owner, username="fixture", role="admin")
        self.server = app.ThreadingHTTPServer(("127.0.0.1",0),app.Handler)
        self.server.auth = self.auth
        self.origin = "http://127.0.0.1:" + str(self.server.server_port)
        self.start(patch.object(dual, "PRIMARY_ORIGIN", self.origin))
        self.start(patch.dict(os.environ, {ORIGIN:self.origin}))
        self.cookie = self.session(owner)
        self.restart()
        with self.store.db() as db:
            db.executemany("INSERT INTO fx VALUES(?,?,?,'synthetic','')",
                           [(curr,rate,app.today()) for curr,rate in (("CNY",1),("USD",7))])
            self.aid = self.store.account(db,"嘉信测试","USD")
        with self.store.db() as db:
            self.store.put_setting(db,'legacy_binding_tos',dict(account_id=self.aid,client_account_id='123',device_id='fixture',enabled=True))
            db.execute("INSERT INTO account_links VALUES('tos','123',?,1,'historical')",(self.aid,))
        self.raw = portfolio()
        self.replies = Replies(self.raw)
        self.start(patch("connectors._ssl_opener",return_value=self.replies))
        self.at = self.at.replace(hour=9,minute=5)
        self.stamp(self.at.replace(hour=2,minute=5))
        threading.Thread(target=self.server.serve_forever,kwargs=dict(poll_interval=.02),daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def start(self, mock):
        self.addCleanup(mock.stop)
        return mock.start()

    def restart(self):
        self.store = self.server.store = app.Store(self.root/"ledger.db", seed=False)
        self.server.tenants = multiuser_auth.TenantRegistry(self.auth,self.store)

    def session(self, uid):
        token = secrets.token_urlsafe(32)
        at = time.time()
        with self.auth.db() as db:
            db.execute("INSERT INTO user_sessions VALUES(?,?,?,?,?,?)",
                       (self.auth.digest(token),uid,self.origin,at,at,at+3600))
        return personal_auth.set_cookie(self.origin, token).split(";")[0]

    def stamp(self, at, seconds=0):
        self.raw[wire.POSITIONS]["data_freshness"]["as_of"] = at.isoformat()
        self.raw[wire.BALANCES]["data_freshness"]["as_of"] = (at+timedelta(seconds=seconds)).isoformat()

    def http(self, path, body=None, status=200, cookie=None, raw=False):
        headers={"Cookie":self.cookie if cookie is None else cookie, "Origin":self.origin,
                 "Content-Type":"application/json","X-JieFolio-App":"1"}
        conn=HTTPConnection("127.0.0.1",self.server.server_port,timeout=5)
        try:
            conn.request("GET" if body is None else "POST",path,
                         None if body is None else json.dumps(body),headers)
            response=conn.getresponse()
            data=response.read().decode()
            self.assertIn(response.status,status if isinstance(status,tuple) else (status,))
            for secret in (CODE,TOKEN,REFRESH):
                self.assertNotIn(secret,data)
                self.assertNotIn(secret,str(response.getheaders()))
            if raw:
                return response,data
            return json.loads(data)
        finally:
            conn.close()

    def state(self):
        return self.http("/api/connections")["snaptrade"]

    def begin(self):
        result=self.http(BASE+"start",{})
        state=parse_qs(urlsplit(result["url"]).query)["state"][0]
        return dict(callback_url=result["redirect_uri"]+"?"+urlencode(dict(code=CODE,state=state,iss=wire.ISSUER)))

    def authorize(self):
        self.assertEqual(self.http(BASE+"finish",self.begin()),dict(ok=True))

    def action(self, action, status=200, **data):
        return self.http(BASE+action,dict(version=self.state()["version"],account_id=self.aid,**data),status)

    def preview(self):
        option=self.action("discover")["choices"][0]
        return self.action("preview",choice=option["key"])

    def bind(self, enable=True):
        self.authorize()
        preview=self.preview()
        self.action("bind",confirmed=True,ticket=preview["ticket"])
        if enable:
            self.action("enable",confirmed=True)

    def ledger(self):
        with self.store.db() as db:
            return {table:[tuple(row) for row in db.execute("SELECT * FROM "+table)]
                    for table in ("accounts","positions","account_links","position_links","ledger",
                                  "external_snapshots","snapshots","monthly_archives")}

    def manual(self):
        return self.http("/api/connections/fetch",dict(provider="tos"))

    def test_origin_owner_session_and_encrypted_auth(self):
        with patch.dict(os.environ,{ORIGIN:""}):
            self.assertNotIn("snaptrade",self.http("/api/connections"))
            self.http(BASE+"start",{},403)
        self.http(BASE+"start",{},401,cookie="")
        other_id=self.auth.register("other","another fixture password")
        other=self.session(other_id)
        self.assertNotIn("snaptrade",self.http("/api/connections",cookie=other))
        self.http(BASE+"start",dict(user_id=self.user["id"]),403,cookie=other)
        callback=self.begin()
        self.http(BASE+"finish",callback,400,cookie=self.session(self.user["id"]))
        self.http(BASE+"finish",callback,403,cookie=other)
        self.http(BASE+"finish",callback)
        self.http(BASE+"finish",callback,400)
        self.assertEqual(self.replies.grants,["authorization_code"])
        self.assertTrue(self.state()["authorized"])
        self.assertFalse(self.state()["bound"])
        self.assertFalse(self.state()["enabled"])
        self.http(BASE+"start",{},400)
        self.http("/api/export")
        self.http("/api/state")
        self.assertFalse((self.root/"users"/other_id/"private"/"connectors.enc").exists())
        for path in self.root.rglob("*"):
            if path.is_file():
                for secret in (CODE,TOKEN,REFRESH):
                    self.assertNotIn(secret.encode(),path.read_bytes())

    def test_concurrent_finish_only_consumed_once(self):
        callback=self.begin()
        outcomes=[]
        def finish():
            response,body=self.http(BASE+"finish",callback,(200,400),raw=True)
            outcomes.append((response.status,json.loads(body).get("ok")))
        threads=[threading.Thread(target=finish) for _ in range(2)]
        for t in threads:t.start()
        for t in threads:t.join()
        self.assertCountEqual(outcomes,[(400,None),(200,True)])
        self.assertEqual(self.replies.grants,["authorization_code"])

    def test_callback_closed_errors_logs_and_expiry(self):
        for fault in ("denied","expired","timeout","error"):
            with self.subTest(fault=fault),redirect_stderr(StringIO()) as captured:
                self.replies.fault=fault
                callback=self.begin()
                url=callback["callback_url"]
                state=parse_qs(urlsplit(url).query)["state"][0]
                response,body=self.http(url.removeprefix(self.origin),raw=True,cookie="")
                self.assertEqual(response.getheader("Cache-Control"),"no-store")
                self.assertEqual(response.getheader("Referrer-Policy"),"no-referrer")
                self.assertIsNone(response.getheader("Location"))
                self.assertNotIn(state,body)
                if fault=="denied":
                    callback["callback_url"]+="&error=access_denied"
                if fault=="expired":
                    vault=self.store.integrations.vault
                    pending=vault.read("snaptrade")["pending"]
                    vault.update("snaptrade",dict(pending=dict(pending,started_at=time.time()-601)))
                result=self.http(BASE+"finish",callback,400)
                self.assertNotIn(state,str(result))
                for secret in (CODE,state,TOKEN,REFRESH):
                    self.assertNotIn(secret,captured.getvalue())
                if fault in ("timeout","error"):
                    prior=len(self.replies.grants)
                    self.http(BASE+"finish",callback,400)
                    self.assertEqual(len(self.replies.grants),prior)
                self.assertFalse(self.state()["authorized"])

    def test_preview_distinguishes_independent_clocks(self):
        self.authorize()
        self.stamp(self.at, seconds=-1)
        preview = self.preview()
        self.assertFalse(preview["matching_clocks"])
        self.assertNotEqual(preview["positions_as_of"], preview["balances_as_of"])
        self.assertFalse(self.state()["enabled"])
        self.stamp(self.at)
        self.assertTrue(self.preview()["matching_clocks"])

    def test_positions_preview_rejects_extra_fields_without_logging_them(self):
        self.authorize()
        choice = self.action("discover")["choices"][0]["key"]
        before = self.ledger()
        body = self.raw[wire.POSITIONS]
        with patch.dict(body, PRIVATE_KEY_SENTINEL="PRIVATE_VALUE_SENTINEL"), redirect_stderr(StringIO()) as log:
            err = self.action("preview", 400, choice=choice)
        self.assertEqual(err["code"], "positions_keys")
        self.assertNotIn("ticket", err)
        self.assertIn("[snaptrade_preview] status=incomplete reason=positions_keys", log.getvalue())
        for secret in ("PRIVATE_KEY_SENTINEL", "PRIVATE_VALUE_SENTINEL", self.raw[wire.DETAILS]["id"]):
            self.assertNotIn(secret, log.getvalue() + json.dumps(err))
        self.replies.positions_as_text = True
        preview = self.action("preview", choice=choice)
        self.assertEqual((preview["total"], len(preview["positions"])), (110, 2))
        self.assertFalse(self.state()["bound"])
        self.assertEqual(self.ledger(), before)

    def test_explicit_mapping_preview_and_token_rotation(self):
        before=self.ledger()
        self.authorize()
        vault=self.store.integrations.vault
        saved=vault.read("snaptrade")
        vault.update("snaptrade",dict(credentials=dict(saved["credentials"],expires_at=time.time()-1)))
        self.action("preview",400)
        self.action("bind",400,confirmed=True,ticket="invented")
        preview=self.preview()
        self.assertEqual(self.replies.grants,["authorization_code","refresh_token"])
        self.assertEqual(self.replies.calls,[wire.LINKS,wire.ACCOUNTS,wire.LINKS,wire.DETAILS,
                                             wire.POSITIONS,wire.BALANCES])
        self.assertNotIn(self.raw[wire.DETAILS]["id"],str(preview))
        self.assertEqual(preview["total"],110)
        self.action("bind",400,confirmed=False,ticket=preview["ticket"])
        self.action("bind",confirmed=True,ticket=preview["ticket"])
        self.action("bind",400,confirmed=True,ticket=preview["ticket"])
        self.action("discover",400)
        self.assertFalse(self.state()["enabled"])
        self.assertEqual(before,self.ledger())
        self.action("enable",400,confirmed=False)
        self.action("enable",confirmed=True)
        self.assertEqual(before,self.ledger())

def setUpModule():
    import unittest
    from unittest.mock import patch
    import runtime_policy
    adapters=patch.object(runtime_policy,'_enabled',runtime_policy.LOCAL | runtime_policy.EXTERNAL)
    adapters.start()
    unittest.addModuleCleanup(adapters.stop)
