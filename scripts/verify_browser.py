"""Optional Chrome acceptance test. Run in a Python environment with Playwright."""

import argparse
import re
import socket
import subprocess
import tempfile
import time
from pathlib import Path

from playwright.sync_api import sync_playwright


def authenticate(context, origin, key):
    form = context.request.get(origin + "/login")
    csrf = re.search('name="csrf" value="([^"]+)"', form.text())[1]
    res = context.request.post(
        origin + "/login",
        headers={"Origin": origin},
        form={"csrf": csrf, "token": key.read_text()},
        max_redirects=0,
    )
    assert res.status == 303
    form.dispose()
    res.dispose()


def verify(cli, out):
    repo = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp) / "sample"
        subprocess.run(
            [cli, "demo", "--quarter", "--out", str(root)],
            stdout=subprocess.DEVNULL,
            check=True,
        )
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        proc = subprocess.Popen(
            [
                cli,
                "web",
                "--workbench",
                "--db",
                str(root / "wealth.sqlite3"),
                "--port",
                str(port),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            for _ in range(100):
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                        break
                except OSError:
                    time.sleep(0.05)
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    channel="chrome", headless=True, chromium_sandbox=True
                )
                ctx = browser.new_context(viewport={"width": 1320, "height": 980})
                authenticate(ctx, origin, next(root.glob(".wealth-login-*")))
                page = ctx.new_page()
                page.goto(origin)
                assert page.get_by_text("¥24,250.00", exact=True).is_visible()
                assert "¥700.00" in page.locator(".keyline").first.inner_text()
                if out:
                    page.screenshot(path=str(out))
                page.get_by_role("link", name="医疗", exact=True).click()
                page.locator("summary").first.click()
                assert "2026-06-C3" in page.locator("details[open]").inner_text()
                page.goto(origin + "/?as_of=2026-04-07")
                assert (
                    "¥400.00" in page.locator(".grid").inner_text()
                    and "¥3,450.00" not in page.locator(".grid").inner_text()
                )
                page.goto(origin + "/safety?as_of=2026-06-30")
                page.get_by_label("每月必要开支（元）").fill("4000")
                page.get_by_role("button", name="重新试算").click()
                assert "4.51" in page.locator(".grid").inner_text()
                page.set_viewport_size({"width": 390, "height": 844})
                page.goto(origin)
                assert page.evaluate(
                    "document.documentElement.scrollWidth <= window.innerWidth"
                )
                page.set_viewport_size({"width": 1320, "height": 980})
                page.get_by_role("link", name="办理下月账务").click()
                for profile in ("bank", "card"):
                    if profile == "bank":
                        page.get_by_label("来源账户").select_option("bank")
                        page.locator("#csv-file").set_input_files(
                            repo / "src/wealth/examples/synthetic/2026-07/bank.csv"
                        )
                        page.wait_for_function(
                            "document.querySelector('[name=upload]').value.length > 0"
                        )
                    else:
                        page.get_by_role("link", name="载入信用卡样例").click()
                    page.get_by_role("button", name="预览账单").click()
                    assert page.get_by_role("heading", name="账单预览").is_visible(), (
                        profile,
                        page.url,
                        page.locator("body").inner_text()[:240],
                    )
                    page.get_by_role("button", name="确认导入").click()
                resolve = page.locator('form[action="/actions/resolve"]')
                resolve.get_by_label("分类", exact=True).fill("医疗")
                resolve.get_by_label("处理依据").fill("合成门诊收据")
                resolve.get_by_role("button", name="保存复核决定").click()
                page.get_by_role("button", name="确认已付").click()
                page.get_by_role("link", name="载入独立对账单").click()
                page.locator("[name=closing_bank]").fill("23120.01")
                page.get_by_role("button", name="核对并保存账单").click()
                page.get_by_role("button", name="结清本月").click()
                assert "不能结账" in page.locator("main").inner_text()
                page.get_by_role("link", name="返回工作台").click()
                page.get_by_role("link", name="载入独立对账单").click()
                page.get_by_role("button", name="核对并保存账单").click()
                page.get_by_role("button", name="结清本月").click()
                assert page.url.endswith("/months/2026-07")
                assert "¥5,320.00" in page.locator(".grid").inner_text()
                assert "已结 v1" in page.locator("main").inner_text()
                browser.close()
        finally:
            proc.terminate()
            proc.wait(timeout=8)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--cli", required=True)
    parser.add_argument("--screenshot", type=Path)
    args = parser.parse_args()
    verify(args.cli, args.screenshot)
    print(
        "Chrome passed: period cutoff, expense evidence, yuan scenario, mobile viewport, file upload, review, payment, reconciliation, blocked close and July close."
    )
