import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from lablord import core, db, export, inventory
from lablord.web import app as web
from helpers import Client


class AuditFixes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.con = db.connect(self.tmp.name)
        self.addCleanup(self.con.close)

    def test_concurrent_delete_restores_only_once(self):
        tid = core.create_ticket(self.con, core.add_customer(self.con, "A"))
        pid = inventory.create_component(self.con, "P", quantity=10)
        core.add_ticket_part(self.con, tid, pid, 3)
        barrier = threading.Barrier(2)
        outcomes = []
        def delete():
            con = db.connect(self.tmp.name)
            try:
                barrier.wait(timeout=5)
                core.delete_ticket(con, tid)
                outcomes.append("deleted")
            except core.RuleError:
                outcomes.append("missing")
            finally:
                con.close()
        threads = [threading.Thread(target=delete) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertCountEqual(outcomes, ["deleted", "missing"])
        self.assertEqual(inventory.get_component(self.con, pid)["quantity"], 10)

    def test_sql_restore_preserves_retired_ids(self):
        cid = core.add_customer(self.con, "Deleted")
        core.delete_customer(self.con, cid)
        path = Path(self.tmp.name) / "backup.sql"
        export.export(self.con, path)
        restored = Path(self.tmp.name) / "restored"
        restored.mkdir()
        raw = sqlite3.connect(restored / "lablord.db")
        raw.executescript(path.read_text())
        raw.close()
        con = db.connect(restored)
        self.addCleanup(con.close)
        self.assertGreater(core.add_customer(con, "New"), cid)

    def test_paid_does_not_change_when_prices_unchanged(self):
        tid = core.create_ticket(self.con, core.add_customer(self.con, "A"))
        core.set_status(self.con, tid, "closed")
        core.set_toggle(self.con, tid, "paid", 1)
        core.set_status(self.con, tid, "open")
        core.update_prices(self.con, tid, 0, 0)
        self.assertEqual(core.get_ticket(self.con, tid)["paid"], 1)
        core.update_prices(self.con, tid, 1, 0)
        self.assertEqual(core.get_ticket(self.con, tid)["paid"], 0)

    def test_preserve_other_section_and_hide_locked_catalog(self):
        tid = core.create_ticket(self.con, core.add_customer(self.con, "A"))
        render = lambda name, **kw: web.make_env().get_template(name).render(**kw)
        result = web.act_ticket_save(self.con, render, tid,
            {"section": "text", "brand": "Saved", "repair_report": "Draft"}, True)
        self.assertIn("Draft", result.body)
        self.assertIsNone(core.get_ticket(self.con, tid)["repair_report"])
        inventory.create_component(self.con, "Secret picker part", quantity=3)
        core.set_status(self.con, tid, "closed")
        core.set_toggle(self.con, tid, "paid", 1)
        self.assertNotIn("Secret picker part", web.page_ticket(self.con, render, tid).body)

    def test_invalid_urls_and_numeric_names(self):
        cid = inventory.create_category(self.con, "²")
        self.assertEqual(inventory.resolve_category(self.con, "²"), cid)
        client = Client(web.create_app(self.tmp.name), self.tmp.name)
        status, _, body = client.post("/parts/new", {"name": "P", "datasheet_url": "https://[bad"})
        self.assertEqual(status, 200)
        self.assertIn("Datasheet URL must", body)
        numeric = inventory.create_category(self.con, "999")
        status, _, body = client.post("/parts/new", {"name": "P", "category": "999"})
        self.assertEqual(status, 200)
        self.assertIn("Category not found", body)
        self.assertEqual(inventory.get_category(self.con, numeric)["part_count"], 0)

    def test_stock_filter_refresh_and_history_privacy(self):
        pid = inventory.create_component(self.con, "P", quantity=0)
        client = Client(web.create_app(self.tmp.name), self.tmp.name)
        _, _, body = client.get("/customers/")
        self.assertIn('"historyCacheSize":0', body)
        self.assertIn('<script src="/static/app.js" defer></script>', body)
        self.assertLess(body.index("/static/app.js"), body.index("/static/htmx.min.js"))
        _, _, script = client.get("/static/app.js")
        self.assertIn('localStorage.removeItem("htmx-history-cache")', script)
        status, headers, _ = client.post(f"/parts/{pid}/adjust",
            {"delta": "1", "return_to": "/parts/?stock=out"}, headers={"HX-Request": "true"})
        self.assertEqual(status, 200)
        self.assertEqual(headers["hx-refresh"], "true")



if __name__ == "__main__":
    unittest.main()
