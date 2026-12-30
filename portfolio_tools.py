"""Product research, dividend cash ledger, and immutable monthly review extensions."""
from __future__ import annotations
from contextlib import nullcontext

import calendar
import hashlib
import json
import math
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote, urlparse
import market_calendar
import product_identity
from connectors import (
    BROKER_REUSE_PREFIX, UNIFIED_MARKET_PREFIX, canonical, uses_yahoo_for_currency,
    market_currency, stock_symbol_key, stock_valuation_key, SourceDown, StaleData,
    BadPayload, IdentityMismatch, error_class, quote_source_key,
)

TZ = timezone(timedelta(hours=8))
STYLES = {"other": "未标注", "dividend": "红利 / 股息", "growth": "成长", "value": "价值", "core": "宽基核心"}


def valuation_gap(positions):
    missing_price = any(p.get("missing_price") for p in positions)
    missing_fx = sorted({p["currency"] for p in positions if p.get("missing_fx")})
    reasons = []
    if missing_price:
        reasons.append("缺少有效报价，实有数量已记录，待估值")
    if missing_fx:
        reasons.append("缺少有效的 " + "、".join(missing_fx) + " 估值汇率，请先更新参考汇率")
    return "。".join(reasons)


def today():
    return datetime.now(TZ).date().isoformat()


def now():
    return datetime.now(TZ).isoformat(timespec="seconds")


def finite_number(value, minimum=None):
    if value is None or isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return value if math.isfinite(value) and (minimum is None or value >= minimum) else None


def market_quote_evidence(profile, symbol, currency, origin, *, provider="yahoo"):
    """Validate the native, unadjusted price used to compare personal targets."""
    result = dict(price=None, date=None, currency=currency, source=None, origin=origin,
                  available=False, issues=[])
    if not isinstance(profile, dict) or not profile:
        return result
    result.update(price=finite_number(profile.get("price"), 0), currency=profile.get("currency"),
                  date=profile.get("quote_date") or profile.get("date"),
                  source=profile.get("quote_source") or profile.get("source"))
    identity_valid = True
    if result["price"] is None or result["price"] <= 0:
        result["price"] = None
        result["issues"].append("报价不是有效正数")
    if result["currency"] != currency:
        identity_valid = False
        result["issues"].append("报价币种未核验或与该自选不同")
    try:
        quoted_symbol = profile.get("symbol") or symbol
        if provider == "fund_nav":
            matches = currency == "CNY" and re.fullmatch(r"\d{6}", str(symbol)) and quoted_symbol == symbol
        else:
            listing = canonical(symbol, currency)
            matches = bool(symbol and market_currency(listing) == currency and canonical(quoted_symbol, currency) == listing)
        if not matches:
            identity_valid = False
            result["issues"].append("报价代码与该自选不同")
    except ValueError:
        identity_valid = False
        result["issues"].append("报价代码无效")
    try:
        quoted = date.fromisoformat(str(result["date"])[:10])
        age = (date.fromisoformat(today())-quoted).days
        result["date"] = quoted.isoformat()
        recent = (0 <= age <= 4 if provider == "fund_nav"
                  else market_calendar.recent(currency, quoted, date.fromisoformat(today())))
        if not recent:
            result["issues"].append("报价日期在未来或超过有效交易日范围")
    except (ValueError, TypeError):
        result["date"] = None
        result["issues"].append("报价日期缺失或无效")
    if not isinstance(result["source"], str) or not result["source"].strip():
        result["source"] = None
        result["issues"].append("报价来源缺失")
    if profile.get("error"):
        result["issues"].append("该报价本次更新有错误")
    basis = str(profile.get("price_basis") or "").lower()
    if (("adjusted" in basis and "unadjusted" not in basis)
            or re.search(r"(?<!未)(?<!非)(?<!不)复权|(?<![a-z])(?:qfq|hfq)(?![a-z])", basis)):
        identity_valid = False
        result["issues"].append("复权价格不能用于目标价比较")
    if not identity_valid:
        result["price"] = None
    result["available"] = not result["issues"]
    return result


def _same_market_source(left, right):
    if not isinstance(left, str) or not isinstance(right, str) or not left.strip() or not right.strip():
        return False
    if left.strip().casefold() == right.strip().casefold():
        return True
    patterns = ("yahoo", r"futu|富途", r"schwab|嘉信", r"ifind|同花顺", "tushare")
    first, second = ({pattern for pattern in patterns if re.search(pattern, value, re.I)} for value in (left, right))
    return len(first) == 1 and first == second


def cash_dividend_evidence(profile, quote):
    """Return complete, recent per-share cash evidence for the validated quote."""
    if not quote or not quote["available"] or quote["origin"] != "watch_profile":
        return None
    annual = finite_number(profile.get("ttm_dividend"), 0)
    source = profile.get("ttm_source") or profile.get("dividend_source") or profile.get("source")
    if (annual is None or profile.get("history_complete") is not True
            or profile.get("history_error") or profile.get("split_warning")
            or not _same_market_source(source, quote["source"])):
        return None
    try:
        as_of = date.fromisoformat(str(profile.get("ttm_as_of"))[:10])
        quoted = date.fromisoformat(quote["date"])
    except (ValueError, TypeError):
        return None
    if as_of > quoted or not market_calendar.recent(quote["currency"], as_of, date.fromisoformat(today())):
        return None
    return dict(annual=annual, source=source, as_of=as_of.isoformat())


def num(value, name="数值", minimum=0, maximum=1e15):
    try:
        value = float(value)
    except (ValueError, TypeError):
        raise ValueError(f"{name}必须是数字") from None
    if not math.isfinite(value) or not minimum <= value <= maximum:
        raise ValueError(f"{name}超出有效范围")
    return value


def iso(value):
    try:
        return date.fromisoformat(str(value)).isoformat()
    except ValueError:
        raise ValueError("请输入有效日期 YYYY-MM-DD") from None


def month_id(value):
    if not re.fullmatch(r"\d{4}-\d{2}", str(value)):
        raise ValueError("月份格式为 YYYY-MM")
    iso(value + "-01")
    return value


def ledger_entry(row):
    """Keep legacy signatures and automatic archives stable after migration."""
    return {k:v for k,v in dict(row).items() if v is not None or k not in ("cash_position_id","to_cash_position_id")}


def extend_schema(db):
    columns = {r[1] for r in db.execute("PRAGMA table_info(positions)")}
    if "investment_style" not in columns:
        db.execute("ALTER TABLE positions ADD COLUMN investment_style TEXT NOT NULL DEFAULT 'other'")
    columns = {r[1] for r in db.execute("PRAGMA table_info(ledger)")}
    if "base_amount" not in columns:
        db.execute("ALTER TABLE ledger ADD COLUMN base_amount REAL")
    for column in ("cash_position_id", "to_cash_position_id"):
        if column not in columns:
            db.execute(f"ALTER TABLE ledger ADD COLUMN {column} TEXT")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS watchlist(id TEXT PRIMARY KEY,name TEXT NOT NULL,symbol TEXT NOT NULL,
            currency TEXT NOT NULL,provider TEXT NOT NULL,asset_class TEXT NOT NULL,strategy TEXT NOT NULL,
            region TEXT NOT NULL,issuer TEXT NOT NULL,investment_style TEXT NOT NULL,target_price REAL,
            target_yield REAL,note TEXT NOT NULL,active INTEGER NOT NULL DEFAULT 1,created_at TEXT NOT NULL,
            UNIQUE(symbol,currency,provider));
        CREATE TABLE IF NOT EXISTS market_profiles(provider TEXT NOT NULL,symbol TEXT NOT NULL,currency TEXT NOT NULL,
            data TEXT NOT NULL,updated_at TEXT NOT NULL,error TEXT NOT NULL DEFAULT '',PRIMARY KEY(provider,symbol,currency));
        CREATE TABLE IF NOT EXISTS dividend_events(id TEXT PRIMARY KEY,symbol TEXT NOT NULL,currency TEXT NOT NULL,
            ex_date TEXT,record_date TEXT,pay_date TEXT,amount_per_share REAL NOT NULL,event_kind TEXT NOT NULL,
            source TEXT NOT NULL,source_url TEXT NOT NULL DEFAULT '',note TEXT NOT NULL DEFAULT '',
            cancelled INTEGER NOT NULL DEFAULT 0,created_at TEXT NOT NULL,
            UNIQUE(symbol,currency,ex_date,amount_per_share));
        CREATE TABLE IF NOT EXISTS dividend_receipts(id TEXT PRIMARY KEY,event_id TEXT NOT NULL,
            position_id TEXT NOT NULL,ledger_id TEXT NOT NULL,eligible_quantity REAL NOT NULL,gross REAL NOT NULL,
            tax REAL NOT NULL,fees REAL NOT NULL,net REAL NOT NULL,currency TEXT NOT NULL,fx_rate REAL NOT NULL,
            received_date TEXT NOT NULL,created_at TEXT NOT NULL,UNIQUE(event_id,position_id));
        CREATE TABLE IF NOT EXISTS monthly_archives(id TEXT PRIMARY KEY,month TEXT NOT NULL,version INTEGER NOT NULL,
            snapshot_date TEXT NOT NULL,payload TEXT NOT NULL,source TEXT NOT NULL,created_at TEXT NOT NULL,
            fingerprint TEXT NOT NULL,UNIQUE(month,version));
        CREATE TABLE IF NOT EXISTS portfolio_baseline(singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            date TEXT NOT NULL,total REAL NOT NULL,allocation_total REAL NOT NULL,details TEXT NOT NULL,created_at TEXT NOT NULL);
    """)

    columns = {r[1] for r in db.execute("PRAGMA table_info(watchlist)")}
    if 'target_prices' not in columns:
        db.execute("ALTER TABLE watchlist ADD COLUMN target_prices TEXT NOT NULL DEFAULT '[]'")


def migrate_watch_references(db):
    """Owner-requested conversion; retain prices, remove imported author metadata."""
    setting=db.execute("SELECT value FROM settings WHERE key='watch_reference_data'").fetchone()
    refs=json.loads(setting[0]) if setting else {}
    migrated=0
    for row in db.execute('SELECT id,target_price,target_prices,note FROM watchlist').fetchall():
        ref=refs.get(row['id'],{})
        levels=json.loads(row['target_prices'])
        if not levels and row['target_price'] is not None:
            levels=[dict(price=row['target_price'],confirmed=True)]
        raw=ref.get('price_reference') or ref.get('ambiguous_reference') or {}
        for price in raw.get('levels',[]):
            price=num(price,'目标价',.000000001)
            if not any(x['price']==price for x in levels):levels.append(dict(price=price,confirmed=False))
        note=row['note'].replace('红利候选观察；来源为用户提供的他人推荐截图。截图数据未经独立核验，不代表未来分红或系统买入建议。','')
        note=re.sub(r'\s*他人原图参考档位：[^。]*。','',note).strip()
        db.execute('UPDATE watchlist SET target_prices=?,note=? WHERE id=?',(json.dumps(levels,ensure_ascii=False),note,row['id']))
        if raw.get('levels'):migrated+=1
    clean={key:{k:v for k,v in ref.items() if k in ('sector','candidate_style')} for key,ref in refs.items()}
    db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)',('watch_reference_data',json.dumps(clean,ensure_ascii=False)))
    return migrated


def _parse_market_profile_chart(data, *, source="Yahoo Finance·历史现金派息（非官方接口）", fetched_at=None):
    r = data["chart"]["result"][0]
    meta = r["meta"]
    offset = timezone(timedelta(seconds=meta.get("gmtoffset", 0)))
    as_date = lambda ts: datetime.fromtimestamp(ts, timezone.utc).astimezone(offset).date().isoformat()
    px = num(meta["regularMarketPrice"], "股价", .000000001)
    quote_date = as_date(meta["regularMarketTime"])
    if quote_date > today():
        raise ValueError("行情日期在未来")
    cutoff = date.fromisoformat(quote_date) - timedelta(days=365)
    stamps = r.get("timestamp") or []
    complete = bool(stamps) and date.fromisoformat(as_date(stamps[0])) <= cutoff
    dividends = []
    for event in r.get("events", {}).get("dividends", {}).values():
        dt = as_date(event["date"])
        if dt <= today():
            dividends.append({"ex_date":dt,"amount_per_share":num(event["amount"],"每股派息"),"currency":meta["currency"]})
    splits = [as_date(e["date"]) for e in r.get("events",{}).get("splits",{}).values()]
    split_warning = any(date.fromisoformat(d) > cutoff for d in splits)
    ttm = sum(e["amount_per_share"] for e in dividends if cutoff.isoformat() < e["ex_date"] <= quote_date) if complete and not split_warning else None
    closes = r.get("indicators",{}).get("quote",[{}])[0].get("close",[])
    pairs = [(as_date(ts),float(v)) for ts,v in zip(stamps,closes) if v is not None and math.isfinite(float(v)) and float(v)>0]
    year_prices = [v for dt,v in pairs if dt > cutoff.isoformat()]
    month_cut = (date.fromisoformat(quote_date)-timedelta(days=30)).isoformat()
    prior = [v for dt,v in pairs if dt <= month_cut]
    return {"price":px,"quote_date":quote_date,"currency":meta["currency"],"ttm_dividend":ttm,
        "ttm_as_of":quote_date,"history_complete":complete,"split_warning":split_warning,
        "dividends":sorted(dividends,key=lambda e:e["ex_date"],reverse=True),
        "price_change_30d":None if not prior or split_warning else px/prior[-1]-1,
        "high_52w":max(year_prices) if year_prices else None,
        "drawdown_52w":px/max(year_prices)-1 if year_prices and not split_warning else None,
        "source":source,"fetched_at":fetched_at or now()}


def cached_market_profile(symbol):
    """Read dividend/split history strictly from the offline public cache (no network)."""
    if not re.fullmatch(r"[A-Za-z0-9^=._-]{1,35}", str(symbol or "")):
        return None
    try:
        import dividend_public_cache
        payload, fetched = dividend_public_cache.read_chart(symbol)
        stamp = fetched.astimezone(TZ).isoformat(timespec="seconds")
        return _parse_market_profile_chart(
            payload,
            source="Yahoo Finance·公开缓存历史派息（离线）",
            fetched_at=stamp,
        )
    except Exception:
        return None


class YahooHistoryError(SourceDown):
    error_class = "yahoo_history"


def _is_yahoo_history_error(error, category=None):
    """Read type tags first. Only exact legacy diagnostics can lack a tag."""
    if category:
        return category == YahooHistoryError.error_class
    if isinstance(error, Exception):
        return isinstance(error, YahooHistoryError)
    return error in ("Yahoo 403", "分红历史暂不可用：HTTP Error 403: Forbidden",
                     "分红历史暂不可用：Yahoo直连已停用且暂无离线公共缓存")


def _has_dividend_history(profile):
    if not isinstance(profile, dict):
        return False
    return (
        profile.get("history_complete") is True
        or profile.get("ttm_dividend") is not None
        or bool(profile.get("dividends"))
    )


def market_profile(symbol, fetcher):
    """Historical cash events are ex-dividend dates, NOT payment/record dates."""
    if not re.fullmatch(r"[A-Za-z0-9^=._-]{1,35}", symbol):
        raise ValueError("行情代码格式错误")
    if fetcher is None:
        cached = cached_market_profile(symbol)
        if cached is not None:
            return cached
        raise YahooHistoryError("分红历史暂不可用：Yahoo直连已停用且暂无离线公共缓存")
    errors = []
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        try:
            data = fetcher(f"https://{host}/v8/finance/chart/{quote(symbol,safe='')}?range=2y&interval=1d&events=div%2Csplits")
            return _parse_market_profile_chart(data)
        except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
            errors.append(str(exc))
    raise YahooHistoryError("分红历史暂不可用：" + errors[-1][:160])


class PortfolioTools:
    def __init__(self, store):
        self.store = store

    def sleeve(self, state):
        amount = sum(p["base_value"] for p in state["positions"] if p["include_allocation"] and p["asset_class"]=="equity" and p["investment_style"]=="dividend")
        target = state["settings"].get("dividend_target_percent", 0)
        return {"value":amount,"weight":amount/state["allocation_total"] if state["allocation_total"] else 0,
                "target_percent":target,"target_value":state["allocation_total"]*target/100,
                "gap":max(0,state["allocation_total"]*target/100-amount),
                "confirmed":state["settings"].get("dividend_target_confirmed",False)}

    def save_watch(self, data, ident=None, db=None):
        p = self.store.position_input({**data,"quantity":0,"price":0,"quote_date":today()})
        if p["asset_class"] not in ("equity","short_bond","bond","money_market"):
            raise ValueError("自选请使用股票、基金或ETF，不使用账户汇总余额")
        if not p["symbol"] or p["provider"]=="manual":
            raise ValueError("自选需要具体代码与自动数据源")
        if p["symbol"] != p["quote_symbol"]:
            raise ValueError("自选代码请直接使用行情源格式，例如 0941.HK / SCHD / 110011")
        levels = None
        if 'target_prices' in data:
            raw=data['target_prices']
            if not isinstance(raw,list) or len(raw)>12:raise ValueError('目标价最多12档')
            levels=[]
            for item in raw:
                if not isinstance(item,dict) or not isinstance(item.get('confirmed',False),bool):raise ValueError('目标价确认格式错误')
                price=num(item.get('price'),'目标价',.000000001)
                if any(x['price']==price for x in levels):raise ValueError('目标价不能重复')
                levels.append(dict(price=price,confirmed=item.get('confirmed',False)))
            target_price=max((x['price'] for x in levels if x['confirmed']),default=None)
        else:
            target_price = None if data.get("target_price") in (None,"") else num(data["target_price"],"买入目标价",.000000001)
        target_yield = None if data.get("target_yield") in (None,"") else num(data["target_yield"],"目标股息率",.000001,100)
        style = data.get("investment_style","other")
        if style not in STYLES:
            raise ValueError("策略标签错误")
        values = (p["name"],p["symbol"],p["currency"],p["provider"],p["asset_class"],p["strategy"],p["region"],p["issuer"],style,
                  target_price,target_yield,str(data.get("note", ""))[:1000])
        with (nullcontext(db) if db is not None else self.store.db()) as db:
            if ident:
                if not db.execute("SELECT 1 FROM watchlist WHERE id=?",(ident,)).fetchone():
                    raise ValueError("自选不存在")
                db.execute("UPDATE watchlist SET name=?,symbol=?,currency=?,provider=?,asset_class=?,strategy=?,region=?,issuer=?,investment_style=?,target_price=?,target_yield=?,note=?,active=1 WHERE id=?",(*values,ident))
            else:
                existing = db.execute("SELECT id FROM watchlist WHERE symbol=? AND currency=? AND provider=?",(p["symbol"],p["currency"],p["provider"])).fetchone()
                if existing:
                    raise ValueError("该产品已在自选（或已归档），请编辑现有记录")
                ident = uuid.uuid4().hex
                db.execute("INSERT INTO watchlist(id,name,symbol,currency,provider,asset_class,strategy,region,issuer,investment_style,target_price,target_yield,note,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",(ident,*values,now()))
            if levels is not None:
                db.execute('UPDATE watchlist SET target_prices=? WHERE id=?',(json.dumps(levels),ident))
            elif 'target_price' in data:
                legacy=[] if target_price is None else [dict(price=target_price,confirmed=True)]
                db.execute('UPDATE watchlist SET target_prices=? WHERE id=?',(json.dumps(legacy),ident))
        return ident

    @staticmethod
    def _product_holding(p):
        value, cost = p["native_value"], p["cost_basis"]
        known = not p.get("employer_grant") and value is not None and cost is not None and cost > 0
        return dict(id=p["id"], name=p["name"], account=p["account"], quantity=p["quantity"],
                    cost_basis=cost, unit_cost=p.get("unit_cost"), cost_profit=p.get("cost_profit"),
                    cost_basis_is_estimate=p.get("cost_basis_is_estimate",False),
                    cost_basis_source=p.get("cost_basis_source",""), employer_grant=p.get("employer_grant",False),
                    base_value=p["base_value"], native_value=value, missing_price=p.get("missing_price",False),
                    missing_fx=p.get("missing_fx",False), price_return=value/cost-1 if known else None)

    @staticmethod
    def _enrich(w, profile, positions):
        w = dict(w)
        raw=w.get('target_prices') or []
        levels=json.loads(raw) if isinstance(raw,str) else raw
        w['target_prices']=levels or ([] if w.get('target_price') is None else [dict(price=w['target_price'],confirmed=True)])
        # Product details and valuation use the same listing and price. Do
        # not rewrite the independent profile or its dividend evidence.
        if w.get("provider") == "yahoo":
            key = stock_symbol_key(w["symbol"], w["currency"])
            holding = next((p for p in positions if key and stock_valuation_key(p) == key), None)
            if holding:
                profile = dict(profile, price=holding["price"], quote_date=holding["quote_date"],
                               quote_source=holding["quote_source"], currency=holding["currency"])
        w["profile"] = profile
        w["positions"] = [PortfolioTools._product_holding(p) for p in positions
                          if w["symbol"] and not p.get("amount_only") and not p["is_snapshot"]
                          and (p.get("quote_symbol") or p["symbol"]).upper() == w["symbol"].upper()
                          and p["currency"] == w["currency"]]
        quote = market_quote_evidence(profile, w["symbol"], w["currency"], "watch_profile", provider=w.get("provider"))
        px = quote["price"] if quote["available"] else None
        cash = cash_dividend_evidence(profile, quote)
        target_yield = finite_number(w.get("target_yield"), .000001)
        target_price = finite_number(w.get("target_price"), .000000001)
        invalid_targets = ((w.get("target_price") not in (None, "") and target_price is None)
                           or (w.get("target_yield") not in (None, "") and (target_yield is None or target_yield > 100)))
        w["ttm_yield"] = finite_number(cash["annual"]/px) if cash else None
        w["yield_entry_price"] = finite_number(cash["annual"]/(target_yield/100)) if cash and target_yield else None
        thresholds = [v for v in (target_price, w["yield_entry_price"]) if v is not None]
        yield_missing = target_yield is not None and w["yield_entry_price"] is None
        w["entry_price"] = min(thresholds) if thresholds and not invalid_targets and not yield_missing else None
        unavailable = px is None or invalid_targets or yield_missing
        w["condition"] = "unknown" if unavailable else "unset" if not thresholds else "reached" if px<=w["entry_price"] else "waiting"
        w["distance"] = px/w["entry_price"]-1 if px and w["entry_price"] and w["entry_price"]>0 else None
        return w

    def watches(self, state=None):
        state = state or self.store.overview()
        with self.store.db() as db:
            profiles = {(r["provider"],r["symbol"],r["currency"]):{**json.loads(r["data"]),"error":r["error"],"profile_updated_at":r["updated_at"]} for r in db.execute("SELECT * FROM market_profiles")}
            rows = list(db.execute("SELECT * FROM watchlist ORDER BY created_at DESC"))
        references=state["settings"].get("watch_reference_data",{})
        result=[self._enrich({**dict(r),"reference_data":references.get(r["id"],{})},profiles.get((r["provider"],r["symbol"],r["currency"]),{}),state["positions"]) for r in rows]
        for row in result:row['identity']=product_identity.identity(row)
        return result

    def product(self, source, ident):
        state = self.store.overview()
        if source=="watch":
            row = next((w for w in self.watches(state) if w["id"]==ident),None)
        else:
            p = next((p for p in state["positions"] if p["id"]==ident),None)
            if not p:
                raise ValueError("持仓不存在")
            if p["is_snapshot"]:
                raise ValueError("请先拆分到具体产品，再查看产品档案")
            canonical=p.get("quote_symbol") or p["symbol"]
            row = {**p,"symbol":canonical,"target_price":None,"target_yield":None}
            watch = next((w for w in self.watches(state) if w["symbol"]==canonical and w["currency"]==p["currency"]),None)
            if watch:
                row = {**watch,"position_id":p["id"]}
            else:
                with self.store.db() as db:
                    raw = db.execute("SELECT * FROM market_profiles WHERE provider=? AND symbol=? AND currency=?",(p["provider"],p["quote_symbol"],p["currency"])).fetchone()
                profile = {**json.loads(raw["data"]),"error":raw["error"],"profile_updated_at":raw["updated_at"]} if raw else {"price":p["price"],"quote_date":p["quote_date"]}
                row = self._enrich(row,profile,state["positions"])
                if not canonical:
                    row["positions"]=[self._product_holding(p)]
        if not row:
            raise ValueError("产品不存在")
        row["watch_id"]=row["id"] if source=="watch" or row.get("position_id") else None
        with self.store.db() as db:
            events = [dict(r) for r in db.execute("SELECT * FROM dividend_events WHERE symbol=? ORDER BY COALESCE(pay_date,ex_date,record_date) DESC",(row["symbol"],))]
            receipts = [dict(r) for r in db.execute("SELECT r.*,p.name,p.account_id,a.name AS account FROM dividend_receipts r JOIN positions p ON p.id=r.position_id JOIN accounts a ON a.id=p.account_id JOIN dividend_events e ON e.id=r.event_id WHERE e.symbol=? ORDER BY received_date DESC",(row["symbol"],))]
        row["events"],row["receipts"] = events,receipts
        row["yearly_receipts"]=[{"year":year,"net_cny":sum(r["net"]*r["fx_rate"] for r in receipts if r["received_date"][:4]==year),"tax_and_fees_cny":sum((r["tax"]+r["fees"])*r["fx_rate"] for r in receipts if r["received_date"][:4]==year)} for year in sorted({r["received_date"][:4] for r in receipts},reverse=True)]
        row["received_this_year_cny"] = sum(r["net"]*r["fx_rate"] for r in receipts if r["received_date"][:4]==today()[:4])
        current = sum(p["quantity"] for p in row["positions"])
        row["all_employer_grants"] = bool(row["positions"]) and all(p.get("employer_grant") for p in row["positions"])
        known_costs = [p for p in row["positions"] if not p.get("employer_grant") and p["cost_basis"] is not None]
        cost = sum(p["cost_basis"] for p in known_costs)
        annual = row["profile"].get("ttm_dividend")
        row["ttm_cash_scenario"] = current*annual if annual is not None else None
        row["yield_on_current_cost"] = current*annual/cost if annual is not None and cost>0 and len(known_costs)==len(row["positions"]) else None
        return row

    def save_dividend(self, data):
        symbol = str(data.get("symbol","")).strip()
        if not re.fullmatch(r"[A-Za-z0-9^=._-]{1,35}",symbol):
            raise ValueError("请输入明确的证券行情代码")
        curr = data.get("currency")
        if curr not in ("CNY","HKD","USD"):
            raise ValueError("无效派息币种")
        dates = {k:iso(data[k]) if data.get(k) else None for k in ("ex_date","record_date","pay_date")}
        if not any(dates.values()):
            raise ValueError("请至少提供一个已公告的日期")
        if dates["pay_date"] and dates["ex_date"] and dates["pay_date"]<dates["ex_date"]:
            raise ValueError("派息日不能早于除息日，请核对公告")
        url = str(data.get("source_url","")).strip()
        if url and (urlparse(url).scheme not in ("http","https") or not urlparse(url).netloc):
            raise ValueError("公告来源需要完整的 http/https 地址")
        amount = num(data.get("amount_per_share"),"每股派息",.000000001)
        kind = data.get("event_kind","regular")
        if kind not in ("regular","special","unknown"):
            raise ValueError("无效派息类型")
        ident = str(data.get("id") or uuid.uuid4().hex)
        with self.store.db() as db:
            existing = db.execute("SELECT * FROM dividend_events WHERE id=?",(ident,)).fetchone()
            if existing and (symbol!=existing["symbol"] or curr!=existing["currency"]):
                raise ValueError("已有分红事件的证券代码和派息币种不能直接更换，请新建正确公告")
            if existing and db.execute("SELECT 1 FROM dividend_receipts WHERE event_id=?",(ident,)).fetchone():
                raise ValueError("已记录到账的分红不能直接修改，需先核对纠错")
            if existing:
                db.execute("UPDATE dividend_events SET ex_date=?,record_date=?,pay_date=?,amount_per_share=?,event_kind=?,source=?,source_url=?,note=?,cancelled=? WHERE id=?",(*dates.values(),amount,kind,"用户核对公告",url,str(data.get("note",""))[:1000],int(bool(data.get("cancelled"))),ident))
            else:
                duplicate = db.execute("SELECT id FROM dividend_events WHERE symbol=? AND currency=? AND ex_date IS ? AND amount_per_share=?",(symbol,curr,dates["ex_date"],amount)).fetchone()
                if duplicate:
                    raise ValueError("同日同金额派息已存在，请在详情中补充公告日期")
                db.execute("INSERT INTO dividend_events VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",(ident,symbol,curr,*dates.values(),amount,kind,"用户核对公告",url,str(data.get("note",""))[:1000],0,now()))
        return ident

    def receive_dividend(self, data):
        if not data.get("eligibility_confirmed"):
            raise ValueError("请先确认实际享有分红的股份数量，不能用当前持仓猜测历史资格")
        dt = iso(data.get("received_date"))
        if dt>today():
            raise ValueError("未来分红不能提前计入现金")
        with self.store.db() as db:
            event = db.execute("SELECT * FROM dividend_events WHERE id=? AND cancelled=0",(data.get("event_id"),)).fetchone()
            p = db.execute("SELECT * FROM positions WHERE id=? AND active=1",(data.get("position_id"),)).fetchone()
            if not event or not p or (p["quote_symbol"] or p["symbol"])!=event["symbol"] or p["is_snapshot"]:
                raise ValueError("请选择该产品对应的真实持仓")
            if event["pay_date"] and dt<event["pay_date"]:
                raise ValueError("到账日早于公告派息日，请先核对公告或账单")
            if event["ex_date"] and dt<event["ex_date"]:
                raise ValueError("到账日不能早于除息日")
            first = db.execute("SELECT MIN(date) FROM snapshots").fetchone()[0]
            if first and dt<first:
                raise ValueError("基准日前的历史分红不能再次计入当前现金")
            old = db.execute("SELECT id FROM dividend_receipts WHERE event_id=? AND position_id=?",(event["id"],p["id"])).fetchone()
            if old:
                raise ValueError("这笔持仓的分红已入账，已阻止重复增加现金")
            qty = num(data.get("eligible_quantity"),"享有分红股份",.000000001)
            gross = qty*event["amount_per_share"]
            tax,fees = num(data.get("tax",0),"预扣税"),num(data.get("fees",0),"费用")
            net = round(gross-tax-fees,8)
            if net<=0:
                raise ValueError("税费不能超过或等于税前分红")
            rate = self.store.booking_rate(db,event["currency"],data.get("fx_rate"))
            ledger_id = uuid.uuid4().hex
            self.store.transaction({"kind":"dividend","date":dt,"account_id":p["account_id"],"currency":event["currency"],
                "cash_position_id":data.get("cash_position_id"),
                "amount":net,"fx_rate":rate,"request_id":ledger_id,"note":f"{p['name']} 分红到账；税前{gross:.6f}，税{tax:.6f}，费{fees:.6f}"},db=db)
            db.execute("UPDATE ledger SET position_id=? WHERE id=?",(p["id"],ledger_id))
            ident = uuid.uuid4().hex
            db.execute("INSERT INTO dividend_receipts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",(ident,event["id"],p["id"],ledger_id,qty,gross,tax,fees,net,event["currency"],rate,dt,now()))
        return ident

    def buy_watch(self, ident, data):
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            request_id = data.get("request_id", uuid.uuid4().hex)
            w = db.execute("SELECT * FROM watchlist WHERE id=? AND active=1",(ident,)).fetchone()
            if not w:
                raise ValueError("自选不存在")
            aid = data.get("account_id")
            if not db.execute("SELECT 1 FROM accounts WHERE id=?",(aid,)).fetchone():
                raise ValueError("请选择买入账户")
            qty,price = num(data.get("quantity"),"买入数量",.00000001),num(data.get("price"),"成交价格",.00000001)
            existing = db.execute("SELECT id FROM positions WHERE account_id=? AND (quote_symbol=? OR (quote_symbol='' AND symbol=?)) AND currency=? AND is_snapshot=0 AND active=1",(aid,w["symbol"],w["symbol"],w["currency"])).fetchone()
            pid = existing[0] if existing else self.store.insert_position(db,{"account_id":aid,"name":w["name"],"symbol":w["symbol"],"quote_symbol":w["symbol"],"currency":w["currency"],
                "quantity":0,"price":price,"cost_basis":0,"provider":w["provider"],"asset_class":w["asset_class"],"strategy":w["strategy"],"region":w["region"],"issuer":w["issuer"],
                "investment_style":w["investment_style"],"quote_date":iso(data.get("date")),"quote_source":"用户成交价格（等待最新行情）"})
            self.store.transaction({"kind":"buy","date":data.get("date"),"account_id":aid,"position_id":pid,"currency":w["currency"],"quantity":qty,"price":price,"amount":qty*price,"request_id":request_id,"cash_position_id":data.get("cash_position_id"),"note":str(data.get("note") or "自选转持仓·记录已完成买入")},db=db)
        return pid

    def refresh_market(self, fetcher, quote_fetcher, fund_fetcher, force=False, include_funds=True, *, include=None):
        state = self.store.overview()
        with self.store.db() as db:
            watches = [dict(r) for r in db.execute("SELECT * FROM watchlist WHERE active=1")]
            broker_quotes, _ = self.store.integrations.verified_broker_stock_quotes(db)
            selected = self.store.get_settings(db).get("stock_source", "yahoo")
        instruments = {}
        for p in [*state["positions"],*watches]:
            if not include_funds and p['provider']=='fund_nav':
                continue
            if p["provider"]!="manual" and not p.get("is_snapshot"):
                key=(p["provider"],p.get("quote_symbol") or p["symbol"],p["currency"])
                if include is None or include(p):
                    instruments[key] = p
        return self.refresh_marks(instruments, quote_fetcher, fetcher, fund_fetcher, force, broker_quotes, selected, include_profiles=True)

    def write_mark(self, db, key, raw, data, error):
        """One compare-and-set for product and reminder observations."""
        provider,symbol,curr = key
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT * FROM market_profiles WHERE provider=? AND symbol=? AND currency=?",key).fetchone() != raw:
            return "superseded"
        listing = stock_symbol_key(symbol,curr) if provider=="yahoo" else None
        if listing and raw:
            if error and data.get("price") is not None:
                # Legacy marks used updated_at for the observation clock.
                data.setdefault("quote_recorded_at",raw["updated_at"])
            elif str(data.get("quote_source")).startswith((BROKER_REUSE_PREFIX, UNIFIED_MARKET_PREFIX)):
                if raw["error"] or next(self.store.integrations.market_quotes(db,[listing],datetime.now(TZ)),None):
                    # Watch views already project the effective holding quote.
                    # A reuse is never a new independent observation.
                    return "reused"
        with self.store.watch_close_prices(db,listing) if listing else nullcontext():
            db.execute("INSERT OR REPLACE INTO market_profiles VALUES(?,?,?,?,?,?)",
                       (*key,json.dumps(data,ensure_ascii=False),now(),error))
        return "stored"

    def refresh_marks(self, instruments, quote_fetcher, fetcher=None, fund_fetcher=None,
                      force=False, broker_quotes=None, selected=None, *, include_profiles=None):
        """Use the same dated independent marks with or without product data."""
        do_profiles = (fetcher is not None) if include_profiles is None else bool(include_profiles)
        results=[]
        for (provider,symbol,curr),p in instruments.items():
            with self.store.db() as db:
                raw = db.execute("SELECT * FROM market_profiles WHERE provider=? AND symbol=? AND currency=?",(provider,symbol,curr)).fetchone()
            data = json.loads(raw["data"]) if raw else {}
            error = ""
            info = dict(source_key=quote_source_key(provider, curr))
            try:
                if provider=="yahoo":
                    lookup_symbol = canonical(symbol,curr)
                    skey = stock_symbol_key(lookup_symbol, curr)
                    broker = (broker_quotes or {}).get(skey)
                    current_schwab = (broker and broker["provider"] in ("snaptrade", "schwab", "tos") and broker["is_current"]
                                      and 0 <= broker["age_days"] <= 10 and uses_yahoo_for_currency(selected, curr))
                    retry = current_schwab and (force or (raw and raw["error"]) or data.get("history_error"))
                    if current_schwab and not retry and broker["provider"] != "snaptrade":
                        results.append(dict(info, name=p["name"]+"·产品数据",ok=True,quote_updated=False,error=""))
                        continue
                    recent = data.get("fetched_at") and (datetime.now(TZ)-datetime.fromisoformat(data["fetched_at"])).total_seconds()<21600
                    profile_changed = False
                    if do_profiles and (force or retry or not recent):
                        try:
                            def profile_fallback(s):
                                if fetcher is not None:
                                    return market_profile(s, fetcher)
                                if curr == "CNY":
                                    code6 = canonical(s, "CNY").split(".", 1)[0]
                                    if not code6.startswith(("50", "51", "52", "56", "58", "15", "16", "18")):
                                        try:
                                            import free_market_sources
                                            return free_market_sources.fetch_eastmoney_a_share_dividends(s)
                                        except Exception:
                                            pass
                                # HK/US (and A-share fallback if Eastmoney failed): offline public cache only.
                                # US dividends are intentionally never fetched from cloud.
                                return cached_market_profile(s)
                            fresh = self.store.integrations.profile(lookup_symbol, profile_fallback)
                            if fresh is None:
                                # Yahoo direct disabled and no offline cache available:
                                # keep existing data intact and clear stale Yahoo 403 noise.
                                if _is_yahoo_history_error(data.get("history_error"), data.get("history_error_class")):
                                    data["history_error"] = ""
                                    data.pop("history_error_class", None)
                                    profile_changed = True
                            else:
                                if fresh["currency"]!=curr:
                                    raise ValueError("历史派息币种与产品不一致")
                                # Only the quote adapter may replace the dated mark.
                                quote_fields = ("price","quote_date","quote_source","quote_recorded_at")
                                fresh = {k:v for k,v in fresh.items() if k not in quote_fields}
                                preserved = {k:data[k] for k in quote_fields if k in data}
                                # Never wipe prior valid dividend history with an incomplete fallback skeleton.
                                if not _has_dividend_history(fresh) and _has_dividend_history(data):
                                    for dk in ("ttm_dividend","ttm_as_of","history_complete","split_warning","dividends","dividend_calendar","calendar_error"):
                                        if dk in data:
                                            preserved[dk] = data[dk]
                                # Preserve prior valid PE/PB if fresh omitted them.
                                for vk in ("pe_ttm", "pb"):
                                    if fresh.get(vk) is None and data.get(vk) is not None:
                                        preserved[vk] = data[vk]
                                data = {**fresh, **preserved}
                                data["history_error"] = str(fresh.get("history_error") or "")
                                profile_changed = True
                        except Exception as exc:
                            data["history_error"]=str(exc)[:250]
                            data["history_error_class"] = error_class(exc)
                    elif fetcher is None and _is_yahoo_history_error(data.get("history_error"), data.get("history_error_class")):
                        data["history_error"] = ""
                        data.pop("history_error_class", None)
                        profile_changed = True
                    try:
                        price,dt,returned_currency,source = quote_fetcher(lookup_symbol)
                    except Exception as qexc:
                        # A verified broker observation can cover a transient public
                        # outage. Never suppress identity, payload or retry failures.
                        if (not retry and fetcher is None and broker and not broker.get("has_error") and broker.get("is_current")
                                and 0 <= broker["age_days"] <= 10 and uses_yahoo_for_currency(selected, curr)
                                and not force and not (raw and raw["error"])
                                and error_class(qexc) == SourceDown.error_class):
                            if profile_changed:
                                with self.store.db() as db:
                                    self.write_mark(db, (provider, symbol, curr), raw, data, "")
                            results.append(dict(info, name=p["name"]+"·产品数据",ok=True,quote_updated=False,
                                                outcome="broker_fallback", warning=str(qexc)[:200],
                                                error_class=error_class(qexc), error=data.get("history_error","")))
                            continue
                        raise
                    quoted = date.fromisoformat(dt)
                    at = datetime.now(TZ)
                    if not skey:
                        raise IdentityMismatch("行情证券代码异常，保留原值")
                    if type(price) not in (float,int) or not 0 < price <= 1e15 or not source:
                        raise BadPayload("行情价格或来源异常，保留原值")
                    if (quoted.isoformat() != dt or not market_calendar.is_trading_day(curr, quoted)
                            or not market_calendar.recent(curr, quoted, at)):
                        raise StaleData("行情市场日期异常，保留原值")
                else:
                    price,dt,returned_currency,source = fund_fetcher(symbol)
                    if type(price) not in (float, int) or not 0 < price <= 1e15:
                        raise BadPayload("净值无效，保留原值")
                if returned_currency!=curr:
                    raise IdentityMismatch("行情币种与产品币种不一致，未覆盖")
                if dt>today() or (data.get("quote_date") and dt<data["quote_date"]):
                    raise StaleData("行情日期异常或较旧，保留原值")
                data.update(price=price,quote_date=dt,currency=curr,quote_source=source)
                if provider=="yahoo":
                    data["quote_recorded_at"] = now()
            except Exception as exc:
                error=str(exc)[:250] or "行情未取得"
                info["error_class"] = error_class(exc)
            with self.store.db() as db:
                status = self.write_mark(db,(provider,symbol,curr),raw,data,error)
                if status != "stored":
                    if status == "reused":
                        error = raw["error"] or data.get("history_error", "")
                    results.append(dict(info, name=p["name"]+"·产品数据",ok=not error if status=="reused" else None,
                                        outcome=status,quote_updated=False,error=error if status=="reused" else ""))
                    continue
                if not error and provider=="yahoo":
                    for e in data.get("dividends",[]):
                        event_id=hashlib.sha256(f"{symbol}|{curr}|{e['ex_date']}|{e['amount_per_share']}".encode()).hexdigest()[:32]
                        db.execute("INSERT OR IGNORE INTO dividend_events VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",(event_id,symbol,curr,e["ex_date"],None,None,e["amount_per_share"],"unknown","Yahoo历史除息记录","","仅历史除息日，派息日与未来金额待公告确认",0,now()))
            reused = str(data.get("quote_source")).startswith((BROKER_REUSE_PREFIX, UNIFIED_MARKET_PREFIX))
            if not error:
                info["date"] = dt
                if data.get("history_error"):
                    info["error_class"] = data.get("history_error_class", "history_error")
            results.append({**info, "name":p["name"]+"·产品数据","ok":not error,"quote_updated":not error and not reused,
                            "error":error or data.get("history_error","")})
        return results

    def monthly_report(self, month, archive_id=None, end_snapshot=None, *, live_state=None):
        from wealth_reports import cashflow_result, pending_closes, require_complete_close, return_attribution

        month=month_id(month)
        current_day=today()
        if month>current_day[:7]:
            raise ValueError("不能分析尚未发生的月份")
        with self.store.db() as db:
            if archive_id:
                a=db.execute("SELECT * FROM monthly_archives WHERE id=? AND month=?",(archive_id,month)).fetchone()
                if not a:raise ValueError("月度快照不存在")
                return {**json.loads(a["payload"]),"archive_id":a["id"],"version":a["version"],"archived_at":a["created_at"]}
            gaps = pending_closes(db,current_day)
            snaps=[dict(r) for r in db.execute("SELECT * FROM snapshots WHERE date<=? ORDER BY date",(month+"-31",))]
            entries=[ledger_entry(r) for r in db.execute("SELECT * FROM ledger ORDER BY date,created_at")]
            initial=db.execute("SELECT date,total,allocation_total,details,created_at FROM portfolio_baseline WHERE singleton=1").fetchone()
            initial=dict(initial) if initial else None
            live=live_state
            if live is None and end_snapshot is None and month==current_day[:7]:
                live=self.store.overview()
        in_month=[s for s in snaps if s["date"][:7]==month]
        if end_snapshot is None:
            if live is not None:
                if live["total"] is None:
                    raise ValueError(valuation_gap(live["positions"]) or "估值资料不完整，暂不能生成本月估值")
                details = dict(positions=live["positions"], categories=live["categories"], fx=live["fx"],
                               cashflows_verified=live["settings"]["cashflows_verified"],
                               ledger_ids=[entry["id"] for entry in entries])
                end_snapshot = dict(date=current_day, total=live["total"], allocation_total=live["allocation_total"],
                                    details=json.dumps(details), created_at=live["as_of"])
                if live_state is not None:
                    # Project the exact daily upsert that a successful freeze
                    # will make. Replaying that freeze must not change its series.
                    in_month = [s for s in in_month if s["date"] != current_day] + [end_snapshot]
            elif in_month:
                end_snapshot=in_month[-1]
            else:
                raise ValueError("该月没有历史估值，不能用今天的价格回填")
        previous=[s for s in snaps if s["date"]<month+"-01"]
        first_day=date.fromisoformat(month+"-01")
        previous_day=(first_day-timedelta(days=1)).isoformat()
        candidates=[initial] if initial and month+"-01"<=initial["date"]<=end_snapshot["date"] else []
        candidates.append(in_month[0] if in_month else end_snapshot)
        opening=previous[-1] if previous and previous[-1]["date"]==previous_day else None
        baseline=opening if opening and previous_day not in gaps else min(candidates,key=lambda snapshot:snapshot["date"])
        end_date=end_snapshot["date"]
        start_details=json.loads(baseline["details"])
        delta=end_snapshot["total"]-baseline["total"]
        end_details=json.loads(end_snapshot["details"])
        performance=cashflow_result(entries,baseline["date"],end_date,baseline["total"],end_snapshot["total"],
                                    start_details,end_details)
        flows=performance["flows"]
        report={"return_attribution":return_attribution(start_details,end_details,performance),
            "month":month,"baseline_date":baseline["date"],"snapshot_date":end_date,"baseline_total":baseline["total"],"end_total":end_snapshot["total"],
            "delta":delta,"income":sum(l["base_flow"] for l in flows if l["kind"]=="income"),"expense":-sum(l["base_flow"] for l in flows if l["kind"]=="expense"),
            "external_net":performance["external_net"],"adjustments":performance["adjustments"],"estimated_profit":performance["residual"],
            "received_dividends_cny":sum(l.get("base_amount") or 0 for l in flows if l["kind"]=="dividend"),
            "dividend_fx_missing":sum(l["kind"]=="dividend" and l.get("base_amount") is None for l in flows),
            "period_return":performance["period_return"],"rate_reasons":performance["rate_reasons"],
            "verified":performance["verified"],"snapshot_days":len(in_month),"incomplete":baseline["date"]!=previous_day,
            "end_details":end_details,"cashflows":flows,
            "category_changes":[{"category":k,"start":start_details.get("categories",{}).get(k,0),"end":v,"change":v-start_details.get("categories",{}).get(k,0)} for k,v in end_details.get("categories",{}).items() if v or start_details.get("categories",{}).get(k,0)],
            "series":[{"date":s["date"],"total":s["total"]} for s in in_month],"generated_at":now(),"version":None}
        if performance.get("blocking_items"):
            report["blocking_items"] = performance["blocking_items"]
        # Keep the last actual observation visible, never certify it as the
        # closing value after a later committed change went uncaptured.
        last_day = month + "-" + str(calendar.monthrange(first_day.year,first_day.month)[1])
        if last_day in gaps or end_date in gaps:
            report["month_end_missing"] = True
        if report.get("month_end_missing") or previous_day in gaps:
            require_complete_close(report)
        return report

    def archive(self, month=None, automatic=False, confirmation=None, *, db=None, report=None):
        month=month_id(month or today()[:7])
        report=self.monthly_report(month) if report is None else dict(report)
        if report.get("valuation_complete") is False or any(
                p.get("estimated") or p.get("missing_price") or p.get("missing_fx")
                for p in report.get("end_details", {}).get("positions", ())):
            raise ValueError("估值资料不完整，暂不能归档")
        if report["month"] != month:
            raise ValueError("快照月份不一致，请重新核对")
        if confirmation:report["confirmation"]=confirmation
        end_day=calendar.monthrange(int(month[:4]),int(month[5:]))[1]
        report["month_end_missing"]=report.get("month_end_missing",False) or report["snapshot_date"]!=f"{month}-{end_day:02d}"
        # Hash only frozen financial data, not the wall-clock generation timestamp.
        stable={k:v for k,v in report.items() if k not in ("generated_at","version")}
        fingerprint=hashlib.sha256(json.dumps(stable,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        with (nullcontext(db) if db is not None else self.store.db()) as db:
            old=db.execute("SELECT * FROM monthly_archives WHERE month=? ORDER BY version DESC LIMIT 1",(month,)).fetchone()
            if old and old["fingerprint"]==fingerprint:
                return old["id"]
            if old and automatic:
                # Adding diagnostics must not by itself create a new version
                # for a completed month with unchanged financial evidence.
                diagnostics = ({"rate_reasons"}, {"blocking_items"}, {"rate_reasons","blocking_items"})
                legacy = {"return_attribution"}
                for omitted in (*diagnostics, legacy, *(legacy | keys for keys in diagnostics)):
                    legacy_data={key:value for key,value in stable.items() if key not in omitted}
                    legacy_fingerprint=hashlib.sha256(json.dumps(legacy_data,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
                    if old["fingerprint"]==legacy_fingerprint:
                        return old["id"]
            version=old["version"]+1 if old else 1
            ident=uuid.uuid4().hex
            report["version"]=version
            db.execute("INSERT INTO monthly_archives VALUES(?,?,?,?,?,?,?,?)",(ident,month,version,report["snapshot_date"],json.dumps(report,ensure_ascii=False),"用户核对完成 · 正式节点" if confirmation else "自动估值归档（未核对）" if automatic else "手动保存（截至当日）",now(),fingerprint))
        return ident

    def archive_completed(self):
        with self.store.db() as db:
            months=[r[0] for r in db.execute("SELECT DISTINCT SUBSTR(date,1,7) FROM snapshots WHERE date<?",(today()[:7]+"-01",))]
        for month in months:
            with self.store.db() as db:
                formal=db.execute("SELECT 1 FROM monthly_archives WHERE month=? AND source=?",(month,"用户核对完成 · 正式节点")).fetchone()
            if not formal:self.archive(month,automatic=True)

    def archive_list(self):
        with self.store.db() as db:
            return [dict(r) for r in db.execute("SELECT id,month,version,snapshot_date,source,created_at FROM monthly_archives ORDER BY month DESC,version DESC")]

    def plan_context(self, state, rows, total):
        sleeve=self.sleeve(state)
        equity_budget=next((r["amount"] for r in rows if r["category"]=="equity"),0)
        dividend_budget=min(equity_budget,max(0,total*sleeve["target_percent"]/100-sleeve["value"]))
        watches=self.watches(state)
        candidates=[w for w in watches if w["active"] and (not dividend_budget or w["investment_style"]=="dividend")]
        candidates.sort(key=lambda w:(w["condition"]!="reached",w["distance"] if w["distance"] is not None else 1e9))
        return {"dividend_budget":dividend_budget,"dividend_target_confirmed":sleeve["confirmed"],
            "candidates":[{"id":w["id"],"name":w["name"],"symbol":w["symbol"],"currency":w["currency"],"price":w["profile"].get("price"),"quote_date":w["profile"].get("quote_date"),"ttm_yield":w["ttm_yield"],"condition":w["condition"],"target_price":w["entry_price"],"price_change_30d":w["profile"].get("price_change_30d")} for w in candidates[:5]],
            "note":"候选仅来自你的自选，按自设价格/TTM股息率条件与最新可得行情排序，不是估值预测或自动买入建议。未满足条件时可保留现金。"}
