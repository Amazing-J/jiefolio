"""Inspect immutable Git objects as data. Never print a rejected literal or filename."""

import argparse
import hashlib
import ast
import html
import ipaddress
from pathlib import Path
import re
import subprocess
import sys
import unicodedata
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
APPROVED = frozenset(
    """
.dockerignore
.github/workflows/ci.yml
.gitignore
CONTRIBUTING.md
Dockerfile
LICENSE
README.md
SECURITY.md
a_share_research.py
allocation_recommendation.py
allocation_views.py
annual_review.py
app.py
benchmark_data.py
benchmark_review.py
bond_fund_data.py
bond_fund_scoring.py
bond_market.py
check_free_sources.py
cninfo_research.py
collection_workflow.py
connectors.py
demo.py
desktop_observations.py
dividend_discovery.py
dividend_public_cache.py
dividend_stock_data.py
dividend_stock_scoring.py
docker-compose.yml
earnings_changes.py
exposure.py
free_market_sources.py
fund_discovery.py
fund_holdings_cache.py
fund_risk.py
fund_updates.py
instrument_resolver.py
jiefolio_mcp.py
market_calendar.py
market_radar.py
market_sources.py
multiuser_auth.py
native_stock_research.py
notification_center.py
official_fund_holdings.py
personal_auth.py
portfolio_correlations.py
portfolio_diversification.py
portfolio_tools.py
privacy_projection.py
product_identity.py
professional_targets.py
provident_interest.py
public_source_http.py
refresh_policy.py
remote_access.py
requirements-core.txt
research_source_status.py
runtime_policy.py
schwab_integration.py
schwab_sync_policy.py
scripts/browser_smoke.py
scripts/check_oss_hygiene.py
scripts/offline_tests.py
selfcheck.py
snaptrade_portfolio.py
snaptrade_readonly.py
static/account.js
static/allocation-lenses.js
static/allocation-recommendation.js
static/app-icon.png
static/app-icon.svg
static/app.js
static/benchmark-review.css
static/benchmark-review.js
static/collection.js
static/connections.js
static/dividend-discovery.css
static/dividend-discovery.js
static/fund-discovery.css
static/fund-discovery.js
static/glance.js
static/index.html
static/live-view.js
static/login.css
static/login.html
static/login.js
static/logos/generic-bank.svg
static/logos/generic-cash.svg
static/logos/generic-fund.svg
static/logos/generic-liability.svg
static/logos/generic-restricted.svg
static/logos/generic-stock.svg
static/manifest.webmanifest
static/market-radar.js
static/monthly.js
static/panorama.css
static/panorama.js
static/platform-template.csv
static/products.js
static/projection.js
static/research-upgrades.css
static/research-upgrades.js
static/reviews.js
static/snaptrade-oauth-callback.html
static/snaptrade-oauth-callback.js
static/steward.js
static/stock-analysis.css
static/stock-analysis.js
static/style.css
static/template.csv
static/ths-oauth-callback.html
static/ths-oauth-callback.js
stock_analysis.py
stock_financial_review.py
stock_research_data.py
storage.py
tencent_market.py
tests/build_refresh_fixture.py
tests/run_browser_server.py
tests/run_connections_server.py
tests/support.py
tests/synthetic_ledger.py
tests/test_a_share_research.py
tests/test_a_share_source_integration.py
tests/test_allocation_recommendation.py
tests/test_allocation_views.py
tests/test_annual_review_panorama.py
tests/test_app.py
tests/test_asset_update_summary.py
tests/test_auth_invites.py
tests/test_background_boards.py
tests/test_batch_status.py
tests/test_benchmark_data.py
tests/test_benchmark_http.py
tests/test_benchmark_review.py
tests/test_bond_fund_data.py
tests/test_bond_fund_scoring.py
tests/test_broker_amounts.py
tests/test_cash_balances.py
tests/test_cninfo_research.py
tests/test_collection.py
tests/test_collection_broker_evidence.py
tests/test_connectors.py
tests/test_daily_update.py
tests/test_demo.py
tests/test_dividend_discovery.py
tests/test_dividend_discovery_http.py
tests/test_dividend_public_cache.py
tests/test_dividend_stock_data.py
tests/test_dividend_stock_scoring.py
tests/test_earnings_changes.py
tests/test_features.py
tests/test_fund_discovery.py
tests/test_fund_discovery_http.py
tests/test_fund_discovery_memory.py
tests/test_fund_holdings_cache.py
tests/test_fund_risk.py
tests/test_fund_screen_admission.py
tests/test_fund_updates.py
tests/test_futu_quote_cache.py
tests/test_futu_reconciliation.py
tests/test_futu_timeout.py
tests/test_hithink_and_yahoo_disable.py
tests/test_hygiene.py
tests/test_instrument_resolver.py
tests/test_instrument_search.py
tests/test_instrument_tenant_isolation.py
tests/test_interim_supplement.py
tests/test_investable_basis.py
tests/test_ledger_integrity.py
tests/test_manual_product_codes.py
tests/test_market_calendar.py
tests/test_market_radar.py
tests/test_market_sources.py
tests/test_mcp_server.py
tests/test_multi_source_fallbacks.py
tests/test_multiuser.py
tests/test_native_stock_research.py
tests/test_near_notifications.py
tests/test_notifications.py
tests/test_official_fund_holdings.py
tests/test_personal_auth.py
tests/test_portfolio_correlations.py
tests/test_portfolio_diversification.py
tests/test_product_identity.py
tests/test_product_preferences.py
tests/test_professional_targets.py
tests/test_provident_interest.py
tests/test_public_origin_aliases.py
tests/test_public_quote_recovery.py
tests/test_public_source_http.py
tests/test_quote_batch_recovery.py
tests/test_quote_collector_flow.py
tests/test_quote_consistency.py
tests/test_rank_comparison.py
tests/test_red_lines_and_allocator.py
tests/test_refresh_policy.py
tests/test_remote_access.py
tests/test_report_periods.py
tests/test_research_due.py
tests/test_research_source_status.py
tests/test_research_upgrades_integration.py
tests/test_response_disconnect.py
tests/test_response_transport.py
tests/test_return_integrity.py
tests/test_schwab_integration.py
tests/test_schwab_sync_policy.py
tests/test_selfcheck.py
tests/test_snaptrade_portfolio.py
tests/test_snaptrade_readonly.py
tests/test_source_health.py
tests/test_steward.py
tests/test_stock_analysis.py
tests/test_stock_analysis_http.py
tests/test_stock_financial_review.py
tests/test_stock_price_unification.py
tests/test_stock_research_data.py
tests/test_tenant_background_lifecycle.py
tests/test_tencent_market.py
tests/test_thesis_reviews.py
tests/test_ths_ownership.py
tests/test_ths_replay.py
tests/test_watch_targets.py
tests/test_wealth_advice.py
tests/test_wealth_management.py
tests/test_wealth_views.py
thesis_reviews.py
tools/check_a_share_sources.py
tools/check_bond_discovery.py
tools/check_dividend_discovery.py
tools/check_fund_sources.py
tools/check_research_upgrades.py
tools/check_stock_analysis.py
tools/compare_fund_rankings.py
tools/refresh_benchmark_data.py
wealth_advice.py
wealth_reports.py
wealth_steward.py
""".split()
)
ALLOWED = frozenset(
    """
0.0.0.0
127.0.0.1
::1
agent.snaptrade.com
api.frankfurter.dev
api.fund.eastmoney.com
api.schwabapi.com
api.snaptrade.com
api.tushare.pro
corporate.vanguard.com
danjuanfunds.com
dashboard.snaptrade.com
data.eastmoney.com
data.sec.gov
datacenter-web.eastmoney.com
datacenter.eastmoney.com
developer.schwab.com
dng-api.invesco.com
docs.snaptrade.com
emweb.securities.eastmoney.com
example.org
finance.sina.com.cn
finance.yahoo.com
fund.eastmoney.com
fundf10.eastmoney.com
fundsuggest.eastmoney.com
fuyao.aicubes.cn
github.com
gu.qq.com
hq.sinajs.cn
investor.vanguard.com
ir.theice.com
localhost
np-anotice-stock.eastmoney.com
open.lixinger.com
openapi.futunn.com
qt.gtimg.cn
quantapi.51ifind.com
query1.finance.yahoo.com
query2.finance.yahoo.com
retirementplans.vanguard.com
static.cninfo.com.cn
syndication.finra.org
toslc.thinkorswim.com
tushare.pro
tzzb.10jqka.com.cn
users.noreply.github.com
web.ifzq.gtimg.cn
www.apache.org
www.berkshirehathaway.com
www.chinamoney.com.cn
www.cninfo.com.cn
www.csindex.com.cn
www.dbs.com.sg
www.futunn.com
www.gipsstandards.org
www.hkex.com.hk
www.info.gov.hk
www.invesco.com
www.investor.gov
www.nyse.com
www.sec.gov
www.sse.com.cn
www.ssga.com
www.szse.cn
www.timeanddate.com
www.w3.org
yield.chinabond.com.cn
""".split()
)
PRIVATE = re.compile(
    r"(?i)(?:^|/)(?:deploy|experimental|data|backups?|private|research|\.ssh|\.env[^/]*)(?:/|$)|"
    r"\.(?:sqlite3?|db3?|key|p12|pem|pfx|enc|bak|dump|zip|tgz|command|service|patch)(?:[-.].*)?$"
)
MARKER = re.compile(
    r"(?i)(?:^|[^a-z0-9])(?:[a-z]:)?[/\\](?:users|home)[/\\]|"
    r"(?<![a-z])(?:amazing[-_]?[j]|zhu[-_]?ji[e]|ji[e][-_]?zhu)(?![a-z])|I[C]P(?:备|证|[0-9])|bei[a]n[.]|(?:ssh|scp|rsync)\s+(?:-\S+\s+)*[\w.-]+@|"
    r"^\s*(?:host|hostname)\s+[\w.-]+\s*$|(?:^|\s)(?:from|import)\s+(?:cloud[_]backup|"
    r"cloud[_]automation|desktop[_](?:bridge|sync)|community[_]targets|broker[_]login_credentials|deploy|experimental)\b",
    re.I | re.M,
)
SECRET = re.compile(
    r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----|(?<!\w)(?:gh[pousr]_|github_pat_|sk-|xox[baprs]-)[\w-]{16,}|"
    r"(?:AKIA|ASIA)[A-Z0-9]{16}|AIza[\w-]{32,}|\beyJ[\w-]{10,}\.[\w-]+\.[\w-]+|"
    r"(?i:\b(?:bearer|basic)\s+[a-z0-9+/_=-]{18,}|"
    r"(?<![\w-])[\x22\x27]?(?:password|passwd|api[_-]?key|client[_-]?secret|access[_-]?token|private[_-]?key)"
    r"[\x22\x27]?\s*[:=]\s*[\x22\x27][^\s\x22\x27]{8,}[\x22\x27])"
)
DNS_PATTERN = re.compile(
    r"(?i)(?<![\w.-])(?:[a-z0-9-]+\.)+(?:com|net|org|cn|io|app|dev|me|cc|xyz|us|hk|cloud|co|test|invalid|top|site|online|finance|ai|info|tech|work|gg|pro|de|uk|ru|tv|ca|biz|vip|link|live|world|sg)\b(?!\.[a-z])"
)
IP = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
IP6 = re.compile(r"(?i)(?<![\w:\[])(?:[0-9a-f]{0,4}:){2,7}[0-9a-f]{0,4}(?![\w:])")
EMAIL = re.compile(r"(?i)[\w.+-]+@([a-z0-9.-]+\.[a-z]{2,})")
URL = re.compile(r"(?i)\b(?:https?|ssh|ftp|wss?)://[^\s\x22\x27\x60<>]+")
BAD_CONTROL = re.compile("[\\u200b-\\u200f\\u202a-\\u202e\\u2066-\\u2069\\ufeff]")


def approved_host(host):
    name = host.lower().rstrip(".").encode("idna").decode()
    if (
        name in ALLOWED
        or name == "example.invalid"
        or name.endswith(".example.invalid")
    ):
        return True
    try:
        return ipaddress.ip_address(name) in ipaddress.ip_network("192.0.2.0/24")
    except ValueError:
        return False


def inspect_text(text):
    for _ in range(3):
        text = unicodedata.normalize("NFKC", unquote(html.unescape(text)))
    if BAD_CONTROL.search(text) or "\x00" in text:
        return "control"
    if MARKER.search(text):
        return "private-marker"
    if re.search(
        r"(?im)^\s*(?:export\s+)?(?:[a-z0-9_]*_)?(?:api_key|token|secret|password)\s*=\s*[A-Za-z0-9+_/-]{12,}\s*$",
        text,
    ):
        return "credential-assignment"
    if SECRET.search(text):
        return "credential"
    if text.startswith("version " + "https:" + "//git-lfs.") or re.search(
        r"[A-Za-z0-9+/]{512,}", text
    ):
        return "opaque"
    for url in URL.findall(text):
        if url.startswith(
            (
                r"https://query[12]\.finance\.yahoo\.com/",
                "https://{_HOSTS[0]}{_CHART}",
                "https://{host}/",
                "https://(?:",
                "http://(?:",
            )
        ):
            continue
        try:
            parsed = urlsplit(url.replace(r"\.", "."))
        except ValueError:
            return "url"
        if parsed.username or not parsed.hostname or not approved_host(parsed.hostname):
            return "url"
    for value in IP.findall(text):
        if not approved_host(value):
            return "ip"
    for value in IP6.findall(text) + re.findall(
        r"(?<![\w\]\)])\[([A-Fa-f0-9:]+:[A-Fa-f0-9:]+)\]", text
    ):
        try:
            addr = ipaddress.IPv6Address(value)
        except ValueError:
            continue
        if not addr.is_loopback and value != chr(58) * 2:
            return "ipv6"
    for value in DNS_PATTERN.findall(text):
        if re.fullmatch(r"(?i)(?:[0-9]{4,6}|QQQM)\.HK|(?:KO|PEP|VOO)\.US", value):
            continue
        if value.lower() in {
            "i.test",
            "manager.test",
            "positioncodepattern.test",
            "r.net",
            "r.top",
            "sdk.market.hk",
            "self.hk",
            "self.link",
            "self.manager.test",
            "selfcheck.live",
            "technical.test",
            "tip.style.top",
        }:
            continue
        if not approved_host(value):
            return "domain"
    for host in re.findall(
        r"(?im)^\s*(?:host|hostname|server|domain|ssh_host)\s*[:=]\s*[\x22\x27]?([a-z0-9.-]+)[\x22\x27]?\s*$",
        text,
    ):
        if not approved_host(host):
            return "host"
    for host in EMAIL.findall(text):
        if host.lower() not in ("example.invalid", "users.noreply.github.com"):
            return "email"
    return None


def inspect_blob(path, mode, data):
    if mode != "100644" or PRIVATE.search(path) or path not in APPROVED:
        return "path-or-mode"
    if len(data) > 1024 * 1024 or data.startswith(b"SQLite format 3"):
        return "opaque"
    if path == "static/app-icon.png":
        return (
            None
            if hashlib.sha256(data).hexdigest()
            == "d8b44d8a484eb7d12d0de65ae36c0ecabb2ba3717c9f08e1ab3510b08664f7e9"
            else "opaque"
        )
    text = data.decode("utf8")
    reason = inspect_text(text)
    if reason:
        return reason
    if path.endswith(".py"):
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
                if all(
                    isinstance(n, ast.Constant) and isinstance(n.value, str)
                    for n in (node.left, node.right)
                ):
                    reason = inspect_text(node.left.value + node.right.value)
                    if reason:
                        return reason
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and len(node.value) > 1
            ):
                reason = inspect_text(node.value)
                if reason:
                    return reason
    return None


def git(*args):
    return subprocess.check_output(
        ["git", "--no-replace-objects", *args], cwd=ROOT, stderr=subprocess.DEVNULL
    )


def records(ref):
    if ref is None:
        raw = git("ls-files", "--stage", "-z")
    else:
        raw = git("ls-tree", "-r", "-z", ref)
    for record in raw.split(b"\0"):
        if not record:
            continue
        meta, path = record.split(b"\t", 1)
        mode, a, b = meta.decode().split()
        if ref is None and b != "0":
            raise ValueError
        yield path.decode(), mode, a if ref is None else b


def scan(staged, ref):
    if staged:
        refs = [None]
    else:
        if git("rev-parse", "--is-shallow-repository").strip() != b"false":
            raise ValueError
        oid = (
            git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
            .decode()
            .strip()
        )
        refs = git("rev-list", oid).decode().splitlines()
    findings = 0
    checked = set()
    for commit in refs:
        if commit and inspect_text(git("cat-file", "commit", commit).decode()):
            print("REJECT metadata", commit[:12])
            findings += 1
        paths = set()
        for path, mode, oid in records(commit):
            key = (path, mode, oid)
            if path.casefold() in paths:
                raise ValueError
            paths.add(path.casefold())
            if key in checked:
                continue
            checked.add(key)
            if mode != "100644" or path not in APPROVED:
                rule = "path-or-mode"
            elif int(git("cat-file", "-s", oid)) > 1024 * 1024:
                rule = "oversize"
            else:
                rule = inspect_blob(path, mode, git("cat-file", "blob", oid))
            if rule:
                print("REJECT", rule, oid[:12])
                findings += 1
        if not paths:
            raise ValueError
    if not refs or not checked:
        raise ValueError
    print(
        f"Checked {len(refs)} tree(s), {len(checked)} path/blob pairs, {findings} findings"
    )
    return int(bool(findings))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("ref", nargs="?", default="HEAD")
    parser.add_argument("--staged", action="store_true")
    args = parser.parse_args()
    try:
        sys.exit(scan(args.staged, args.ref))
    except Exception:
        sys.exit("REJECT unreadable history, metadata or content")
