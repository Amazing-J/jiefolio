"""Synthetic Portfolio traffic only. A missed injection fails before opening a socket."""
import base64
from email.message import Message
import hashlib
import io
import json
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPSHandler, ProxyHandler, build_opener
from urllib.response import addinfourl

import connectors
import snaptrade_portfolio as st


ORIGIN = "https://ledger.example.invalid"
OWNER = "demo-user/demo-session"
RESOURCE = "https://agent.snaptrade.com/mcp/portfolio"
ISSUER = "https://api.snaptrade.com/oauth/portfolio"
REGISTER = ISSUER + "/register/"
TOKEN = "https://api.snaptrade.com/oauth/token/"
SECRET = "synthetic-private"
GRANT = dict(token_type="Bearer", access_token=SECRET, refresh_token="refresh",
             expires_in=1800, scope="read")
SAVED = dict(issuer=ISSUER, resource=RESOURCE, client_id="demo", scope="read", expires_at=2800,
             access_token=SECRET, refresh_token="refresh")
LINKS = "Connections_listBrokerageAuthorizations"
ACCOUNTS = "Connections_listConnectionAccounts"
DETAILS = "AccountInformation_getAccountDetails"
POSITIONS = "AccountInformation_getAllAccountPositions"
BALANCES = "AccountInformation_getAccountBalancesV2"
DATA = {LINKS: [dict(id="c1", type="read", disabled=False)],
        DETAILS: dict(id="a1", kind="investment", connection_id="c1"),
        POSITIONS: dict(results=[], data_freshness={"as_of": "2025-01-02T16:01:00Z"}),
        BALANCES: dict(account_id="a1", cash=[], data_freshness={"as_of": "2025-01-02T16:02:00Z"})}


class Response(io.BytesIO):
    def __init__(self, data, url=RESOURCE, *, status=200, sid=None, media="application/json"):
        super().__init__(data if isinstance(data, bytes) else json.dumps(data).encode())
        self.url, self.status, self.headers = url, status, Message()
        self.headers["Content-Type"] = media
        if sid is not None:
            self.headers["Mcp-Session-Id"] = sid

    def geturl(self):
        return self.url


def transport(*replies):
    opener = Mock()
    opener.open.side_effect = replies
    return opener


def requests(opener):
    return [call.args[0] for call in opener.open.call_args_list]


def messages(opener):
    return [json.loads(r.data) for r in requests(opener) if r.data]


def calls(opener):
    return [m["params"] for m in messages(opener) if m["method"] == "tools/call"]


def tool(name, key=None):
    return dict(name=name, annotations=dict(readOnlyHint=True, destructiveHint=False),
                inputSchema=dict(type="object", properties={key: {"type": "string"}} if key else {},
                                 required=[key] if key else []))


def tools():
    return [tool(LINKS), tool(ACCOUNTS, "connectionId"), tool(DETAILS, "accountId"),
            tool(POSITIONS, "account_id"), tool(BALANCES, "accountId"),
            tool("request_connection_link"), tool("Trading_previewSimpleOrder")]


def rpc(seq, result, *, sid=None, sse=False):
    message = dict(jsonrpc="2.0", id=seq, result=result)
    if not sse:
        return Response(message, sid=sid)
    stream = (': heartbeat\r\n\r\ndata: {"jsonrpc":"2.0","method":"notifications/progress"}\r\n\r\n'
              'event: message\r\ndata: ' + json.dumps(message, indent=2).replace("\n", "\r\ndata: ")
              + "\r\n\r\n: still open\n")
    return Response(stream.encode(), media="text/event-stream; charset=utf-8", sid=sid)


def handshake(*, catalog=None, sid=None, sse=False):
    return [rpc(1, dict(protocolVersion="2025-06-18", capabilities={"tools": {}}), sid=sid, sse=sse),
            Response(b"", status=202), rpc(2, {"tools": tools() if catalog is None else catalog}, sse=sse)]


def snapshot_transport(data=DATA, *, sse=False):
    replies = handshake(sid="synthetic-session", sse=sse)
    for seq, name in enumerate((LINKS, DETAILS, POSITIONS, BALANCES), start=3):
        value = data[name]
        if name == LINKS:
            result = {"structuredContent": {"result": value}}
        elif name == POSITIONS:
            result = {"content": [{"type": "text", "text": json.dumps(value)}]}
        else:
            result = {"structuredContent": value}
        replies.append(rpc(seq, result, sse=sse))
    return transport(*replies, Response(b"", status=204))


class Offline(unittest.TestCase):
    def setUp(self):
        for target in ("connectors._ssl_opener", "socket.socket.connect"):
            guard = patch(target, side_effect=AssertionError("network forbidden"))
            mock = guard.start()
            self.addCleanup(guard.stop)
            self.addCleanup(mock.assert_not_called)
        clock = patch.object(st.time, "time", return_value=1000)
        self.clock = clock.start()
        self.addCleanup(clock.stop)


class OAuth(Offline):
    def begin(self, origin=ORIGIN):
        self.opener = transport(Response({"client_id": "demo"}, REGISTER, status=201))
        self.public, self.pending = st.start_authorization(origin=origin, binding=OWNER, opener=self.opener)
        self.query = {"code": "demo/code", "state": self.pending["state"], "iss": ISSUER}
        self.consume = Mock(side_effect=[True, False])
        return self.public["redirect_uri"] + "?" + urlencode(self.query)

    def finish(self, callback, **overrides):
        params = dict(origin=ORIGIN, binding=OWNER, pending=self.pending,
                      consume=self.consume, opener=self.opener)
        return st.finish_authorization(callback, **{**params, **overrides})

    def test_pinned_public_registration_s256_and_single_use_callback(self):
        callback = self.begin()
        request, = requests(self.opener)
        self.assertEqual(request.full_url, REGISTER)
        self.assertEqual(json.loads(request.data), {
            "client_name": "JieFolio", "redirect_uris": [ORIGIN + "/snaptrade-oauth-callback"],
            "response_types": ["code"], "grant_types": ["authorization_code", "refresh_token"],
            "scope": "read", "token_endpoint_auth_method": "none"})
        self.assertNotIn("Authorization", request.headers)
        url = urlsplit(self.public["url"])
        self.assertEqual(url._replace(query="").geturl(), "https://dashboard.snaptrade.com/oauth/authorize")
        verifier = self.pending["code_verifier"]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        self.assertEqual(parse_qs(url.query), dict(scope=["read"], resource=[RESOURCE],
                         response_type=["code"], code_challenge=[challenge], code_challenge_method=["S256"],
                         redirect_uri=[self.public["redirect_uri"]], state=[self.query["state"]], client_id=["demo"]))
        for sensitive in (verifier, OWNER, self.pending["binding_hash"]):
            self.assertNotIn(sensitive, str(self.public))
        self.opener = transport(Response(GRANT, TOKEN))
        self.assertEqual(self.finish(callback), SAVED)
        self.consume.assert_called_once_with(self.query["state"])
        request, = requests(self.opener)
        self.assertEqual(request.full_url, TOKEN)
        self.assertEqual(request.headers["Content-type"], "application/x-www-form-urlencoded")
        self.assertEqual(parse_qs(request.data.decode()), dict(client_id=["demo"], code_verifier=[verifier],
                         code=["demo/code"], redirect_uri=[self.public["redirect_uri"]],
                         grant_type=["authorization_code"], resource=[RESOURCE]))
        with self.assertRaises(st.PortfolioError):
            self.finish(callback)
        self.assertEqual(self.opener.open.call_count, 1)

    def test_origin_rejected_before_registration(self):
        opener = transport()
        for origin in (None, "", "http://example.org", "http://localhost:65536", "http"+chr(58)+"//127.1",
                       ORIGIN + "/", ORIGIN + "?x", ORIGIN + "#", "https" + chr(58) + "//user" + chr(64) + "ledger.example.invalid",
                       ORIGIN + "\n", ORIGIN + "\\evil", "https"+chr(58)+"//[broken", "https"+chr(58)+"//evil"+chr(58)+"0", "https"+chr(58)+"//a..b"):
            with self.subTest(origin=origin), self.assertRaises(st.PortfolioError):
                st.start_authorization(origin=origin, binding=OWNER, opener=opener)
        opener.open.assert_not_called()
        self.assertTrue(self.begin("http://127.0.0.1:18923").startswith("http://127.0.0.1:18923/"))

    def test_session_origin_issuer_expiry_and_parameter_pollution(self):
        callback = self.begin()
        prefix = self.public["redirect_uri"] + "?"
        self.opener = transport()
        for url in (callback.replace(ORIGIN, ORIGIN + ".evil"), callback.replace(ORIGIN, ORIGIN + "/.."),
                    callback + "#", "\t" + callback, callback + "&state=alias", callback + "&code=alias",
                    callback + "&error=access_denied", callback + "&scope=read+trade", callback + "&iss=evil",
                    prefix + urlencode(dict(self.query, state="bad")), prefix + "code=a&state=" + self.query["state"],
                    prefix + urlencode(dict(self.query, iss="https://api.snaptrade.com/oauth")),
                    prefix + urlencode(dict(self.query, code=" ")), callback + "%zz"):
            with self.assertRaises(st.PortfolioError):
                self.finish(url)
        for params in (dict(binding="other-user"), dict(binding="other-session"),
                       dict(origin="https://other.example.invalid"), dict(pending={}),
                       dict(pending=dict(self.pending, started_at=400)), dict(pending=dict(self.pending, started_at=1001))):
            with self.assertRaises(st.PortfolioError):
                self.finish(callback, **params)
        self.consume.assert_not_called()
        self.opener.open.assert_not_called()

    def test_dcr_cannot_switch_client_scope_issuer_or_redirect(self):
        for change in ({"scope": "read trade"}, {"redirect_uris": ["https://evil.example.invalid"]},
                       {"client_secret": SECRET}, {"issuer": "https://api.snaptrade.com"},
                       {"token_endpoint_auth_method": "client_secret_post"}, {"response_types": ["token"]}):
            opener = transport(Response(dict(change, client_id="demo"), REGISTER))
            with self.assertRaises(st.PortfolioError):
                st.start_authorization(origin=ORIGIN, binding=OWNER, opener=opener)

    def test_explicit_refresh_only_same_resource_and_rotation(self):
        for value in ("rotated", None):
            grant = dict(GRANT, access_token="next")
            if value:
                grant["refresh_token"] = value
            else:
                del grant["refresh_token"]
            opener = transport(Response(grant, TOKEN))
            after = st.refresh_authorization(SAVED, opener=opener)
            self.assertEqual(after, dict(SAVED, refresh_token=value or "refresh", access_token="next"))
            req, = requests(opener)
            self.assertEqual(req.full_url, TOKEN)
            self.assertEqual(parse_qs(req.data.decode()), dict(grant_type=["refresh_token"], client_id=["demo"],
                             refresh_token=["refresh"], resource=[RESOURCE], scope=["read"]))
            self.assertNotIn(SECRET, str(req.data))

    def test_invalid_grants_never_create_credentials(self):
        for changes in (dict(scope=None), dict(scope="read trade"), dict(resource=RESOURCE + "/x"),
                        dict(issuer=ISSUER + "/x"), dict(client_id="other"), dict(access_token="a\r\nb"),
                        dict(token_type="Basic"), dict(access_token="bad"+chr(58)+"value"), dict(expires_in=True), dict(expires_in=-1),
                        dict(refresh_token=""), dict(error=SECRET)):
            opener = transport(Response(dict(GRANT, **changes), TOKEN))
            with self.assertRaises(st.PortfolioError):
                st.refresh_authorization(SAVED, opener=opener)

    def test_failed_token_request_also_consumes_pending_without_retries(self):
        callback = self.begin()
        self.opener = transport(TimeoutError(SECRET))
        for _ in range(2):
            with self.assertRaises(st.PortfolioError):
                self.finish(callback)
        self.assertEqual(self.opener.open.call_count, 1)

    def test_private_state_store_failure_sanitized_before_exchange(self):
        callback = self.begin()
        self.opener = transport()
        with self.assertRaises(st.PortfolioError) as caught:
            self.finish(callback, consume=Mock(side_effect=RuntimeError(SECRET)))
        self.assertNotIn(SECRET, str(caught.exception))
        self.opener.open.assert_not_called()

    def test_existing_redirect_blocker_stops_oauth_and_mcp_at_first_hop(self):
        seen = []
        cleanup = self.addCleanup

        class Redirect(HTTPSHandler):
            def https_open(self, req):
                seen.append(req.full_url)
                headers = Message()
                headers["Location"] = "https://untrusted.example.invalid/" + SECRET
                response = addinfourl(io.BytesIO(), headers, req.full_url, 302)
                cleanup(response.close)
                response.msg = "Found"
                return response

        opener = build_opener(ProxyHandler({}), connectors.NoRedirect(), Redirect())
        with self.assertRaises(st.PortfolioError):
            st.start_authorization(origin=ORIGIN, binding=OWNER, opener=opener)
        with self.assertRaises(st.PortfolioError):
            st.refresh_authorization(SAVED, opener=opener)
        with self.assertRaises(st.PortfolioError):
            st.PortfolioReader(SAVED, opener=opener).list_connections()
        self.assertEqual(seen, [REGISTER, TOKEN, RESOURCE])


class Portfolio(Offline):
    def test_complete_json_at_premature_eof_is_rejected_before_parsing(self):
        for direct in (False, True):
            for missing in (None, 0, 1):
                data = rpc(1, {"structuredContent": DATA[BALANCES]}).getvalue()
                length = "" if missing is None else f"Content-Length: {len(data)+missing}\r\n"
                sock = Mock()
                sock.makefile.return_value = io.BytesIO(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n" + length.encode() + b"\r\n" + data)
                response = st.http.client.HTTPResponse(sock)
                response.begin()
                response.url = RESOURCE
                connection = Mock()
                connection.getresponse.return_value = response
                opener = st._PortfolioHTTPS(object()) if direct else transport(response)
                with patch.object(st.http.client, "HTTPSConnection", return_value=connection), \
                     patch.object(st, "_json", wraps=st._json) as parse:
                    def get():
                        return st._http(opener, RESOURCE, {"id":1,"params":{"name":BALANCES}}, headers={"X-Test":"1"})
                    if missing:
                        with self.assertRaises(st.PortfolioError) as caught:
                            get()
                        self.assertEqual(caught.exception.reason, "incomplete_reply")
                        self.assertEqual(response.length, 1)
                        parse.assert_not_called()
                        if direct:
                            self.assertFalse(opener.idle)
                            connection.close.assert_called_once()
                    else:
                        self.assertEqual(get()[0]["result"]["structuredContent"], DATA[BALANCES])
                        if direct:
                            opener.close()

    def test_direct_mcp_rejects_redirect_and_never_replays_a_failed_request(self):
        for fault in (Response({},status=307), TimeoutError(SECRET), URLError(TimeoutError(SECRET)),
                      OSError(SECRET)):
            pool=st._PortfolioHTTPS(object())
            connection=Mock()
            connection.getresponse.side_effect=[fault]
            with patch.object(st.http.client,"HTTPSConnection",return_value=connection) as dial:
                with self.assertRaises(st.PortfolioError) as error:
                    st.PortfolioReader(SAVED,opener=pool)("a1","c1")
            self.assertNotIn(SECRET,repr(error.exception))
            self.assertEqual(dial.call_count,1)
            self.assertEqual(connection.request.call_count,1)
            self.assertEqual(connection.request.call_args.args[:2],("POST","/mcp/portfolio"))
            connection.close.assert_called_once()
            self.assertEqual(pool.idle,[])
            if isinstance(fault,(TimeoutError,URLError)):
                self.assertEqual(error.exception.reason,"timeout")

    def test_direct_stream_without_eof_and_other_origins_never_reuse_socket(self):
        pool=st._PortfolioHTTPS(object())
        with patch.object(st.http.client,"HTTPSConnection") as dial:
            with self.assertRaises(st.PortfolioError):
                with pool.open(st.urllib.request.Request(TOKEN,data=b""), timeout=1):
                    self.fail()
            dial.assert_not_called()
            streaming=handshake(sse=True)[0]
            streaming.isclosed=lambda:False
            connection=dial.return_value
            connection.getresponse.side_effect=[streaming, TimeoutError(SECRET)]
            with self.assertRaises(st.PortfolioError):
                st.PortfolioReader(SAVED,opener=pool)("a1","c1")
            self.assertEqual(dial.call_count,2)
            self.assertEqual(connection.close.call_count,2)
        self.assertEqual(pool.idle,[])

    def test_json_and_sse_only_four_tools_no_synthetic_evidence(self):
        for sse in (False, True):
            opener = snapshot_transport(sse=sse)
            reader = st.PortfolioReader(SAVED, opener=opener)
            self.assertNotIn(SECRET, repr(reader))
            batch = reader("a1", "c1")
            self.assertEqual(batch, dict(DATA, positions_account_id="a1"))
            self.assertEqual(calls(opener), [
                dict(name=LINKS, arguments={}), dict(name=DETAILS, arguments={"accountId": "a1"}),
                dict(name=POSITIONS, arguments={"account_id": batch["positions_account_id"]}),
                dict(name=BALANCES, arguments={"accountId": "a1"})])
            self.assertEqual([m["method"] for m in messages(opener)[:3]],
                             ["initialize", "notifications/initialized", "tools/list"])
            for i, req in enumerate(requests(opener)):
                self.assertEqual(req.full_url, RESOURCE)
                self.assertEqual(req.get_method(), "POST" if i < 7 else "DELETE")
                self.assertNotIn("Authorization", req.headers)
                self.assertEqual(req.get_header("Authorization"), "Bearer " + SECRET)
                self.assertNotIn(SECRET, str(req.data))
                self.assertEqual(req.get_header("Mcp-protocol-version"), "2025-06-18" if i else "2025-11-25")
                self.assertEqual(req.get_header("Mcp-session-id"), "synthetic-session" if i else None)
                self.assertEqual(opener.open.call_args_list[i].kwargs["timeout"], 15)
            self.assertEqual(len(requests(opener)), 8)

    def test_personal_selection_returns_only_investments_for_selected_connection(self):
        opener = transport(*handshake(), rpc(3, {"content": [{"type": "text", "text": json.dumps(DATA[LINKS])}]}))
        self.assertEqual(st.PortfolioReader(SAVED, opener=opener).list_connections(), DATA[LINKS])
        rows = [DATA[DETAILS], dict(id="a2", kind="mortgage"), dict(id="a3")]
        opener = transport(*handshake(), rpc(3, {"structuredContent": {"accounts": rows}}))
        self.assertEqual(st.PortfolioReader(SAVED, opener=opener).list_accounts("c1"), [DATA[DETAILS]])
        self.assertEqual(calls(opener), [dict(name=ACCOUNTS, arguments=dict(connectionId="c1"))])
        for bad in ([dict(DATA[DETAILS], connection_id="other")], rows * 2):
            opener = transport(*handshake(), rpc(3, {"structuredContent": {"accounts": bad}}))
            with self.assertRaises(st.PortfolioError):
                st.PortfolioReader(SAVED, opener=opener).list_accounts("c1")

    def test_unknown_or_mismatched_account_does_not_read_positions(self):
        for links in ([], DATA[LINKS] * 2, [dict(id="c1", disabled=True, type="read")],
                      [dict(id="c1", disabled=False, type="trade")]):
            opener = snapshot_transport({**DATA, LINKS: links})
            with self.assertRaises(st.PortfolioError):
                st.PortfolioReader(SAVED, opener=opener)("a1", "c1")
            self.assertEqual(len(calls(opener)), 1)
        for change in (dict(id="a2"), dict(connection_id="c2"), dict(kind="deposit")):
            opener = snapshot_transport({**DATA, DETAILS: dict(DATA[DETAILS], **change)})
            with self.assertRaises(st.PortfolioError):
                st.PortfolioReader(SAVED, opener=opener)("a1", "c1")
            self.assertEqual(len(calls(opener)), 2)

    def test_wrong_grants_and_invalid_identifiers_never_reach_network(self):
        opener = transport()
        for patch_fields in (dict(scope="trade read"), dict(issuer="https://api.snaptrade.com"),
                             dict(resource=RESOURCE + "/trading"), dict(access_token="broken"+chr(10)+"value"),
                             dict(expires_at=1000), dict(expires_at=float("inf"))):
            with self.assertRaises(st.PortfolioError):
                st.PortfolioReader(dict(SAVED, **patch_fields), opener=opener).list_connections()
        for value in ("", None, "a/b", "..", "a?b", "\r\n", {}, 1):
            with self.assertRaises(st.PortfolioError):
                st.PortfolioReader(SAVED, opener=opener)(value, "c1")
        opener.open.assert_not_called()

    def test_fail_closed_on_unsafe_tool_metadata_or_unknown_required_arguments(self):
        default_refresh = tool(LINKS)
        default_refresh["inputSchema"]["properties"] = {"refresh": {"type": "boolean", "default": True}}
        for bad in ([], [default_refresh], [tool(LINKS)] * 2, [tool("Trading_previewSimpleOrder")],
                    [dict(tool(LINKS), annotations={"readOnlyHint": False, "destructiveHint": False})],
                    [dict(tool(LINKS), annotations={"readOnlyHint": True, "destructiveHint": True})],
                    [dict(tool(LINKS), annotations={})], [tool(LINKS, "refresh")]):
            opener = transport(*handshake(catalog=bad))
            with self.assertRaises(st.PortfolioError):
                st.PortfolioReader(SAVED, opener=opener).list_connections()
            self.assertEqual(calls(opener), [])
        for key in ("userSecret", "forceRefresh", "request_connection_link", None):
            opener = transport(*handshake(catalog=[tool(ACCOUNTS, key)]))
            with self.assertRaises(st.PortfolioError):
                st.PortfolioReader(SAVED, opener=opener).list_accounts("c1")
            self.assertEqual(calls(opener), [])

    def test_paged_discovery_bounded_and_never_uses_server_as_endpoint(self):
        page = {"tools": [], "nextCursor": "https://untrusted.example.invalid"}
        for last in ({"tools": [tool(LINKS)]}, page):
            opener = transport(*handshake()[:2], rpc(2, page), rpc(3, last),
                               rpc(4, {"structuredContent": {"connections": DATA[LINKS]}}))
            read = st.PortfolioReader(SAVED, opener=opener).list_connections
            if last is page:
                with self.assertRaises(st.PortfolioError):
                    read()
            else:
                self.assertEqual(read(), DATA[LINKS])
            self.assertEqual(messages(opener)[3]["params"], {"cursor": page["nextCursor"]})
            self.assertTrue(all(req.full_url == RESOURCE for req in requests(opener)))

    def test_strict_rpc_version_id_media_session_and_notification(self):
        for failure in (
            rpc(1, {"protocolVersion": "future", "capabilities": {"tools": {}}}),
            rpc(1, {"protocolVersion": "2025-06-18"}), rpc(True, {}), rpc(2, {}),
            Response({"id": 1, "jsonrpc": "1.0", "result": {}}), Response([], media="text/html"),
            Response(b"{}", status=302), Response({}, url="https://evil.example.invalid"),
            Response(b"x" * 5_000_001), Response(b"data: {}\n\n", media="text/event-stream"),
            Response(b"data: {}\n", media="text/event-stream"), Response(b"\xff"),
            Response(b'{"jsonrpc":"2.0","id":2,"id":1,"result":{}}'),
            Response(b'{"jsonrpc":"2.0","id":1,"result":{"bad":NaN}}'),
        ):
            opener = transport(failure)
            with self.assertRaises(st.PortfolioError):
                st.PortfolioReader(SAVED, opener=opener).list_connections()
            self.assertEqual(len(requests(opener)), 1)
        for ack in (Response(b"", status=200), Response(b"extra", status=202),
                    Response(b"", status=202, sid="changed")):
            opener = transport(handshake(sid="original")[0], ack, Response(b"", status=204))
            with self.assertRaises(st.PortfolioError):
                st.PortfolioReader(SAVED, opener=opener).list_connections()
            self.assertEqual(requests(opener)[-1].get_header("Mcp-session-id"), "original")
            self.assertEqual(requests(opener)[-1].get_method(), "DELETE")

    def test_tool_results_protocol_errors_never_disclose_private_content(self):
        for result in (dict(isError=True, structuredContent=SECRET),
                       dict(isError=0, structuredContent={"result": []}), dict(structuredContent=None),
                       dict(content=[{"type": "text", "text": "[]"}] * 2),
                       dict(content=[{"type": "image", "text": SECRET}]),
                       dict(content=[{"type": "text", "text": SECRET}]),
                       dict(structuredContent={"connections": [], "partial": True})):
            opener = transport(*handshake(), rpc(3, result, sse=True))
            with self.assertRaises(st.PortfolioError) as caught:
                st.PortfolioReader(SAVED, opener=opener).list_connections()
            self.assertNotIn(SECRET, repr(caught.exception))

    def test_http_timeout_401_rpc_error_no_implicit_refresh_retry_or_secret_log(self):
        for response, status in ((HTTPError(RESOURCE, 401, SECRET, {}, io.BytesIO(SECRET.encode())), 401),
                                 (Response(SECRET.encode(), status=403), 403), (TimeoutError(SECRET), None),
                                 (OSError(SECRET), None), (Response(dict(error=SECRET)), None)):
            opener = transport(response)
            with patch("sys.stdout", io.StringIO()) as out, patch("sys.stderr", io.StringIO()) as err:
                with self.assertRaises(st.PortfolioError) as caught:
                    st.PortfolioReader(SAVED, opener=opener).list_connections()
            self.assertEqual(out.getvalue() + err.getvalue(), "")
            self.assertNotIn(SECRET, repr(caught.exception))
            self.assertEqual(caught.exception.status, status)
            self.assertEqual([r.full_url for r in requests(opener)], [RESOURCE])

    def test_sanitized_stage_and_reason_codes_without_secret_leakage(self):
        # Timeout during positions call reports fixed stage and reason only.
        replies = [*handshake(sid="s1"), rpc(3, {"structuredContent": {"result": DATA[LINKS]}}),
                   rpc(4, {"structuredContent": DATA[DETAILS]}), TimeoutError(SECRET), Response(b"", status=204)]
        with self.assertRaises(st.PortfolioError) as caught:
            st.PortfolioReader(SAVED, opener=transport(*replies))("a1", "c1")
        self.assertEqual((caught.exception.stage, caught.exception.reason), ("positions", "timeout"))
        self.assertNotIn(SECRET, repr(caught.exception))
        # HTTP 429 during balances call reports fixed status class and stage.
        replies = [*handshake(sid="s2"), rpc(3, {"structuredContent": {"result": DATA[LINKS]}}),
                   rpc(4, {"structuredContent": DATA[DETAILS]}), rpc(5, {"structuredContent": DATA[POSITIONS]}),
                   HTTPError(RESOURCE, 429, SECRET, {}, io.BytesIO(SECRET.encode())), Response(b"", status=204)]
        with self.assertRaises(st.PortfolioError) as caught:
            st.PortfolioReader(SAVED, opener=transport(*replies))("a1", "c1")
        self.assertEqual((caught.exception.stage, caught.exception.reason), ("balances", "http_429"))
        self.assertNotIn(SECRET, repr(caught.exception))
        # Bad default on positions tool reports stage="positions", reason="tool_default".
        bad_pos = tool(POSITIONS, "account_id")
        bad_pos["inputSchema"]["properties"]["refresh"] = {"type": "boolean", "default": True}
        bad_catalog = [t if t["name"] != POSITIONS else bad_pos for t in tools()]
        with self.assertRaises(st.PortfolioError) as caught:
            st.PortfolioReader(SAVED, opener=transport(*handshake(catalog=bad_catalog)))("a1", "c1")
        self.assertEqual((caught.exception.stage, caught.exception.reason), ("positions", "tool_default"))
