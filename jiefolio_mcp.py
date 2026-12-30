"""Local read-only portfolio tools over newline-framed MCP. No web service required."""

import sys

sys.dont_write_bytecode = True

import argparse
import calendar
import json
import math
import re
import sqlite3
import stat
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

import annual_review as annual
import demo
import exposure
import wealth_steward as steward

MAX_INPUT = 8192
MAX_OUTPUT = 65536
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
ASSETS = (
    "cash",
    "money_market",
    "short_bond",
    "bond",
    "equity",
    "wealth",
    "multi_asset",
    "other",
    "restricted",
    "liability",
)
CURRENCIES = ("CNY", "USD", "HKD")
SETTINGS = (
    "cashflows_verified",
    "employer_grant_accounts",
    "exposure_overrides",
    "position_product_profiles",
    "position_product_types",
    "vesting_schedule",
    "wealth_policy",
    "red_line_policy",
    "allocation_profile",
    "monthly_expenses",
    "exposure_targets",
    "exposure_targets_confirmed",
    *annual.DEFAULTS,
)
MONTH = r"^(?:19[0-9]{2}|[2-9][0-9]{3})-(?:0[1-9]|1[0-2])$"
LABEL = r"holding:H[0-9]{3,6}"
BUCKET = r"(?:equity|cash|fixed_income|gold):(?:CNY|USD|HKD)"
HINTS = dict(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False
)


class Invalid(ValueError):
    """Malformed parameters. Never include submitted data in diagnostics."""


def check(condition):
    if not condition:
        raise Invalid()


def offline(event, args):
    if event.startswith(("socket.", "subprocess.", "os.exec", "os.spawn")) or event in (
        "os.system",
        "sqlite3.load_extension",
    ):
        raise PermissionError("Offline process")


def fields(properties, required=()):
    return dict(
        type="object",
        properties=properties,
        required=list(required),
        additionalProperties=False,
    )


def catalog(unit):
    amount = "amount_cny" if unit == "cny" else "amount"
    amount_schema = dict(type="number", minimum=0.01, maximum=1e10)
    if unit == "unit100":
        amount_schema["multipleOf"] = 0.01
    leg = fields(
        {
            "from": dict(type="string", pattern=f"^(?:new_cash|{BUCKET}|{LABEL})$"),
            "to": dict(type="string", pattern=f"^(?:{BUCKET}|{LABEL})$"),
            amount: amount_schema,
        },
        ("from", "to", amount),
    )
    month = dict(type="string", pattern=MONTH)
    tools = [
        ("overview", "Balance sheet, valuation quality and date.", fields({})),
        (
            "holdings",
            "Anonymous positions. Weight in basis points of current net. Use holding:H001 etc. in simulations.",
            fields(
                dict(
                    asset_class=dict(type="string", enum=list(ASSETS)),
                    limit=dict(type="integer", minimum=1, maximum=50, default=20),
                )
            ),
        ),
        (
            "red_lines",
            "Configured risk thresholds in basis points of allocation assets.",
            fields(dict(only_breaches=dict(type="boolean", default=False))),
        ),
        (
            "maturity_calendar",
            "Maturities and vesting from the valuation date.",
            fields(
                dict(
                    days=dict(type="integer", minimum=1, maximum=30, default=30),
                    kind=dict(type="string", enum=["maturity", "vesting"]),
                )
            ),
        ),
        (
            "review_summary",
            "Inclusive range of up to 12 closed months. Opening and closing exclude restricted savings.",
            fields(
                dict(start_month=month, end_month=month), ("start_month", "end_month")
            ),
        ),
        (
            "simulate_rebalance",
            f"Read-only scenario. Use {amount} in {unit}, e.g. from new_cash to fixed_income:CNY. No trades.",
            fields(
                dict(legs=dict(type="array", minItems=1, maxItems=20, items=leg)),
                ("legs",),
            ),
        ),
    ]
    return {
        name: dict(
            name=name,
            description=desc + f" Output unit: {unit}.",
            inputSchema=schema,
            annotations=HINTS,
        )
        for name, desc, schema in tools
    }


def validate(value, schema):
    typ = schema["type"]
    if typ == "object":
        props = schema["properties"]
        check(
            isinstance(value, dict)
            and set(schema["required"]) <= value.keys() <= props.keys()
        )
        for k, v in value.items():
            validate(v, props[k])
    elif typ == "array":
        check(
            isinstance(value, list)
            and schema["minItems"] <= len(value) <= schema["maxItems"]
        )
        for item in value:
            validate(item, schema["items"])
    elif typ == "string":
        check(
            isinstance(value, str) and ("enum" not in schema or value in schema["enum"])
        )
        if "pattern" in schema:
            check(re.fullmatch(schema["pattern"], value))
    elif typ == "boolean":
        check(type(value) is bool)
    elif typ == "integer":
        check(type(value) is int and schema["minimum"] <= value <= schema["maximum"])
    elif typ == "number":
        check(type(value) in (int, float, Decimal))
        number = Decimal(str(value))
        check(Decimal(str(schema["minimum"])) <= number <= schema["maximum"])
        if "multipleOf" in schema:
            check(number % Decimal(str(schema["multipleOf"])) == 0)
    else:
        raise Invalid()


def month_index(month):
    return int(month[:4]) * 12 + int(month[5:]) - 1


def synthetic():
    """Share the web demo's scenario and calculation inputs, entirely in memory."""
    day = date.fromisoformat(demo.AS_OF)
    settings = demo.policy(day)
    settings["employer_grant_accounts"] = ["grant"]
    positions = []
    fx = {}
    for (
        key,
        name,
        asset,
        currency,
        qty,
        price,
        rate,
        region,
        symbol,
        issuer,
        grant,
    ) in demo.ROWS:
        fx[currency] = dict(rate=rate, as_of=demo.AS_OF)
        positions.append(
            dict(
                id=key,
                account_id=key,
                account="",
                name=name,
                symbol=symbol,
                issuer=issuer,
                asset_class=asset,
                currency=currency,
                quantity=qty,
                price=price,
                region=region,
                strategy="direct"
                if issuer
                else "index"
                if asset == "equity"
                else "other",
                provider="manual",
                include_allocation=asset not in ("restricted", "liability"),
                quote_date=demo.AS_OF,
            )
        )
    return day, settings, positions, fx


def file_stamp(path):
    # Immutable SQLite ignores journals. Refuse pending changes instead of
    # reporting stale balances. Never open or checkpoint another process's WAL.
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size < 100:
        raise ValueError()
    for suffix in ("-wal", "-journal"):
        try:
            sidecar = Path(str(path) + suffix).lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(sidecar.st_mode) or sidecar.st_size:
            raise ValueError()
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def database(path):
    if (
        not path
        or path.startswith(("//", "~"))
        or any(c in path for c in (":", "?", "#", "\\", "\0"))
    ):
        raise ValueError()
    path = Path(path).absolute()
    if ".." in path.parts or path.is_symlink():
        raise ValueError()
    path = path.resolve(strict=True)
    stamp = file_stamp(path)
    db = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=0)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        if db.execute("PRAGMA query_only").fetchone()[0] != 1:
            raise ValueError()
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 16 * 1024 * 1024)
        db.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        required = {
            "settings",
            "positions",
            "fx",
            "ledger",
            "snapshots",
            "monthly_archives",
        }
        tables = {
            r[0]
            for r in db.execute(
                "SELECT name FROM sqlite_schema WHERE type='table' AND rootpage>0"
            )
        }
        if not required <= tables:
            raise ValueError()

        def authorize(op, table, column, schema, origin):
            if op == sqlite3.SQLITE_SELECT or (
                op == sqlite3.SQLITE_READ
                and table in required
                and schema == "main"
                and not origin
            ):
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        db.set_authorizer(authorize)
        return db, path, stamp
    except BaseException:
        db.close()
        raise


def saved(db):
    day = datetime.now(timezone(timedelta(hours=8))).date()
    settings = {
        k: json.loads(v)
        for k, v in db.execute(
            "SELECT key,value FROM settings WHERE key IN ("
            + ",".join("?" for _ in SETTINGS)
            + ")",
            SETTINGS,
        )
    }
    fx = {
        r["currency"]: dict(r)
        for r in db.execute("SELECT currency,rate,as_of,error FROM fx")
    }
    positions = [
        dict(r)
        for r in db.execute("""SELECT id,account_id,name,symbol,issuer,currency,
        asset_class,strategy,region,quantity,price,provider,include_allocation,is_snapshot,
        quote_date,sync_error,investment_style FROM positions WHERE active=1 ORDER BY rowid LIMIT 10001""")
    ]
    if len(positions) > 10000:
        raise ValueError()
    return day, settings, positions, fx


def numeric(x):
    return type(x) in (float, int) and math.isfinite(x)


def age(value, day):
    try:
        return (day - date.fromisoformat(value)).days
    except (TypeError, ValueError):
        return -1


def snapshot(day, settings, positions, fx):
    valued = []
    for p in positions:
        asset, curr = p["asset_class"], p["currency"]
        if asset not in ASSETS or curr not in CURRENCIES:
            raise ValueError()
        q, price = p["quantity"], p["price"]
        obs = fx.get(curr, {})
        rate = obs.get("rate")
        valid = (
            numeric(rate)
            and rate > 0
            and (rate == 1 if curr == "CNY" else age(obs.get("as_of"), day) >= 0)
        )
        priced = (
            numeric(q)
            and q >= 0
            and numeric(price)
            and price >= 0
            and not (q > 0 and asset == "equity" and price == 0)
        )
        value = (
            q * price * rate * (-1 if asset == "liability" else 1)
            if valid and priced
            else None
        )
        p.update(
            account="",
            base_value=value,
            employer_grant=p["account_id"]
            in settings.get("employer_grant_accounts", []),
            stale=bool(
                value is None
                or p.get("sync_error")
                or obs.get("error")
                or p.get("is_snapshot")
                or not 0 <= age(p.get("quote_date"), day) <= 10
                or (curr != "CNY" and age(obs.get("as_of"), day) > 10)
            ),
        )
        if value is not None:
            valued.append(p)
    complete = len(valued) == len(positions)
    allocation = exposure.investment_view(
        exposure.aggregate(valued, settings, day.isoformat())
    )
    return dict(
        as_of=day.isoformat(),
        settings=settings,
        positions=positions,
        fx=fx,
        total=math.fsum(p["base_value"] for p in valued) if complete else None,
        exposure_allocation=allocation,
        valuation_complete=complete,
    )


def demo_history(state):
    close = date.fromisoformat(state["as_of"])
    live = dict(state, categories={}, ledger=[])
    anchors = {}
    mark = close
    for i in range(14):
        point = live if i == 0 else demo.history_point(live, mark, i - 1)
        anchors[mark.strftime("%Y-%m")] = annual._anchor(
            mark.isoformat(), point["total"], point, "demo"
        )
        mark = mark.replace(day=1) - timedelta(days=1)
    entries = [
        dict(
            date=close.replace(day=i + 1).isoformat(),
            position_id=key,
            kind=kind,
            amount=amount,
            base_flow=flow,
            currency="CNY",
            base_amount=amount,
            quantity=500 if kind in ("buy", "sell") else None,
            note=note,
        )
        for i, (kind, amount, flow, key, note) in enumerate(demo.ACTIVITY)
    ]
    return anchors, entries, set()


def history(db, state, start, end):
    if db is None:
        return demo_history(state)
    today = state["as_of"]
    previous = annual._month(month_index(start) - 1)
    anchors, _, _ = annual._read(db, previous, end, today, None)
    entries = [
        dict(r)
        for r in db.execute(
            """SELECT date,kind,position_id,cash_position_id,
        amount,currency,base_flow,base_amount,quantity,note FROM ledger
        WHERE date BETWEEN ? AND ? ORDER BY date,rowid LIMIT 50001""",
            (start + "-01", end + "-31"),
        )
    ]
    if len(entries) > 50000:
        raise ValueError()
    pending = {
        k.split(":", 1)[1][:7]
        for (k,) in db.execute(
            "SELECT key FROM settings WHERE key>=? AND key<?",
            ("pending_month_close:", "pending_month_close;"),
        )
    }
    return anchors, entries, pending


def basis(value, base):
    if value is None or not base or base <= 0:
        return None
    return round(value * 10000 / base)


class Portfolio:
    def __init__(self, unit, db=None):
        self.unit = unit
        self.db = db
        self.state = snapshot(*(synthetic() if db is None else saved(db)))
        self.day = date.fromisoformat(self.state["as_of"])
        self.positions = self.state["positions"]
        self.net_value = self.state["total"]
        self.complete = self.state["valuation_complete"]
        self.base = (
            1
            if unit == "cny"
            else self.net_value / 100
            if self.net_value and self.net_value > 0
            else None
        )
        self.assets = (
            self.state["exposure_allocation"]["total"] if self.complete else None
        )
        self.labels = {f"H{i:03}": p for i, p in enumerate(self.positions, 1)}
        self.settings = self.state["settings"]

    def money(self, value):
        if self.base is None or value is None:
            return None
        if not numeric(value):
            raise ValueError()
        return self._rounded(value / self.base)

    def _rounded(self, value):
        check(numeric(value))
        return round(value, 6 if self.unit == "unit100" else 2)

    def overview(self):
        warnings = []
        if not self.complete:
            warnings.append("incomplete_valuation")
        if not self.base:
            warnings.append("normalization_unavailable")
        if any(p["stale"] for p in self.positions):
            warnings.append("stale_or_missing_marks")
        debt = (
            -sum(
                p["base_value"]
                for p in self.positions
                if p["asset_class"] == "liability"
            )
            if self.complete
            else None
        )
        return dict(
            net=self.money(self.net_value),
            gross=self.money(self.net_value + debt if self.complete else None),
            debt=self.money(debt),
            investable_net=self.money(self.assets - debt if self.complete else None),
            allocation_base=self.money(self.assets),
            valuation_complete=self.complete,
            quality="partial"
            if not self.complete
            else "warning"
            if warnings
            else "complete",
            warnings=warnings,
        )

    def holdings(self, asset_class=None, limit=20):
        rows = [
            (label, p)
            for label, p in self.labels.items()
            if asset_class is None or p["asset_class"] == asset_class
        ]
        return dict(
            total_count=len(rows),
            rows=[
                dict(
                    label=label,
                    asset_class=p["asset_class"],
                    currency=p["currency"],
                    value=self.money(p["base_value"]),
                    weight_bp=basis(p["base_value"], self.net_value),
                    stale=p["stale"],
                )
                for label, p in rows[:limit]
            ],
        )

    def red_lines(self, only_breaches=False):
        risk = steward.red_lines(self.state)
        amounts, policy = risk["amounts"], risk["policy"]
        total = risk["investable_total"]
        rules = []
        for row in risk["rows"]:
            code = row["id"]
            if only_breaches and row["status"] != "red":
                continue
            actual = basis(amounts.get(code), total)
            if code == "cash":
                limit = basis(risk["cash_floor_cny"], total)
            elif code == "fx":
                low, high = policy["fx_min_pct"], policy["fx_max_pct"]
                bound = (
                    low
                    if high is None
                    or (low is not None and actual is not None and actual < low * 100)
                    else high
                )
                limit = round(bound * 100)
            elif code.endswith("_drift"):
                groups = {
                    "equity_drift": steward.EQUITY_KEYS,
                    "bond_drift": steward.BOND_KEYS,
                    "gold_drift": ("gold",),
                }[code]
                targets = self.settings.get("exposure_targets")
                if (
                    total
                    and targets
                    and self.settings.get("exposure_targets_confirmed")
                ):
                    values = self.state["exposure_allocation"]["values"]
                    actual = round(
                        sum(
                            values[k] * 10000 / total - targets.get(k, 0) * 100
                            for k in groups
                        )
                    )
                limit = round(policy[code + "_pp"] * 100)
            else:
                limit = round(
                    policy["employer_cap_pct" if code == "employer" else code + "_pct"]
                    * 100
                )
            rules.append(
                dict(code=code, actual_bp=actual, limit_bp=limit, state=row["status"])
            )
        return dict(rules=rules)

    def maturity_calendar(self, days=30, kind=None):
        end = (self.day + timedelta(days=days)).isoformat()
        events = [
            dict(kind=e["kind"], date=e["date"], amount=self.money(e["amount"]))
            for e in steward.upcoming_events(self.state)
            if e["date"] <= end and kind in (None, e["kind"])
        ]
        return dict(events=events[:100], total_count=len(events))

    def review_summary(self, start_month, end_month):
        first, last = map(month_index, (start_month, end_month))
        check(0 <= last - first < 12)
        anchors, entries, pending = history(self.db, self.state, start_month, end_month)
        rates = {k: self.settings.get(k) for k in annual.DEFAULTS}
        totals = dict.fromkeys(
            ("price", "fx", "dividends", "interest", "fees", "residual"), 0.0
        )
        verified = (
            bool(self.settings.get("cashflows_verified")) and self.base is not None
        )
        estimated = False
        flow = 0.0
        for i in range(first, last + 1):
            m, prev = annual._month(i), annual._month(i - 1)
            start, close = anchors.get(prev), anchors.get(m)
            if (
                not start
                or not close
                or start["investable"] is None
                or close["investable"] is None
            ):
                return dict(
                    opening=None,
                    closing=None,
                    external_flow=None,
                    attribution=dict.fromkeys(totals),
                    estimated=True,
                    verified=False,
                )
            if i == first:
                opening = start["investable"]
            closing = close["investable"]
            month_entries = [e for e in entries if e["date"][:7] == m]
            detail = annual._attribution(start, close, month_entries, rates)
            part = detail["return_attribution"]
            if part["status"] != "available":
                return dict(
                    opening=None,
                    closing=None,
                    external_flow=None,
                    attribution=dict.fromkeys(totals),
                    estimated=True,
                    verified=False,
                )
            external = math.fsum(
                e["base_flow"]
                for e in month_entries
                if e["kind"] in ("income", "expense")
            )
            flow += external
            values = dict(
                price=part["price_return_cny"],
                fx=part["fx_return_cny"],
                dividends=part["cash_dividends_cny"],
                interest=part["realized_interest_cny"],
                fees=part["cost_return_cny"],
            )
            values["residual"] = (
                closing - start["investable"] - external - math.fsum(values.values())
            )
            for key, value in values.items():
                totals[key] += value
            estimated |= bool(detail["estimated"] or part["estimated"])
            aligned = all(
                p["date"].endswith(
                    f"-{calendar.monthrange(int(p['date'][:4]), int(p['date'][5:7]))[1]:02}"
                )
                for p in (start, close)
            )
            if (
                not aligned
                or pending.intersection((m, prev))
                or abs(values["residual"]) > 0.005
                or any(
                    e["date"] > close["date"]
                    or (e["kind"] == "adjustment" and e["base_flow"])
                    for e in month_entries
                )
            ):
                verified = False
        return dict(
            opening=self.money(opening),
            closing=self.money(closing),
            external_flow=self.money(flow),
            attribution={k: self.money(v) for k, v in totals.items()},
            estimated=estimated,
            verified=verified and not estimated,
        )

    def _simulation_state(self):
        if self.unit == "cny":
            return self.state

        # The simulator's amount bounds, sale tolerances and cash floor must
        # all use the displayed unit. Never scale a proposed leg back to CNY.
        def units(value):
            return round(value / self.base, 12)

        positions = [dict(p, base_value=units(p["base_value"])) for p in self.positions]
        settings = self.settings.copy()
        profile = settings.get("allocation_profile", {}).copy()
        if profile.get("monthly_expenses_cny") is not None:
            profile["monthly_expenses_cny"] = units(profile["monthly_expenses_cny"])
        settings["allocation_profile"] = profile
        if settings.get("monthly_expenses") is not None:
            settings["monthly_expenses"] = units(settings["monthly_expenses"])
        return dict(positions=positions, settings=settings, as_of=self.state["as_of"])

    def simulate_rebalance(self, legs):
        check(self.complete and self.base)

        def selector(s):
            if not s.startswith("holding:"):
                return s
            p = self.labels.get(s[8:])
            check(p is not None)
            return "holding:" + p["id"]

        converted = [
            {
                "from": selector(leg["from"]),
                "to": selector(leg["to"]),
                "amount_cny": float(
                    leg["amount" if self.unit == "unit100" else "amount_cny"]
                ),
            }
            for leg in legs
        ]
        result = steward.simulate(self._simulation_state(), {"legs": converted})

        def side(x):
            return dict(
                allocation_bp={
                    k: basis(v["weight_pct"], 100) for k, v in x["allocation"].items()
                },
                investable_net=self._rounded(x["investable_net_worth_cny"]),
                income_uncovered=self._rounded(x["income_uncovered_cny"]),
                stress_tests={
                    k: dict(
                        drawdown=self._rounded(v["drawdown_cny"]),
                        drawdown_bp=basis(v["drawdown_pct"], 100),
                        post_shock_investable=self._rounded(
                            v["post_shock_investable_cny"]
                        ),
                    )
                    for k, v in x["stress_tests"].items()
                },
            )

        return dict(
            before=side(result["before"]),
            after=side(result["after"]),
            transitions=[
                dict(code=r["id"], before=r["before"], after=r["after"])
                for r in result["transitions"]
            ],
            annual_income_delta=self._rounded(result["annual_income_delta_cny"]),
        )


def encode(data):
    return json.dumps(data, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


def unique(items):
    result = dict(items)
    if len(items) != len(result):
        raise ValueError()
    return result


def parse(line):
    def reject(_):
        raise ValueError()

    def finite(s):
        # Keep the wire precision until the amount step has been checked.
        if not math.isfinite(float(s)):
            raise ValueError()
        try:
            return Decimal(s)
        except InvalidOperation:
            raise ValueError() from None

    value = json.loads(
        line.decode("utf-8"),
        object_pairs_hook=unique,
        parse_float=finite,
        parse_constant=reject,
    )

    def bounded(x, depth):
        check(depth <= 16)
        if isinstance(x, str):
            check(len(x.encode("utf-8")) <= 512)
        elif isinstance(x, dict):
            for k, v in x.items():
                bounded(k, depth + 1)
                bounded(v, depth + 1)
        elif isinstance(x, list):
            for item in x:
                bounded(item, depth + 1)

    bounded(value, 0)
    return value


def error(code, message, ident=None):
    return dict(jsonrpc="2.0", id=ident, error=dict(code=code, message=message))


class Session:
    def __init__(self, book, path=None, stamp=None):
        self.book, self.path, self.stamp = book, path, stamp
        self.tools = catalog(book.unit)
        self.phase = "new"
        self.version = None

    def dispatch(self, request):
        if (
            not isinstance(request, dict)
            or request.get("jsonrpc") != "2.0"
            or not isinstance(request.get("method"), str)
            or set(request) - {"id", "method", "params", "jsonrpc"}
        ):
            return error(-32600, "Invalid request")
        method = request["method"]
        params = request.get("params", {})
        if "id" not in request:
            if (
                method == "notifications/initialized"
                and self.phase == "negotiated"
                and isinstance(params, dict)
            ):
                self.phase = "ready"
            return None
        ident = request["id"]
        if not (
            type(ident) is int
            and abs(ident) <= 2**53 - 1
            or isinstance(ident, str)
            and len(ident) <= 128
        ):
            return error(-32600, "Invalid request")
        try:
            check(isinstance(params, dict))
            params = dict(params)
            check(isinstance(params.pop("_meta", {}), dict))
            if method == "initialize":
                check(
                    self.phase == "new"
                    and params.keys()
                    <= {"protocolVersion", "capabilities", "clientInfo"}
                )
                requested = params.get("protocolVersion")
                check(
                    isinstance(requested, str)
                    and re.fullmatch(r"\d{4}-\d\d-\d\d", requested)
                )
                check(
                    isinstance(params.get("capabilities", {}), dict)
                    and isinstance(params.get("clientInfo", {}), dict)
                )
                self.version = requested if requested in PROTOCOLS else PROTOCOLS[0]
                result = dict(
                    protocolVersion=self.version,
                    serverInfo=dict(name="jiefolio", version="1.0.0"),
                    capabilities=dict(tools=dict(listChanged=False)),
                )
                self.phase = "negotiated"
            elif method == "ping":
                check(not params)
                result = {}
            elif self.phase != "ready":
                return error(-32002, "Initialize the session first", ident)
            elif method == "tools/list":
                check(not params)
                result = dict(tools=list(self.tools.values()))
            elif method == "tools/call":
                check(params.keys() <= {"name", "arguments"})
                name = params.get("name")
                check(isinstance(name, str) and name in self.tools)
                args = params.get("arguments", {})
                validate(args, self.tools[name]["inputSchema"])
                if self.path and file_stamp(self.path) != self.stamp:
                    raise RuntimeError()
                payload = getattr(self.book, name)(**args)
                if self.path and file_stamp(self.path) != self.stamp:
                    raise RuntimeError()
                payload.update(unit=self.book.unit, as_of=self.book.state["as_of"])
                result = dict(
                    content=[dict(type="text", text=encode(payload))], isError=False
                )
                if self.version >= "2025-06-18":
                    result["structuredContent"] = payload
            else:
                return error(-32601, "Method not found", ident)
            return dict(jsonrpc="2.0", id=ident, result=result)
        except (Invalid, ValueError, OverflowError):
            return error(-32602, "Invalid parameters or unavailable valuation", ident)
        except Exception:
            return error(
                -32603,
                "Ledger unavailable or changed, restart with a closed snapshot",
                ident,
            )


def serve(session, source, sink):
    while line := source.readline(MAX_INPUT + 1):
        if len(line) > MAX_INPUT:
            # Drain a single oversized frame in bounded chunks before resuming.
            while line and not line.endswith(b"\n"):
                line = source.readline(MAX_INPUT + 1)
            response = error(-32600, "Message exceeds 8192 bytes")
        else:
            try:
                request = parse(line)
            except (ValueError, RecursionError, OverflowError):
                response = error(-32700, "Invalid JSON")
            else:
                response = session.dispatch(request)
        if response is None:
            continue
        data = encode(response).encode("ascii") + b"\n"
        if len(data) > MAX_OUTPUT:
            data = (
                encode(error(-32603, "Response too large", response["id"])).encode(
                    "ascii"
                )
                + b"\n"
            )
        sink.write(data)
        sink.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--demo", action="store_true")
    mode.add_argument("--db", metavar="LEDGER")
    parser.add_argument("--unit", choices=("unit100", "cny"), default="unit100")
    args = parser.parse_args()
    sys.addaudithook(offline)
    try:
        if args.demo:
            serve(Session(Portfolio(args.unit)), sys.stdin.buffer, sys.stdout.buffer)
        else:
            db, path, stamp = database(args.db)
            with closing(db):
                book = Portfolio(args.unit, db)
                if file_stamp(path) != stamp:
                    raise ValueError()
                serve(Session(book, path, stamp), sys.stdin.buffer, sys.stdout.buffer)
    except BrokenPipeError:
        return 0
    except Exception:
        print(
            "Unable to start or read the ledger. Use a closed, checkpointed JieFolio file.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
