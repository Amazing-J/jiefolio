"""One optional Personal reader, one existing managed Schwab account.

The TOS account/position links remain the ownership keys. Evidence has its own
provider, scope and clocks. Only a successful write changes the evidence pointer.
Neither the web API nor the desktop device can supply an arbitration result.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from datetime import datetime
from decimal import Decimal
from uuid import uuid4

from connectors import ConnectorError, TZ, broker_reconciliation, broker_rows, now
import os
import snaptrade_readonly as readonly
import schwab_sync_policy as policy

KEY = "snaptrade"
PRIMARY_ORIGIN = os.environ.get("JIEFOLIO_ORIGIN","")
LABEL = "嘉信 · SnapTrade Personal"
STALE = "账户关联、授权或请求已变化，请重新读取"
FAILED = "未取得可核验的 SnapTrade 快照，保留上次记录"
CASH_SOURCE = "嘉信 · SnapTrade 现金余额"
_PREVIEW_HINTS = {
    "read_failed": "无法从 SnapTrade 读取完整只读资料（可能超时、限流或协议变更）",
    "unavailable": "所选嘉信连接或投资账户未处于有效只读开放状态",
    "mismatch": "返回的嘉信连接与账户归属核对不一致",
    "incomplete": "返回的账户明细、时效模式或持仓结构不完整",
    "invalid_time": "持仓或余额缺少有效的带时区来源时间",
    "margin": "融资账户状态或借款余额无法核实为零",
    "cash_equivalent": "持仓包含现金等价物或扫入货基，无法排除与现金重复",
    "unsupported": "持仓包含未覆盖的证券类别、交易所、币种、税务批次或字段",
    "duplicate": "同一证券在持仓中重复出现",
    "invalid_amount": "持仓份额、价格或余额的格式或精度无法核实",
    "unreconciled": "原币持仓与现金合计和账户净资产差额超出容差",
    "stale": "来源时间倒退或同时间快照冲突",
}


class PreviewError(ConnectorError):
    """Fixed-enum preview rejection with zero upstream or private data."""
    def __init__(self, status, reason=""):
        super().__init__(FAILED)
        self.status = status if status in _PREVIEW_HINTS else "failed"
        self.reason = reason if isinstance(reason, str) and re.fullmatch(r"[a-z0-9_:]{1,64}", reason) else self.status


def preview_hint(status):
    return _PREVIEW_HINTS.get(status, FAILED)


def _require(ok, message=STALE):
    if not ok:
        raise ConnectorError(message)


def _config(db):
    row = db.execute("SELECT config FROM connections WHERE provider=?", (KEY,)).fetchone()
    return json.loads(row[0]) if row else {}


def _save(db, cfg):
    db.execute("""INSERT INTO connections(provider,config,updated_at) VALUES(?,?,?)
        ON CONFLICT(provider) DO UPDATE SET config=excluded.config,updated_at=excluded.updated_at""",
        (KEY, json.dumps(cfg), now()))


def _digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _account(store, db):
    bridge = store.get_settings(db).get('legacy_binding_tos', {})
    link = db.execute("""SELECT l.*,a.name FROM account_links l JOIN accounts a ON l.account_id=a.id
        WHERE l.provider='tos' AND l.auto_apply=1 AND l.external_id=? AND l.account_id=?
        AND a.currency='USD' AND last_snapshot IS NOT NULL""",
        (bridge.get("client_account_id"), bridge.get("account_id"))).fetchone()
    if not link or bridge.get("enabled") is not True or not bridge.get("device_id"):
        return None
    return dict(account_id=link["account_id"], name=link["name"], device=bridge["device_id"],
                tos=link["external_id"], snapshot=link["last_snapshot"], request=bridge.get("request_id"))


def _identity(account):
    return {key: account[key] for key in ("account_id", "device", "tos")}


def _revision(db, account):
    rows = [tuple(r) for r in db.execute("""SELECT p.*,l.instrument_key FROM positions p
        LEFT JOIN position_links l ON l.position_id=p.id AND l.provider='tos' AND l.external_id=?
        WHERE p.account_id=? AND p.active=1 ORDER BY p.id,l.instrument_key""",
        (account["tos"], account["account_id"]))]
    return _digest([account, rows])


def _owner(store):
    check = getattr(store, "snaptrade_owner", None)
    return check() if check else None


def status(store):
    with store.db() as db:
        cfg, account = _config(db), _account(store, db)
        applied = db.execute("SELECT provider,as_of FROM external_snapshots WHERE id=?",
                             (account["snapshot"],)).fetchone() if account else None
        update = store.integrations._account_updates(db).get(account["account_id"], {}) if account else {}
    result = dict(authorized=False, bound=False, enabled=False)
    if account:
        result.update(account_id=account["account_id"], account=account["name"])
    if not cfg or cfg.get("owner") != _owner(store):
        return result
    bound = bool(cfg.get("binding"))
    result.update(authorized=bool(cfg.get("authorization")), bound=bound,
                  enabled=cfg.get("enabled") is True, version=cfg["version"],
                  matches=bool(bound and account and cfg["binding"] == _identity(account)),
                  last_attempt=cfg.get("last_attempt"), message=cfg.get("message", ""),
                  failed=cfg.get("failed") is True)
    if result["matches"] and _enabled(cfg) and cfg.get("backup"):
        result.update(failed=True, message="原 Mac 请求已停用，保留上次记录，请使用 SnapTrade 更新")
    if result["matches"] and applied and applied["provider"] in ("tos", KEY):
        result.update(applied_source=applied["provider"], applied_at=applied["as_of"])
        if applied["provider"] == KEY and update.get("snapshot") == account["snapshot"]:
            result.update(verified_at=update.get("verified_at"), written_at=update.get("applied_at"),
                          checked_read_at=update.get("checked_read_at",update.get("read_at")))
        if applied["provider"] == KEY and update.get("snapshot") == account["snapshot"] and update.get("daily_recheck"):
            result.update(positions_as_of=update["positions_as_of"], balances_as_of=update["balances_as_of"],
                          reconciliation_difference_native=update.get("reconciliation_difference_native"))
    return result


def _secrets(store, cfg):
    value = store.integrations.vault.read(KEY)
    _require(cfg.get("authorization") and value.get("authorization") == cfg["authorization"]
             and value.get("owner") == cfg["owner"] and value.get("credentials"))
    return value


def _reader(store, cfg, *, until=None, review=None, parallel=False, timing=None):
    import snaptrade_portfolio as portfolio
    vault = store.integrations.vault

    def save_renewal(db, config):
        if review is None:
            _save(db, config)
        else:
            # Technical renewal lease only. Leave the connection timestamp,
            # last attempt, outcome and retry key untouched.
            db.execute("UPDATE connections SET config=? WHERE provider=?", (json.dumps(config), KEY))

    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        live = _config(db) if review is None else _expected(store, db, review)
        _require(live.get("version") == cfg["version"] and live.get("claim") == cfg.get("claim"))
        saved = _secrets(store, cfg)
        credentials = saved["credentials"]
        renew_lead = max(30, _ROUND_SECONDS + 15)
        renew = credentials["expires_at"] <= time.time() + renew_lead
        if renew:
            # Claim renewal before network I/O. Two Stores cannot rotate the
            # same refresh token while the first request is outstanding.
            _require(live.get("renew_until",0) < time.time())
            live["renew_until"] = time.time()+60
            save_renewal(db, live)
    if renew:
        # Refresh only the OAuth token. Never ask the brokerage for a forced sync.
        renewed = None
        started = time.monotonic()
        if timing is not None:
            timing["renew"] = None
        try:
            renewed = portfolio.refresh_authorization(credentials, until=until)
            # Persist a valid token rotation in finally even if this read
            # can no longer proceed. Never replay the old refresh token.
            portfolio.check_read_deadline(started, until)
        finally:
            if timing is not None:
                timing["renew"] = round(1000 * (time.monotonic() - started))
            with store.db() as db:
                db.execute("BEGIN IMMEDIATE")
                current = _config(db)
                _require(current.get("version") == cfg["version"] and current.get("renew_until") == live["renew_until"])
                if renewed:
                    _require(_secrets(store, cfg)["credentials"] == saved["credentials"])
                    vault.update(KEY, dict(credentials=renewed))
                    credentials = renewed
                current.pop("renew_until", None)
                save_renewal(db, current)
                valid = current.get("claim") == cfg.get("claim")
        _require(valid)
    return portfolio.PortfolioReader(credentials, until=until, parallel=parallel, timing=timing)


def _oauth(store, action, data, owner, origin, session, active):
    import snaptrade_portfolio as portfolio
    vault = store.integrations.vault
    with store.db() as db:
        cfg = _config(db)
        _require(_account(store, db))
        _require(not cfg.get("authorization"), "请先断开已授权的 SnapTrade 连接")
        previous = vault.read(KEY)
    if action == "start":
        public, pending = portfolio.start_authorization(origin=origin, binding=session)
        with store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            _require(active() and _config(db) == cfg and vault.read(KEY) == previous)
            vault.update(KEY, dict(owner=owner, pending=pending, exchange=None))
        return {key: public[key] for key in ("url", "redirect_uri")}

    pending = previous.get("pending")
    _require(previous.get("owner") == owner and pending)
    exchange = uuid4().hex

    def consume(state):
        with store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if not active() or _config(db) != cfg or vault.read(KEY) != previous:
                return False
            if state != pending.get("state"):
                return False
            vault.update(KEY, dict(pending=None, exchange=exchange))
            return True

    credentials = portfolio.finish_authorization(data.get("callback_url"), pending=pending, origin=origin,
                                                   binding=session, consume=consume)
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        _require(active() and _config(db) == cfg and vault.read(KEY).get("exchange") == exchange)
        authorization = uuid4().hex
        vault.update(KEY, dict(owner=owner, authorization=authorization, credentials=credentials,
                               exchange=None, choice=None, scope=None))
        _save(db, dict(owner=owner, origin=origin, authorization=authorization, version=uuid4().hex))
    return {"ok": True}


def _discover(reader):
    # Opaque one-use local handles. Never send third-party objects or identifiers
    # to the browser, or take a connection/account ID directly from the browser.
    choices = {}
    for connection in reader.list_connections():
        if (connection.get("disabled") is not False or connection.get("type") != "read"
                or (connection.get("brokerage") or {}).get("slug") != "SCHWAB"):
            continue
        for account in reader.list_accounts(connection["id"]):
            if account.get("status", "open") != "open" or account.get("is_paper", False) is not False:
                continue
            choices[uuid4().hex] = dict(connection_id=connection["id"], account_id=account["id"])
    _require(choices, "未找到可核对的嘉信只读账户")
    return choices


def _preview(store, cfg, data, session, active):
    with store.db() as db:
        account = _account(store, db)
        _require(account and data.get("account_id") == account["account_id"] and not cfg.get("binding"))
        revision = _revision(db, account)
        saved = _secrets(store, cfg)
        choice = saved.get("choice") or {}
        if data.get("choice"):
            _require(choice.get("session") == session and choice["expires"] >= time.time()
                     and data["choice"] in choice["options"])
            scope = choice["options"][data["choice"]]
        else:
            scope = None
    reader = _reader(store, cfg)
    if scope is None:
        choices = _discover(reader)
        next_choice = dict(options=choices)
        response = dict(choices=[dict(key=key, label="嘉信只读账户 · " + item["account_id"][-4:])
                                 for key, item in choices.items()])
    else:
        result = readonly.read_snapshot(reader, **scope)
        if result["status"] != "ready":
            raise PreviewError(result["status"], result.get("reason", ""))
        snapshot = result["snapshot"]
        ticket = uuid4().hex
        next_choice = dict(ticket=ticket, revision=revision, scope=scope, external=snapshot["external_id"])
        with store.db() as db:
            current = [dict(r) for r in db.execute("SELECT * FROM positions WHERE account_id=? AND active=1",
                                                    (account["account_id"],))]
            _, projected = store.preview_values(db, KEY, snapshot, current)
        response = dict(ticket=ticket, account_id=account["account_id"], account=account["name"],
                        project_total=sum(row["quantity"]*row["price"] for row in projected),
                        matching_clocks=_when(result["positions_as_of"]) == _when(result["balances_as_of"]),
                        positions_as_of=result["positions_as_of"], balances_as_of=result["balances_as_of"],
                        total=snapshot["reported_total"], positions=[
                            {k: row[k] for k in ("symbol", "quantity", "price")} for row in projected])
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        _require(active() and _config(db) == cfg and _account(store, db) == account
                 and _revision(db, account) == revision and _secrets(store, cfg).get("choice") == saved.get("choice"))
        store.integrations.vault.update(KEY, dict(choice=dict(next_choice, session=session, expires=time.time()+300)))
    return response


def interact(store, action, data, *, owner, origin, session, active):
    _require(owner and _owner(store) == owner)
    if action == "review":
        return _review(store, data, owner, origin, active)
    if action == "sync":
        _require(set(data) == {"account_id", "version"})

        def instant(cfg, account):
            return (cfg["origin"] == origin and cfg["owner"] == owner and cfg["version"] == data["version"]
                    and account["account_id"] == data["account_id"] and active())

        context = _claim(store, "instant", instant=instant)
        _require(context)  # A stale Personal button must never fall through to Mac.
        return _start_claimed(store, context)()
    if action in ("start", "finish"):
        return _oauth(store, action, data, owner, origin, session, active)
    vault = store.integrations.vault
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        cfg, account = _config(db), _account(store, db)
        _require(cfg.get("owner") == owner and cfg.get("origin")==origin
                 and cfg.get("version") == data.get("version") and active())
        if action == "disconnect":
            _require(data.get("confirmed") is True)
            if cfg.get("enabled"):
                _cancel_pending(store, db)
            vault.update(KEY, dict(authorization=None, credentials=None, scope=None, choice=None,
                                   pending=None, exchange=None))
            db.execute("DELETE FROM connections WHERE provider=?", (KEY,))
            return {"ok": True}
        saved = _secrets(store, cfg)
        _require(account and data.get("account_id") == account["account_id"],
                 "请先确认既有的嘉信 Mac 托管账户")
        if action == "bind":
            choice = saved.get("choice") or {}
            _require(not cfg.get("binding") and data.get("confirmed") is True and data.get("ticket")
                     and choice.get("ticket") == data["ticket"] and choice["session"] == session
                     and time.time() <= choice["expires"] and choice["revision"] == _revision(db, account))
            vault.update(KEY, dict(scope=choice["scope"], choice=None))
            cfg.update(binding=_identity(account), external=choice["external"], enabled=False)
        elif action == "enable":
            _require(data.get("confirmed") is True and cfg.get("binding") == _identity(account)
                     and not cfg.get("enabled") and saved.get("scope"))
            _cancel_pending(store, db)
            cfg.update(enabled=True)
        elif action not in ("discover", "preview"):
            raise ConnectorError("未找到此操作")
        if action in ("bind", "enable"):
            cfg.update(version=uuid4().hex)
            _save(db, cfg)
            return {"ok": True}
    _require((action == "preview") == bool(data.get("choice")))
    return _preview(store, cfg, data, session, active)


def _when(value):
    value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    _require(value.tzinfo is not None)
    return value.astimezone(TZ)


def reconcile(payload, rate, *, daily=False):
    """Daily receipts require explicit replay and cannot authorize a legacy preview."""
    at = _when(payload["as_of"])
    positions, balances = _when(payload["positions_as_of"]), _when(payload["balances_as_of"])
    rows = payload["positions"]
    if "daily_recheck" in payload:
        _require(daily and policy.verified_daily(payload))
    else:
        _require(positions == balances and policy.snaptrade_book_matches(payload))
    _require(payload["source"] == KEY and at == min(positions, balances)
             and payload["same_batch"] is None and payload["effective_freshness"] in ("delayed", "realtime")
             and len(rows) > 1 and rows[-1]["asset_class"] == "cash" and rows[-1]["currency"] == "USD"
             and rows[-1]["quote_date"] == at.date().isoformat() and rows[-1]["price"] >= 0)
    for row in rows[:-1]:
        _require(row["quote_source"] == readonly.PRICE_SOURCE and row["symbol"] and row["quantity"] > 0
                 and row["quote_date"] == at.date().isoformat())
    # The SnapTrade policy above reconciles the native amounts. Keep shared
    # row validation without applying the other Schwab adapter's NAV limit.
    broker_rows("schwab", payload)
    return float(Decimal(str(payload["broker_valuation_total"])) - Decimal(str(payload["reported_total"])))


def _cancel_pending(store, db):
    bridge = store.get_settings(db).get('legacy_binding_tos', {})
    request = bridge.get("request_id")
    if request and request != bridge.get("completed_request_id"):
        # Retire this request without inventing a successful desktop read.
        for field in ("request_id", "requested_at", "request_reason", "polled_request_id", "failed_request_id"):
            bridge.pop(field, None)
        store.put_setting(db, 'legacy_binding_tos', bridge)


def invalidate(db, store=None):
    cfg = _config(db)
    if cfg.get("binding"):
        if store and cfg.get("enabled"):
            _cancel_pending(store, db)
        cfg.update(enabled=False, version=uuid4().hex, claim=None, backup=None,
                   message="原嘉信托管关联已变化，请断开后重新核对")
        _save(db, cfg)


def guard_manual(db, link, ident, automatic):
    # Also block old TOS previews submitted through the generic apply route.
    cfg = _config(db)
    binding = cfg.get("binding") or {}
    if _enabled(cfg) and binding and (not link or binding.get("account_id") == link["account_id"]):
        _require(link and link["last_snapshot"] == ident, "请使用嘉信账户的手动更新入口")
    if not automatic and link and link["last_snapshot"] != ident:
        _require(not db.execute("SELECT 1 FROM external_snapshots WHERE provider=? AND id=?",
                                (KEY, link["last_snapshot"])).fetchone(), STALE)


def _prior(store, db, account):
    raw = db.execute("SELECT * FROM external_snapshots WHERE id=?", (account["snapshot"],)).fetchone()
    _require(raw and raw["provider"] in ("tos", KEY))
    payload = json.loads(raw["payload"])
    _require(payload["as_of"] == raw["as_of"] and payload["external_id"] == raw["external_id"]
             and hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest() == raw["fingerprint"])
    if raw["provider"] == "tos":
        broker_reconciliation("tos", payload, lambda c:store.rate(db, c))
        bridge = store.get_settings(db)['legacy_binding_tos']
        _require(raw["external_id"] == account["tos"] and bridge.get("last_snapshot") == account["snapshot"]
                 and _when(raw["as_of"]) == _when(bridge["last_observed_at"]))
    else:
        reconcile(payload, lambda c:store.rate(db, c), daily=True)
        update = store.integrations._account_updates(db).get(account["account_id"], {})
        _require(update.get("snapshot") == account["snapshot"] and update.get("provider") == KEY
                 and update.get("scope") == raw["external_id"]
                 and payload["managed_link"] == _digest([account["account_id"], account["tos"]]))
    rows = db.execute("""SELECT l.instrument_key,p.* FROM positions p LEFT JOIN position_links l
         ON l.provider='tos' AND l.external_id=? AND l.position_id=p.id
         WHERE p.active=1 AND p.account_id=?""", (account["tos"], account["account_id"])).fetchall()
    from connectors import broker_scope
    rows = broker_scope(db, KEY, account["account_id"], rows, payload)
    by_key = {r["instrument_key"]: r for r in rows}
    _require(len(by_key) == len(rows) == len(payload["positions"]))
    for item in payload["positions"]:
        row = by_key[item["key"]]
        _require(not row["is_snapshot"] and all(row[k] == item[k] for k in
                 ("symbol", "currency", "quantity", "price", "quote_date", "provider")))
        if item["symbol"]:
            _require(row["quote_source"] == item["quote_source"] and row["asset_class"] not in ("cash","liability"))
        else:
            _require(row["asset_class"] == "cash")
    return raw["provider"], payload


def _expected(store, db, context):
    cfg = _config(db)
    account = _account(store, db)
    _require(cfg.get("version") == context["version"] and account and account == context["account"]
             and _revision(db, account) == context["revision"] and cfg.get("owner") == _owner(store)
             and cfg["binding"] == _identity(account))
    _require(_enabled(cfg) and _secrets(store, cfg)["scope"] == context["scope"])
    if "review" in context:
        _require(cfg == context["cfg"] and not cfg.get("claim") and context["review"]())
    else:
        _require(cfg.get("claim") == context["claim"])
    if context.get("instant"):
        _require(context["instant"](cfg, account) and _link(db, account) == context["link"])
    if context.get("attempt"):
        settings = store.get_settings(db)
        _require(0 <= (datetime.now(TZ) - context["started"]).total_seconds() < _CLAIM_SECONDS)
        _require(settings.get("auto_sync") and settings.get("daily_update_attempt") == context["attempt"]["slot"])
        _require(policy.schwab_claim_current(expected_link=context["link"], link=_link(db, account),
                 expected_attempt=context["attempt"], daily_status=settings.get("daily_update_status")))
    return cfg


def before_write(store, db, account_id, context):
    _require("review" not in context and context.get("claim"))
    cfg = _expected(store, db, context)
    account = context["account"]
    payload = context["payload"]
    _require(account_id == account["account_id"])
    source, prior = _prior(store, db, account)
    _require(_when(payload["as_of"]) > _when(prior["as_of"]))
    _require(payload["external_id"] == cfg["external"] and payload.get("source") == KEY)
    if "daily_recheck" in payload:
        _require(context.get("second_started") and
                 _when(payload["daily_recheck"][0]["started_at"]) == context["started"])
    if source == KEY and prior["external_id"] == cfg["external"]:
        # Recheck the first observation under the writer lock as well. A
        # later second observation cannot rehabilitate a reused first book.
        _require(prior == context["previous"])
        if "daily_recheck" in payload:
            first = payload["daily_recheck"][0]
            clocks = (_when(first["positions_at"]), _when(first["balances_at"]))
        else:
            clocks = (_when(payload["positions_as_of"]), _when(payload["balances_as_of"]))
        old = (_when(prior["positions_as_of"]), _when(prior["balances_as_of"]))
        _require(clocks != old and all(t >= p for t,p in zip(clocks, old)))
        if any(t == p for t,p in zip(clocks, old)):
            _require(readonly.same_holdings(prior, context["result"])
                     and payload["data_freshness_mode"] == prior["data_freshness_mode"])
    reconcile(payload, lambda c: store.rate(db, c), daily="second_started" in context)
    decision = _decide(store, db, cfg, account, source, prior, context)
    _require(decision["action"] == "apply" and decision["source"] == KEY)


def after_write(store, db, ident, context, *, valuation_only=False):
    account, payload = context["account"], context["payload"]
    cfg = _config(db)
    _cancel_pending(store, db)
    bridge = store.get_settings(db)['legacy_binding_tos']
    bridge["applied_snaptrade"] = ident
    store.put_setting(db, 'legacy_binding_tos', bridge)
    updates = store.integrations._account_updates(db)
    aid = account["account_id"]
    updates[aid] = dict(provider=KEY, account_id=aid, outcome="updated", error="", scope=cfg["external"],
                        snapshot=ident, as_of=payload["as_of"], positions_as_of=payload["positions_as_of"],
                        balances_as_of=payload["balances_as_of"], last_attempt_at=cfg["last_attempt"],
                        read_at=context["result"]["read_at"], last_success_at=datetime.now(TZ).isoformat())
    updates[aid].update(applied_at=updates[aid]["last_success_at"],verified_at=updates[aid]["last_success_at"])
    if valuation_only:
        updates[aid]["valuation_only"] = True
    if "daily_recheck" in payload:
        updates[aid].update(daily_recheck=True,
                            reconciliation_difference_native=payload["reconciliation_difference_native"])
    store.integrations.save_account_updates(db, updates)
    message = ("SnapTrade 已复读核对持仓和美元现金，已更新日常估值，月结时将严格核验"
               if "daily_recheck" in payload else "已采用 SnapTrade 只读快照")
    cfg.update(message=message, failed=False, previous=ident, claim=None)
    _record_timing(cfg, context, "updated")
    _save(db, cfg)
    return message


def _record_check(store, db, cfg, account, outcome, *, checked=None):
    """Only annotate the actual applied Personal entry, never a TOS receipt."""
    updates = store.integrations._account_updates(db)
    update = updates.get(account["account_id"], {})
    if update.get("provider") == KEY and update.get("snapshot") == account["snapshot"]:
        if checked is not None and outcome == "unchanged":
            update.update(verified_at=checked["verified_at"], checked_read_at=checked["read_at"])
            update.pop("valuation_only", None)
        update.update(outcome=outcome, last_attempt_at=cfg["last_attempt"],
                      error="" if outcome=="unchanged" else cfg["message"])
        store.integrations.save_account_updates(db, updates)


def applied_time(store, db, link):
    """A detached Personal authorization still leaves a real valuation."""
    account = _account(store, db)
    _require(account and account["snapshot"] == link["last_snapshot"])
    source, payload = _prior(store, db, account)
    _require(source == KEY)
    return max(payload["positions_as_of"], payload["balances_as_of"], key=_when)


def desktop_blocked(db, current, *, new_request=False):
    """Check the device and account inside the bridge transaction, without reading tokens."""
    cfg = _config(db)
    binding = dict(account_id=current.get("account_id"), device=current.get("device_id"),
                   tos=current.get("client_account_id"))
    if (cfg.get("binding") == binding and cfg.get("enabled") is True
            and (_enabled(cfg) or current.get("applied_snaptrade"))):
        return True
    # Never resurrect a pre-upgrade fallback, even if Personal is now off.
    old = (cfg.get("backup") or {}).get("request")
    return bool(not new_request and old and old == current.get("request_id"))


def personal_error(store, db, account_id):
    """A failed first Personal read must not make the prior TOS receipt look current."""
    cfg = _config(db)
    if _enabled(cfg) and (cfg.get("failed") or cfg.get("backup")):
        account = _account(store, db)
        if account and account["account_id"] == account_id and cfg.get("binding") == _identity(account):
            return FAILED
    return ""


def _link(db, account):
    return dict(db.execute("SELECT * FROM account_links WHERE account_id=?", (account["account_id"],)).fetchone())


def _evidence(source, payload, read_at=None):
    if source == KEY:
        return policy.snaptrade_evidence(dict(payload, status="ready", snapshot=payload,
                                               error="", read_at=read_at), bound=True)
    cash_only = len(payload["positions"]) == 1
    return dict(source="tos", mode="desktop", bound=True, status="ok", observed_at=payload["as_of"],
                complete=True, reconciled=True, cash_only=cash_only,
                verified_cash_only=payload.get("verified_cash_only") is True,
                fingerprint=policy.schwab_fingerprint(payload))


def _decide(store, db, cfg, account, source, prior, context):
    stamp = datetime.now(TZ)
    close = policy.latest_us_close(stamp)
    read = store.integrations._account_updates(db).get(account["account_id"], {}).get("read_at")
    current = _evidence(source, prior, read)
    result = context["result"]
    snap = policy.snaptrade_evidence(result, bound=(not result.get("snapshot") or
        result["snapshot"]["external_id"] == cfg["external"]), started_at=context.get("second_started", context["started"]))
    return policy.decide_schwab_sync(now=stamp, latest_close=close, current=current,
                                     snaptrade=snap, claim_current=True, tos_available=False)


def _commit(store, context):
    manager = store.integrations
    with manager.lock, store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        aid = context["account"]["account_id"]
        before_write(store, db, aid, context)
        # Keep an opaque proof of the original managed link for later
        # reconciliation, even after disconnecting the Personal credentials.
        payload = dict(context["payload"], managed_link=_digest([aid, context["account"]["tos"]]))
        if "daily_recheck" not in payload:
            payload["holdings_digest"] = context["result"]["holdings_digest"]
        ident = manager.stage(KEY, payload, _db=db)
        result = manager.apply(ident, aid, automatic=True, auto_apply=True,
                               expected_link=_link(db, context["account"]), _db=db)
        _require(result.get("ok") and not result.get("unchanged"))
        message = after_write(store, db, ident, context, valuation_only=result.get("valuation_only"))
        update = manager._account_updates(db)[aid]
        result.update(applied_at=update["applied_at"], verified_at=update["verified_at"])
    try:
        captured = store.capture_after_update()
    except Exception:
        captured = dict(snapshot_status="pending", warning="持仓已保存，估值快照待补")
    return dict(result, committed=True, snapshot_id=ident, message=message, **captured)


def _enabled(cfg):
    return (cfg.get("enabled") is True and cfg.get("origin") == PRIMARY_ORIGIN
            and cfg.get("origin") == os.environ.get("JIEFOLIO_SNAPTRADE_ORIGIN"))


def _authorized(store, cfg):
    if not cfg.get("authorization") or not cfg.get("binding") or cfg.get("owner") != _owner(store):
        return None
    saved = store.integrations.vault.read(KEY)
    import snaptrade_portfolio
    route = policy.schwab_sync_route(authorized=bool(saved.get("credentials") and
        saved.get("authorization")==cfg["authorization"] and saved.get("owner")==cfg["owner"]),
        bound=bool(saved.get("scope")), reader_available=callable(snaptrade_portfolio.PortfolioReader))
    if route == KEY:
        scope = saved["scope"]
        _require(cfg["external"] == KEY + ":" + hashlib.sha256(
            f"{scope['connection_id']}/{scope['account_id']}".encode()).hexdigest())
        return saved


def active_receipt_binding(store, db, account, scope):
    """Check current local authorization without contacting the broker."""
    try:
        cfg = _config(db)
        return bool(_enabled(cfg) and cfg.get("owner") and cfg.get("binding") == _identity(account)
                    and cfg.get("external") == scope and cfg.get("previous") == account["snapshot"]
                    and _authorized(store, cfg))
    except (KeyError, TypeError, AttributeError, ValueError, OSError):
        return False


def _retry_key(cfg, revision):
    return _digest([cfg["version"], cfg.get("last_attempt"), revision])


def _previous(store, db, cfg, account):
    prior_source, prior = _prior(store, db, account)
    if cfg.get("previous"):
        row = db.execute("SELECT * FROM external_snapshots WHERE id=? AND provider=? AND external_id=?",
                         (cfg["previous"], KEY, cfg["external"])).fetchone()
        _require(row)
        previous = json.loads(row["payload"])
        _require(_digest(previous) == row["fingerprint"] and previous["as_of"] == row["as_of"]
                 and previous["external_id"] == row["external_id"])
        reconcile(previous, lambda c:store.rate(db,c), daily=True)
        return previous
    if prior_source == KEY and prior["external_id"] == cfg["external"]:
        return prior


def _claim(store, reason, expected=None, retry=None, daily_claim=None, *, instant=None):
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        cfg = _config(db)
        if cfg.get("enabled") is not True or not cfg.get("binding"):
            return None
        # Only an explicit legacy Mac request before the first Personal
        # takeover can use the closed-service path. A batch always has an
        # expected link or retry key and must never transfer ownership.
        if not _enabled(cfg):
            bridge = store.get_settings(db).get('legacy_binding_tos', {})
            _require(reason == "manual" and expected is None and not bridge.get("applied_snaptrade"))
            return None
        account = _account(store, db)
        _require(account and _identity(account) == cfg["binding"])
        _require(cfg.get("owner") and cfg["owner"] == _owner(store))
        if instant:
            _require(reason == "instant" and daily_claim is None and retry is None and instant(cfg, account))
        if expected is not None:
            _require(_link(db, account) == expected)
        if retry is not None:
            _require(cfg.get("failed") is True and
                     retry.get(KEY) == {account["account_id"]: _retry_key(cfg, _revision(db, account))})
        # Only a currently running scheduler claim can own a diagnostic,
        # including a failed authorization check before the first tool call.
        attempt = daily_claim
        if attempt is not None:
            _require(reason == "daily" and attempt and (retry is not None) == (attempt["attempt_count"] == 2))
            settings = store.get_settings(db)
            link = _link(db, account)
            _require(settings.get("auto_sync") and settings.get("daily_update_attempt") == attempt["slot"])
            _require(policy.schwab_claim_current(expected_link=expected if expected is not None else link,
                     link=link, expected_attempt=attempt, daily_status=settings.get("daily_update_status")))
        started = datetime.now(TZ)
        if cfg.get("claim") and 0 <= (started - _when(cfg["last_attempt"])).total_seconds() < _CLAIM_SECONDS:
            return {"pending": True, "account": account}
        # An older release or a temporarily closed service may have queued a Mac read.
        _cancel_pending(store, db)
        account = _account(store, db)
        cfg.pop("backup", None)
        try:
            saved = _authorized(store, cfg)
        except Exception:
            saved = None
        if not saved:
            cfg.update(claim=None, failed=True, last_attempt=started.isoformat(),
                       message="SnapTrade 授权或连接不可用，保留上次记录，请核对授权")
            _record_timing(cfg, dict(attempt=attempt, timings=[]), "authorization_unavailable")
            _record_check(store, db, cfg, account, "unverified")
            _save(db, cfg)
            return dict(account=account, error=cfg["message"])
        previous = _previous(store, db, cfg, account)
        cfg.update(claim=uuid4().hex, last_attempt=started.isoformat())
        _save(db, cfg)
        return dict(account=account, version=cfg["version"], claim=cfg["claim"], scope=saved["scope"],
                    revision=_revision(db, account), link=_link(db, account), attempt=attempt,
                    previous=previous, cfg=cfg, started=started, reason=reason, instant=instant)


def _daily(context):
    return bool(context.get("attempt") or context.get("instant") or "review" in context)


def _failure(reason):
    return dict(status="read_failed", snapshot=None, daily_error=reason)


def _round(store, context, result, started):
    """Revalidate the owner, scheduled claim and current ledger between reads."""
    if result["status"] not in ("ready", "recheck"):
        return None, "timeout" if result.get("reason", "").endswith(":timeout") else result["status"]
    with store.db() as db:
        db.execute("BEGIN")
        cfg = _expected(store, db, context)
        snapshot = result["snapshot"]
        _require(snapshot["external_id"] == cfg["external"] and "daily_recheck" not in snapshot)
        broker_rows("schwab", snapshot)
        account = context["account"]
        source, prior = _prior(store, db, account)
        update = store.integrations._account_updates(db).get(account["account_id"], {})
        return policy.daily_round(result, started, _evidence(source, prior, update.get("read_at")), datetime.now(TZ))


_CLAIM_SECONDS = 120
# One round runs up to 7-8 serial/parallel HTTPS steps (optional OAuth token
# renewal + MCP handshake/tools + account checks + parallel positions/balances +
# cleanup). Keep per-request timeout at 15s while giving each round 45s so two
# rounds still fit well inside the 120s claim and proxy window.
_ROUND_SECONDS = 45
# Only the primary owner has a Personal reader. Never hold a store lock
# across a network call. A scheduled reader can reuse a token being renewed
# by a review, and never has to wait for the review's portfolio reads.
_READER_ACCESS = threading.Lock()
_REVIEW = threading.Lock()


def _record_timing(cfg, context, outcome):
    """Last scheduled slot only. Never store tool input, output or exception text."""
    attempt = context.get("attempt")
    if not attempt:
        return
    slot = attempt["slot"]
    if attempt["attempt_count"] == 1 or cfg.get("scheduled_reads", {}).get("slot") != slot:
        cfg["scheduled_reads"] = {"slot": slot}
    cfg["scheduled_reads"]["initial" if attempt["attempt_count"] == 1 else "retry"] = dict(
        outcome=outcome, rounds_ms=context["timings"])


def _read_once(store, context, previous):
    review = "review" in context
    remaining = context["deadline"] - time.monotonic()
    if remaining <= 0:
        return _failure("timeout")
    timing = None
    if context.get("attempt"):
        timing = {"total": None, "access": None}
        context["live_timings"].append(timing)
        started = time.monotonic()
    if not _READER_ACCESS.acquire(timeout=0 if review else remaining):
        return _failure("busy" if review else "timeout")
    try:
        reader = _reader(store, context["cfg"], until=context["deadline"], review=context if review else None,
                         parallel=_daily(context), timing=timing)
    except Exception as exc:
        if getattr(exc, "reason", None) == "timeout":
            return _failure("timeout")
        if not review:
            raise
        return _failure("authorization")
    finally:
        _READER_ACCESS.release()
        if timing is not None:
            timing["access"] = round(1000 * (time.monotonic() - started))
    if _daily(context):
        with store.db() as db:
            db.execute("BEGIN")
            _expected(store, db, context)  # a renewal may have outlived the session
        if time.monotonic() >= context["deadline"]:
            return _failure("timeout")
    if review:
        context["rounds"].append({})
    # Manual fetches also use _read's two-round verification for NAV drift.
    result = readonly.read_snapshot(reader, previous_snapshot=previous, daily=True, **context["scope"])
    if timing is not None:
        timing["total"] = round(1000 * (time.monotonic() - started))
    if review:
        if time.monotonic() >= context["deadline"]:
            return _failure("timeout")
        # Only parsed source clocks. Neither raw data nor a bind/apply handle
        # belongs in a diagnostic response.
        if result["status"] not in ("mismatch", "unbound"):
            context["rounds"][-1] = {k: _when(result[k]).isoformat()
                                     for k in ("positions_as_of", "balances_as_of") if result.get(k)}
        if result["status"] not in ("ready", "recheck"):
            reason = result.get("reason", "").split(":")[-1]
            if reason in ("expired", "http_401", "http_403"):
                return _failure("authorization")
            if reason in ("account_mismatch", "connection_mismatch", "connection_unavailable"):
                return _failure("unavailable")
            return _failure("timeout" if reason == "timeout" else result["status"])
    return result


def _cached_read(context, result):
    previous = context["previous"]
    return (result["status"] in ("ready", "recheck") and previous is not None
            and all(result[k] == previous[k] for k in ("positions_as_of", "balances_as_of")))


def _read(store, context):
    try:
        first = _read_once(store, context, context["previous"])
        if first.get("reason", "").endswith(":timeout"):
            return _failure("timeout")
        if "daily_error" in first:
            return first
        if first["status"] not in ("ready", "recheck"):
            return _failure(first["status"])
        # Even a strict or aligned read can be the last leg of a moving
        # receipt. Resolve it against the applied proof inside the transaction.
        if _cached_read(context, first) or (first["status"] == "ready" and first["positions_as_of"] == first["balances_as_of"]):
            return first
        record, reason = _round(store, context, first, context["started"])
        if reason:
            return _failure(reason)
        # A separate, bounded Portfolio operation, including a new check of
        # the live read-only connection and selected investment account.
        now = time.monotonic()
        if now >= context["deadline"]:
            return _failure("timeout")
        context["deadline"] = now + _ROUND_SECONDS
        context["second_started"] = datetime.now(TZ)
        second = _read_once(store, context, first["snapshot"])
        if "daily_error" in second:
            return second
        if second is first or second.get("snapshot") is first["snapshot"]:
            return _failure("unverified")
        check, reason = _round(store, context, second, context["second_started"])
        if reason:
            return _failure(reason)
        if (record["holdings"] != check["holdings"]
                or first["data_freshness_mode"] != second["data_freshness_mode"]):
            return _failure("changed")
        # Keep every row and both actual clocks from the second read. Do not
        # declare an atomic batch or carry the first read's prices forward.
        moving = "recheck" in (first["status"], second["status"])
        if moving:
            record["marks"] = policy.marks(first["snapshot"])
            check["marks"] = policy.marks(second["snapshot"])
        second["snapshot"]["daily_recheck"] = [record, check]
        if not policy.verified_daily(second["snapshot"]):
            return _failure("unreconciled" if moving else "invalid_time")
        second["status"] = "ready"
        return second
    except Exception:
        return dict(status="read_failed", snapshot=None)


def _cached_daily(store, db, cfg, context, result):
    """After _expected, revalidate both the applied proof and this read at decision time."""
    account = context["account"]
    source, prior = _prior(store, db, account)
    update = store.integrations._account_updates(db).get(account["account_id"], {})
    if (source != KEY or cfg.get("previous") != account["snapshot"] or prior != context["previous"]
            or prior["external_id"] != cfg["external"]
            or any(update.get(k) != prior[k] for k in ("as_of", "positions_as_of", "balances_as_of"))):
        return "unverified"
    if "daily_recheck" in prior:
        last = prior["daily_recheck"][1]
        # Pre-marks receipts also predate the copied difference in settings.
        legacy = ("marks" not in last and last["holdings"] == result.get("legacy_holdings_digest")
                  and "reconciliation_difference_native" not in update)
        if (update.get("daily_recheck") is not True or
                (not legacy and update.get("reconciliation_difference_native") != last["difference"])):
            return "unverified"
    current = _evidence(source, prior, update.get("read_at"))
    _, reason = policy.daily_round(result, context["started"], current, datetime.now(TZ))
    if reason:
        return reason
    # Include the exact identity, units, cost and cash digest, even if a tiny
    # change would disappear when converted to the stored ledger floats.
    stored = {k:v for k,v in prior.items() if k not in ("managed_link", "daily_recheck", "holdings_digest")}
    if result["snapshot"] != stored or not readonly.same_holdings(prior, result):
        return "changed"
    return "unchanged"


def _finish(store, context, info):
    _require("review" not in context and context.get("claim"))
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        cfg = _expected(store, db, context)
        account = context["account"]
        if _cached_read(context, context["result"]):
            choice = dict(action="keep", reason=_cached_daily(store, db, cfg, context, context["result"]))
        else:
            source, prior = _prior(store, db, account)
            choice = _decide(store, db, cfg, account, source, prior, context)
        if choice["action"] == "keep":
            same = choice["reason"] == "unchanged"
            error = context["result"].get("daily_error", choice["reason"])
            message = {
                "unchanged": "来源时间和快照未变化，沿用原记录",
                "mixed_batch": "SnapTrade 持仓与余额时间不一致，超过 5 分钟，保留上次记录",
                "changed": "SnapTrade 复读时持仓、成本、现金或时效模式发生变化，保留上次记录",
                "timeout": "SnapTrade 读取超时，保留上次记录",
                "cross_day": "SnapTrade 两项来源时间跨日，保留上次记录",
                "mismatch": "SnapTrade 复读账户不一致，保留上次记录",
                "stale": "SnapTrade 复读来源时间倒退或数据冲突，保留上次记录",
                "unreconciled": "SnapTrade 净资产差额超限或无法确认短时行情变化，保留上次记录",
                "invalid_amount": "SnapTrade 持仓份额、价格或余额的格式或精度无法核实，保留上次记录",
                "unconfirmed_realtime": "SnapTrade 实时来源早于本轮请求，保留上次记录",
                "invalid_time": "SnapTrade 两轮来源时间未通过核验，保留上次记录",
                "before_close": "SnapTrade 数据早于最近收盘，保留上次记录",
                "older": "SnapTrade 数据未晚于上次快照，保留上次记录",
                "source_error": "SnapTrade 读取或核验失败，保留上次记录",
            }.get(error, FAILED)
            cfg.update(claim=None, failed=not same, message=message)
            _record_timing(cfg, context, error)
            outcome = "unchanged" if same else "unverified"
            _save(db, cfg)
            if not same and context["attempt"]:
                info["retry_key"] = _retry_key(cfg, context["revision"])
            if same:
                result = context["result"]
                info.update(read_at=result["read_at"], verified_at=datetime.now(TZ).isoformat(),
                            positions_as_of=result["positions_as_of"], balances_as_of=result["balances_as_of"])
            _record_check(store, db, cfg, account, outcome, checked=info if same else None)
            return dict(info, ok=same, outcome=outcome, error="" if same else message, message=message)
    context["payload"] = context["result"]["snapshot"]
    _require(choice["source"] == KEY and context["payload"])
    applied = _commit(store, context)
    result = context["result"]
    return dict(info, **applied, outcome="updated", read_at=result["read_at"],
                positions_as_of=result["positions_as_of"], balances_as_of=result["balances_as_of"])


def _start_read(store, context):
    results = []
    context["live_timings"] = []
    deadline = context["deadline"] = time.monotonic() + _ROUND_SECONDS

    def collect():
        review = "review" in context
        if review and not _REVIEW.acquire(blocking=False):
            results.append(_failure("busy"))
            return
        try:
            result = _read(store, context)
            if time.monotonic() < context["deadline"]:
                results.append(result)
        finally:
            if review:
                _REVIEW.release()

    worker = threading.Thread(target=collect, daemon=True)
    worker.start()

    def wait():
        # Late transport results cannot apply or request TOS.
        worker.join(max(0, deadline-time.monotonic()))
        if worker.is_alive() and context["deadline"] > deadline:
            worker.join(max(0, context["deadline"]-time.monotonic()))
        result = results[0] if results else None
        # Freeze the evidence at the decision. A late worker can still finish
        # its own measurements, but its rejected error cannot explain the
        # outer deadline (the other parallel request may have been waiting).
        context["timings"] = [r.copy() for r in context["live_timings"].copy()]
        if result is not None:
            return result
        for timing in context["timings"]:
            timing.pop("failed_stage", None)
        return _failure("timeout")
    return wait


def _review_result(reason, rounds=()):
    message = {
        "verified": "符合日常数据条件",
        "unchanged": "符合日常数据条件，来源时间和估值未变化",
        "busy": "已有嘉信同步、续期或复核正在进行，请稍后再试",
        "authorization": "只读授权不可用或续期失败，请核对授权状态",
        "timeout": "读取超时",
        "mixed_batch": "持仓与余额来源时间相差超过 5 分钟",
        "changed": "复读时持仓、股数、成本、现金或时效模式有变化",
        "unreconciled": "净资产差额超限或无法确认短时行情变化",
        "cross_day": "持仓与余额来源时间跨日",
        "invalid_time": "来源时间缺失或未通过时序核验",
        "before_close": "来源时间早于最近收盘",
        "unknown_session": "无法核实最近收盘时间",
        "unconfirmed_realtime": "实时来源时间早于本轮请求",
        "older": "来源时间未晚于现有记录或数据冲突",
    }.get(reason, _PREVIEW_HINTS.get(reason, "未取得可核验的完整快照"))
    return dict(passed=reason in ("verified", "unchanged"), repeated=len(rounds) == 2,
                rounds=list(rounds), message=message)


def _review(store, data, owner, origin, active):
    """Evaluate this binding only. No claim, scheduler, preview ticket or writer."""
    _require(set(data) == {"account_id", "version"})
    with store.db() as db:
        db.execute("BEGIN")
        cfg, account = _config(db), _account(store, db)
        _require(_enabled(cfg) and cfg["origin"] == origin and cfg["owner"] == owner
                 and cfg["version"] == data["version"] and active() and account
                 and data["account_id"] == account["account_id"] and cfg["binding"] == _identity(account))
        if cfg.get("claim") or cfg.get("renew_until", 0) > time.time():
            return _review_result("busy")
        saved = _authorized(store, cfg)
        if not saved:
            return _review_result("authorization")
        context = dict(review=active, rounds=[], cfg=cfg, version=cfg["version"], account=account,
                       scope=saved["scope"], revision=_revision(db, account), started=datetime.now(TZ),
                       previous=_previous(store, db, cfg, account))

    wait = _start_read(store, context)
    result = wait()
    with store.db() as db:
        db.execute("BEGIN")
        cfg = _expected(store, db, context)
        reason = result.get("daily_error", result["status"])
        if _cached_read(context, result):
            reason = _cached_daily(store, db, cfg, context, result)
        elif result["status"] == "ready":
            source, prior = _prior(store, db, account)
            update = store.integrations._account_updates(db).get(account["account_id"], {})
            started = context.get("second_started", context["started"])
            _, reason = policy.daily_round(result, started, _evidence(source, prior, update.get("read_at")),
                                           datetime.now(TZ))
            if not reason:
                snapshot = result["snapshot"]
                _require(snapshot["external_id"] == cfg["external"])
                reconcile(snapshot, lambda c: store.rate(db, c), daily="second_started" in context)
                if _when(snapshot["as_of"]) > _when(prior["as_of"]):
                    reason = "verified"
                elif all(_when(snapshot[k]) == _when(prior.get(k, prior["as_of"]))
                         for k in ("positions_as_of", "balances_as_of")):
                    reason = "unchanged"
                else:
                    reason = "older"
        return _review_result(reason, context["rounds"])


def start_sync(store, reason, *, expected=None, retry=None, daily_claim=None):
    """Start only the optional read. Other brokers may run before finish()."""
    info = dict(name=LABEL, provider=KEY)
    try:
        context = _claim(store, reason, expected, retry, daily_claim)
    except Exception:
        if expected:
            info["account_id"] = expected["account_id"]
        return lambda: dict(info, ok=False, outcome="failed", error=FAILED, message=FAILED)
    if context is None:
        if retry is not None:
            return lambda: dict(info, ok=False, outcome="unverified", error=STALE, message=STALE)
        return None
    return _start_claimed(store, context)


def _start_claimed(store, context):
    info = dict(name=LABEL, provider=KEY, account_id=context["account"]["account_id"])
    if context.get("error"):
        return lambda: dict(info, ok=False, outcome="failed", error=context["error"], message=context["error"])
    if context.get("pending"):
        return lambda: dict(info, ok=None, outcome="superseded", message="已有嘉信只读请求正在核对")
    wait = _start_read(store, context)

    def finish():
        context["result"] = wait()
        try:
            return _finish(store, context, info)
        except Exception:
            with store.db() as db:
                db.execute("BEGIN IMMEDIATE")
                cfg = _config(db)
                if cfg.get("claim") != context["claim"]:
                    return dict(info, ok=None, outcome="superseded", message=STALE)
                cfg.update(claim=None, failed=True, message=FAILED)
                _record_timing(cfg, context, "unverified")
                _record_check(store, db, cfg, context["account"], "unverified")
                _save(db, cfg)
            return dict(info, ok=False, outcome="failed", error=FAILED, message=FAILED)
    return finish


def sync(store, reason):
    finish = start_sync(store, reason)
    return finish() if finish else None
