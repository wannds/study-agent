"""Playwright checks for unified Settings (API, Accounts, Appearance) and minimal UI."""
import io
import json
import time
from PIL import Image
from playwright.sync_api import sync_playwright, expect
from handwriting_smoke import Case, ROOT


def shot(page, name: str):
    im = Image.open(io.BytesIO(page.screenshot()))
    im.thumbnail((1280, 1280))
    im.convert("RGB").save(ROOT / "verification" / f"{name}.jpg", quality=85)


def main():
    c = Case(ROOT / "target/release/study-agent.exe")
    checks = []
    try:
        c.fixture()
        c.model_config()
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="msedge", headless=True)
            page = browser.new_page(viewport={"width": 1366, "height": 860})
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            try:
                page.goto(f"http://127.0.0.1:{c.port}")
                expect(page.locator(".course-card").first).to_be_visible()
                assert page.locator(".welcome-banner").count() == 0
                assert page.locator(".local-card").count() == 0
                # Topbar should NOT have an appearance button; sidebar should NOT have a separate 账号连接 button
                assert page.locator(".topbar").get_by_role("button", name="外观", exact=True).count() == 0
                assert page.locator(".sidebar").get_by_role("button", name="账号连接", exact=True).count() == 0
                checks.append("minimal dashboard has single unified Settings entry and clean topbar")

                # Open unified Settings -> verify all 4 tabs (连接管理, 用途分配, 账号连接, 外观)
                page.locator(".sidebar").get_by_role("button", name="设置", exact=True).click()
                dialog = page.get_by_role("dialog", name="设置")
                expect(dialog).to_be_visible()
                for tab_name in ("连接管理", "用途分配", "账号连接", "外观"):
                    expect(dialog.get_by_role("button", name=tab_name, exact=True)).to_be_visible()

                # Check Accounts tab inside Settings
                dialog.get_by_role("button", name="账号连接", exact=True).click()
                expect(dialog.get_by_text("Bilibili 账号")).to_be_visible()
                expect(dialog.get_by_text("YouTube 账号")).to_be_visible()
                checks.append("Accounts tab (Bilibili & YouTube) works inside unified Settings")

                # Switch to Appearance tab -> Light + Indigo
                dialog.get_by_role("button", name="外观", exact=True).click()
                dialog.get_by_role("button", name="浅色", exact=False).click()
                dialog.get_by_role("button", name="主色：靛蓝", exact=True).click()
                assert page.evaluate("document.documentElement.dataset.theme") == "light"
                assert page.evaluate("document.documentElement.dataset.accent") == "indigo"
                light_bg = page.evaluate("getComputedStyle(document.body).backgroundColor")
                time.sleep(0.2)
                shot(page, "ui-settings-appearance-light")

                # Switch to Dark + Teal
                dialog.get_by_role("button", name="深色", exact=False).click()
                dialog.get_by_role("button", name="主色：青碧", exact=True).click()
                assert page.evaluate("document.documentElement.dataset.theme") == "dark"
                assert page.evaluate("document.documentElement.dataset.accent") == "teal"
                dark_bg = page.evaluate("getComputedStyle(document.body).backgroundColor")
                assert light_bg != dark_bg, (light_bg, dark_bg)
                time.sleep(0.2)
                shot(page, "ui-settings-appearance-dark")

                # Close Settings and verify persistence across reload
                dialog.get_by_role("button", name="关闭设置", exact=True).click()
                page.reload()
                expect(page.locator(".course-card").first).to_be_visible()
                assert page.evaluate("document.documentElement.dataset.theme") == "dark"
                assert page.evaluate("document.documentElement.dataset.accent") == "teal"
                checks.append("Appearance settings inside Settings persist across reload")

                assert not errors, errors
            finally:
                browser.close()
        report = {"ok": True, "checks": checks}
        (ROOT / "verification/theme-ui-tests.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
    finally:
        c.close()


if __name__ == "__main__":
    main()
