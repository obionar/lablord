"""Chromium: PYTHONPATH=src .venv/bin/python tests/browser_manage_devices.py"""
import os
import secrets
import shutil
import tempfile
import threading
from contextlib import closing
from pathlib import Path
from wsgiref.simple_server import make_server

from playwright.sync_api import expect, sync_playwright

from browser_history_panel import QuietHandler
from lablord import core, db, devices, operator, seed
from lablord.web.app import create_app


def populate(con):
    seed.seed(con)
    for number in (1, 2):
        core.create_ticket(con, 1, device_type="Stage", brand="North", model=f"Unit {number}", serial=f"00{number}")
    with db.transaction(con):
        devices.resolve(con, "Long", "Test", "A" * 180)
        devices.resolve(con, "Stage", "North", "Master")


def fits(page, name):
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (name, page.viewport_size)
    if os.getenv("SHOTS"):
        folder = Path(os.environ["SHOTS"])
        folder.mkdir(exist_ok=True, parents=True)
        page.screenshot(path=str(folder / (name + ".png")), full_page=True)


def confirm(page, text):
    page.get_by_role("button", name="Preview changes").click()
    expect(page.locator("main")).to_contain_text(text)
    fits(page, "review-" + str(page.viewport_size["width"]))
    page.get_by_role("button", name="Confirm changes").click()
    expect(page.locator("#notice")).to_contain_text("Catalogue updated")


def check(page, base):
    page.goto(base + "/devices/")
    page.get_by_role("link", name="Manage Devices").click()
    search = page.locator("#model-filter")
    expect(search).to_be_visible(timeout=2000)
    search.fill("unit north")
    expect(page.locator(".catalogue-choice:visible")).to_have_count(2)
    page.locator("#select-visible").tap()
    search.fill("unit 1")
    expect(page.locator("#selection-total")).to_contain_text("1 hidden")
    search.fill("north")
    page.fill('[name="name"]', "Instruments")
    for width, height in ((1080, 750), (640, 450), (320, 700)):
        page.set_viewport_size({"width": width, "height": height})
        fits(page, "editor-" + str(width))
    confirm(page, "2 models · 2 repairs affected")
    search.fill("instruments")
    expect(page.locator(".catalogue-choice:visible")).to_have_count(2)
    page.locator("#select-visible").tap()
    page.select_option("#catalogue-action", "merge")
    expect(page.locator("#new-label")).to_be_hidden()
    target = page.locator('[name="target"] option', has_text="Master").get_attribute("value")
    page.select_option('[name="target"]', target)
    confirm(page, "Master")
    page.get_by_role("link", name="Archived", exact=True).tap()
    expect(page.locator(".catalogue-choice")).to_have_count(2)
    page.locator(".catalogue-choice").first.tap()
    confirm(page, "1 model · 0 repairs affected")
    page.goto(base + "/devices/" + target)
    for tid in (7, 8):
        expect(page.locator(f'a[href="/tickets/{tid}"]')).to_be_visible()
    page.goto(base + "/history/devices/0")
    expect(page.locator("#history-results")).to_contain_text("Merge duplicates")
    page.emulate_media(media="print")
    expect(page.locator("#history-results")).to_be_hidden()


def check_concurrent_intake(page, shop):
    # The label was free at preview. A distinct new model now uses that brand.
    page.locator(".catalogue-choice", has_text="Δ test").click()
    page.select_option("#catalogue-action", "brand")
    page.fill('[name="name"]', "East")
    page.get_by_role("button", name="Preview changes").click()
    expect(page.locator(".catalogue-diff")).to_contain_text("East")
    with closing(db.connect(shop, create=False)) as con:
        core.create_ticket(con, 1, device_type="Stage", brand="East", model="Recorder")
        with page.expect_response("**/devices/manage/apply") as result:
            page.get_by_role("button", name="Confirm changes").click()
        assert result.value.status == 409, result.value.status
        expect(page.locator("#notice")).to_contain_text("Nothing saved")
        expect(page.get_by_role("button", name="Confirm changes")).to_have_count(0)
        assert [m["model"] for m in devices.catalogue(con, brand="East")] == ["Recorder"]
        assert devices.catalogue(con, brand="Test")[0]["model"] == "Δ test"


def main():
    with tempfile.TemporaryDirectory() as shop, sync_playwright() as pw:
        db.initialize(shop, populate)
        key = secrets.token_urlsafe(24)
        operator.save(shop, "scratch", key)
        with make_server("127.0.0.1", 0, create_app(shop), handler_class=QuietHandler) as server:
            base = f"http://127.0.0.1:{server.server_port}"
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                browser = pw.chromium.launch(executable_path=os.getenv("CHROME") or shutil.which("chromium"))
                page = browser.new_page(has_touch=True, is_mobile=True)
                page.set_default_timeout(4000)
                errors = []
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
                page.goto(base + "/login")
                page.fill('[name="username"]', "scratch")
                page.fill('[name="password"]', key)
                page.get_by_role("button", name="Sign in").click()
                page.wait_for_url(base + "/")
                check(page, base)
                assert not errors, errors
                plain = browser.new_page(java_script_enabled=False, storage_state=page.context.storage_state(),
                                         viewport={"width": 320, "height": 700})
                plain.goto(base + "/devices/manage")
                plain.locator(".catalogue-choice", has_text="A" * 80).click()
                plain.select_option("#catalogue-action", "model")
                plain.fill('[name="name"]', "Δ test")
                fits(plain, "no-js-320")
                confirm(plain, "Δ test")
                expect(plain.locator(".catalogue-choice", has_text="Δ test")).to_be_visible()
                check_concurrent_intake(plain, shop)
                browser.close()
            finally:
                server.shutdown()
    print("Manage Devices: mobile, bulk, merge, restore, History, no-JS and concurrent intake OK")


if __name__ == "__main__":
    main()