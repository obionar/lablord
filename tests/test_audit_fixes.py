import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from lablord import cli, core, db, export, inventory, seed
from lablord.web import app as web
from test_inventory_web import Client


class AuditFixes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.con = db.connect(self.tmp.name)
        self.addCleanup(self.con.close)

    def test_v3_migration_preserves_data_and_never_reuses_ids(self):
        self.con.close()
        path = Path(self.tmp.name) / "lablord.db"
        path.unlink()
        old = sqlite3.connect(path)
        old.executescript(db.SCHEMA.replace(" AUTOINCREMENT", "").replace("user_version=4", "user_version=3"))
        old.execute("INSERT INTO customers (name) VALUES ('old')")
        old.execute("INSERT INTO tickets (customer_id) VALUES (1)")
        old.execute("INSERT INTO components (name, quantity) VALUES ('part', 1)")
        old.execute("INSERT INTO ticket_parts VALUES (1, 1, 1)")
        old.commit()
        old.close()
        connect = sqlite3.connect

        def connect_with_foreign_keys(*args, **kwargs):
            con = connect(*args, **kwargs)
            con.execute("PRAGMA foreign_keys=ON")
            return con

        with patch.object(db.sqlite3, "connect", connect_with_foreign_keys):
            self.con = db.connect(self.tmp.name)
        self.addCleanup(self.con.close)
        self.assertEqual(self.con.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        self.assertEqual(self.con.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(core.get_ticket(self.con, 1)["customer_id"], 1)
        self.assertEqual(core.list_ticket_parts(self.con, 1)[0]["quantity"], 1)
        core.delete_ticket(self.con, 1)
        self.assertGreater(core.create_ticket(self.con, 1), 1)
        core.delete_customer(self.con, 1)
        self.assertGreater(core.add_customer(self.con, "new"), 1)
        inventory.delete_component(self.con, 1)
        self.assertGreater(inventory.create_component(self.con, "new"), 1)
        for create, delete in ((inventory.create_category, inventory.delete_category),
                               (inventory.create_location, inventory.delete_location)):
            rid = create(self.con, "old")
            delete(self.con, rid)
            self.assertGreater(create(self.con, "new"), rid)

    def test_seed_failure_rolls_back_and_reseed_does_not_reuse_ids(self):
        cid = core.add_customer(self.con, "Keep")
        with patch.object(core, "add_customer", side_effect=OSError("disk failure")):
            with self.assertRaises(OSError):
                seed.seed(self.con, force=True)
        self.assertEqual(core.get_customer(self.con, cid)["name"], "Keep")
        seed.seed(self.con, force=True)
        self.assertGreater(core.list_customers(self.con)[0]["id"], cid)
        self.assertEqual(len(core.list_ticket_parts(self.con, core.list_tickets(self.con, status="open")[-1]["id"])), 2)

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

    def test_price_write_waits_for_payment_and_respects_lock(self):
        tid = core.create_ticket(self.con, core.add_customer(self.con, "A"))
        core.set_status(self.con, tid, "closed")
        started = threading.Event()
        outcomes = []
        def change_price():
            con = db.connect(self.tmp.name)
            try:
                started.set()
                core.update_prices(con, tid, 100, 0)
                outcomes.append("changed")
            except core.RuleError:
                outcomes.append("locked")
            finally:
                con.close()
        with db.transaction(self.con):
            core.set_toggle(self.con, tid, "paid", 1)
            thread = threading.Thread(target=change_price)
            thread.start()
            self.assertTrue(started.wait(5))
        thread.join(timeout=10)
        self.assertEqual(outcomes, ["locked"])
        self.assertEqual(core.get_ticket(self.con, tid)["parts_cents"], 0)

    def test_sql_export_refuses_nul_without_replacing_backup(self):
        core.add_customer(self.con, "A", notes="before\0after")
        path = Path(self.tmp.name) / "backup.sql"
        path.write_text("previous")
        with self.assertRaisesRegex(ValueError, "zero byte"):
            export.export(self.con, path)
        self.assertEqual(path.read_text(), "previous")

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

    def test_cli_table_numbers_are_not_truncated(self):
        table = cli._table(["ID", "Qty"], [4, 6], [(10000, 1000000000)])
        self.assertIn("10000", table)
        self.assertIn("1000000000", table)


if __name__ == "__main__":
    unittest.main()
