"""Chromium: a same-origin restart can resume drafts, a restore cannot."""
from contextlib import closing
import os
from pathlib import Path
import secrets
import subprocess
import shutil
import tempfile
from threading import Thread
from wsgiref.simple_server import make_server, WSGIRequestHandler

from playwright.sync_api import expect, sync_playwright

from lablord import backup, core, db, export, operator, seed
from lablord.web.app import create_app


class Quiet(WSGIRequestHandler):
    def log_message(self, *args):
        pass


def check(root, browser, *, sql_dump=False):
    source, archive, restored = (root / name for name in ("source", "archive", "restored"))
    db.initialize(source, seed.seed)
    password = secrets.token_urlsafe(24)
    operator.save(source, "bench", password)
    with closing(db.connect(source, create=False)) as con:
        if sql_dump:
            export.export(con, root / "shop.sql")
        else:
            backup.create(con, archive)
        tid = core.create_ticket(con, 1, model="Original")
    with make_server("127.0.0.1", 0, create_app(source), handler_class=Quiet) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        context = browser.new_context(viewport={"width": 360, "height": 700})

        def login():
            tab = context.new_page()
            tab.goto(base + "/login")
            tab.fill('[name=username]', "bench")
            tab.fill('[name=password]', password)
            tab.click('button[type=submit]')
            tab.wait_for_url(base + "/")
            tab.close()

        try:
            login()
            tab = context.new_page()
            tab.goto(f"{base}/tickets/{tid}")
            draft = tab.locator("#repair_report")
            save = tab.locator("#save-repair-report")
            resume = tab.locator("#resume-session")
            draft.fill("Before restart")
            server.set_app(create_app(source))
            save.click()
            expect(resume).to_be_visible()
            login()
            resume.click()
            expect(resume).to_be_hidden()
            save.click()
            expect(save).to_be_disabled()
            with closing(db.connect(source, create=False)) as con:
                assert core.get_ticket(con, tid)["repair_report"] == "Before restart"
                tid = core.create_ticket(con, 1, model="Original with blank report")
            tab.goto(f"{base}/tickets/{tid}")
            expect(draft).to_have_value("")
            draft.fill("Do not apply to a replacement")
            if sql_dump:
                restored.mkdir(mode=0o700)
                with (root / "shop.sql").open("rb") as sql:
                    subprocess.run(["sqlite3", "-bail", str(restored / db.FILENAME)], stdin=sql, check=True)
            else:
                backup.restore(archive, restored)
            operator.save(restored, "bench", password)
            with closing(db.connect(restored, create=False)) as con:
                core.create_ticket(con, 1, model="Unrelated")
                assert core.create_ticket(con, 1, model="Replacement") == tid
            server.set_app(create_app(restored))
            save.click()
            expect(resume).to_be_visible()
            login()
            resume.click()
            expect(resume).to_be_hidden()
            if not tab.locator('#store-warning').is_visible():
                with tab.expect_response(lambda response: response.request.method == 'POST'):
                    save.click()
                with closing(db.connect(restored, create=False)) as con:
                    assert core.get_ticket(con, tid)["repair_report"] is None, "Restore accepted report from old repair ID"
            expect(tab.locator("#store-warning")).to_be_visible(timeout=2000)
            expect(resume).to_be_hidden()
            expect(draft).to_have_value("Do not apply to a replacement")
            save.click()
            expect(draft).to_have_value("Do not apply to a replacement")
            with closing(db.connect(restored, create=False)) as con:
                assert core.get_ticket(con, tid)["repair_report"] is None
            assert tab.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            context.close()
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
        chrome = os.getenv("CHROME") or shutil.which("chromium") or shutil.which("google-chrome")
        browser = pw.chromium.launch(executable_path=chrome)
        check(Path(tmp) / "backup", browser)
        if shutil.which("sqlite3"):
            check(Path(tmp) / "dump", browser, sql_dump=True)
            print("SQL restore with reused ticket ID: OK")
        else:
            print("SQL restore browser drill skipped: sqlite3 CLI unavailable")
        browser.close()
    print("Same-store resume and cross-restore draft refusal: OK")