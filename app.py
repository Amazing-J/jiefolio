#!/usr/bin/env python3
"""Local-only portfolio ledger. Python standard library; no brokerage trading."""
from __future__ import annotations

import argparse
import sys
import csv
import gzip
import hashlib
import http.client
import io
import json
import math
import os
import re
import contextlib
import sqlite3
import subprocess
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo
from portfolio_tools import PortfolioTools, STYLES, extend_schema, ledger_entry
from connectors import (
    BROKER_REUSE_PREFIX,
    UNIFIED_MARKET_PREFIX,
    ConnectorError,
    SourceDown, AuthRequired, StaleData, IdentityMismatch, BadPayload, RateLimited,
    error_class, quote_source_key,
    Integrations,
    canonical,
    classify_stock_source_tier,
    format_broker_reuse_source,
    latest_market_day,
    market_currency,
    rank_stock_candidate,
    stock_symbol_key,
    stock_valuation_key,
    tencent_stock_quote,
    uses_yahoo_for_currency,
    valid_mainland_quote_day,
)
import exposure
from exposure import LABELS as EXPOSURE_LABELS, aggregate as aggregate_exposure, classify as classify_exposure, investment_view, investment_settings
import wealth_reports
import annual_review
import collection_workflow
import wealth_steward
import wealth_advice
import product_identity
import allocation_views
import allocation_recommendation
import notification_center
import market_radar
import market_calendar
import refresh_policy
import benchmark_data
import fund_discovery
import dividend_discovery
import stock_analysis
import portfolio_diversification
import fund_holdings_cache
import remote_access
import runtime_policy as runtime
from storage import private_file
import personal_auth
import multiuser_auth
import schwab_integration

ROOT = Path(__file__).resolve().parent
TZ = timezone(timedelta(hours=8))
STOCK_QUOTE_MAX_AGE_DAYS = 4
FUND_NAV_MAX_AGE_DAYS = 5
YAHOO_DIRECT_ENABLED = os.environ.get("JIEFOLIO_ENABLE_YAHOO_DIRECT", "").strip().lower() in ("1", "true", "yes")
YAHOO_BATCH_BUDGET_SECONDS = 30.0
YAHOO_MAX_CONSECUTIVE_OUTAGES = 4
YAHOO_MAX_CONSECUTIVE_TIMEOUTS = 2
PROVIDER_BATCH_BUDGET_SECONDS = 30.0
PROVIDER_MAX_CONSECUTIVE_TIMEOUTS = 2
CATEGORIES = {
    "cash": "现金", "money_market": "货币基金", "short_bond": "短债基金",
    "bond": "债券基金", "equity": "股票类", "wealth": "银行理财",
    "multi_asset": "多资产 / 投顾组合", "other": "其他", "restricted": "公积金等受限资产", "liability": "负债",
}
STRATEGIES = {"direct": "个股", "index": "指数投资", "active": "主动管理", "other": "其他"}
DEFAULT_TARGETS = dict.fromkeys(("cash","money_market","short_bond","bond","equity","wealth","multi_asset","other"),0)


def now():
    return datetime.now(TZ).isoformat(timespec="seconds")


def today():
    return datetime.now(TZ).date().isoformat()


def uid():
    return uuid.uuid4().hex


def number(value, name="数值", minimum=0, maximum=1e15):
    try:
        n = float(value)
    except (ValueError, TypeError):
        raise ValueError(f"{name}必须是数字") from None
    if not math.isfinite(n) or n < minimum or n > maximum:
        raise ValueError(f"{name}超出有效范围")
    return n


def valid_date(value):
    try:
        return date.fromisoformat(str(value)).isoformat()
    except (ValueError, TypeError):
        raise ValueError("日期必须是 YYYY-MM-DD") from None


def label(value, name="名称", maximum=160):
    value = str(value or "").strip()
    if not value or len(value) > maximum:
        raise ValueError(f"{name}不能为空且最多{maximum}字")
    return value


def currency(value):
    if value not in ("CNY", "HKD", "USD"):
        raise ValueError("第一版支持 CNY / HKD / USD")
    return value


class RequestConflict(ValueError):
    """A retry cannot be safely associated with the original mutation."""


class MissingValuation(ValueError):
    """Keep native amounts readable without manufacturing a conversion."""


def request_digest(data):
    ident = data.get("request_id")
    if ident is None:
        return None, None
    if not isinstance(ident, str) or not ident.strip() or len(ident) > 80:
        raise ValueError("请求编号必须为 1 至 80 个字符")
    intent = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return ident, hashlib.sha256(intent.encode()).hexdigest()


class Store:
    def __init__(self, path, seed=True, *, fixture=None):
        self.path = private_file(path)
        self.fixture = fixture
        self.lock = threading.RLock()
        self.sync_lock = threading.Lock()
        self.radar_lock = threading.Lock()
        self.radar_running = False
        self.fund_discovery_lock = threading.Lock()
        self.fund_discovery_running = False
        self.dividend_discovery_lock = threading.Lock()
        self.dividend_discovery_running = False
        self.stock_analysis_lock = threading.Lock()
        self.stock_analysis_running = False
        self.background_jobs_lock = threading.Lock()
        self.background_jobs = {}
        self.sync_state = {"running": False, "started_at": None, "finished_at": None, "results": []}
        with self.db() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS source_health(
                    key TEXT PRIMARY KEY, kind TEXT NOT NULL, last_attempt_at TEXT NOT NULL,
                    last_ok_at TEXT, last_error TEXT NOT NULL DEFAULT '', error_class TEXT NOT NULL DEFAULT '',
                    fail_streak INTEGER NOT NULL DEFAULT 0, last_observation_date TEXT, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS accounts(id TEXT PRIMARY KEY,name TEXT NOT NULL,currency TEXT NOT NULL,
                    UNIQUE(name,currency));
                CREATE TABLE IF NOT EXISTS positions(id TEXT PRIMARY KEY,account_id TEXT NOT NULL,
                    name TEXT NOT NULL,symbol TEXT NOT NULL DEFAULT '',quote_symbol TEXT NOT NULL DEFAULT '',
                    currency TEXT NOT NULL,asset_class TEXT NOT NULL,strategy TEXT NOT NULL,region TEXT NOT NULL,
                    issuer TEXT NOT NULL DEFAULT '',quantity REAL NOT NULL,price REAL NOT NULL,cost_basis REAL,
                    provider TEXT NOT NULL,include_allocation INTEGER NOT NULL,is_snapshot INTEGER NOT NULL,
                    quote_date TEXT NOT NULL,quote_source TEXT NOT NULL,updated_at TEXT NOT NULL,
                    sync_error TEXT NOT NULL DEFAULT '',active INTEGER NOT NULL DEFAULT 1);
                CREATE TABLE IF NOT EXISTS fx(currency TEXT PRIMARY KEY,rate REAL NOT NULL,as_of TEXT NOT NULL,
                    source TEXT NOT NULL,error TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS ledger(id TEXT PRIMARY KEY,date TEXT NOT NULL,kind TEXT NOT NULL,
                    account_id TEXT,position_id TEXT,target_account_id TEXT,quantity REAL,price REAL,
                    amount REAL NOT NULL,currency TEXT NOT NULL,base_flow REAL NOT NULL DEFAULT 0,
                    note TEXT NOT NULL DEFAULT '',created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS snapshots(date TEXT PRIMARY KEY,total REAL NOT NULL,
                    allocation_total REAL NOT NULL,details TEXT NOT NULL,created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS imports(fingerprint TEXT PRIMARY KEY,created_at TEXT NOT NULL,rows INTEGER);
                CREATE TABLE IF NOT EXISTS write_receipts(request_id TEXT PRIMARY KEY,
                    operation TEXT NOT NULL,digest TEXT NOT NULL,result_id TEXT NOT NULL);
            """)
            extend_schema(db)
            wealth_reports.init_schema(db)
            collection_workflow.init_schema(db)
            notification_center.init_schema(db)
            market_radar.init_schema(db)
            fund_discovery.init_schema(db)
            dividend_discovery.init_schema(db)
            stock_analysis.init_schema(db)
            for key, value in {**annual_review.DEFAULTS, "targets": DEFAULT_TARGETS, "targets_confirmed": False,
                               "cashflows_verified": False, "auto_sync": False,
                               "dividend_target_percent": 0, "dividend_target_confirmed": False,
                               "quote_refresh_seconds": 300}.items():
                db.execute("INSERT OR IGNORE INTO settings VALUES(?,?)", (key, json.dumps(value)))
            if seed and not db.execute("SELECT 1 FROM settings WHERE key='initialized'").fetchone():
                self.seed(db)
                self.put_setting(db, "initialized", True)
        self.tools = PortfolioTools(self)
        self.integrations = Integrations(self)
        with self.db() as db:
            earliest=db.execute("SELECT * FROM snapshots ORDER BY date LIMIT 1").fetchone()
            if earliest:
                db.execute("INSERT OR IGNORE INTO portfolio_baseline VALUES(1,?,?,?,?,?)",tuple(earliest))
        if seed and not self.snapshots():
            with self.db() as db:
                baseline = self.get_settings(db).get("baseline_date", today())
            try:
                self.capture(baseline)
            except MissingValuation:
                # A legacy ledger can contain an unpriced balance before its
                # first successful capture. Keep it open for an FX refresh.
                pass

    @contextmanager
    def db(self):
        with self.lock:
            db = sqlite3.connect(private_file(self.path,create=False), timeout=20)
            db.row_factory = sqlite3.Row
            try:
                yield db
                db.commit()
            except Exception:
                db.rollback()
                raise
            finally:
                db.close()

    @staticmethod
    def put_setting(db, key, value):
        db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, json.dumps(value, ensure_ascii=False)))
        if key == "fund_nav_last_check" and isinstance(value, dict):
            _record_sources(db, value.get("results", ()), "fund_nav")

    @staticmethod
    def get_settings(db):
        return {r["key"]: json.loads(r["value"]) for r in db.execute(
            "SELECT * FROM settings WHERE key NOT GLOB 'pending_month_close:*'")}

    def account(self, db, name, curr):
        name, curr = label(name, "账户名称"), currency(curr)
        row = db.execute("SELECT id FROM accounts WHERE name=? AND currency=?", (name, curr)).fetchone()
        if row:
            return row[0]
        ident = uid()
        db.execute("INSERT INTO accounts VALUES(?,?,?)", (ident, name, curr))
        return ident

    def seed(self, db):
        config = self.fixture or {"date": today(), "fx": {"CNY":1}, "accounts":[], "stocks":[]}
        dt = valid_date(config["date"])
        self.put_setting(db, "baseline_date", dt)
        for c, r in config["fx"].items():
            db.execute("INSERT INTO fx VALUES(?,?,?,?,?)", (currency(c), number(r, minimum=.000001), dt, "初始化快照汇率", ""))
        for entry in config["accounts"]:
            account, curr, amount, cls, strategy = entry
            aid = self.account(db, account, curr)
            self.insert_position(db, {"account_id": aid, "name": account + ("余额" if cls == "restricted" else " · 待拆分余额"),
                "currency": curr, "quantity": 1, "price": amount, "asset_class": cls,
                "strategy": strategy, "region": "OTHER", "provider": "manual", "is_snapshot": cls != "restricted",
                "include_allocation": cls != "restricted", "quote_date": dt, "quote_source": "已核对的原表账户快照"})
        for entry in config["stocks"]:
            aid = self.account(db, entry["account"], entry.get("account_currency", entry["currency"]))
            # Convert the original snapshot value, not an invented historical quote.
            price = entry["value"] * config["fx"][entry["value_currency"]] / config["fx"][entry["currency"]] / entry["quantity"]
            self.insert_position(db, {"account_id": aid, "name": entry["name"], "symbol": entry["symbol"], "quote_symbol": entry["symbol"],
                "currency": entry["currency"], "quantity": entry["quantity"], "price": price, "asset_class": "equity", "strategy": "direct",
                "region": entry.get("region", "OTHER"), "issuer": entry.get("issuer", ""), "provider": "yahoo", "include_allocation": True,
                "quote_date": dt, "quote_source": "原表市值÷已归属股数（按原表汇率折算）"})

    @staticmethod
    def allow_pending_quotes(db):
        """Only the first verified unpriced security needs this schema change.

        Old SQLite versions cannot drop NOT NULL in place. Keep the original
        columns, rowids, indexes and triggers, inside the account transaction.
        """
        if not db.in_transaction:
            raise ValueError("待估持仓须在接管事务中保存")
        constraints = {r[1]:r[3] for r in db.execute("PRAGMA table_info(positions)")}
        if not constraints["price"] and not constraints["quote_date"]:
            return
        ddl = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='positions'").fetchone()[0]
        auxiliary = db.execute("""SELECT sql FROM sqlite_master WHERE tbl_name='positions'
            AND type IN ('index','trigger') AND sql IS NOT NULL""").fetchall()
        columns = ddl[ddl.index("("):ddl.rindex(")")]
        for definition in ("price REAL", "quote_date TEXT"):
            if columns.count(definition+" NOT NULL") != 1:
                raise ValueError("持仓表结构无法核实，未接管待估持仓")
            columns = columns.replace(definition+" NOT NULL", definition)
        db.execute("CREATE TABLE positions_with_quotes " + columns + """,
            CHECK ((price IS NOT NULL AND quote_date IS NOT NULL) OR
                (price IS NULL AND quote_date IS NULL AND provider='yahoo'
                AND symbol<>'' AND quantity>0 AND is_snapshot=0)))""")
        names = ",".join('"'+k.replace('"','""')+'"' for k in constraints)
        db.execute(f"INSERT INTO positions_with_quotes(rowid,{names}) SELECT rowid,* FROM positions")
        db.execute("DROP TABLE positions")
        db.execute("ALTER TABLE positions_with_quotes RENAME TO positions")
        for row in auxiliary:
            db.execute(row[0])

    def insert_position(self, db, p):
        ident = p.get("id") or uid()
        columns = ["id", "account_id", "name", "symbol", "quote_symbol", "currency", "asset_class", "strategy",
                   "region", "issuer", "quantity", "price", "cost_basis", "provider", "include_allocation",
                   "is_snapshot", "quote_date", "quote_source", "updated_at", "sync_error", "investment_style"]
        defaults = dict(symbol="", quote_symbol="", issuer="", cost_basis=None, include_allocation=True,
                        is_snapshot=False, quote_date=today(), quote_source="手工起始持仓", sync_error="", investment_style="other")
        values = {**defaults, **p, "id": ident, "updated_at": now()}
        db.execute(f"INSERT INTO positions({','.join(columns)}) VALUES({','.join('?' for _ in columns)})",
                   [values[k] for k in columns])
        return ident

    def position_input(self, p):
        cls = p.get("asset_class", "other")
        if cls not in CATEGORIES:
            raise ValueError("无效资产类别")
        strategy = p.get("strategy", "other")
        if strategy not in STRATEGIES:
            raise ValueError("无效投资方式")
        provider = p.get("provider", "manual")
        if provider not in ("manual", "fund_nav", "yahoo"):
            raise ValueError("无效行情源")
        symbol = str(p.get("symbol", "")).strip()
        qs = str(p.get("quote_symbol") or symbol).strip()
        if provider == "yahoo":
            symbol,qs = symbol.upper(),qs.upper()
        if provider == "fund_nav" and (not re.fullmatch(r"\d{6}", qs) or (symbol and not re.fullmatch(r"\d{6}", symbol))):
            raise ValueError("当前自动净值支持六位公募基金份额代码；银行理财、资管等产品可按金额记录并保留原始代码，名称请使用名称搜索")
        if provider == 'manual' and p.get('amount_only') is True:
            for code in (symbol, qs):
                if code and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/-]{0,39}', code):
                    raise ValueError('产品代码请填写实际代码，名称请单独填写或搜索；金额产品代码可留空')
        if provider == "yahoo" and not re.fullmatch(r"[A-Za-z0-9^=._-]{1,35}", qs):
            raise ValueError("请输入正确的行情代码，例如 ABC、1234.HK")
        curr = currency(p.get("currency", "CNY"))
        if provider == "yahoo":
            symbol,qs = canonical(symbol,curr),canonical(qs,curr)
        if provider == "fund_nav" and curr != "CNY":
            raise ValueError("当前基金适配器仅支持人民币份额，请勿用于美元份额")
        quote_date = valid_date(p.get("quote_date", today()))
        if quote_date > today():
            raise ValueError("估值日期不能晚于今天，未来计划不能计为当前资产")
        style = p.get("investment_style", "other")
        if style not in STYLES:
            raise ValueError("无效策略标签")
        quantity = number(p.get("quantity",1),"份额/数量")
        cost = None if p.get("cost_basis") in (None,"") else number(p["cost_basis"],"总成本")
        if "unit_cost" in p:
            if cls!="equity" or bool(p.get("is_snapshot",False)):
                raise ValueError("每股成本仅用于具体股票/上市ETF持仓")
            unit = None if p["unit_cost"] in (None,"") else number(p["unit_cost"],"每股成本")
            cost = None if unit is None else number(Decimal(str(unit))*Decimal(str(quantity)),"总成本")
            if p.get("cost_basis") not in (None,"") and (cost is None or abs(number(p["cost_basis"],"总成本")-cost)>max(.000001,abs(cost)*1e-10)):
                raise ValueError("每股成本×股数与总成本不一致，请只填写一种成本口径")
        return dict(name=label(p.get("name")), symbol=symbol[:40], quote_symbol=qs[:40], currency=curr,
            quantity=quantity, price=number(p.get("price", 1), "价格/净值"),
            cost_basis=cost,
            asset_class=cls, strategy=strategy, region=str(p.get("region", "OTHER"))[:30],
            issuer=str(p.get("issuer", ""))[:100], provider=provider,
            is_snapshot=bool(p.get("is_snapshot", False)),
            include_allocation=bool(p.get("include_allocation", cls not in ("restricted", "liability"))),
            quote_date=quote_date, quote_source="用户录入/导入的持仓基准", investment_style=style)

    @staticmethod
    def rate(db, curr):
        row = db.execute("SELECT * FROM fx WHERE currency=?", (curr,)).fetchone()
        if not row:
            raise ValueError("缺少" + curr + "汇率")
        return Store.valuation_rate(row, curr)

    @staticmethod
    def valuation_rate(row, curr):
        if row:
            try:
                rate = number(row["rate"], "估值汇率", .000001)
                # CNY is the unit of account. Only market FX quotes have
                # an observation date independent of the ledger day.
                if curr == "CNY":
                    if rate == 1:
                        return rate
                elif valid_date(row["as_of"]) <= now()[:10]:
                    return rate
            except ValueError:
                pass
        raise MissingValuation(f"缺少有效的 {curr} 估值汇率，请先更新参考汇率")

    def booking_rate(self, db, curr, supplied):
        reference = self.rate(db, curr)
        if supplied in (None, ""):
            return reference
        if isinstance(supplied, bool):
            raise ValueError("记账汇率必须是数字")
        rate = number(supplied, "记账汇率", .000001)
        if curr == "CNY" and rate != 1:
            raise ValueError("人民币记账汇率只能留空或填 1")
        return rate

    @staticmethod
    def prior_write(db, operation, key):
        ident, fingerprint = key
        if not ident:
            return None
        row = db.execute("SELECT * FROM write_receipts WHERE request_id=?", (ident,)).fetchone()
        if row:
            if row["operation"] != operation or row["digest"] != fingerprint:
                raise RequestConflict("该请求编号已用于其他内容，请刷新并核对已保存记录")
            return row["result_id"]
        # Old ledger IDs were request IDs. There is no original request body
        # to compare (cash selection, default FX, etc.). Never replay blindly.
        if db.execute("SELECT 1 FROM ledger WHERE id=?", (ident,)).fetchone():
            raise RequestConflict("该请求编号已有历史流水，请刷新核对，未重复记账")
        return None

    def write_once(self, db, operation, key, write):
        # The reservation and effect share the same tenant transaction, even
        # when two Store instances receive a retry at the same time.
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        previous = self.prior_write(db, operation, key)
        if previous:
            return previous
        result_id = write()
        if key[0]:
            db.execute("INSERT INTO write_receipts VALUES(?,?,?,?)", (key[0],operation,key[1],result_id))
        return result_id

    def create_position(self, data):
        # Resolve only after looking up the original intent. A lost response
        # must be recoverable even if the price source is now unavailable.
        key = request_digest(data)
        if key[0]:
            with self.db() as db:
                prior = self.prior_write(db, "position", key)
                if prior:
                    return prior
        resolved = identified_position_input(self, data)
        with self.db() as db:
            return self.write_once(db, "position", key, lambda: self._save_position(db, resolved, None))

    def adjustment(self, db, amount, note, position_id=None):
        if abs(amount) > .000001:
            db.execute("INSERT INTO ledger(id,date,kind,account_id,position_id,target_account_id,quantity,price,amount,currency,base_flow,note,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", (uid(), today(), "adjustment", None,
                       position_id, None, None, None, amount, "CNY", amount, note, now()))
        self.put_setting(db, "cashflows_verified", False)

    def save_position(self, data, ident=None, db=None):
        if db is None:
            with self.db() as con:
                return self.save_position(data, ident, con)
        if not ident and data.get("request_id") is not None:
            return self.write_once(db, "position", request_digest(data), lambda: self._save_position(db, data, None))
        return self._save_position(db, data, ident)

    def _save_position(self, db, data, ident):
        if ident:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT * FROM positions WHERE id=? AND active=1", (ident,)).fetchone()
            if not old:
                raise ValueError("持仓不存在")
            if self.managed_holding(db, old):
                # Metadata must never rewrite the broker price, provenance or reconciliation state.
                fields = {"id", "note", "maturity_date", "redeem_window", "expected_yield", "lookthrough"}
                if any(k not in fields and (k not in old.keys() or old[k] != v) for k,v in data.items()):
                    raise ValueError("该持仓由券商同步管理，请同步或解除关联后再修改")
                exposure.save_holding_metadata(self, db, ident, data)
                return ident
        p = self.position_input(data)
        if data.get('_resolved_quote_source'):
            p['quote_source'] = str(data['_resolved_quote_source'])[:300]
        p["account_id"] = data.get("account_id")
        if not p["account_id"]:
            account_name = data.get("account", "其他账户")
            existing = list(db.execute("SELECT * FROM accounts WHERE name=?", (account_name,)))
            if len(existing) == 1:
                p["account_id"] = existing[0]["id"]
            else:
                p["account_id"] = self.account(db, account_name, p["currency"])
        if not db.execute("SELECT 1 FROM accounts WHERE id=?", (p["account_id"],)).fetchone():
            raise ValueError("账户不存在")
        sign = -1 if p["asset_class"] == "liability" else 1
        value = p["quantity"] * p["price"] * self.rate(db, p["currency"]) * sign
        old_value = 0
        if ident:
            if old["price"] is None:
                raise ValueError("该持仓原始报价待估，不能计算基准校正，请先核对账户来源")
            old_value = old["quantity"] * old["price"] * self.rate(db, old["currency"]) * (-1 if old["asset_class"] == "liability" else 1)
            db.execute("UPDATE positions SET " + ",".join(k + "=?" for k in p) + ",updated_at=?,sync_error='' WHERE id=?",
                       [*p.values(), now(), ident])
        else:
            source_id = data.get("deduct_from_snapshot_id")
            if source_id:
                source = db.execute("SELECT * FROM positions WHERE id=? AND is_snapshot=1 AND active=1", (source_id,)).fetchone()
                if not source or source["account_id"] != p["account_id"]:
                    raise ValueError("只能从同账户的待拆分余额中扣除")
                if self.managed_holding(db, source):
                    raise ValueError("不能从券商同步持仓中拆出余额")
                if p["asset_class"] == "liability":
                    raise ValueError("不能从正资产余额拆出负债")
                amount = p["quantity"] * p["price"] * self.rate(db,p["currency"]) / self.rate(db,source["currency"])
                remaining = source["quantity"] * source["price"] - amount
                if remaining < -.005:
                    raise ValueError("持仓金额超过待拆分余额，请先核对估值日期、份额和净值")
                db.execute("UPDATE positions SET quantity=1,price=?,active=?,updated_at=? WHERE id=?",
                           (max(0, remaining), int(remaining > .005), now(), source_id))
                old_value = value
            ident = self.insert_position(db, p)
        if "exposure_group" in data:
            self.set_exposure_override(db, ident, data["exposure_group"], self.get_settings(db))
        if 'amount_only' in data:
            if not isinstance(data['amount_only'], bool):
                raise ValueError('金额记录方式必须明确选择')
            if data['amount_only'] and (p['provider'] != 'manual' or p['quantity'] != 1):
                raise ValueError('按金额统计仅适用于手工金额产品；真实份额不能按金额重复估值')
            amounts = self.get_settings(db).get('amount_only_positions', [])
            amounts = [item for item in amounts if item != ident]
            if data['amount_only']:
                amounts.append(ident)
            self.put_setting(db, 'amount_only_positions', amounts)
        exposure.save_holding_metadata(self, db, ident, data)
        self.adjustment(db, value - old_value, "持仓基准录入/校正（非投资收益）", ident)
        return ident

    def set_exposure_override(self, db, ident, group, settings):
        if group and (not isinstance(group, str) or group not in EXPOSURE_LABELS):
            raise ValueError("无效投资方向")
        overrides = settings.setdefault("exposure_overrides", {})
        if group:
            overrides[ident] = group
        else:
            overrides.pop(ident, None)
        self.put_setting(db, "exposure_overrides", overrides)

    def save_bond_classification(self, ident, group):
        bond_groups = ("short_bond", "long_bond", "bond")
        if group not in ("", *bond_groups):
            raise ValueError("请选择有效的债券分类")
        with self.db() as db:
            row = db.execute("SELECT * FROM positions WHERE id=? AND active=1", (ident,)).fetchone()
            if row is None:
                raise ValueError("持仓不存在")
            position = dict(row)
            settings = self.get_settings(db)
            if classify_exposure(position, settings)[0] not in bond_groups:
                raise ValueError("这笔持仓目前不属于可调整的债券分类，请刷新后重试")
            self.set_exposure_override(db, ident, group, settings)
            return classify_exposure(position, settings)[0]

    def remove_position(self, ident, db=None, *, note="移除持仓基准（真实卖出请使用交易流水）"):
        if db is None:
            with self.db() as connection:
                return self.remove_position(ident, connection, note=note)
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM positions WHERE id=? AND active=1", (ident,)).fetchone()
        if not row:
            raise ValueError("持仓不存在")
        if self.managed_holding(db, row):
            raise ValueError("该持仓由券商同步管理，请同步或解除关联后再移除")
        if row["price"] is None:
            raise ValueError("该持仓原始报价待估，不能计算移除金额，请先核对账户来源")
        value = row["quantity"] * row["price"] * self.rate(db, row["currency"])
        if row["asset_class"] == "liability":
            value *= -1
        db.execute("UPDATE positions SET active=0,updated_at=? WHERE id=?", (now(), ident))
        self.adjustment(db, -value, note, ident)

    def managed_holding(self, db, row):
        # Match the exceptions in overview for individually tracked products.
        if not self.managed_position(db, row["account_id"], row["id"]):
            return False
        if row["provider"] == "fund_nav" or (row["provider"] == "manual" and row["quantity"] == 1
                and row["id"] in (self.get_settings(db).get("amount_only_positions") or ())):
            return row["id"] in self._broker_owned(db)
        return True

    @staticmethod
    def managed_position(db, aid, pid):
        return db.execute("""SELECT 1 FROM account_links a
            WHERE a.account_id=? AND a.auto_apply=1 AND (a.provider IN ('futu','schwab','tos')
            OR (a.provider='ths_ledger' AND EXISTS (SELECT 1 FROM position_links p
                WHERE p.provider=a.provider AND p.external_id=a.external_id AND p.position_id=?)))""",
            (aid,pid)).fetchone() is not None

    def cash_position(self, db, aid, curr, selected=None, *, receiving=False):
        rows = list(db.execute("""SELECT * FROM positions
            WHERE account_id=? AND currency=? AND asset_class='cash' AND active=1""", (aid,curr)))
        if selected not in (None,""):
            row = next((p for p in rows if p["id"] == selected), None)
            if row is None:
                raise ValueError("所选现金不属于该账户和币种，或已失效")
        elif len(rows) > 1:
            side = "转入" if receiving else "本方"
            raise ValueError(f"{side}账户有多笔 {curr} 现金，请明确选择现金持仓")
        else:
            row = rows[0] if rows else None
        if self.managed_position(db, aid, row["id"] if row else None):
            raise ValueError("现金由券商同步管理，请核对来源，已包含的收支可仅登记资金流")
        if row and (row["is_snapshot"] or row["provider"] != "manual"):
            raise ValueError("不能直接动用待拆分余额或自动估值产品，请先核对账户现金")
        return row

    def set_cash(self, db, aid, curr, row, balance):
        if row is None:
            return self.insert_position(db, dict(account_id=aid, name="账户现金", currency=curr, quantity=1, price=balance,
                asset_class="cash", strategy="other", region="OTHER", provider="manual", quote_source="交易流水余额"))
        db.execute("UPDATE positions SET quantity=1,price=?,updated_at=? WHERE id=?", (balance,now(),row["id"]))
        return row["id"]

    def transaction(self, data, db=None):
        if db is None:
            with self.db() as connection:
                return self.transaction(data, db=connection)
        return self.write_once(db, "ledger", request_digest(data), lambda: self._transaction(db, data))

    def _transaction(self, db, data):
        kind = data.get("kind")
        if kind not in ("income", "expense", "transfer", "buy", "sell", "dividend", "fee"):
            raise ValueError("无效流水类型")
        dt = valid_date(data.get("date"))
        if dt > today():
            raise ValueError("不能将未来计划记为已发生的交易")
        first = db.execute("SELECT MIN(date) FROM snapshots").fetchone()[0]
        if first and dt < first:
            raise ValueError("流水不能早于启用基准日；历史记录请先整理后再迁移")
        ident = data.get("request_id") or uid()
        aid = data.get("account_id")
        if not db.execute("SELECT 1 FROM accounts WHERE id=?", (aid,)).fetchone():
            raise ValueError("请选择账户")
        curr = currency(data.get("currency", "CNY"))
        rate = self.booking_rate(db, curr, data.get("fx_rate"))
        amount = number(data.get("amount", 0), "金额", .000001)
        pos_id, target_id, qty, price = None, None, None, None
        external = amount if kind == "income" else -amount if kind == "expense" else 0
        if data.get("record_only"):
            if kind not in ("income","expense"):
                raise ValueError("仅登记资金流当前支持收入或支出；交易请使用实际买卖记录")
            db.execute("INSERT INTO ledger(id,date,kind,account_id,amount,currency,base_flow,note,created_at,base_amount) VALUES(?,?,?,?,?,?,?,?,?,?)",(ident,dt,kind,aid,amount,curr,external*rate,"[仅登记资金流；余额已更新] "+str(data.get("note",""))[:900],now(),amount*rate))
            self.put_setting(db,"cashflows_verified",False)
            return ident
        cash = self.cash_position(db, aid, curr, data.get("cash_position_id"))
        cash_balance = cash['quantity'] * cash['price'] if cash else 0
        if kind == "transfer":
            target_id = data.get("target_account_id")
            if target_id == aid or not db.execute("SELECT 1 FROM accounts WHERE id=?", (target_id,)).fetchone():
                raise ValueError("请选择不同的有效收款账户")
            target = self.cash_position(db, target_id, curr, data.get("to_cash_position_id"), receiving=True)
        delta = amount if kind in ("income", "sell", "dividend") else -amount
        if kind in ("buy", "sell"):
            pos_id = data.get("position_id")
            pos = db.execute("SELECT * FROM positions WHERE id=? AND active=1", (pos_id,)).fetchone()
            if not pos or pos["account_id"] != aid or pos["currency"] != curr or pos["is_snapshot"] or pos["asset_class"] in ("cash", "liability", "restricted"):
                raise ValueError("交易需选择同账户、同币种的具体持仓；不能交易待拆分余额")
            if pos_id in (self.get_settings(db).get("amount_only_positions") or ()):
                raise ValueError("按金额记录的持仓不能买卖，请先核实并录入真实份额")
            if self.managed_position(db, aid, pos_id):
                raise ValueError("该持仓由券商同步管理，请核对同步结果")
            qty, price = number(data.get("quantity"), "交易数量", .00000001), number(data.get("price"), "成交价格", .00000001)
            if abs(qty * price - amount) > max(.02, amount * .00001):
                raise ValueError("交易金额必须等于数量×成交价格；手续费请单独记录")
            if kind == "sell" and qty > pos["quantity"] + 1e-9:
                raise ValueError("卖出数量超过持仓，不支持做空")
            if kind == "buy" and not wealth_steward.cash_covers(cash_balance, amount):
                raise ValueError("账户现金不足。请先登记入金/内部转账；银行理财余额不自动视为现金")
            new_qty = pos["quantity"] + (qty if kind == "buy" else -qty)
            cost = pos["cost_basis"]
            new_cost = None if cost is None else cost + amount if kind == "buy" else cost * new_qty / pos["quantity"]
            db.execute("UPDATE positions SET quantity=?,cost_basis=?,updated_at=? WHERE id=?", (new_qty, new_cost, now(), pos_id))
        if delta < 0 and not wealth_steward.cash_covers(cash_balance, amount):
            raise ValueError("现金不足；待拆分银行余额需先拆出现金，不能重复计入")
        # Manual balances and broker snapshots both use quantity=1,
        # price=balance. Older flow-created rows can use quantity=balance,
        # price=1. Change the native VALUE, never add money to raw quantity.
        cash_id = self.set_cash(db, aid, curr, cash, max(0, cash_balance + delta))
        to_cash_id = None
        if kind == "transfer":
            target_balance = target['quantity'] * target['price'] if target else 0
            to_cash_id = self.set_cash(db, target_id, curr, target, target_balance + amount)
        db.execute("""INSERT INTO ledger(id,date,kind,account_id,position_id,target_account_id,quantity,price,
                   amount,currency,base_flow,note,created_at,base_amount,cash_position_id,to_cash_position_id)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (ident, dt, kind, aid, pos_id, target_id,
                   qty, price, amount, curr, external * rate, str(data.get("note", ""))[:1000], now(), amount*rate, cash_id, to_cash_id))
        self.put_setting(db, "cashflows_verified", False)
        return ident

    @staticmethod
    def _broker_owned(db):
        return {r[0] for r in db.execute("""SELECT l.position_id FROM position_links l
            JOIN account_links a ON a.provider=l.provider AND a.external_id=l.external_id
            JOIN positions p ON p.id=l.position_id AND p.account_id=a.account_id
            WHERE l.provider IN ('ths_ledger','futu','tos','schwab')""")}

    def _stock_winners(self, db, raw_rows, managed, owned_pids, amount_only_ids, *, proposed=None, exclude=()):
        """Use the same listing, price and ranking for live and projected holdings."""
        _, verified_pids = self.integrations.verified_broker_stock_quotes(db, include_manual=True)
        current_now = datetime.now(TZ)
        today_date = current_now.date()
        today_str = today_date.isoformat()
        candidates_by_key = {}
        for pid, candidate in verified_pids.items():
            if pid not in exclude:
                candidates_by_key.setdefault(candidate["key"], []).append(candidate)
        broker_keys = {stock_valuation_key(r) for r in raw_rows if r["id"] in owned_pids}
        if proposed:
            broker_keys.update(stock_valuation_key(p) for p in proposed[1]["positions"])
            for candidate in self.integrations.preview_quotes(*proposed):
                broker_keys.add(candidate["key"])
                candidates_by_key.setdefault(candidate["key"], []).append(candidate)
        for candidate in self.integrations.market_quotes(db, broker_keys - {None}, current_now):
            candidates_by_key.setdefault(candidate["key"], []).append(candidate)
        for r in raw_rows:
            if r["id"] in verified_pids or r["id"] in owned_pids or r["id"] in exclude:
                continue
            amount_only = r["id"] in amount_only_ids and r["provider"] == "manual" and r["quantity"] == 1
            skey = stock_valuation_key({**r, "amount_only": amount_only})
            if not skey:
                continue
            px = r["price"]
            if isinstance(px, bool) or not isinstance(px, (int, float)) or not math.isfinite(px) or px <= 0:
                continue
            try:
                qday = date.fromisoformat(str(r["quote_date"])).isoformat()
            except (ValueError, TypeError):
                continue
            if qday > today_str:
                continue
            broker = managed.get(r["account_id"])
            if broker and broker["provider"] == "ths_ledger" and r["id"] not in owned_pids:
                broker = None
            has_error = bool(broker["error"] if broker else r.get("sync_error"))
            obs_ts = datetime(int(qday[:4]), int(qday[5:7]), int(qday[8:10]), tzinfo=TZ).timestamp()
            try:
                upd = datetime.fromisoformat(str(r.get("updated_at") or "").replace("Z", "+00:00"))
                if upd.tzinfo is not None and upd.astimezone(TZ) <= current_now:
                    obs_ts = upd.astimezone(TZ).timestamp()
            except (ValueError, TypeError, OverflowError):
                pass
            candidates_by_key.setdefault(skey, []).append({
                "key": skey,
                "price": float(px),
                "quote_date": qday,
                "age_days": (today_date - date.fromisoformat(qday)).days,
                "tier": classify_stock_source_tier(r.get("quote_source"), has_error),
                "obs_ts": obs_ts,
                "has_error": has_error,
                "market_rank": 0,
                "quote_source": str(r.get("quote_source") or ""),
                "position_id": r["id"],
                "tie_id": f"pos:{r['id']}",
            })
        winners = {}
        for key, choices in candidates_by_key.items():
            if key in broker_keys:
                # Account errors are not market observations. Dated public
                # cache entries retain their real date and degraded status.
                if any(not c["has_error"] for c in choices):
                    choices = [c for c in choices if not c.get("provider") or not c["has_error"]]
                market = [c for c in choices if c.get("market_quote")
                          or (not c.get("provider") and c["tier"] >= 30 and not c["has_error"])]
                if market:
                    latest = max(c["quote_date"] for c in market)
                    choices = [c for c in choices if not c.get("provider") or c["quote_date"] > latest]
            winners[key] = max(choices, key=rank_stock_candidate)
        return winners, candidates_by_key

    def preview_values(self, db, provider, payload, current):
        rows = [dict(r) for r in db.execute("SELECT * FROM positions WHERE active=1")]
        amounts = set(self.get_settings(db).get("amount_only_positions", []) or ())
        args = db, rows, self.integrations.managed_accounts(), self._broker_owned(db), amounts
        previous, _ = self._stock_winners(*args)
        projected, _ = self._stock_winners(*args, proposed=(provider, payload), exclude={p["id"] for p in current})

        def valued(positions, winners):
            result = []
            for p in positions:
                quote = winners.get(stock_valuation_key(p))
                if quote and (p["price"] != quote["price"] or p["quote_date"] != quote["quote_date"]):
                    source = quote.get("quote_source") or format_broker_reuse_source(quote)
                    p = dict(p, price=quote["price"], quote_date=quote["quote_date"], quote_source=source)
                result.append(p)
            return result
        return valued(current, previous), valued(payload["positions"], projected)

    @staticmethod
    def _previous_prices(db, rows, as_of):
        """Read only verified, same-position prices. Never infer marks from cost or balances."""
        pending = {r["id"]: r for r in rows if r["price"] is None and stock_valuation_key(r)}
        found = {}
        if not pending:
            return found
        for snap in db.execute("SELECT date,details FROM snapshots WHERE date<=? ORDER BY date DESC", (as_of,)):
            try:
                saved = json.loads(snap["details"]).get("positions")
            except (ValueError, AttributeError, TypeError):
                continue
            if not isinstance(saved, list):
                continue
            for old in saved:
                if not isinstance(old, dict) or not isinstance(old.get("id"), str):
                    continue
                row = pending.get(old["id"])
                if not row or old.get("account_id") != row["account_id"] or old.get("estimated"):
                    continue
                px = old.get("price")
                if type(px) not in (int, float) or not 0 < px <= 1e15 or old.get("missing_price"):
                    continue
                try:
                    day = valid_date(old.get("quote_date"))
                    if (day > snap["date"] or stock_valuation_key(old) != stock_valuation_key(row)
                            or not old.get("quote_source") or old.get("sync_error")):
                        continue
                except (KeyError, TypeError, ValueError):
                    continue
                found[row["id"]] = (px, day)
                del pending[row["id"]]
            if not pending:
                break
        return found

    def overview(self):
        managed = self.integrations.managed_accounts()
        with self.db() as db:
            fx = {r["currency"]: dict(r) for r in db.execute("SELECT * FROM fx")}
            settings = self.get_settings(db)
            settings.pop("legacy_binding_richeasy", None)
            sources = _source_health(db)
            if sources:
                # Keep old observations for history without offering retired feeds as retries.
                active = {"fx", "radar"}
                active.update("account:" + ("tos" if r["provider"] == "snaptrade" else r["provider"])
                              for r in managed.values())
                for source, curr in db.execute("""SELECT provider,currency FROM positions WHERE active=1 AND provider!='manual'
                        UNION SELECT provider,currency FROM watchlist WHERE active=1 AND provider!='manual'"""):
                    if curr in ("CNY", "HKD", "USD"):
                        active.add(quote_source_key(source, curr))
                for key, item in sources.items():
                    item["active"] = key in active
            # The same-second read guard and accepted fingerprint are local to the writer.
            for receipt in settings.get("broker_account_updates", {}).values():
                if receipt.get("provider") == "ths_ledger":
                    receipt.pop("ths_observation", None)
            accounts = [dict(r) for r in db.execute("SELECT * FROM accounts ORDER BY rowid")]
            record_updates = [dict(r) for r in db.execute("SELECT updated_at FROM positions")]
            connection_times = [dict(r) for r in db.execute("SELECT provider,last_sync FROM connections")]
            owned_pids = self._broker_owned(db)
            raw_rows = [dict(r) for r in db.execute("SELECT p.*,a.name AS account FROM positions p JOIN accounts a ON a.id=p.account_id WHERE active=1 ORDER BY a.rowid,p.rowid")]
            today_str = datetime.now(TZ).date().isoformat()
            amount_only_ids = set(settings.get("amount_only_positions", []) or ())
            unified_winners, candidates_by_key = self._stock_winners(db, raw_rows, managed, owned_pids, amount_only_ids)
            # Zero is valid for an empty cash balance, never for a listed security.
            for r in raw_rows:
                if (r["quantity"] > 0 and stock_valuation_key(r) and
                        (type(r["price"]) not in (int, float) or not 0 < r["price"] <= 1e15)):
                    r["price"] = None
            missing = [r for r in raw_rows if r["price"] is None and stock_valuation_key(r) not in unified_winners]
            prior_prices = self._previous_prices(db, missing, today_str)
            positions, unvalued, total, allocation_total = [], [], 0.0, 0.0
            categories = {c: 0.0 for c in CATEGORIES}
            failed_marks = {stock_symbol_key(r[0],r[1]) for r in db.execute(
                "SELECT symbol,currency FROM market_profiles WHERE provider='yahoo' AND error!=''")}
            for r in raw_rows:
                p = dict(r)
                p["classification_note"] = settings.get("position_product_profiles",{}).get(p["id"],{}).get("classification_label","")
                p["employer_grant"] = p["account_id"] in settings.get("employer_grant_accounts",[])
                p["amount_only"] = p["id"] in amount_only_ids and p["provider"]=="manual" and p["quantity"]==1
                broker = managed.get(p["account_id"])
                if broker and p["id"] not in owned_pids and (
                        broker["provider"] == "ths_ledger" or p["amount_only"] or p["provider"] == "fund_nav"):
                    broker = None
                p["account_sync_provider"] = broker["provider"] if broker else None
                if broker:
                    p["sync_error"] = broker["error"]
                skey = stock_valuation_key(p)
                if skey and skey in unified_winners:
                    winner = unified_winners[skey]
                    # Keep the local capture clock even when another position
                    # or a market quote wins the valuation for this instrument.
                    own = next((q for q in candidates_by_key[skey] if q.get("position_id") == p["id"]
                                and q.get("read_at")), None)
                    if own:
                        p["broker_observed_at"] = own["read_at"]
                    elif not broker and winner.get("read_at"):
                        p["broker_observed_at"] = winner["read_at"]
                    if winner.get("market_quote"):
                        p["market_checked_at"] = datetime.fromtimestamp(winner["obs_ts"],TZ).isoformat()
                    is_broker_winner = winner.get("provider") in ("futu", "schwab", "tos", "snaptrade", "ths_ledger")
                    if p["id"] == winner["position_id"]:
                        if is_broker_winner:
                            p["quote_date"] = winner["quote_date"]
                    else:
                        orig_day = None
                        try:
                            parsed_day = date.fromisoformat(str(p.get("quote_date") or "")).isoformat()
                            if parsed_day <= today_str:
                                orig_day = parsed_day
                        except (ValueError, TypeError):
                            orig_day = None
                        changed = (p["price"] != winner["price"] or p["quote_date"] != winner["quote_date"])
                        clear_error = bool(
                            is_broker_winner and winner["tier"] == 40 and not winner.get("has_error")
                            and not broker and p["sync_error"]
                            and 0 <= winner["age_days"] <= 10 and not _stale_stock(p["currency"], winner["quote_date"])
                            and (orig_day is None or winner["quote_date"] > orig_day or winner.get("is_current"))
                        )
                        p["price"] = winner["price"]
                        p["quote_date"] = winner["quote_date"]
                        if changed or clear_error or (not is_broker_winner and broker):
                            if is_broker_winner:
                                p["quote_source"] = format_broker_reuse_source(winner)
                                if clear_error:
                                    p["sync_error"] = ""
                            else:
                                wsrc = winner["quote_source"]
                                if wsrc.startswith((BROKER_REUSE_PREFIX, UNIFIED_MARKET_PREFIX)):
                                    p["quote_source"] = wsrc[:300]
                                else:
                                    p["quote_source"] = f"{UNIFIED_MARKET_PREFIX}{wsrc}"[:300]
                if skey and skey not in unified_winners and p["id"] in owned_pids and p["price"] is not None:
                    p["sync_error"] = p.get("sync_error") or "账户报价证据无法核验，原值待核"
                if p["price"] is None and p["id"] in prior_prices:
                    p["price"], p["quote_date"] = prior_prices[p["id"]]
                    p.update(estimated=True, missing_price=True, quote_source="历史快照参考价（仅供估算）",
                             sync_error="缺少实时报价，暂按最近有效快照价格估算")
                p["native_value"] = None if p["price"] is None else p["quantity"] * p["price"]
                try:
                    if p["native_value"] is None:
                        raise MissingValuation("实有数量已记录，缺少有效报价，待估值")
                    rate = self.valuation_rate(fx.get(p["currency"]),p["currency"])
                    p["base_value"] = p["native_value"] * rate * (-1 if p["asset_class"]=="liability" else 1)
                    total += p["base_value"]
                    if p["include_allocation"] and p["asset_class"] not in ("restricted", "liability"):
                        allocation_total += p["base_value"]
                        categories[p["asset_class"]] += p["base_value"]
                except MissingValuation as exc:
                    unpriced = p["price"] is None
                    p.update(base_value=None, sync_error=str(exc),
                             exposure_label="待估值" if unpriced else "待更新汇率",
                             exposure_group="other", exposure_detail="折算待核")
                    p["missing_price" if unpriced else "missing_fx"] = True
                try:
                    age = (datetime.now(TZ).date() - date.fromisoformat(p["quote_date"])).days
                except (ValueError,TypeError):
                    age = None
                p["quote_age_days"] = age
                if p.get("estimated"):
                    p["quote_status"] = "stale"
                elif p.get("missing_price"):
                    p["quote_status"] = "unpriced"
                elif p.get("missing_fx"):
                    p["quote_status"] = "error"
                elif p["amount_only"]:
                    p["quote_status"] = "amount"
                elif p["is_snapshot"]:
                    p["quote_status"] = "pending"
                elif p["sync_error"]:
                    p["quote_status"] = "error"
                elif (skey in failed_marks and p["id"] in owned_pids and not broker
                      or skey in unified_winners and unified_winners[skey].get("has_error")):
                    p["quote_status"] = "stale"
                elif age is None or age < 0:
                    p["quote_status"] = "error"
                elif (broker or p["provider"] != "manual") and (
                        _stale_stock(p["currency"], p["quote_date"])
                        if skey else age > (FUND_NAV_MAX_AGE_DAYS if p["provider"] == "fund_nav" else STOCK_QUOTE_MAX_AGE_DAYS)):
                    p["quote_status"] = "stale"
                else:
                    p["quote_status"] = "broker" if broker else "manual" if p["provider"] == "manual" else "ok"
                p["cost_profit"] = None if p["amount_only"] or p["employer_grant"] or p["cost_basis"] is None or p["native_value"] is None else p["native_value"] - p["cost_basis"]
                p["unit_cost"] = p["cost_basis"]/p["quantity"] if p["cost_basis"] is not None and p["quantity"]>0 else None
                cost_ref = settings.get("position_cost_sources",{}).get(p["id"],{})
                matches_cost = p["cost_basis"] is not None and cost_ref.get("basis")==p["cost_basis"] and cost_ref.get("quantity")==p["quantity"]
                p["cost_basis_is_estimate"] = bool(matches_cost and cost_ref.get("estimated"))
                p["cost_basis_source"] = cost_ref.get("source","") if matches_cost else ""
                p["identity"] = product_identity.identity(p)
                (unvalued if p["base_value"] is None else positions).append(p)
            # A batch warning may concern another instrument or market radar.
            # Only the saved source of an active, usable price proves cache use.
            sync = self.sync_state.copy()
            estimated = [p for p in positions if p.get("estimated")]
            if (unvalued or estimated) and sync.get('account_sync_status') == 'success':
                sync['account_sync_status'] = 'partial'
            misses = set(sync.pop("_cached_profile_misses", ()))
            cached_profiles = {}
            for p in positions:
                key = (p["quote_symbol"], p["currency"])
                cached = str(p.get("quote_source") or "").startswith(_YAHOO_CACHE_PREFIX)
                if (p["quote_status"] == "ok" and p["provider"] == "yahoo" and p["asset_class"] == "equity"
                        and key[1] in ("USD", "HKD") and (cached or key in misses)):
                    try:
                        _stock_listing(p)
                    except ValueError:
                        continue
                    profile = db.execute("SELECT updated_at, error<>'' FROM market_profiles "
                                         "WHERE provider='yahoo' AND symbol=? AND currency=?", key).fetchone()
                    cached_profiles[p["id"]] = (cached, *profile) if profile else (cached, None, False)
            ledger = [ledger_entry(r) for r in db.execute("SELECT l.*,a.name AS account FROM ledger l LEFT JOIN accounts a ON a.id=l.account_id ORDER BY l.date DESC,l.created_at DESC")]
            snapshots = [dict(r) for r in db.execute("SELECT date,total,allocation_total,created_at FROM snapshots ORDER BY date")]
            baseline = db.execute("SELECT date,total,allocation_total,details,created_at FROM portfolio_baseline WHERE singleton=1").fetchone()
            if baseline is None and snapshots:
                baseline = db.execute("SELECT * FROM snapshots WHERE date=?", (snapshots[0]["date"],)).fetchone()
            baseline = dict(baseline) if baseline else None
        # Both the source summary and monthly evidence reject receipts after this clock.
        valuation_time = now()
        if baseline:
            ending = dict(cashflows_verified=settings["cashflows_verified"], ledger_ids=[entry["id"] for entry in ledger])
            performance = wealth_reports.cashflow_result(
                ledger, baseline["date"], valuation_time[:10], baseline["total"], total,
                json.loads(baseline["details"]), ending,
            )
        else:
            performance = dict(flows=ledger, days=0, external_net=sum(l["base_flow"] for l in ledger if l["kind"]!="adjustment"),
                               residual=None, period_return=None, verified=False,
                               adjustments=sum(l["base_flow"] for l in ledger if l["kind"]=="adjustment"),
                               rate_reasons=["尚无期初估值，请先保存首次资产快照"])
        flows = performance["flows"]
        result = dict(as_of=valuation_time, source_health=sources, total=total, allocation_total=allocation_total, categories=categories,
            positions=positions, accounts=accounts, fx=fx, settings=settings, ledger=ledger, snapshots=snapshots,
            classifications=CATEGORIES, strategies=STRATEGIES, investment_styles=STYLES,
            performance={"start_date": baseline["date"] if baseline else None, "days": performance["days"], "net_external_flows": performance["external_net"],
                "estimated_profit": performance["residual"], "period_return": performance["period_return"], "method": "Modified Dietz（日期加权近似）",
                "verified": performance["verified"], "rate_reasons": performance["rate_reasons"], "income": sum(l["base_flow"] for l in flows if l["kind"]=="income"),
                "expense": -sum(l["base_flow"] for l in flows if l["kind"]=="expense"),
                "adjustments": performance["adjustments"], "blocking_items": performance.get("blocking_items",[])},
            health={"pending": sum(bool(p["is_snapshot"]) and not p["amount_only"] for p in positions),
                "automatic": sum(p["provider"]!="manual" or bool(p["account_sync_provider"]) for p in positions),
                "errors": sum(bool(p["sync_error"]) for p in positions),
                "unmapped_value": sum(p["base_value"] for p in positions if p["is_snapshot"] and not p["amount_only"])}, sync=sync)
        result["collection_status"] = collection_workflow.status(self)
        result["whole_wealth_exposure"] = aggregate_exposure(positions,settings)
        result["exposure_allocation"] = investment_view(result["whole_wealth_exposure"])
        result["settings"] = investment_settings(settings)
        result["missing_fx"] = sorted({p["currency"] for p in unvalued if p.get("missing_fx")})
        # Coverage is by position count, since a missing mark has no reliable
        # value weight. A subtotal is only shown for small, price-only gaps.
        small_gap = (bool(unvalued) and not result["missing_fx"]
                     and (len(unvalued) + len(estimated)) * 20 <= len(raw_rows))
        result.update(valuation_complete=not (unvalued or estimated),
                      valuation_partial=bool(estimated or unvalued),
                      valuation_coverage_pct=round(100 * (len(positions)-len(estimated)) / len(raw_rows), 2)
                                             if raw_rows else 100.0,
                      estimated_position_ids=[p["id"] for p in estimated],
                      unvalued_position_ids=[p["id"] for p in unvalued])
        result["allocation_views"] = allocation_views.build(result)
        result["asset_update_summary"] = wealth_steward.asset_update_summary(
            result, connection_times, record_updates, cached_profiles=cached_profiles, profile_misses=misses)
        result["steward"] = wealth_steward.summary(result)
        result["concentration"] = [
            {key: issuer[key] for key in ("name", "value", "weight")}
            for issuer in result["steward"]["issuers"]
        ]
        result["available_cash_cny"] = result["steward"]["available_cny_cash"]
        with self.db() as db:
            risk_research = {}
            for row in db.execute('SELECT symbol,currency,data FROM stock_research_cache'):
                try:
                    value = json.loads(row['data'])
                    if isinstance(value, dict) and value.get('symbol') == row['symbol'] and value.get('currency') == row['currency']:
                        risk_research[(row['symbol'], row['currency'])] = value
                except (ValueError, TypeError):
                    continue
        result['portfolio_risk'] = portfolio_diversification.build(result, research=risk_research,
                                                                 holdings=self.demo_holdings if hasattr(self,"demo_holdings") else fund_holdings_cache.load_all(), as_of=today())
        result['fund_holdings_status'] = fund_holdings_cache.status()
        result["dividend_sleeve"] = self.tools.sleeve(result)
        result["allocation_recommendation"] = allocation_recommendation.build(result)
        result["advice"] = wealth_advice.build(self,result)
        if (estimated and not unvalued) or small_gap:
            gaps = []
            if estimated:
                gaps.append("部分持仓按最近有效快照估算")
            if unvalued:
                gaps.append("合计暂不含缺少报价的持仓")
            message = "，".join(gaps) + "。请更新报价后再归档"
            positions.extend(unvalued)
            result["known_total"] = total - sum(p["base_value"] for p in estimated)
            result["valuation_warning"] = message
            result["health"]["errors"] += len(unvalued)
            result["performance"].update(verified=False, estimated_profit=None, period_return=None)
            result["performance"]["rate_reasons"].append(message)
            result["allocation_recommendation"]["provisional"] = True
            result["advice"].update(valuation_partial=True, month_change=None, month_incomplete=True)
            result["portfolio_risk"]["valuation_complete"] = False
            result["steward"]["valuation_complete"] = False
            if unvalued:
                result["asset_update_summary"] = wealth_steward.asset_update_summary(result, connection_times, record_updates)
        elif unvalued:
            # Analyses above operate only on valued rows. Expose missing
            # conversions explicitly; never publish a subtotal as net worth.
            message = ("缺少有效的 " + "、".join(result["missing_fx"]) + " 估值汇率，请先更新参考汇率"
                       if result["missing_fx"] else "")
            if any(p.get("missing_price") for p in unvalued):
                message = "部分证券缺少有效报价，实有数量已记录，合计待估。" + message
            positions.extend(unvalued)
            result.update(total=None, allocation_total=None, known_total=total, concentration=[])
            exposure=result["exposure_allocation"]
            views=result["allocation_views"]
            for view in (result["whole_wealth_exposure"],exposure,views,views["hierarchy"],*views["lenses"]):
                view.update(known_total=view["total"],total=None,valuation_complete=False)
                for group in view.get("groups",[]):
                    group["weight"]=None
            exposure["whole_total"]=None
            views["rows"]=[]
            result["dividend_sleeve"].update(value=None,weight=None,target_value=None,gap=None,confirmed=False)
            risk=result["portfolio_risk"]
            risk.update(status="partial",valuation_complete=False,reason=message)
            risk["gaps"].insert(0,message)
            if any(p["asset_class"]=="equity" for p in unvalued):
                risk.update(known_equity_total=risk["equity_total"],equity_total=None)
                for section in (risk["concentration"],risk["sectors"]):
                    section.update(known_total=section["total"],total=None,status="partial")
            result["health"]["errors"] += len(unvalued)
            result["asset_update_summary"] = wealth_steward.asset_update_summary(result,connection_times,record_updates)
            result["performance"].update(verified=False, estimated_profit=None, period_return=None)
            result["performance"]["rate_reasons"].append(message)
            result["performance"]["blocking_items"].extend(
                dict(code="missing_price" if p.get("missing_price") else "missing_fx",currency=p["currency"],position_id=p["id"],account_id=p["account_id"])
                for p in unvalued)
            result["steward"].update(valuation_complete=False, net_assets=None, gross_assets=None, drift=[], issuers=[], priorities=[
                dict(title="先补齐行情或估值汇率",body=message,page="data")])
            result["advice"].update(month_change=None, year=dict(available=False,reason=message), cards=[], markets=[], market_status=message)
            result["allocation_recommendation"].update(available=False, reason=message, provisional=True)
        return result

    def snapshots(self):
        with self.db() as db:
            return [dict(r) for r in db.execute("SELECT date,total FROM snapshots ORDER BY date")]

    @staticmethod
    def mark_close_pending(db):
        """Protect the calendar close in the same transaction as the source write."""
        day = date.fromisoformat(today())
        if (day + timedelta(days=1)).day == 1:
            db.execute("INSERT OR IGNORE INTO settings VALUES(?, 'true')",
                       ("pending_month_close:"+day.isoformat(),))

    def closing_prices(self, db, listing=None):
        """Compare effective prices under the writer lock, including paused links."""
        day = date.fromisoformat(today())
        if (day + timedelta(days=1)).day != 1:
            return None
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM settings WHERE key=?",("pending_month_close:"+day.isoformat(),)).fetchone():
            return None
        owned = self._broker_owned(db)
        rows = [dict(r) for r in db.execute("SELECT * FROM positions WHERE active=1")]
        keys = {stock_valuation_key(r) for r in rows if r["id"] in owned} - {None}
        if not keys or listing and listing not in keys:
            return None
        amounts = set(self.get_settings(db).get("amount_only_positions",[]) or ())
        winners,_ = self._stock_winners(db,rows,self.integrations.managed_accounts(db),owned,amounts)
        return {key:winners.get(key,{}).get("price") for key in keys}

    @contextmanager
    def watch_close_prices(self, db, listing=None):
        before = self.closing_prices(db,listing)
        yield
        if before is not None and before != self.closing_prices(db,listing):
            self.mark_close_pending(db)

    @staticmethod
    def save_snapshot(db, state, dt):
        if state.get("valuation_complete") is False or state["total"] is None:
            if any(p.get("missing_price") for p in state["positions"]):
                raise MissingValuation("证券报价待估，数量和余额已记录，未覆盖已有快照")
            raise MissingValuation("缺少估值汇率，未覆盖已有快照，请更新参考汇率")
        details=json.dumps({"categories":state["categories"],"positions":state["positions"],"fx":state["fx"],"cashflows_verified":state["settings"]["cashflows_verified"],"exposure_allocation":state.get("whole_wealth_exposure",state["exposure_allocation"]),"ledger_ids":[l["id"] for l in state["ledger"]]},ensure_ascii=False)
        dt = valid_date(dt)
        values = dt, state["total"], state["allocation_total"], details, now()
        # Both capture and formal freeze acquire BEGIN IMMEDIATE *before*
        # reading state. No later writer can be cleared by this capture.
        key = "pending_month_close:"+dt
        if db.execute("SELECT 1 FROM settings WHERE key=?", (key,)).fetchone():
            if dt != today() or state["as_of"][:10] != dt:
                raise MissingValuation("月末快照待核，不能使用其他日期的估值回填")
            db.execute("DELETE FROM settings WHERE key=?", (key,))
        db.execute("INSERT OR REPLACE INTO snapshots VALUES(?,?,?,?,?)", values)
        db.execute("INSERT OR IGNORE INTO portfolio_baseline VALUES(1,?,?,?,?,?)", values)

    def capture(self, dt=None):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            state = self.overview()
            self.save_snapshot(db, state, dt or today())
        self.tools.archive_completed()

    def capture_after_update(self):
        """Only for already committed source updates, never for a requested snapshot."""
        try:
            self.capture()
        except MissingValuation as exc:
            return dict(snapshot_status="pending", warning=str(exc))
        return dict(snapshot_status="ok", warning="")

    def settings(self, data):
        with self.db() as db:
            if "adjustment_display" in data:
                # Presentation only. Preserve the signed ledger and all snapshot links.
                change = data["adjustment_display"]
                if set(data) != {"adjustment_display"} or not isinstance(change, dict):
                    raise ValueError("请单独设置校正记录的显示方式")
                ident, category = change.get("id"), change.get("category")
                if (not isinstance(ident, str) or category not in ("", "baseline", "sync", "transfer", "corporate", "other")
                        or type(change.get("removed")) is not bool):
                    raise ValueError("校正记录分类无效")
                db.execute("BEGIN IMMEDIATE")
                if not db.execute("SELECT 1 FROM ledger WHERE id=? AND kind='adjustment'", (ident,)).fetchone():
                    raise ValueError("请选择本账本内的校正记录")
                display = self.get_settings(db).get("adjustment_display", {})
                if category or change["removed"]:
                    display[ident] = dict(category=category, removed=change["removed"])
                else:
                    display.pop(ident, None)
                self.put_setting(db, "adjustment_display", display)
                return
            previous=self.get_settings(db)
            if "employer_grant_accounts" in data or "vesting_schedule" in data:
                accounts = {r[0] for r in db.execute("SELECT id FROM accounts")}
            if "employer_grant_accounts" in data:
                ids = data["employer_grant_accounts"]
                if not isinstance(ids, list) or any(not isinstance(a, str) or a not in accounts for a in ids):
                    raise ValueError("请选择本账本内有效的雇主授予账户")
                self.put_setting(db, "employer_grant_accounts", list(dict.fromkeys(ids)))
            if "red_line_policy" in data:
                limits = data["red_line_policy"]
                # Persist only explicit overrides so inherited limits can still change.
                wealth_steward.validate_red_line_policy(limits)
                self.put_setting(db, "red_line_policy", limits)
            if "vesting_schedule" in data:
                events = data["vesting_schedule"]
                if not isinstance(events, list):
                    raise ValueError("归属计划必须是事件列表")
                for event in events:
                    if not isinstance(event, dict):
                        raise ValueError("归属事件格式无效")
                    valid_date(event.get("date") or event.get("vest_date") or event.get("vesting_date"))
                    if "account_id" in event and (not isinstance(event["account_id"], str)
                                                  or event["account_id"] not in accounts):
                        raise ValueError("归属账户无效")
                    if "currency" in event:
                        currency(event["currency"])
                    for key in ("amount", "quantity", "shares", "units", "amount_cny"):
                        if key in event:
                            if type(event[key]) not in (int, float):
                                raise ValueError("归属数量或金额必须是数字")
                            number(event[key], "归属数量或金额")
                json.dumps(events, allow_nan=False)
                self.put_setting(db, "vesting_schedule", events)
            for key in annual_review.DEFAULTS.keys() & data.keys():
                if isinstance(data[key], bool):
                    raise ValueError("参考年化必须是数字")
                self.put_setting(db, key, number(data[key], "参考年化", 0, 100))
            if "dividend_market_preference" in data:
                preference=data["dividend_market_preference"]
                if preference not in ("CN_A","HK","US"):
                    raise ValueError("红利主要市场请选择A股、港股或美股")
                self.put_setting(db,"dividend_market_preference",preference)
            if "allocation_profile" in data:
                incoming={**previous.get('allocation_profile',{}),**data['allocation_profile']} if isinstance(data['allocation_profile'],dict) else data['allocation_profile']
                normalized=allocation_recommendation.validate_profile(incoming)
                self.put_setting(db,'allocation_profile',normalized)
                if (previous.get('allocation_target_source')=='system_recommendation'
                        and normalized!=allocation_recommendation.validate_profile(previous.get('allocation_profile',{}))):
                    self.put_setting(db,'exposure_targets_confirmed',False)
                    self.put_setting(db,'dividend_target_confirmed',False)
            if "allocation_return_assumptions" in data:
                self.put_setting(db,"allocation_return_assumptions",allocation_views.validate_assumptions(data["allocation_return_assumptions"],EXPOSURE_LABELS))
            if "wealth_policy" in data:
                updated=wealth_steward.validate_policy({**wealth_steward.policy(previous),**data["wealth_policy"]})
                if previous.get('allocation_target_source')=='system_recommendation' and updated['annual_return_goal_percent']!=wealth_steward.policy(previous)['annual_return_goal_percent']:
                    self.put_setting(db,'exposure_targets_confirmed',False)
                    self.put_setting(db,'dividend_target_confirmed',False)
                self.put_setting(db,"wealth_policy",updated)
            if "exposure_targets" in data:
                if set(data["exposure_targets"])-set(EXPOSURE_LABELS):raise ValueError("无效投资方向目标")
                targets={k:number(data["exposure_targets"].get(k,0),"目标比例",0,100) for k in EXPOSURE_LABELS}
                if abs(sum(targets.values())-100)>.001:raise ValueError("投资方向目标合计必须为100%")
                self.put_setting(db,"allocation_target_source","user_adjusted")
                self.put_setting(db,"exposure_targets",targets)
                self.put_setting(db,"exposure_targets_confirmed",bool(data.get("exposure_targets_confirmed")))
                if 'dividend' in data['exposure_targets']:
                    self.put_setting(db,'dividend_target_percent',targets['dividend'])
                    self.put_setting(db,'dividend_target_confirmed',bool(data.get('exposure_targets_confirmed')))
            if "targets" in data:
                targets = {k: number(data["targets"].get(k, 0), "目标比例", 0, 100) for k in DEFAULT_TARGETS}
                if abs(sum(targets.values()) - 100) > .001:
                    raise ValueError("目标比例合计必须为100%")
                self.put_setting(db, "targets", targets)
            for key in ("targets_confirmed", "cashflows_verified", "auto_sync"):
                if key in data:
                    self.put_setting(db, key, bool(data[key]))
            if "dividend_target_percent" in data:
                target = number(data["dividend_target_percent"], "红利策略目标比例", 0, 100)
                current=self.get_settings(db)
                equity=sum(current.get('exposure_targets',{}).get(k,0) for k in ('global_index','dividend','sp500','nasdaq100','other_index','stocks','active_equity')) if current.get('exposure_targets_confirmed') else data.get("targets",current["targets"]).get("equity",0)
                if target > equity:
                    raise ValueError("红利股票是股票类子集，目标不能超过股票类总目标")
                self.put_setting(db, "dividend_target_percent", target)
            if "dividend_target_confirmed" in data:
                self.put_setting(db, "dividend_target_confirmed", bool(data["dividend_target_confirmed"]))
            saved = self.get_settings(db)
            cap=sum(saved.get('exposure_targets',{}).get(k,0) for k in ('global_index','dividend','sp500','nasdaq100','other_index','stocks','active_equity')) if saved.get('exposure_targets_confirmed') else saved['targets']['equity']
            if saved.get("dividend_target_percent",0) > cap and (saved.get("dividend_target_confirmed") or "targets" in data):
                raise ValueError("股票类目标不能小于已设置的红利策略目标，请一起调整")

    def adopt_recommendation(self, data):
        with self.lock:
            state=self.overview();rec=state['allocation_recommendation']
            if not rec['available']:raise ValueError(rec['reason'])
            if data.get('fingerprint')!=rec['fingerprint']:raise ValueError('个人资料或资产已变化，请重新查看最新建议后再采用')
            with self.db() as db:
                self.put_setting(db,'exposure_targets',rec['targets'])
                self.put_setting(db,'exposure_targets_confirmed',True)
                self.put_setting(db,'dividend_target_percent',rec['targets'].get('dividend',0))
                self.put_setting(db,'dividend_target_confirmed',True)
                self.put_setting(db,'allocation_target_source','system_recommendation')
                self.put_setting(db,'allocation_recommendation_adopted',dict(version=rec['version'],fingerprint=rec['fingerprint'],goal_percent=rec['goal_percent'],profile=rec['profile'],targets=rec['targets'],adopted_at=now()))
                pol=wealth_steward.policy(state['settings'])
                pol.update(cash_floor_cny=max(pol['cash_floor_cny'] or 0,rec['buckets']['daily_cash']),cash_management_floor_cny=rec['buckets']['emergency']+rec['buckets']['near_term'],single_issuer_limit_percent=wealth_steward.adoption_issuer_limit(state['settings']),confirmed=True)
                self.put_setting(db,'wealth_policy',wealth_steward.validate_policy(pol))
            return dict(ok=True,targets=rec['targets'],note='只保存配置目标和预留纪律，持仓与历史账本不变')

    def plan(self, budget, funding_mode="new", allocation_basis=None, maturing_holding_id=None):
        budget = number(budget, "新增可投资资金", 0, 1e9)
        state = self.overview()
        if funding_mode not in ("new", "existing") and not (
                allocation_basis == "exposure" and funding_mode in ("maturing", "excess")):
            raise ValueError("请选择尚未入账的新资金，或已经入账的现金")
        if any(p.get("missing_price") for p in state["positions"]):
            raise MissingValuation("请先更新缺失的证券价格，再模拟配置")
        if state["missing_fx"]:
            raise MissingValuation("请先更新缺失的估值汇率，再模拟配置")
        provisional = bool(state["health"]["pending"] or state["steward"]["attention"]
                           or state["asset_update_summary"]["status"] in ("error","partial"))
        if allocation_basis=="exposure":
            state["watchlist"] = self.tools.watches(state)
            plan = wealth_steward.allocate(state, budget, funding_mode, maturing_holding_id)
            if provisional:
                plan["provisional"]=True
            return plan
        scope = wealth_steward.budget_scope(state,budget,funding_mode)
        total = state["allocation_total"] + (budget if funding_mode=="new" else 0)
        rows = []
        for key, target in state["settings"]["targets"].items():
            actual = state["categories"].get(key, 0)
            if funding_mode=="existing" and key=="cash":
                actual = max(0, actual - budget)
            rows.append(dict(category=key, target_percent=target, actual=actual, target_value=total*target/100,
                             gap=max(0, total*target/100-actual), amount=0))
        gap = sum(r["gap"] for r in rows)
        if gap > 0:
            for row in rows:
                row["amount"] = math.floor(budget * row["gap"] / gap * 100)/100
            wealth_steward.assign_budget_remainder(rows,budget)
        return dict(scope, budget=budget, rows=rows, funding_mode=funding_mode, post_allocation_total=total, confirmed=state["settings"]["targets_confirmed"],
                    provisional=provisional or not state["settings"]["targets_confirmed"],
                    market_context=self.tools.plan_context(state,rows,total),
                    explanation="按配置正缺口比例分配，已入账现金不重复增加总资产。不卖出超配资产；不代表具体基金推荐，不保证收益。")

    def csv_import(self, text, commit=False, replace_snapshots=True):
        if len(text) > 1_500_000:
            raise ValueError("CSV过大，请分批导入")
        rows = list(csv.DictReader(io.StringIO(text.lstrip("\ufeff"))))
        if not rows or len(rows) > 1000:
            raise ValueError("CSV需包含1—1000行持仓")
        parsed = []
        for i, row in enumerate(rows, 2):
            try:
                clean = {str(k).strip(): (v.strip() if isinstance(v,str) else v) for k,v in row.items() if k}
                for k in ("is_snapshot", "include_allocation"):
                    if k in clean:
                        clean[k] = str(clean[k]).lower() in ("1", "true", "yes", "是")
                p = self.position_input(clean)
                parsed.append({**p, "account": label(clean.get("account"), "账户名称")})
            except ValueError as exc:
                raise ValueError(f"CSV第{i}行：{exc}") from None
        fingerprint = hashlib.sha256(text.lstrip("\ufeff").strip().encode()).hexdigest()
        with self.db() as db:
            duplicate = bool(db.execute("SELECT 1 FROM imports WHERE fingerprint=?", (fingerprint,)).fetchone())
            if commit:
                if duplicate:
                    raise ValueError("这份CSV已导入，已阻止重复记账")
                for p in parsed:
                    if replace_snapshots:
                        source = db.execute("SELECT p.id FROM positions p JOIN accounts a ON a.id=p.account_id WHERE p.active=1 AND p.is_snapshot=1 AND a.name=? ORDER BY (p.currency=?) DESC,p.rowid LIMIT 1", (p["account"],p["currency"])).fetchone()
                        if source:
                            p["deduct_from_snapshot_id"] = source[0]
                    self.save_position(p, db=db)
                db.execute("INSERT INTO imports VALUES(?,?,?)", (fingerprint, now(), len(parsed)))
        return dict(rows=parsed, count=len(parsed), duplicate=duplicate, committed=commit)


def fetch_json(url, headers=None):
    # Only provider-owned constants generate these URLs; never accept a user URL.
    req = urllib.request.Request(url, headers={"User-Agent":"Mozilla/5.0 PersonalPortfolio/1.0", "Accept":"application/json", **(headers or {})})
    context = ssl.create_default_context()
    try:
        import certifi
        context = ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        pass
    with urllib.request.urlopen(req, timeout=12, context=context) as resp:
        body = resp.read(3_000_001)
    if len(body) > 3_000_000:
        raise ValueError("数据源响应过大")
    return json.loads(body.decode("utf-8-sig"))


def _is_timeout_error(exc):
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    if isinstance(exc, urllib.error.URLError) and isinstance(getattr(exc, "reason", None), (TimeoutError, socket.timeout)):
        return True
    return getattr(exc, "timed_out", False) is True


class PublicSourceDown(SourceDown):
    """Public transport failure with explicit provider and failure category."""
    def __init__(self, message, *, timed_out=False, provider="yahoo", cause=None):
        super().__init__(message)
        self.timed_out = bool(timed_out)
        self.provider = provider
        if cause is not None:
            self.error_class = error_class(cause)


YahooUnavailable = PublicSourceDown


def _stale_stock(currency, quoted):
    # Admission checks the source timestamp and future dates separately.
    # A date-only feed may carry today's processing date before the US open.
    return market_calendar.stale_mark(currency, quoted, datetime.now(TZ))


def _stock_listing(position):
    """Normalize legacy HK/US/CN aliases for lookup only, never rewrite the holding."""
    symbol, currency = position["quote_symbol"], position["currency"]
    if position["provider"] != "yahoo":
        return symbol
    if currency == "CNY":
        skey = stock_valuation_key(position)
        return skey[1] if skey else symbol
    if currency not in ("USD", "HKD"):
        return symbol
    listing = canonical(symbol, currency)
    if position["asset_class"] == "equity":
        # canonical() also handles other markets. Reject mixed prefixes and
        # suffixes before normalizing the two independently stored codes.
        pattern = (r"(?:HK\.[0-9]{1,5}|[0-9]{1,5}\.HK|[0-9]{4,5})" if currency == "HKD"
                   else r"(?:US\.)?[A-Z][A-Z0-9-]*(?:\.[A-Z])?")
        if (not all(re.fullmatch(pattern, code.strip().upper()) for code in (symbol, position["symbol"]))
                or canonical(position["symbol"], currency) != listing):
            raise IdentityMismatch("仅对市场、币种和代码一致的挂牌证券更新行情，已保留原值")
    return listing


def _yahoo_observation(symbol, payload, observed_at, *, cached=False):
    chart = payload["chart"]
    rows = chart["result"]
    if chart.get("error") or not isinstance(rows, list) or len(rows) != 1:
        raise BadPayload("Yahoo未返回唯一行情")
    meta = rows[0]["meta"]
    if not isinstance(meta.get("symbol"), str) or meta["symbol"].upper() != symbol.upper():
        raise IdentityMismatch("Yahoo返回的证券代码不匹配")
    stamp, raw, curr = meta["regularMarketTime"], meta["regularMarketPrice"], meta["currency"]
    if (type(raw) not in (int, float) or not 0 < raw <= 1e15
            or type(stamp) not in (int, float) or not 0 < stamp <= observed_at.timestamp()):
        raise BadPayload("Yahoo行情价格或时间无效")
    if observed_at.timestamp() - stamp > 10 * 86400:
        raise StaleData("Yahoo行情原始快照超过10日")
    zone_name = {"USD": "America/New_York", "HKD": "Asia/Hong_Kong"}.get(curr)
    if cached and not zone_name:
        raise ValueError("公开缓存市场不匹配")
    if zone_name:
        venue = meta.get("exchangeName")
        if ((cached or "exchangeTimezoneName" in meta) and meta.get("exchangeTimezoneName") != zone_name
                or (cached or "instrumentType" in meta) and meta.get("instrumentType") not in ("EQUITY", "ETF")
                or venue is not None and (curr == "HKD") != (venue == "HKG")
                or symbol.upper().endswith(".HK") != (curr == "HKD")):
            raise IdentityMismatch("Yahoo行情市场或品种不匹配")
        zone = ZoneInfo(zone_name)
    else:
        zone = timezone(timedelta(seconds=meta["gmtoffset"]))
    dt = datetime.fromtimestamp(stamp, zone).date()
    if zone_name and not market_calendar.is_trading_day(curr, dt):
        raise StaleData("Yahoo行情时间不是交易日，已保留原值")
    return number(raw, "行情价格", .000000001), dt.isoformat(), curr


def public_quote(symbol):
    if not YAHOO_DIRECT_ENABLED:
        import free_market_sources
        try:
            row = free_market_sources.fetch_tencent_quote(symbol, market_currency(symbol))
            return tencent_stock_quote(row, market_currency(symbol))
        except Exception as exc:
            raise PublicSourceDown("腾讯公开行情暂不可用：" + str(exc)[:120],
                                   provider="tencent", cause=exc) from None
    errors = []
    failure = PublicSourceDown
    timed_out = False
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        try:
            payload = fetch_json(f"https://{host}/v8/finance/chart/{urllib.parse.quote(symbol, safe='')}?interval=1d&range=5d")
            quote = _yahoo_observation(symbol, payload, datetime.now(timezone.utc))
            return (*quote, "Yahoo Finance（非官方接入，可能延迟）")
        except (KeyError, TypeError, ValueError, OSError, OverflowError, AttributeError) as exc:
            if not isinstance(exc, OSError):
                failure = type(exc) if isinstance(exc, ConnectorError) else BadPayload
            if _is_timeout_error(exc):
                timed_out = True
            if isinstance(exc, urllib.error.HTTPError):
                exc.close()
                # A symbol rejected as missing or invalid is not a feed outage.
                if exc.code not in (403, 408, 429) and not 500 <= exc.code < 600:
                    failure = BadPayload
            errors.append(str(exc)[:80])
    message = "Yahoo暂不可用：" + "；".join(dict.fromkeys(errors))
    if failure is PublicSourceDown:
        raise PublicSourceDown(message, timed_out=timed_out)
    raise failure(message)


public_quote.direct_public_quote = True
yahoo_quote = public_quote
_original_public_quote = public_quote


def _public_fetcher():
    # Legacy clients may inject an adapter through the old module symbol.
    return yahoo_quote if public_quote is _original_public_quote else public_quote


_YAHOO_CACHE_PREFIX = "Yahoo Finance · 公开缓存（直连失败，可能延迟，采集于 "
_YAHOO_BATCH_SOURCE = "Yahoo Finance · 同批原始行情（短期报价未取得，可能延迟）"


class _QuoteRecovery:
    """One failed listing in a tenant batch. Collect prices, never account values."""
    def __init__(self, symbol, failure):
        self.symbol = symbol
        self.public = isinstance(failure, PublicSourceDown)
        self.failure = failure
        self.warning = str(failure)
        self.positions = []
        self.quote = None
        self.identity = {}
        self.since = ""
        self.conflict = False

    def observe(self, payload, fetched, source):
        # Neither adjusted closes, calculated profiles nor observation clocks
        # can stand in for an original regular-market price and trade time.
        price, dt, curr = _yahoo_observation(self.symbol, payload, fetched, cached=True)
        item = payload["chart"]["result"][0]
        meta = item["meta"]
        zone = ZoneInfo(meta["exchangeTimezoneName"])
        def market_day(stamp):
            if type(stamp) not in (int, float) or stamp > meta["regularMarketTime"]:
                raise ValueError("上市或拆股时间异常")
            return datetime.fromtimestamp(stamp, zone).date().isoformat()
        splits = (item.get("events") or {}).get("splits") or {}
        since = max((market_day(e["date"]) for e in splits.values()), default="")
        if meta.get("firstTradeDate") is not None:
            since = max(since, market_day(meta["firstTradeDate"]))
        # Check available listing evidence without requiring a legacy row to
        # acquire new fields. A later listing/split needs share reconciliation.
        self.since = max(self.since, since)
        for field in ("exchangeName", "firstTradeDate", "instrumentType"):
            if meta.get(field) is not None and self.identity.setdefault(field, meta[field]) != meta[field]:
                self.conflict = True
        if self.quote and dt == self.quote[1] and price != self.quote[0]:
            self.conflict = True
        if self.quote is None or dt >= self.quote[1]:
            self.quote = (price, dt, curr, source)

    def read_original(self):
        import dividend_public_cache
        payload, fetched = dividend_public_cache.read_chart(self.symbol)
        stamp = fetched.astimezone(TZ).isoformat(timespec="seconds")
        self.observe(payload, fetched, f"{_YAHOO_CACHE_PREFIX}{stamp}）")


def valid_nav_date(value):
    dt = valid_date(value)
    at = datetime.now(TZ)
    age = (at.date() - date.fromisoformat(dt)).days
    if not 0 <= age <= FUND_NAV_MAX_AGE_DAYS or market_calendar.stale_mark("CN", dt, at):
        raise StaleData(f"净值日期 {dt} 超出有效范围，已保留原值")
    return dt


def fund_quote(symbol):
    if not re.fullmatch(r"\d{6}", symbol):
        raise ValueError("基金代码格式错误")
    # The same public column can carry per-10,000-share income for money
    # funds. Verify product type before treating DWJZ as a unit NAV.
    from instrument_resolver import assert_unit_nav_fund
    assert_unit_nav_fund(symbol)
    payload = fetch_json(f"https://api.fund.eastmoney.com/f10/lsjz?fundCode={symbol}&pageIndex=1&pageSize=1",
                         {"Referer":f"https://fundf10.eastmoney.com/jjjz_{symbol}.html"})
    rows = payload.get("Data", {}).get("LSJZList", [])
    if not rows:
        raise ValueError("未取得正式净值，请检查基金代码和份额类别")
    row = rows[0]
    if row.get("JZZZL") == "" and str(row.get("DWJZ", "")) == "":
        raise ValueError("该产品未提供可用的单位净值")
    if isinstance(row.get("DWJZ"), bool):
        raise BadPayload("正式单位净值无效，已保留原值")
    return number(row["DWJZ"], "单位净值", .000000001), valid_nav_date(row["FSRQ"]), "CNY", "东方财富/天天基金·已公布单位净值（非官方接口）"


def identified_position_input(store, data):
    """Resolve again on save; a preview cannot forge a new market price/date."""
    kind = data.get('instrument_kind')
    if not kind:
        # Existing manual/advanced entry stays compatible with old clients.
        return {k: v for k, v in data.items() if k != '_resolved_quote_source'}
    import instrument_resolver
    result = instrument_resolver.resolve(store, {'kind': kind,
        'code': data.get('instrument_code'), 'market': data.get('instrument_market')})
    if result.get('needs_confirmation') and data.get('instrument_confirmed') is not True:
        raise ValueError('请先核对基金份额类别及人民币计价，美元份额不能使用人民币净值')
    resolved = result['position']
    result_data = dict(data)
    # Ownership, real shares and optional cost remain user inputs. Identity and
    # valuation come from the server's selected read-only data provider.
    for key in ('name', 'symbol', 'quote_symbol', 'currency', 'provider', 'price', 'quote_date'):
        result_data[key] = resolved[key]
    for key in ('asset_class', 'strategy', 'investment_style', 'region', 'issuer', 'exposure_group'):
        if key not in result_data and key in resolved:
            result_data[key] = resolved[key]
    result_data.update(is_snapshot=False, amount_only=False,
                       _resolved_quote_source=resolved['quote_source'])
    return result_data


def fetch_fx_rates(newest=None):
    """Return a dated pair of CNY reference rates from a single publication."""
    def checked_date(value):
        dt = valid_date(value)
        if dt > today():
            raise ValueError("汇率日期晚于当前日期，已拒绝覆盖")
        if newest and dt < newest:
            raise ValueError("汇率日期早于已保存的数据，已保留较新值")
        return dt

    for attempt in range(2):
        try:
            data = fetch_json("https://api.frankfurter.dev/v1/latest?base=USD&symbols=CNY,HKD")
            usd = number(data["rates"]["CNY"], minimum=.000001)
            hkd = number(data["rates"]["HKD"], minimum=.000001)
            return checked_date(data["date"]), {"USD": usd, "HKD": usd/hkd}, "Frankfurter·日参考汇率"
        except urllib.error.HTTPError:
            break
        except (OSError, http.client.HTTPException):
            if attempt == 0:
                time.sleep(1)
        except (KeyError, TypeError, ValueError):
            break

    data = fetch_json("https://www.chinamoney.com.cn/r/cms/www/chinamoney/data/fx/ccpr.json")
    dt = checked_date(data["data"]["lastDate"].split()[0])
    pairs = {row["vrtEName"]: row["price"] for row in data["records"]}
    rates = {curr: number(pairs[curr+"/CNY"], minimum=.000001) for curr in ("USD", "HKD")}
    return dt, rates, "中国外汇交易中心·人民币汇率中间价"


def _recover_daily_update(store, previous, results):
    """A full manual refresh can resolve the observed slot, but never certify a radar read."""
    if (not isinstance(previous, dict) or previous.get("outcome") not in ("partial", "failed")
            or not str(previous.get("slot")).startswith(today()+"/")
            or any(r.get("ok") is not True or r.get("error") or r.get("outcome") in ("cached", "broker_fallback")
                   for r in results)
            or not any(r.get("name") == "汇率" for r in results)):
        return
    profiles = [r for r in results if r.get("scope") == "profile"]
    if (previous.get("profile_error") and not profiles) or any(r.get("quote_updated") is not True for r in profiles):
        return
    # The scheduled reader reports radar errors separately in the same list.
    radar = previous.get("radar_errors")
    if not isinstance(radar, list):
        # Exact diagnostics for pre-migration slots with no typed radar field.
        radar = [e for e in previous.get("errors", []) if e in (
            "市场温度已有更新任务，本批等待固定补查。", "部分市场温度资料未取得，保留已有结果。",
            "市场温度后台同步失败，保留已有结果。")]
    if radar and radar == previous["errors"]:
        return
    verified = {(r.get("account_id"), r.get("provider")) for r in results
                if r.get("scope") == "account" and r.get("outcome") in ("updated", "unchanged")}
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        settings = store.get_settings(db)
        if (settings.get("daily_update_status") != previous
                or settings.get("daily_update_attempt") != previous["slot"]):
            return
        # Check the actual active marks under the same lock as the recovery.
        # An unused historical listing must not block a later successful batch.
        active = db.execute("""SELECT m.error, m.data FROM market_profiles m JOIN (
                SELECT provider, COALESCE(NULLIF(quote_symbol,''),symbol) AS symbol, currency
                FROM positions WHERE active=1 AND is_snapshot=0 AND provider!='manual'
                UNION SELECT provider,symbol,currency FROM watchlist WHERE active=1
            ) USING(provider,symbol,currency)""")
        if any(row["error"] or json.loads(row["data"]).get("history_error") for row in active):
            return
        managed = store.integrations.managed_accounts(db)
        if any((aid, row["provider"]) not in verified or row["error"] for aid, row in managed.items()):
            return
        recovered = dict(previous)
        recovered.pop("retry_scope", None)
        if recovered.get("desktop"):
            # A later bridge callback must not reopen a superseded request.
            if (recovered["desktop"].get("account_id"), "snaptrade") not in verified:
                return
            recovered["scheduled_desktop"] = recovered.pop("desktop")
        stamp = now()
        retry_radar = bool(radar and previous.get("retry_radar"))
        recovered.update(outcome="partial" if radar else "success", manual_recovered_at=stamp,
                         errors=radar, profile_error=False, account_incomplete=False, retry_radar=retry_radar,
                         retry_needed=retry_radar, retry_accounts=False, retry_providers={}, retry_market=False)
        if not radar:
            recovered["last_success_at"] = stamp
        store.put_setting(db, "daily_update_status", recovered)


_ACCOUNT_KEYS = {"account:futu", "account:schwab", "account:ths_ledger", "account:tos"}
_MARKET_KEYS = {"stock:CN", "stock:US", "stock:HK", "fund_nav", "fx"}
_SOURCE_KEYS = _ACCOUNT_KEYS | _MARKET_KEYS | {"radar"}


def _sync_scope(scope):
    if scope is None:
        return None
    if (not isinstance(scope, list) or not scope
            or any(not isinstance(key, str) or key not in _SOURCE_KEYS for key in scope)):
        raise ValueError("请选择有效的更新来源")
    return frozenset(scope)


def _source_health(db):
    result = {}
    for row in db.execute("SELECT * FROM source_health ORDER BY key"):
        streak = row["fail_streak"]
        status = "green" if not streak else "yellow" if streak < 3 else "red"
        result[row["key"]] = dict(row, status=status)
    return result


def _record_sources(db, results, default_key=None):
    """One observation per logical feed per batch, even with duplicate symbols."""
    groups = {}
    for row in results:
        key = row.get("source_key", default_key)
        if key not in _SOURCE_KEYS or row.get("ok") is None or row.get("outcome") == "superseded":
            continue
        if row.get("outcome") == "broker_reused" or (
                row.get("scope") == "profile" and row.get("quote_updated") is False
                and not row.get("error") and not row.get("warning")):
            continue
        groups.setdefault(key, []).append(row)
    stamp = now()
    for key, rows in groups.items():
        failed = next((r for r in rows if r.get("ok") is False or r.get("error")
                       or r.get("outcome") in ("cached", "broker_fallback")), None)
        observation = max((str(r.get("date") or r.get("as_of") or r.get("completed_at") or "")[:10]
                           for r in rows if r.get("ok") is True), default="")
        try:
            observation = valid_date(observation)
        except ValueError:
            observation = None
        message = category = ""
        if failed:
            category = failed.get("error_class") or SourceDown.error_class
            message = str(failed.get("error") or failed.get("warning") or "本次来源更新失败")[:200]
        db.execute("""INSERT INTO source_health
            (key,kind,last_attempt_at,last_ok_at,last_error,error_class,fail_streak,last_observation_date,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?)
            ON CONFLICT(key) DO UPDATE SET last_attempt_at=excluded.last_attempt_at,
                last_ok_at=COALESCE(excluded.last_ok_at,source_health.last_ok_at),
                last_error=excluded.last_error, error_class=excluded.error_class,
                fail_streak=CASE WHEN excluded.fail_streak=0 THEN 0 ELSE source_health.fail_streak+1 END,
                last_observation_date=COALESCE(excluded.last_observation_date,source_health.last_observation_date),
                updated_at=excluded.updated_at""",
            (key, key.split(":")[0], stamp, None if failed else stamp, message, category,
             int(bool(failed)), None if failed else observation, stamp))


def _sync_fx(store, results):
    # A second Store can refresh FX while either network request is pending.
    fx_sql = "SELECT * FROM fx WHERE currency!='CNY' ORDER BY currency"
    with store.db() as db:
        prior_fx = db.execute(fx_sql).fetchall()
    try:
        # A broken or future-dated legacy row must not veto its repair.
        valid_days, prior_rates = [], {}
        for row in prior_fx:
            try:
                prior_rates[row["currency"]] = store.valuation_rate(row, row["currency"])
            except MissingValuation:
                continue
            valid_days.append(row["as_of"])
        newest = max(valid_days, default=None)
        dt, rates, source = fetch_fx_rates(newest)
        if newest and dt < newest:
            raise ValueError("汇率日期早于已保存的数据，已保留较新值")
        fx_error = None
    except Exception as exc:
        fx_class = error_class(exc)
        fx_error = str(exc)[:300] or "汇率更新失败"
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute(fx_sql).fetchall() != prior_fx:
            results.append({"name":"汇率","source_key":"fx","ok":None,"outcome":"superseded"})
        elif fx_error:
            db.execute("UPDATE fx SET error=? WHERE currency!='CNY'", (fx_error,))
            results.append({"name":"汇率","source_key":"fx","ok":False,"error":fx_error[:200],"error_class":fx_class})
        else:
            for curr, rate in rates.items():
                db.execute("INSERT OR REPLACE INTO fx VALUES(?,?,?,?,?)", (curr,rate,dt,source,""))
            changed = {curr for curr,rate in rates.items() if prior_rates.get(curr)!=rate and curr!="CNY"}
            if changed and any(r[0] in changed for r in db.execute("SELECT DISTINCT currency FROM positions WHERE active=1")):
                store.mark_close_pending(db)
            results.append({"name":"汇率","source_key":"fx","ok":True,"date":dt})


def sync_quotes(store, force_profiles=False, refresh_accounts=False, include_funds=True, *,
                retry_providers=None, accounts_only=False, daily_claim=None, scope=None):
    """Compatibility entry point for scheduled and existing quote-only callers."""
    trigger = "manual" if not daily_claim else "retry" if daily_claim.get("attempt_count") == 2 else "scheduled"
    return run_sync(store, trigger, scope, force_profiles=force_profiles, refresh_accounts=refresh_accounts,
                    include_funds=include_funds, retry_providers=retry_providers,
                    accounts_only=accounts_only, daily_claim=daily_claim)


def run_sync(store, trigger, scope=None, *, force_profiles=None, refresh_accounts=True, include_funds=None,
             retry_providers=None, accounts_only=False, daily_claim=None):
    if trigger not in ("manual", "scheduled", "retry"):
        raise ValueError("无效同步类型")
    scope = _sync_scope(scope)
    if force_profiles is None:
        force_profiles = trigger == "manual" or (scope is not None and daily_claim is None)
    if include_funds is None:
        include_funds = trigger == "manual" or bool(scope and "fund_nav" in scope)
    providers = None
    if scope:
        providers = {k.split(":")[1] for k in scope & _ACCOUNT_KEYS}
        refresh_accounts = bool(providers or retry_providers)
        accounts_only = not scope & _MARKET_KEYS
    if not store.sync_lock.acquire(blocking=False):
        return
    store.sync_state = {"running":True,"trigger":trigger,"started_at":now(),"finished_at":None,"results":[]}
    results = []
    accounts = {}
    cached_profile_misses = ()
    previous = None
    try:
        if scope and "radar" in scope:
            try:
                radar = market_radar.refresh(store, fetch_json, force=True)
                if radar is None:
                    results.append(dict(source_key="radar", ok=None, outcome="busy"))
                else:
                    results.extend(dict(r, source_key="radar") for r in radar)
            except Exception as exc:
                results.append(dict(source_key="radar", ok=False, error="市场温度更新失败", error_class=error_class(exc)))
        if (scope is None and force_profiles and refresh_accounts and include_funds and not accounts_only
                and daily_claim is None and retry_providers is None):
            with store.db() as db:
                previous = store.get_settings(db).get("daily_update_status")
        if refresh_accounts:
            options = {"providers": providers} if providers is not None and retry_providers is None else {}
            accounts = store.integrations.automatic(retry_providers=retry_providers, daily_claim=daily_claim, **options)
            for account in accounts["results"]:
                account["scope"] = "account"
                # The desktop binding owns both its native and SnapTrade readers.
                provider = account.get("provider")
                account["source_key"] = "account:" + ("tos" if provider == "snaptrade" else str(provider))
            results.extend(accounts["results"])
            if accounts_only:
                # A failed account can introduce an unpriced listing on its
                # sole retry. Do not rerun FX or unrelated successful symbols.
                updated = {r["account_id"] for r in accounts["results"] if r.get("ok") is True
                           and r.get("outcome") == "updated" and r.get("account_id")}
                needed = {}
                if updated and scope is None:
                    for p in store.overview()["positions"]:
                        if p["account_id"] in updated and p.get("missing_price"):
                            key = stock_valuation_key(p)
                            if key:
                                needed[("yahoo",key[1],key[2])] = p
                if needed:
                    marks = store.tools.refresh_marks(needed,lambda symbol:store.integrations.quote("stock",symbol,_public_fetcher()))
                    results.extend(dict(r,scope="profile") for r in marks)
                # Applying a snapshot can commit even when another balance
                # cannot be valued. Check before declaring the retry complete.
                snapshot = store.capture_after_update()
                for account in accounts["results"]:
                    if account.get("committed"):
                        account.update(snapshot)
                if snapshot["snapshot_status"] == "pending":
                    results.append(dict(name="估值快照", ok=False, error=snapshot["warning"]))
                return results
        if scope is None or "fx" in scope:
            _sync_fx(store, results)
        if scope and not scope & (_MARKET_KEYS - {"fx"}):
            if "fx" in scope:
                snapshot = store.capture_after_update()
                if snapshot["snapshot_status"] == "pending":
                    results.append(dict(name="估值快照", ok=False, error=snapshot["warning"]))
            return results
        with store.db() as db:
            positions = store.integrations.public_quote_rows(db)
            broker_quotes, _ = store.integrations.verified_broker_stock_quotes(db)
            selected_stock_source = store.get_settings(db).get("stock_source", "yahoo")
            watch_rows = [dict(r) for r in db.execute("SELECT symbol,currency FROM watchlist WHERE active=1 AND provider='yahoo'")]
            # Signed positions cannot be overwritten by the ordinary price
            # writer. Refresh their independent marks even if product
            # enrichment is skipped or fails before visiting this listing.
            separate = {}
            for row in db.execute("""SELECT p.* FROM positions p JOIN position_links l ON l.position_id=p.id
                    JOIN account_links a ON a.provider=l.provider AND a.external_id=l.external_id
                    AND a.account_id=p.account_id WHERE p.active=1 AND p.provider='yahoo'
                    AND l.provider IN ('tos','futu','ths_ledger') AND (a.auto_apply=0 OR p.price IS NULL)"""):
                key = stock_valuation_key(dict(row))
                if key:
                    separate[key] = dict(row)

            morning = (daily_claim or {}).get("slot", "").endswith("/morning")
            if morning:
                at = datetime.fromisoformat(daily_claim["attempted_at"])
                previous_close = market_calendar.last_session("CN", at).isoformat()
                marked = set()
                for r in db.execute(
                        "SELECT symbol,data FROM market_profiles WHERE provider='yahoo' AND currency='CNY' AND error=''"):
                    try:
                        mark = json.loads(r["data"])
                        if (mark.get("quote_date") == previous_close and type(mark.get("price")) in (int, float)
                                and 0 < mark["price"] <= 1e15):
                            marked.add(r["symbol"])
                    except (ValueError, TypeError, AttributeError):
                        continue

        def include(row):
            provider, curr = row.get("provider", "yahoo"), row["currency"]
            if scope and quote_source_key(provider, curr) not in scope:
                return False
            if not morning or curr != "CNY" or provider != "yahoo":
                return True
            symbol = row.get("quote_symbol") or row["symbol"]
            # Broker receipts and mainland watchlist prices need independent
            # marks. A position just updated by this batch still needs its profile.
            if row.get("account_sync_provider") or "quote_date" not in row:
                current = symbol in marked
            else:
                current = row.get("quote_date") == previous_close and row.get("id") not in catch_up
            return refresh_policy.quote_due("morning", curr, current,
                                            missing=bool(row.get("sync_error") or row.get("missing_price")))

        catch_up = set()
        positions = [p for p in positions if include(p)]
        catch_up.update(p["id"] for p in positions)
        watch_rows = [w for w in watch_rows if include(w)]
        separate = {k: p for k, p in separate.items() if include(p)}

        def current_broker_quote(skey):
            if not skey:
                return None
            bq = broker_quotes.get(skey)
            if (not bq or bq.get("has_error") or bq.get("tier") != 40 or not bq.get("is_current")
                    or not 0 <= bq["age_days"] <= 10 or _stale_stock(bq["currency"], bq["quote_date"])
                    or bq["quote_date"] > today()
                    or not uses_yahoo_for_currency(selected_stock_source, bq["currency"])):
                return None
            return bq

        def fallback_broker_quote(skey):
            if not skey:
                return None
            bq = broker_quotes.get(skey)
            if (not bq or bq.get("has_error") or bq.get("tier") != 40
                    or not 0 <= bq["age_days"] <= 10 or _stale_stock(bq["currency"], bq["quote_date"])
                    or bq["quote_date"] > today()
                    or not uses_yahoo_for_currency(selected_stock_source, bq["currency"])):
                return None
            return bq

        watch_symbols = []
        for w in watch_rows:
            skey = stock_symbol_key(w["symbol"], w["currency"])
            if not current_broker_quote(skey):
                watch_symbols.append(w["symbol"])
        for p in positions:
            if p['provider'] == 'yahoo':
                try:
                    listing = _stock_listing(p)
                    skey = stock_valuation_key(p)
                    bq = current_broker_quote(skey)
                    if not (bq and bq["currency"] == p["currency"] and bq["quote_date"] >= (p["quote_date"] or "")):
                        watch_symbols.append(listing)
                except ValueError:
                    pass  # Invalid holdings receive their own error below.
        try:
            if watch_symbols or scope is None:
                store.integrations.prime_stock_quotes(watch_symbols)
        except Exception as exc:
            results.append({'name':'股票批量报价','ok':False,'error':str(exc)[:200]})
        cache, failures, direct, pending = {}, {}, {}, {}
        yahoo_budget = dict(elapsed=0.0, consecutive_outages=0, consecutive_timeouts=0, tripped="")
        provider_budget = {}

        def _trip_yahoo(elapsed, timed_out):
            yahoo_budget["elapsed"] += elapsed
            yahoo_budget["consecutive_outages"] += 1
            if timed_out:
                yahoo_budget["consecutive_timeouts"] += 1
            if yahoo_budget["elapsed"] >= YAHOO_BATCH_BUDGET_SECONDS:
                yahoo_budget["tripped"] = "Yahoo暂不可用：本批耗时已达上限，已跳过后续直连以继续更新其他标的"
            elif yahoo_budget["consecutive_timeouts"] >= YAHOO_MAX_CONSECUTIVE_TIMEOUTS:
                yahoo_budget["tripped"] = "Yahoo暂不可用：连续超时，已熔断本批直连以继续更新其他标的"
            elif yahoo_budget["consecutive_outages"] >= YAHOO_MAX_CONSECUTIVE_OUTAGES:
                yahoo_budget["tripped"] = "Yahoo暂不可用：连续拒绝或报错，已熔断本批直连以继续更新其他标的"

        def batch_quote(symbol):
            # One direct lookup per symbol in this tenant's batch, including
            # the subsequent product pass. Never cache an account valuation.
            if symbol in failures:
                raise failures[symbol].with_traceback(None)
            if symbol in direct:
                return direct[symbol]
            if yahoo_budget["tripped"]:
                failures[symbol] = PublicSourceDown(yahoo_budget["tripped"])
                raise failures[symbol]
            started = time.monotonic()
            try:
                direct[symbol] = _public_fetcher()(symbol)
                yahoo_budget["consecutive_outages"] = 0
                yahoo_budget["consecutive_timeouts"] = 0
                return direct[symbol]
            except PublicSourceDown as exc:
                # With direct access off, the same recovery path wraps Tencent
                # failures. They say nothing about Yahoo or other listings.
                if exc.provider == "yahoo" and YAHOO_DIRECT_ENABLED:
                    _trip_yahoo(time.monotonic() - started, getattr(exc, "timed_out", False))
                failures[symbol] = exc
                raise
            except ValueError as exc:
                failures[symbol] = exc
                raise

        batch_quote.yahoo_direct = YAHOO_DIRECT_ENABLED
        separate_quotes = {}
        def stock_quote(symbol):
            key = stock_symbol_key(symbol,market_currency(symbol))
            if key not in separate:
                return request_stock_quote(symbol)
            if key not in separate_quotes:
                try:
                    separate_quotes[key] = request_stock_quote(symbol)
                except Exception as exc:
                    separate_quotes[key] = exc
            value = separate_quotes[key]
            if isinstance(value, Exception):
                raise value
            return value

        def request_stock_quote(symbol):
            non_futu_selected = selected_stock_source if selected_stock_source in ("hithink", "tushare", "ifind", "schwab") else None
            applies_to_selected = (
                non_futu_selected is not None
                and ((non_futu_selected == "schwab" and market_currency(canonical(symbol)) == "USD")
                     or (non_futu_selected in ("hithink", "tushare") and market_currency(canonical(symbol)) == "CNY")
                     or non_futu_selected == "ifind")
            )
            pstate = provider_budget.setdefault(non_futu_selected, dict(elapsed=0.0, timeouts=0, tripped="")) if applies_to_selected else None
            if pstate and pstate["tripped"]:
                raise pstate["tripped"].with_traceback(None)
            started = time.monotonic()
            try:
                quote = store.integrations.quote("stock", symbol, batch_quote)
            except Exception as exc:
                if pstate is not None:
                    pstate["elapsed"] += time.monotonic() - started
                    if _is_timeout_error(exc):
                        pstate["timeouts"] += 1
                    if isinstance(exc, (AuthRequired, RateLimited)):
                        pstate["tripped"] = exc
                    elif pstate["timeouts"] >= PROVIDER_MAX_CONSECUTIVE_TIMEOUTS or pstate["elapsed"] >= PROVIDER_BATCH_BUDGET_SECONDS:
                        pstate["tripped"] = SourceDown(f"{non_futu_selected} 连续超时，已跳过后续请求以继续更新其他标的")
                raise
            if pstate is not None:
                pstate["timeouts"] = 0
            if quote[2] == "CNY" and not valid_mainland_quote_day(date.fromisoformat(quote[1]), datetime.now(TZ)):
                raise StaleData("沪深行情日期异常，保留原值")
            if (quote is direct.get(symbol) and quote[2] in ("USD", "HKD") and
                    _stale_stock(quote[2], quote[1])):
                message = f"行情日期 {quote[1]} 超过有效交易日范围"
                failures[symbol] = PublicSourceDown(message, cause=StaleData(message),
                                                     provider="yahoo" if YAHOO_DIRECT_ENABLED else "tencent")
                raise failures[symbol]
            return quote

        def nav_quote(symbol):
            price, dt, currency, source = store.integrations.quote("fund", symbol, fund_quote)
            return price, valid_nav_date(dt), currency, source

        def write_position(p, recovery=None):
            info = dict(name=p["name"], account_id=p["account_id"], provider=p["provider"],
                        source_key=quote_source_key(p["provider"], p["currency"]),
                        affected_position_ids=[p["id"]])
            try:
                if p['provider'] == 'fund_nav':
                    from instrument_resolver import assert_unit_nav_fund
                    assert_unit_nav_fund(p['quote_symbol'])
                symbol = _stock_listing(p)
                if p["provider"] == "yahoo" and recovery is None:
                    skey = stock_valuation_key(p)
                    bq = current_broker_quote(skey)
                    if bq and bq["currency"] == p["currency"] and bq["quote_date"] >= (p["quote_date"] or ""):
                        source = format_broker_reuse_source(bq)
                        written = store.integrations.write_public_quote(
                            p, quote=(bq["price"], bq["quote_date"], bq["currency"], source))
                        if written:
                            results.append(dict(info, ok=True, outcome="broker_reused",
                                                date=bq["quote_date"], price=bq["price"], source=source))
                        else:
                            results.append(dict(info, ok=None, outcome="superseded"))
                        return
                key = (p["provider"], symbol, p["currency"])
                eligible = (p["provider"] == "yahoo" and p["currency"] in ("USD", "HKD")
                            and p["asset_class"] == "equity")
                if eligible and recovery is None and symbol in pending:
                    pending[symbol].positions.append(p)
                    return
                if recovery is not None:
                    if recovery.conflict:
                        raise ValueError(f"{recovery.warning}；挂牌身份或同日报价冲突，已保留原值")
                    if not recovery.quote:
                        if recovery.public:
                            fb = fallback_broker_quote(stock_valuation_key(p))
                            if fb and fb["currency"] == p["currency"] and fb["quote_date"] > (p["quote_date"] or ""):
                                source = format_broker_reuse_source(fb)
                                written = store.integrations.write_public_quote(
                                    p, quote=(fb["price"], fb["quote_date"], fb["currency"], source))
                                if written:
                                    results.append(dict(info, ok=True, outcome="broker_fallback",
                                                        warning=recovery.warning, date=fb["quote_date"],
                                                        price=fb["price"], source=source))
                                else:
                                    results.append(dict(info, ok=None, outcome="superseded"))
                                return
                            raise ValueError(f"{recovery.warning}；没有可核验的同源公开缓存，已保留原值")
                        raise recovery.failure
                    cache[key] = recovery.quote
                if key not in cache:
                    try:
                        cache[key] = nav_quote(symbol) if p["provider"] == "fund_nav" else stock_quote(symbol)
                    except ConnectorError as exc:
                        # Cached history cannot override an identity or payload error.
                        public = (isinstance(exc, PublicSourceDown) and symbol in failures
                                  and exc.error_class in (SourceDown.error_class, StaleData.error_class))
                        futu = p["selected_source"] == '"futu"'
                        if not eligible or not (public or futu):
                            raise
                        pending[symbol] = _QuoteRecovery(symbol, exc)
                        pending[symbol].positions.append(p)
                        return
                price, dt, curr, source = cache[key]
                if type(price) not in (float, int) or not 0 < price <= 1e15:
                    raise BadPayload("报价无效，已保留原值")
                dt = valid_date(dt)
                if curr != p["currency"]:
                    raise IdentityMismatch(f"行情币种{curr}与持仓币种{p['currency']}不一致，已拒绝覆盖")
                if dt > today():
                    raise StaleData("行情日期晚于当前日期，已拒绝覆盖")
                unchanged_cache = False
                if recovery is not None:
                    zone = ZoneInfo("America/New_York" if curr == "USD" else "Asia/Hong_Kong")
                    if ((p["quote_date"] or "") < recovery.since or date.fromisoformat(dt).weekday() >= 5
                            or dt > datetime.now(zone).date().isoformat()):
                        raise ValueError(f"{recovery.warning}；请核对交易日、上市或拆股后的持仓，已保留原值")
                    # A later download of the same settled price must not move
                    # the original timestamp, clear an error or count as new.
                    unchanged_cache = (recovery.public and dt == p["quote_date"] and price == p["price"] and not p["sync_error"]
                                       and (p["quote_source"].startswith(_YAHOO_CACHE_PREFIX)
                                            or p["quote_source"] == _YAHOO_BATCH_SOURCE))
                    if unchanged_cache:
                        source = p["quote_source"]
                    elif dt <= (p["quote_date"] or ""):
                        kind = "公开缓存" if source.startswith(_YAHOO_CACHE_PREFIX) else "补查报价"
                        raise ValueError(f"{recovery.warning}；{kind}日期未晚于已有估值，已保留原值")
                if dt < (p["quote_date"] or ""):
                    raise StaleData("行情日期早于已有估值，已保留较新值")
                if (p["provider"] == "yahoo" and p["currency"] in ("USD", "HKD")
                        and _stale_stock(curr, dt)):
                    issue = recovery.warning + "；" if recovery is not None else ""
                    raise StaleData(f"{issue}行情日期 {dt} 超过有效交易日范围，已保留原值")
                written = store.integrations.write_public_quote(p, quote=(price, dt, curr, source))
                if written:
                    if recovery is not None:
                        outcome = "cached" if source.startswith(_YAHOO_CACHE_PREFIX) else "recovered"
                        info.update(outcome=outcome, warning=recovery.warning, source=source)
                    results.append(dict(info, ok=None if unchanged_cache else True, date=dt, price=price))
            except Exception as exc:
                message = str(exc)[:300] or "行情更新失败，已保留原值"
                written = store.integrations.write_public_quote(p, error=message)
                if written:
                    results.append(dict(info, ok=False, error=message[:200],
                                        error_class=error_class(recovery.failure if recovery else exc)))
            if not written:
                results.append(dict(info, ok=None, outcome="superseded"))

        for p in positions:
            if p["provider"] != "fund_nav" or include_funds:
                write_position(p)

        invalid = (ValueError, OSError, KeyError, TypeError, OverflowError, AttributeError)
        for recovery in pending.values():
            if recovery.public:
                try:
                    recovery.read_original()
                except invalid:
                    pass

        # Observe the original response already requested for dividend history.
        # A malformed dividend must not discard a separately valid quote.
        def profile_fetch(url):
            is_yahoo_url = url.startswith(("https://query1.finance.yahoo.com/", "https://query2.finance.yahoo.com/"))
            if is_yahoo_url and yahoo_budget["tripped"]:
                raise PublicSourceDown(yahoo_budget["tripped"])
            started = time.monotonic()
            try:
                payload = fetch_json(url)
            except Exception as exc:
                if is_yahoo_url and (isinstance(exc, OSError) or _is_timeout_error(exc)):
                    if not isinstance(exc, urllib.error.HTTPError) or exc.code in (403, 408, 429) or 500 <= exc.code < 600:
                        _trip_yahoo(time.monotonic() - started, _is_timeout_error(exc))
                raise
            match = re.fullmatch(r"https://query[12]\.finance\.yahoo\.com/v8/finance/chart/([A-Z0-9.-]+)"
                                 r"\?range=2y&interval=1d&events=div%2Csplits", url)
            recovery = pending.get(match[1]) if match else None
            if recovery and recovery.public:
                try:
                    recovery.observe(payload, datetime.now(timezone.utc), _YAHOO_BATCH_SOURCE)
                except invalid:
                    pass
            return payload

        observed_misses = set()

        visited = set()
        def profile_quote(symbol):
            visited.add(stock_symbol_key(symbol,market_currency(symbol)))
            recovery = pending.get(symbol)
            try:
                quote = stock_quote(symbol)
            except PublicSourceDown:
                if recovery and recovery.public:
                    if not recovery.conflict and recovery.quote and recovery.quote[3] == _YAHOO_BATCH_SOURCE:
                        return recovery.quote
                    observed_misses.update((p["quote_symbol"], p["currency"]) for p in recovery.positions)
                raise
            # A selected OpenD market snapshot can arrive during the product
            # pass. Reuse only the independent quote adapter's checked result.
            if recovery and not recovery.public and symbol not in direct:
                recovery.quote = quote
            return quote

        try:
            profiles = store.tools.refresh_market(
                profile_fetch if YAHOO_DIRECT_ENABLED else None,
                profile_quote, nav_quote, force_profiles, include_funds=include_funds,
                **({"include": include} if scope or morning else {}),
            )
        except Exception:
            profiles = [dict(name="产品资料", ok=False, error="产品资料更新失败，保留已有资料")]
        if missing := separate.keys() - visited:
            profiles = [*profiles, *store.tools.refresh_marks(
                {("yahoo", key[1], key[2]): separate[key] for key in sorted(missing)}, profile_quote)]
        for recovery in pending.values():
            for p in recovery.positions:
                write_position(p, recovery)
        results.extend(dict(r, scope="profile") for r in profiles)
        if observed_misses and len(observed_misses) == sum(r.get("ok") is False for r in profiles):
            cached_profile_misses = sorted(observed_misses)
        snapshot = store.capture_after_update()
        # The FX refresh can repair a gap after the broker committed its update.
        for account in accounts.get("results", ()):
            if account.get("committed"):
                account.update(snapshot)
        if snapshot["snapshot_status"] == "pending":
            results.append(dict(name="估值快照",ok=False,error=snapshot["warning"]))
        elif previous:
            _recover_daily_update(store, previous, results)
    finally:
        finished = {"running":False,"trigger":trigger,"started_at":store.sync_state["started_at"],"finished_at":now(),"results":results}
        if cached_profile_misses:
            finished["_cached_profile_misses"] = cached_profile_misses
        if accounts:
            finished["account_sync_status"] = accounts["status"]
        try:
            with store.db() as db:
                _record_sources(db, results)
        finally:
            store.sync_state = finished
            store.sync_lock.release()
    return results


def health(store, *, deep=False):
    try:
        with contextlib.closing(sqlite3.connect(store.path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
            ok = db.execute("SELECT 1 FROM settings LIMIT 1").fetchone() is not None
            if deep:
                ok = ok and db.execute("PRAGMA quick_check").fetchone()[0]=="ok"
    except (sqlite3.Error, OSError, ValueError):
        ok=False
    return dict(ok=ok,db_ok=ok,**({"quick_check":"ok" if ok else "failed"} if deep else {}))


class Handler(BaseHTTPRequestHandler):
    @property
    def store(self):
        return getattr(self,"_request_store",None) or self.server.store
    def log_message(self, fmt, *args):
        # Do not log financial payloads, query strings, or credentials.
        if ("?" in getattr(self, "path", "") or "snaptrade" in getattr(self, "requestline", "")
                or (args and isinstance(args[0], str) and "/api/" in args[0])):
            return
        return

    def accepts_gzip(self):
        """An explicit denial overrides wildcard support, including q=0."""
        values = self.headers.get_all('Accept-Encoding', [])
        weights = {}
        for entry in ','.join(values).split(','):
            parts = [value.strip() for value in entry.split(';')]
            coding = parts[0].lower()
            if not coding:
                continue
            quality, seen = 1., False
            for parameter in parts[1:]:
                key, separator, value = parameter.partition('=')
                if key.strip().lower() != 'q':
                    continue
                raw = value.strip()
                if seen or not separator or not re.fullmatch(r'(?:0(?:\.\d{0,3})?|1(?:\.0{0,3})?)', raw):
                    quality = 0.
                    break
                seen, quality = True, float(raw)
            weights.setdefault(coding, []).append(quality)
        explicit = weights.get('gzip')
        return all(value > 0 for value in explicit) if explicit else any(value > 0 for value in weights.get('*', []))

    @staticmethod
    def viewer_id(principal):
        """Only a verified principal may supply the stable viewer discriminator."""
        ident = principal.get('id') if isinstance(principal, dict) else None
        return ident if isinstance(ident, str) and ident else None

    def viewer_matches(self, principal, path):
        """A stale page can veto a request, never select a tenant or authenticate."""
        viewer = self.viewer_id(principal)
        if not viewer or not path.startswith("/api/"):
            return True
        supplied = self.headers.get_all("X-JieFolio-Viewer", [])
        if supplied:
            if supplied == [viewer]:
                return True
        else:
            # Fetch metadata identifies legacy page requests, not authority.
            # Bootstrap, sign-out and the independent callback have no page ID.
            browser = any(k in self.headers for k in ("Sec-Fetch-Mode","Sec-Fetch-Site","Sec-Fetch-Dest"))
            if self.command == "GET":
                # The initial state establishes the viewer. An image tag has
                # no custom headers and resolves only in the signed-in ledger.
                guarded = path not in ("/api/state","/api/auth/status","/api/access") and not path.startswith("/api/collection/image/")
            else:
                guarded = path not in ("/api/auth/logout", "/api/connections/ths_ledger/finish",
                                       "/api/connections/snaptrade/finish")
            if not (browser and guarded and self.server.auth.has_multiple_users()):
                return True
        self.reply({"code":"viewer_changed","error":"登录账号可能已切换或页面版本已过期，请刷新页面并核对当前账户后重试。"},409)
        return False

    def reply(self, data, status=200, content_type="application/json; charset=utf-8", extra=None, *, cache_static=False):
        body = json.dumps(data, ensure_ascii=False, allow_nan=False).encode() if content_type.startswith("application/json") else data
        headers = dict(extra or {})
        compressible = content_type.startswith('text/') or content_type.split(';', 1)[0] in (
            'application/json', 'application/javascript', 'application/manifest+json', 'image/svg+xml')
        static = cache_static and self.command == 'GET' and status == 200 and content_type.split(';', 1)[0] in (
            'text/javascript', 'application/javascript', 'text/css', 'image/svg+xml',
            'image/png', 'image/x-icon', 'image/jpeg', 'image/webp', 'image/gif')
        if static:
            etag = 'W/"'+hashlib.sha256(body).hexdigest()+'"'
            headers['ETag'] = etag
            candidates = ','.join(self.headers.get_all('If-None-Match', [])).split(',')
            if any(value.strip() in ('*', etag, etag[2:]) for value in candidates):
                status = 304
        if compressible:
            vary = []
            for key in list(headers):
                if key.lower() == 'vary':
                    vary.extend(value.strip() for value in str(headers.pop(key)).split(',') if value.strip())
            if '*' in vary:
                headers['Vary'] = '*'
            else:
                seen, unique = set(), []
                for value in [*vary, 'Accept-Encoding']:
                    if value.lower() not in seen:
                        seen.add(value.lower())
                        unique.append(value)
                headers['Vary'] = ', '.join(unique)
        has_body = status not in (204, 304) and not 100 <= status < 200
        if has_body and compressible and len(body) >= 1024 and self.accepts_gzip():
            encoded = gzip.compress(body, compresslevel=5, mtime=0)
            if len(encoded) < len(body):
                body = encoded
                headers['Content-Encoding'] = 'gzip'
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if has_body:
            self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "private, no-cache, must-revalidate" if static else "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if getattr(self,"path","").split("?")[0] == "/snaptrade-oauth-callback":
            self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self' 'sha256-QK84o2ik6tBM6+GQGzuU81cg95kSDtqpjuDJ2XhJsko='; style-src 'unsafe-inline'; img-src data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        else:
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        for k,v in headers.items():
            self.send_header(k,v)
        try:
            self.end_headers()
            if has_body:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # A cancelled client cannot receive a second response. Let the
            # request handler finish and close its streams without reusing them.
            self.close_connection = True

    def allowed(self, write=False):
        ok,message = remote_access.authorize(self.headers,write=write,peer=self.client_address[0],
            public_origin=getattr(self.server,'public_origin',None),transport=getattr(self.server,'transport','local'),
            port=self.server.server_port)
        if not ok:
            self.reply({"error": message}, 403)
        return ok

    def auth_origin(self):
        public=remote_access.public_origin_for_host(self.headers.get("Host"),
            getattr(self.server,"public_origin",None),getattr(self.server,"public_origin_aliases",()))
        if public:return public
        return "http://"+self.headers.get("Host","")

    def local_setup_allowed(self):
        return getattr(self.server,"transport","local")=="local" and not getattr(self.server,"demo",False) and not getattr(self.server,"public_origin",None)

    def snaptrade_origin(self):
        primary = getattr(self.server, "public_origin", None)
        origin = self.auth_origin()
        return origin == schwab_integration.PRIMARY_ORIGIN and (
            origin == primary or (not primary and self.local_setup_allowed()))

    def snaptrade_available(self, *, disconnect=False):
        user, origin = self.current_user, self.auth_origin()
        # Explicitly configured only after verifying callback log suppression.
        return bool(runtime.service_allows("snaptrade") and user and user.get("role") == "admin" and self.store is self.server.store
                    and user["id"] == self.server.auth.primary_id()
                    and (disconnect or origin == os.environ.get("JIEFOLIO_SNAPTRADE_ORIGIN"))
                    and self.snaptrade_origin())

    def snaptrade_post(self, path):
        # Use fixed errors at this boundary, including malformed JSON, redirect,
        # provider and network failures. Never reflect callback data.
        try:
            origin = self.auth_origin()
            if (not self.snaptrade_available(disconnect=path == "/api/connections/snaptrade/disconnect")
                    or self.headers.get("Origin") != origin
                    or self.headers.get_content_type() != "application/json"
                    or self.headers.get("Transfer-Encoding") or self.path != path):
                return self.reply({"error":"此入口未开放"},403)
            sizes = self.headers.get_all("Content-Length",[])
            if len(sizes) != 1 or not 0 < int(sizes[0]) <= 8192:
                return self.reply({"error":"请求长度无效"},400)
            data = json.loads(self.rfile.read(int(sizes[0])))
            if not isinstance(data,dict):
                raise ValueError
            owner = self.current_user["id"]
            token = personal_auth.session_token(self.headers,origin)
            def active():
                return self.server.auth.principal(token,origin) == self.current_user
            binding = hashlib.sha256((owner+"\0"+token).encode()).hexdigest()
            result = schwab_integration.interact(self.store, path.removeprefix("/api/connections/snaptrade/"), data,
                owner=owner, origin=origin, session=binding, active=active)
            return self.reply(result)
        except schwab_integration.PreviewError as exc:
            if path == "/api/connections/snaptrade/preview":
                print(f"[snaptrade_preview] status={exc.status} reason={exc.reason}", file=sys.stderr, flush=True)
                hint = schwab_integration.preview_hint(exc.status)
                return self.reply({
                    "error": f"SnapTrade 只读预览未通过：{hint}（代码：{exc.reason}）。未改动账本或绑定，原 Mac 同步不受影响。",
                    "code": exc.reason,
                }, 400)
            return self.reply({"error":"SnapTrade 未完成。请核对登录、授权、账户关联及只读资料后重试。"},400)
        except Exception:
            return self.reply({"error":"SnapTrade 未完成。请核对登录、授权、账户关联及只读资料后重试。"},400)

    def auth_guard(self,path):
        self.current_user=None
        self._request_store=None
        if not hasattr(self.server,"auth"):
            self.reply({"error":"个人登录服务未就绪"},503);return False
        manager=self.server.auth
        if manager is None:
            self.reply({"error":"登录服务未就绪"},503);return False
        public={"/login","/login.js","/login.css","/style.css","/app-icon.png","/app-icon.svg","/favicon.ico","/manifest.webmanifest","/api/health","/api/auth/status","/ths-oauth-callback","/ths-oauth-callback.js"}
        public.update(("/snaptrade-oauth-callback","/snaptrade-oauth-callback.js"))
        if self.command=="GET" and path in public:return True
        try:
            origin=self.auth_origin();token=personal_auth.session_token(self.headers,origin)
            simulation = path == "/api/steward/simulate" and self.command == "POST"
            if simulation:
                if not isinstance(manager, multiuser_auth.MultiUserAuth):
                    self.reply({"error":"请先登录个人账号"},401)
                    return False
                principal = manager.principal(token, origin, touch=False)
            else:
                principal = manager.principal(token, origin) if hasattr(manager, "principal") else None
            if principal:
                if not self.viewer_matches(principal,path):return False
                registry=getattr(self.server,"tenants",None)
                if registry is None:
                    self.reply({"error":"独立账本服务未就绪"},503);return False
                self.current_user=principal
                self._request_store=registry.for_user(principal,read_only=True) if simulation else registry.for_user(principal)
                return True
            if not hasattr(manager,"principal") and manager.user(token,origin):return True
        except personal_auth.AuthError as exc:
            self.reply({"error":str(exc)},exc.status);return False
        if self.command=="GET" and path=="/":
            self.reply(b"",302,content_type="text/plain",extra={"Location":"/login"})
        else:self.reply({"error":"请先登录个人账号","login_required":True},401)
        return False

    def handle_auth_post(self,path):
        manager=getattr(self.server,"auth",None)
        if manager is None:return self.reply({"error":"个人登录服务未就绪"},503)
        try:
            origin=self.auth_origin()
            expected=origin
            if self.headers.get("Origin")!=expected or self.headers.get("X-JieFolio-App")!="1":
                raise personal_auth.AuthError("请求来源不受信任",403)
            if self.headers.get_content_type()!="application/json":raise personal_auth.AuthError("请使用JSON请求",415)
            if self.headers.get("Transfer-Encoding"):raise personal_auth.AuthError("不支持此请求格式")
            sizes=self.headers.get_all("Content-Length",[])
            if len(sizes)!=1:raise personal_auth.AuthError("请求长度无效")
            size=int(sizes[0])
            if size<0 or size>8192:raise personal_auth.AuthError("登录请求过大",413)
            data=runtime.read_object(self.rfile,size)
            if not isinstance(data,dict):raise personal_auth.AuthError("请求格式无效")
            token=personal_auth.session_token(self.headers,origin)
            if getattr(self.server,"demo",False):
                if path=="/api/auth/login" and not data:
                    data=dict(username="demo",password=self.server.demo_secret)
                elif path!="/api/auth/logout":
                    raise personal_auth.AuthError("演示模式不支持账户修改",403)
            if hasattr(manager,"principal") and (path.startswith("/api/auth/admin/") or path in ("/api/auth/password","/api/auth/logout")):
                if not self.viewer_matches(manager.principal(token,origin),path):return
            if path=="/api/auth/register":
                if not hasattr(manager,"register"):raise personal_auth.AuthError("当前未开放注册",403)
                manager.register(data.get("username"),data.get("password"),data.get("invite_code"))
                token=manager.login(data["username"],data["password"],origin)
                return self.reply({"ok":True},extra={"Set-Cookie":personal_auth.set_cookie(origin,token)})
            if path=="/api/auth/admin/users":
                if not hasattr(manager,"list_users"):raise personal_auth.AuthError("未启用多用户管理",404)
                return self.reply({"users":manager.list_users(token,origin),"invites":manager.list_invites(token,origin),
                                   "registration_enabled":manager.registration_enabled()})
            if path=="/api/auth/admin/invites":
                if not hasattr(manager,"create_invite"):raise personal_auth.AuthError("未启用多用户管理",404)
                return self.reply(manager.create_invite(token,origin,data.get("note",""),data.get("expires_days",7)))
            if path=="/api/auth/admin/invites/revoke":
                if not hasattr(manager,"revoke_invite"):raise personal_auth.AuthError("未启用多用户管理",404)
                manager.revoke_invite(token,origin,data.get("invite_id"))
                return self.reply({"ok":True})
            if path=="/api/auth/admin/members/create":
                if not hasattr(manager,"create_user"):raise personal_auth.AuthError("未启用多用户管理",404)
                return self.reply(manager.create_user(token,origin,data.get("username"),data.get("password")))
            if path=="/api/auth/admin/registration":
                if not hasattr(manager,"set_registration"):raise personal_auth.AuthError("未启用多用户管理",404)
                manager.set_registration(token,origin,data.get("enabled"));return self.reply({"ok":True})
            if path=="/api/auth/admin/status":
                if not hasattr(manager,"set_active"):raise personal_auth.AuthError("未启用多用户管理",404)
                manager.set_active(token,origin,data.get("user_id"),data.get("active"));return self.reply({"ok":True})
            if path=="/api/auth/setup":
                if not self.local_setup_allowed():raise personal_auth.AuthError("请使用本机终端创建管理员",403)
                manager.setup(data.get("username"),data.get("password"))
                token=manager.login(data["username"],data["password"],origin)
                return self.reply({"ok":True},extra={"Set-Cookie":personal_auth.set_cookie(origin,token)})
            if path=="/api/auth/login":
                token=manager.login(data.get("username"),data.get("password"),origin,token)
                return self.reply({"ok":True},extra={"Set-Cookie":personal_auth.set_cookie(origin,token)})
            if path=="/api/auth/logout":
                manager.logout(token)
                return self.reply({"ok":True},extra={"Set-Cookie":personal_auth.set_cookie(origin,clear=True)})
            if path=="/api/auth/password":
                manager.change(token,origin,data.get("current_password"),data.get("new_password"))
                return self.reply({"ok":True,"message":"密码已修改，请重新登录"},extra={"Set-Cookie":personal_auth.set_cookie(origin,clear=True)})
            return self.reply({"error":"未找到登录操作"},404)
        except personal_auth.AuthError as exc:
            self.reply({"error":str(exc)},exc.status,extra={"Retry-After":str(exc.retry)} if exc.retry else None)
        except (ValueError,TypeError,UnicodeError):self.reply({"error":"登录请求格式无效"},400)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if not self.allowed():
            return
        if not self.auth_guard(path):return
        if path in ("/snaptrade-oauth-callback","/snaptrade-oauth-callback.js","/api/connections/snaptrade/finish"):
            if not self.snaptrade_origin() or path.endswith("/finish") or (path.endswith(".js") and self.path != path):
                return self.reply({"error":"此入口不可用"},404)
            if path == "/snaptrade-oauth-callback" and not urllib.parse.urlsplit(self.path).query:
                return self.reply("授权未完成。请启用本站脚本后重试。".encode(),content_type="text/plain; charset=utf-8")
        try:
            if path == "/api/auth/status":
                manager=self.server.auth
                origin=self.auth_origin()
                token=personal_auth.session_token(self.headers,origin)
                principal=manager.principal(token,origin) if manager and hasattr(manager,"principal") else None
                if not self.viewer_matches(principal,path):return
                user=principal["username"] if principal else manager.user(token,origin) if manager else None
                initialized=manager.initialized() if manager else False
                return self.reply({"initialized":initialized,"authenticated":bool(user),"username":user,"demo":getattr(self.server,"demo",False),
                                   "viewer_id":self.viewer_id(principal),"role":principal["role"] if principal else None,
                                   "registration_enabled":manager.registration_enabled() if manager and hasattr(manager,"registration_enabled") else False,
                                   "invite_registration_enabled":bool(getattr(manager,"has_invites",lambda:False)()),
                                   "setup_allowed":self.local_setup_allowed()})
            if path == "/privacy":
                import privacy_projection
                mode=urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get('mode',['masked'])[0]
                return self.reply(privacy_projection.render(self.store.overview(),mode,getattr(self.server,"demo",False)),
                                  content_type="text/html; charset=utf-8")
            if path == "/api/access":
                return self.reply({"enabled":False,"mode":getattr(self.server,"transport","local")})
            if path in ("/api/state","/api/overview"):
                return self.reply({**self.store.overview(),'viewer_id':self.viewer_id(self.current_user),
                     'demo':getattr(self.server,'demo',False),'adapters':sorted(runtime.adapters())})
            if path in ("/api/health", "/api/health/deep"):
                deep = path.endswith("/deep")
                if deep and (self.current_user or {}).get("role") != "admin":
                    return self.reply({"error":"仅管理员可查看"},403)
                result = health(self.store, deep=deep)
                return self.reply(result, 200 if result["ok"] else 503)
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if path == "/api/collection":
                result=collection_workflow.load(self.store,query.get("month",[None])[0]);result.pop("draft",None)
                return self.reply(result)
            if path.startswith("/api/collection/image/"):
                raw,mime=collection_workflow.image(self.store,path.rsplit("/",1)[1])
                return self.reply(raw,content_type=mime)
            if path in ("/api/review/panorama","/api/annual-panorama"):
                return self.reply(annual_review.panorama(self.store, {k:v[0] for k,v in query.items()}))
            if path == "/api/review":
                params={k:v[0] for k,v in query.items()}
                if params.get('archive_id'):
                    with self.store.db() as db:
                        row=db.execute('SELECT payload,created_at FROM review_archives WHERE id=?',(params['archive_id'],)).fetchone()
                    if not row:raise ValueError('复盘存档不存在')
                    payload=json.loads(row[0]);payload['archived_at']=row[1]
                    with self.store.db() as db:payload['archives']=[dict(r) for r in db.execute('SELECT id,title,mode,created_at FROM review_archives ORDER BY created_at DESC LIMIT 100')]
                    return self.reply(payload)
                return self.reply(wealth_reports.review(self.store,params))
            if path == "/api/market-radar":
                return self.reply(market_radar.summary(self.store))
            if path == "/api/fund-discovery":
                return self.reply(fund_discovery.summary(self.store,query.get('category',[None])[0],query.get('window',['1'])[0]))
            if path == "/api/dividend-discovery":
                return self.reply(dividend_discovery.summary(self.store,query.get('market',['CNY'])[0]))
            if path == "/api/stock-analysis":
                return self.reply(stock_analysis.summary(self.store,query.get('symbol',[None])[0],query.get('currency',[None])[0]))
            if path == "/api/notifications":
                return self.reply(notification_center.status(self.store))
            if path == "/api/watchlist":
                return self.reply({"items":dividend_discovery.enrich_watches(self.store,fund_discovery.enrich_watches(self.store,self.store.tools.watches()))})
            if path == "/api/product":
                return self.reply(self.store.tools.product(query.get("source",["position"])[0],query.get("id",[""])[0]))
            if path == "/api/monthly":
                return self.reply(collection_workflow.monthly_preview(self.store,query.get("month",[today()[:7]])[0],query.get("archive_id",[None])[0]))
            if path == "/api/monthly/archives":
                return self.reply({"items":self.store.tools.archive_list()})
            if path == "/api/connections":
                result = self.store.integrations.state()
                if self.snaptrade_available():
                    result["snaptrade"] = schwab_integration.status(self.store)
                elif self.snaptrade_available(disconnect=True):
                    saved = schwab_integration.status(self.store)
                    if saved["authorized"]:
                        result["snaptrade"] = dict(saved, enabled=False, disconnect_only=True)
                return self.reply(result)
            if path == "/api/connections/previews":
                return self.reply({"snapshots":self.store.integrations.previews()})
            if path == "/api/connections/activity":
                return self.reply({"items":self.store.integrations.activity()})
            if path == "/api/export":
                with self.store.db() as db:
                    data = {table:[dict(r) for r in db.execute("SELECT * FROM "+table)] for table in ("settings","accounts","positions","fx","ledger","snapshots","portfolio_baseline","watchlist","market_profiles","dividend_events","dividend_receipts","monthly_archives","review_archives","collection_drafts","collection_uploads","email_events","email_conditions","stock_research_cache","stock_research_notes","stock_research_reports","stock_research_state","stock_thesis_reviews","market_radar_cache","account_links","position_links","external_snapshots","external_activity")}
                return self.reply({"version":3,"exported_at":now(),"data":data},extra={"Content-Disposition":'attachment; filename="jiefolio-assets-export.json"'})
            files = {"/benchmark-review.js":"benchmark-review.js","/benchmark-review.css":"benchmark-review.css","/research-upgrades.js":"research-upgrades.js","/research-upgrades.css":"research-upgrades.css","/":"index.html","/login":"login.html","/login.js":"login.js","/login.css":"login.css","/ths-oauth-callback":"ths-oauth-callback.html","/ths-oauth-callback.js":"ths-oauth-callback.js","/account.js":"account.js","/app.js":"app.js","/allocation-lenses.js":"allocation-lenses.js","/allocation-recommendation.js":"allocation-recommendation.js","/live-view.js":"live-view.js","/products.js":"products.js","/fund-discovery.js":"fund-discovery.js","/fund-discovery.css":"fund-discovery.css","/dividend-discovery.js":"dividend-discovery.js","/dividend-discovery.css":"dividend-discovery.css","/stock-analysis.js":"stock-analysis.js","/stock-analysis.css":"stock-analysis.css","/monthly.js":"monthly.js","/reviews.js":"reviews.js","/collection.js":"collection.js","/steward.js":"steward.js","/market-radar.js":"market-radar.js","/connections.js":"connections.js","/style.css":"style.css","/manifest.webmanifest":"manifest.webmanifest","/app-icon.svg":"app-icon.svg","/app-icon.png":"app-icon.png","/favicon.ico":"app-icon.png","/template.csv":"template.csv","/platform-template.csv":"platform-template.csv"}
            files["/glance.js"] = "glance.js"
            files["/projection.js"] = "projection.js"
            files.update({"/panorama.js":"panorama.js", "/panorama.css":"panorama.css",
                          "/snaptrade-oauth-callback":"snaptrade-oauth-callback.html",
                          "/snaptrade-oauth-callback.js":"snaptrade-oauth-callback.js"})
            if re.fullmatch(r'/logos/[a-z0-9_-]+\.(?:svg|png|ico|jpg|webp|gif)',path):
                candidate=ROOT/'static'/path.lstrip('/')
                if candidate.is_file():files[path]=path.lstrip('/')
            if path not in files:
                return self.reply({"error":"未找到页面"},404)
            file = ROOT / "static" / files[path]
            mime = {".html":"text/html; charset=utf-8",".js":"text/javascript; charset=utf-8",".css":"text/css; charset=utf-8",".csv":"text/csv; charset=utf-8",".webmanifest":"application/manifest+json",".svg":"image/svg+xml",".png":"image/png",".ico":"image/x-icon",".jpg":"image/jpeg",".webp":"image/webp",".gif":"image/gif"}[file.suffix]
            self.reply(file.read_bytes(),content_type=mime,cache_static=path != "/snaptrade-oauth-callback.js" and file.suffix in ('.js','.css','.svg','.png','.ico','.jpg','.webp','.gif'))
        except ValueError as exc:
            self.reply({"error":str(exc)},400)
        except Exception:
            self.reply({"error":"暂时无法读取，请刷新后重试。"},500)

    def simulate_post(self):
        # allowed(write=True) already checks the host, origin and X-JieFolio-App.
        # Local writes elsewhere tolerate an absent origin. Simulation never does.
        if not self.headers.get("Origin") or self.path != "/api/steward/simulate":
            return self.reply({"error":"请求来源不受信任"},403)
        def unique(pairs):
            if len(dict(pairs)) != len(pairs):
                raise ValueError
            return dict(pairs)
        def invalid(_):
            raise ValueError
        try:
            sizes = self.headers.get_all("Content-Length", [])
            if (self.headers.get_all("Transfer-Encoding") or len(sizes) != 1 or
                    not re.fullmatch(r"[0-9]{1,5}", sizes[0]) or not 0 < int(sizes[0]) <= 16384 or
                    len(self.headers.get_all("Content-Type", [])) != 1 or self.headers.get_content_type() != "application/json"):
                raise ValueError
            data = json.loads(self.rfile.read(int(sizes[0])).decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid)
        except (ValueError, RecursionError):
            return self.reply({"error":"请提交有效的模拟方案（最多 16 KB）"},400)
        try:
            with self.store.lock:
                state = self.store.overview()
                watches = self.store.tools.watches(state)
            return self.reply(wealth_steward.simulate(state, data, watches=watches))
        except ValueError as exc:
            return self.reply({"error":str(exc)},400)
        except Exception:
            return self.reply({"error":"暂时无法模拟，请刷新后重试"},500)

    def do_POST(self):
        if not self.allowed(write=True):
            return
        path = urllib.parse.urlparse(self.path).path
        if path.startswith("/api/auth/"):
            return self.handle_auth_post(path)
        if not self.auth_guard(path):return
        if not runtime.permitted(path,getattr(self.server,"demo",False)):
            return self.reply({"error":"当前模式未启用此数据来源或操作"},403)
        if path == "/api/steward/simulate":
            return self.simulate_post()
        if path.startswith("/api/connections/snaptrade/"):
            return self.snaptrade_post(path)
        try:
            size = int(self.headers.get("Content-Length", 0))
            if size < 0 or size > (8_500_000 if urllib.parse.urlparse(self.path).path=="/api/collection/upload" else 2_000_000):
                raise ValueError("请求体过大")
            data = runtime.read_object(self.rfile,size)
            if not isinstance(data, dict):
                raise ValueError("请求内容必须是JSON对象")
            path = urllib.parse.urlparse(self.path).path
            store = self.store
            if path.startswith('/api/connections/') and not runtime.connection_allowed(path,data):
                return self.reply({"error":"此连接器未启用"},403)
            if path == "/api/market-radar/refresh":
                threading.Thread(target=market_radar.refresh,args=(store,fetch_json,True),daemon=True).start()
                return self.reply({"ok":True,"message":"市场历史行情后台更新中"},202)
            if path == '/api/benchmarks/refresh':
                key=data.get('benchmark')
                if not isinstance(key,str) or key not in {row['id'] for row in benchmark_data.catalog()}:raise ValueError('请选择支持的对照基准')
                return self.reply(benchmark_data.start_refresh(keys=[key],force=True),202)
            if path == "/api/fund-discovery/refresh":
                result = fund_discovery.start_refresh(store,data)
                if result.get('ok') is False:
                    return self.reply({'error':result['message']},409)
                return self.reply(result,202)
            if path == "/api/fund-discovery/watch":
                return self.reply(fund_discovery.add_watch(store,data))
            if path == "/api/dividend-discovery/refresh":
                return self.reply(dividend_discovery.start_refresh(store,data),202)
            if path == "/api/dividend-discovery/watch":
                return self.reply(dividend_discovery.add_watch(store,data))
            if path == "/api/stock-analysis/refresh":
                return self.reply(stock_analysis.start_refresh(store,data),202)
            if path == '/api/portfolio-risk/refresh':
                result = fund_holdings_cache.start_refresh(store)
                return self.reply(result, 400 if result.get('error') else 202)
            if path == "/api/stock-analysis/thesis":
                return self.reply(stock_analysis.save_thesis(store,data))
            if path == '/api/stock-analysis/review':
                symbol, currency = stock_analysis._identity(data.get('symbol'), data.get('currency'))
                stock_analysis._selected_subject(store, symbol, currency)
                import thesis_reviews
                result = thesis_reviews.save(store, {**data, 'symbol': symbol, 'currency': currency})
                result['item'] = stock_analysis.summary(store, symbol, currency)['items'][0]
                return self.reply(result)
            if path == '/api/instruments/resolve':
                import instrument_resolver
                return self.reply(instrument_resolver.resolve(store, data))
            if path == '/api/instruments/search':
                import instrument_resolver
                return self.reply(instrument_resolver.search(store, data))
            if path == "/api/collection":
                return self.reply(collection_workflow.update(store,data,interactive=True))
            if path == "/api/collection/upload":
                return self.reply(collection_workflow.upload(store,data))
            if path.startswith("/api/connections/"):
                manager = store.integrations
                operation = path[len("/api/connections/"):]
                if operation=="save":
                    return self.reply(manager.save(data.get("provider"),data))
                if operation=="sources":
                    return self.reply(manager.sources(data))
                if operation=="test":
                    return self.reply(manager.test(data.get("provider")))
                if operation=="fetch":
                    return self.reply(manager.fetch(data.get("provider")))
                if operation=="schwab/start":
                    return self.reply(manager.schwab_start())
                if operation=="schwab/finish":
                    return self.reply(manager.schwab_finish(data.get("callback_url")))
                if operation=="ths_ledger/start":
                    return self.reply(manager.ths_ledger_start(self.auth_origin()))
                if operation=="ths_ledger/finish":
                    return self.reply(manager.ths_ledger_finish(data.get("callback_url")))
                if operation=="import":
                    return self.reply(manager.import_file(data.get("provider"),str(data.get("csv","")),data.get("as_of"),data.get("currency","CNY"),data.get("kind","stock")))
                if operation=="apply":
                    return self.reply(manager.apply(data.get("snapshot_id"),data.get("account_id"),bool(data.get("confirmed")),bool(data.get("auto_apply"))))
                if operation=="preview":
                    return self.reply(manager.preview(data.get("snapshot_id"),data.get("account_id")))
                if operation=="unlink":
                    return self.reply(manager.unlink(data.get("provider"),data.get("external_id")))
                return self.reply({"error":"未找到连接接口"},404)
            if path == "/api/review/archive":
                store.capture()
                return self.reply({'id':wealth_reports.archive(store,data)})
            if path == "/api/positions":
                result = {"id":store.create_position(data)}
            elif path.startswith("/api/positions/"):
                ident = path.rsplit("/",1)[1]
                if data.get("action") == "remove":
                    store.remove_position(ident)
                    result = {"ok":True}
                elif data.get("action") == "classify_bond":
                    group = store.save_bond_classification(ident, data.get("exposure_group"))
                    return self.reply({"id": ident, "exposure_group": group})
                else:
                    result = {"id":store.save_position(identified_position_input(store, data), ident)}
            elif path == "/api/accounts":
                with store.db() as db:
                    result = {"id":store.account(db, data.get("name"), data.get("currency"))}
            elif path == "/api/ledger":
                result = {"id":store.transaction(data)}
            elif path == "/api/settings":
                store.settings(data)
                result = {"ok":True}
                if data and (data.keys() <= annual_review.DEFAULTS.keys() or data.keys() == {"adjustment_display"}):
                    return self.reply(result)  # Assumptions and display preferences never trigger capture or archive.
            elif path == "/api/allocation/recommendation/apply":
                return self.reply(store.adopt_recommendation(data))
            elif path == "/api/plan":
                return self.reply(store.plan(data.get("budget",0),data.get("funding_mode","new"),
                                             data.get("allocation_basis"), data.get("maturing_holding_id")))
            elif path == "/api/watchlist":
                result={"id":store.tools.save_watch(data)}
            elif path.startswith("/api/watchlist/"):
                parts=path.split("/")
                if len(parts)==5 and parts[-1]=="buy":
                    result={"id":store.tools.buy_watch(parts[-2],data)}
                elif data.get("action")=="archive":
                    with store.db() as db:
                        db.execute("UPDATE watchlist SET active=0 WHERE id=?",(parts[-1],))
                    result={"ok":True}
                else:
                    result={"id":store.tools.save_watch(data,parts[-1])}
            elif path == "/api/dividends":
                result={"id":store.tools.save_dividend(data)}
            elif path == "/api/dividends/receive":
                result={"id":store.tools.receive_dividend(data)}
            elif path == "/api/monthly/archive":
                result=collection_workflow.update(store,{**data,"action":"freeze"},interactive=True)
                return self.reply({"id":result["saves"][-1]["id"]})
            elif path in ("/api/import/preview","/api/import/commit"):
                result = store.csv_import(str(data.get("csv","")),path.endswith("commit"),bool(data.get("replace_snapshots",True)))
            elif path == "/api/sync":
                scope = data.get("scope")
                if "scope" in data and scope is None:
                    raise ValueError("请选择有效的更新来源")
                _sync_scope(scope)
                threading.Thread(target=run_sync, args=(store,"manual",scope), daemon=True).start()
                return self.reply({"ok":True,"message":"正在后台更新，失败时保留原值"},202)
            elif path == "/api/snapshot":
                store.capture()
                return self.reply({"ok":True})
            else:
                return self.reply({"error":"未找到接口"},404)
            # All mutations reaching this point have committed. A derived
            # snapshot failure must not prompt users to submit money again.
            try:
                store.capture()
            except MissingValuation as exc:
                result.update(committed=True, snapshot_status="pending",
                              warning=f"已保存，{exc}。请勿重复记账。")
            except Exception:
                result.update(committed=True, snapshot_status="pending",
                              warning="已保存，估值快照待补。请勿重复记账，核对汇率后重试保存今日快照。")
            else:
                if path in ("/api/positions","/api/ledger"):
                    result.update(committed=True, snapshot_status="ok", warning="")
            self.reply(result)
        except (RequestConflict, collection_workflow.PreviewStale) as exc:
            code = "request_conflict" if isinstance(exc, RequestConflict) else "preview_stale"
            self.reply({"code":code,"error":str(exc)},409)
        except (ValueError, KeyError, TypeError, sqlite3.IntegrityError) as exc:
            payload = {'error': str(exc)}
            if isinstance(getattr(exc, 'entry_hint', None), dict):
                payload['entry_hint'] = exc.entry_hint
            self.reply(payload,400)
        except Exception:
            self.reply({"error":"服务处理失败，请刷新核对保存状态后再重试。"},500)


def daily_update(store, at=None):
    """Prepare quotes twice daily, with one persisted retry after 60 minutes.

    These are collection windows, not exchange-calendar assertions. An old
    but valid source observation keeps its actual date. NAV has its own task.
    """
    at = (at or datetime.now(TZ)).astimezone(TZ)
    attempt = refresh_policy.attempt(at, 'quotes')
    if not attempt or store.sync_lock.locked():
        return False
    with store.db() as db:
        # Store locks are process-local. Read and claim the slot atomically
        # even if another Store has already opened this same tenant ledger.
        db.execute("BEGIN IMMEDIATE")
        settings = store.get_settings(db)
        if not settings.get('auto_sync'):
            return False
        previous = settings.get('daily_update_status')
        previous = previous if isinstance(previous, dict) else {}
        claimed = settings.get('daily_update_attempt')
        if isinstance(claimed, str) and claimed != attempt:
            # Slot names do not sort chronologically ("asia" follows "morning").
            try:
                if datetime.fromisoformat(previous['attempted_at']) > at:
                    return False
            except (KeyError, TypeError, ValueError):
                pass
        same = claimed == attempt
        retry_providers = previous.get('retry_providers') if same else None
        incomplete = False
        if same:
            try:
                retry_at = datetime.fromisoformat(previous['retry_at'])
                retry_due = (retry_at.tzinfo is not None and at >= retry_at
                             and previous.get('slot') == attempt
                             and previous.get('outcome') in ('failed', 'partial', 'running')
                             and previous.get('retry_needed', True)
                             and previous.get('attempt_count') == 1)
            except (KeyError, TypeError, ValueError):
                retry_due = False
            if not retry_due:
                return False
            # Interrupted/legacy claims have no proof of which accounts are
            # still due. Do not reissue a desktop request or take over again.
            incomplete = previous.get('account_incomplete', False)
            if not isinstance(retry_providers, dict):
                retry_providers = {}
                if previous.get('retry_accounts', True):
                    incomplete = bool(db.execute("SELECT 1 FROM account_links WHERE auto_apply=1 LIMIT 1").fetchone())
        status = dict(slot=attempt, attempted_at=at.isoformat(timespec='seconds'),
            attempt_count=2 if same else 1, outcome='running',
            retry_at=previous.get('retry_at') if same else (at+timedelta(minutes=60)).isoformat(timespec='seconds'),
            last_success_at=previous.get('last_success_at'), errors=[])
        if same:
            status['retry_attempted_at'] = at.isoformat(timespec='seconds')
            # Preserve the first round across restarts even if the retry
            # only covers a subset of the accounts or market data.
            for field in ('account_checks', 'market_checks'):
                if field in previous:
                    status[field] = previous[field]
        # Claim the batch and its sole retry before any external I/O.
        store.put_setting(db, 'daily_update_attempt', attempt)
        store.put_setting(db, 'daily_update_status', status)
    results, errors = [], []
    observed = []
    market = not same or previous.get('retry_market', True)
    profile_error = not market and previous.get('profile_error', False)
    retry_keys = {}
    desktop = previous.get('desktop') if same else None
    unknown = False
    try:
        options = dict(retry_providers=retry_providers, accounts_only=not market) if retry_providers else {}
        if same and market and previous.get("retry_scope"):
            options["scope"] = previous["retry_scope"]
        quoted = []
        if market or retry_providers:
            quoted = sync_quotes(store, refresh_accounts=not same or bool(retry_providers), include_funds=False,
                                 daily_claim=dict(status), **options)
        if not isinstance(quoted, list):
            errors.append('另一项同步正在进行，本批股票与账户资料等待固定补查。')
            unknown = True
        observed = quoted if isinstance(quoted, list) else []
        results.extend(r for r in observed if isinstance(r, dict))
        accounts = [r for r in results if r.get('scope') == 'account']
        for r in accounts:
            if r.get('provider') == 'tos' and r.get('outcome') == 'requested' and r.get('request_id'):
                desktop = {key:r.get(key) for key in ('device_id','request_id','account_id')}
            elif r.get('ok') is False and r.get('retry_key'):
                retry_keys.setdefault(r['provider'], {})[r['account_id']] = r['retry_key']
            elif r.get('ok') is not True or r.get('error'):
                incomplete = True
        if retry_providers and not set(retry_providers) <= {r.get('provider') for r in accounts}:
            incomplete = True
        failed = [r for r in results if r.get('scope') != 'account' and (r.get('ok') is False or r.get('error'))]
        profile_error = profile_error or any(r.get('scope') == 'profile' for r in failed)
        if any(r.get('scope') != 'profile' for r in failed):
            errors.append('部分账户、汇率或股票资料未取得，保留已有数据。')
        if any(r.get('outcome') == 'cached' for r in results):
            errors.append('部分股票直连失败，已采用同源公开缓存，按原行情日估值。')
    except Exception:
        unknown = True
        errors.append('账户、汇率或股票后台同步失败，保留已有数据。')
    market_errors = len(errors)
    try:
        radar = market_radar.refresh(store, fetch_json) if not same or previous.get('retry_radar', True) else []
        if radar is None:
            errors.append('市场温度已有更新任务，本批等待固定补查。')
        radar = radar if isinstance(radar, list) else []
        radar = [r for r in radar if isinstance(r, dict)]
        with store.db() as db:
            _record_sources(db, radar, "radar")
        results.extend(radar)
        if any(r.get('ok') is False for r in radar):
            errors.append('部分市场温度资料未取得，保留已有结果。')
    except Exception:
        with store.db() as db:
            _record_sources(db, [dict(ok=False, error="市场温度后台同步失败")], "radar")
        errors.append('市场温度后台同步失败，保留已有结果。')
    claim = dict(status)
    checks = list(status.get('account_checks', []))
    for r in observed:
        if (not isinstance(r,dict) or r.get('scope') != 'account' or not r.get('account_id')
                or r.get('provider') not in ('ths_ledger','futu','snaptrade')):
            continue
        # Only this execution's actual account result can certify the slot.
        # No remote identifiers, raw errors, retry keys or position IDs.
        receipt = {k:r[k] for k in ('provider','account_id','ok','outcome') if k in r}
        if r.get('ok') is True and r.get('outcome') in ('updated','unchanged'):
            for field in ('as_of','uploaded_at','positions_as_of','balances_as_of','read_at','verified_at',
                          'applied_at','valuation_only','no_new_upload'):
                if r.get(field) is not None:
                    receipt[field] = r[field]
        checks.append(dict(receipt, attempt=status['attempt_count']))
    if checks:
        status['account_checks'] = checks
    quotes = [r for r in observed if isinstance(r,dict) and r.get('scope') == 'profile']
    if market or quotes:
        fx = next((r for r in observed if isinstance(r,dict) and r.get('name') == '汇率'),{})
        status['market_checks'] = [*status.get('market_checks',[]),
            dict(attempt=status['attempt_count'], fx_ok=fx.get('ok'), fx_date=fx.get('date'),
                 refreshed=sum(r.get('quote_updated') is True for r in quotes),
                 failed=sum(r.get('ok') is False for r in quotes))]
    if len(errors) > market_errors:
        status["radar_errors"] = errors[market_errors:]
    retry_radar = len(errors) > market_errors or unknown
    if retry_keys:
        errors.append('部分账户同步失败，保留已有数据。')
    # Persist the retry scope in the same slot claim. A failed product profile
    # is visible, but cannot by itself trigger another account or price read.
    status.update(retry_needed=bool(errors) and not same, retry_accounts=bool(retry_keys) and not same,
                  retry_providers=retry_keys if not same else {}, retry_market=bool(market_errors) and not same,
                  retry_radar=retry_radar and not same)
    if not same and market_errors and not unknown:
        retry_rows = [r for r in observed if isinstance(r, dict) and r.get("scope") != "account"
                      and (r.get("ok") is False or r.get("error") or r.get("outcome") == "cached")]
        if retry_rows and all(r.get("source_key") in _MARKET_KEYS for r in retry_rows):
            status["retry_scope"] = sorted({r["source_key"] for r in retry_rows})
    if unknown and not same:
        # An interrupted read with unknown account progress must not turn
        # into a request for all providers on restart.
        with store.db() as db:
            incomplete = bool(db.execute("SELECT 1 FROM account_links WHERE auto_apply=1 LIMIT 1").fetchone())
    if incomplete:
        status['account_incomplete'] = True
        errors.append('部分账户未能核验，保留已有数据。')
    if desktop:
        status['desktop'] = desktop
    if profile_error:
        status['profile_error'] = True
        errors.append('部分产品资料未取得，行情与账户结果另行核验。')
    prior_partial = same and previous.get('outcome') == 'partial'
    status.update(outcome=('partial' if (prior_partial or any(r.get('ok') is True for r in results)) else 'failed') if errors else 'success',
                  finished_at=now(), errors=errors)
    if not errors and not desktop:
        status['last_success_at'] = status['finished_at']
    with store.db() as db:
        db.execute("BEGIN IMMEDIATE")
        settings = store.get_settings(db)
        if settings.get('daily_update_status') == claim:
            store.put_setting(db, 'daily_update_status', status)
    return True


def _background_allowed(store):
    check = getattr(store, 'background_allowed', None)
    try:
        return check() is True if callable(check) else True
    except Exception:
        return False


def _background_result(store, name, exc=None):
    """Keep job failures visible without writing financial payloads to logs."""
    try:
        with store.db() as db:
            status = store.get_settings(db).get('background_job_status', {})
            status = status if isinstance(status, dict) else {}
            status[name] = (dict(outcome="error", last_attempt_at=now(), error_type=type(exc).__name__)
                            if exc is not None else dict(outcome="ok", last_attempt_at=now()))
            store.put_setting(db, 'background_job_status', status)
    except Exception:
        pass


def _start_background_job(store, name, job):
    """A slow job owns one worker; other due checks can still start."""
    if not _background_allowed(store):
        return False
    def run():
        if not _background_allowed(store):
            return
        try:
            if job(store) is not False:
                _background_result(store, name)
        except Exception as exc:
            _background_result(store, name, exc)
    with store.background_jobs_lock:
        previous = store.background_jobs.get(name)
        if previous and previous.is_alive():
            return False
        worker = threading.Thread(target=run, name='prepare-'+name, daemon=True)
        store.background_jobs[name] = worker
        worker.start()
    return True


def plan_red_line_alerts(store):
    # The outbox owns consent, transition tracking and deduplication. Never send here.
    return notification_center.plan(store, "red_line_breach")["enabled"]


def prepare_benchmarks(store):
    # One shared public batch; no personal cash flows are sent to a provider.
    if benchmark_data.due(store):
        benchmark_data.start_refresh()


def background(store, stop):
    import fund_updates
    last_day = ""
    while not stop.wait(60):
        if not _background_allowed(store):
            continue
        if today() != last_day:
            last_day = today()
            try:
                store.capture()
                _background_result(store, 'snapshot')
            except Exception as exc:
                _background_result(store, 'snapshot', exc)
        for name, job in (('research', stock_analysis.due), ('quotes', daily_update),
                          ('nav', fund_updates.due), ('fund_screen', fund_discovery.due),
                          ('dividend', dividend_discovery.due), ('fund_holdings', fund_holdings_cache.due),
                          ('benchmark', prepare_benchmarks), ('red_line_breach', plan_red_line_alerts)):
            try:
                _start_background_job(store, name, job)
            except Exception as exc:
                _background_result(store, name, exc)


def main():
    runtime.run(sys.modules[__name__])

if __name__=="__main__":
    main()
