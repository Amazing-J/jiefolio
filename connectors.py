"""Read-only account connectors and opt-in reconciliation. No broker order methods."""
from __future__ import annotations

import base64
import csv
import hashlib
import importlib
import io
import json
import math
import os
import re
import secrets
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path
from typing import NamedTuple
from zoneinfo import ZoneInfo

TZ = timezone(timedelta(hours=8))
CATALOG = {
    "futu": {"name":"富途 OpenD", "type":"broker", "description":"持仓、分币种现金、近期成交；股票行情、股息与目标价。需本机 OpenD 登录。", "url":"https://openapi.futunn.com/futu-api-doc/intro/intro.html",
        "fields":[("port","OpenD 端口","11111"),("security_firm","券商枚举（一般留默认）","FUTUSECURITIES")], "secrets":[]},
    "schwab": {"name":"嘉信 Schwab", "type":"broker", "description":"官方账户与行情 API；保存应用后，在嘉信官方页面授权。仅调用查询接口。", "url":"https://developer.schwab.com/products/trader-api--individual",
        "fields":[("client_id","App Key / Client ID",""),("redirect_uri","应用登记的回调地址","https://127.0.0.1:8182")], "secrets":[("client_secret","App Secret")]},
    "tushare": {"name":"Tushare Pro", "type":"market", "description":"基金正式净值、A股日线；按接口权限计费/积分。不读取个人账户。", "url":"https://tushare.pro/document/2?doc_id=119", "fields":[], "secrets":[("token","Tushare Token")]},
    "ifind": {"name":"同花顺 iFinD", "type":"market", "description":"HTTP 实时行情，需独立数据接口权限；不是同花顺证券账户登录。", "url":"https://quantapi.51ifind.com/gwstatic/static/ds_web/quantapi-web/help-center/deploy.html", "fields":[], "secrets":[("refresh_token","iFinD Refresh Token")]},
    "tos": {"name":"嘉信 · Mac 客户端", "type":"broker", "desktop":True,"description":"从已登录的 thinkorswim 读取股数、每股成本、现金和持仓市值。持仓市值缺失或与净资产不符时保留上次完整账户。开启自动同步后每日定时请求，也可手动更新。读取时需 Mac 唤醒。", "url":"https://toslc.thinkorswim.com/center/faq/Accounts", "fields":[], "secrets":[]},
    "ths_ledger": {"name":"同花顺投资账本", "type":"broker", "oauth":True,"description":"官方只读 MCP 授权（tools.read），同步国泰海通等已绑定账户的人民币可用现金、A 股和场内 ETF，以及港股通持仓。港股通按股数、HKD 原币价格和可核验的原币成本记账。券商交易或银证转账后请先在手机同花顺刷新账本。", "url":"https://tzzb.10jqka.com.cn",
        "fields":[("book_id","指定账本 ID（单个账本留空自动识别）","")], "secrets":[]},
    "hithink": {"name":"同花顺金融数据", "type":"market", "description":"同花顺官方开源 Financial-API（扶摇 fuyao.aicubes.cn），提供 A 股与场内 ETF/LOF 最新行情、PE/PB 估值及公募基金正式单位净值。不读取个人账户。", "url":"https://github.com/Hithink-Tech-Org/Financial-API",
        "fields":[], "secrets":[("api_key","API Key（在 fuyao.aicubes.cn/admin 获取）")]},
}
THS_MCP_ORIGIN = "https://tzzb.10jqka.com.cn"
THS_MCP_URL = THS_MCP_ORIGIN + "/mcp"
HITHINK_API_ORIGIN = "https://fuyao.aicubes.cn"
ALLOWED_HTTPS_HOSTS = {"api.schwabapi.com","api.tushare.pro","quantapi.51ifind.com","tzzb.10jqka.com.cn","fuyao.aicubes.cn"}
FILE_PLATFORMS = {"guotai":"国泰海通 / 同花顺", "cmb":"招商银行等银行", "qieman":"且慢", "ant":"蚂蚁财富", "schwab_file":"嘉信 CSV", "generic":"通用持仓文件"}


def now():
    return datetime.now(TZ).isoformat(timespec="seconds")


def today():
    return datetime.now(TZ).date().isoformat()


def require_adapter(provider):
    import runtime_policy
    if not runtime_policy.service_allows(provider):
        raise ConnectorError("此数据连接未启用")


class ConnectorError(ValueError):
    error_class = "connector_error"


class SourceDown(ConnectorError):
    error_class = "source_down"


class AuthRequired(ConnectorError):
    error_class = "auth_required"


class RateLimited(SourceDown):
    error_class = "rate_limited"


class StaleData(ConnectorError):
    error_class = "stale_data"


class IdentityMismatch(ConnectorError):
    error_class = "identity_mismatch"


class BadPayload(ConnectorError):
    error_class = "bad_payload"


def error_class(exc):
    if isinstance(exc, OSError):
        return SourceDown.error_class
    return getattr(exc, "error_class", BadPayload.error_class)


def quote_source_key(provider, currency):
    if provider == "fund_nav":
        return provider
    return "stock:" + {"CNY": "CN", "USD": "US", "HKD": "HK"}[currency]


# OpenD's synchronous constructor may reconnect forever. A timeout on an SDK
# query cannot stop construction, a reconnect or the SDK's own non-daemon threads.
_FUTU_SECONDS = 90
_FUTU_SLOTS = threading.BoundedSemaphore(2)
_FUTU_TRADE = ('get_acc_list', 'position_list_query', 'accinfo_query',
               'history_deal_list_query', 'get_acc_cash_flow')
_FUTU_QUOTES = ('get_market_snapshot', 'get_corporate_actions_dividends',
                'get_research_analyst_consensus', 'get_history_kl_quota',
                'request_history_kline', 'get_stock_basicinfo', 'get_search_quote',
                'get_company_profile', 'get_search_news')


def _futu_reader(fd):
    """Private socket only. Never open a Store, inherit its environment or send SDK logs."""
    import signal
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.alarm(_FUTU_SECONDS + 5)  # Orphan guard if the parent exits mid-call.
    with socket.socket(fileno=fd) as channel, channel.makefile('rb') as stream:
        def send(value):
            channel.sendall(json.dumps(value, ensure_ascii=False).encode() + b'\n')

        port, firm, trade = json.loads(stream.readline())
        sdk = importlib.import_module('futu')
        sdk.set_futu_debug_model(False)
        if trade:
            ctx = sdk.OpenSecTradeContext(filter_trdmarket=sdk.TrdMarket.NONE, host='127.0.0.1',
                                          port=port, security_firm=getattr(sdk.SecurityFirm, firm))
        else:
            ctx = sdk.OpenQuoteContext(host='127.0.0.1', port=port)
        try:
            methods = [name for name in (_FUTU_TRADE if trade else _FUTU_QUOTES) if hasattr(ctx, name)]
            send(methods)
            for line in stream:
                method, args, options = json.loads(line)
                if method not in methods:
                    raise ValueError('unsupported query')
                result = getattr(ctx, method)(*args, **options)
                status, data = result[:2]
                frame = hasattr(data, 'to_dict')
                if frame:
                    data = data.to_dict('records')
                # The radar reads one page and ignores its binary continuation key.
                if status != 0:
                    denied = re.search('权限|permission|无权|not authorized|未登录|login', str(data), re.I)
                    data = 'OpenD 登录或权限受限' if denied else 'OpenD 查询失败'
                send([status, data, frame])
        finally:
            ctx.close()


class _FutuRecords:
    def __init__(self, rows):
        self.rows = rows

    def to_dict(self, orient):
        if orient != 'records':
            raise ValueError('unsupported orientation')
        return self.rows


class _FutuContext:
    """One child per context, one wall-clock budget including close and exit."""
    def __init__(self, port, firm, trade, deadline, finished):
        if not _FUTU_SLOTS.acquire(blocking=False):
            raise ConnectorError('OpenD 正在读取其他资料，请稍后重试')
        self._deadline = deadline
        self._finished = finished
        self._trade = trade
        self._closed = False
        self._channel = self._process = self._home = None
        self._methods = ()
        self._error = ''
        try:
            self._home = tempfile.TemporaryDirectory(prefix='opend-')
            self._channel, peer = socket.socketpair()
            with peer:
                self._process = subprocess.Popen(
                    [sys.executable, '-IB', str(Path(__file__).resolve()), '--futu-reader', str(peer.fileno())],
                    pass_fds=(peer.fileno(),), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, cwd=self._home.name,
                    env={'HOME':self._home.name, 'TMPDIR':self._home.name, 'LANG':'en_US.UTF-8'})
            self._methods = self._exchange([port, firm, trade])
        except OSError:
            self._error = '无法启动 OpenD 只读进程，已保留上次数据'
            self._release()
            raise ConnectorError(self._error) from None
        except BaseException:
            self._release()
            raise

    def _release(self):
        if self._closed:
            return
        self._closed = True
        try:
            if self._channel is not None:
                self._channel.close()
            if self._process is not None:
                if self._process.poll() is None:
                    self._process.kill()
                self._process.wait()
            if self._home is not None:
                self._home.cleanup()
        finally:
            _FUTU_SLOTS.release()
            self._finished(self._error)

    def _remaining(self):
        seconds = self._deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError()
        return seconds

    def _exchange(self, request):
        if self._closed:
            raise ConnectorError('OpenD 读取已结束')
        if self._error:
            raise ConnectorError(self._error)
        try:
            if request is None:
                self._channel.shutdown(socket.SHUT_WR)
                if self._process.wait(timeout=self._remaining()) != 0:
                    raise OSError()
                return
            self._channel.settimeout(self._remaining())
            self._channel.sendall(json.dumps(request).encode() + b'\n')
            reply = bytearray()
            while not reply.endswith(b'\n'):
                self._channel.settimeout(self._remaining())
                part = self._channel.recv(65536)
                if not part or len(reply) + len(part) > 16 * 1024 * 1024:
                    raise OSError()
                reply.extend(part)
            return json.loads(reply)
        except (TimeoutError, subprocess.TimeoutExpired):
            self._error = 'OpenD 读取超时，已保留上次数据'
        except (OSError, ValueError):
            self._error = 'OpenD 读取中断，已保留上次数据'
        # Quote callers can continue with unrelated fallback I/O before
        # reaching their finally block. Reap the child at the deadline.
        self._release()
        raise ConnectorError(self._error)

    def __getattr__(self, name):
        if name not in self._methods:
            raise AttributeError(name)

        def query(*args, **kwargs):
            status, data, frame = self._exchange([name, args, kwargs])
            result = status, _FutuRecords(data) if frame else data
            return (*result, None) if name == 'request_history_kline' else result
        return query

    def close(self):
        # An optional query can catch ConnectorError. Never return a partial
        # account after a broken channel or interrupted cleanup.
        if self._error and self._trade:
            raise ConnectorError(self._error)
        if self._closed:
            return
        try:
            self._exchange(None)
        finally:
            self._release()


class ConnectorHTTPError(ConnectorError):
    def __init__(self, message, status, payload=None):
        super().__init__(message)
        self.status = status
        self.payload = payload
        if status in (401, 403):
            self.error_class = AuthRequired.error_class
        elif status == 429:
            self.error_class = RateLimited.error_class
        elif status == 408 or 500 <= status < 600:
            self.error_class = SourceDown.error_class


class ConnectorTransientError(SourceDown):
    """Retryable transport/timeout failure from an external HTTP endpoint."""
    pass


_HITHINK_MAX_RETRIES = 2
_HITHINK_BACKOFF_SECONDS = (0.3, 0.8)
_HITHINK_STATUS_THROTTLE_SECONDS = 60.0


def numeric(value, name="数值", minimum=0):
    if isinstance(value, bool):
        raise BadPayload(name+"不能是布尔值")
    try:
        result = float(value)
    except (TypeError, ValueError):
        raise ConnectorError(name+"缺失或不是数字") from None
    if not math.isfinite(result) or not minimum <= result <= 1e15:
        raise ConnectorError(name+"超出范围；负现金、卖空和杠杆账户暂需人工核对")
    return result


def day(value):
    value = str(value or "").strip().replace("/", "-")
    if re.fullmatch(r"\d{8}", value):
        value = f"{value[:4]}-{value[4:6]}-{value[6:]}"
    try:
        result = date.fromisoformat(value[:10]).isoformat()
    except ValueError:
        raise ConnectorError("缺少有效的价格/持仓日期") from None
    if result > today():
        raise ConnectorError("日期在未来，已拒绝覆盖")
    return result


def canonical(symbol, market=None):
    value = str(symbol or "").strip().upper()
    if value.startswith("HK."):
        return str(int(value[3:])).zfill(4)+".HK"
    if value.startswith("US."):
        return value[3:]
    if value.startswith("SH."):
        return value[3:]+".SS"
    if value.startswith("SZ."):
        return value[3:]+".SZ"
    if value.endswith(".SH"):
        return value[:-3]+".SS"
    if value.endswith(".HK"):
        return str(int(value[:-3])).zfill(4)+".HK"
    if re.fullmatch(r"\d{4,5}", value) and market=="HKD":
        return str(int(value)).zfill(4)+".HK"
    if re.fullmatch(r"\d{4,5}",value) and market=="CNY":
        raise ConnectorError("港股数字代码需选择HKD原币报价；港股通人民币结算金额不能当作港币市价")
    if re.fullmatch(r"\d{6}", value) and market=="CNY":
        return value+(".SS" if value.startswith(("5","6","9")) else ".SZ")
    if not re.fullmatch(r"[A-Z0-9^=._-]{1,35}", value):
        raise ConnectorError("不支持的证券代码或衍生品："+value[:35])
    return value


def futu_code(symbol):
    s = canonical(symbol)
    if s.endswith(".HK"):
        return "HK."+s[:-3].zfill(5)
    if s.endswith(".SS"):
        return "SH."+s[:-3]
    if s.endswith(".SZ"):
        return "SZ."+s[:-3]
    if "." in s or "=" in s or "^" in s:
        raise ConnectorError("该代码不能映射为富途正股/ETF代码")
    return "US."+s


def market_currency(symbol):
    return "HKD" if symbol.endswith(".HK") else "CNY" if symbol.endswith((".SS",".SZ")) else "USD"


BROKER_REUSE_PREFIX = "同账券商有效价 · "
UNIFIED_MARKET_PREFIX = "统一估值 · "
_BROKER_MARKET_PRIORITY = {
    "US": {"schwab": 50, "snaptrade": 45, "tos": 40, "futu": 30, "ths_ledger": 20},
    "HK": {"futu": 50, "ths_ledger": 40, "schwab": 30, "snaptrade": 25, "tos": 20},
    "CN_SH": {"ths_ledger": 50, "futu": 40, "schwab": 30, "snaptrade": 25, "tos": 20},
    "CN_SZ": {"ths_ledger": 50, "futu": 40, "schwab": 30, "snaptrade": 25, "tos": 20},
}
_MARKET_ZONES = {
    "US": "America/New_York",
    "HK": "Asia/Hong_Kong",
    "CN_SH": "Asia/Shanghai",
    "CN_SZ": "Asia/Shanghai",
}


def _now_dt():
    try:
        stamp = datetime.fromisoformat(str(now()).replace("Z", "+00:00"))
        if stamp.tzinfo is not None:
            return stamp.astimezone(TZ)
    except (ValueError, TypeError, OverflowError):
        pass
    return datetime.now(TZ)


def latest_market_day(market, at=None):
    # The isolated -IB OpenD child has no project import path.
    from market_calendar import last_session
    return last_session(market, at or _now_dt()).isoformat()


def uses_yahoo_for_currency(stock_source, curr):
    return (
        stock_source == "yahoo"
        or (stock_source == "schwab" and curr != "USD")
        or (stock_source in ("tushare", "hithink") and curr != "CNY")
    )


def stock_valuation_key(position):
    """Return (market, canonical_symbol, currency) for a listed stock/ETF row, or None."""
    if not isinstance(position, dict):
        return None
    if position.get("provider") != "yahoo" or position.get("is_snapshot") or position.get("amount_only"):
        return None
    if position.get("asset_class") in ("cash", "liability", "restricted", "wealth"):
        return None
    curr = position.get("currency")
    if curr not in ("USD", "HKD", "CNY"):
        return None
    raw_sym = str(position.get("symbol") or "").strip().upper()
    raw_qs = str(position.get("quote_symbol") or raw_sym).strip().upper()
    if not raw_sym or not raw_qs:
        return None
    if curr == "HKD":
        pattern = r"(?:HK\.[0-9]{1,5}|[0-9]{1,5}\.HK|[0-9]{4,5})"
    elif curr == "USD":
        pattern = r"(?:US\.)?[A-Z][A-Z0-9-]*(?:\.[A-Z])?"
    else:
        pattern = r"(?:(?:SH|SZ)\.[0-9]{6}|[0-9]{6}\.(?:SS|SH|SZ)|[0-9]{6})"
    if not (re.fullmatch(pattern, raw_sym) and re.fullmatch(pattern, raw_qs)):
        return None
    try:
        listing = canonical(raw_qs, curr)
        sym_listing = canonical(raw_sym, curr)
    except ValueError:
        return None
    if listing != sym_listing or market_currency(listing) != curr:
        return None
    if curr == "HKD":
        if int(listing[:-3]) <= 0:
            return None
        market = "HK"
    elif curr == "USD":
        market = "US"
    else:
        market = "CN_SH" if listing.endswith(".SS") else "CN_SZ"
    return (market, listing, curr)


def stock_symbol_key(symbol, currency):
    return stock_valuation_key({
        "provider": "yahoo",
        "symbol": symbol,
        "quote_symbol": symbol,
        "currency": currency,
        "asset_class": "equity",
    })


def classify_stock_source_tier(quote_source, has_error=False):
    source = str(quote_source or "")
    if (source.startswith(("Yahoo Finance（", "Yahoo Finance · 同批原始行情",
                           "富途 OpenAPI", "嘉信 Market Data", "同花顺金融数据",
                           "Tushare Pro", "同花顺 iFinD", "腾讯财经公开行情"))):
        base = 30
    elif source.startswith(BROKER_REUSE_PREFIX):
        base = 25
    elif source.startswith("Yahoo Finance · 公开缓存（"):
        base = 20
    else:
        base = 10
    if has_error:
        return 15 if base >= 20 else 5
    return base


def format_broker_reuse_source(candidate):
    label = candidate["broker_label"]
    if candidate.get("has_error"):
        return f"沿用旧价 · {label}（{candidate['quote_date']}）"
    uploaded = candidate.get("uploaded_at")
    read_at = candidate.get("read_at")
    if uploaded and read_at:
        return f"{BROKER_REUSE_PREFIX}{label}（账本上传 {uploaded[:16].replace('T', ' ')}，快照读取 {read_at[:16].replace('T', ' ')}）"
    if read_at:
        return f"{BROKER_REUSE_PREFIX}{label}（快照读取 {read_at[:16].replace('T', ' ')}）"
    return f"{BROKER_REUSE_PREFIX}{label}"


def rank_stock_candidate(candidate):
    """Strict total order independent of account, DB row or sync processing order."""
    return (
        candidate["quote_date"],
        candidate["tier"],
        candidate["obs_ts"],
        0 if candidate.get("has_error") else 1,
        candidate.get("market_rank", 0),
        round(float(candidate["price"]), 8),
        str(candidate.get("tie_id") or ""),
    )


def position(symbol, quantity, price, curr, dt, name=None, cls="equity", cost=None, key=None, *, unpriced=False):
    if curr not in ("CNY","HKD","USD"):
        raise ConnectorError("该账户含尚不支持的币种，不能部分覆盖")
    cash_balance = cls=="cash" or (cls=="liability" and not symbol)
    sym = canonical(symbol, curr) if not cash_balance else ""
    if unpriced and (cash_balance or price is not None or dt is not None):
        raise ConnectorError("待估证券缺少可靠的行情依据")
    qty, px = numeric(quantity,"份额"), None if unpriced else numeric(price,"价格/净值")
    if qty and not px and not cash_balance and not unpriced:
        raise ConnectorError("非零持仓缺少有效价格，不能部分覆盖")
    from exposure import KNOWN_INDEX_ETFS
    default_strategy = "other" if cash_balance else ("index" if sym in KNOWN_INDEX_ETFS else "direct")
    return {"key":key or ("cash:"+curr if cash_balance else sym+":"+curr), "symbol":sym,
        "name":str(name or sym or curr+("负现金 / 融资借款" if cls=="liability" else "现金"))[:160],"quantity":qty,"price":px,"currency":curr,
        "quote_date":None if unpriced else day(dt),"asset_class":cls,"strategy":default_strategy,
        "region":"CN" if curr in ("CNY","HKD") else "US", "cost_basis":None if cost is None else numeric(cost,"总成本"),
        "provider":"manual" if cash_balance else "yahoo"}


def signed_value(row):
    return row["quantity"]*row["price"]*(-1 if row["asset_class"]=="liability" else 1)


def cash_position(amount, curr, dt):
    amount = numeric(amount,"账户现金",-1e15)
    return position("",1,abs(amount),curr,dt,cls="liability" if amount<0 else "cash")


def verified_tos_cash_only(payload):
    from desktop_observations import tos_rows_reconcile
    return tos_rows_reconcile(payload) and len(payload['positions']) == 1


def _ths_amounts_match(a, b):
    # Use the same inclusive five-cent boundary at 200.05 as at 1000.05.
    return abs(Decimal(str(a)) - Decimal(str(b))) <= Decimal("0.05")


def verified_ths_cash_only(payload):
    rows = payload.get("positions") or []
    if (payload.get("verified_cash_only") is not True or payload.get("complete") is not True
            or payload.get("reported_total") is None or payload.get("report_currency") != "CNY"
            or len(rows) != 1 or rows[0]["asset_class"] != "cash" or rows[0]["currency"] != "CNY"):
        return False
    cash = signed_value(rows[0])
    return cash > 0 and payload.get("total_market_value") == 0 and _ths_amounts_match(cash, numeric(payload["reported_total"]))


def _ths_time(value, *, local=False):
    if not isinstance(value, str) or not re.fullmatch(
            r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d(?::\d\d(?:\.\d{1,6})?)?(?:Z|[+-]\d\d:[0-5]\d)?", value):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if not stamp.tzinfo:
            return stamp.replace(tzinfo=TZ) if local else None
        return stamp.astimezone(TZ)
    except (ValueError, OverflowError):
        return None


def _ths_quote_day(symbol, currency, uploaded, captured):
    # Same conservative market-day cap as verified_broker_stock_quotes.
    # A read on Saturday is not evidence of a Saturday market quote.
    key = stock_symbol_key(symbol, currency) if symbol else None
    return latest_market_day(key[0], uploaded) if key and uploaded else captured.date().isoformat()


def _ths_book(payload):
    """The phone clock and complete account totals are required even for a non-sale."""
    upload = _ths_time(payload.get("uploaded_at"), local=True)
    captured = _ths_time(payload.get("as_of"))
    checked = _ths_time(now())
    if not upload or not captured or not checked or not upload <= captured <= checked:
        raise ConnectorError("同花顺账本上传或读取时间缺失或异常，请刷新手机账本后重试")
    rows = payload.get("positions")
    if (not payload.get("external_id") or payload.get("verified_book") != payload["external_id"]
            or payload.get("complete") is not True or payload.get("report_currency") != "CNY"
            or payload.get("activity") or not isinstance(rows, list) or not 1 <= len(rows) <= 1000):
        raise ConnectorError("同花顺未证实同一账本的全量持仓和资金，已保留原持仓与现金")
    keys = set()
    cash = None
    for p in rows:
        key = (p["symbol"] or "cash") + ":" + p["currency"]
        quote_day = (_ths_quote_day(p["symbol"], p["currency"], upload, captured)
                     if payload.get("ths_price_basis") == "upload" else captured.date().isoformat())
        pending = p["symbol"] and p["price"] is None and p["quote_date"] is None and payload.get("confirmed_scope")
        if p["symbol"] and p.get("carried_price") and payload.get("confirmed_scope"):
            quote_day = day(p["quote_date"])
            if quote_day > captured.date().isoformat():
                raise ConnectorError("沿用价格日期晚于账本读取日")
        if (key != p["key"] or key in keys or type(p["quantity"]) not in (float,int)
                or not 0 < p["quantity"] <= 1e15 or (not pending and (p["quote_date"] != quote_day
                or type(p["price"]) not in (float,int) or not 0 <= p["price"] <= 1e15))):
            raise ConnectorError("同花顺账本持仓或估值日异常，请核对")
        keys.add(key)
        if not p["symbol"]:
            if (key != "cash:CNY" or p["asset_class"] not in ("cash","liability")
                    or p["quantity"] != 1 or p["provider"] != "manual"):
                raise ConnectorError("同花顺账本现金记录异常，请核对")
            cash = p
        elif (p["asset_class"] != "equity" or p["provider"] != "yahoo" or (not pending and p["price"] <= 0)
              or p["currency"] not in ("HKD","CNY") or market_currency(p["symbol"]) != p["currency"]):
            raise ConnectorError("同花顺账本证券或币种异常，请核对")
    total = numeric(payload.get("reported_total"))
    mv = numeric(payload.get("total_market_value"))
    booked = numeric(payload.get("broker_valuation_total"))
    explicit = payload.get("confirmed_scope") is True and len(rows) > 1
    if (not cash or total <= 0 or not _ths_amounts_match(Decimal(str(mv)) + Decimal(str(signed_value(cash))), booked if explicit else total)
            or (not explicit and not _ths_amounts_match(booked, total))
            or (len(rows) == 1 and not verified_ths_cash_only(payload))):
        raise ConnectorError("同花顺市值、现金和总资产无法核实，请核对")
    return upload, captured


def _ths_holdings(payload):
    # _ths_book validated the derived day (legacy read date or capped market date).
    # A carried project mark is not a new observation by the phone.
    return {p["key"]: {k:(None if k == "price" and p.get("carried_price") else v)
                       for k,v in p.items() if k not in ("quote_date", "carried_price")} for p in payload["positions"]}


def _ths_reads_needed(previous, payload):
    """For two complete books with the same upload clock, classify the evidence, not the clock."""
    old, new = _ths_holdings(previous), _ths_holdings(payload)
    terms = ("ths_terms" not in previous or previous["ths_terms"] == payload.get("ths_terms"))
    closed = previous.get("ths_closed", []) == payload.get("ths_closed", [])
    if (old == new and terms and closed and all(previous.get(k) == payload.get(k) for k in
            ("total_market_value", "reported_total", "broker_valuation_total"))
            and previous.get("verified_cash_only", False) == payload.get("verified_cash_only", False)
            and ("ths_values" not in previous or previous["ths_values"] == payload.get("ths_values"))):
        return 0
    if (old.keys() == new.keys() and terms and closed and old["cash:CNY"] == new["cash:CNY"]
            and all(old[k]["quantity"] == new[k]["quantity"] and
                    (new[k].get("cost_basis") is None or old[k].get("cost_basis") == new[k].get("cost_basis"))
                    for k in old)
            and (any(old[k]["price"] != new[k]["price"] for k in old)
                 or (previous["total_market_value"] != payload["total_market_value"]
                     and previous.get("ths_values") != payload.get("ths_values")))):
        return 1
    # Cash, quantity, exits and changes visible only in the per-row witness.
    return 2


def _ths_confirmed(first, second):
    # Identical observations can be staged. Preview and apply still require
    # a closing NAV for a two-read change, including older saved previews.
    reads = _ths_reads_needed(first, second)
    if not reads:
        return True
    if not _ths_amounts_match(second["reported_total"], second["broker_valuation_total"]):
        return False

    def terms(book):
        # Cash is represented by a unit row whose *price* is the balance.
        return {k:{f:v for f,v in row.items() if f != "price" or not row["symbol"]}
                for k,row in _ths_holdings(book).items()}
    if (terms(first) != terms(second) or first["ths_terms"] != second["ths_terms"]
            or first["ths_closed"] != second["ths_closed"]):
        return False
    nav = Decimal(str(second["reported_total"])) - Decimal(str(first["reported_total"]))
    marks = Decimal(str(second["total_market_value"])) - Decimal(str(first["total_market_value"]))
    if _ths_amounts_match(first["reported_total"], first["broker_valuation_total"]):
        return reads == 1 and _ths_amounts_match(nav, marks)
    # The first gap is permitted only with explicit full scope. Exactly
    # one side may catch up: unchanged quotes with corrected NAV, or a
    # matching repricing at the original NAV. Never infer missing cash.
    if not first["confirmed_scope"] or not second["confirmed_scope"]:
        return False
    if not marks and first["ths_values"] == second["ths_values"]:
        return True
    return (reads == 1 and not nav and
            _ths_amounts_match(Decimal(str(first["reported_total"])) -
                               Decimal(str(first["broker_valuation_total"])), marks))


def _ths_revision(db, link):
    # Bind a fresh read to its *starting* ownership, applied snapshot and receipt.
    # A later write or failed poll invalidates even a same-second pending preview.
    state = [_ths_binding(db, link), link["auto_apply"], Integrations._account_updates(db).get(link["account_id"])]
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()


def _ths_underflow(value, number):
    if number != 0 or not isinstance(value, (str, Decimal)):
        return False
    try:
        return not Decimal(value).is_zero()
    except InvalidOperation:
        return True


# A signed v1 preview (True) may have lost a nonzero member before row checks.
_THS_ROW_CHECK = "unique-instruments-v3"


class _ThsDuplicateContent(ConnectorError):
    """Ambiguous content inside a known tool response."""


def _ths_json(text, *, rpc_id=None):
    # Don't round conflicting aliases to the same float or lose a nonzero
    # token before the individual book is checked. Keep oversized integers
    # out of the JSON decoder's int conversion, which aborts the whole poll.
    def parse_number(token):
        try:
            return Decimal(token)
        except (InvalidOperation, ValueError):
            # A decimal implementation may also reject very long literals.
            return token

    duplicate = False

    def unique_object(pairs):
        nonlocal duplicate
        obj = {}
        for key, value in pairs:
            if key in obj:
                duplicate = True
                return None  # Discard the entire ambiguous object, including any routing keys.
            obj[key] = value
        return obj

    decoded = json.loads(text, parse_float=parse_number, parse_int=parse_number,
                         object_pairs_hook=unique_object)
    if duplicate:
        # Only a matched, unambiguous envelope can attribute bad content
        # to a single tool call. Embedded text has already passed that check.
        if rpc_id is not None and (not isinstance(decoded, dict) or decoded.get("id") != rpc_id
                or decoded.get("error") or not isinstance(decoded.get("result"), dict)
                or "structuredContent" not in decoded["result"] or decoded["result"].get("isError")):
            raise ConnectorError("同花顺响应含重复字段，无法核实请求和回报")
        raise _ThsDuplicateContent("同花顺账本含重复字段，无法核验")
    return decoded


def _ths_number(value, name, minimum=0):
    try:
        number = numeric(value, name, minimum)
    except OverflowError:
        raise ConnectorError(name+"超出范围") from None
    if _ths_underflow(value, number):
        raise ConnectorError("同花顺账本数值过小，无法核验")
    return number


def _ths_row_number(item, primary, fallback, name, *, optional=False, minimum=0):
    raw = item.get(primary, item.get(fallback))
    if primary in item and fallback in item:
        # Both fields describe the same quantity or CNY value. Validate
        # both even on closed rows that won't survive normalization.
        number = _ths_number(raw, name, minimum)
        _ths_number(item[fallback], name, minimum)
        if Decimal(str(raw)) != Decimal(str(item[fallback])):
            raise ConnectorError("同花顺"+name+"字段不一致，无法核验")
        return number
    return None if optional and raw in (None, "") else _ths_number(raw, name, minimum)


def _ths_instrument(item):
    def listing(value):
        code = str(value or "").strip().upper()
        if re.fullmatch(r"(?:[0-9]{5}|[0-9]{1,5}\.HK)", code) and int(code.split(".")[0]):
            return canonical(code, "HKD"), "HKD"
        if re.fullmatch(r"[0123569][0-9]{5}(?:\.(?:SH|SS|SZ))?", code) and int(code[:6]):
            symbol = canonical(code, "CNY")
            if symbol == canonical(code[:6], "CNY"):
                return symbol, "CNY"
        raise ConnectorError("同花顺证券标识缺失或上市地冲突，请核对")
    keys = {listing(item[k]) for k in ("stockCode", "code") if k in item}
    if len(keys) != 1:
        raise ConnectorError("同花顺同一行证券标识缺失或冲突")
    sym, currency = keys.pop()
    # Only interpret explicit exchange names, not undocumented numeric
    # market flags. A CNY market value is not the HK listing's quote unit.
    market = str(item.get("market") or "").strip().upper()
    listing = {"SH":"SS","SSE":"SS","XSHG":"SS","SZSE":"SZ","XSHE":"SZ",
               "HKEX":"HK","XHKG":"HK"}.get(market, market)
    if listing in ("SS","SZ","HK","US") and not sym.endswith("."+listing):
        raise ConnectorError("同花顺证券上市地与代码冲突，请核对")
    for field in ("priceCurrency","currency"):
        unit = str(item.get(field) or "").strip().upper()
        unit = {"RMB":"CNY","156":"CNY","344":"HKD"}.get(unit,unit)
        if unit and (field == "priceCurrency" or re.fullmatch("[A-Z]{3}",unit)) and unit != currency:
            raise ConnectorError("同花顺证券报价币种与上市地冲突，请核对")
    return sym, currency


def _ths_optional_number(value):
    # A JSON number and its equivalent decimal string are the same evidence.
    if value in (None, ""):
        return None
    try:
        result = float(value)
    except OverflowError:
        raise ConnectorError("同花顺账本数值超出范围") from None
    except (ValueError, TypeError):
        return str(value)
    if math.isinf(result):
        raise ConnectorError("同花顺账本数值超出范围")
    if _ths_underflow(value, result):
        raise ConnectorError("同花顺账本数值过小，无法核验")
    return result if not isinstance(value, bool) and math.isfinite(result) else str(value)


def _ths_saved(db, row, payload, link):
    # Use the existing stage format, without changing old payloads or their signatures.
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, allow_nan=False).encode()).hexdigest()
    if (row["external_id"] != payload.get("external_id") or row["as_of"] != payload.get("as_of")
            or digest != row["fingerprint"]):
        raise ConnectorError("同花顺账本与预览不匹配，请重新获取")
    # Old previews discarded zero rows before checking their aliases.
    # Never infer those checks from a signed cash balance or rewrite history.
    if ((not link or link["last_snapshot"] != row["id"])
            and payload.get("ths_rows_checked") == "unique-members-v2"):
        raise ConnectorError("同花顺旧预览未核验证券身份和成本币种，请重新读取持仓")
    if ((not link or link["last_snapshot"] != row["id"]) and payload.get("ths_rows_checked") != _THS_ROW_CHECK
            and verified_ths_cash_only(payload)):
        raise ConnectorError("同花顺旧预览无法核实清仓，请重新读取持仓")
    # A manual preview created for a linked book cannot silently rebind it after unlink.
    if "ths_origin" in payload and (not link or link["last_snapshot"] != row["id"]):
        origin = _ths_revision if payload.get("ths_price_basis") == "upload" else _ths_binding
        if not link or payload["ths_origin"] != origin(db, link):
            raise ConnectorError("同花顺账本关联或核验状态已变化，请重新获取持仓")


def _ths_binding(db, link):
    """Pin the actual rows, including locally retained unknown upstream costs."""
    rows = db.execute("""SELECT l.instrument_key,p.id,p.cost_basis FROM position_links l
        JOIN positions p ON p.id=l.position_id AND p.active=1 AND p.account_id=?
        WHERE l.provider='ths_ledger' AND l.external_id=? ORDER BY l.instrument_key""",
        (link["account_id"], link["external_id"]))
    binding = (link["account_id"], link["external_id"], link["last_snapshot"], [tuple(r) for r in rows])
    return hashlib.sha256(json.dumps(binding).encode()).hexdigest()


def _ths_verify_change(db, link, payload, links, managed, reduction):
    """Return the applied payload only for a proven repeat of the same phone upload."""
    upload, captured = _ths_book(payload)
    if reduction and (any(p["asset_class"]=="liability" for p in payload["positions"])
                      or (not link and upload.date().isoformat() != today())):
        raise ConnectorError("同花顺账本减仓缺少有效现金或当日首次接管依据，请先刷新手机账本")
    if not link:
        return None
    if not link["last_snapshot"]:
        raise ConnectorError("同花顺缺少上次接管记录，请核对")
    old = db.execute("""SELECT * FROM external_snapshots
        WHERE id=? AND provider='ths_ledger' AND external_id=?""",
        (link["last_snapshot"], link["external_id"])).fetchone()
    if not old:
        raise ConnectorError("无法核实同花顺上次接管的账本，请核对")
    previous = json.loads(old["payload"])
    _ths_saved(db, old, previous, link)
    old_read = _ths_time(old["as_of"])
    last = _ths_time(previous.get("uploaded_at"), local=True)
    if (not old_read or captured < old_read or (last and (last > old_read or upload < last))
            or (not last and upload <= old_read)):
        raise ConnectorError("同花顺账本时点异常或早于已接管快照，请刷新后重试")
    record = Integrations._account_updates(db).get(link["account_id"], {})
    success = _ths_time(record.get("last_success_at"))
    active = {p["id"]:p for p in managed}
    for item in previous["positions"]:
        p = active.get(links.get(item["key"]))
        if (not p or p["is_snapshot"] or p["quote_symbol"] != item["symbol"]
                or p["quote_source"] != CATALOG["ths_ledger"]["name"] + " · 账户快照"
                or any(p[k] != item[k] for k in ("name","symbol","currency","quantity","price","quote_date","provider"))
                or (not item["symbol"] and p["asset_class"] != item["asset_class"])
                or (not record.get("ths_binding") and item.get("cost_basis") is None and p["cost_basis"] is not None
                    and (not success or not _ths_time(p["updated_at"]) or _ths_time(p["updated_at"]) > success))
                or (item.get("cost_basis") is not None and p["cost_basis"] != item["cost_basis"])):
            raise ConnectorError("同花顺已接管持仓或关联发生变化，请先核对")
    if (record.get("provider") == "ths_ledger" and record.get("ths_binding")
            and record["ths_binding"] != _ths_binding(db, link)):
        raise ConnectorError("同花顺已接管持仓关联或成本发生变化，请核对")
    accepted = record.get("ths_observation", {}).get("fingerprint")
    if accepted is not None and accepted != old["fingerprint"]:
        raise ConnectorError("同花顺已接管快照与账户回执不符，请核对")
    if reduction:
        # Even a repeated, internally balanced subset can be a truncated response.
        # Missing securities need evidence of proceeds or a replacement holding.
        old_rows, new_rows = _ths_holdings(previous), _ths_holdings(payload)
        missing = old_rows.keys() - new_rows.keys()
        if missing:
            proceeds = signed_value(new_rows["cash:CNY"]) - signed_value(old_rows["cash:CNY"])
            replacement = any(k not in old_rows or p["quantity"] > old_rows[k]["quantity"]
                              for k,p in new_rows.items() if p["symbol"])
            # An unexplained residual in NAV may be precisely the omitted row.
            # A small unrelated credit alone cannot prove its disposal.
            closed = {key for key, _ in payload.get("ths_closed", [])}
            omitted = missing - closed
            if omitted and not _ths_amounts_match(payload["broker_valuation_total"],payload["reported_total"]):
                raise ConnectorError("同花顺缺少原持仓且账本金额未闭合，请先核对")
            if not replacement and proceeds <= 0:
                raise ConnectorError("同花顺账本缺少原持仓且未见对应现金或换仓，已保留原持仓")
            if omitted:
                # Compare only the omitted exposure against actual cash and
                # acquired units. Repricing a retained stock is not proceeds.
                prior = previous.get("ths_row_values")
                current = payload.get("ths_row_values", {})
                if prior is None:
                    # Old signed books retain native units and prices, but
                    # no per-line CNY witness. Never translate a former HKD
                    # holding with today's FX or use a retained stock's gain.
                    _ths_book(previous)
                    prior = {k:p["quantity"] * p["price"] for k,p in old_rows.items()
                             if p["symbol"] and p["currency"] == "CNY" and p["price"]}
                acquired = {k:p["quantity"] - old_rows.get(k, {}).get("quantity",0)
                            for k,p in new_rows.items() if p["symbol"] and
                            p["quantity"] > old_rows.get(k, {}).get("quantity",0)}
                # A concurrent sale can already explain some or all of the
                # credit. Count each unit and the cash change only once.
                reduced = {k:p["quantity"] - new_rows.get(k, {}).get("quantity",0)
                           for k,p in old_rows.items() if p["symbol"] and
                           p["quantity"] > new_rows.get(k, {}).get("quantity",0)}
                if reduced.keys() <= prior.keys():
                    sold = math.fsum(prior[k] * (units / old_rows[k]["quantity"]) for k,units in reduced.items())
                elif missing == {k for k,p in old_rows.items() if p["symbol"]}:
                    sold = previous["total_market_value"]
                else:
                    raise ConnectorError("同花顺缺少原证券的人民币市值依据，请先核对")
                if not acquired.keys() <= current.keys():
                    raise ConnectorError("同花顺缺少换仓证券市值依据，请先核对")
                bought = math.fsum(current[k] * (units / new_rows[k]["quantity"]) for k,units in acquired.items())
                if proceeds + bought + .05 < sold:
                    raise ConnectorError("同花顺缺少原证券且未核实对应卖出或换仓，请先核对")
    if upload != last and (not reduction or upload.date().isoformat() == today()):
        return None
    _ths_book(previous)
    if link["auto_apply"] and (record.get("provider") != "ths_ledger" or record.get("account_id") != link["account_id"]
            or record.get("as_of") != old["as_of"] or not success or not old_read <= success <= _ths_time(now())):
        raise ConnectorError("同花顺缺少与原接管快照一致的成功记录，请核对")
    if "ths_values" in previous and (not isinstance(previous["ths_values"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", previous["ths_values"])):
        raise ConnectorError("同花顺原快照的逐项核验依据异常，请核对")
    reads = _ths_reads_needed(previous, payload)
    if not reads:
        # Legacy security rows lost per-stock CNY values and cost evidence.
        if ("ths_values" not in previous and not verified_ths_cash_only(previous)
                or reduction or len(managed) != len(previous["positions"])):
            raise ConnectorError("同花顺原快照缺少逐项核验依据，请刷新手机账本后重试")
        return previous
    refresh = payload.get("ths_refresh")
    revision = _ths_revision(db, link)
    if (refresh == dict(revision=revision, reads=2)
            and not _ths_amounts_match(payload["reported_total"],payload["broker_valuation_total"])):
        raise ConnectorError("同花顺复读后明细与账本金额仍不一致，请重新读取")
    if (payload.get("ths_rows_checked") != _THS_ROW_CHECK
            or refresh not in (dict(revision=revision, reads=reads), dict(revision=revision, reads=2))):
        raise ConnectorError("同花顺账本变化缺少本次核验依据或已过期，请重新读取持仓")
    return None


def ths_scope(db, aid, link, payload, active):
    """Use the same account/position ownership for preview and apply, including re-entry."""
    external = payload["external_id"]
    if link and link["account_id"] != aid:
        raise ConnectorError("该同花顺账本已关联其他本地账户")
    incoming = {p["key"]:p for p in payload["positions"]}
    owners, links = set(), {}
    for row in db.execute("""SELECT l.*, p.account_id FROM position_links l
            LEFT JOIN positions p ON p.id=l.position_id WHERE l.provider!='richeasy'
            AND (p.account_id=? OR (l.provider='ths_ledger' AND l.external_id=?))""", (aid, external)):
        if row["provider"] == "ths_ledger" and row["external_id"] == external:
            if not link or row["account_id"] != aid:
                raise ConnectorError("同花顺持仓关联与本地账户不一致，请核对")
            links[row["instrument_key"]] = row["position_id"]
        else:
            owners.add(row["position_id"])
    owned = set(links.values())
    if owned & owners or len(owned) != len(links):
        raise ConnectorError("同花顺持仓存在多个来源关联，请核对")
    owned_keys = set(links)
    amount_setting = db.execute("SELECT value FROM settings WHERE key='amount_only_positions'").fetchone()
    amounts = set(json.loads(amount_setting[0]) or []) if amount_setting else set()
    managed, reduction = [], False
    hk_names = {p["name"] for p in incoming.values() if p["currency"] == "HKD"}
    hk_symbols = {p["symbol"] for p in incoming.values() if p["currency"] == "HKD"}
    for p in active:
        symbol = p["symbol"]
        if symbol:
            try:
                if p["currency"] == "HKD" and re.fullmatch(r"\d{1,5}", symbol):
                    symbol += ".HK"
                symbol = canonical(symbol, p["currency"])
            except ValueError:
                pass  # Non-security manual identifiers are never matched by name.
        key = (symbol+":" if symbol else "cash:")+p["currency"]
        pid = p["id"]
        owned_cash = (pid in owned and not symbol and not p["is_snapshot"]
                      and p["asset_class"] in ("cash", "liability")
                      and p["provider"] == "manual" and p["quantity"] == 1
                      and key == "cash:CNY" and key in incoming
                      and links.get(key) == pid)
        if p["provider"] == "fund_nav" or (pid in amounts and p["provider"] == "manual" and p["quantity"] == 1 and not owned_cash):
            if pid in owned or p["is_snapshot"] or (key in incoming and (symbol or p["asset_class"] in ("cash", "liability"))):
                raise ConnectorError("同花顺持仓与手工金额记录重叠，请核对")
            continue
        if symbol in hk_symbols and p["currency"] != "HKD":
            raise ConnectorError("同一港股的本地报价币种不同，请核对后再接管")
        if symbol and key in owned_keys and links[key] != pid:
            raise ConnectorError("已接管证券另有同代码持仓，请核对后再同步")
        if pid in owned:
            if links.get(key) != pid:
                raise ConnectorError("已接管证券的代码或币种发生变化，请核对")
            if symbol and (key not in incoming or incoming[key]["quantity"] < p["quantity"]):
                reduction = True
        elif key in incoming and (symbol or p["asset_class"] in ("cash", "liability")):
            if (key in links or pid in owners or (symbol and p["is_snapshot"]) or p["provider"] not in ("manual", "yahoo")
                    or (symbol and p["asset_class"] != incoming[key]["asset_class"])):
                raise ConnectorError("同一证券或现金有多项记录或已有其他来源，请核对后再接管")
            links[key] = pid
        elif p["currency"] == "HKD" and not symbol and p["name"] in hk_names:
            raise ConnectorError("同名港股缺少证券代码，无法确认是否为同一持仓，请核对")
        elif link or p["currency"] != "CNY" or pid in owners:
            # First confirmed takeover still replaces the original CNY sleeve. Later
            # reads can only close rows already owned by this book.
            continue
        managed.append(p)
    if not any(p["symbol"] for p in incoming.values()):
        if not verified_ths_cash_only(payload):
            raise ConnectorError("同花顺未核实空仓后的现金和总资产，请核对")
        reduction |= any(p["symbol"] for p in managed)
    if payload.get("ths_rows_checked") != _THS_ROW_CHECK:
        # Also cover a partial sale or the first takeover of a manual sleeve.
        quantities = {links[k]: p["quantity"] for k, p in incoming.items() if k in links}
        if any(p["symbol"] and quantities.get(p["id"], 0) < p["quantity"] for p in managed):
            raise ConnectorError("同花顺旧预览无法核实减仓，请重新读取持仓")
    repeat = _ths_verify_change(db, link, payload, {k:links[k] for k in owned_keys}, managed, reduction)
    return managed, links, repeat


def _ms_to_shanghai_time(value):
    if isinstance(value, bool):
        raise BadPayload("缺少有效的毫秒时间戳")
    try:
        ts = float(value)
    except (TypeError, ValueError):
        raise BadPayload("缺少有效的毫秒时间戳") from None
    if not math.isfinite(ts) or ts <= 0:
        raise BadPayload("时间戳超出有效范围")
    try:
        return datetime.fromtimestamp(ts / 1000.0, TZ)
    except (ValueError, OverflowError, OSError):
        raise BadPayload("时间戳超出有效范围") from None


def _ms_to_shanghai_day(value):
    return day(_ms_to_shanghai_time(value).date().isoformat())


def mainland_session(at):
    from market_calendar import last_session
    return last_session("CN", at)


def valid_mainland_quote_day(quoted, at):
    from market_calendar import is_trading_day, recent
    return is_trading_day("CN", quoted) and recent("CN", quoted, at)


def _mainland_snapshot_day(observed):
    # Use the snapshot's own clock, including when a pre-open snapshot arrives late.
    current = datetime.now(TZ)
    if not getattr(observed, "tzinfo", None) or observed.utcoffset() is None:
        raise BadPayload("缺少有效的行情时间")
    if observed > current:
        raise StaleData("沪深行情时间在未来")
    if current - observed > timedelta(days=10):
        raise StaleData("沪深行情原始快照超过10日")
    quoted = mainland_session(observed)
    if not valid_mainland_quote_day(quoted, current):
        raise StaleData("沪深行情超过有效交易日范围")
    return quoted.isoformat()


def tencent_stock_quote(row, currency=None):
    # Recheck the original clock when using a cached or injected snapshot.
    if not isinstance(row, dict):
        raise BadPayload("腾讯报价结构无效")
    curr = row.get("currency", currency)
    if curr not in ("USD", "HKD", "CNY") or (currency and curr != currency):
        raise IdentityMismatch("腾讯行情币种不匹配")
    price = row.get("price")
    if type(price) not in (int, float) or not 0 < price <= 1e15:
        raise BadPayload("腾讯报价最新价无效")
    try:
        observed = datetime.fromisoformat(row.get("timestamp"))
    except (TypeError, ValueError):
        raise BadPayload("腾讯报价缺少有效来源时间") from None
    zone = ZoneInfo(_MARKET_ZONES[{"USD": "US", "HKD": "HK", "CNY": "CN_SH"}[curr]])
    dt = row.get("date")
    if observed.utcoffset() is None or observed.astimezone(zone).date().isoformat() != dt:
        raise BadPayload("腾讯行情时间与日期不一致")
    if curr == "CNY":
        dt = _mainland_snapshot_day(observed)
    else:
        from market_calendar import recent, is_trading_day
        current = datetime.now(TZ)
        if (observed > current or current - observed > timedelta(days=10)
                or not is_trading_day(curr, dt) or not recent(curr, dt, current)):
            raise StaleData("腾讯报价日期在未来或超过有效交易日范围")
    return price, dt, curr, row["source"]


def _hithink_stock_day(data):
    return _mainland_snapshot_day(_ms_to_shanghai_time(data.get("timestamp") if isinstance(data, dict) else None))


def _hithink_stock_price(items, thscode):
    if not isinstance(items, list):
        raise BadPayload("同花顺报价列表无效")
    matches = [r for r in items if isinstance(r, dict) and str(r.get("thscode") or "").upper() == thscode]
    if len(matches) != 1:
        raise IdentityMismatch("同花顺未返回唯一匹配的证券报价")
    price = matches[0].get("last_price")
    if isinstance(price, bool):
        raise BadPayload("同花顺最新价无效")
    return numeric(price, "最新价", 1e-12)


def futu_fund_evidence(row):
    """Keep only finite official currency-conversion evidence, never derived account adjustments."""
    result={"currency":"CNY" if str(row.get("currency"))=="CNH" else str(row.get("currency"))}
    for key in ("cash","total_assets","market_val","hk_cash","us_cash","cn_cash"):
        try:result[key]=numeric(row.get(key),key,-1e15)
        except ConnectorError:result[key]=None
    return result


def futu_tick_consistent(anchor, quote, base, currency, rate):
    """Check the size of the valuation tick and corroborate the cash conversion."""
    anchor_nav, quote_nav = (numeric(row.get("total_assets"), "净资产", -1e15) for row in (anchor, quote))
    anchor_mv, quote_mv = (numeric(row.get("market_val"), "市值", -1e15) for row in (anchor, quote))
    if abs(anchor_nav - quote_nav * rate) > max(10., abs(anchor_mv) * .005):
        return False
    anchor_cash, quote_cash = (float(row["cash"]) for row in (anchor, quote))
    if (abs(anchor_nav - anchor_cash - anchor_mv) <= .05 and
            abs(quote_nav - quote_cash - quote_mv) <= .05):
        return True
    native = {curr: float(anchor[field]) for curr, field in
              (("HKD", "hk_cash"), ("USD", "us_cash"), ("CNY", "cn_cash"))}
    if {curr for curr, amount in native.items() if curr != base and amount != 0} != {currency}:
        return False
    implied = native[base] + native[currency] * rate
    return abs(anchor_cash - implied) <= max(.05, abs(anchor_cash) * .001)


def futu_reconciliation_rates(quotes,base,required):
    """Conversion between two official views of the SAME account, for reconciliation ONLY.

    Prefer aggregate cash (stable between quote ticks); cross-check against NAV.
    Native per-market asset totals may use a different valuation time and are not used.
    No rate here replaces the ledger's portfolio-wide daily FX reference.
    """
    anchor=quotes.get(base)
    if not isinstance(anchor,dict) or anchor.get("currency")!=base:
        raise ConnectorError("券商核对计价币种不一致，请重新获取快照")
    rates={base:1.0}
    def ratio(a,b):
        try:
            a=numeric(a,minimum=-1e15);b=numeric(b,minimum=-1e15)
            return a/b if abs(a)>.01 and abs(b)>.01 and a/b>0 else None
        except ConnectorError:return None
    for curr in required-{base}:
        q=quotes.get(curr)
        if not isinstance(q,dict) or q.get("currency")!=curr:raise ConnectorError("缺少券商跨币种核对数据："+curr)
        for field in ("hk_cash","us_cash","cn_cash"):
            a=numeric(anchor.get(field),field,-1e15);b=numeric(q.get(field),field,-1e15)
            if abs(a-b)>.001:raise ConnectorError("两次资金查询间现金发生变化，请重新获取快照")
        cash=ratio(anchor.get("cash"),q.get("cash"));nav=ratio(anchor.get("total_assets"),q.get("total_assets"))
        market=ratio(anchor.get("market_val"),q.get("market_val"))
        if cash is not None:
            if nav is None or abs(cash/nav-1)>.02 or (abs(cash/nav-1)>.001 and
                    not futu_tick_consistent(anchor, q, base, curr, cash)):
                raise ConnectorError("券商现金与净资产折算比例不一致，请重试")
            rate=cash
        else:
            if nav is None or market is None or abs(nav/market-1)>.001:raise ConnectorError("券商跨币种核对依据不足，请重试")
            rate=nav
        rates[curr]=numeric(rate,"券商核对折算比例",1e-12)
    return rates


_FUTU_TRANSFER_ERROR = '同批转出账户仍保留原持仓，请先核对并确认转出，再重新获取富途持仓'


def _futu_source_amount(row):
    # A positive line valuation may corroborate a complete OpenD book.
    # Never divide it by quantity to invent a unit price.
    return (numeric(row["source_market_value"], minimum=1e-15)
            if row["price"] is None else signed_value(row))


_FUTU_CENTS = Fraction(5,100)


def _futu_exact(value):
    # SDK and SQLite expose floats. Preserve their decimal representation
    # before subtraction or multiplication, including non-terminating lot ratios.
    return Fraction(str(value))


def _same_shares(a, b):
    return abs(a-b) <= max(Fraction(1,10**9), max(abs(a),abs(b))/10**12)


def _futu_accept_deals(db, item, keys):
    # Only vetted IDs belong to this commit. Activity also includes previews,
    # old pages and disputed executions, none of which are claims.
    if keys:
        db.execute("""CREATE TABLE IF NOT EXISTS futu_accepted_deals(
            external_id TEXT NOT NULL, event_key TEXT NOT NULL,
            PRIMARY KEY(external_id,event_key)) WITHOUT ROWID""")
        db.executemany("INSERT OR IGNORE INTO futu_accepted_deals VALUES(?,?)",
                       ((item["external_id"],key) for key in keys))


def _futu_deal_terms(deal):
    at = _ths_time(deal["date"],local=True)
    if not at or deal["type"] not in ("BUY","SELL") or isinstance(deal["quantity"],bool):
        raise ValueError
    price = deal.get("price")
    try:
        price = None if isinstance(price,bool) else _futu_exact(numeric(price,minimum=1e-15))
    except (ValueError,OverflowError):
        price = None
    return (at, canonical(deal["symbol"]), deal["type"],
            _futu_exact(numeric(deal["quantity"],minimum=1e-15)), price)


def _futu_deal_page(response, rows, aid, routed):
    """A bad row can restrict a currency, never erase other routed fills."""
    routed_ids, gaps = set(), set()
    for row in rows:
        code = str(row.get("code",""))
        at = str(row.get("create_time",""))
        own = str(row.get("acc_id")) == aid and row.get("trd_env","REAL") == "REAL"
        raw_id = row.get("deal_id")
        valid_id = type(raw_id) in (int,str) and raw_id and str(raw_id).strip() == str(raw_id)
        ident = "deal:"+str(raw_id) if own and valid_id else ""
        event = dict(event_key=ident,date=at,type=str(row.get("trd_side","")),symbol=code,
                     quantity=row.get("qty"),price=row.get("price"))
        currency = None
        try:
            symbol = canonical(code)
            if not symbol or futu_code(symbol) != code:
                raise ValueError
            currency = market_currency(symbol)
            routed(row)
            if not ident or row.get("currency",currency) != currency:
                raise ValueError
            terms = _futu_deal_terms(event)
            if terms[-1] is None:
                # Keep restrictive unit evidence out of the activity feed.
                gaps.add((at,currency,ident,symbol,event["type"],float(terms[3])))
                continue
        except (ValueError,TypeError,OverflowError):
            # No foreign IDs or economic terms are copied into this account.
            # An unresolved currency cannot be narrowed to just one balance.
            declared = row.get("currency",currency)
            gaps.add((at,currency or "",ident,symbol if own and currency else ""))
            if declared != currency:
                gaps.add((at,declared if declared in ("USD","HKD","CNY") else "",ident,""))
            continue
        response["activity"].append(event)
        routed_ids.add(ident)
    response["futu_routed_deals"] = sorted(routed_ids)
    if gaps:
        response["futu_deal_gaps"] = sorted(gaps)
        response["warnings"].append("部分成交无法核对，相关收付不能单独证明其他证券变动")


class _FutuDeals(NamedTuple):
    # Net units include price-only disputes. None means the quantity itself
    # is ambiguous. Only listings with complete money evidence enter fills.
    quantities: dict
    fills: dict
    settled: dict
    # Currency -> disputed (symbol, side) or None for ambiguous routing/terms.
    disputed: dict
    claims: set


def _futu_signature_matches(row, book):
    return (book["external_id"] == row["external_id"] and book["as_of"] == row["as_of"] and
            hashlib.sha256(json.dumps(book,sort_keys=True,allow_nan=False).encode()).hexdigest() == row["fingerprint"])


def _futu_history_conflicts(book, candidates, latest):
    """Earlier pages can veto a changed execution, never supply a fill or a price."""
    conflicts = set()
    for event in book.get("activity",()):
        ident = event["event_key"]
        if ident not in candidates:
            continue
        try:
            prior = _futu_deal_terms(event)
        except (KeyError,TypeError,ValueError,OverflowError):
            conflicts.add(ident)
            continue
        current = candidates[ident]
        # A complete fill on the applied page is already known. Mainline
        # also stored unpriced executions here, before gaps were separate.
        if prior[:4] != current[:4] or (prior[4] is not None and (latest or prior[4] != current[4])):
            conflicts.add(ident)
    for stamp,curr,ident,*listing in book.get("futu_deal_gaps",()):
        if not ident or ident not in candidates:
            continue
        at = _ths_time(stamp,local=True)
        if not at:
            continue
        # The three- and four-field formats lack some or all listing terms.
        # Compare only what the account actually reported.
        when,symbol,side,units,_ = candidates[ident]
        if (at != when or (curr and curr != market_currency(symbol))
                or (listing and listing[0] and listing[0] != symbol)
                or (len(listing) == 3 and (listing[1] != side or _futu_exact(listing[2]) != units))):
            conflicts.add(ident)
    return conflicts


def _futu_fills(db, link, item):
    """Classify once per ledger view. Missing history is not disputed history."""
    routed = set(item.get("futu_routed_deals", ()))
    gaps = item.get("futu_deal_gaps", ())
    if not routed and not gaps:
        return _FutuDeals({}, {}, {}, {}, set())
    old = (db.execute("""SELECT as_of,rowid FROM external_snapshots
        WHERE id=? AND provider='futu' AND external_id=?""", (link["last_snapshot"],item["external_id"])).fetchone()
        if link and link["last_snapshot"] else None)
    start, end = _ths_time(old["as_of"]) if old else None, _ths_time(item["as_of"])
    known = set()
    disputed, terms_by_id = {}, {}
    quantities, unpriced = {}, set()
    for stamp,curr,ident,*listing in gaps:  # older snapshots have only three fields
        at = _ths_time(stamp,local=True)
        if len(listing) == 3 and at:
            symbol,side,units = listing
            terms_by_id.setdefault(ident,set()).add((at,symbol,side,_futu_exact(units),None))
            continue
        if start and at and at <= start:
            continue
        for currency in (curr,) if curr else ("USD","HKD","CNY"):
            disputed.setdefault(currency,set()).add(None)
        if listing and listing[0]:
            quantities[listing[0],curr] = None
        known.add(ident)
    for deal in item.get("activity",()):
        ident = deal["event_key"]
        if ident not in routed:
            continue
        try:
            terms = _futu_deal_terms(deal)
            terms_by_id.setdefault(ident,set()).add(terms)
        except (KeyError,TypeError,ValueError,OverflowError):
            known.add(ident)
            try:
                symbol = canonical(deal.get("symbol"))
                quantities[symbol,market_currency(symbol)] = None
            except ValueError:
                pass
            for currency in ("USD","HKD","CNY"):
                disputed.setdefault(currency,set()).add(None)

    history = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='futu_accepted_deals'").fetchone()
    candidates = {}
    for ident,variants in terms_by_id.items():
        if start and all(t[0] <= start for t in variants):
            continue
        # Project every version of an ID onto the current share movement
        # before deciding whether its consideration can be trusted.
        legs = {(symbol,side,units) for _,symbol,side,units,_ in variants}
        if (len(legs) != 1 or not end or (old and not start)
                or any(at > end or (start and at <= start) for at,*_ in variants)):
            for symbol,_,_ in legs:
                curr = market_currency(symbol)
                quantities[symbol,curr] = None
                disputed.setdefault(curr,set()).add(None)
            continue
        (symbol,side,units), = legs
        terms = next(iter(variants)) if len(variants) == 1 else None
        curr = market_currency(symbol)
        key = symbol,curr
        quantity = quantities.get(key,0)
        if quantity is not None:
            quantities[key] = quantity + (units if side == "BUY" else -units)
        if terms is None or terms[-1] is None:
            disputed.setdefault(curr,set()).add(None)
            unpriced.add(key)
        elif ident in known or (history and db.execute(
                "SELECT 1 FROM futu_accepted_deals WHERE external_id=? AND event_key=?",
                (item["external_id"],ident)).fetchone()):
            disputed.setdefault(curr,set()).add((symbol,side))
            unpriced.add(key)
        else:
            candidates[ident] = terms
    if candidates and old:
        # Include the last applied page and look past empty pages and
        # matching previews, in one account-local pass for all candidate IDs.
        prior = db.execute("""SELECT rowid,payload,external_id,as_of,fingerprint FROM external_snapshots
            WHERE provider='futu' AND external_id=? AND rowid<=?
              AND (instr(payload,'"event_key"') OR instr(payload,'"futu_deal_gaps"'))
            ORDER BY rowid DESC""", (item["external_id"],old["rowid"]))
        for row in prior:
            book = json.loads(row["payload"])
            conflicts = _futu_history_conflicts(book,candidates,row["rowid"] == old["rowid"])
            if not conflicts or not _futu_signature_matches(row,book):
                continue
            for ident in conflicts:
                _,symbol,side,_,_ = candidates.pop(ident)
                disputed.setdefault(market_currency(symbol),set()).add((symbol,side))
                unpriced.add((symbol,market_currency(symbol)))
            if not candidates:
                break
    fills = {}
    for _,symbol,side,units,price in candidates.values():
        key = symbol,market_currency(symbol)
        # A surviving fill cannot price a subset as the entire transaction.
        if key in unpriced or quantities[key] is None:
            # This is not a standalone purchase backed by its full debit.
            disputed.setdefault(key[1],set()).add(None)
            continue
        _,paid = fills.get(key,(0,0))
        fills[key] = quantities[key],paid + (units if side == "BUY" else -units)*price
    proceeds = {}
    for key,(units,paid) in list(fills.items()):
        # Net cash can even have the opposite sign to the remaining units.
        # Reserve any such settlement rather than treating a gain as an
        # unrelated sale. Never manufacture a positive unit price from it.
        if units * paid <= 0:
            proceeds[key[1]] = proceeds.get(key[1],0) - paid
            # Keep zero quantities too: a flat trade cannot evidence a
            # different change in the same security.
            fills[key] = units,0
    return _FutuDeals(quantities, fills, proceeds, disputed, set(candidates))


def _futu_changes(before, after):
    return {k:_futu_exact(after.get(k,0)) - _futu_exact(before.get(k,0))
            for k in before.keys() | after.keys()}


def _futu_conflicts(deals, changes, transfers):
    """Check every changed leg. Unpriced activity on an unchanged, unrelated
    listing cannot disprove another security's directly settled execution."""
    conflicts = set()
    for key,units in deals.quantities.items():
        delta = changes.get(key,0) - transfers.get(key,0)
        if units != delta and (delta or key in deals.fills):
            conflicts.add(key[1])
    return conflicts


class _FutuLot(NamedTuple):
    quantity: float
    amount: Fraction
    price: float | None   # Native quote only. Never a carried project price.
    corroborated: bool


def broker_reconciliation(provider, payload, rate, *, futu_lots=None):
    """Replay the same checks on new previews, old previews and month-end evidence."""
    try:
        return _broker_difference(provider,payload,rate,futu_lots)
    except (KeyError,TypeError,AttributeError,ArithmeticError):
        raise ConnectorError('券商原币明细不完整，保留上次完整账户') from None


def broker_rows(provider, payload):
    """Validate rows independently of the provider's native NAV tolerance."""
    rows, base = payload['positions'], payload['report_currency']
    if (provider not in ('futu','schwab') or payload.get('complete') is not True
            or not isinstance(rows,list) or not rows or base not in ('CNY','HKD','USD')
            or (provider == 'schwab' and base != 'USD') or isinstance(payload.get('reported_total'),bool)):
        raise ConnectorError('券商账户或计价币种无法核实')
    reported = numeric(payload.get('reported_total'), '账户净资产')
    cash, keys, required = {}, set(), set()
    stocks = False
    for row in rows:
        curr, symbol = row['currency'], row['symbol']
        if (curr not in ('CNY','HKD','USD') or (provider == 'schwab' and curr != 'USD')
                or row['key'] != (symbol or 'cash') + ':' + curr or row['key'] in keys
                or type(row['quantity']) not in (float,int)
                or (type(row['price']) not in (float,int) and not (provider == 'futu' and symbol
                    and row['price'] is None and row['quote_date'] is None and payload.get('broker_fx_quotes')
                    and numeric(row.get("source_market_value"),minimum=1e-15)))):
            raise ConnectorError('券商明细币种或标的无法核实')
        keys.add(row['key'])
        qty = numeric(row['quantity'])
        price = numeric(row['price']) if row['price'] is not None else None
        if symbol:
            if (canonical(symbol,curr) != symbol or market_currency(symbol) != curr
                    or row['asset_class'] in ('cash','liability') or (qty and price == 0) or (price is None and not qty)):
                raise ConnectorError('券商证券市值或交易币种不符')
            stocks |= qty > 0
        else:
            if qty != 1 or row['asset_class'] not in ('cash','liability'):
                raise ConnectorError('券商现金明细不完整')
            cash[curr] = signed_value(row)
        if price is None or qty * price:
            required.add(curr)
    if not cash:
        raise ConnectorError('缺少券商现金余额')
    return rows, base, reported, cash, required, stocks


def _broker_difference(provider, payload, rate, futu_lots):
    if provider == 'snaptrade':
        from schwab_integration import reconcile
        return reconcile(payload, rate)
    if provider == 'tos':
        from desktop_observations import tos_rows_reconcile
        if not tos_rows_reconcile(payload):
            raise ConnectorError('嘉信原币明细与账户快照未核实，保留上次完整账户')
        return payload['broker_valuation_total'] - payload['reported_total']
    if provider == 'futu' and payload.get('futu_transfer_pending'):
        raise ConnectorError(_FUTU_TRANSFER_ERROR)
    rows, base, reported, cash, required, stocks = broker_rows(provider, payload)
    quotes = payload.get('broker_fx_quotes') if provider == 'futu' else None
    # Official OpenD views and single-currency books need no project FX.
    base_rate = None
    if provider != "futu" or (quotes is None and required - {base}):
        try:
            base_rate = rate(base)
        except ValueError:
            if required - {base}:
                raise
    if quotes is not None:
        rates = futu_reconciliation_rates(quotes,base,required)
        anchor = quotes[base]
        for curr, field in (('HKD','hk_cash'), ('USD','us_cash'), ('CNY','cn_cash')):
            if curr not in cash or abs(cash[curr] - numeric(anchor.get(field),field,-1e15)) > .001:
                raise ConnectorError('富途分币种现金与原始余额不符')
        if abs(numeric(anchor.get('total_assets'),minimum=-1e15) - reported) > .000001:
            raise ConnectorError('券商核对数据与账户净资产不一致')
        if stocks and anchor.get('market_val') is not None and numeric(anchor['market_val']) <= 0:
            raise ConnectorError('富途持仓缺少有效市值')
        if anchor.get('cash') is not None:
            combined = math.fsum(amount*rates[curr] for curr,amount in cash.items() if amount)
            if abs(combined - numeric(anchor['cash'],minimum=-1e15)) > max(.05,abs(combined)*.001):
                raise ConnectorError('富途分币种现金折算与本次资金查询不符')
    else:
        # Legacy single-market accounts may lack official FX views.
        rates = {curr:1 if curr == base else rate(curr)/base_rate for curr in required}
    booked = math.fsum(_futu_source_amount(p)*rates[p['currency']] for p in rows if _futu_source_amount(p))
    difference = booked - reported
    # OpenD reconciles its own native totals, independently of project FX.
    # Preserve the stricter cash-only bound and the percentage limit.
    floor = ({"HKD":5, "CNY":5, "USD":.5}[base] if provider == "futu"
             else 5/base_rate if base_rate else .05)
    tolerance = max(floor, reported*.001) if stocks else .05
    # Publish only the native amounts actually used to close this book.
    # Even on the nominal-price path, a supplied row mark can contradict
    # the units. A carried project quote is never an OpenD observation.
    lots = {}
    if provider == "futu" and stocks:
        securities = [r for r in rows if r["symbol"] and r["quantity"]]
        aggregate = quotes is not None and anchor.get("market_val") is not None
        use_marks = aggregate and all("source_market_value" in r for r in securities)
        for r in securities:
            qty, curr = r["quantity"], r["currency"]
            price = None if r.get("carried_price") else r["price"]
            if price is None and not use_marks:
                raise ConnectorError("富途缺少独立的持仓金额核验依据")
            corroborated = True
            mv = None
            if "source_market_value" in r:
                if isinstance(r["source_market_value"], bool):
                    raise ConnectorError("富途行市值无法核实")
                mv = numeric(r["source_market_value"], minimum=1e-15)
                if price is not None:
                    mark_gap = abs(_futu_exact(qty)*_futu_exact(price) - _futu_exact(mv))
                    # A valuation tick tolerated on the whole account can
                    # exceed the entire consideration for a fractional lot.
                    witness = r.get("prior_mark", {})
                    witnessed = (witness.get("quantity") == qty and
                                 abs(_futu_exact(numeric(witness.get("price")))*_futu_exact(qty) - _futu_exact(mv)) <= _FUTU_CENTS)
                    corroborated = witnessed or mark_gap <= _FUTU_CENTS
                    if not witnessed and mark_gap*rates[curr] > tolerance + 1e-9:
                        raise ConnectorError("富途份额与行市值无法独立核验")
            native = _futu_exact(mv) if use_marks else _futu_exact(qty)*_futu_exact(price)
            lots[r["symbol"],curr] = _FutuLot(qty, native, price, corroborated)
        if aggregate:
            marked = math.fsum(lot.amount*rates[curr] for (_,curr),lot in lots.items())
            if abs(marked - numeric(anchor["market_val"])) > tolerance + 1e-9:
                raise ConnectorError("富途证券明细与账户市值不符")
            if use_marks:
                difference = marked + math.fsum(v*rates[c] for c,v in cash.items() if v) - reported
    if not math.isfinite(booked) or abs(difference) > tolerance + 1e-9:
        raise ConnectorError('券商持仓和现金与账户净资产不符，保留上次完整账户')
    # Legacy cross-currency previews can depend on project FX. That
    # comparison does not establish an independent native trade basis.
    if futu_lots is not None and (quotes is not None or required <= {base}):
        futu_lots.update(lots)
    return difference if quotes is not None else None


def broker_scope(db, provider, aid, active, payload):
    """Keep unrelated manual amounts and NAV funds outside a broker takeover."""
    if not aid or provider not in ("futu", "snaptrade"):
        return active
    row = db.execute("SELECT value FROM settings WHERE key='amount_only_positions'").fetchone()
    amounts = set(json.loads(row[0]) or []) if row else set()
    managed = []
    incoming = {(p["symbol"], p["currency"]) for p in payload["positions"]}
    for p in active:
        if p["provider"] == "fund_nav" or (p["id"] in amounts and p["provider"] == "manual"):
            if (db.execute("SELECT 1 FROM position_links WHERE position_id=? AND provider!='richeasy'", (p["id"],)).fetchone()
                    or (p["symbol"] or p["asset_class"] in ("cash","liability")) and
                    (p["symbol"], p["currency"]) in incoming):
                raise ConnectorError("手工金额与券商接管范围重叠，请先核对")
            continue
        managed.append(p)
    return managed


def _futu_prior_rows(db, link):
    # An old fingerprint authenticates bytes, not their reconciliation.
    # A historical native basis cannot be reconstructed using today's FX.
    row = db.execute("""SELECT * FROM external_snapshots
        WHERE id=? AND provider='futu' AND external_id=?""", (link["last_snapshot"],link["external_id"])).fetchone()
    checked = _futu_signed_book(row)
    return checked[1] if checked else None


def _futu_signed_book(row, *, marker=False):
    def no_fx(curr):
        raise ConnectorError("富途历史原币依据不足")
    try:
        book = json.loads(row["payload"])
        if _futu_signature_matches(row,book):
            lots = {}
            if marker and book.get("futu_transfer_pending") is True:
                # Inspect historical evidence only. Never mutate or accept the preview.
                book.pop("futu_transfer_pending")
            broker_reconciliation("futu",book,no_fx,futu_lots=lots)
            return book,lots
    except (KeyError,TypeError,ValueError):
        pass
    return None


def _futu_lot(lot, quantity, units):
    if lot and lot.corroborated and quantity and lot.quantity == quantity:
        return lot.amount * units / _futu_exact(quantity)
    return None


def _futu_consideration(mark, units, fill):
    # A routed execution owns its units. Never price the same units again
    # at a later tick to create sale proceeds or a second purchase.
    if not mark or not fill:
        return mark
    if fill[0] == units and units * fill[1] > 0:
        return abs(fill[1])
    return None


def _futu_check_exits(db, link, previous, payload, missing, transfers, rate, deals):
    """A missing peer or a funded third-party trade cannot pay for this account's sale."""
    source = _futu_prior_rows(db, link) or {}
    fills, settled = deals.fills, deals.settled
    incoming = {}
    broker_reconciliation("futu",payload,rate,futu_lots=incoming)
    current = payload["positions"]
    before, after = _futu_holdings(previous), _futu_holdings(current)
    changes = _futu_changes(before,after)
    conflicts = _futu_conflicts(deals,changes,transfers)
    for curr in {currency for _,currency in missing}:
        if curr in conflicts:
            raise ConnectorError("富途成交净数量与原币持仓变动不符，保留原持仓")
        old = {p["symbol"]:p for p in previous if p["currency"] == curr}
        new = {p["symbol"]:p for p in current if p["currency"] == curr}
        if "" not in old or "" not in new:
            raise ConnectorError("富途缺少同币种现金依据，保留原持仓")
        credit = _futu_exact(signed_value(new[""])) - _futu_exact(signed_value(old[""]))
        # Reserve realised income even for flat positions. A realised loss
        # cannot by itself prove that an unreported security was sold.
        realised = settled.get(curr,0)
        net = {k:q-transfers.get(k,0) for k,q in changes.items() if k[1]==curr and q!=transfers.get(k,0)}
        if curr in deals.disputed and not net.keys() <= fills.keys():
            raise ConnectorError("富途成交归属存疑，不能以余额或估算换仓核销缺行")
        if any(k in fills and q < 0 and not fills[k][1] for k,q in net.items()):
            # A loss can leave a net seller paying cash. Require complete
            # routed executions and exact settlement, never an inferred sale.
            if (not net.keys() <= fills.keys()
                    or abs(credit - realised + sum(fills[k][1] for k in net)) > _FUTU_CENTS
                    or any(not _futu_lot(source.get(k),before[k],-q) for k,q in net.items() if q < 0)):
                raise ConnectorError("富途净卖出收付未核实，保留原持仓")
            continue
        if realised > 0 or all(key in fills for key in missing if key[1] == curr):
            credit -= realised
        sold, bought = [], []
        for (symbol,_),delta in net.items():
            if delta < 0:
                value = _futu_lot(source.get((symbol,curr)),old[symbol]["quantity"],-delta)
                value = _futu_consideration(value,delta,fills.get((symbol,curr)))
                if not value:
                    raise ConnectorError("富途缺少原证券金额依据，保留原持仓")
                sold.append(value)
            if delta > 0:
                key = symbol,curr
                mark = _futu_lot(incoming.get(key),new[symbol]["quantity"],delta)
                fill = fills.get(key)
                if not fill and mark and credit < 0 and symbol in old:
                    # A paid increase of an existing lot may be fully
                    # explained at the prior native tick. Appreciation
                    # alone is not consideration for a disappeared line.
                    prior = _futu_lot(source.get(key),old[symbol]["quantity"],delta)
                    mark = min(prior,mark) if prior else None
                bought.append(_futu_consideration(mark,delta,fill) or 0)
        offset = credit + sum(bought)
        if offset <= 0 or offset + _FUTU_CENTS < sum(sold):
            raise ConnectorError("富途缺少原证券且未核实同币种卖出或换仓，保留原持仓")


def _futu_holdings(rows):
    return {(p["symbol"],p["currency"]):p["quantity"] for p in rows
            if p["symbol"] and p["quantity"] > 0 and p["asset_class"] not in ("cash","liability")}


def _futu_books(db):
    # A paused peer can veto a one-sided move, never authorize a write.
    links = db.execute("""SELECT l.account_id,l.external_id,l.last_snapshot,l.auto_apply,s.rowid AS seq,s.as_of FROM account_links l
            JOIN external_snapshots s ON s.id=l.last_snapshot AND s.provider=l.provider
            AND s.external_id=l.external_id WHERE l.provider='futu'""").fetchall()
    owners = {r["external_id"]:hashlib.sha256(json.dumps([r["account_id"],r["external_id"]]).encode()).hexdigest()
              for r in links}
    books = {r["external_id"]:_futu_prior_rows(db,r) for r in links}
    return links, owners, books


def _futu_balances(rows):
    return {p["currency"]:_futu_exact(signed_value(p)) for p in rows if not p["symbol"]}


def _futu_legacy_sources(db, links, owners, record, key, delta):
    # Old OpenD fetched everyone before staging anyone. The collection
    # intervals must overlap, not merely share an as_of second. A marker
    # without a verifiable peer stays a recipient-only veto.
    ext, curr = record["external_id"], key[1]
    batch = db.execute("""SELECT rowid,* FROM external_snapshots WHERE provider='futu'
        AND as_of<=? AND created_at>=? ORDER BY rowid""",(record["created_at"],record["as_of"])).fetchall()
    if (not batch or len({r["external_id"] for r in batch}) != len(batch)
            or max(r["as_of"] for r in batch) > min(r["created_at"] for r in batch)):
        return {}
    bound = {link["external_id"]:link for link in links}
    peers = {}
    recipient = False
    for row in batch:
        other = row["external_id"]
        link = bound.get(other)
        if not link or not link["auto_apply"]:
            continue
        anchor = db.execute("SELECT * FROM external_snapshots WHERE id=?",(link["last_snapshot"],)).fetchone()
        prior = anchor
        if link["seq"] >= batch[0]["rowid"]:
            prior = db.execute("""SELECT * FROM external_snapshots
                WHERE provider='futu' AND external_id=? AND rowid<? ORDER BY rowid DESC LIMIT 1""",
                (other,batch[0]["rowid"])).fetchone()
        if not prior or prior["as_of"] > row["as_of"]:
            continue
        book = _futu_signed_book(prior)
        current = _futu_signed_book(row, marker=other == ext)
        if not book or not current:
            continue
        old, lots = book
        item, after = current
        cash = _futu_balances(old["positions"])
        new = _futu_balances(item["positions"])
        if cash.keys() != new.keys() or curr not in cash:
            continue
        # A random older preview cannot stand in for an applied anchor.
        # After a round trip, a retired position corroborates the exit.
        retired = False
        if prior is not anchor:
            linked = _futu_signed_book(anchor)
            if not linked or link["seq"] < row["rowid"]:
                continue
            if other != ext:
                retired = db.execute("""SELECT 1 FROM positions WHERE account_id=? AND symbol=? AND currency=?
                    AND quantity=? AND active=0 AND updated_at>=? AND updated_at<=?""",
                    (link["account_id"],*key,delta,row["created_at"],link["as_of"])).fetchone()
            if not retired and (_futu_holdings(linked[0]["positions"]) != _futu_holdings(old["positions"])
                                or _futu_balances(linked[0]["positions"]) != cash):
                continue
        change = new[curr] - cash[curr]
        quantity = _futu_exact(lots[key].quantity) if key in lots else 0
        if other == ext:
            recipient = (key in after and after[key].corroborated and change >= -_FUTU_CENTS
                         and _same_shares(_futu_exact(after[key].quantity)-quantity,_futu_exact(delta)))
        elif (not after and key in lots and lots[key].corroborated and change <= _FUTU_CENTS
              and _same_shares(quantity,_futu_exact(delta))):
            peers[owners[other]] = None if retired else [-delta,0]
    return peers if recipient else {}


def _futu_reversed(db, links, owners, seq, original, leg):
    # Only later *linked* snapshots with a common token and the exact
    # reverse legs can witness an already completed round trip.
    symbol,curr,group = leg
    reverse = {o:[-q,float(_futu_exact(target)-_futu_exact(q))] for o,(q,target) in group.items()}
    tokens = {}
    for link in links:
        owner = owners[link["external_id"]]
        if owner not in group or link["seq"] <= seq:
            continue
        row = db.execute("SELECT * FROM external_snapshots WHERE id=?",(link["last_snapshot"],)).fetchone()
        current = _futu_signed_book(row)
        if current and [symbol,curr,reverse] in current[0].get("futu_transfer_legs",()):
            token = current[0].get("futu_pair")
            if token and token != original:
                tokens[owner] = token
    return tokens.keys() == group.keys() and len(set(tokens.values())) == 1


def _futu_outstanding(db, links, owners, books, *, applying=None):
    """Keep independent vetoes. Neither a preview nor a price tick settles a leg."""
    accepted = {owners[ext]:{key:lot.quantity for key,lot in rows.items()}
                for ext,rows in books.items() if rows is not None}
    # Only a committed write can advance this cursor. last_snapshot is a price
    # and balance cursor too, so it cannot tell which transfers were resolved.
    previous = None
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='futu_transfer_state'").fetchone():
        previous = db.execute("""SELECT s.rowid,t.holds FROM futu_transfer_state t
            JOIN external_snapshots s ON s.id=t.through_id WHERE s.provider='futu'""").fetchone()
    cursor = previous[0] if previous else 0
    records = json.loads(previous[1]) if previous else []
    latest = None
    legacy = {hashlib.sha256(link["last_snapshot"].encode()).hexdigest():owners[link["external_id"]]
              for link in links}
    old_pairs = {}
    # On upgrade inspect only marked proposals. Include those preceding an
    # accepted revaluation. Subsequent reads need only the unprocessed suffix.
    for record in db.execute("""SELECT rowid,* FROM external_snapshots
            WHERE provider='futu' AND rowid>?
              AND (instr(payload,'"futu_transfer_legs"') OR instr(payload,'"futu_pair"')
                   OR instr(payload,'"futu_transfer_pending"'))
            ORDER BY rowid""", (cursor,)):
        latest,ext = record["id"], record["external_id"]
        prior = json.loads(record["payload"])
        if "futu_transfer_legs" in prior:
            for leg in prior["futu_transfer_legs"]:
                if (not cursor and prior.get("futu_pair")
                        and _futu_reversed(db,links,owners,record["rowid"],prior["futu_pair"],leg)):
                    continue
                records.append(leg)
            continue
        if ext not in owners or not (prior.get("futu_pair") or prior.get("futu_transfer_pending")):
            continue
        # Older pair tokens identify a group. A hash names an empty-source
        # snapshot, even if the account has since advanced to a later price.
        pending = prior.get("futu_transfer_pending")
        peers = []
        if isinstance(pending,list):
            unknown = set(pending) - legacy.keys()
            if unknown:
                for ident,source in db.execute("SELECT id,external_id FROM external_snapshots WHERE provider='futu'"):
                    anchor = hashlib.sha256(ident.encode()).hexdigest()
                    if anchor in unknown:
                        legacy[anchor] = owners.get(source,anchor)
                        unknown.remove(anchor)
                        if not unknown:
                            break
            peers = [legacy.get(a,a) for a in pending]
        before = accepted.get(owners[ext],{})
        after = _futu_holdings(prior["positions"])
        for key in before.keys() | after.keys():
            delta = float(_futu_exact(after.get(key,0)) - _futu_exact(before.get(key,0)))
            if not delta or (peers and delta < 0):
                continue
            legs = {owners[ext]:[delta,after.get(key,0)]}
            if prior.get("futu_pair"):
                old_pairs.setdefault((prior["futu_pair"],key),{}).update(legs)
                continue
            for peer in peers:
                legs[peer] = [-delta,0]
            if pending is True and delta > 0:
                sources = _futu_legacy_sources(db,links,owners,record,key,delta)
                if sources and not any(sources.values()):
                    continue
                legs.update((o,value) for o,value in sources.items() if value)
            records.append([*key,legs])
    records.extend([*key,legs] for (_,key),legs in old_pairs.items())
    if applying:
        accepted[owners[applying["external_id"]]] = _futu_holdings(applying["positions"])
    waiting = {}
    for symbol,curr,legs in records:
        key = symbol,curr
        live = {}
        for owner,(delta,target) in legs.items():
            if owner in accepted:
                units = accepted[owner].get(key,0)
                if (units >= target if delta > 0 else units <= target):
                    continue
            live[owner] = [delta,target]
        # A full exit resolves the corresponding receivers. An old
        # one-sided flag remains a veto until its own side is resolved.
        if {q > 0 for q,_ in live.values()} != {q > 0 for q,_ in legs.values()}:
            continue
        groups = waiting.setdefault(key,[])
        if live not in groups:
            groups.append(live)
    if applying and (latest or previous):
        # Private to this ledger. Store no remote IDs or credentials. The
        # cursor and unresolved groups roll back with the position savepoint.
        holds = json.dumps([[*key,g] for key,groups in waiting.items() for g in groups],sort_keys=True)
        if latest:
            db.execute("""CREATE TABLE IF NOT EXISTS futu_transfer_state(
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), through_id TEXT NOT NULL, holds TEXT NOT NULL)""")
            db.execute("INSERT OR REPLACE INTO futu_transfer_state VALUES(1,?,?)",(latest,holds))
        elif holds != previous[1]:
            db.execute("UPDATE futu_transfer_state SET holds=?",(holds,))
    return waiting


def _futu_groups(edges):
    """An account moving two different securities joins their transactions."""
    remaining = set(edges)
    groups = {}
    while remaining:
        todo = [remaining.pop()]
        members = set()
        while todo:
            member = todo.pop()
            members.add(member)
            peers = remaining.intersection(edges[member])
            remaining.difference_update(peers)
            todo.extend(peers)
        for member in members:
            groups[member] = members - {member}
    return groups


def futu_transfer_plan(db, accounts, rate, *, staging=False):
    """One OpenD response, one ledger view. Never infer a transfer from a shared ticker."""
    grouped = {}
    for account in accounts:
        grouped.setdefault(account['external_id'], []).append(account)
    deltas, empty, verified = {}, set(), set()
    movements, unverified = {}, set()
    changes_by_account, conflicts, orders = {}, {}, {}

    def available(external, key, direction):
        amount, lots = movements[external,key[1],direction]
        # Realised proceeds can contradict a transfer. Without a fill for
        # this leg, never use them to infer an independent payment.
        if external not in unverified and key not in orders[external].fills:
            amount -= max(0, direction * orders[external].settled.get(key[1],0))
        return amount, lots

    def funded(external, key, direction, peer_value=None):
        # A fee, dividend or reduction of debt is not a trade receipt. Use
        # actual signed native balances and reserve for *all* changes in
        # this direction, so a single payment cannot fund several lots.
        amount, lots = available(external,key,direction)
        if external in unverified or key[1] in conflicts[external]:
            return False
        values = []
        native = 0
        executions = orders[external].fills
        disputes = orders[external].disputed.get(key[1])
        if disputes:
            # No inferred offsets or unassigned remainder. Direct fills
            # with matching payment remain usable. A disputed BUY number
            # alone cannot discount the native cost of a standalone buy.
            if (external,key[1],-direction) in movements:
                return False
            if not lots.keys() <= executions.keys():
                return (direction > 0 and len(lots) == 1 and disputes == {(key[0],"BUY")}
                        and bool(lots[key]) and amount > _FUTU_CENTS and amount + _FUTU_CENTS >= lots[key])
        for symbol, value in lots.items():
            if symbol == key and peer_value and value and peer_value < value:
                value = peer_value
            native += value or 0
            value = _futu_consideration(value,deltas[symbol][external],executions.get(symbol))
            if not value:
                return False
            values.append(value)
        # A discount below the native mark requires matching settlement,
        # not merely a debit larger than the reported execution.
        gross = sum(values)
        if disputes:
            return amount > _FUTU_CENTS and abs(amount-gross) <= _FUTU_CENTS
        if amount > _FUTU_CENTS and (amount + _FUTU_CENTS >= max(native,gross)
                                    or abs(amount-gross) <= _FUTU_CENTS):
            return True
        # Net settlement of an executed purchase may also use a sale,
        # but never units potentially due to another account.
        if direction < 0 or key not in executions:
            return False
        for symbol,value in movements.get((external,key[1],-1),(0,{}))[1].items():
            if any(q > 0 for q in deltas[symbol].values()):
                return False
            proceeds = _futu_consideration(value,deltas[symbol][external],executions.get(symbol))
            if not proceeds:
                return False
            amount += proceeds
        return amount > _FUTU_CENTS and abs(amount-gross) <= _FUTU_CENTS

    links, owners, books = _futu_books(db)
    waiting = _futu_outstanding(db,links,owners,books)
    proposed = {}
    for link in links:
        external = link['external_id']
        batch = grouped.get(external, [])
        if len(batch) != 1:
            continue
        item = batch[0]
        try:
            current = item['positions']
            after, cash = _futu_holdings(current), _futu_balances(current)
        except (KeyError, TypeError, ValueError, ArithmeticError):
            continue
        incoming = {}
        try:
            if day(item['as_of']) != today() or item['as_of'] < link['as_of']:
                raise ConnectorError("富途快照时间异常")
            broker_reconciliation('futu',item,rate,futu_lots=incoming)
        except (ValueError,KeyError,TypeError):
            # A nonempty but unreconciled peer can only restrict staging.
            # The locked pass *requires* both reconciliations to succeed.
            if not staging or not after:
                continue
            unverified.add(external)
        old = db.execute("""SELECT p.symbol,p.currency,p.quantity,p.price,p.asset_class
            FROM position_links l JOIN positions p ON p.id=l.position_id
            WHERE l.provider='futu' AND l.external_id=? AND p.account_id=? AND p.active=1""",
            (external,link['account_id'])).fetchall()
        before, prior_cash = _futu_holdings(old), _futu_balances(old)
        currencies = {curr for _,curr in before.keys() | after.keys()}
        if not prior_cash or prior_cash.keys() != cash.keys() or not currencies.issubset(cash):
            if not staging or not after:
                continue
            # Visible share movements can still veto the other accounts.
            # An incomplete set of balances can never prove consideration.
            unverified.add(external)
        if books[external] is None and before != after:
            # The old book may still identify a related movement, but
            # cannot attest a purchase, sale or transfer by itself.
            unverified.add(external)
        if external not in unverified:
            verified.add(owners[external])
            orders[external] = _futu_fills(db,link,item)
        if not after:
            empty.add(external)
        proposed[external] = after
        prior_rows = books[external] or {}
        changes = changes_by_account[external] = _futu_changes(before,after)
        if external in orders:
            conflicts[external] = _futu_conflicts(orders[external],changes,{})
        for key,delta in changes.items():
            curr = key[1]
            if not delta:
                continue
            direction = 1 if delta > 0 else -1
            payment = None if external in unverified else (
                prior_cash[curr] - cash[curr] + orders[external].settled.get(curr,0)) * direction
            _, lots = movements.setdefault((external,curr,direction), (payment, {}))
            if external in unverified:
                lots[key] = None
            elif delta > 0:
                lots[key] = _futu_lot(incoming.get(key),after[key],delta)
            else:
                lots[key] = _futu_lot(prior_rows.get(key),before[key],-delta)
            deltas.setdefault(key,{})[external] = delta

    held, edges, transfers, evidence = set(), {}, {}, {}
    for key, changes in deltas.items():
        # Reserve native consideration for every lot in the same direction
        # before comparing the remaining quantities. Only a fully empty
        # account (manual exit) may use a matching recipient's current tick
        # as a lower sale reference. Automatic exits require the same prior
        # native amount as _futu_check_exits.
        legs = {}
        uncertain = False
        for ext,delta in changes.items():
            peer_value = None
            if ext in empty and delta < 0:
                values = [movements[other,key[1],1][1][key] for other,q in changes.items()
                          if q > 0 and _same_shares(q,-delta)]
                peer_value = max(values) if values and all(values) else None
            direction = 1 if delta > 0 else -1
            if not funded(ext,key,direction,peer_value):
                legs[ext] = delta
                _, lots = movements[ext,key[1],direction]
                if not lots[key] or key[1] in orders[ext].disputed:
                    uncertain = True

        continuing = [group for group in waiting.get(key,())
                      if any(owners[e] in group and (q>0) == (group[owners[e]][0]>0) for e,q in legs.items())]
        sent = sum(-q for q in legs.values() if q < 0)
        received = sum(q for q in legs.values() if q > 0)
        balanced = sent and received and _same_shares(sent,received)
        partial_payment = False
        if sent and received and not balanced:
            # A single excess leg may include a separate sale/purchase.
            # The two observed share totals determine that quantity, never
            # the NAV. Require a matching, otherwise unallocated cash delta.
            direction = 1 if received > sent else -1
            excess = [e for e,q in legs.items() if q * direction > 0]
            if len(excess) == 1 and excess[0] not in unverified and key[1] not in orders[excess[0]].disputed:
                ext = excess[0]
                amount, lots = available(ext,key,direction)
                # A directional debit/credit makes an unequal pair ambiguous
                # even when it is only a fee. Funding still requires > 0.05.
                partial_payment = amount > 0
                if len(lots) == 1 and lots[key] and amount > _FUTU_CENTS:
                    residual = received - sent
                    value = lots[key] * (residual / legs[ext])
                    value = _futu_consideration(value,residual,orders[ext].fills.get(key))
                    if value and abs(amount - value) <= _FUTU_CENTS:
                        legs[ext] -= residual
                        balanced = True
        if balanced:
            for ext,delta in legs.items():
                if ext in unverified:
                    continue
                quantities = orders[ext].quantities
                if key in quantities and quantities[key] != changes[ext] - delta:
                    uncertain = True
        # A failed residual payment or a visible but contradictory peer
        # cannot make one side of a transfer an unrelated purchase.
        ambiguous = sent and received and (len(legs) > 2 or uncertain or partial_payment)
        if not (balanced or continuing or ambiguous):
            continue
        missing = any(not group.keys() <= verified for group in continuing)
        blocked = not balanced or missing or uncertain or not legs.keys().isdisjoint(empty)
        record = {owners[e]:[float(q),proposed[e].get(key,0)] for e,q in legs.items()}
        for ext,delta in legs.items():
            # A one-sided retry preserves the original relationships; it
            # cannot create a new orphan veto after the source is confirmed.
            prior = [group for group in continuing if owners[ext] in group]
            witnesses = prior if prior and not (sent and received) else [record]
            evidence.setdefault(ext,[]).extend([*key,g] for g in witnesses)
            if blocked:
                held.add(ext)
            else:
                edges.setdefault(ext,set()).update(legs)
                transfers.setdefault(ext,{})[key] = delta

    # A partial sale can mask the debit for a purchase. Check only
    # unpaired trades in the same currency. Net proceeds can contradict
    # a transfer, never authorize one or create an adjustment.
    for ext,paired in transfers.items():
        unresolved = _futu_conflicts(orders[ext],changes_by_account[ext],paired)
        if any(k[1] in unresolved for k in paired):
            held.add(ext)
            continue
        for curr in {k[1] for k,q in paired.items() if q > 0}:
            debit, increases = movements[ext,curr,1]
            for direction in (-1,1):
                for key,mark in movements.get((ext,curr,direction),(0,{}))[1].items():
                    change = deltas[key][ext]
                    remainder = change - paired.get(key,0)
                    if not remainder:
                        continue
                    value = _futu_consideration(mark * (remainder/change) if mark else None,
                                                remainder, orders[ext].fills.get(key))
                    if not value:
                        held.add(ext)
                    else:
                        debit -= direction * value
            for key,units in paired.items():
                if key[1] == curr and units > 0 and debit > _FUTU_CENTS:
                    price = increases[key] * (units/deltas[key][ext])
                    if abs(debit-price) <= debit:
                        held.add(ext)

    groups = _futu_groups(edges)
    for ext in list(held):
        held.update(groups.get(ext,()))
    # The only permitted one-sided manual operation is confirming the
    # empty source itself. Recipients must fetch again after confirmation.
    return held - empty, groups, transfers, evidence, orders


class Vault:
    """Encrypted local vault. Key and ciphertext are owner-only; never exported."""
    def __init__(self, directory):
        self.directory = Path(directory)
        self.lock = threading.RLock()

    def _fernet(self):
        try:
            from cryptography.fernet import Fernet
        except ImportError:
            raise ConnectorError("保存密钥需要 cryptography，请先安装对应的可选依赖") from None
        self.directory.mkdir(parents=True,exist_ok=True)
        os.chmod(self.directory,0o700)
        key_path = self.directory/"connector.key"
        if not key_path.exists():
            if (self.directory/"connectors.enc").exists():
                raise ConnectorError("密钥文件缺失，未覆盖加密配置；请恢复原密钥文件")
            try:
                fd = os.open(key_path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
            except FileExistsError:
                pass
            else:
                with os.fdopen(fd,"wb") as out:
                    out.write(Fernet.generate_key())
        os.chmod(key_path,0o600)
        return Fernet(key_path.read_bytes())

    def read(self, provider):
        with self.lock:
            path = self.directory/"connectors.enc"
            if not path.exists():
                return {}
            try:
                return json.loads(self._fernet().decrypt(path.read_bytes())).get(provider,{})
            except ConnectorError:
                raise
            except Exception:
                raise ConnectorError("本机密钥库无法解密，请恢复原密钥文件或重新配置连接") from None

    def update(self, provider, values):
        with self.lock:
            cipher = self._fernet()
            path = self.directory/"connectors.enc"
            try:
                data = json.loads(cipher.decrypt(path.read_bytes())) if path.exists() else {}
            except Exception:
                raise ConnectorError("密钥库无法解密，未覆盖原文件") from None
            data[provider] = {**data.get(provider,{}),**values}
            tmp = path.with_suffix(".tmp-"+uuid.uuid4().hex)
            fd = os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
            with os.fdopen(fd,"wb") as out:
                out.write(cipher.encrypt(json.dumps(data).encode()))
            os.replace(tmp,path)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ConnectorError("数据源返回重定向；未向其他地址转发凭据")


def _ssl_opener(*, direct_https=None):
    context = ssl.create_default_context()
    try:
        import certifi
        context = ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        pass
    if direct_https is not None and "https" not in urllib.request.getproxies():
        return direct_https(context)
    return urllib.request.build_opener(NoRedirect(),urllib.request.HTTPSHandler(context=context))


def request_json(url, body=None, headers=None, form=False, method=None):
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme!="https" or parsed.hostname not in ALLOWED_HTTPS_HOSTS:
        raise ConnectorError("接口地址不在允许的官方 HTTPS 地址内")
    payload = None if body is None else (urllib.parse.urlencode(body).encode() if form else json.dumps(body).encode())
    req_headers = {"Accept":"application/json",**(headers or {})}
    if payload is not None:
        req_headers.setdefault("Content-Type","application/x-www-form-urlencoded" if form else "application/json")
    req = urllib.request.Request(url,data=payload,headers=req_headers,method=method)
    opener = _ssl_opener()
    try:
        with opener.open(req,timeout=15) as response:
            raw = response.read(5_000_001)
        if len(raw)>5_000_000:
            raise ConnectorError("响应过大，未导入不完整账户")
        return json.loads(raw)
    except urllib.error.HTTPError as exc:
        err_payload = None
        try:
            err_raw = exc.read(65536)
            err_payload = json.loads(err_raw) if err_raw else None
        except Exception:
            err_payload = None
        raise ConnectorHTTPError(f"官方接口 HTTP {exc.code}；请检查授权、订阅权限和调用额度", exc.code, err_payload) from None
    except OSError as exc:
        if isinstance(exc,ConnectorError):
            raise
        raise ConnectorTransientError("接口连接或响应解析失败，已有持仓保留") from None
    except ValueError as exc:
        if isinstance(exc,ConnectorError):
            raise
        raise ConnectorError("接口连接或响应解析失败，已有持仓保留") from None


def _parse_mcp_sse(raw_text, expected_id):
    for block in re.split(r"\r?\n\r?\n", raw_text):
        data_lines = [line[5:].lstrip() for line in block.splitlines() if line.startswith("data:")]
        if not data_lines:
            continue
        message = _ths_json("\n".join(data_lines), rpc_id=expected_id)
        if isinstance(message, dict) and message.get("id") == expected_id:
            return message
    raise ConnectorError("同花顺 MCP 事件流未返回匹配响应")


def ths_mcp_rpc(token, rpc_body, headers_extra=None, method="POST"):
    req_headers = {
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        **(headers_extra or {}),
    }
    payload = None if rpc_body is None else json.dumps(rpc_body).encode()
    req = urllib.request.Request(THS_MCP_URL, data=payload, headers=req_headers, method=method)
    opener = _ssl_opener()
    try:
        with opener.open(req, timeout=15) as response:
            session_id = response.headers.get("Mcp-Session-Id") or response.headers.get("mcp-session-id")
            content_type = (response.headers.get("Content-Type") or "").lower()
            raw = response.read(5_000_001)
            if len(raw) > 5_000_000:
                raise ConnectorError("同花顺 MCP 响应过大，已中止读取")
            if method == "DELETE" or rpc_body is None or "id" not in rpc_body:
                return {}, session_id
            text = raw.decode("utf-8")
            msg = (_parse_mcp_sse(text, rpc_body["id"]) if "text/event-stream" in content_type
                   else _ths_json(text, rpc_id=rpc_body["id"]))
            if not isinstance(msg, dict) or msg.get("id") != rpc_body["id"] or msg.get("error") or "result" not in msg:
                raise ConnectorError("同花顺 MCP 未能完成只读查询")
            result = msg["result"]
            if not isinstance(result, dict):
                raise ConnectorError("同花顺 MCP 响应结构异常")
            return result, session_id
    except urllib.error.HTTPError as exc:
        raise ConnectorHTTPError(f"同花顺 MCP HTTP {exc.code}；请检查只读授权状态", exc.code) from None
    except (OSError, ValueError) as exc:
        if isinstance(exc, ConnectorError):
            raise
        raise ConnectorError("同花顺 MCP 连接或解析失败，已有持仓保留") from None


_ACCOUNT_PROVIDERS = ('futu', 'schwab', 'ths_ledger')

# Same scope as Store.overview: THS owns linked rows only, the other
# auto-applied brokers own the whole account, including its valuation.
_BROKER_OWNS_POSITION = """EXISTS (
    SELECT 1 FROM account_links a
    WHERE a.account_id=p.account_id AND a.auto_apply=1 AND
    (a.provider IN ('futu','schwab','tos') OR
     (a.provider='ths_ledger' AND EXISTS (
        SELECT 1 FROM position_links l WHERE l.provider=a.provider
        AND l.external_id=a.external_id AND l.position_id=p.id))))"""

_PUBLIC_QUOTES = """SELECT p.*, (SELECT value FROM settings WHERE key=
    CASE WHEN p.provider='fund_nav' THEN 'fund_source' ELSE 'stock_source' END
    ) AS selected_source
    FROM positions p WHERE p.active=1 AND p.is_snapshot=0
    AND p.provider IN ('yahoo','fund_nav') AND NOT EXISTS (
        SELECT 1 FROM position_links t JOIN account_links a
        ON t.provider=a.provider AND t.external_id=a.external_id
        WHERE t.provider IN ('ths_ledger','futu','tos') AND t.position_id=p.id AND a.account_id=p.account_id)
    AND NOT """ + _BROKER_OWNS_POSITION


class Integrations:
    def __init__(self, store):
        self.store = store
        self.vault = Vault(store.path.parent/"private")
        self.lock = threading.RLock()
        self.cache = {}
        self._futu_batch = threading.local()
        self._hithink_last_status_at = 0.0
        self._hithink_last_error = ""
        with store.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS connections(provider TEXT PRIMARY KEY,config TEXT NOT NULL,updated_at TEXT NOT NULL,last_sync TEXT,error TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS external_snapshots(id TEXT PRIMARY KEY,provider TEXT NOT NULL,external_id TEXT NOT NULL,as_of TEXT NOT NULL,payload TEXT NOT NULL,fingerprint TEXT NOT NULL,created_at TEXT NOT NULL,UNIQUE(provider,external_id,fingerprint));
                CREATE TABLE IF NOT EXISTS account_links(provider TEXT NOT NULL,external_id TEXT NOT NULL,account_id TEXT NOT NULL UNIQUE,auto_apply INTEGER NOT NULL DEFAULT 0,last_snapshot TEXT,PRIMARY KEY(provider,external_id));
                CREATE TABLE IF NOT EXISTS position_links(provider TEXT NOT NULL,external_id TEXT NOT NULL,instrument_key TEXT NOT NULL,position_id TEXT NOT NULL,PRIMARY KEY(provider,external_id,instrument_key));
                CREATE TABLE IF NOT EXISTS external_activity(provider TEXT NOT NULL,external_id TEXT NOT NULL,event_key TEXT NOT NULL,payload TEXT NOT NULL,created_at TEXT NOT NULL,PRIMARY KEY(provider,external_id,event_key));
            """)

    def config(self, provider):
        if provider not in CATALOG:
            raise ConnectorError("未知连接器")
        with self.store.db() as db:
            row = db.execute("SELECT config FROM connections WHERE provider=?",(provider,)).fetchone()
        defaults = {key:default for key,_,default in CATALOG[provider]["fields"]}
        return {**defaults,**(json.loads(row[0]) if row else {})}

    def managed_accounts(self, db=None):
        """Accounts whose positions and valuations are owned by a broker sync."""
        with self.store.db() if db is None else nullcontext(db) as db:
            accounts = {r["account_id"]:dict(r) for r in db.execute("""
                SELECT l.account_id,CASE WHEN l.provider='tos' AND s.provider='snaptrade'
                    THEN s.provider ELSE l.provider END AS provider,c.last_sync,COALESCE(c.error,'') AS error
                FROM account_links l LEFT JOIN connections c ON c.provider=l.provider
                LEFT JOIN external_snapshots s ON l.last_snapshot=s.id
                WHERE l.auto_apply=1 AND l.provider IN ('futu','schwab','tos','ths_ledger')
            """)}
            updates = self._account_updates(db) if accounts else {}
            for aid, account in accounts.items():
                update = updates.get(aid)
                if update and update['provider'] == account['provider']:
                    account['error'] = update['error']
                if account['provider'] == 'tos':
                    from schwab_integration import personal_error
                    account['error'] = personal_error(self.store, db, aid) or account['error']
            return accounts

    @staticmethod
    def _account_updates(db):
        row = db.execute("SELECT value FROM settings WHERE key='broker_account_updates'").fetchone()
        return json.loads(row[0]) if row else {}

    def _save_account_update(self, db, provider, aid, outcome, error='', as_of=None, *, ths_repeat=False,
                             valuation_only=False, read_at=None, uploaded_at=None):
        """Keep the last verified observation separate from an attempted read."""
        if provider not in _ACCOUNT_PROVIDERS and provider != 'snaptrade':
            return
        updates = self._account_updates(db)
        if outcome is None:
            if aid not in updates:
                return
            del updates[aid]
        else:
            previous = updates.get(aid, {})
            if previous.get('provider') != provider:
                previous = {}
            checked = now()
            updates[aid] = dict(provider=provider, account_id=aid, outcome=outcome, error=error,
                last_attempt_at=checked,
                last_success_at=previous.get('last_success_at') if error else checked,
                as_of=previous.get('as_of') if error else as_of)
            if error:
                for key in ("applied_at", "uploaded_at", "verified_at", "read_at"):
                    if key in previous:
                        updates[aid][key] = previous[key]
            else:
                updates[aid].update(verified_at=checked, read_at=read_at or as_of,
                                    applied_at=checked if outcome == "updated" else previous.get("applied_at"))
                if uploaded_at:
                    updates[aid]["uploaded_at"] = uploaded_at
                if valuation_only:
                    updates[aid]["valuation_only"] = True
            if provider == "ths_ledger":
                # Keep the original binding compatible. A private observation ID
                # distinguishes even two identical polls within the same second.
                accepted = previous.get("ths_observation", {}).get("fingerprint")
                if ths_repeat:
                    updates[aid]["no_new_upload"] = True
                    if previous.get("last_success_at") and previous.get("as_of") == as_of:
                        updates[aid]["last_success_at"] = previous["last_success_at"]
                if error:
                    if "ths_binding" in previous:
                        updates[aid]["ths_binding"] = previous["ths_binding"]
                else:
                    link = db.execute("""SELECT l.*,s.fingerprint FROM account_links l
                        JOIN external_snapshots s ON s.id=l.last_snapshot
                        WHERE l.account_id=? AND l.provider='ths_ledger'""", (aid,)).fetchone()
                    if link:
                        updates[aid]["ths_binding"] = _ths_binding(db, link)
                        accepted = link["fingerprint"]
                updates[aid]["ths_observation"] = dict(id=uuid.uuid4().hex, fingerprint=accepted)
        if outcome == 'updated':
            # The complete book writer compares the final price against
            # the pre-write book, not the intermediate state of its link.
            self.store.put_setting(db, 'broker_account_updates', updates)
        else:
            self.save_account_updates(db, updates)

    def save_account_updates(self, db, updates):
        # A failed or recovered source can change every holder's selected quote.
        with self.store.watch_close_prices(db):
            self.store.put_setting(db, 'broker_account_updates', updates)

    @staticmethod
    def public_quote_rows(db, *, funds_only=False):
        sql = _PUBLIC_QUOTES + (" AND p.provider='fund_nav'" if funds_only else "")
        return [dict(row) for row in db.execute(sql)]

    @staticmethod
    def market_quotes(db, keys, at):
        """Independent prices already fetched by the normal project quote pass."""
        from portfolio_tools import market_quote_evidence
        for key in keys:
            market, symbol, curr = key
            row = db.execute("""SELECT data,updated_at,error FROM market_profiles
                WHERE provider='yahoo' AND symbol=? AND currency=?""", (symbol, curr)).fetchone()
            if not row:
                continue
            try:
                value = json.loads(row["data"])
                px, dt, source = value["price"], value["quote_date"], value["quote_source"]
                observed = _ths_time(value.get("quote_recorded_at", row["updated_at"]))
                if (not observed or observed > at or value["currency"] != curr
                        or market_quote_evidence(value, symbol, curr, "market_profile")["price"] is None
                        or type(px) not in (int,float) or not 0 < px <= 1e15
                        or not isinstance(source, str) or not source.strip()
                        or source.startswith((BROKER_REUSE_PREFIX, UNIFIED_MARKET_PREFIX))
                        or day(dt) != dt or dt > latest_market_day(market, observed) or latest_market_day(market, dt) != dt
                        or ("symbol" in value and stock_symbol_key(value["symbol"], curr) != key)):
                    continue
            except (ValueError, KeyError, TypeError, OverflowError):
                continue
            yield dict(key=key, price=px, quote_date=dt, quote_source=source, position_id=None,
                       market_quote=True,
                       obs_ts=observed.timestamp(), tier=15 if row["error"] else 30, has_error=bool(row["error"]),
                       market_rank=0, tie_id="market:"+symbol)

    def reference_quote(self, symbol, currency):
        key = stock_symbol_key(symbol, currency)
        if key:
            with self.store.db() as db:
                rows = [dict(r) for r in db.execute("SELECT * FROM positions WHERE active=1")]
                amounts = set(self.store.get_settings(db).get("amount_only_positions", []) or ())
                _, by_key = self.store._stock_winners(db, rows, self.managed_accounts(),
                                                       self.store._broker_owned(db), amounts)
                choices = [q for q in by_key.get(key, ()) if q.get("provider") or
                           (q["tier"] >= 30 and q["quote_date"] <= latest_market_day(key[0]))]
                choices.extend(self.market_quotes(db, [key], _now_dt()))
                return max(choices, key=rank_stock_candidate, default=None)

    @staticmethod
    def preview_quotes(provider, payload):
        source = {"ths_ledger":"uploaded_at", "snaptrade":"positions_as_of"}.get(provider, "as_of")
        observed = _ths_time(payload.get(source), local=provider == "ths_ledger")
        if observed is None:
            return
        for p in payload["positions"]:
            key = stock_valuation_key(p)
            if key and p["price"]:
                carried = bool(p.get("carried_price"))
                dt = p["quote_date"] if carried else latest_market_day(key[0], min(p["quote_date"], latest_market_day(key[0], observed)))
                label = "嘉信 · SnapTrade" if provider == "snaptrade" else CATALOG[provider]["name"]
                yield dict(key=key, price=p["price"], quote_date=dt, provider=provider,
                           quote_source=label+" · 账户快照", position_id=None,
                           tier=15 if carried else 40, obs_ts=observed.timestamp(), has_error=carried,
                           market_rank=_BROKER_MARKET_PRIORITY[key[0]][provider],
                           tie_id=provider+":"+payload["external_id"])

    def verified_broker_stock_quotes(self, db, *, as_of=None, include_manual=False):
        """Return (best_by_key, verified_by_pid) from verified broker snapshots in this ledger only."""
        current_now = _now_dt()
        # SnapTrade retains microseconds. If the ledger clock just serialized
        # this same second, compare with its actual elapsed fraction as well.
        precise = datetime.now(TZ)
        if precise.replace(microsecond=0) == current_now:
            current_now = precise
        today_str = day(as_of) if as_of is not None else current_now.date().isoformat()
        today_date = date.fromisoformat(today_str)
        now_limit = (datetime.combine(today_date, datetime.max.time(), TZ)
                     if as_of is not None else current_now)
        settings = self.store.get_settings(db)
        updates = settings.get("broker_account_updates", {})
        updates = updates if isinstance(updates, dict) else {}
        amount_only_ids = set(settings.get("amount_only_positions", []) or ())
        links = db.execute("""SELECT l.provider, l.external_id, l.account_id, l.last_snapshot,
            s.provider AS snap_provider, s.external_id AS snap_external_id,
            s.as_of, s.payload, s.fingerprint
            FROM account_links l
            JOIN external_snapshots s ON s.id=l.last_snapshot
            WHERE (l.auto_apply=1 OR ?) AND l.last_snapshot IS NOT NULL
              AND l.provider IN ('futu','schwab','tos','ths_ledger')
              AND ((s.provider=l.provider AND s.external_id=l.external_id)
                   OR (l.provider='tos' AND s.provider='snaptrade'))""", (int(include_manual),)).fetchall()
        best, verified_pids = {}, {}
        for link in links:
            try:
                payload = json.loads(link["payload"])
                if (not isinstance(payload, dict) or payload.get("complete") is not True
                        or payload.get("external_id") != link["snap_external_id"]
                        or payload.get("as_of") != link["as_of"]
                        or not isinstance(payload.get("positions"), list)):
                    continue
                digest = hashlib.sha256(json.dumps(payload, sort_keys=True, allow_nan=False).encode()).hexdigest()
                if digest != link["fingerprint"]:
                    continue
                eff_provider = link["snap_provider"]
                as_of_raw = str(link["as_of"] or "").strip()
                read_at, uploaded_at, upload_day = None, None, None
                stamp_dt = None
                as_of_day = None
                if "T" in as_of_raw or " " in as_of_raw:
                    read_dt = datetime.fromisoformat(as_of_raw.replace("Z", "+00:00"))
                    if read_dt.tzinfo is None:
                        continue
                    read_dt = read_dt.astimezone(TZ)
                    skew = timedelta(seconds=5 if eff_provider == "tos" else 0)
                    if read_dt > now_limit + skew or read_dt.date() > today_date:
                        continue
                    read_at = read_dt.isoformat(timespec="seconds")
                    obs_ts = read_dt.timestamp()
                    stamp_dt = read_dt
                else:
                    as_of_day = date.fromisoformat(as_of_raw)
                    if as_of_day > today_date:
                        continue
                    obs_ts = datetime(as_of_day.year, as_of_day.month, as_of_day.day, tzinfo=TZ).timestamp()
                if eff_provider == "ths_ledger":
                    accepted = updates.get(link["account_id"], {}).get("ths_observation", {}).get("fingerprint")
                    if accepted is not None and accepted != digest:
                        continue
                    upload_dt = _ths_time(payload.get("uploaded_at"), local=True)
                    if not upload_dt or not read_at or upload_dt > read_dt:
                        continue
                    uploaded_at = upload_dt.isoformat(timespec="seconds")
                    upload_day = upload_dt.date().isoformat()
                    obs_ts = upload_dt.timestamp()
                    stamp_dt = upload_dt
                elif eff_provider == "snaptrade":
                    pos_raw = str(payload.get("positions_as_of") or "").strip()
                    pos_dt = datetime.fromisoformat(pos_raw.replace("Z", "+00:00"))
                    if pos_dt.tzinfo is None:
                        continue
                    pos_dt = pos_dt.astimezone(TZ)
                    if pos_dt > now_limit or pos_dt.date() > today_date:
                        continue
                    read_at = pos_dt.isoformat(timespec="seconds")
                    obs_ts = pos_dt.timestamp()
                    stamp_dt = pos_dt
            except (ValueError, TypeError, OverflowError, KeyError):
                continue
            owners = dict(db.execute("""SELECT instrument_key, position_id FROM position_links
                WHERE provider=? AND external_id=?""", (link["provider"], link["external_id"])))
            active_rows = {r["id"]: dict(r) for r in db.execute(
                "SELECT * FROM positions WHERE account_id=? AND active=1", (link["account_id"],))}
            upd = updates.get(link["account_id"], {})
            broker_error = bool(isinstance(upd, dict) and upd.get("provider") == eff_provider and upd.get("error"))
            broker_label = ("嘉信 · SnapTrade Personal" if eff_provider == "snaptrade"
                            else CATALOG.get(eff_provider, {}).get("name", eff_provider))
            for item in payload["positions"]:
                if not isinstance(item, dict) or not item.get("symbol"):
                    continue
                pid = owners.get(item.get("key"))
                p = active_rows.get(pid)
                if not p or p.get("is_snapshot") or pid in amount_only_ids:
                    continue
                if any(p.get(k) != item.get(k) for k in ("symbol", "currency", "quantity", "price", "quote_date", "provider")):
                    continue
                skey = stock_valuation_key(p)
                if not skey:
                    continue
                price = p["price"]
                if isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(price) or price <= 0:
                    continue
                try:
                    item_day = date.fromisoformat(str(p["quote_date"])).isoformat()
                except (ValueError, TypeError):
                    continue
                if stamp_dt is not None:
                    market_cap = latest_market_day(skey[0], stamp_dt)
                    base_day = min(item_day, upload_day, market_cap) if upload_day else min(item_day, market_cap)
                    real_date = latest_market_day(skey[0], base_day)
                else:
                    real_date = latest_market_day(skey[0], min(item_day, as_of_day.isoformat()))
                if real_date > today_str:
                    continue
                age_days = (today_date - date.fromisoformat(real_date)).days
                current_market_day = latest_market_day(skey[0], current_now)
                price_error = broker_error or bool(item.get("carried_price"))
                if item.get("carried_price"):
                    real_date = item_day
                    age_days = (today_date - date.fromisoformat(real_date)).days
                is_current = not price_error and real_date >= current_market_day
                candidate = {
                    "key": skey,
                    "market": skey[0],
                    "symbol": skey[1],
                    "currency": skey[2],
                    "price": float(price),
                    "quantity": p["quantity"],
                    "quote_date": real_date,
                    "age_days": age_days,
                    "is_current": is_current,
                    "tier": 15 if price_error else 40,
                    "obs_ts": obs_ts,
                    "has_error": price_error,
                    "market_rank": _BROKER_MARKET_PRIORITY.get(skey[0], {}).get(eff_provider, 10),
                    "provider": eff_provider,
                    "broker_label": broker_label,
                    "read_at": read_at,
                    "uploaded_at": uploaded_at,
                    "account_id": link["account_id"],
                    "position_id": pid,
                    "tie_id": f"{eff_provider}:{link['snap_external_id']}:{pid}",
                }
                verified_pids[pid] = candidate
                prior = best.get(skey)
                if prior is None or rank_stock_candidate(candidate) > rank_stock_candidate(prior):
                    best[skey] = candidate
        return best, verified_pids

    def broker_stock_quote(self, symbol, currency=None, *, max_age_days=None, as_of=None, current_only=False):
        """Return (price, quote_date, currency, source) from a healthy verified broker position, or None."""
        try:
            curr = currency or market_currency(canonical(symbol))
        except ValueError:
            return None
        skey = stock_symbol_key(symbol, curr)
        if not skey:
            return None
        with self.store.db() as db:
            best, _ = self.verified_broker_stock_quotes(db, as_of=as_of)
        candidate = best.get(skey)
        if not candidate or candidate.get("has_error") or candidate["age_days"] < 0:
            return None
        if max_age_days is None:
            from market_calendar import recent
            if not recent(curr, candidate["quote_date"], as_of or _now_dt()):
                return None
        elif candidate["age_days"] > max_age_days:
            return None
        if current_only and not candidate.get("is_current"):
            return None
        return (candidate["price"], candidate["quote_date"], candidate["currency"], format_broker_reuse_source(candidate))

    def write_public_quote(self, expected, *, quote=None, error=None):
        """Compare and write under one SQLite writer lock, never across I/O.

        The full saved row catches same-second edits (including quantity,
        price, source and errors). The query also rechecks ownership and
        the selected feed even if the position itself has not changed.
        """
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(_PUBLIC_QUOTES + " AND p.id=?", (expected['id'],)).fetchone()
            if current is None or dict(current) != expected:
                return False
            listing = stock_valuation_key(expected)
            with self.store.watch_close_prices(db,listing) if listing else nullcontext():
                if error is not None:
                    db.execute("UPDATE positions SET sync_error=? WHERE id=?", (error, expected['id']))
                else:
                    price, dt, currency, source = quote
                    if currency != current['currency'] or dt < (current['quote_date'] or '') or dt > today():
                        raise ValueError('报价币种或日期不匹配，已保留原值')
                    db.execute("""UPDATE positions SET
                        updated_at=CASE WHEN price!=? OR quote_date!=? THEN ? ELSE updated_at END,
                        price=?,quote_date=?,quote_source=?,sync_error='' WHERE id=?""",
                        (price, dt, now(), price, dt, str(source)[:300], expected['id']))
            return True

    def state(self):
        result = []
        with self.store.db() as db:
            rows = {r["provider"]:dict(r) for r in db.execute("SELECT * FROM connections")}
            links = [dict(r) for r in db.execute("SELECT l.*,a.name AS account FROM account_links l JOIN accounts a ON a.id=l.account_id WHERE l.provider!='richeasy'")]
            settings = self.store.get_settings(db)
            activity_count = db.execute("SELECT COUNT(*) FROM external_activity").fetchone()[0]
        for link in links:
            update = settings.get('broker_account_updates', {}).get(link['account_id'])
            if link['auto_apply'] and update and update['provider'] == link['provider']:
                if link['provider'] == 'ths_ledger':
                    update.pop('ths_binding', None)
                    update.pop('ths_observation', None)
                link['sync_status'] = update
        import runtime_policy
        for key, meta in CATALOG.items():
            if key in ('tos','richeasy') and runtime_policy._service:
                continue
            if not runtime_policy.service_allows(key):
                continue
            try:
                saved = self.vault.read(key)
                secret_flags = {f:bool(saved.get(f)) for f,_ in meta["secrets"]}
                if key == "hithink" and key in rows and not secret_flags.get("api_key") and bool(os.environ.get("HITHINK_FINANCE_API_KEY","").strip()):
                    secret_flags["api_key"] = True
                auth = bool(saved.get("refresh_token") or saved.get("access_token")) if key in ("schwab","ths_ledger") else None
                vault_error = ""
            except ConnectorError as exc:
                secret_flags,auth,vault_error = {},False,str(exc)
            row = rows.get(key,{})
            result.append({"id":key,**meta,"config":self.config(key),"configured":key in rows,
                "secret_saved":secret_flags,"authorized":auth,"last_sync":row.get("last_sync"),"error":vault_error or row.get("error","")})
        for provider in result:
            if provider['id']=='tos':
                bridge=settings.get('legacy_binding_tos',{})
                provider['desktop_status']={k:bridge.get(k) for k in ('enabled','label','last_seen','last_success',
                    'last_observed_at','last_error','requested_at','request_id','completed_request_id','failed_request_id')}
        return {"providers":result,"links":links,"file_platforms":FILE_PLATFORMS,"activity_count":activity_count,
            "stock_source":settings.get("stock_source","yahoo"),"fund_source":settings.get("fund_source","eastmoney"),
            "secret_storage":"密钥在本机加密保存；密钥文件仅当前用户可读。整机账户失陷仍可读取，不等同硬件密钥库。"}

    def save(self, provider, data):
        if provider not in CATALOG:
            raise ConnectorError("未知连接器")
        config = self.config(provider)
        for key,_,_ in CATALOG[provider]["fields"]:
            if key in data:
                config[key] = str(data[key]).strip()[:256]
        if provider=="futu":
            config["port"] = int(numeric(config["port"],"端口",1024))
            if config["port"]>65535 or not re.fullmatch(r"[A-Z_]{2,40}",config["security_firm"]):
                raise ConnectorError("OpenD端口或券商枚举无效")
        if provider=="schwab":
            p = urllib.parse.urlparse(config["redirect_uri"])
            if p.scheme!="https" or p.hostname!="127.0.0.1" or p.username or p.password or p.query or p.fragment:
                raise ConnectorError("嘉信回调地址须为 https://127.0.0.1:端口，并与开发者平台完全一致")
        secrets_to_save = {}
        for key,_ in CATALOG[provider]["secrets"]:
            value = str(data.get(key,"")).strip()
            if value:
                if len(value)>8192 or "\n" in value or "\r" in value:
                    raise ConnectorError("密钥格式无效")
                secrets_to_save[key] = value
        with self.lock:
            changed = config!=self.config(provider)
            if provider=="schwab" and (changed or ("client_secret" in secrets_to_save and self.vault.read(provider).get("client_secret")!=secrets_to_save["client_secret"])):
                secrets_to_save.update(refresh_token="",access_token="",expires_at=0,oauth_state="")
            if provider=="ifind" and secrets_to_save:
                secrets_to_save.update(access_token="",expires_at=0)
            if secrets_to_save:
                self.vault.update(provider,secrets_to_save)
            with self.store.db() as db:
                db.execute("INSERT INTO connections(provider,config,updated_at) VALUES(?,?,?) ON CONFLICT(provider) DO UPDATE SET config=excluded.config,updated_at=excluded.updated_at,error=''",(provider,json.dumps(config),now()))
                if changed:
                    for row in db.execute("SELECT account_id FROM account_links WHERE provider=?", (provider,)):
                        self._save_account_update(db, provider, row[0], None)
                    db.execute("UPDATE account_links SET auto_apply=0 WHERE provider=?",(provider,))
            self.cache.clear()
        return {"ok":True}

    def sources(self, data):
        stock, fund = data.get("stock_source","yahoo"),data.get("fund_source","eastmoney")
        if stock not in ("yahoo","futu","hithink","schwab","tushare","ifind") or fund not in ("eastmoney","hithink","tushare"):
            raise ConnectorError("无效数据源")
        for selected in {stock,fund}-{"yahoo","eastmoney"}:
            with self.store.db() as db:
                if not db.execute("SELECT 1 FROM connections WHERE provider=?",(selected,)).fetchone():
                    if selected == "hithink" and os.environ.get("HITHINK_FINANCE_API_KEY","").strip():
                        db.execute("INSERT INTO connections(provider,config,updated_at) VALUES('hithink','{}',?)",(now(),))
                    else:
                        raise ConnectorError("请先保存所选数据源的配置")
        with self.store.db() as db:
            self.store.put_setting(db,"stock_source",stock)
            self.store.put_setting(db,"fund_source",fund)
        self.cache.clear()
        return {"ok":True}

    def required(self, provider, key):
        value = self.vault.read(provider).get(key)
        if not value:
            raise AuthRequired("请先配置 "+CATALOG[provider]["name"]+" 的 "+key)
        return value

    def schwab_start(self):
        require_adapter('schwab')
        cfg = self.config("schwab")
        self.required("schwab","client_secret")
        if not cfg["client_id"]:
            raise ConnectorError("请先填写 App Key")
        nonce = secrets.token_urlsafe(32)
        self.vault.update("schwab",{"oauth_state":nonce,"oauth_started":time.time()})
        return {"url":"https://api.schwabapi.com/v1/oauth/authorize?"+urllib.parse.urlencode({"client_id":cfg["client_id"],"redirect_uri":cfg["redirect_uri"],"state":nonce}),"redirect_uri":cfg["redirect_uri"]}

    def schwab_finish(self, callback_url):
        require_adapter('schwab')
        with self.lock:
            cfg, saved = self.config("schwab"),self.vault.read("schwab")
            p, expected = urllib.parse.urlparse(str(callback_url)),urllib.parse.urlparse(cfg["redirect_uri"])
            query = urllib.parse.parse_qs(p.query)
            if (p.scheme,p.netloc,p.path)!=(expected.scheme,expected.netloc,expected.path) or p.fragment:
                raise ConnectorError("请粘贴与登记回调地址一致的完整回调URL")
            nonce = query.get("state",[""])[0]
            if not saved.get("oauth_state") or not secrets.compare_digest(nonce,saved["oauth_state"]) or time.time()-saved.get("oauth_started",0)>600:
                raise AuthRequired("授权已过期或状态不匹配，请重新开始授权")
            code = query.get("code",[""])[0]
            if not code:
                raise ConnectorError("回调URL缺少授权码")
            self.vault.update("schwab",{"oauth_state":""})
            self._schwab_token({"grant_type":"authorization_code","code":code,"redirect_uri":cfg["redirect_uri"]})
        return {"ok":True}

    def _schwab_token(self, body):
        require_adapter('schwab')
        cfg = self.config("schwab")
        auth = base64.b64encode((cfg["client_id"]+":"+self.required("schwab","client_secret")).encode()).decode()
        token = request_json("https://api.schwabapi.com/v1/oauth/token",body,{"Authorization":"Basic "+auth},form=True)
        if not token.get("access_token"):
            raise ConnectorError("嘉信未返回有效授权，请重新授权")
        values = {"access_token":token["access_token"],"expires_at":time.time()+numeric(token.get("expires_in",1800)),"authorized_at":now()}
        if token.get("refresh_token"):
            values["refresh_token"] = token["refresh_token"]
        self.vault.update("schwab",values)
        return values["access_token"]

    def schwab_request(self, path):
        require_adapter('schwab')
        with self.lock:
            token = self.vault.read("schwab")
            if not token.get("access_token") or token.get("expires_at",0)<time.time()+60:
                access = self._schwab_token({"grant_type":"refresh_token","refresh_token":self.required("schwab","refresh_token")})
            else:
                access = token["access_token"]
            return request_json("https://api.schwabapi.com"+path,headers={"Authorization":"Bearer "+access})

    @staticmethod
    def _ths_redirect_uri(origin=None):
        if isinstance(origin, str) and origin.strip():
            p = urllib.parse.urlparse(origin.strip())
            if ((p.scheme == "https" and p.hostname) or (p.scheme == "http" and p.hostname in ("127.0.0.1","localhost"))) and not (p.username or p.password or p.query or p.fragment):
                return f"{p.scheme}://{p.netloc}/ths-oauth-callback"
        return "http://127.0.0.1:18923/callback"

    def ths_ledger_start(self, origin=None):
        require_adapter('ths_ledger')
        redirect_uri = self._ths_redirect_uri(origin)
        reg = request_json(THS_MCP_ORIGIN + "/oauth2/register", {
            "client_name": "JieFolio",
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        })
        client_id = str((reg or {}).get("client_id") or "").strip()
        if not client_id:
            raise ConnectorError("同花顺投资账本未返回动态客户端标识，请稍后重试")
        nonce = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(32)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        with self.lock:
            self.vault.update("ths_ledger", {
                "pending_client_id": client_id,
                "pending_redirect_uri": redirect_uri,
                "oauth_state": nonce,
                "code_verifier": verifier,
                "oauth_started": time.time(),
            })
            cfg = self.config("ths_ledger")
            with self.store.db() as db:
                db.execute("INSERT INTO connections(provider,config,updated_at) VALUES(?,?,?) ON CONFLICT(provider) DO UPDATE SET updated_at=excluded.updated_at",
                           ("ths_ledger", json.dumps(cfg), now()))
        url = THS_MCP_ORIGIN + "/oauth2/authorize?" + urllib.parse.urlencode({
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": "tools.read",
            "resource": THS_MCP_URL,
            "state": nonce,
            "code_challenge_method": "S256",
            "code_challenge": challenge,
        })
        return {"url": url, "redirect_uri": redirect_uri}

    def _ths_exchange_token(self, client_id, fields, previous=None):
        token = request_json(THS_MCP_ORIGIN + "/oauth2/token", {
            **fields,
            "client_id": client_id,
            "resource": THS_MCP_URL,
        }, form=True)
        access = str((token or {}).get("access_token") or "").strip()
        if not access:
            raise ConnectorError("同花顺投资账本未签发有效访问令牌，请重新授权")
        scope = token.get("scope")
        if isinstance(scope, str) and scope.strip() and "tools.read" not in scope.split():
            raise ConnectorError("同花顺未授予只读账本查询权限（tools.read）")
        refresh = str(token.get("refresh_token") or "").strip() or (previous or {}).get("refresh_token", "")
        expires_in = token.get("expires_in", 1800)
        try:
            ttl = numeric(expires_in, "令牌有效期", 1)
        except ConnectorError:
            ttl = 1800
        values = {
            "client_id": client_id,
            "access_token": access,
            "refresh_token": refresh,
            "expires_at": time.time() + ttl,
            "authorized_at": now(),
        }
        self.vault.update("ths_ledger", values)
        return access

    def ths_ledger_finish(self, callback_url):
        require_adapter('ths_ledger')
        with self.lock:
            saved = self.vault.read("ths_ledger")
            expected_uri = str(saved.get("pending_redirect_uri") or "")
            client_id = str(saved.get("pending_client_id") or "")
            verifier = str(saved.get("code_verifier") or "")
            if not expected_uri or not client_id or not verifier:
                raise ConnectorError("未找到待完成的同花顺授权会话，请重新发起授权")
            p, expected = urllib.parse.urlparse(str(callback_url or "").strip()), urllib.parse.urlparse(expected_uri)
            query = urllib.parse.parse_qs(p.query)
            if (p.scheme, p.netloc, p.path) != (expected.scheme, expected.netloc, expected.path) or p.fragment:
                raise ConnectorError("回调地址与当前同花顺授权会话不匹配，请重新发起授权")
            nonce = query.get("state", [""])[0]
            if not saved.get("oauth_state") or not secrets.compare_digest(nonce, saved["oauth_state"]) or time.time() - saved.get("oauth_started", 0) > 600:
                raise AuthRequired("同花顺授权已过期或状态不匹配，请重新开始授权")
            if query.get("error"):
                raise ConnectorError("同花顺授权未通过或已取消")
            code = query.get("code", [""])[0].strip()
            if not code:
                raise ConnectorError("回调URL缺少同花顺授权码")
            self.vault.update("ths_ledger", {"oauth_state": "", "code_verifier": "", "pending_client_id": "", "pending_redirect_uri": ""})
            self._ths_exchange_token(client_id, {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": expected_uri,
                "code_verifier": verifier,
            }, previous=saved)
            cfg = self.config("ths_ledger")
            with self.store.db() as db:
                db.execute("INSERT INTO connections(provider,config,updated_at,error) VALUES(?,?,?,'') ON CONFLICT(provider) DO UPDATE SET updated_at=excluded.updated_at,error=''",
                           ("ths_ledger", json.dumps(cfg), now()))
        return {"ok": True}

    def _ths_access_token(self, force_refresh=False):
        with self.lock:
            saved = self.vault.read("ths_ledger")
            if not force_refresh and saved.get("access_token") and saved.get("expires_at", 0) > time.time() + 30:
                return saved["access_token"]
            refresh = str(saved.get("refresh_token") or "").strip()
            client_id = str(saved.get("client_id") or "").strip()
            if not refresh or not client_id:
                raise ConnectorError("请先完成同花顺投资账本官方只读授权")
            return self._ths_exchange_token(client_id, {"grant_type": "refresh_token", "refresh_token": refresh}, previous=saved)

    def ths_mcp_call(self, operation):
        require_adapter('ths_ledger')
        def run_once(token):
            protocol_version = "2025-11-25"
            session_headers = {"MCP-Protocol-Version": protocol_version}
            seq = 0
            session_id = None
            try:
                seq += 1
                init_res, sid = ths_mcp_rpc(token, {
                    "jsonrpc": "2.0",
                    "id": seq,
                    "method": "initialize",
                    "params": {"protocolVersion": protocol_version, "capabilities": {}, "clientInfo": {"name": "jiefolio", "version": "0.9.0"}},
                }, session_headers)
                if sid:
                    session_id = sid
                    session_headers["Mcp-Session-Id"] = sid
                negotiated = str(init_res.get("protocolVersion") or protocol_version)
                if negotiated not in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"):
                    raise ConnectorError("同花顺 MCP 协议版本不受支持：" + negotiated[:32])
                session_headers["MCP-Protocol-Version"] = negotiated
                _, sid2 = ths_mcp_rpc(token, {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}, session_headers)
                if sid2 and not session_id:
                    session_id = sid2
                    session_headers["Mcp-Session-Id"] = sid2

                def call_tool(name, arguments):
                    nonlocal seq, session_id
                    seq += 1
                    res, sid_call = ths_mcp_rpc(token, {
                        "jsonrpc": "2.0",
                        "id": seq,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": arguments},
                    }, session_headers)
                    if sid_call and not session_id:
                        session_id = sid_call
                        session_headers["Mcp-Session-Id"] = sid_call
                    if res.get("isError"):
                        raise ConnectorError("同花顺投资账本拒绝该只读查询，请核对账本状态")
                    if res.get("structuredContent") is not None:
                        content_obj = res["structuredContent"]
                    else:
                        parts = res.get("content") if isinstance(res.get("content"), list) else []
                        text_part = next((p.get("text") for p in parts if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str)), None)
                        if text_part is None:
                            raise ConnectorError("同花顺 MCP 工具未返回有效数据")
                        content_obj = _ths_json(text_part)
                    if not isinstance(content_obj, dict):
                        raise ConnectorError("同花顺 MCP 工具返回格式异常")
                    return content_obj

                return operation(call_tool)
            finally:
                if session_id:
                    try:
                        ths_mcp_rpc(token, None, session_headers, method="DELETE")
                    except Exception:
                        pass

        token = self._ths_access_token(force_refresh=False)
        try:
            return run_once(token)
        except ConnectorHTTPError as exc:
            if exc.status != 401 or not self.vault.read("ths_ledger").get("refresh_token"):
                raise
            return run_once(self._ths_access_token(force_refresh=True))

    @staticmethod
    def _ths_ledger_books(call_tool):
        data = call_tool("promptAccountSelection", {"scope": "all"})
        if (data.get("complete", True) is not True or data.get("isComplete", True) is not True
                or any(data.get(k) for k in ("hasMore", "nextPageToken", "nextCursor", "partial", "truncated"))):
            raise ConnectorError("同花顺账本列表返回不完整，请核对授权范围")
        supported = ("fund_key", "manual_id")
        all_groups = (*supported, "rzrq_fund_key", "fund_id", "cust_id")
        if not any(isinstance(data.get(g), list) for g in all_groups):
            raise ConnectorError("同花顺投资账本未返回可识别的账本列表")
        books, seen = [], set()
        for kind in supported:
            rows = data.get(kind)
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                raw_id = str(row.get("id") if row.get("id") is not None else "").strip()
                ext_id = f"{kind}:{raw_id}"
                if not raw_id or ext_id in seen:
                    raise ConnectorError("同花顺账本标识缺失或重复")
                seen.add(ext_id)
                name = str(row.get("name") or "").strip() or "普通股票账本"
                sync_time = str(row.get("lastSyncTime") or "").strip()
                books.append({"kind": kind, "key": raw_id, "external_id": ext_id, "name": name, "last_sync_time": sync_time})
        if not books:
            if isinstance(data.get("rzrq_fund_key"), list) and data.get("rzrq_fund_key"):
                raise ConnectorError("当前仅检测到融资融券账本；同花顺官方只读同步目前仅支持人民币普通股票账本")
            raise ConnectorError("当前同花顺授权下没有可用的普通股票账本；请先在手机同花顺投资账本绑定海通等券商并同步")
        return books

    def _ths_read_values(self, book, values, rows_mv_cny, rows_verified):
        """Choose the order of this read's market values before either total check."""
        def digest(rows):
            return hashlib.sha256(json.dumps(rows, sort_keys=True, allow_nan=False).encode()).hexdigest()

        # JSON distinguishes -0.0 from 0.0, including in a decimal holdRate.
        # Keep the exact witness for an older book already saved with -0.0.
        witness = digest(values)
        negative_zero = any(v == 0 and math.copysign(1, v) < 0 for row in values.values() for v in row[2:4])
        if not rows_verified or (len(values) < 3 and not negative_zero):
            return witness, rows_mv_cny
        with self.store.db() as db:
            anchor = db.execute("""SELECT s.payload FROM account_links l
                JOIN external_snapshots s ON s.id=l.last_snapshot AND s.provider=l.provider
                AND s.external_id=l.external_id WHERE l.provider='ths_ledger'
                AND l.external_id=?""", (book["external_id"],)).fetchone()
        prior = json.loads(anchor["payload"]) if anchor else {}
        upload = _ths_time(book["last_sync_time"], local=True)
        if not upload or upload != _ths_time(prior.get("uploaded_at"), local=True):
            prior = {}
        if negative_zero and witness != prior.get("ths_values"):
            witness = digest({key: (mv, px, 0.0 if cost == 0 else cost, 0.0 if rate == 0 else rate, c1, c2)
                              for key, (mv, px, cost, rate, c1, c2) in values.items()})

        # A permutation can cross the market-value tolerance or the 4-place
        # rounding threshold. Keep the old order, never the old amounts.
        if not prior.get("ths_values"):
            return witness, rows_mv_cny
        order = [p["key"] for p in prior["positions"] if p["symbol"]]
        if len(order) == len(values) and set(order) == values.keys():
            rows_mv_cny = 0.0
            for key in order:
                rows_mv_cny += values[key][0]
        return witness, rows_mv_cny

    def fetch_ths_ledger(self, *, automatic=False, retry_accounts=None):
        wanted = str(self.config("ths_ledger").get("book_id") or "").strip()
        with self.store.db() as db:
            db.execute("BEGIN")
            before = {link["external_id"]: (link["payload"], _ths_revision(db, link))
                      for link in db.execute("""SELECT l.*,s.payload FROM account_links l
                          JOIN external_snapshots s ON s.id=l.last_snapshot AND s.provider=l.provider
                          AND s.external_id=l.external_id WHERE l.provider='ths_ledger'""")
                      if (not automatic or link["auto_apply"])
                      and (retry_accounts is None or link["account_id"] in retry_accounts)}

        def load(call_tool):
            books = self._ths_ledger_books(call_tool)
            if wanted:
                matched = [b for b in books if wanted in (b["external_id"], b["key"], b["name"])]
                if not matched:
                    raise ConnectorError("未找到指定同花顺账本，请核对授权及账本筛选")
                books = matched

            def convert(book, args, data, closed):
                holdings = data.get("holdings")
                if not isinstance(holdings, list):
                    raise ConnectorError("同花顺投资账本未返回持仓列表")
                if ("lastSyncTime" in data and _ths_time(data["lastSyncTime"], local=True) !=
                        _ths_time(book["last_sync_time"], local=True)):
                    raise ConnectorError("同花顺持仓与账本列表的上传时间不一致，请重新获取")
                if any(data.get(field) not in (None, "") and str(data[field]) != value
                       for field, value in args.items()):
                    raise ConnectorError("同花顺返回的账户标识与所选账本不一致")
                if (data.get("complete", True) is not True or data.get("isComplete", True) is not True
                        or any(data.get(k) for k in ("hasMore", "nextPageToken", "nextCursor", "partial", "truncated"))
                        or str(data.get("totalCount", len(holdings))) != str(len(holdings))):
                    raise ConnectorError("同花顺账本持仓返回不完整，请核对账户范围")
                curr = str(data.get("currency") or "CNY").strip().upper()
                if curr not in ("CNY", "RMB", "156"):
                    raise ConnectorError("同花顺投资账本目前仅支持人民币账本")
                if any(isinstance(data.get(k), bool) for k in ("availableFunds", "totalMarketValue", "totalAsset", "totalLiability")):
                    raise ConnectorError("同花顺账本金额格式异常")
                cash = _ths_number(data.get("availableFunds"), "同花顺账本可用资金", -1e15)
                total_asset = _ths_number(data.get("totalAsset"), "同花顺账本总资产")
                total_mv_raw = data.get("totalMarketValue")
                total_mv = None if total_mv_raw in (None, "") else _ths_number(total_mv_raw, "同花顺持仓总市值")
                liability_raw = data.get("totalLiability")
                liability = 0.0 if liability_raw in (None, "") else _ths_number(liability_raw, "同花顺账本负债")
                captured = now()
                observed = _ths_time(captured)
                captured_day = observed.date().isoformat()
                uploaded = _ths_time(book["last_sync_time"], local=True)
                # Preserve a comparison witness for per-row data lost in normalization
                # (e.g. HKD costs or offsetting changes in CNY equivalents). No raw responses.
                values = {}
                warnings = []
                complete = True
                explicit = ("totalCount" in data and (data.get("complete") is True or data.get("isComplete") is True))
                # queryStockPosition is requested for the entire selected book. Only
                # independent, matching account totals can corroborate missing rows.
                verified = total_mv is not None and liability_raw not in (None, "") and liability == 0
                if abs(liability) > 0.01:
                    complete = False
                    warnings.append("账本存在融资或负债余额，暂不自动覆盖现仓")
                rows = []
                rows_mv_cny = 0.0
                seen_codes = set()
                for item in holdings:
                    if not isinstance(item, dict):
                        raise ConnectorError("同花顺持仓行格式异常")
                    sym, pos_curr = _ths_instrument(item)
                    key_id = sym + ":" + pos_curr
                    if key_id in seen_codes:
                        raise ConnectorError("同花顺账本返回重复证券代码：" + sym)
                    seen_codes.add(key_id)
                    raw_code = str(item.get("stockCode") or item.get("code")).strip().upper()
                    code_clean = sym.split(".")[0]
                    stock_name = str(item.get("stockName") or item.get("name") or raw_code).strip() or raw_code
                    if any(isinstance(item.get(k), bool) for k in ("holdQuantity", "count", "marketValue", "value", "currentPrice", "price", "costPrice", "cost")):
                        raise ConnectorError("同花顺返回的持仓数量、价格或市值格式异常")
                    qty = _ths_row_number(item, "holdQuantity", "count", "持仓股数")
                    mv = _ths_row_number(item, "marketValue", "value", "持仓市值", optional=True)
                    px = _ths_row_number(item, "currentPrice", "price", "现价", optional=True)
                    cost_px_raw = _ths_row_number(item, "costPrice", "cost", "成本价", optional=True, minimum=-1e15)
                    cost_units = {str(item[k]).strip().upper() for k in ("costCurrency", "costPriceCurrency")
                                  if item.get(k) not in (None, "")}
                    cost_units = {"CNY" if unit in ("RMB", "156") else unit for unit in cost_units}
                    # HK Connect can report CNY costs. Never book them as HKD.
                    if len(cost_units) > 1 or cost_units - {"CNY", pos_curr}:
                        raise ConnectorError("同花顺成本币种与原币证据不符，请核对")
                    if qty == 0:
                        closed.append((key_id, mv))
                        if mv is None:
                            verified = False
                        if mv is not None and abs(mv) > 0.05:
                            complete = False
                            warnings.append(f"{stock_name}({raw_code}) 股数为0但市值非零，需人工核对")
                        continue
                    native_mv = None if px is None else qty * px
                    if px and native_mv == 0:
                        raise ConnectorError("同花顺持仓原币市值过小，无法核验")
                    if pos_curr == "HKD":
                        if (not explicit and px is None) or px == 0 or mv is None or mv <= 0:
                            complete = False
                            warnings.append(f"港股通标的 {stock_name}({raw_code}) 缺少原币现价或人民币折算市值，暂不自动覆盖")
                            continue
                        implied_fx = mv / native_mv if px else None
                        if implied_fx is not None and not 0.65 <= implied_fx <= 1.25:
                            complete = False
                            warnings.append(f"港股通标的 {stock_name}({sym}) 现价与人民币市值折算比例异常（{implied_fx:.4f}），已阻止自动覆盖")
                            continue
                        row_mv_cny = mv
                    else:
                        if mv is None or (px is None and not explicit) or (px is not None and
                                not _ths_amounts_match(Decimal(str(qty))*Decimal(str(px)), mv)):
                            verified = False
                        if px == 0 or (px is None and not mv):
                            raise ConnectorError(f"{stock_name}({sym}) 缺少有效现价与市值")
                        row_mv_cny = mv if mv is not None else qty * px
                    values[key_id] = (mv, px, _ths_optional_number(cost_px_raw), _ths_optional_number(item.get("holdRate")),
                                      str(item.get("costCurrency", "")).upper(), str(item.get("costPriceCurrency", "")).upper())
                    cost = None
                    if cost_px_raw not in (None, "") and not isinstance(cost_px_raw, bool):
                        try:
                            cost_px = float(cost_px_raw)
                            if math.isfinite(cost_px) and cost_px > 0:
                                if pos_curr == "CNY":
                                    cost = cost_px * qty
                                elif (px is not None and item.get("holdRate") not in (None, "") and not isinstance(item["holdRate"], bool)
                                      and all(str(item.get(field, "HKD")).upper() == "HKD"
                                              for field in ("costCurrency", "costPriceCurrency"))):
                                    hr = float(item["holdRate"])
                                    if math.isfinite(hr) and abs(((px - cost_px) / cost_px) - hr) <= 0.03:
                                        cost = cost_px * qty
                        except (TypeError, ValueError):
                            cost = None
                    if pos_curr == "HKD" and cost is None:
                        warnings.append(f"{sym} 港币成本待核对，股数不变时保留已有原币成本")
                    quote_day = _ths_quote_day(sym, pos_curr, uploaded, observed)
                    carried = self.reference_quote(sym, pos_curr) if px is None else None
                    if carried:
                        px, quote_day = carried["price"], carried["quote_date"]
                    row = position(sym, qty, px, pos_curr, quote_day if px else None, stock_name,
                                   cls="equity", cost=cost, unpriced=px is None)
                    if carried:
                        row["carried_price"] = True
                        warnings.append(f"{sym} 来源未报价，沿用已有行情及原日期")
                    if pos_curr == "CNY" and (code_clean.startswith(("51", "52", "56", "58", "159")) or "ETF" in stock_name.upper()):
                        row["strategy"] = "index"
                    rows.append(row)
                    rows_mv_cny += row_mv_cny
                witness, rows_mv_cny = self._ths_read_values(book, values, rows_mv_cny, verified and complete)
                if total_mv is not None and not _ths_amounts_match(rows_mv_cny, total_mv):
                    complete = False
                    warnings.append("持仓明细市值合计与账本持仓总市值存在偏差，请核对是否有未包含的场内品种或逆回购")
                rows.append(cash_position(cash, "CNY", captured_day))
                if cash < 0:
                    warnings.append("可用资金为负数，已单列为负债；请核对账户资金")
                broker_valuation_total = round(rows_mv_cny + cash, 4)
                # A positive explicit page/count proof plus line-to-MV reconciliation
                # is independent of the broker's net mark. Never use NAV to infer cash.
                balanced = _ths_amounts_match(broker_valuation_total, total_asset)
                verified = verified and complete and (balanced or (explicit and len(rows) > 1))
                if verified and not balanced:
                    warnings.append("券商净额与本次明细估值不同，仅作对照，未调整原币余额")
                verified_cash_only = verified and len(rows) == 1 and cash > 0 and total_mv == 0
                has_hk = any(r["currency"] == "HKD" for r in rows)
                sync_note = f"同花顺投资账本最近上传时间：{book['last_sync_time']}。" if book["last_sync_time"] else "同花顺未返回账本上传时间。"
                scope_note = "港股通持仓按 HKD 原币现价和可核验的原币成本记账，总资产按账本统一汇率折算。" if has_hk else "仅在本次完整账本核对通过后停用已接管的港股通持仓，未接管的外币持仓不变。"
                warnings.append(sync_note + "券商交易或银证转账后，请先在手机同花顺投资账本刷新上传；" + scope_note)
                return {
                    "external_id": book["external_id"],
                    "label": f"同花顺账本 · {book['name']}",
                    "as_of": captured,
                    "ths_values": witness,
                    "ths_row_values": {key:v[0] for key,v in values.items()},
                    "ths_terms": hashlib.sha256(json.dumps(
                        {k:(0.0 if cost == 0 else cost,c1,c2)
                         for k,(_,_,cost,_,c1,c2) in values.items()}, sort_keys=True).encode()).hexdigest(),
                    "ths_closed": [list(r) for r in sorted(closed)],
                    "confirmed_scope": explicit,
                    "ths_price_basis": "upload",
                    "ths_rows_checked": _THS_ROW_CHECK if verified else False,
                    "uploaded_at": book["last_sync_time"] or None,
                    "verified_book": book["external_id"] if verified else None,
                    "total_market_value": total_mv,
                    "positions": rows,
                    "complete": complete,
                    "verified_cash_only": verified_cash_only,
                    "warnings": warnings,
                    "reported_total": total_asset,
                    "broker_valuation_total": broker_valuation_total,
                    "report_currency": "CNY",
                    "activity": [],
                }

            def read(book, args, closed):
                # Transport, routing and authorization failures still stop the group.
                data = call_tool("queryStockPosition", args)
                try:
                    return convert(book, args, data, closed)
                except (ValueError, KeyError, TypeError):
                    if not automatic:
                        raise
                    return dict(external_id=book["external_id"], blocked=True,
                                error="同花顺账本回报不完整或无法核验，保留已有持仓")

            def checked_read(book, args):
                closed = []
                first = read(book, args, closed)
                anchor = before.get(book["external_id"])
                if not anchor or not first.get("verified_book"):
                    return first
                previous, revision = anchor
                try:
                    previous = json.loads(previous)
                    if not isinstance(previous, dict):
                        raise ValueError
                except (ValueError, TypeError):
                    error = "同花顺原快照无法解析，已保留原持仓"
                    if not automatic:
                        raise ConnectorError(error) from None
                    return dict(external_id=book["external_id"], blocked=True, error=error)
                upload = _ths_time(first["uploaded_at"], local=True)
                last = _ths_time(previous.get("uploaded_at"), local=True)
                if not upload or not last or upload < last or (upload != last and upload.date().isoformat() == today()):
                    return first
                try:
                    _ths_book(previous)
                    _, captured = _ths_book(first)
                except (ValueError, KeyError, TypeError):
                    return first  # The preview and writer also check both books.
                reads = _ths_reads_needed(previous, first)
                if not reads:
                    return first
                if reads == 2:
                    # One extra query of the exact book, inside this same authorized session.
                    confirmed_closed = []
                    second = read(book, args, confirmed_closed)
                    if second.get("blocked"):
                        return second
                    try:
                        stamp, checked = _ths_book(second)
                        if (second["external_id"] != first["external_id"] or stamp != upload
                                or checked < captured or sorted(closed) != sorted(confirmed_closed)
                                or first.get("confirmed_scope") != second.get("confirmed_scope")
                                or not _ths_confirmed(first, second)):
                            raise ConnectorError("同花顺同户两次持仓或资金核验不一致，请重新读取")
                    except ConnectorError as exc:
                        if not automatic:
                            raise
                        return dict(external_id=book["external_id"], blocked=True, error=str(exc))
                    first = second
                first["ths_refresh"] = dict(revision=revision, reads=reads)
                return first

            snapshots = []
            for book in books:
                args = {
                    "fundKey": book["key"] if book["kind"] == "fund_key" else "",
                    "manualId": book["key"] if book["kind"] == "manual_id" else "",
                    "rzrqFundKey": "",
                }
                try:
                    account = checked_read(book, args)
                    if not automatic and book["external_id"] in before:
                        account["ths_origin"] = before[book["external_id"]][1]
                    if retry_accounts is None or book["external_id"] in before:
                        snapshots.append(account)
                except _ThsDuplicateContent as exc:
                    if not automatic:
                        raise
                    snapshots.append(dict(external_id=book["external_id"], blocked=True, error=str(exc)))
            return snapshots

        return self.ths_mcp_call(load)

    def futu(self):
        require_adapter('futu')
        try:
            sdk = importlib.import_module("futu")
            sdk.set_futu_debug_model(False)
            return sdk
        except ImportError:
            raise ConnectorError("尚未安装 futu-api，请先安装对应的可选依赖") from None

    def futu_context(self, trade=False):
        require_adapter('futu')
        if not getattr(self.store,"allow_local_broker",True):
            raise AuthRequired("共享服务器的新用户不能访问管理员的本机OpenD；请使用自己的独立连接方式")
        cfg = self.config("futu")
        port, firm = int(cfg["port"]), cfg["security_firm"]
        start = time.monotonic()
        until, endpoint = getattr(self, '_futu_pause', (0, None))
        if endpoint == (port, firm) and start < until:
            raise ConnectorError('OpenD 上次读取未完成，暂缓重复连接')

        # Share the budget across account, quote and profile contexts on this
        # sync thread. Time spent on unrelated providers does not count.
        state = getattr(self.store, 'sync_state', None)
        batch = self._futu_batch if state and state.get('running') else None
        if batch and getattr(batch, 'state', None) is not state:
            batch.state, batch.remaining = state, _FUTU_SECONDS
        seconds = batch.remaining if batch else _FUTU_SECONDS
        if seconds <= 0:
            raise ConnectorError('本批 OpenD 读取已超时，保留上次数据')

        def finished(error):
            if batch:
                batch.remaining -= time.monotonic() - start
            if error:
                self._futu_pause = (time.monotonic() + _FUTU_SECONDS, (port, firm))

        try:
            with socket.create_connection(("127.0.0.1",port),timeout=min(1, seconds)):
                pass
        except OSError:
            if batch:
                batch.remaining -= time.monotonic() - start
            raise ConnectorError("本机OpenD未运行或端口不可达；请启动OpenD并完成官方登录") from None
        sdk = self.futu()
        if trade and getattr(sdk.SecurityFirm,firm,None) is None:
            raise ConnectorError("当前 SDK 不支持该券商枚举，请升级或修改配置")
        return _FutuContext(port, firm, trade, start + seconds, finished)

    @staticmethod
    def futu_rows(result):
        ret,data = result
        if ret!=0:
            raise AuthRequired("OpenD 查询失败，请检查登录、账户权限、版本与接口额度")
        if not hasattr(data,"to_dict"):
            raise ConnectorError("OpenD 返回结构不完整")
        return data.to_dict("records")

    def fetch_futu(self):
        sdk,ctx = self.futu(),self.futu_context(True)
        result = []
        try:
            accounts = self.futu_rows(ctx.get_acc_list())

            def read_account(a, aid):
                def routed(row):
                    if (str(row.get("acc_id", aid)) != aid or row.get("trd_env", "REAL") != "REAL"
                            or row.get("has_more") or row.get("partial") or row.get("truncated")):
                        raise ConnectorError("OpenD 账户归属或范围无法核实")

                def amount(value, label, minimum=0):
                    if isinstance(value, bool):
                        raise ConnectorError("OpenD 数量或金额格式异常")
                    number = numeric(value, label, minimum)
                    if _ths_underflow(value, number):
                        raise ConnectorError("OpenD 数量或金额精度无法核实")
                    return number

                position_rows = self.futu_rows(ctx.position_list_query(acc_id=int(aid),trd_env=sdk.TrdEnv.REAL,refresh_cache=True))
                positions = []
                invalid_market = False
                for p in position_rows:
                    routed(p)
                    if str(p.get("position_side","LONG"))!="LONG":
                        raise ConnectorError("含卖空或衍生品，暂不自动接管该账户")
                    qty = amount(p.get("qty"),"股数")
                    sym = canonical(p["code"])
                    if not re.fullmatch(r"(?:HK\.\d+|(?:SH|SZ)\.\d{6}|US\.[A-Z][A-Z-]*)",str(p["code"])) or (str(p["code"]).startswith("HK.") and int(str(p["code"])[3:])>=10000):
                        raise ConnectorError("当前仅自动接管正股/上市ETF，衍生品需人工核对")
                    if (str(p.get("currency")) != market_currency(sym) or
                            (qty and "market_val" in p and not amount(p["market_val"], "富途证券市值"))):
                        invalid_market = True
                        continue
                    if qty == 0:
                        if amount(p.get("market_val", 0), "富途证券市值") != 0:
                            raise ConnectorError("零股证券仍有市值")
                        continue
                    avg = p.get("average_cost")
                    try:
                        cost = amount(avg,"单位成本")*qty if avg is not None and float(avg)>0 else None
                    except (ValueError,TypeError):
                        cost = None
                    curr = str(p["currency"])
                    px = p.get("nominal_price")
                    quote = self.reference_quote(sym, curr) if px is None and p.get("market_val") else None
                    pending = px is None and not quote and bool(p.get("market_val"))
                    row = position(sym, qty, quote["price"] if quote else None if pending else amount(px, "富途证券现价"),
                                   curr, quote["quote_date"] if quote else None if pending else today(),
                                   p.get("stock_name"), cost=cost, unpriced=pending)
                    if quote:
                        row["carried_price"] = True
                    if "market_val" in p:
                        row["source_market_value"] = amount(p["market_val"], "富途证券市值")
                    positions.append(row)
                for attempt in range(2):
                    funds = self.futu_rows(ctx.accinfo_query(acc_id=int(aid),trd_env=sdk.TrdEnv.REAL,currency=sdk.Currency.HKD,refresh_cache=True))
                    if len(funds)!=1:
                        raise ConnectorError("OpenD 账户资金返回不完整")
                    f = funds[0]
                    routed(f)
                    rows = list(positions)
                    for key,curr in (("hk_cash","HKD"),("us_cash","USD"),("cn_cash","CNY")):
                        if key not in f:
                            raise ConnectorError("OpenD缺少分币种现金字段，请升级后重试")
                        rows.append(cash_position(amount(f[key],key,-1e15),curr,today()))
                    unsupported = any(abs(amount(f.get(k) or 0,k,-1e15))>.01 for k in ("fund_assets","bond_assets","short_mv","pending_asset"))
                    report_currency = str(f.get("currency",""))
                    if report_currency == "CNH":
                        report_currency = "CNY"
                    elif report_currency in ("","None"):
                        markets = set(a.get("trdmarket_auth") or [])
                        report_currency = "USD" if markets=={"US"} else "CNY" if markets=={"CN"} else "HKD"
                    elif report_currency not in ("CNY","HKD","USD"):
                        invalid_market = True
                    native_currencies={p["currency"] for p in rows if abs(_futu_source_amount(p))>1e-10}
                    quotes={}
                    # Older/segregated accounts may not honor currency; preserve the existing strict fallback.
                    if str(f.get("currency")) in ("HKD","USD","CNY","CNH"):
                        quotes[report_currency]=futu_fund_evidence(f)
                        for curr in sorted(native_currencies-{report_currency}):
                            enum=getattr(sdk.Currency,"CNH" if curr=="CNY" else curr,None)
                            if enum is None and curr=="CNY":enum=getattr(sdk.Currency,"CNY",None)
                            if enum is None:raise ConnectorError("SDK缺少核对币种："+curr)
                            converted=self.futu_rows(ctx.accinfo_query(acc_id=int(aid),trd_env=sdk.TrdEnv.REAL,currency=enum,refresh_cache=True))
                            if len(converted)!=1:raise ConnectorError("券商跨币种资金返回不完整")
                            routed(converted[0])
                            quotes[curr]=futu_fund_evidence(converted[0])
                        try:
                            futu_reconciliation_rates(quotes,report_currency,native_currencies)
                        except ConnectorError:
                            if attempt == 1:
                                raise
                            time.sleep(.5)
                            continue
                    break
                response = {"external_id":aid,"label":"富途 · "+str(a.get("uni_card_num") or a.get("acc_id"))[-4:],"as_of":now(),
                    "positions":rows,"complete":not (unsupported or invalid_market),"warnings":["账户含基金、债券、空头或在途资产，当前快照未完整覆盖，禁止自动接管"] if unsupported else [],
                    "reported_total":f.get("total_assets"),"report_currency":report_currency,"activity":[],"broker_fx_quotes":quotes or None}
                if invalid_market:
                    response["warnings"].append("富途市值或币种无法核实，快照不完整，保留原持仓")
                if any(p["asset_class"]=="liability" for p in rows):
                    response["warnings"].append("账户存在负现金余额，已单列为负债并扣除净资产；不计为可投资现金")
                # Executions are evidence only; never replay a cash movement twice.
                if hasattr(ctx,"history_deal_list_query"):
                    try:
                        deals = self.futu_rows(ctx.history_deal_list_query(acc_id=int(aid),trd_env=sdk.TrdEnv.REAL,start=(date.fromisoformat(today())-timedelta(days=30)).isoformat(),end=today()))
                        _futu_deal_page(response,deals,aid,routed)
                    except ConnectorError:
                        response["warnings"].append("近期成交未取得；持仓可预览，收益仍需核对流水")
                if hasattr(ctx,"get_acc_cash_flow"):
                    try:
                        for offset in range(7):
                            dt = (date.fromisoformat(today())-timedelta(days=offset)).isoformat()
                            flows = self.futu_rows(ctx.get_acc_cash_flow(clearing_date=dt,acc_id=int(aid),trd_env=sdk.TrdEnv.REAL))
                            response["activity"].extend({"event_key":"cash:"+str(d["cashflow_id"]),"date":d.get("settlement_date") or d.get("clearing_date"),"type":str(d.get("cashflow_type","")),"amount":numeric(d.get("cashflow_amount"),"流水金额",-1e15),"currency":str(d.get("currency","")),"note":str(d.get("cashflow_remark",""))[:1000]} for d in flows)
                    except ConnectorError:
                        response["warnings"].append("部分近期资金流水未取得；此处不是完整历史流水")
                return response

            for a in accounts:
                if str(a.get("trd_env"))!="REAL" or str(a.get("acc_type")) not in ("CASH","MARGIN"):
                    continue
                if a.get("acc_status") not in (None,"ACTIVE") or a.get("acc_role") not in (None,"NORMAL","MASTER"):
                    continue
                aid = str(a["acc_id"])
                try:
                    result.append(read_account(a, aid))
                except (ValueError, KeyError, TypeError, OverflowError):
                    if len(accounts) == 1:
                        raise
                    # Independent account failures must not discard validated peers.
                    # A broken trade channel is still fatal in ctx.close().
                    result.append(dict(external_id=aid, blocked=True, error="富途该账户的持仓或余额无法核验，原持仓保留"))
            if not result:
                raise ConnectorError("未发现可读取的真实证券账户；请在 OpenD 完成本人登录")
            return result
        finally:
            ctx.close()

    def fetch_schwab(self):
        payload = self.schwab_request("/trader/v1/accounts?fields=positions")
        if not isinstance(payload,list) or not payload:
            raise ConnectorError("嘉信未返回可读取的账户")
        result = []
        try:
            numbers = self.schwab_request("/trader/v1/accounts/accountNumbers")
            hashes = {str(r["accountNumber"]):r["hashValue"] for r in numbers}
        except Exception:
            hashes = {}
        for item in payload:
            a = item["securitiesAccount"]
            if "positions" not in a or "currentBalances" not in a:
                raise ConnectorError("嘉信缺少完整持仓/余额字段，禁止清空原持仓")
            invalid_currency = any(r.get('currency','USD') != 'USD' for r in (a,a['currentBalances']))
            rows = []
            for p in a["positions"]:
                instrument = p["instrument"]
                if any(r.get('currency','USD') != 'USD' for r in (p,instrument)):
                    invalid_currency = True
                    continue
                if instrument.get("assetType") not in ("EQUITY","COLLECTIVE_INVESTMENT","MUTUAL_FUND") or numeric(p.get("shortQuantity",0))>0:
                    raise ConnectorError("嘉信账户含暂不支持的空头、债券或衍生品")
                qty = numeric(p.get("longQuantity"),"股数")
                if not qty:
                    continue
                value = numeric(p.get("marketValue"),"市值")
                avg = p.get("averagePrice")
                cost = None if avg is None else numeric(avg)*qty
                cls = "equity" if instrument.get("assetType")=="EQUITY" else "other"
                rows.append(position(instrument["symbol"],qty,value/qty,"USD",today(),instrument.get("description"),cls=cls,cost=cost))
            balances = a["currentBalances"]
            if "cashBalance" not in balances:
                raise ConnectorError("嘉信未返回真实现金余额，不使用购买力代替")
            cash = numeric(balances["cashBalance"],"嘉信现金")
            rows.append(position("",1,cash,"USD",today(),cls="cash"))
            margin = abs(float(balances.get("marginBalance") or 0))>.01 or abs(float(balances.get("shortBalance") or 0))>.01
            aid = str(a["accountNumber"])
            result.append({"external_id":aid,"label":"嘉信 · "+aid[-4:],"as_of":now(),"positions":rows,"complete":not (margin or invalid_currency),
                "warnings":["账户存在融资/融券余额，需人工核对"] if margin else [],"reported_total":balances.get("liquidationValue"),"report_currency":"USD","activity":[]})
            if invalid_currency:
                result[-1]["warnings"].append("嘉信账户或证券币种不符，快照不完整，保留原持仓")
            if aid in hashes:
                try:
                    end = datetime.now(timezone.utc)
                    query = urllib.parse.urlencode({"startDate":(end-timedelta(days=30)).isoformat(timespec="seconds").replace("+00:00","Z"),"endDate":end.isoformat(timespec="seconds").replace("+00:00","Z")})
                    events = self.schwab_request("/trader/v1/accounts/"+urllib.parse.quote(hashes[aid],safe="")+"/transactions?"+query)
                    if not isinstance(events,list):
                        raise ConnectorError("流水响应不完整")
                    for event in events:
                        key = event.get("activityId") or event.get("transactionId") or hashlib.sha256(json.dumps(event,sort_keys=True).encode()).hexdigest()
                        items = event.get("transferItems") or []
                        symbols = ", ".join(str(i.get("instrument",{}).get("symbol","")) for i in items if i.get("instrument"))
                        result[-1]["activity"].append({"event_key":"transaction:"+str(key),"date":event.get("tradeDate") or event.get("time"),"type":event.get("type"),"amount":event.get("netAmount"),"currency":"USD","symbol":symbols,"note":event.get("description","")})
                except Exception:
                    result[-1]["warnings"].append("近期交易流水未取得；持仓可预览，收益仍需核对流水")
            else:
                result[-1]["warnings"].append("账户哈希未取得，未查询近期交易流水")
        return result

    def tushare(self, name, params, fields):
        require_adapter('tushare')
        response = request_json("https://api.tushare.pro",{"api_name":name,"token":self.required("tushare","token"),"params":params,"fields":fields})
        if response.get("code")!=0:
            raise AuthRequired("Tushare请求未成功；请核对Token、接口积分及频次权限")
        d = response.get("data") or {}
        if not isinstance(d.get("fields"),list) or not isinstance(d.get("items"),list):
            raise ConnectorError("Tushare响应缺少数据字段")
        return [dict(zip(d["fields"],row)) for row in d["items"]]

    def ifind_request(self, name, params):
        with self.lock:
            token = self.vault.read("ifind")
            if not token.get("access_token") or token.get("expires_at",0)<time.time():
                result = request_json("https://quantapi.51ifind.com/api/v1/get_access_token",{}, {"refresh_token":self.required("ifind","refresh_token")})
                token = result.get("data") or {}
                if result.get("errorcode",0)!=0 or not token.get("access_token"):
                    raise AuthRequired("iFinD未返回有效Access Token，请核对Refresh Token")
                self.vault.update("ifind",{"access_token":token["access_token"],"expires_at":time.time()+3600})
            result = request_json("https://quantapi.51ifind.com/api/v1/"+name,params,{"access_token":token["access_token"]})
        if result.get("errorcode",0)!=0:
            raise ConnectorError("iFinD数据请求未成功，请检查账号数据权限和额度")
        return result

    def hithink_api_key(self):
        saved = self.vault.read("hithink").get("api_key")
        if saved:
            return saved
        env_key = os.environ.get("HITHINK_FINANCE_API_KEY", "").strip()
        if env_key:
            return env_key
        raise AuthRequired("请先配置 同花顺金融数据 的 api_key（可在 fuyao.aicubes.cn/admin 获取）")

    def _record_hithink_status(self, error=""):
        """Update connections.last_sync for hithink with throttling on success."""
        try:
            now_mono = time.monotonic()
            if error:
                self._status("hithink", str(error)[:250])
                self._hithink_last_status_at = 0.0
                self._hithink_last_error = str(error)[:250]
            elif (
                self._hithink_last_error
                or self._hithink_last_status_at == 0.0
                or now_mono - self._hithink_last_status_at >= _HITHINK_STATUS_THROTTLE_SECONDS
            ):
                self._status("hithink", "")
                self._hithink_last_status_at = now_mono
                self._hithink_last_error = ""
        except Exception:
            pass

    def hithink_request(self, path, params=None):
        require_adapter('hithink')
        url = HITHINK_API_ORIGIN + path + ("?" + urllib.parse.urlencode(params) if params else "")
        api_key = self.hithink_api_key()
        last_exc = None
        for attempt in range(_HITHINK_MAX_RETRIES + 1):
            try:
                response = request_json(url, headers={"X-api-key": api_key})
            except ConnectorHTTPError as exc:
                body = exc.payload if isinstance(exc.payload, dict) else {}
                msg = str(body.get("message") or "")
                if exc.status == 429 or body.get("code") == 4001:
                    if "daily_limited" in msg:
                        err = "同花顺金融数据今日调用额度已达上限，请明日再试"
                        self._record_hithink_status(err)
                        raise RateLimited(err) from None
                    last_exc = RateLimited("同花顺金融数据请求过快触发限流，请稍后重试")
                    if attempt < _HITHINK_MAX_RETRIES:
                        time.sleep(_HITHINK_BACKOFF_SECONDS[attempt])
                        continue
                    raise last_exc from None
                if exc.status in (401, 403) or body.get("code") in (2001, 2003, 2004):
                    err = "同花顺金融数据 API Key 无效或未获该接口授权（请核对 fuyao.aicubes.cn/admin）"
                    self._record_hithink_status(err)
                    raise AuthRequired(err) from None
                if exc.status == 408 or 500 <= exc.status < 600:
                    last_exc = exc
                    if attempt < _HITHINK_MAX_RETRIES:
                        time.sleep(_HITHINK_BACKOFF_SECONDS[attempt])
                        continue
                raise
            except ConnectorTransientError as exc:
                last_exc = exc
                if attempt < _HITHINK_MAX_RETRIES:
                    time.sleep(_HITHINK_BACKOFF_SECONDS[attempt])
                    continue
                raise
            if not isinstance(response, dict):
                raise ConnectorError("同花顺金融数据响应结构异常")
            code = response.get("code")
            if code == 0:
                self._record_hithink_status("")
                return response.get("data") or {}
            msg = str(response.get("message") or "")
            if code == 4001:
                if "daily_limited" in msg:
                    err = "同花顺金融数据今日调用额度已达上限，请明日再试"
                    self._record_hithink_status(err)
                    raise RateLimited(err)
                last_exc = RateLimited("同花顺金融数据请求过快触发限流，请稍后重试")
                if attempt < _HITHINK_MAX_RETRIES:
                    time.sleep(_HITHINK_BACKOFF_SECONDS[attempt])
                    continue
                raise last_exc
            if code in (2001, 2003, 2004):
                err = "同花顺金融数据 API Key 无效或未获该接口授权（请核对 fuyao.aicubes.cn/admin）"
                self._record_hithink_status(err)
                raise AuthRequired(err)
            raise ConnectorError(f"同花顺金融数据请求未成功（code={code}）")
        raise last_exc or ConnectorError("同花顺金融数据请求失败")

    @staticmethod
    def hithink_thscode(symbol):
        sym = canonical(symbol)
        if market_currency(sym) != "CNY":
            raise ConnectorError("同花顺金融数据当前适配 A 股与人民币场内基金，港美股自动回退其他来源")
        return sym[:-3] + ".SH" if sym.endswith(".SS") else sym

    @staticmethod
    def _hithink_is_exchange_fund(thscode):
        ticker = thscode.split(".", 1)[0]
        return ticker.startswith(("50", "51", "52", "56", "58", "15", "16", "18"))

    def _hithink_stock_quote(self, symbol):
        thscode = self.hithink_thscode(symbol)
        routes = (
            (("/api/fund/market/snapshot", "thscode"), ("/api/a-share/prices/snapshot", "thscodes"))
            if self._hithink_is_exchange_fund(thscode)
            else (("/api/a-share/prices/snapshot", "thscodes"), ("/api/fund/market/snapshot", "thscode"))
        )
        last_err = None
        for path, param in routes:
            try:
                data = self.hithink_request(path, {param: thscode})
                items = data.get("item") if isinstance(data, dict) else None
                if isinstance(items, list) and items:
                    px = _hithink_stock_price(items, thscode)
                    dt = _hithink_stock_day(data)
                    return (px, dt, "CNY", "同花顺金融数据 (Financial-API) · 官方行情快照")
            except ConnectorError as exc:
                last_err = exc
                if isinstance(exc, (AuthRequired, RateLimited)):
                    raise
        if last_err:
            raise last_err
        raise ConnectorError("同花顺金融数据未返回该标的最新行情：" + thscode)

    def _cache_futu_snapshot(self, symbol, row):
        code=futu_code(symbol)
        if str(row.get('code','')).upper()!=code:
            raise IdentityMismatch('富途返回的证券代码不匹配，已保留原报价')
        numeric(row.get('last_price'),'最新价',1e-12)
        day(row.get('update_time'))
        self.cache[('futu_snapshot',canonical(symbol))]=(time.time(),row)
        self.cache.pop(('futu','stock',canonical(symbol)),None)
        return row

    def futu_snapshot(self, symbol, ctx=None):
        key=('futu_snapshot',canonical(symbol));cached=self.cache.get(key)
        if cached and time.time()-cached[0]<60:return cached[1]
        from free_market_sources import retry_with_backoff
        def _transient_futu(exc):
            return isinstance(exc, (TimeoutError, ConnectionError, ConnectorTransientError))
        def _once():
            owned = ctx is None
            c = self.futu_context() if owned else ctx
            try:
                rows = self.futu_rows(c.get_market_snapshot([futu_code(symbol)]))
                if len(rows) != 1:
                    raise BadPayload('富途未返回唯一行情')
                return self._cache_futu_snapshot(symbol, rows[0])
            finally:
                if owned:
                    c.close()
        return retry_with_backoff(_once, retries=2, should_retry=_transient_futu)

    def prime_stock_quotes(self, symbols):
        with self.store.db() as db:selected=self.store.get_settings(db).get('stock_source','yahoo')
        if selected=='hithink':
            equities,etfs,errors,count={},{},[],0
            for symbol in sorted(set(symbols)):
                try:
                    sym=canonical(symbol)
                    if market_currency(sym)!='CNY':continue
                    thscode=self.hithink_thscode(sym)
                    (etfs if self._hithink_is_exchange_fund(thscode) else equities)[thscode]=(symbol,sym)
                except ValueError as exc:errors.append(str(exc))
            for bucket,path,param in ((equities,'/api/a-share/prices/snapshot','thscodes'),(etfs,'/api/fund/market/snapshot','thscode')):
                keys=list(bucket)
                for start in range(0,len(keys),20):
                    batch=keys[start:start+20]
                    try:
                        data=self.hithink_request(path,{param:','.join(batch)})
                        dt=_hithink_stock_day(data)
                        for code in batch:
                            try:
                                px = _hithink_stock_price(data.get('item') or [], code)
                            except ConnectorError as exc:
                                errors.append(str(exc))
                                continue
                            q=(px,dt,'CNY','同花顺金融数据 (Financial-API) · 官方行情快照')
                            orig,canon=bucket[code]
                            self.cache[('hithink','stock',orig)]=(time.time(),q)
                            self.cache[('hithink','stock',canon)]=(time.time(),q)
                            count+=1
                    except ValueError as exc:errors.append(str(exc))
            # Batch-warm A-share PE/PB valuations alongside prices (20 per batch)
            # so subsequent Integrations.profile() calls hit cache instead of N+1 requests.
            eq_keys = list(equities)
            for start in range(0, len(eq_keys), 20):
                batch = eq_keys[start:start+20]
                try:
                    vdata = self.hithink_request('/api/a-share/valuations/snapshot', {'thscodes': ','.join(batch)})
                    ts_now = time.time()
                    for vrow in (vdata.get('item') or [] if isinstance(vdata, dict) else []):
                        if not isinstance(vrow, dict):
                            continue
                        code = str(vrow.get('thscode') or '').upper()
                        if code not in equities:
                            continue
                        vals = {}
                        for out_k, in_k in (('pe_ttm', 'pe_ttm'), ('pb', 'pb_mrq')):
                            raw_v = vrow.get(in_k)
                            if isinstance(raw_v, (int, float)) and not isinstance(raw_v, bool) and math.isfinite(raw_v):
                                vals[out_k] = float(raw_v)
                        orig, canon = equities[code]
                        self.cache[('hithink_val', orig)] = (ts_now, vals)
                        self.cache[('hithink_val', canon)] = (ts_now, vals)
                        self.cache[('hithink_val', code)] = (ts_now, vals)
                except ValueError as exc:
                    errors.append(str(exc))
            return {'cached':count,'errors':errors}
        if selected!='futu':return {'cached':0,'errors':[]}
        markets={};errors=[];count=0
        for symbol in sorted(set(symbols)):
            try:
                code=futu_code(symbol);markets.setdefault(code.split('.')[0],{})[code]=symbol
            except ValueError as exc:errors.append(str(exc))
        if not markets:return {'cached':0,'errors':errors}
        ctx=self.futu_context()
        try:
            # Market-separated groups of 20 also respect HK BMP snapshot limits.
            for codes in markets.values():
                keys=list(codes)
                for start in range(0,len(keys),20):
                    batch=keys[start:start+20]
                    try:
                        rows=self.futu_rows(ctx.get_market_snapshot(batch))
                        for row in rows:
                            code=str(row.get('code','')).upper()
                            if code in codes and code in batch:
                                self._cache_futu_snapshot(codes[code],row);count+=1
                    except ValueError as exc:
                        # Per-symbol queries still run below; one denied market cannot block others.
                        errors.append(str(exc))
        finally:ctx.close()
        return {'cached':count,'errors':errors}

    def quote(self, kind, symbol, fallback):
        with self.store.db() as db:
            settings = self.store.get_settings(db)
        selected = settings.get("fund_source","eastmoney") if kind=="fund" else settings.get("stock_source","yahoo")
        if selected in ("eastmoney","yahoo"):
            direct_public_caller = kind == "stock" and getattr(fallback, "direct_public_quote", False) is True
            if direct_public_caller:
                current_broker = self.broker_stock_quote(symbol, current_only=True)
                if current_broker:
                    return current_broker
            try:
                return fallback(symbol)
            except (ValueError, OSError) as primary:
                if direct_public_caller:
                    fallback_broker = self.broker_stock_quote(symbol, current_only=False)
                    if fallback_broker:
                        return fallback_broker
                # Only the public A-share route has a public backup. An
                # authorized broker error must remain visible to its owner.
                import tencent_market
                if kind != 'stock' or selected != 'yahoo' or not tencent_market.supports(symbol, 'CNY'):
                    raise
                key = ('tencent_backup', kind, canonical(symbol, 'CNY'))
                cached = self.cache.get(key)
                if cached and time.time()-cached[0] < 60:
                    return cached[1]
                try:
                    row = tencent_market.fetch_quote(symbol, 'CNY')
                    quote = tencent_stock_quote(row, 'CNY')
                    self.cache[key] = (time.time(), quote)
                    return quote
                except (ValueError, OSError) as backup:
                    raise ConnectorError('公开行情与A股备用源均未取得：'+str(primary)[:100]+'；'+str(backup)[:100]) from None
        # Providers with narrower market coverage do not replace other markets.
        if kind=="stock" and ((selected=="schwab" and market_currency(symbol)!="USD") or (selected in ("tushare","hithink") and market_currency(symbol)!="CNY")):
            direct_public_caller = getattr(fallback, "direct_public_quote", False) is True
            if direct_public_caller:
                current_broker = self.broker_stock_quote(symbol, current_only=True)
                if current_broker:
                    return current_broker
            try:
                return fallback(symbol)
            except (ValueError, OSError):
                if direct_public_caller:
                    fallback_broker = self.broker_stock_quote(symbol, current_only=False)
                    if fallback_broker:
                        return fallback_broker
                raise
        key = (selected,kind,symbol)
        cached = self.cache.get(key)
        if cached and time.time()-cached[0]<60:
            return cached[1]
        if selected=="futu":
            try:
                row=self.futu_snapshot(symbol)
                quote = (numeric(row["last_price"],"最新价",1e-12),day(row["update_time"]),market_currency(symbol),"富途 OpenAPI · 权限内最新行情")
            except (ConnectorError, ValueError, OSError) as primary:
                # Only transport failures permit a public fallback. Keep
                # entitlement, tenant, validation and gateway failures visible.
                if (not isinstance(primary, (OSError, ConnectorTransientError))
                        or getattr(fallback, "yahoo_direct", False) is True):
                    raise
                import free_market_sources
                tkey = ('tencent_multi', kind, canonical(symbol))
                tcached = self.cache.get(tkey)
                if tcached and time.time()-tcached[0] < 60:
                    return tcached[1]
                try:
                    trow = free_market_sources.fetch_tencent_quote(symbol, market_currency(symbol))
                    quote = tencent_stock_quote(trow)
                    self.cache[tkey] = (time.time(), quote)
                    return quote
                except Exception:
                    raise primary
        elif selected=="hithink":
            if kind=="fund":
                if not re.fullmatch(r"\d{6}", str(symbol or "").strip()):
                    raise ConnectorError("请输入6位公募基金代码")
                thscode = str(symbol).strip() + ".OF"
                data = self.hithink_request("/api/fund/performance/nav-snapshot", {"thscodes": thscode})
                items = data.get("item") if isinstance(data, dict) else None
                row = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else None
                nav_val = row.get("unit_nav") if row else None
                nav_ms = row.get("nav_date") if row else None
                if nav_val is None or nav_ms is None:
                    hist = self.hithink_request("/api/fund/performance/nav", {"thscode": thscode, "nav_type": "unit"})
                    h_items = hist.get("item") if isinstance(hist, dict) else None
                    if not isinstance(h_items, list) or not h_items:
                        raise ConnectorError("同花顺金融数据没有该基金近期正式单位净值")
                    latest_row = h_items[-1]
                    nav_val = latest_row.get("unit_nav")
                    nav_ms = latest_row.get("nav_date")
                quote = (numeric(nav_val, "单位净值", 1e-12), _ms_to_shanghai_day(nav_ms), "CNY", "同花顺金融数据 (Financial-API) · 已公布单位净值")
            else:
                try:
                    quote = self._hithink_stock_quote(symbol)
                except (ConnectorError, ValueError, OSError):
                    import tencent_market
                    import free_market_sources
                    tkey = ('tencent_backup', kind, canonical(symbol, 'CNY'))
                    tcached = self.cache.get(tkey)
                    if tcached and time.time()-tcached[0] < 60:
                        return tcached[1]
                    try:
                        if tencent_market.supports(symbol, 'CNY'):
                            trow = tencent_market.fetch_quote(symbol, 'CNY')
                        else:
                            trow = free_market_sources.fetch_tencent_quote(symbol, 'CNY')
                        quote = tencent_stock_quote(trow, 'CNY')
                        self.cache[tkey] = (time.time(), quote)
                        return quote
                    except (ValueError, OSError):
                        pass
                    fallback_broker = self.broker_stock_quote(symbol, 'CNY', current_only=False)
                    if fallback_broker:
                        return fallback_broker
                    raise
        elif selected=="schwab":
            if market_currency(symbol)!="USD":
                raise ConnectorError("嘉信行情源当前仅接美股/ETF；请为港股选择其他来源")
            result = self.schwab_request("/marketdata/v1/quotes?"+urllib.parse.urlencode({"symbols":symbol,"fields":"quote,reference","indicative":"false"}))
            row = result[symbol]["quote"]
            timestamp = row.get("quoteTime") or row.get("tradeTime")
            if not timestamp:
                raise ConnectorError("嘉信报价缺少交易时间")
            observed = datetime.fromtimestamp(float(timestamp)/1000,timezone.utc)
            if observed > datetime.now(timezone.utc):
                raise ConnectorError("嘉信报价时间在未来")
            dt = observed.astimezone(ZoneInfo(_MARKET_ZONES["US"])).date().isoformat()
            quote = (numeric(row.get("lastPrice"),"最新价",1e-12),day(dt),"USD","嘉信 Market Data · 权限内行情")
        elif selected=="tushare":
            if kind=="fund":
                if not re.fullmatch(r"\d{6}",symbol):
                    raise ConnectorError("请输入6位基金代码")
                rows = self.tushare("fund_nav",{"ts_code":symbol+".OF","start_date":(date.fromisoformat(today())-timedelta(days=20)).strftime("%Y%m%d")},"ts_code,nav_date,unit_nav")
                rows = sorted(rows,key=lambda r:r["nav_date"],reverse=True)
                if not rows:
                    raise ConnectorError("Tushare没有该基金近期正式净值")
                quote = (numeric(rows[0]["unit_nav"],"单位净值",1e-12),day(rows[0]["nav_date"]),"CNY","Tushare Pro · 已公布单位净值")
            else:
                sym = canonical(symbol)
                if market_currency(sym)!="CNY":
                    raise ConnectorError("当前Tushare行情适配仅覆盖A股，港美股请选富途或Yahoo")
                rows = self.tushare("daily",{"ts_code":sym.replace(".SS",".SH"),"start_date":(date.fromisoformat(today())-timedelta(days=20)).strftime("%Y%m%d")},"ts_code,trade_date,close")
                rows = sorted(rows,key=lambda r:r["trade_date"],reverse=True)
                if not rows:
                    raise ConnectorError("Tushare没有该股票近期日线")
                quote = (numeric(rows[0]["close"],"收盘价",1e-12),day(rows[0]["trade_date"]),"CNY","Tushare Pro · 日收盘价")
        elif selected=="ifind":
            sym = canonical(symbol)
            code = sym.replace(".SS",".SH")
            if code.endswith(".HK"):
                code = code[:-3].zfill(5)+".HK"
            result = self.ifind_request("real_time_quotation",{"codes":code,"indicators":"latest,tradeDate,tradeTime"})
            rows = result.get("tables") or []
            if len(rows)!=1:
                raise ConnectorError("iFinD未返回唯一行情")
            table = rows[0].get("table") or {}
            first = lambda key: table[key][0] if isinstance(table.get(key),list) else table.get(key)
            dt = first("tradeDate")
            if not dt:
                dates = rows[0].get("time") or []
                dt = dates[0] if dates else None
            quote = (numeric(first("latest"),"最新价",1e-12),day(dt),market_currency(sym),"同花顺 iFinD · 权限内行情")
        else:
            raise ConnectorError("未支持的数据源")
        self.cache[key] = (time.time(),quote)
        return quote

    def profile(self, symbol, fallback):
        with self.store.db() as db:
            source = self.store.get_settings(db).get("stock_source","yahoo")
        if source == "hithink":
            try:
                sym = canonical(symbol)
            except ConnectorError:
                return fallback(symbol)
            if market_currency(sym) != "CNY":
                return fallback(symbol)
            px, dt, curr, q_source = self.quote("stock", sym, fallback)
            try:
                raw_base = fallback(symbol)
                if raw_base is None:
                    base = {"currency": curr, "ttm_dividend": None, "ttm_as_of": None, "history_complete": False,
                            "split_warning": False, "dividends": [], "dividend_calendar": [],
                            "history_error": "", "calendar_error": "", "analyst_target": {}}
                else:
                    base = dict(raw_base)
            except Exception as exc:
                base = {"currency": curr, "ttm_dividend": None, "ttm_as_of": None, "history_complete": False,
                        "split_warning": False, "dividends": [], "dividend_calendar": [],
                        "history_error": str(exc)[:200] or "公开股息历史暂未取得", "calendar_error": "", "analyst_target": {}}
            base.update(price=px, quote_date=dt, currency=curr, fetched_at=now())
            thscode = self.hithink_thscode(sym)
            if not self._hithink_is_exchange_fund(thscode):
                cached_val = self.cache.get(('hithink_val', sym)) or self.cache.get(('hithink_val', thscode))
                if cached_val and time.time() - cached_val[0] < 60:
                    base.update(cached_val[1])
                else:
                    try:
                        val = self.hithink_request("/api/a-share/valuations/snapshot", {"thscodes": thscode})
                        items = val.get("item") if isinstance(val, dict) else None
                        if isinstance(items, list) and items and isinstance(items[0], dict):
                            vrow = items[0]
                            vals = {}
                            for out_k, in_k in (("pe_ttm", "pe_ttm"), ("pb", "pb_mrq")):
                                raw_v = vrow.get(in_k)
                                if isinstance(raw_v, (int, float)) and not isinstance(raw_v, bool) and math.isfinite(raw_v):
                                    vals[out_k] = float(raw_v)
                            base.update(vals)
                            ts_now = time.time()
                            self.cache[('hithink_val', sym)] = (ts_now, vals)
                            self.cache[('hithink_val', thscode)] = (ts_now, vals)
                    except ConnectorError:
                        pass
                # Fallback to Tencent snapshot for missing A-share PE/PB when HiThink failed or omitted fields.
                if base.get("pe_ttm") is None or base.get("pb") is None:
                    try:
                        import free_market_sources
                        tq = free_market_sources.fetch_tencent_quote(sym, "CNY")
                        if base.get("pe_ttm") is None and tq.get("pe_ttm") is not None:
                            base["pe_ttm"] = float(tq["pe_ttm"])
                        if base.get("pb") is None and tq.get("pb") is not None:
                            base["pb"] = float(tq["pb"])
                    except Exception:
                        pass
            base["source"] = str(base.get("source") or q_source)
            return base
        if source!="futu":
            return fallback(symbol)
        ctx = self.futu_context()
        try:
            row=self.futu_snapshot(symbol,ctx)
            dt,curr = day(row["update_time"]),market_currency(symbol)
            annual = row.get("dividend_ttm")
            annual = None if annual is None or not row.get("equity_valid") else numeric(annual,"TTM每股股息")
            events,calendar,history_error = [],[],""
            if hasattr(ctx,"get_corporate_actions_dividends"):
                ret,data = ctx.get_corporate_actions_dividends(futu_code(symbol))
                if ret==0:
                    for e in data.get("dividend_list",[]):
                        calendar.append({"ex_date":e.get("ex_date"),"record_date":e.get("record_date"),"pay_date":e.get("dividend_payable_date"),"statement":e.get("statement"),"process":e.get("process"),"pub_date":e.get("pub_date")})
                else:
                    history_error = "富途派息日程未取得，可能需升级OpenD或开通权限"
            else:
                history_error = "当前futu-api版本缺少派息日程接口，请升级依赖"
            target = {}
            if hasattr(ctx,"get_research_analyst_consensus"):
                ret, data = ctx.get_research_analyst_consensus(futu_code(symbol))
                if ret==0:
                    target = {k:data.get(k) for k in ("highest","average","lowest","total","update_time_str")}
            def optional(value):
                try:
                    n = float(value)
                    return n if math.isfinite(n) else None
                except (ValueError,TypeError):
                    return None
            target = {key:(value if key=="update_time_str" else optional(value)) for key,value in target.items()}
            return {"price":numeric(row["last_price"],"最新价",1e-12),"quote_date":dt,"currency":curr,"ttm_dividend":annual,"ttm_as_of":dt,
                "history_complete":annual is not None,"split_warning":False,"dividends":events,"dividend_calendar":calendar,"history_error":"" if annual is not None else history_error,
                "calendar_error":history_error,"pe_ttm":optional(row.get("pe_ttm_ratio")),"pb":optional(row.get("pb_ratio")),"analyst_target":target,
                "source":"富途 OpenAPI · 税前TTM；日程按已公告方案，预案仍待实施","fetched_at":now()}
        finally:
            ctx.close()

    def test(self, provider):
        if provider not in CATALOG:
            raise ConnectorError("未知连接器")
        try:
            if provider=="futu":
                ctx = self.futu_context(True)
                try:
                    rows = self.futu_rows(ctx.get_acc_list())
                    result = {"message":f"OpenD已连接，可见{sum(str(r.get('trd_env'))=='REAL' for r in rows)}个真实账户"}
                finally:
                    ctx.close()
            elif provider=="schwab":
                rows = self.schwab_request("/trader/v1/accounts/accountNumbers")
                result = {"message":f"嘉信授权有效，可见{len(rows)}个账户"}
            elif provider=="tushare":
                rows = self.tushare("fund_nav",{"ts_code":"110011.OF","start_date":(date.fromisoformat(today())-timedelta(days=20)).strftime("%Y%m%d")},"ts_code,nav_date,unit_nav")
                if not rows:
                    raise ConnectorError("请求成功但没有基金净值，请核对接口权限")
                result = {"message":"Tushare基金净值接口可用；其他接口权限独立"}
            elif provider=="ifind":
                data = self.ifind_request("real_time_quotation",{"codes":"600036.SH","indicators":"latest,tradeDate"})
                if not data.get("tables"):
                    raise ConnectorError("iFinD没有返回测试标的数据")
                result = {"message":"iFinD沪市行情请求成功；其他市场权限独立"}
            elif provider=="ths_ledger":
                books = self.ths_mcp_call(self._ths_ledger_books)
                names = "、".join(b["name"] for b in books[:3])
                result = {"message":f"同花顺投资账本只读授权有效，可见{len(books)}个股票账本（{names}）"}
            elif provider=="hithink":
                data = self.hithink_request("/api/a-share/prices/snapshot",{"thscodes":"600519.SH"})
                items = data.get("item") if isinstance(data,dict) else None
                if not isinstance(items,list) or not items or numeric(items[0].get("last_price"),"最新价",1e-12)<=0:
                    raise ConnectorError("同花顺金融数据未返回测试标的行情")
                result = {"message":"同花顺金融数据 (Financial-API) 连接正常，A股行情、估值与公募净值可用"}
            else:
                raise ConnectorError("未知连接器")
            self._status(provider,"")
            return {"ok":True,**result}
        except Exception as exc:
            error = str(exc) if isinstance(exc,ConnectorError) else "连接失败；请检查本机网关、接口权限和服务版本"
            self._status(provider,error)
            raise ConnectorError(error) from None

    def _status(self, provider, error):
        with self.store.db() as db:
            db.execute("UPDATE connections SET error=?,last_sync=? WHERE provider=?",(error,now(),provider))

    def fetch(self, provider, *, automatic=False, retry_accounts=None):
        if provider=='richeasy':
            raise ConnectorError("此桌面连接已停用，请使用同花顺投资账本")
        if provider=='tos':
            from schwab_integration import sync
            result = sync(self.store, 'manual')
            if result is None:
                raise ConnectorError('请先启用此只读连接')
            return dict(snapshots=[], **result)
        if provider not in ("futu","schwab","ths_ledger"):
            raise ConnectorError("该平台没有已验证的个人账户接口，请使用文件导入")
        with self.store.db() as db:
            if not db.execute("SELECT 1 FROM connections WHERE provider=?",(provider,)).fetchone():
                raise ConnectorError("请先保存连接配置并完成官方登录/授权")
            if provider in ("ths_ledger","futu"):
                heads = dict(db.execute("""SELECT external_id,MAX(rowid) FROM external_snapshots
                    WHERE provider=? GROUP BY external_id""", (provider,)))
        try:
            if provider == "ths_ledger":
                accounts = self.fetch_ths_ledger(automatic=automatic, retry_accounts=retry_accounts)
            else:
                accounts = self.fetch_futu() if provider=="futu" else self.fetch_schwab()
            if provider == 'futu' and accounts:
                with self.store.db() as db:
                    db.execute("BEGIN")
                    for item in accounts:
                        if item.get("positions"):
                            self._futu_prior_marks(db, item)
                    held, pairs, _, evidence, _ = futu_transfer_plan(db,accounts,lambda curr:self.store.rate(db,curr),staging=True)
                # A private, batch-local marker only restricts writes. It is
                # never authority to admit a missing share. No peer IDs are exposed.
                tokens = {}
                accounts = [dict(a) for a in accounts]
                for item in accounts:
                    external = item['external_id']
                    for field in ("futu_pair","futu_transfer_pending","futu_transfer_legs"):
                        item.pop(field,None)
                    if external in evidence:
                        item["futu_transfer_legs"] = sorted(evidence[external], key=lambda r:r[:2])
                    if external in held:
                        item["futu_transfer_pending"] = True
                    elif external in pairs:
                        members = frozenset({external, *pairs[external]})
                        item['futu_pair'] = tokens.setdefault(members, uuid.uuid4().hex)
            snapshots = []
            for account in accounts:
                try:
                    if provider == "futu" and account.get("blocked"):
                        if automatic:
                            snapshots.append(account)
                            continue
                        account = dict(external_id=account["external_id"], as_of=now(), label="富途 · 待核对",
                                       complete=False, positions=[], warnings=[account["error"]])
                    if automatic and provider == "ths_ledger":
                        if account.get("blocked"):
                            snapshots.append(account)
                            continue
                        # A poll of an unchanged phone book is not another ledger snapshot.
                        # Keep the fresh response in memory until apply rechecks it under lock.
                        with self.store.db() as db:
                            anchor = db.execute("""SELECT s.id,s.payload FROM account_links l
                                JOIN external_snapshots s ON s.id=l.last_snapshot AND s.provider=l.provider
                                AND s.external_id=l.external_id WHERE l.provider='ths_ledger'
                                AND l.external_id=? AND l.auto_apply=1""", (account["external_id"],)).fetchone()
                        upload = _ths_time(account.get("uploaded_at"), local=True)
                        if (anchor and upload and "ths_refresh" not in account
                                and upload == _ths_time(json.loads(anchor["payload"]).get("uploaded_at"), local=True)):
                            snapshots.append(dict(id=anchor["id"], external_id=account["external_id"], _ths_read=account))
                            continue
                    if provider in ("ths_ledger","futu"):
                        # A call that was in flight while a newer preview was saved
                        # must not become the latest preview just by arriving last.
                        with self.store.db() as db:
                            db.execute("BEGIN IMMEDIATE")
                            head = db.execute("""SELECT MAX(rowid) FROM external_snapshots
                                WHERE provider=? AND external_id=?""", (provider,account["external_id"])).fetchone()[0]
                            if head != heads.get(account["external_id"]):
                                raise ConnectorError("读取期间已有较新预览，请重新获取持仓")
                            ident = self.stage(provider, account, _db=db)
                    else:
                        ident = self.stage(provider, account)
                    snapshots.append(self.preview(ident))
                except (ValueError, KeyError, TypeError):
                    if not automatic or not isinstance(account, dict) or 'external_id' not in account:
                        raise
                    snapshots.append(dict(external_id=str(account['external_id']), blocked=True,
                                          error="账户数据无法核验，保留已有持仓"))
            if not automatic:
                self._status(provider,"")
            return {"snapshots":snapshots}
        except Exception as exc:
            error = str(exc) if isinstance(exc,ConnectorError) else "账户响应缺少必要字段或结构改变；原账户保留，请检查接口版本"
            if not automatic:
                self._status(provider,error)
            raise ConnectorError(error) from None

    def _futu_prior_marks(self, db, payload):
        # Never accept a response-supplied witness. Use the same evidence
        # before planning a transfer and when saving a single preview.
        rows = payload["positions"]
        for row in rows:
            row.pop("prior_mark", None)
        mismatches = [r for r in rows if r.get("symbol") and "source_market_value" in r
                      and not r.get("carried_price") and r.get("price") is not None
                      and abs(_futu_exact(numeric(r["quantity"]))*_futu_exact(numeric(r["price"])) -
                              _futu_exact(numeric(r["source_market_value"]))) > _FUTU_CENTS]
        if not mismatches:
            return
        link = db.execute("SELECT account_id,external_id,last_snapshot FROM account_links "
                          "WHERE provider='futu' AND external_id=?", (payload["external_id"],)).fetchone()
        prior = _futu_prior_rows(db,link) if link else None
        if not prior:
            return
        _, owned = self.verified_broker_stock_quotes(db,include_manual=True)
        by_key = {q["key"]:q for q in owned.values() if q["account_id"] == link["account_id"]}
        for r in mismatches:
            quote = by_key.get(stock_valuation_key(r))
            lot = prior.get((r["symbol"], r["currency"]))
            if (lot and lot.corroborated and quote and lot.quantity == quote["quantity"] == r["quantity"]
                    and lot.price == quote["price"]):
                r["prior_mark"] = dict(quantity=lot.quantity,price=lot.price)

    def stage(self, provider, payload, *, _db=None):
        if provider=='richeasy':raise ConnectorError('此桌面连接已停用')
        if provider=='snaptrade' and (_db is None or not _db.in_transaction):
            raise ConnectorError("请使用嘉信只读账户核对流程")
        if not isinstance(payload.get("positions"),list) or len(payload["positions"])>1000:
            raise ConnectorError("持仓响应缺失或过大")
        if provider == "futu":
            with self.store.db() if _db is None else nullcontext(_db) as db:
                self._futu_prior_marks(db, payload)
        # Validate the entire response before making even a staged snapshot visible.
        keys = set()
        for row in payload["positions"]:
            checked = position(row["symbol"],row["quantity"],row["price"],row["currency"],row["quote_date"],row["name"],row["asset_class"],row.get("cost_basis"),row["key"],
                               unpriced=provider in ("ths_ledger","futu") and row["price"] is None)
            if row["key"] in keys:
                raise ConnectorError("同账户同标的重复，需先合并份额")
            keys.add(row["key"])
            if row.get("provider")=="fund_nav":
                if not re.fullmatch(r"\d{6}",row["symbol"]) or row["currency"]!="CNY":
                    raise ConnectorError("场外基金份额代码/币种不匹配")
                checked.update(symbol=row["symbol"],provider="fund_nav",strategy="other")
            elif row.get("provider")=="manual" and row["asset_class"]!="cash":
                checked.update(symbol=row["symbol"],provider="manual",strategy="other")
            if row.get("strategy") in ("direct","index","active","other"):
                checked["strategy"] = row["strategy"]
            row.update(checked)
        day(payload["as_of"])
        clean = json.loads(json.dumps(payload,allow_nan=False))
        fingerprint = hashlib.sha256(json.dumps(clean,sort_keys=True).encode()).hexdigest()
        ident = uuid.uuid4().hex
        # The desktop bridge owns a single writer transaction through its receipt.
        with self.store.db() if _db is None else nullcontext(_db) as db:
            if _db is None and provider in ('tos','schwab','futu'):
                db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT id FROM external_snapshots WHERE provider=? AND external_id=? AND fingerprint=?",(provider,str(clean["external_id"]),fingerprint)).fetchone()
            if old:
                return old[0]
            db.execute("INSERT INTO external_snapshots VALUES(?,?,?,?,?,?,?)",(ident,provider,str(clean["external_id"]),clean["as_of"],json.dumps(clean,ensure_ascii=False),fingerprint,now()))
            for e in clean.get("activity",[]):
                db.execute("INSERT OR IGNORE INTO external_activity VALUES(?,?,?,?,?)",(provider,str(clean["external_id"]),str(e["event_key"]),json.dumps(e,ensure_ascii=False),now()))
        return ident

    def previews(self):
        with self.store.db() as db:
            ids = [r[0] for r in db.execute("""SELECT s.id FROM external_snapshots s
                WHERE s.provider NOT IN ('richeasy','snaptrade') AND rowid=(
                SELECT MAX(rowid) FROM external_snapshots WHERE provider=s.provider AND external_id=s.external_id)
                AND NOT (s.provider='tos' AND EXISTS (SELECT 1 FROM account_links l
                    JOIN external_snapshots x ON l.last_snapshot=x.id WHERE l.provider='tos'
                    AND l.external_id=s.external_id AND x.provider='snaptrade')) ORDER BY s.created_at DESC""")]
        return [self.preview(i) for i in ids]

    def preview(self, ident, account_id=None, *, _db=None, _paired=False):
        with self.store.db() if _db is None else nullcontext(_db) as db:
            raw = db.execute("SELECT * FROM external_snapshots WHERE id=?",(ident,)).fetchone()
            if not raw or raw["provider"]=="richeasy" or (raw["provider"]=="snaptrade" and _db is None):
                raise ConnectorError("持仓预览不存在")
            payload = json.loads(raw["payload"])
            link = db.execute("SELECT * FROM account_links WHERE provider=? AND external_id=?",(raw["provider"],raw["external_id"])).fetchone()
            aid = account_id or (link["account_id"] if link else None)
            current = [dict(r) for r in db.execute("SELECT * FROM positions WHERE account_id=? AND active=1",(aid,))] if aid else []
            replaced_current = current
            projected = payload["positions"]
            existing = current
            repeat = None
            pending = False

            def valuation(rows):
                if any(p["price"] is None for p in rows):
                    return None
                # A missing project FX rate leaves the estimate pending.
                # The source book is reconciled separately in native currency.
                if raw["provider"] not in ("ths_ledger","futu","snaptrade"):
                    return sum(signed_value(p)*self.store.rate(db,p["currency"]) for p in rows)
                try:
                    rates = {curr:self.store.rate(db, curr) for curr in {p["currency"] for p in rows}}
                except ValueError:
                    return None
                return sum(signed_value(p)*rates[p["currency"]] for p in rows)

            try:
                if raw["provider"] == "ths_ledger":
                    _ths_saved(db, raw, payload, link)
                    if aid:
                        replaced_current, _, repeat = ths_scope(db, aid, link, payload, current)
                    else:
                        _ths_book(payload)
                if raw["provider"] == "futu":
                    if payload.get("futu_pair") and not _paired and (not link or link["last_snapshot"] != ident):
                        raise ConnectorError("同批富途转仓须由关联账户一起自动核验，不能单独确认")
                    if (payload["external_id"] != raw["external_id"] or raw["as_of"] != payload["as_of"]
                            or hashlib.sha256(json.dumps(payload,sort_keys=True,allow_nan=False).encode()).hexdigest() != raw["fingerprint"]):
                        raise ConnectorError("富途预览内容已变化，请重新读取")
                if raw["provider"] in ("futu", "snaptrade"):
                    replaced_current = broker_scope(db, raw["provider"], aid, current, payload)
                if raw["provider"] in ("ths_ledger","futu","snaptrade"):
                    existing, projected = self.store.preview_values(db, raw["provider"], repeat or payload, replaced_current)
                native_difference = None
                if raw['provider']=='snaptrade':
                    # Only the private transaction above can preview this source.
                    from schwab_integration import reconcile
                    native_difference = reconcile(payload, lambda c:self.store.rate(db,c), daily=True)
                elif raw['provider'] in ('tos','schwab','futu'):
                    native_difference = broker_reconciliation(raw['provider'],payload,lambda c:self.store.rate(db,c))
                total = valuation(projected)
                reported = payload.get("reported_total")
                if reported is None and raw["provider"] in ("futu","schwab","tos","ths_ledger"):
                    raise ConnectorError("券商未返回账户净资产总额，不能验证完整性，请重试")
                reference = None if reported is None else numeric(reported)
                if reference is not None and raw["provider"] != "ths_ledger":
                    try:
                        reference *= self.store.rate(db,payload["report_currency"])
                    except ValueError:
                        if raw["provider"] not in ("futu","snaptrade"):
                            raise
                        reference = None
                valuation_difference = None if reference is None or total is None else total-reference
                difference=valuation_difference;method="账本统一汇率核对"
                if raw["provider"]=="ths_ledger":
                    native_difference = numeric(payload["broker_valuation_total"]) - reference
                    difference = native_difference
                    method = "同花顺来源内人民币金额核对。港股通按 HKD 原币记账，接管后按统一行情和汇率估值"
                if raw['provider']=='tos':
                    difference=native_difference*self.store.rate(db,payload['report_currency'])
                    method='客户端同次读取核对；持仓估值以客户端最新拉取为准'
                if raw["provider"]=="futu" and payload.get("broker_fx_quotes"):
                    difference=native_difference*self.store.rate(db,payload['report_currency']) if reference is not None else None
                    method="券商同账户跨币种折算核对；总资产仍按账本汇率估值"
                blocked = not payload.get("complete") or (raw["provider"] not in ("ths_ledger","futu","snaptrade")
                    and difference is not None and abs(difference) > max(5,abs(reference)*.001))
                error = "当前适配未完整覆盖该账户，或与券商账户总额不符；请核对在途资产、现金、逆回购、融资和产品范围" if blocked else ""
                if not blocked and any(p["price"] is None for p in projected):
                    pending = True
            except ValueError as exc:
                total,difference,blocked,error = None,None,True,str(exc)
                valuation_difference,native_difference,method=None,None,"核对数据不足"
            applied = bool(link and link["last_snapshot"]==ident)
            preserved_non_cny_count = sum(p["currency"] != "CNY" for p in current) - sum(p["currency"] != "CNY" for p in replaced_current)
            local = valuation(existing)
        preview = {"id":ident,"provider":raw["provider"],"external_id":raw["external_id"],"account_label":payload["label"],"as_of":raw["as_of"],
            "uploaded_at":payload.get("uploaded_at"),"preserved_non_cny_count":preserved_non_cny_count,
            "preserved_count":len(current)-len(replaced_current),
            "positions":projected,"warnings":payload.get("warnings",[]),"total_cny":total,"reconciliation_difference":difference,
            "valuation_difference_cny":valuation_difference,"reconciliation_difference_native":native_difference,"reconciliation_currency":payload.get("report_currency"),"reconciliation_method":method,
            "blocked":blocked,"valuation_pending":pending or total is None and not blocked,"error":error,"account_id":aid,"existing_count":len(replaced_current),"existing_total":local,"applied":applied,
            "auto_apply":bool(link and link["auto_apply"]),"fingerprint":raw["fingerprint"]}
        if raw["provider"] in ("ths_ledger","futu","snaptrade","tos"):
            preview["reported_total"] = payload.get("reported_total")
        if repeat and not applied and not blocked:
            preview.update(no_new_upload=True, checked_at=raw["as_of"], as_of=repeat["as_of"],
                           uploaded_at=repeat["uploaded_at"],
                           warnings=[*preview["warnings"], "手机账本未见新上传，沿用上次接管的日期和持仓。"])
        return preview

    def apply(self, ident, account_id, confirmed=False, auto_apply=False, automatic=False, *,
              expected_link=None, _transfer=None, _deals=None, _ths_read=None, _ths_before=None, _db=None):
        with self.lock, self.store.db() if _db is None else nullcontext(_db) as db:
            if _db is None and db.execute("SELECT 1 FROM external_snapshots WHERE id=? AND provider IN ('tos','schwab','futu')",(ident,)).fetchone():
                db.execute("BEGIN IMMEDIATE")
            preview = self.preview(ident,account_id) if _db is None else self.preview(ident,account_id,_db=db,_paired=_transfer is not None)
            if preview["blocked"]:
                raise ConnectorError(preview["error"])
            if preview["provider"] == "ths_ledger":
                # The preview was read on a different connection. Serialize the final
                # ownership, upload, positions and status checks with the eventual write.
                db.execute("BEGIN IMMEDIATE")
            raw = db.execute("SELECT * FROM external_snapshots WHERE id=?",(ident,)).fetchone()
            if preview["provider"] == "ths_ledger" and (not raw or raw["provider"] != "ths_ledger"
                    or raw["fingerprint"] != preview["fingerprint"]):
                raise ConnectorError("同花顺账本预览已变化，请重新获取")
            payload = json.loads(raw["payload"])
            provider,external = raw["provider"],raw["external_id"]
            if provider=="snaptrade":
                if not (_db is not None and db.in_transaction and automatic and auto_apply
                        and expected_link and expected_link["provider"]=="tos"):
                    raise ConnectorError("请使用嘉信只读账户核对流程")
                # Acquisition and provenance stay distinct. Only the ownership
                # keys belong to the existing managed account.
                provider,external = expected_link["provider"],expected_link["external_id"]
            link = db.execute("SELECT * FROM account_links WHERE provider=? AND external_id=?",(provider,external)).fetchone()
            if raw["provider"] == "tos":
                from schwab_integration import guard_manual
                guard_manual(db, link, ident, automatic)
            if expected_link and (not link or dict(link) != expected_link):
                raise ConnectorError('账户关联或已接管快照发生变化，请重新读取')
            if _ths_before is not None and (not link or dict(link) != _ths_before["link"] or
                    self._account_updates(db).get(account_id) != _ths_before["update"]):
                return {"ok":None,"outcome":"superseded"}
            if provider == "ths_ledger":
                _ths_saved(db, raw, payload, link)
                if _ths_before is not None and _ths_binding(db, link) != _ths_before["binding"]:
                    raise ConnectorError("读取期间同花顺持仓关联或成本发生变化，请核对")
                if bool(link and link["auto_apply"]) != preview["auto_apply"]:
                    raise ConnectorError("同花顺账本自动同步设置已变化，请重新获取")
            if _ths_read is not None:
                if not automatic or provider != "ths_ledger" or not link or link["last_snapshot"] != ident:
                    raise ConnectorError("同花顺账本关联已变化，请重新获取")
                payload = _ths_read
                if external != payload.get("external_id"):
                    raise ConnectorError("同花顺账本与预览不匹配，请重新获取")
            if not db.execute("SELECT 1 FROM accounts WHERE id=?",(account_id,)).fetchone():
                raise ConnectorError("请先选择或创建一个本地账户")
            if link and link["account_id"]!=account_id:
                raise ConnectorError("该外部账户已关联其他本地账户，不允许静默换绑")
            other = db.execute("SELECT * FROM account_links WHERE account_id=? AND provider!='richeasy'",(account_id,)).fetchone()
            if other and (other["provider"],other["external_id"])!=(provider,external):
                raise ConnectorError("本地账户已由另一个连接管理，不能重复接管")
            if automatic and (not link or not link["auto_apply"]):
                raise ConnectorError("该账户未开启自动持仓同步")
            if not automatic and not confirmed:
                raise ConnectorError("请确认本期快照接管该账户，原历史快照及流水会保留")
            # Personal evidence is dated by the verified session and both
            # upstream clocks in the same transaction, not today's wall date.
            if raw["provider"] != "snaptrade" and (_ths_read["as_of"] if _ths_read is not None else raw["as_of"])[:10]!=today():
                # A fresh desktop read can cross midnight in transit. Keep its true as_of.
                if provider!="tos" or raw["as_of"][:10]>today():
                    raise ConnectorError("只允许接管今天采集的账户快照，请重新获取/导入")
                from desktop_observations import observation_time
                try:
                    observation_time(raw["as_of"])
                except ValueError:
                    raise ConnectorError("只允许接管今天采集的账户快照，请重新获取/导入") from None
            if not link and provider in ("futu", "ths_ledger") and db.execute("""SELECT 1
                    FROM external_snapshots WHERE provider=? AND external_id=?
                    AND rowid>(SELECT rowid FROM external_snapshots WHERE id=?)""",
                    (provider,external,ident)).fetchone():
                raise ConnectorError("该账户已有较新预览，请重新读取")
            if link and link["last_snapshot"]:
                prior = db.execute("SELECT rowid,as_of FROM external_snapshots WHERE id=?",(link["last_snapshot"],)).fetchone()
                current_id = db.execute("SELECT rowid FROM external_snapshots WHERE id=?",(ident,)).fetchone()[0]
                older = prior and (datetime.fromisoformat(raw["as_of"]) < datetime.fromisoformat(prior[1])
                                   if provider == "tos" else raw["as_of"] < prior[1])
                if (provider == "futu" and link["last_snapshot"] != ident and
                        db.execute("SELECT 1 FROM external_snapshots WHERE provider='futu' AND external_id=? AND rowid>?",
                                   (external, current_id)).fetchone()):
                    raise ConnectorError("富途已有较新预览，请重新读取")
                if prior and (current_id<prior[0] or older):
                    raise ConnectorError("预览早于已接管快照，已拒绝回退")
                if link["last_snapshot"]==ident and provider != "ths_ledger":
                    if provider == "tos" and link["auto_apply"] and not auto_apply:
                        from schwab_integration import invalidate
                        invalidate(db, self.store)
                    db.execute("UPDATE account_links SET auto_apply=? WHERE provider=? AND external_id=?",(int(auto_apply),provider,external))
                    self._save_account_update(db, provider, account_id, 'unchanged' if auto_apply else None,
                                              as_of=raw["as_of"])
                    return {"ok":True,"unchanged":True}
            if provider == "futu" and link and link["last_snapshot"] and not automatic:
                # A preview created before the upgrade may lack the hold.
                # Recheck before replacing the account under this same lock.
                held, _, _, _, orders = futu_transfer_plan(db, [payload], lambda curr:self.store.rate(db,curr))
                _deals = orders.get(external)
                if external in held:
                    raise ConnectorError(_FUTU_TRANSFER_ERROR)
            active = [dict(r) for r in db.execute("SELECT * FROM positions WHERE account_id=? AND active=1",(account_id,))]
            if provider == "ths_ledger":
                managed_active, links, repeat = ths_scope(db, account_id, link, payload, active)
                if (_ths_read is not None or preview.get("no_new_upload") or preview["applied"]) and not repeat:
                    raise ConnectorError("同花顺账本关联已变化，请重新获取")
                last = self._account_updates(db).get(account_id, {})
                if last.get("provider") == provider and (last.get("error") or not repeat or _ths_read is not None):
                    attempted = _ths_time(last.get("last_attempt_at"))
                    captured = _ths_time(payload["as_of"])
                    if not attempted or captured < attempted or (last.get("error") and not automatic and captured == attempted):
                        raise ConnectorError("同花顺已有较新回报，请重新获取持仓")
                if link and (not automatic or not repeat) and db.execute("""SELECT 1 FROM external_snapshots
                        WHERE provider='ths_ledger' AND external_id=? AND rowid>?""",
                        (external, current_id)).fetchone():
                    raise ConnectorError("同花顺已有较新预览，请重新获取持仓")
                if repeat:
                    if bool(link["auto_apply"]) != bool(auto_apply):
                        db.execute("UPDATE account_links SET auto_apply=? WHERE provider=? AND external_id=?",
                                   (int(auto_apply),provider,external))
                    self._save_account_update(db, provider, account_id, 'unchanged' if auto_apply else None,
                                              as_of=repeat["as_of"], ths_repeat=True, read_at=payload["as_of"],
                                              uploaded_at=repeat["uploaded_at"])
                    return dict(ok=True, unchanged=True, no_new_upload=True, as_of=repeat["as_of"],
                                uploaded_at=repeat["uploaded_at"])
            else:
                managed_active = broker_scope(db, raw["provider"], account_id, active, payload)
                links = {r["instrument_key"]:r["position_id"] for r in db.execute("SELECT * FROM position_links WHERE provider=? AND external_id=?",(provider,external))}
            if provider == "futu" and _deals is None:
                _deals = _futu_fills(db,link,payload)
            noncash = [p for p in payload["positions"] if p["asset_class"] not in ("cash","liability") and p["quantity"]>0]
            if automatic and noncash and raw["provider"] in ("snaptrade", "futu"):
                # A balanced subset may still have lost a whole line. Never
                # close a linked security without proceeds or a replacement.
                old_shares = {(r["symbol"], r["currency"]): r["quantity"] for r in managed_active if r["symbol"]}
                new_shares = {(r["symbol"], r["currency"]): r["quantity"] for r in noncash}
                balances = {r["currency"]:signed_value(r) for r in managed_active if not r["symbol"]}
                missing = old_shares.keys() - new_shares.keys()
                if _transfer:
                    missing = {k for k in missing if _transfer.get(k) != -_futu_exact(old_shares[k])}
                if missing and raw["provider"] == "futu":
                    _futu_check_exits(db, link, managed_active, payload, missing, _transfer or {},
                                      lambda curr:self.store.rate(db,curr), _deals)
                elif (missing and not any(q > old_shares.get(k,0) for k,q in new_shares.items())
                        and not any(not r["symbol"] and signed_value(r) > balances.get(r["currency"],0)
                                    for r in payload["positions"])):
                    raise ConnectorError("缺少原证券且未见现金增加或换仓，保留原持仓")
            if automatic and any(p["asset_class"] not in ("cash","liability") and p["quantity"]>0 for p in managed_active) and not noncash:
                cash_ok = (provider=="tos" and verified_tos_cash_only(payload)) or (provider=="ths_ledger" and verified_ths_cash_only(payload))
                if not cash_ok:
                    raise ConnectorError("外部持仓变为空仓，需手动预览确认后才清空现仓")
            # Brokers provide a stock of assets, not a statement of external
            # movements. Price, FX and internal trades never determine a deposit.
            def units(rows):
                return sorted((p["currency"], p["symbol"], p["quantity"] if p["symbol"] else signed_value(p))
                              for p in rows if p["symbol"] or signed_value(p))
            native_book = raw["provider"] in ("ths_ledger","futu","snaptrade")
            same_units = native_book and units(managed_active) == units(payload["positions"])
            prior_prices = self.store.closing_prices(db) if same_units and link else None
            # A projected mark, e.g. from a second account on relink, is
            # not a cash-flow basis for an originally unpriced holding.
            pending = any(p["price"] is None for p in payload["positions"])
            infer_flow = (not pending and all(p["price"] is not None for p in managed_active)
                          and preview["total_cny"] is not None and preview["existing_total"] is not None
                          and not (native_book and (link or same_units)))
            if infer_flow:
                before = sum(signed_value(p)*self.store.rate(db,p["currency"]) for p in managed_active)
            old_by_id = {p["id"]:p for p in active}
            keep,quantity_adjustment,structural = set(),0.0,not bool(link)
            cost_changed = False
            if pending:
                self.store.allow_pending_quotes(db)
            for incoming in payload["positions"]:
                pid = links.get(incoming["key"])
                old = old_by_id.get(pid)
                if provider in ('tos','schwab','futu') and old and (
                        old['currency'] != incoming['currency'] or old['symbol'] != incoming['symbol']
                        or (old['symbol'] and old['asset_class'] in ('cash','liability'))):
                    raise ConnectorError('券商关联持仓币种或类型冲突，保留上次完整账户')
                if provider == "ths_ledger" and pid and not old:
                    old = db.execute("SELECT * FROM positions WHERE id=? AND account_id=? AND active=0", (pid, account_id)).fetchone()
                    if not old or old["currency"] != incoming["currency"] or old["symbol"] != incoming["symbol"]:
                        raise ConnectorError("历史持仓与同花顺证券不一致，请核对")
                if not old and not link and provider != "ths_ledger":
                    matches = [p for p in managed_active if not p["is_snapshot"] and p["currency"]==incoming["currency"] and p["symbol"]==incoming["symbol"] and p["asset_class"]==incoming["asset_class"]]
                    if not matches and incoming["key"].startswith("cash:"):
                        matches = [p for p in managed_active if p["currency"]==incoming["currency"] and p["asset_class"]==incoming["asset_class"] and not p["symbol"]]
                    if len(matches)==1:
                        old,pid = matches[0],matches[0]["id"]
                data = {**incoming,"account_id":account_id,"quote_symbol":incoming["symbol"],"is_snapshot":False,
                    "include_allocation":incoming["asset_class"]!="liability","quote_source":CATALOG.get(provider,{}).get("name",FILE_PLATFORMS.get(provider,provider))+" · 账户快照", "investment_style":"other","issuer":""}
                if provider=='tos' and incoming.get('quote_source'):
                    data['quote_source']=incoming['quote_source']
                if raw['provider']=='snaptrade' and not incoming['symbol']:
                    from schwab_integration import CASH_SOURCE
                    data['quote_source']=CASH_SOURCE
                if old:
                    # Preserve user classification/tags; do not guess that every ETF is an equity ETF.
                    cash_balance = incoming["key"].startswith("cash:")
                    preserved = ("region",) if cash_balance else ("asset_class","strategy","region","investment_style","issuer","include_allocation")
                    for key in preserved:
                        data[key] = old[key]
                    if incoming.get("cost_basis") is None and old["active"]:
                        data["cost_basis"] = old["cost_basis"] if incoming["quantity"]==old["quantity"] else None
                    cost_changed |= data.get("cost_basis") != old["cost_basis"]
                    if not old["active"]:
                        # A repurchase is a new lot. Retain classification, not the sold lot's value/cost.
                        structural = True
                        if infer_flow:
                            quantity_adjustment += signed_value(incoming)*self.store.rate(db,incoming["currency"])
                    elif infer_flow and cash_balance:
                        quantity_adjustment += (signed_value(incoming)-signed_value(old))*self.store.rate(db,incoming["currency"])
                    elif infer_flow:
                        quantity_adjustment += (incoming["quantity"]-old["quantity"])*old["price"]*self.store.rate(db,incoming["currency"])
                    structural |= incoming["quantity"]!=old["quantity"] or (cash_balance and signed_value(incoming)!=signed_value(old))
                    # The source clocks were verified independently. A market
                    # reference day is not the time a holding was observed.
                    if not native_book and not cash_balance and (incoming["quote_date"] or "") < (old["quote_date"] or ""):
                        raise ConnectorError("外部价格日期早于已有估值，未覆盖")
                    columns = [k for k in ("name","symbol","quote_symbol","quantity","price","currency","cost_basis","provider","quote_date","quote_source","is_snapshot","asset_class","strategy","region","investment_style","issuer","include_allocation")]
                    db.execute("UPDATE positions SET "+",".join(k+"=?" for k in columns)+",updated_at=?,sync_error='',active=1 WHERE id=?",(*[data[k] for k in columns],now(),pid))
                else:
                    structural = True
                    pid = self.store.insert_position(db,data)
                    if infer_flow:
                        quantity_adjustment += signed_value(incoming)*self.store.rate(db,incoming["currency"])
                keep.add(pid)
                db.execute("INSERT INTO position_links VALUES(?,?,?,?) ON CONFLICT(provider,external_id,instrument_key) DO UPDATE SET position_id=excluded.position_id",(provider,external,incoming["key"],pid))
            for p in managed_active:
                if p["id"] not in keep:
                    structural = True
                    if infer_flow:
                        quantity_adjustment -= signed_value(p)*self.store.rate(db,p["currency"])
                    db.execute("UPDATE positions SET active=0,updated_at=? WHERE id=?",(now(),p["id"]))
            if not link and infer_flow:
                quantity_adjustment = preview["total_cny"]-before
            if abs(quantity_adjustment)>.000001:
                self.store.adjustment(db,quantity_adjustment,"外部持仓同步差额（资金流/公司行为待核对，非已核实收益）")
            if provider == 'ths_ledger':
                prior = db.execute("SELECT * FROM account_links WHERE provider='richeasy' AND account_id=?", (account_id,)).fetchone()
                if prior:
                    retired = self.store.get_settings(db).get('legacy_binding_richeasy',{})
                    retired.setdefault('archived_links',[]).append(dict(prior))
                    self.store.put_setting(db,'legacy_binding_richeasy',retired)
                    db.execute("DELETE FROM account_links WHERE provider='richeasy' AND account_id=?", (account_id,))
            if provider == "futu":
                _futu_accept_deals(db,payload,_deals.claims)
            if provider == "futu" and link and link["last_snapshot"]:
                # The linked book still identifies the pre-write units.
                _futu_outstanding(db, *_futu_books(db), applying=payload)
            db.execute("INSERT INTO account_links VALUES(?,?,?,?,?) ON CONFLICT(provider,external_id) DO UPDATE SET auto_apply=excluded.auto_apply,last_snapshot=excluded.last_snapshot",(provider,external,account_id,int(auto_apply),ident))
            valuation_only = same_units and not cost_changed
            self._save_account_update(db, provider, account_id, 'updated' if auto_apply else None,
                                      as_of=raw["as_of"], valuation_only=valuation_only, uploaded_at=payload.get("uploaded_at"))
            if structural and not same_units:
                self.store.put_setting(db,"cashflows_verified",False)
            if native_book and (not valuation_only or structural or
                                prior_prices is not None and prior_prices != self.store.closing_prices(db)):
                self.store.mark_close_pending(db)
        if _db is not None:
            return {"ok":True, "valuation_only":valuation_only}  # The caller commits and captures after the receipt.
        if valuation_only:
            return {"ok":True,"committed":True,"valuation_only":True,
                    "message":"本次仅更新估值，证券份额和原币余额未变", **self.store.capture_after_update()}
        return {"ok":True,"committed":True,"message":"已接管本期持仓；历史记录保留，资金流与公司行为仍待核对",
                **self.store.capture_after_update()}

    def unlink(self, provider, external_id):
        with self.lock,self.store.db() as db:
            if provider=='richeasy':raise ConnectorError('此桌面连接已停用')
            if provider=='tos':
                from schwab_integration import invalidate
                db.execute("BEGIN IMMEDIATE")
                invalidate(db)
                key='legacy_binding_'+provider
                state=self.store.get_settings(db).get(key,{})
                if state.get('client_account_id')!=external_id:raise ConnectorError('桌面连接账户不匹配')
                state['enabled']=False;self.store.put_setting(db,key,state)
            linked = db.execute("SELECT account_id FROM account_links WHERE provider=? AND external_id=?",
                                (provider, external_id)).fetchone()
            if linked:
                self._save_account_update(db, provider, linked[0], None)
                if provider == 'tos':
                    self._save_account_update(db, 'snaptrade', linked[0], None)
            db.execute("DELETE FROM account_links WHERE provider=? AND external_id=?",(provider,external_id))
            db.execute("DELETE FROM position_links WHERE provider=? AND external_id=?",(provider,external_id))
        return {"ok":True,"message":"已停止该账户自动同步；现仓、历史快照和流水均保留"}

    def _futu_apply_batch(self, links, snapshots):
        """Recompute all legs under the write lock and commit each group atomically."""
        targets = {r["external_id"]: r for r in links}
        outcomes, data = {}, {}
        with self.lock, self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            for ext, matches in snapshots.items():
                if len(matches) == 1 and matches[0].get("id"):
                    row = db.execute("SELECT payload FROM external_snapshots WHERE provider='futu' AND id=? AND external_id=?",
                                     (matches[0]["id"], ext)).fetchone()
                    if row:
                        data[ext] = json.loads(row[0])
            held, pairs, transfers, evidence, orders = futu_transfer_plan(db, list(data.values()), lambda c:self.store.rate(db,c))
            for ext, item in data.items():
                if ext in outcomes or ext not in targets:
                    continue
                peers = pairs.get(ext, set())
                token = item.get("futu_pair")
                members = [ext, *sorted(peers)]
                if (ext in held or bool(token) != bool(peers) or
                        token and any(p in held or p not in targets or data[p].get("futu_pair") != token
                                      or data[p].get("futu_transfer_legs") != sorted(evidence[p], key=lambda r:r[:2])
                                      for p in members)):
                    outcomes[ext] = dict(error=_FUTU_TRANSFER_ERROR)
                    continue
                db.execute("SAVEPOINT futu_accounts")
                try:
                    for key in members:
                        link = targets[key]
                        outcomes[key] = self.apply(snapshots[key][0]["id"], link["account_id"],
                            auto_apply=True, automatic=True, expected_link=link, _db=db,
                            _transfer=transfers[key] if token else None, _deals=orders.get(key))
                except Exception as exc:
                    db.execute("ROLLBACK TO futu_accounts")
                    reason = str(exc) if isinstance(exc, ConnectorError) else "账户同步未完成，请核对保存状态"
                    for key in members:
                        outcomes[key] = dict(error=reason)
                finally:
                    db.execute("RELEASE futu_accounts")
        if any(value.get("ok") and not value.get("unchanged") for value in outcomes.values()):
            capture = self.store.capture_after_update()
            for value in outcomes.values():
                if value.get("ok") and not value.get("unchanged"):
                    value.update(committed=True, **capture)
        return outcomes

    def _account_result(self, link, matches, fetch_error, staged=None):
        aid, provider = link['account_id'], link['provider']
        info = dict(account_id=aid, provider=provider, name=CATALOG[provider]['name'])
        expected = link['last_snapshot']
        applied = {}
        if fetch_error:
            outcome, error = 'failed', fetch_error
        elif not matches:
            outcome = 'missing'
            error = ("同花顺未返回已关联账本，请核对授权和账本筛选" if provider == 'ths_ledger'
                     else "本次未返回已关联账户，保留上次持仓和估值日期")
        elif len(matches) > 1:
            outcome, error = 'unverified', "同一账户返回多份快照，无法确认，保留已有持仓"
        elif staged and staged.get("error"):
            outcome, error = 'unverified', staged["error"]
        elif matches[0].get('blocked') and not staged:
            outcome = 'pending' if matches[0].get('valuation_pending') else 'unverified'
            error = matches[0].get('error') or "未能核验账户总额，保留已有持仓"
        else:
            try:
                snapshot = matches[0]
                if provider == 'ths_ledger':
                    applied = self.apply(snapshot['id'], aid, auto_apply=True, automatic=True,
                                         _ths_read=snapshot.get('_ths_read'), _ths_before=link.get('_ths_before'))
                    if applied.get('outcome') == 'superseded':
                        return dict(info, ok=None, outcome='superseded')
                else:
                    if provider == 'futu':
                        if not staged:
                            raise ConnectorError("富途预览缺失，请重新获取")
                        applied = staged
                    else:
                        applied = self.apply(snapshot['id'], aid, auto_apply=True, automatic=True, expected_link=link)
                if not applied.get('no_new_upload'):
                    expected = snapshot['id']
                outcome, error = ('unchanged' if applied.get('unchanged') else 'updated'), ''
            except ConnectorError as exc:
                outcome, error = 'unverified', str(exc) or "无法核验账户快照"
            except Exception:
                outcome, error = 'failed', "账户同步未完成，请核对保存状态"

        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            # A later apply, disconnection or reassignment wins over this response.
            current = db.execute("""SELECT last_snapshot FROM account_links WHERE account_id=?
                AND provider=? AND external_id=? AND auto_apply=1""",
                (aid, provider, link['external_id'])).fetchone()
            if not current or current[0] != expected:
                return dict(info, ok=None, outcome='superseded')
            if error:
                if (provider=='ths_ledger' and '_ths_before' in link and
                        self._account_updates(db).get(aid) != link['_ths_before']['update']):
                    return dict(info, ok=None, outcome='superseded')
                self._save_account_update(db, provider, aid, outcome, error[:300])
            ids = [r[0] for r in db.execute("SELECT p.id FROM positions p WHERE p.account_id=? "
                   "AND p.active=1 AND " + _BROKER_OWNS_POSITION, (aid,))]
            update = self._account_updates(db)[aid]
            if provider == 'ths_ledger':
                update.pop('ths_binding', None)
                update.pop('ths_observation', None)
        if applied.get('committed'):
            update.update({key:applied[key] for key in ('committed','snapshot_status','warning')})
        return dict(update, name=info['name'], affected_position_ids=ids, ok=None if outcome == 'pending' else not update['error'])

    def automatic(self, *, retry_providers=None, daily_claim=None, providers=None):
        # A provider read covers its whole linked group (including Futu
        # transfer checks). A retry cannot opt new accounts or a new config in.
        results, keys, configs = [], {}, {}
        config_sql = "SELECT config,updated_at FROM connections WHERE provider=?"
        with self.store.db() as db:
            db.execute("BEGIN")
            rows = [dict(r) for r in db.execute("SELECT * FROM account_links WHERE auto_apply=1")]
            import runtime_policy
            rows = [r for r in rows if runtime_policy.service_allows(r["provider"])]
            if providers is not None:
                rows = [r for r in rows if r["provider"] in providers]
            updates = self._account_updates(db) if rows else {}
            if retry_providers is not None:
                rows = [r for r in rows if r['provider'] in _ACCOUNT_PROVIDERS and r['provider'] in retry_providers]
            for provider in _ACCOUNT_PROVIDERS:
                group = [r for r in rows if r['provider']==provider]
                if not group and (retry_providers is None or provider not in retry_providers):
                    continue
                binding = sorted((r['account_id'], r['external_id']) for r in group)
                configs[provider] = db.execute(config_sql, (provider,)).fetchone()
                scope = hashlib.sha256(json.dumps([provider, binding, list(configs[provider] or ())]).encode()).digest()
                keys[provider] = {}
                for r in group:
                    aid = r['account_id']
                    identity = [aid, r['last_snapshot'], updates.get(aid, {}).get('last_success_at')]
                    keys[provider][aid] = hashlib.sha256(scope + json.dumps(identity).encode()).hexdigest()
                if retry_providers is None:
                    continue
                target = retry_providers[provider]
                if (not isinstance(target, dict) or not target or
                        any(keys[provider].get(aid) != key or not key or not updates.get(aid, {}).get('error')
                            for aid, key in target.items())):
                    rows = [r for r in rows if r['provider'] != provider]
                    results.append(dict(name=CATALOG[provider]['name'], provider=provider, ok=False,
                                        outcome='unverified', error='自动关联或连接配置已变化，本批未补查'))
            for row in rows:
                if row['provider']=='ths_ledger':
                    row['_ths_before'] = dict(link=row.copy(), binding=_ths_binding(db, row),
                                              update=updates.get(row['account_id']))
        finish_schwab = None
        desktop = next((r for r in rows if r['provider']=='tos'), None)
        if retry_providers is not None and 'snaptrade' in retry_providers:
            # Only retry the same failed Personal read. Never enqueue a desktop
            # request if the binding changed or the owner disconnected.
            from schwab_integration import start_sync
            finish_schwab = start_sync(self.store, 'daily', retry=retry_providers, daily_claim=daily_claim)
        elif desktop:
            from schwab_integration import start_sync
            info = dict(name=CATALOG['tos']['name'], provider='tos', account_id=desktop['account_id'])
            try:
                reason = 'daily' if daily_claim is not None else 'manual'
                finish_schwab = start_sync(self.store, reason, expected=desktop, daily_claim=daily_claim)
                if finish_schwab is None:
                    raise ConnectorError('请先启用此只读连接')
            except Exception as exc:
                msg = str(exc)[:300] if isinstance(exc, ConnectorError) else "嘉信同步请求失败，保留已有持仓"
                results.append(dict(info, ok=False, outcome='failed', error=msg))
        for provider in _ACCOUNT_PROVIDERS:
            links = [r for r in rows if r['provider']==provider]
            if not links:
                continue
            snapshots, fetch_error, failure_class = {}, '', ''
            try:
                scope = (dict(retry_accounts=retry_providers[provider])
                         if provider == 'ths_ledger' and retry_providers is not None else {})
                for item in self.fetch(provider, automatic=True, **scope)['snapshots']:
                    snapshots.setdefault(item['external_id'], []).append(item)
            except Exception as exc:
                failure_class = error_class(exc)
                fetch_error = str(exc) if isinstance(exc, ConnectorError) else "同步失败，保留已有持仓"
            if retry_providers is not None:
                with self.store.db() as db:
                    if configs[provider] != db.execute(config_sql, (provider,)).fetchone():
                        results.append(dict(name=CATALOG[provider]['name'], provider=provider, ok=False,
                                            outcome='unverified', error='补查期间连接配置已变化，未接管持仓'))
                        continue
            targets = [link for link in links if retry_providers is None or link['account_id'] in retry_providers[provider]]
            staged = self._futu_apply_batch(targets, snapshots) if provider == 'futu' and not fetch_error else {}
            group = [self._account_result(link, snapshots.get(link['external_id'], []), fetch_error,
                                          staged.get(link['external_id'])) for link in targets]
            errors = [r['error'] for r in group if r['ok'] is False]
            for result in group:
                if result['ok'] is False:
                    result['error_class'] = failure_class or ConnectorError.error_class
                    result['retry_key'] = keys[provider][result['account_id']]
            if any(r['ok'] is not None for r in group):
                self._status(provider, errors[0] if errors else '')
            results.extend(group)
        if finish_schwab:
            try:
                results.append(finish_schwab())
            except Exception as exc:
                msg = str(exc)[:300] if isinstance(exc, ConnectorError) else "嘉信同步未完成，保留已有持仓"
                aid = desktop['account_id'] if desktop else None
                results.append(dict(name='嘉信 · SnapTrade Personal', provider='snaptrade', account_id=aid,
                                    ok=False, outcome='failed', error=msg))
        failed = any(r['ok'] is False for r in results)
        succeeded = any(r['ok'] is True for r in results)
        status = ('partial' if succeeded else 'failed') if failed else (
            'pending' if any(r['ok'] is None for r in results) else 'success' if results else 'empty')
        return dict(status=status, results=results)

    def activity(self):
        with self.store.db() as db:
            return [{"provider":r["provider"],"account":r["external_id"][-4:],**json.loads(r["payload"])} for r in db.execute("SELECT * FROM external_activity ORDER BY created_at DESC LIMIT 200")]

    def import_file(self, provider, text, as_of, default_currency="CNY", kind="stock"):
        if provider not in FILE_PLATFORMS:
            raise ConnectorError("无效文件平台")
        dt = day(as_of)
        if len(text)>1_500_000:
            raise ConnectorError("文件过大")
        aliases = {
            "symbol":["symbol","证券代码","股票代码","基金代码","产品代码","代码"],
            "name":["name","description","证券名称","股票名称","基金名称","产品名称","名称"],
            "quantity":["quantity","qty (quantity)","qty","持有份额","持仓份额","基金份额","股票余额","证券数量","持仓数量","股份余额","数量","份额"],
            "price":["price","price (price)","市价","最新价","单位净值","最新净值","价格","净值"],
            "market_value":["market value","mkt val (market value)","市值","持仓市值","持有金额","资产金额"],
            "cost_basis":["cost basis","cost basis (cost basis)","总成本","持仓总成本"],
            "currency":["currency","币种","计价币种"],
        }
        lines = text.lstrip("\ufeff").splitlines()
        header = None
        delimiter = ","
        for i,line in enumerate(lines[:25]):
            for candidate in (",","\t"):
                cells = [c.strip().lower() for c in next(csv.reader([line],delimiter=candidate))]
                if any(c in aliases["symbol"] for c in cells) and any(c in aliases["quantity"] for c in cells):
                    header,delimiter = i,candidate
                    break
            if header is not None:
                break
        if header is None:
            raise ConnectorError("未识别到代码与份额列；请使用通用CSV模板，或补齐表头。流水文件不能当作持仓导入")
        header_cells = {c.strip().lower() for c in next(csv.reader([lines[header]],delimiter=delimiter))}
        if header_cells & {"action","交易类型","买卖标志","操作","成交日期","交易日期","业务名称","成交编号"}:
            raise ConnectorError("这是交易流水/交割文件，不是当前持仓快照，已拒绝作为持仓接管")
        rows,groups = list(csv.DictReader(io.StringIO("\n".join(lines[header:])),delimiter=delimiter)),{}
        if not rows or len(rows)>1000:
            raise ConnectorError("文件需有1至1000条持仓")
        def number_cell(value, name):
            value = str(value).strip().replace(",","").replace("$","").replace("¥","")
            return numeric(value,name)
        warnings = []
        for idx, raw in enumerate(rows,header+2):
            raw = {str(k).strip().lower():str(v or "").strip() for k,v in raw.items() if k}
            get = lambda key: next((raw[a] for a in aliases[key] if raw.get(a)),"")
            sym = get("symbol")
            if not sym and not any(raw.values()):
                continue
            if sym.lower() in ("account total","total","合计","总计") or (not sym and any(v.lower() in ("account total","total","合计","总计") for v in raw.values())):
                warnings.append(f"第{idx}行汇总未当作产品；现金需独立列出")
                continue
            if not sym:
                raise ConnectorError(f"第{idx}行缺少产品代码，不能忽略不完整持仓")
            curr = get("currency") or default_currency
            curr = {"人民币":"CNY","港币":"HKD","港元":"HKD","美元":"USD","RMB":"CNY"}.get(curr,curr.upper())
            account = raw.get("account") or raw.get("账户") or raw.get("账户名称") or FILE_PLATFORMS[provider]
            try:
                cash = sym.upper() in ("CASH","现金","CASH & CASH INVESTMENTS","CASH & CASH INVESTMENTS (TO TRADE)")
                qty = 1 if cash else number_cell(get("quantity"),"份额")
                if cash and get("market_value"):
                    qty,px = 1,number_cell(get("market_value"),"现金余额")
                elif get("price"):
                    px = number_cell(get("price"),"价格")
                elif qty>0 and get("market_value"):
                    px = number_cell(get("market_value"),"市值")/qty
                else:
                    raise ConnectorError("缺少价格/净值或市值；只有金额不能推算真实份额")
                if get("market_value") and abs(qty*px-number_cell(get("market_value"),"市值"))>max(1,qty*px*.001):
                    raise ConnectorError("份额×价格与市值不符")
                cls = "cash" if cash else "other" if kind in ("fund","wealth") else "equity"
                known_cost = get("cost_basis") not in ("","--","-","N/A","n/a") and not cash
                p = position(sym,qty,px,curr,dt,get("name") or sym,cls=cls,cost=number_cell(get("cost_basis"),"总成本") if known_cost else None)
                if not cash and kind=="fund":
                    if curr!="CNY" or not re.fullmatch(r"\d{6}",sym):
                        raise ConnectorError("场外基金适配需6位人民币份额代码")
                    p.update(symbol=sym,key=sym+":"+curr,provider="fund_nav",strategy="other")
                elif not cash and kind=="wealth":
                    p.update(symbol=sym,key=sym+":"+curr,provider="manual",asset_class="wealth",strategy="other")
                cls = raw.get("asset_class") or raw.get("资产类别")
                strategy = raw.get("strategy") or raw.get("投资方式")
                if cls:
                    if cls not in ("cash","money_market","short_bond","bond","equity","wealth","other","restricted"):
                        raise ConnectorError("asset_class需为模板说明中的英文类别")
                    if cash and cls!="cash":
                        raise ConnectorError("现金行不能改为其他产品类别")
                    if not cash and cls=="cash":
                        raise ConnectorError("现金请使用CASH代码独立列出")
                    p["asset_class"] = cls
                if strategy:
                    if strategy not in ("direct","index","active","other"):
                        raise ConnectorError("strategy需为direct/index/active/other")
                    p["strategy"] = strategy
                groups.setdefault(account,[]).append(p)
            except ValueError as exc:
                raise ConnectorError(f"第{idx}行：{exc}") from None
        if not groups:
            raise ConnectorError("没有可导入的具体持仓")
        previews = []
        for label, positions in groups.items():
            ident = self.stage(provider,{"external_id":label,"label":label,"as_of":dt+"T00:00:00+08:00","positions":positions,
                "complete":True,"warnings":warnings+["文件按完整账户快照接管；请确保包含全部产品及现金。非股票产品需核对分类。"],"activity":[]})
            previews.append(self.preview(ident))
        return {"snapshots":previews}


if __name__ == '__main__' and len(sys.argv) == 3 and sys.argv[1] == '--futu-reader':
    _futu_reader(int(sys.argv[2]))
