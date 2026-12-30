"""SnapTrade Personal Portfolio only. No storage, logging or broker mutations.

Pass the server-validated origin and an authenticated user/session binding.
Keep pending state and credentials private in the caller's per-user vault.
An injected opener must enforce the same no-redirect policy as _ssl_opener.
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import math
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from decimal import Decimal

from remote_access import validate_public_origin

# Pinned pair from the Portfolio protected-resource and matching issuer metadata.
RESOURCE = "https://agent.snaptrade.com/mcp/portfolio"
ISSUER = "https://api.snaptrade.com/oauth/portfolio"
_REGISTER = ISSUER + "/register/"
_AUTHORIZE = "https://dashboard.snaptrade.com/oauth/authorize"
_TOKEN = "https://api.snaptrade.com/oauth/token/"
_TIMEOUT = 15
_LIMIT = 5_000_000
_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
_CONNECTIONS = "Connections_listBrokerageAuthorizations"
_ACCOUNTS = "Connections_listConnectionAccounts"
_DETAILS = "AccountInformation_getAccountDetails"
_POSITIONS = "AccountInformation_getAllAccountPositions"
_BALANCES = "AccountInformation_getAccountBalancesV2"
_ACCOUNT_KEYS = ("accountId", "account_id")
_TOOL_KEYS = {
    _CONNECTIONS: (),
    _ACCOUNTS: ("authorizationId", "authorization_id", "connectionId", "connection_id",
                "brokerageAuthorizationId", "brokerage_authorization_id"),
    _DETAILS: _ACCOUNT_KEYS, _POSITIONS: _ACCOUNT_KEYS, _BALANCES: _ACCOUNT_KEYS,
}


class PortfolioError(ValueError):
    def __init__(self, message="SnapTrade 只读响应格式异常，未采用该批资料", status=None, *, reason="protocol", stage=None):
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.stage = stage


def _require(ok, message=None, *, reason="protocol"):
    if not ok:
        raise PortfolioError(message, reason=reason) if message else PortfolioError(reason=reason)


def _visible(value, limit=8192):
    return isinstance(value, str) and 0 < len(value) <= limit and re.fullmatch(r"[!-~]+", value)


def _bearer(value):
    return _visible(value) and re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", value)


def _identifier(value):
    _require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,256}", value)
             and value not in (".", ".."), "SnapTrade 标识无效")
    return value


def _json(text, *, exact=False):
    def unique(pairs):
        result = dict(pairs)
        _require(len(result) == len(pairs))
        return result

    def number(raw):
        if exact:
            # Preserve the wire value through holdings and NAV checks. Bound
            # the token before parsing, including exponent notation.
            _require(len(raw) <= 64)
            value = Decimal(raw)
            _require(value.is_finite() and value.adjusted() <= 308)
            return value
        value = float(raw)
        _require(math.isfinite(value))
        return value

    try:
        return json.loads(text, object_pairs_hook=unique, parse_float=number, parse_constant=number)
    except (ValueError, RecursionError, ArithmeticError):
        raise PortfolioError() from None


def _event(response, deadline, *, exact=False):
    # A stream may remain open after the response. Never wait for EOF or follow a retry URL.
    remaining, data = _LIMIT, []
    while time.monotonic() < deadline:
        line = response.readline(remaining + 1)
        remaining -= len(line)
        _require(line and remaining >= 0)
        line = line.rstrip(b"\r\n")
        if line.startswith(b"data:"):
            data.append(line[5:])
        elif not line and data:
            msg = _json(b"\n".join(data).decode("utf-8"), exact=exact)
            _require(isinstance(msg, dict) and msg.get("jsonrpc") == "2.0")
            if "id" in msg:
                return msg
            _require(isinstance(msg.get("method"), str) and msg["method"].startswith("notifications/")
                     and "error" not in msg and "result" not in msg)
            data.clear()
    raise TimeoutError


def _header(response, name):
    headers = response.headers
    if hasattr(headers, "get_all"):
        _require(len(headers.get_all(name, [])) <= 1)
    return headers.get(name)


def check_read_deadline(started, until):
    # A socket timeout bounds individual blocking operations. Even a complete
    # reply may be too late after several successful reads on the same RPC.
    if until is not None and time.monotonic() >= min(started + _TIMEOUT, until):
        raise PortfolioError("SnapTrade 只读请求超时", reason="timeout")


def _body(response, limit):
    # read(n) can return short at EOF without raising IncompleteRead. Check
    # the wire length before parsing, including on the urllib proxy path.
    raw = response.read(limit + 1)
    _require(len(raw) <= limit, reason="response_limit")
    length = _header(response, "Content-Length")
    if length is not None:
        _require(_header(response, "Transfer-Encoding") is None and
                 re.fullmatch(r"[0-9]+", length.strip()) and
                 (length.strip().lstrip("0") or "0") == str(len(raw)), reason="incomplete_reply")
    return raw


class _PortfolioHTTPS:
    """Direct HTTPS only, scoped to one MCP session. Never retry or redirect."""
    def __init__(self, context):
        self.context = context
        self.idle = []
        self.lock = threading.Lock()

    @contextmanager
    def open(self, request, *, timeout):
        _require(request.full_url == RESOURCE and request.get_method() in ("POST", "DELETE"))
        target = urllib.parse.urlsplit(RESOURCE)
        with self.lock:
            conn = self.idle.pop() if self.idle else None
        try:
            if conn is None:
                conn = http.client.HTTPSConnection(target.hostname, timeout=timeout, context=self.context)
            else:
                conn.timeout = timeout
                conn.sock.settimeout(timeout)
            conn.request(request.get_method(), target.path, body=request.data, headers=dict(request.header_items()))
            with conn.getresponse() as response:
                response.url = RESOURCE  # http.client never follows a Location
                yield response
                if response.isclosed():
                    _require(response.length in (0, None), reason="incomplete_reply")
                # A streaming reply can terminate at the first RPC result,
                # before EOF. Never put such a connection back into service.
                if response.isclosed() and not response.will_close and conn.sock is not None:
                    with self.lock:
                        self.idle.append(conn)
                    conn = None
        finally:
            if conn is not None:
                conn.close()

    def close(self):
        for conn in self.idle:
            conn.close()
        self.idle.clear()


def _http(opener, url, body, *, headers=None, close=False, until=None):
    """Only send to the three pinned HTTPS endpoints. Never retain upstream errors."""
    mcp = url == RESOURCE
    _require((mcp and headers) or (url in (_REGISTER, _TOKEN) and not headers and not close))
    form = url == _TOKEN
    payload = None if close else (urllib.parse.urlencode(body) if form else json.dumps(body)).encode()
    req = urllib.request.Request(url, data=payload, method="DELETE" if close else "POST", headers={
        "Accept": "application/json, text/event-stream" if mcp else "application/json",
        "Content-Type": "application/x-www-form-urlencoded" if form else "application/json",
    })
    for name, value in (headers or {}).items():
        req.add_unredirected_header(name, value)
    start = time.monotonic()
    timeout = _TIMEOUT if until is None else min(_TIMEOUT, until - start)
    if timeout <= 0:
        raise PortfolioError("SnapTrade 只读请求超时", reason="timeout")
    deadline = start + timeout
    try:
        if opener is None:
            from connectors import _ssl_opener
            opener = _ssl_opener()
        with opener.open(req, timeout=timeout) as response:
            _require(response.geturl() == url, "SnapTrade 只读接口拒绝重定向", reason="redirect")
            if close:
                return
            notify = mcp and "id" not in body
            status = response.status
            if type(status) is int and 400 <= status <= 599:
                raise PortfolioError("SnapTrade 只读请求失败", status, reason=f"http_{status}")
            expected = (200, 201) if url == _REGISTER else (200,)
            _require(status == 202 if notify else status in expected, reason="http_status")
            sid = _header(response, "Mcp-Session-Id") if mcp else None
            _require(sid is None or _visible(sid, 512), reason="session_header")
            if notify:
                _body(response, 0)
                return None, sid
            media = (_header(response, "Content-Type") or "").split(";", 1)[0].strip().lower()
            exact = mcp and body.get("params", {}).get("name") in (_POSITIONS, _BALANCES)
            if mcp and media == "text/event-stream":
                result = _event(response, deadline, exact=exact)
            else:
                _require(media == "application/json", reason="media_type")
                raw = _body(response, _LIMIT)
                result = _json(raw.decode("utf-8"), exact=exact)
            _require(isinstance(result, dict) and "error" not in result, reason="rpc_error")
            return (result, sid) if mcp else result
    except urllib.error.HTTPError as exc:
        with suppress(OSError):
            exc.close()
        status = exc.code if type(exc.code) is int and 400 <= exc.code <= 599 else None
        code = f"http_{status}" if status is not None else "http_error"
        raise PortfolioError("SnapTrade 只读请求失败，请检查授权和服务状态", status, reason=code) from None
    except PortfolioError:
        raise
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise PortfolioError("SnapTrade 只读请求超时", reason="timeout") from None
        raise PortfolioError("SnapTrade 只读连接或解析失败", reason="network") from None
    except TimeoutError:
        raise PortfolioError("SnapTrade 只读请求超时", reason="timeout") from None
    except OSError:
        raise PortfolioError("SnapTrade 只读连接或解析失败", reason="network") from None
    except Exception:
        raise PortfolioError("SnapTrade 只读连接或解析失败", reason="transport") from None


def _redirect(origin):
    valid = False
    if _visible(origin, 512):
        try:
            if re.fullmatch(r"http://(?:127\.0\.0\.1|localhost)(?::[1-9][0-9]{0,4})?", origin):
                valid = urllib.parse.urlsplit(origin).port != 0
            elif origin.startswith("https://"):
                parsed = urllib.parse.urlsplit(origin)
                valid = (validate_public_origin(origin) == origin and origin == "https://" + parsed.netloc
                         and all(label and len(label) <= 63 and not label.startswith("-") and not label.endswith("-")
                                 for label in parsed.hostname.split(".")))
        except ValueError:
            pass
    _require(valid, "SnapTrade 授权入口无效")
    return origin + "/snaptrade-oauth-callback"


def _binding(binding):
    _require(isinstance(binding, str) and binding.isprintable() and binding.strip()
             and len(binding) <= 4096, "缺少当前用户会话")
    return hashlib.sha256(binding.encode("utf-8")).hexdigest()


def _authority(data):
    _require(data.get("scope", "read") == "read" and data.get("resource", RESOURCE) == RESOURCE
             and data.get("iss", ISSUER) == data.get("issuer", ISSUER) == ISSUER,
             "SnapTrade 授权与 Portfolio 只读权限不符")


def start_authorization(*, origin, binding, opener=None):
    """Return (public redirect information, private per-session pending state)."""
    redirect, owner = _redirect(origin), _binding(binding)
    registration = {
        "client_name": "JieFolio", "redirect_uris": [redirect], "scope": "read",
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    reply = _http(opener, _REGISTER, registration)
    _authority(reply)
    _require(not reply.get("client_secret") and all(reply.get(k, v) == v for k, v in registration.items()
                                                   if k != "client_name"), "SnapTrade 只读客户端登记不匹配")
    client = _identifier(reply.get("client_id"))
    verifier = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    pending = {"state": secrets.token_urlsafe(32), "binding_hash": owner, "code_verifier": verifier,
               "client_id": client, "redirect_uri": redirect, "started_at": time.time()}
    query = urllib.parse.urlencode({
        "response_type": "code", "client_id": client, "redirect_uri": redirect, "scope": "read",
        "resource": RESOURCE, "state": pending["state"], "code_challenge_method": "S256", "code_challenge": challenge,
    })
    return {"url": _AUTHORIZE + "?" + query, "redirect_uri": redirect}, pending


def _token(opener, client, fields, previous_refresh="", *, until=None):
    requested_at = time.time()
    reply = _http(opener, _TOKEN, {"client_id": client, "resource": RESOURCE, **fields}, until=until)
    _authority(reply)
    ttl = reply.get("expires_in")
    access, refresh = reply.get("access_token"), reply.get("refresh_token", previous_refresh)
    _require(reply.get("scope") == "read" and reply.get("client_id", client) == client
             and isinstance(reply.get("token_type"), str) and reply["token_type"].lower() == "bearer"
             and type(ttl) is int and 0 < ttl <= 2**31 - 1 and _bearer(access)
             and ("refresh_token" not in reply or _visible(refresh)), "SnapTrade 未签发有效只读授权")
    return {"issuer": ISSUER, "resource": RESOURCE, "client_id": client, "scope": "read",
            "access_token": access, "refresh_token": refresh, "expires_at": requested_at + ttl}


def finish_authorization(callback_url, *, pending, origin, binding, consume, opener=None):
    """consume(state) must atomically compare and remove the caller's pending entry."""
    redirect, owner = _redirect(origin), _binding(binding)
    now = time.time()
    invalid = "SnapTrade 授权回调不匹配、已取消或已过期"
    _require(isinstance(pending, dict) and pending.get("redirect_uri") == redirect
             and _visible(pending.get("binding_hash")) and secrets.compare_digest(pending["binding_hash"], owner)
             and type(pending.get("started_at")) in (int, float) and now - 600 < pending["started_at"] <= now
             and _visible(callback_url, 16384) and "#" not in callback_url
             and callback_url.partition("?")[0] == redirect and not re.search(r"%(?![0-9a-fA-F]{2})", callback_url), invalid)
    try:
        pairs = urllib.parse.parse_qsl(callback_url.partition("?")[2], strict_parsing=True,
                                       keep_blank_values=True, errors="strict", max_num_fields=8)
    except ValueError:
        raise PortfolioError(invalid) from None
    query = dict(pairs)
    verifier, state = pending.get("code_verifier"), pending.get("state")
    client = _identifier(pending.get("client_id"))
    _require(len(query) == len(pairs) and query.keys() <= {"code", "iss", "state", "scope"}
             and query.get("iss") == ISSUER and query.get("scope", "read") == "read"
             and _visible(query.get("code")) and _visible(query.get("state"))
             and all(isinstance(v, str) and re.fullmatch(r"[\w-]{43}", v, re.ASCII) for v in (state, verifier))
             and secrets.compare_digest(query["state"], state), invalid)
    try:
        consumed = consume(state)
    except Exception:
        raise PortfolioError(invalid) from None
    _require(consumed is True, invalid)
    return _token(opener, client, {"grant_type": "authorization_code", "code": query["code"],
                                   "redirect_uri": redirect, "code_verifier": verifier})


def _credentials(credentials):
    _require(isinstance(credentials, dict) and credentials.get("scope") == "read"
             and credentials.get("issuer") == ISSUER and credentials.get("resource") == RESOURCE,
             "请先授权 SnapTrade Portfolio 只读访问")
    _authority(credentials)
    return _identifier(credentials.get("client_id"))


def refresh_authorization(credentials, *, opener=None, until=None):
    """One explicit OAuth renewal. Replace credentials under the same per-user lock."""
    client = _credentials(credentials)
    refresh = credentials.get("refresh_token")
    _require(_visible(refresh), "请重新授权 SnapTrade Portfolio 只读访问")
    return _token(opener, client, {"grant_type": "refresh_token", "refresh_token": refresh,
                                   "scope": "read"}, refresh, until=until)


def _argument_key(tool):
    """Resolve only documented read operations. Never forward arbitrary schema fields."""
    hints, schema = tool.get("annotations"), tool.get("inputSchema")
    _require(isinstance(hints, dict) and hints.get("readOnlyHint") is True
             and hints.get("destructiveHint") is False, "SnapTrade 工具未声明只读，已停止", reason="tool_annotation")
    _require(isinstance(schema, dict) and schema.get("type") == "object", reason="tool_schema")
    properties, required = schema.get("properties", {}), schema.get("required", [])
    _require(isinstance(properties, dict) and isinstance(required, list), reason="tool_schema")
    keys = _TOOL_KEYS[tool["name"]]
    # A new optional flag (e.g. forcing a broker refresh) must not activate by default.
    _require(all(isinstance(spec, dict) and (key in keys or not spec.get("default"))
                 for key, spec in properties.items()), "SnapTrade 工具含未核实的默认参数", reason="tool_default")
    if not keys:
        _require(not required, reason="tool_schema")
        return None
    found = [key for key in keys if key in properties]
    _require(len(found) == 1 and required in ([], found) and properties[found[0]].get("type") == "string",
             "SnapTrade 只读工具参数不匹配", reason="tool_schema")
    return found[0]


def _unwrap(result, *, exact=False):
    _require(result.get("isError", False) is False, "SnapTrade 未完成只读查询", reason="tool_error")
    if "structuredContent" in result:
        data = result["structuredContent"]
    else:
        parts = result.get("content")
        _require(isinstance(parts, list) and len(parts) == 1 and isinstance(parts[0], dict)
                 and parts[0].get("type") == "text" and isinstance(parts[0].get("text"), str), reason="tool_unwrap")
        data = _json(parts[0]["text"], exact=exact)
    if isinstance(data, dict) and data.keys() == {"result"}:
        data = data["result"]
    _require(isinstance(data, (dict, list)), reason="tool_unwrap")
    if isinstance(data, dict):
        _require("error" not in data and not any(data.get(k) for k in
                 ("hasMore", "has_more", "nextCursor", "next_cursor", "nextPageToken",
                  "next_page_token", "pagination", "partial", "truncated")), reason="tool_partial")
    return data


_TOOL_STAGES = {
    _CONNECTIONS: "connections",
    _ACCOUNTS: "accounts",
    _DETAILS: "details",
    _POSITIONS: "positions",
    _BALANCES: "balances",
}


class _Session:
    """One scoped operation. Only the final two tools may overlap, after initialization."""
    def __init__(self, opener, token, until=None, timing=None):
        self.opener = opener
        self.until = until
        self.timing = timing
        self.headers = {"Authorization": "Bearer " + token, "MCP-Protocol-Version": _VERSIONS[0]}
        self.seq = 0
        self.sequence_lock = threading.Lock()
        self.keys = {}
        self.positions_account_id = None

    def _rpc(self, method, params):
        _require(method in ("initialize", "notifications/initialized", "tools/list", "tools/call"))
        if method == "tools/call":
            _require(params.get("name") in _TOOL_KEYS and params["name"] in self.keys)
        body = {"jsonrpc": "2.0", "method": method, "params": params}
        if method != "notifications/initialized":
            with self.sequence_lock:
                self.seq += 1
                body["id"] = self.seq
        started = time.monotonic()
        if self.timing is not None:
            stage = _TOOL_STAGES[params["name"]] if method == "tools/call" else "handshake"
            elapsed = self.timing.get(stage, 0)
            self.timing[stage] = None
        try:
            msg, sid = _http(self.opener, RESOURCE, body, headers=self.headers, until=self.until)
            if sid is not None:
                if method == "initialize":
                    self.headers["Mcp-Session-Id"] = sid
                else:
                    _require(sid == self.headers.get("Mcp-Session-Id"))
            check_read_deadline(started, self.until)
        finally:
            if self.timing is not None:
                self.timing[stage] = elapsed + round(1000 * (time.monotonic() - started))
        if "id" not in body:
            return
        _require(msg.get("jsonrpc") == "2.0" and type(msg.get("id")) is int and msg["id"] == body["id"]
                 and "method" not in msg and isinstance(msg.get("result"), dict))
        return msg["result"]

    def initialize(self, needed):
        try:
            info = self._rpc("initialize", {
                "protocolVersion": _VERSIONS[0], "capabilities": {},
                "clientInfo": {"name": "JieFolio", "version": "1.0"},
            })
            _require(info.get("protocolVersion") in _VERSIONS and isinstance(info.get("capabilities"), dict)
                     and isinstance(info["capabilities"].get("tools"), dict), "SnapTrade MCP 只读协议不匹配",
                     reason="mcp_protocol")
            self.headers["MCP-Protocol-Version"] = info["protocolVersion"]
            self._rpc("notifications/initialized", {})
        except PortfolioError as exc:
            if not exc.stage:
                exc.stage = "initialize"
            raise
        params, seen = {}, set()
        try:
            for _ in range(8):
                page = self._rpc("tools/list", params)
                _require(isinstance(page.get("tools"), list), reason="tools_list")
                for tool in page["tools"]:
                    _require(isinstance(tool, dict) and isinstance(tool.get("name"), str), reason="tools_list")
                    name = tool["name"]
                    if name in needed:
                        _require(name in _TOOL_KEYS and name not in self.keys, reason="tools_list")
                        try:
                            self.keys[name] = _argument_key(tool)
                        except PortfolioError as exc:
                            exc.stage = _TOOL_STAGES.get(name, "tools_list")
                            raise
                cursor = page.get("nextCursor")
                if cursor is None:
                    break
                _require(_visible(cursor) and cursor not in seen, reason="tools_list")
                seen.add(cursor)
                params = {"cursor": cursor}
            else:
                raise PortfolioError(reason="tools_list")
            _require(self.keys.keys() == set(needed), "SnapTrade 未提供所需的 Portfolio 只读工具", reason="tools_list")
        except PortfolioError as exc:
            if not exc.stage:
                exc.stage = "tools_list"
            raise

    def read(self, name, identifier=None):
        _require(name in _TOOL_KEYS and name in self.keys)
        key = self.keys[name]
        _require((key is None) == (identifier is None))
        args = {key: _identifier(identifier)} if key else {}
        try:
            data = _unwrap(self._rpc("tools/call", {"name": name, "arguments": args}),
                           exact=name in (_POSITIONS, _BALANCES))
        except PortfolioError as exc:
            if not exc.stage:
                exc.stage = _TOOL_STAGES.get(name, "call")
            raise
        if name == _POSITIONS:
            self.positions_account_id = args[key]
        return data

    def close(self):
        if "Mcp-Session-Id" in self.headers:
            # Streamable HTTP session cleanup only. Never revoke OAuth or change a connection.
            # Do not spend the remaining validation budget waiting on best-effort cleanup.
            started = time.monotonic()
            until = self.until
            if until is not None:
                until = min(started + 1, (started + until) / 2)
            with suppress(PortfolioError):
                _http(self.opener, RESOURCE, None, headers=self.headers, close=True, until=until)
            if self.timing is not None:
                self.timing["cleanup"] = round(1000 * (time.monotonic() - started))


def _rows(data, *fields):
    if isinstance(data, dict):
        keys = [key for key in fields if key in data]
        _require(len(keys) == 1)
        data = data[keys[0]]
    _require(isinstance(data, list) and all(isinstance(row, dict) for row in data))
    _require(len({_identifier(row.get("id")) for row in data}) == len(data))
    return data


def _connections(session):
    return _rows(session.read(_CONNECTIONS), "connections", "authorizations", "brokerage_authorizations")


def _account_connection(row, connection_id, *, required):
    refs = [row[k] for k in ("brokerage_authorization", *_TOOL_KEYS[_ACCOUNTS]) if k in row]
    _require((not required or refs) and all(ref == connection_id for ref in refs),
             "SnapTrade 账户与所选连接不匹配", reason="connection_mismatch")


class PortfolioReader:
    """Use list methods for private selection. Pass this instance directly to read_snapshot."""
    def __init__(self, credentials, *, opener=None, until=None, parallel=False, timing=None):
        _credentials(credentials)
        token, expiry = credentials.get("access_token"), credentials.get("expires_at")
        _require(_bearer(token) and type(expiry) in (int, float) and 0 < expiry < 1e12,
                 "SnapTrade 只读授权无效")
        self._token, self._expiry, self._opener = token, expiry, opener
        self._until = until
        self._parallel = parallel
        self._timing = timing

    @contextmanager
    def _session(self, *needed):
        if self._expiry <= time.time():
            raise PortfolioError("SnapTrade 只读授权已到期", 401, reason="expired", stage="auth")
        opener = self._opener
        if opener is None and self._parallel:
            from connectors import _ssl_opener
            opener = _ssl_opener(direct_https=_PortfolioHTTPS)
        session = _Session(opener, self._token, self._until, self._timing)
        try:
            session.initialize(needed)
            yield session
        except PortfolioError as exc:
            # Record only the propagated error, after both parallel lanes
            # have joined. The other lane must never relabel this failure.
            if self._timing is not None:
                if exc.stage in _TOOL_STAGES.values():
                    self._timing["failed_stage"] = exc.stage
                elif exc.stage in ("initialize", "tools_list"):
                    self._timing["failed_stage"] = "handshake"
            raise
        finally:
            try:
                session.close()
            finally:
                if isinstance(opener, _PortfolioHTTPS):
                    opener.close()

    def list_connections(self):
        with self._session(_CONNECTIONS) as session:
            return _connections(session)

    def list_accounts(self, connection_id):
        _identifier(connection_id)
        with self._session(_ACCOUNTS) as session:
            rows = _rows(session.read(_ACCOUNTS, connection_id), "accounts")
            for row in rows:
                _account_connection(row, connection_id, required=False)
            return [row for row in rows if row.get("kind") == "investment"]

    def __call__(self, account_id, connection_id):
        _identifier(account_id)
        _identifier(connection_id)
        with self._session(_CONNECTIONS, _DETAILS, _POSITIONS, _BALANCES) as session:
            connections = _connections(session)
            if not any(row["id"] == connection_id and row.get("disabled") is False
                       and row.get("type") == "read" for row in connections):
                raise PortfolioError("所选 SnapTrade 连接不可用", reason="connection_unavailable", stage="connections")
            details = session.read(_DETAILS, account_id)
            if not (isinstance(details, dict) and details.get("id") == account_id
                    and details.get("kind") == "investment"):
                raise PortfolioError("SnapTrade 投资账户不匹配", reason="account_mismatch", stage="details")
            try:
                _account_connection(details, connection_id, required=True)
            except PortfolioError as exc:
                exc.stage = "details"
                raise
            # The requested ID is provenance only. Separate calls do not prove a common as-of.
            if self._parallel:
                # Reduce source skew without extra calls. Both HTTP requests have
                # their own RPC id and the same deadline. Join before closing MCP.
                with ThreadPoolExecutor(max_workers=1) as worker:
                    pending = worker.submit(session.read, _POSITIONS, account_id)
                    balances = session.read(_BALANCES, account_id)
                    positions = pending.result()
            else:
                positions = session.read(_POSITIONS, account_id)
                balances = session.read(_BALANCES, account_id)
            return {_CONNECTIONS: connections, _DETAILS: details,
                    _POSITIONS: positions, "positions_account_id": session.positions_account_id,
                    _BALANCES: balances}
