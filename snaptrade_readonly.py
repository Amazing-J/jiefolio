"""Convert one scoped Schwab read. No client, discovery, authorization or writes.

reader(account_id, connection_id) must return a dict of decoded SnapTrade Personal
Portfolio MCP results keyed by the four tool names below. Include the separate
positions_account_id from the actual positions request: unlike balances, the
positions response does not identify its account. Do not guess it from balances.
The caller owns tenant isolation, the verified binding and the read-only transport.
Never supply a general SDK client, a partial page or a filtered list of positions.

Source times refer to SnapTrade's reads of the institution, not exchange ticks.
See https://docs.snaptrade.com/docs/mcp-server and the Account Information reference.
This module supplies evidence only. The caller checks both timestamps against
the last confirmed market close and reviews changes in units, including splits.
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal, localcontext
from hashlib import sha256
import json
import re
from uuid import UUID

from connectors import TZ, cash_position, position
from schwab_sync_policy import booked_total, valuation_matches


CONNECTIONS = "Connections_listBrokerageAuthorizations"
ACCOUNT = "AccountInformation_getAccountDetails"
POSITIONS = "AccountInformation_getAllAccountPositions"
BALANCES = "AccountInformation_getAccountBalancesV2"
PRICE_SOURCE = "嘉信 · SnapTrade 持仓价（行情时间未知）"


class _Reject(ValueError):
    def __init__(self, status, message, *, code=None):
        super().__init__(message)
        self.status = status
        self.code = code or status


def _safe_token(value):
    return value if isinstance(value, str) and re.fullmatch(r"[a-z0-9_]{1,32}", value) else None


def _uuid(value):
    try:
        parsed = UUID(value) if isinstance(value, str) else None
        return parsed is not None and parsed.int != 0 and str(parsed) == value
    except ValueError:
        return False


def _amount(value, *, positive=False):
    # Decimal strings are standard in both new endpoints. Do not coerce booleans,
    # nulls, special values, percentages or the legacy fractional_units field.
    if (type(value) is Decimal and value.is_finite()
            and -18 <= value.as_tuple().exponent <= 15 and value.adjusted() <= 15):
        value = format(value, "f")  # bound the exponent before expanding a JSON number
    if type(value) not in (int, float, str) or not re.fullmatch(r"[0-9]{1,16}(?:\.[0-9]{1,18})?", str(value)):
        raise _Reject("invalid_amount", "金额或份额缺失、为负或格式无效")
    amount = Decimal(str(value))
    if amount > 10**15 or (positive and not amount):
        raise _Reject("invalid_amount", "金额或份额超出可核对范围")
    return amount


def _mark(value):
    # Unlike units, cost and cash, prices and NAV have no separate exact
    # holdings digest. A different mark must not alias the same stored value.
    amount = _amount(value, positive=True)
    if Decimal(str(float(amount))) != amount:
        raise _Reject("invalid_amount", "价格或净资产精度超出可核对范围")
    return amount


def _time(value):
    if not isinstance(value, str) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?"
            r"(?:Z|[+-][0-9]{2}:[0-5][0-9])", value):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(TZ)
    except (ValueError, OverflowError):
        return None


def _source_time(body):
    freshness = body.get("data_freshness") if isinstance(body, dict) else None
    return _time(freshness.get("as_of")) if isinstance(freshness, dict) else None


def _same_account(batch, account_id, connection_id):
    if set(batch) != {CONNECTIONS, ACCOUNT, POSITIONS, BALANCES, "positions_account_id"}:
        raise _Reject("incomplete", "请提供完整的四项只读响应及持仓请求归属", code="batch_keys")
    connections, account = batch[CONNECTIONS], batch[ACCOUNT]
    if not isinstance(connections, list):
        raise _Reject("incomplete", "缺少完整连接列表", code="connections_type")
    matches = [entry for entry in connections if entry["id"] == connection_id]
    if len(matches) != 1:
        raise _Reject("mismatch", "无法唯一核实嘉信连接", code="connection_match")
    connection = matches[0]
    broker = connection["brokerage"]
    if "institution_id" not in account:
        raise _Reject("incomplete", "所需的账户明细、来源时间或响应结构无法核实", code="account_institution_missing")
    if (account["connection_id"] != connection_id
            or account["id"] != account_id or batch["positions_account_id"] != account_id
            or batch[BALANCES]["account_id"] != account_id
            or not _uuid(broker["id"]) or account["institution_id"] != broker["id"]
            or broker["slug"] != "SCHWAB"):
        raise _Reject("mismatch", "无法确认同一嘉信账户和连接", code="account_scope_mismatch")
    if connection["disabled"] is not False or connection["type"] != "read":
        raise _Reject("unavailable", "未确认连接有效且只读，缓存不能作为最新持仓", code="connection_unavailable")
    # OpenAPI InvestmentAccount.status is optional ("Omitted when the status is unknown or
    # not provided by the institution"). Consistent with discovery, omit defaults to open;
    # explicit non-open values (including null, closed, archived, unavailable) are rejected.
    if (account["kind"] != "investment" or account["is_paper"] is not False
            or account.get("status", "open") != "open"):
        raise _Reject("unavailable", "无法核实开放的投资账户", code="account_unavailable")
    return connection


def _balances(account, body):
    if set(body) - {"account_id", "net_value", "cash", "buying_power", "cash_or_margin", "margin", "data_freshness"}:
        raise _Reject("unsupported", "存在尚未核验的余额字段", code="balance_extra_fields")
    if "cash_or_margin" not in account:
        raise _Reject("incomplete", "所需的账户明细、来源时间或响应结构无法核实", code="account_cash_or_margin_missing")
    kind, margin = body["cash_or_margin"], body["margin"]
    # A margin permission does not imply a loan. Only [] explicitly rules one
    # out on a margin account. Unknown debt is never interpreted as zero.
    if kind != account["cash_or_margin"] or not (
            (kind == "cash" and margin is None)
            or (kind == "margin" and margin == {"loan_balances": []})):
        raise _Reject("margin", "融资余额存在或无法核实", code="margin_unverified")
    net, cash = body["net_value"], body["cash"]
    if not isinstance(cash, list) or len(cash) != 1 or cash[0]["currency"] != "USD":
        raise _Reject("unsupported", "仅支持唯一的美元现金余额及美元净资产", code="cash_currency_or_count")
    if net["currency"] != "USD":
        raise _Reject("unsupported", "仅支持唯一的美元现金余额及美元净资产", code="net_value_currency")
    return _amount(cash[0]["amount"]), _mark(net["amount"])


def _positions(body, day):
    # Portfolio MCP AccountInformation_getAllAccountPositions declares "positions".
    # Keep the previous "results" envelope distinct. Never merge or prefer one list.
    keys = set(body)
    if keys == {"positions", "data_freshness"}:
        items = body["positions"]
    elif keys == {"results", "data_freshness"}:
        items = body["results"]
    else:
        raise _Reject("incomplete", "持仓范围无法核实", code="positions_keys")
    if not isinstance(items, list) or not 0 < len(items) < 1000:
        raise _Reject("incomplete", "持仓为空、缺失或过多，需人工核对", code="positions_count")
    rows, symbols, identifiers, holdings = [], set(), set(), []
    total = Decimal(0)
    for item in items:
        instrument = item["instrument"]
        if item.get("cash_equivalent", False) is not False:
            raise _Reject("cash_equivalent", "存在现金扫入或等价物，无法排除与现金重复", code="position_cash_equivalent")
        if set(item) - {"instrument", "units", "price", "cost_basis", "currency", "cash_equivalent", "tax_lots"}:
            raise _Reject("unsupported", "存在未覆盖的证券、公司行为或币种", code="position_extra_fields")
        if set(instrument) - {"kind", "id", "symbol", "raw_symbol", "description", "currency",
                              "exchange", "figi_instrument"}:
            raise _Reject("unsupported", "存在未覆盖的证券、公司行为或币种", code="instrument_extra_fields")
        if instrument["kind"] not in ("stock", "etf", "adr"):
            raise _Reject("unsupported", "存在未覆盖的证券、公司行为或币种", code="instrument_kind")
        if item["currency"] != "USD":
            raise _Reject("unsupported", "存在未覆盖的证券、公司行为或币种", code="position_currency")
        if "currency" not in instrument or instrument["currency"] != "USD":
            raise _Reject("unsupported", "存在未覆盖的证券、公司行为或币种", code="instrument_currency")
        symbol, identifier = instrument["symbol"], instrument["id"]
        # The existing row adapter routes bare USD symbols to US securities.
        # Do not turn a foreign USD listing into a different US instrument.
        if instrument.get("exchange") not in ("XNAS", "XNYS", "XASE", "ARCX", "BATS", "IEXG"):
            raise _Reject("unsupported", "证券标识或上市币种无法核实", code="instrument_exchange")
        if not _uuid(identifier):
            raise _Reject("unsupported", "证券标识或上市币种无法核实", code="instrument_id")
        if (not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,14}", symbol)
                or symbol != instrument["raw_symbol"] or symbol.endswith((".HK", ".SS", ".SZ", ".SH"))):
            raise _Reject("unsupported", "证券标识或上市币种无法核实", code="instrument_symbol")
        if symbol in symbols or identifier in identifiers:
            raise _Reject("duplicate", "同一证券出现多次，不能自动合并", code="position_duplicate")
        symbols.add(symbol)
        identifiers.add(identifier)
        units = _amount(item["units"], positive=True)
        # Keep precision before conversion to ledger floats. Description and
        # price are not identity. Never persist raw instrument identifiers.
        price = _mark(item["price"])
        cost = item.get("cost_basis")
        cost = None if cost is None else _amount(cost)
        holdings.append((identifier, symbol, instrument["kind"], instrument["exchange"],
                         instrument["currency"], instrument.get("figi_instrument"), units.as_integer_ratio(),
                         None if cost is None else cost.as_integer_ratio()))
        # Position cost_basis is per share. Tax lots are a breakdown of units,
        # not additional holdings. Do not derive cost from price when absent.
        lots = item.get("tax_lots", [])
        if (not isinstance(lots, list) or any(lot.get("position_type") != "LONG" for lot in lots)
                or (lots and sum(_amount(lot["quantity"], positive=True) for lot in lots) != units)):
            raise _Reject("unsupported", "税务批次与持仓份额不一致或包含未核实方向", code="position_tax_lots")
        row = position(symbol, units, price, "USD", day,
                       cost=None if cost is None else cost * units)
        if row["symbol"] != symbol:
            raise _Reject("unsupported", "证券代码存在歧义", code="position_symbol_canonical")
        row["quote_source"] = PRICE_SOURCE
        rows.append(row)
        total += units * price
    return sorted(rows, key=lambda row: row["key"]), total, sorted(holdings)


def _snapshot(batch, account_id, connection_id, state, read_at, daily):
    connection = _same_account(batch, account_id, connection_id)
    mode = connection.get("data_freshness_mode") or {}
    state["data_freshness_mode"] = {
        key: mode[key] if mode.get(key) in ("delayed", "realtime") else None
        for key in ("institution", "snaptrade")
    }
    modes = set(state["data_freshness_mode"].values())
    state["effective_freshness"] = ("delayed" if "delayed" in modes else
                                    "realtime" if modes == {"realtime"} else None)
    positions_at = _source_time(batch[POSITIONS])
    balances_at = _source_time(batch[BALANCES])
    if positions_at:
        state["positions_as_of"] = positions_at.isoformat()
        state["positions_time_source"] = POSITIONS + ".data_freshness.as_of"
    if balances_at:
        state["balances_as_of"] = balances_at.isoformat()
        state["balances_time_source"] = BALANCES + ".data_freshness.as_of"
    if positions_at is None or balances_at is None:
        raise _Reject("invalid_time", "持仓或余额缺少带时区的有效来源时间", code="time_missing")
    # Even equal timestamps are not proof of an atomic brokerage snapshot.
    source = min(positions_at, balances_at)
    state["as_of"] = source.isoformat()
    if max(positions_at, balances_at) > read_at:
        raise _Reject("invalid_time", "来源时间晚于读取时间", code="time_future")
    if None in modes:
        raise _Reject("incomplete", "机构或 SnapTrade 的数据时效模式无法核实", code="freshness_mode_missing")

    cash, net = _balances(batch[ACCOUNT], batch[BALANCES])
    rows, securities, holdings = _positions(batch[POSITIONS], positions_at.date().isoformat())
    rows.append(cash_position(cash, "USD", balances_at.date().isoformat()))
    native = securities + cash
    booked = booked_total(rows)
    state.update(report_currency="USD", reported_total=float(net), broker_valuation_total=float(native),
                 reconciliation_difference_native=float(native - net))
    if not valuation_matches(native, net, booked, native-net):
        if (not daily or not valuation_matches(native, net, booked, native-net, moving=True)):
            raise _Reject("unreconciled", "原币持仓与现金合计不符，需核对净资产及拆股等变化", code="reconciliation_diff")
        state["status"] = "recheck"

    # Do not return a broker account number, a connection ID or a display label.
    key = sha256(f"{connection_id}/{account_id}".encode()).hexdigest()
    def digest(items):
        identity = [key, batch[ACCOUNT]["institution_id"], batch[ACCOUNT]["cash_or_margin"],
                    items, cash.as_integer_ratio()]
        return sha256(json.dumps(identity, sort_keys=True, allow_nan=False).encode()).hexdigest()

    state["holdings_digest"] = digest(holdings)
    # Older daily receipts hashed the same tuple without per-share cost.
    # Only for comparing those receipts; never use this to certify new reads.
    state["legacy_holdings_digest"] = digest([item[:-1] for item in holdings])
    evidence = {k: state[k] for k in (
        "as_of", "positions_as_of", "balances_as_of", "positions_time_source", "balances_time_source",
        "data_freshness_mode", "effective_freshness", "same_batch", "report_currency", "reported_total", "broker_valuation_total",
        "reconciliation_difference_native")}
    return dict(source="snaptrade", external_id="snaptrade:" + key, label="嘉信 · SnapTrade",
                positions=rows, complete=True, activity=[], **evidence,
                warnings=["持仓和余额分别标明机构读取时间，未证明同批。未核对成交和拆股等公司行为，份额变化需复核。"])


def same_holdings(previous, result):
    digest = result["holdings_digest"]
    if "daily_recheck" in previous:
        last = previous["daily_recheck"][1]
        return (last["holdings"] == digest or
                ("marks" not in last and last["holdings"] == result.get("legacy_holdings_digest")))
    # Older single-read receipts only recorded the rows.
    return "holdings_digest" not in previous or previous["holdings_digest"] == digest


def _check_previous(snapshot, previous, result):
    if (previous["source"] != "snaptrade" or previous["complete"] is not True
            or previous["external_id"] != snapshot["external_id"]):
        raise _Reject("mismatch", "上次快照与本次账户或来源不符")
    for field in ("positions_as_of", "balances_as_of"):
        prior, current = _time(previous[field]), _time(snapshot[field])
        if prior is None:
            raise _Reject("invalid_time", "上次来源时间无法核实")
        if current < prior:
            raise _Reject("stale", "持仓或余额的来源时间早于上次完整快照")
        if current == prior:
            # A later read of an unchanged cache is fine. A changed amount at
            # the same source timestamp is not evidence of a newer observation.
            if field == "positions_as_of":
                changed = snapshot["positions"][:-1] != previous["positions"][:-1]
            else:
                changed = (snapshot["positions"][-1] != previous["positions"][-1]
                           or snapshot["reported_total"] != previous["reported_total"])
            if (changed or not same_holdings(previous, result)
                    or snapshot["data_freshness_mode"] != previous["data_freshness_mode"]):
                raise _Reject("stale", "同一来源时间出现相互冲突的快照")


def read_snapshot(reader, *, account_id, connection_id, now=None, previous_snapshot=None, daily=False):
    """Read once. 'recheck' is a daily-only provisional book, never valid on its own.

    now, when supplied, is an aware datetime at completion of a synthetic read.
    Pass the last accepted snapshot for this scope as previous_snapshot. With
    no prior evidence, only the supplied response can be checked. No calendar
    or elapsed-time rule is applied here, including on weekends and holidays.
    read_at stays outside the payload so repeated reads of the same source data
    can be deduplicated. Neither 'ready' nor 'complete' authorizes applying it.
    """
    result = dict(status="unbound", reason="unbound", snapshot=None, error="缺少已核验的只读入口或账户关联",
                  read_at=None, as_of=None, positions_as_of=None, balances_as_of=None,
                  positions_time_source=None, balances_time_source=None, same_batch=None, complete=False)
    try:
        if not callable(reader) or not _uuid(account_id) or not _uuid(connection_id):
            return result
        try:
            batch = reader(account_id, connection_id)
        except Exception as exc:
            # SDK and transport errors can contain sensitive request details.
            stage = _safe_token(getattr(exc, "stage", None))
            code = _safe_token(getattr(exc, "reason", None))
            detail = ":".join(part for part in ("read_failed", stage, code) if part)
            result.update(status="read_failed", reason=detail, error="只读请求失败，保留上次完整账户")
            return result
        read_at = now if now is not None else datetime.now(TZ)
        if read_at.utcoffset() is None:
            raise _Reject("invalid_time", "读取时间缺少时区", code="read_time_naive")
        read_at = read_at.astimezone(TZ)
        result["read_at"] = read_at.isoformat()
        # Each factor has at most 16 integer and 18 fractional places.
        # Preserve their products, sum (<1000 rows) and the relative limit.
        with localcontext() as ctx:
            ctx.prec = 80
            snapshot = _snapshot(batch, account_id, connection_id, result, read_at, daily)
        if previous_snapshot is not None:
            _check_previous(snapshot, previous_snapshot, result)
        status = "recheck" if result["status"] == "recheck" else "ready"
        result.update(status=status, reason="", snapshot=snapshot, complete=True, error="")
    except _Reject as exc:
        result.update(status=exc.status, reason=exc.code, error=str(exc))
    except (KeyError, TypeError, IndexError, ValueError, AttributeError, ArithmeticError):
        result.update(status="incomplete", reason="incomplete_schema", error="所需的账户明细、来源时间或响应结构无法核实")
    return result
