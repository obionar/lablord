"""Optional Chromium regression: PYTHONPATH=src .venv/bin/python tests/browser_history_panel.py"""
import os
import secrets
import shutil
import tempfile
import threading
from wsgiref.simple_server import WSGIRequestHandler, make_server

from playwright.sync_api import expect, sync_playwright

from lablord import core, db, operator, seed
from lablord.web.app import create_app


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def populate(con):
    seed.seed(con)
    for i in range(32):
        core.edit_customer(con, 1, notes=f"Note {i}")
    core.edit_customer(con, 1, notes="Long note: " + "α" * 240)


def check_panel(page, base):
    page.goto(base + "/customers/1")
    toggle = page.locator("#record-history > summary")
    results = page.locator("#history-results")
    expect(results).to_be_hidden()
    expect(results.locator("section")).to_have_count(0)
    toggle.tap()
    expect(results.locator("time").first).to_be_visible()
    panel = page.locator("#record-history")
    panel.evaluate("el => el.scrollIntoView({block: 'start'})")
    height = panel.bounding_box()["height"]
    assert height < page.viewport_size["height"], f"History occupies {height}px at {page.viewport_size}"
    compare = results.locator("summary").first
    compare.tap()
    change = results.locator(".history-change").first
    old = change.get_by_text("Note 31").bounding_box()
    new = change.get_by_text("Long note:").bounding_box()
    if page.viewport_size["width"] <= 640:
        assert new["y"] >= old["y"] + old["height"], (old, new)
        assert "Before" in change.inner_text() and "After" in change.inner_text()
        assert compare.bounding_box()["height"] >= 44
    else:
        assert new["x"] >= old["x"] + old["width"], (old, new)
    expect(results.locator(".history-change").nth(1).get_by_text("Notes", exact=True)).to_be_visible()
    assert results.evaluate("el => el.scrollWidth <= el.clientWidth")
    toggle.hover()
    assert toggle.evaluate("el => getComputedStyle(el).color !== getComputedStyle(el).backgroundColor")
    results.evaluate("el => el.scrollTop = el.scrollHeight")
    assert results.evaluate("el => el.scrollTop > 0")
    expect(results.get_by_text("Older changes", exact=False)).to_be_in_viewport()
    page.evaluate("window.scrollBy(0, 64)")
    expect(toggle).to_be_in_viewport(ratio=1)
    assert "Collapse" in toggle.inner_text()
    assert toggle.bounding_box()["height"] >= 44
    toggle.tap()
    expect(results).to_be_hidden()
    expect(results.locator("section")).to_have_count(0)


def check_fallback(page, base):
    page.goto(base + "/customers/1")
    page.locator("#record-history > summary").press("Enter")
    with page.expect_popup() as popup:
        page.get_by_role("link", name="Open history in a new tab").click()
    plain = popup.value
    expect(plain.locator("#history-results time").first).to_be_visible()
    plain.get_by_role("link", name="Older changes").click()
    expect(plain.get_by_role("link", name="Newest")).to_be_visible()
    plain.emulate_media(media="print")
    expect(plain.locator("#history-results")).to_be_hidden()


def main():
    chrome = os.getenv("CHROME") or shutil.which("chromium") or shutil.which("google-chrome")
    with tempfile.TemporaryDirectory(prefix="history-panel-") as shop, sync_playwright() as pw:
        db.initialize(shop, populate)
        key = secrets.token_urlsafe(24)
        operator.save(shop, "scratch", key)
        with make_server("127.0.0.1", 0, create_app(shop), handler_class=QuietHandler) as server:
            base = f"http://127.0.0.1:{server.server_port}"
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                browser = pw.chromium.launch(executable_path=chrome)
                page = browser.new_page(has_touch=True, is_mobile=True)
                page.goto(base + "/login")
                page.fill('[name="username"]', "scratch")
                page.fill('[name="password"]', key)
                page.get_by_role("button", name="Sign in").click()
                page.wait_for_url(base + "/")
                for width, height in ((320, 700), (640, 450), (1080, 750)):
                    page.set_viewport_size({"width": width, "height": height})
                    check_panel(page, base)
                plain = browser.new_page(java_script_enabled=False, storage_state=page.context.storage_state(),
                                         viewport={"width": 320, "height": 700})
                check_fallback(plain, base)
                browser.close()
            finally:
                server.shutdown()
    print("History panel: OK")


if __name__ == "__main__":
    main()
