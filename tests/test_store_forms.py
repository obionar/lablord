"""An authenticated draft belongs to the store which rendered it."""
from contextlib import closing
import re
import sqlite3

from helpers import WebCase
from lablord import backup, core, db, inventory


def controls(page):
    return dict(re.findall(r'name="(_store|report_snapshot|state_snapshot|prices_snapshot)" value="([^"]*)"', page))


class StoreForms(WebCase):
    def test_old_draft_refused_after_restore_and_login_with_reused_repair_id(self):
        backup.create(self.con, self.root / "archive")
        tid = core.create_ticket(self.con, 1, model="Original")
        path = f"/tickets/{tid}"
        fields = controls(self.get(path)[2])
        dest = self.root / "recovered"
        backup.restore(self.root / "archive", dest)
        client = self.new_client(dest)
        with closing(db.connect(dest, create=False)) as con:
            self.assertEqual(core.create_ticket(con, 1, model="Replacement"), tid)
            before = dict(core.get_ticket(con, tid))
            qty = inventory.get_component(con, 3)["quantity"]
            for url, form in ((path, dict(action="report", repair_report="Old note")),
                              (path, dict(action="status", state="waiting")),
                              ("/parts/3/adjust", dict(delta="-1")),
                              ("/customers/new", dict(name="Old draft")),
                              (path + "/photos", dict(action="delete", photo="1"))):
                with self.subTest(path=url, action=form.get("action")):
                    status, headers, body = client.post(url, dict(fields, **form))
                    self.assertEqual(status, 409)
                    self.assertEqual(headers.get("x-store-changed"), "1")
                    self.assertIn("Store changed", body)
            self.assertEqual(dict(core.get_ticket(con, tid)), before)
            self.assertEqual(inventory.get_component(con, 3)["quantity"], qty)
            self.assertNotEqual(fields.get("_store"), client.get("/session")[1].get("x-store"))
            fresh = controls(client.get(path)[2])
            self.assertEqual(client.post(path, dict(fresh, action="report", repair_report="New note"))[0], 303)
            self.assertEqual(core.get_ticket(con, tid)["repair_report"], "New note")

    def test_repeated_sql_restore_rejects_drafts_for_reused_repair_id(self):
        # A deleted high-water ID distinguishes sqlite_sequence from max(id).
        deleted = core.create_ticket(self.con, 1)
        core.delete_ticket(self.con, deleted)
        out = self.root / "shop.sql"
        self.command("export", "--out", str(out))
        sql = out.read_text(encoding="utf-8")
        generation = db.store_generation(self.con)
        self.assertTrue(generation)
        tid = core.create_ticket(self.con, 1, model="Original")
        self.assertGreater(tid, deleted)
        path = f"/tickets/{tid}"
        fields = controls(self.get(path)[2])
        for name in ("first", "second"):
            dest = self.root / name
            dest.mkdir()
            with closing(sqlite3.connect(dest / db.FILENAME)) as raw:
                raw.executescript(sql)
                self.assertEqual(raw.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
                self.assertEqual(raw.execute("PRAGMA foreign_key_check").fetchall(), [])
                with self.subTest(restore=name, check="generation"):
                    self.assertNotEqual(db.store_generation(raw), generation)
            with closing(db.connect(dest, create=False)) as con:
                self.assertEqual(core.create_ticket(con, 1, model=name), tid)
                client = self.new_client(dest)
                previous, fields = fields, controls(client.get(path)[2])
                with self.subTest(restore=name, check="draft"):
                    status, headers, _ = client.post(path, dict(previous, action="report", repair_report="Old note"))
                    self.assertEqual(status, 409)
                    self.assertEqual(headers.get("x-store-changed"), "1")
                    self.assertNotEqual(client.store, previous["_store"])
                    self.assertIsNone(core.get_ticket(con, tid)["repair_report"])

    def test_legacy_dump_with_copied_generation_is_not_a_same_file_restart(self):
        # Old SQL exports included the source identity verbatim.
        dest = self.root / "legacy"
        dest.mkdir()
        with closing(sqlite3.connect(dest / db.FILENAME)) as raw:
            raw.executescript("\n".join(self.con.iterdump()))
            raw.execute(f"PRAGMA user_version={db.SCHEMA_VERSION}")
            self.assertEqual(db.store_generation(raw), db.store_generation(self.con))
        tid = core.create_ticket(self.con, 1, model="Original")
        path = f"/tickets/{tid}"
        form = dict(controls(self.get(path)[2]), action="report", repair_report="Original note")
        with closing(db.connect(dest, create=False)) as con:
            self.assertEqual(core.create_ticket(con, 1, model="Replacement"), tid)
            self.assertEqual(self.new_client(dest).post(path, form)[0], 409)
            self.assertIsNone(core.get_ticket(con, tid)["repair_report"])
        self.assertEqual(self.new_client(self.root).post(path, form)[0], 303)
        self.assertEqual(core.get_ticket(self.con, tid)["repair_report"], "Original note")

    def test_require_one_generation_even_for_older_forms(self):
        del self.client.store
        self.assertEqual(self.post("/customers/new", {"name": "Expired"})[0], 409)
        fresh = controls(self.get("/customers/new")[2])
        self.assertEqual(self.post("/customers/new", dict(fresh, name="Current"))[0], 303)

    def test_seed_between_validation_and_write_is_detected(self):
        with closing(db.connect(self.root, create=False)) as writer:
            writer.form_generation = db.store_generation(writer)
            with db.transaction(self.con):
                db.renew_generation(self.con)
            with self.assertRaises(db.StoreChanged):
                core.add_customer(writer, "Stale")
            self.assertFalse(writer.in_transaction)
