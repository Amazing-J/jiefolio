"""Run both desktop and mobile demo journeys against an isolated listener."""

from playwright.sync_api import sync_playwright
import socket, subprocess, sys, tempfile, os
from pathlib import Path

with tempfile.TemporaryDirectory(dir=os.getenv("TMPDIR")) as tmp:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    env = dict(
        PATH=os.environ["PATH"],
        JIEFOLIO_DATA_DIR=str(Path(tmp).resolve() / "canary"),
        TMPDIR=str(Path(tmp).resolve()),
    )
    proc = subprocess.Popen(
        [
            sys.executable,
            "-B",
            str(Path(__file__).resolve().parents[1] / "app.py"),
            "--demo",
            "--port",
            str(port),
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert b"Synthetic demo" in proc.stdout.readline()
        with sync_playwright() as p:
            b = p.chromium.launch(
                channel=os.getenv("JIEFOLIO_BROWSER"),
                headless=True,
                args=[
                    "--disable-background-networking",
                    "--disable-sync",
                    "--disable-component-update",
                ],
            )
            for width in (1440, 390):
                page = b.new_page(viewport={"width": width, "height": 900})
                seen = []
                bad = []
                page.on("pageerror", lambda e: bad.append(str(e)))
                page.on(
                    "response",
                    lambda r: seen.append((r.status, r.url.removeprefix(origin))),
                )

                def intercept(route):
                    if route.request.url.startswith(origin + "/"):
                        route.continue_()
                    else:
                        bad.append("unexpected destination")
                        route.abort()

                page.route("**/*", intercept)
                page.set_default_timeout(6500)
                assert page.request.get(origin + "/api/health").json() == dict(
                    ok=True, db_ok=True
                )
                page.on(
                    "console",
                    lambda m: bad.append(m.text[:120]) if m.type == "error" else None,
                )
                page.goto(origin)
                page.click("#demo-login")
                page.wait_for_selector("#demo-banner:visible")

                def view(name):
                    page.goto(origin + "/#" + name)
                    view = page.locator("#page-" + name)
                    view.wait_for(state="visible")
                    assert page.evaluate(
                        "document.documentElement.scrollWidth <= innerWidth"
                    ), name
                    return view

                overview = view("overview")
                assert "130,000" in overview.inner_text()
                page.click("#simulation summary")
                page.click("[data-preset=employer]")
                page.click("[data-run-simulation]")
                page.wait_for_selector(".sim-stress")
                assert page.locator(".sim-stress tbody tr").count() == 3
                ctx = page.request
                status = ctx.get(origin + "/api/overview")
                assert status.status == 200 and status.json()["total"] == 130000
                assert ctx.get(origin + "/api/annual-panorama").status == 200
                for source, expected in (("new_cash", 123000), ("cash:CNY", 118000)):
                    result = ctx.post(
                        origin + "/api/steward/simulate",
                        headers={"Origin": origin, "X-JieFolio-App": "1"},
                        data={
                            "legs": [
                                {
                                    "from": source,
                                    "to": "fixed_income:CNY",
                                    "amount_cny": 5000,
                                }
                            ]
                        },
                    )
                    assert (
                        result.status == 200
                        and result.json()["after"]["investable_net_worth_cny"]
                        == expected
                    )
                assert ctx.get(origin + "/api/overview").json()["total"] == 130000
                assert any(x == (200, "/api/steward/simulate") for x in seen)
                for mode in ("masked", "unit100", "normal"):
                    page.click("#privacy-toggle")
                    page.wait_for_selector('html[data-privacy="' + mode + '"]')
                    if mode != "normal":
                        assert all(
                            s not in page.content()
                            for s in (
                                "Orbit",
                                "130,000",
                                "DEMO-US",
                                "Harbor cash",
                                "data-cny",
                            )
                        )
                        assert (
                            "••••" if mode == "masked" else "15.38 份"
                        ) in page.inner_text("body")
                    else:
                        page.wait_for_selector("#demo-banner:visible")

                risk = view("allocation")
                assert "风控红线" in risk.inner_text()
                page.click("#allocation-tab-plan")
                assert "可支用人民币现金" in risk.inner_text()
                review = view("reviews")
                review.get_by_text("汇率影响", exact=False).first.wait_for()
                review.get_by_role("button", name="近 12 个月", exact=True).click()
                review.get_by_text("到账分红", exact=False).first.wait_for()
                assert "2,000.00" in review.inner_text()
                assert review.locator("svg").count() > 0
                holdings = view("holdings")
                assert (
                    page.locator("#page-holdings th").first.evaluate(
                        "el=>getComputedStyle(el).position"
                    )
                    == "sticky"
                )
                page.fill("#holding-search", "Orbit")
                page.wait_for_timeout(160)
                assert holdings.locator(".holding-leaf:visible").count() == 2
                assert all(
                    "Orbit" in t
                    for t in holdings.locator(".holding-leaf:visible").all_inner_texts()
                )
                collection = view("collection")
                collection.get_by_text("核对全部持仓", exact=False).first.wait_for()
                assert "5 分钟月末核对" in collection.inner_text()
                glance = view("glance")
                assert (
                    "未来 30 天" in glance.inner_text()
                    and "130,000" in glance.inner_text()
                )
                for other in ("connections", "products", "ledger"):
                    view(other)
                    page.wait_for_timeout(350)
                page.wait_for_timeout(260)
                assert not [x for x in seen if x[0] >= 400], seen
                assert not bad and all(x[0] < 400 for x in seen)
                print(
                    f"PASS {width}px, {len(seen)} local responses, zero external requests, zero browser errors"
                )
                page.close()
            b.close()
    finally:
        proc.terminate()
        proc.wait(timeout=12)
        assert not Path(env["JIEFOLIO_DATA_DIR"]).exists()
        assert not list(Path(tmp).glob("jiefolio-demo-*"))
