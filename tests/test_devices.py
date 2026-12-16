"""Synthetic coverage of the device catalogue and its intake paths."""
import sqlite3
from contextlib import closing

from helpers import Scratch, Store, WebCase
from lablord import backup, core, db


class Upgrade(Scratch):
    def test_device_migration_rolls_back_on_index_collision(self):
        path = self.root / db.FILENAME
        with closing(sqlite3.connect(path)) as con:
            con.executescript(db.SCHEMA + db.MIGRATE_4_TO_5 + db.MIGRATE_5_TO_6 + db.MIGRATE_6_TO_7)
            con.execute("CREATE INDEX device_path ON tickets(brand)")
            con.execute("INSERT INTO tickets(brand) VALUES ('Keep')")
            con.commit()
        with self.assertRaises(sqlite3.OperationalError):
            db.connect(self.root, create=False)
        with closing(sqlite3.connect(path)) as con:
            self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], 7)
            self.assertEqual(con.execute("SELECT brand FROM tickets").fetchone()[0], "Keep")
            self.assertFalse(con.execute("SELECT 1 FROM sqlite_master WHERE name='device_types'").fetchone())

    def test_existing_paths_are_backfilled_once_without_editing_tickets(self):
        with closing(sqlite3.connect(self.root / db.FILENAME)) as con:
            con.executescript(db.SCHEMA + db.MIGRATE_4_TO_5 + db.MIGRATE_5_TO_6 + db.MIGRATE_6_TO_7)
            con.executemany("INSERT INTO tickets(device_type, brand, model, serial) VALUES (?,?,?,?)", [
                ("Consoles", "Nintendo", "Switch 2", "007"),
                (" consoles ", " NINTENDO ", "Switch   2", "008"),
                ("Consoles", "Nintendo", "Switch", None),
                (None, None, None, "Serial-only"),
            ])
            con.commit()
            expected = con.execute("SELECT * FROM tickets ORDER BY id").fetchall()
            backup.create(con, self.root / "archive")
        backup.restore(self.root / "archive", self.demo)
        for _ in range(2):
            with closing(db.connect(self.demo, create=False)) as con:
                self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], 8)
                self.assertEqual([tuple(row) for row in con.execute("SELECT * FROM tickets ORDER BY id")], expected)
                self.assertEqual(con.execute("SELECT count(*) FROM record_history").fetchone()[0], 1)
                self.assertEqual(con.execute("SELECT count(*) FROM device_models").fetchone()[0], 2)
                self.assertEqual(con.execute("SELECT count(*) FROM ticket_devices").fetchone()[0], 3)
                self.assertEqual(con.execute("PRAGMA foreign_key_check").fetchall(), [])


class Catalogue(Store):
    def test_existing_model_is_reused_and_moving_a_visit_keeps_other_links(self):
        cid = core.add_customer(self.con, "Demo")
        first = core.create_ticket(self.con, cid, device_type="Smartphones", brand="Apple", model="iPhone 15")
        second = core.create_ticket(self.con, cid, device_type="SMARTPHONES", brand="apple", model=" iPhone  15 ")
        self.assertEqual(self.con.execute("SELECT count(*) FROM device_models").fetchone()[0], 1)
        mid = self.con.execute("SELECT id FROM device_models").fetchone()[0]
        self.assertEqual({row['id'] for row in core.list_tickets(self.con, model_id=mid)}, {first, second})
        core.edit_ticket(self.con, first, device_type="Tablets", model="iPad Air")
        self.assertEqual([row['id'] for row in core.list_tickets(self.con, model_id=mid)], [second])
        self.assertEqual(self.con.execute("SELECT count(*) FROM device_brands").fetchone()[0], 1)
        core.edit_ticket(self.con, second, device_type="", brand="", model="")
        self.assertFalse(core.list_tickets(self.con, model_id=mid))
        core.delete_ticket(self.con, first)
        self.assertEqual(self.con.execute("SELECT count(*) FROM ticket_devices").fetchone()[0], 0)
        self.assertEqual(self.con.execute("SELECT count(*) FROM device_models").fetchone()[0], 2)

    def test_failed_intake_does_not_add_options(self):
        with self.assertRaises(RuntimeError):
            with db.transaction(self.con):
                cid = core.add_customer(self.con, "Synthetic")
                core.create_ticket(self.con, cid, device_type="Audio", brand="Test", model="One")
                raise RuntimeError("cancel")
        for table in ("device_types", "device_brands", "device_models", "ticket_devices", "tickets", "customers"):
            self.assertEqual(self.con.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)

    def test_demo_and_seed_create_reusable_examples_without_inventing_tickets(self):
        from lablord import seed
        seed.import_demo(self.con)
        self.assertEqual(self.con.execute("SELECT count(*) FROM ticket_devices").fetchone()[0], 183)
        self.assertEqual(self.con.execute("SELECT count(*) FROM device_models WHERE model='Switch 2'").fetchone()[0], 1)
        switches = [row for row in self.cli_json("devices", "list", "--search", "switch") if row["model"] == "Switch"]
        self.assertEqual(len(switches), 1)
        self.assertEqual(switches[0]["device_type"], "Consoles")
        self.assertGreater(switches[0]["tickets"], 0)
        seed.seed(self.con, force=True)
        self.assertEqual(self.con.execute("SELECT count(*) FROM tickets").fetchone()[0], 6)
        self.assertEqual(self.con.execute("SELECT count(*) FROM device_models WHERE model='Switch 2'").fetchone()[0], 1)
        self.assertFalse(self.con.execute("PRAGMA foreign_key_check").fetchall())

    def test_find_path_from_cli_and_check_linked_ticket(self):
        cid = core.add_customer(self.con, "Demo")
        core.create_ticket(self.con, cid, device_type="Audio", brand="Brand", model="A-10")
        mid = self.cli_json("devices", "list", "--search", "10 aud")[0]["id"]
        self.assertIn("A-10", self.command("devices", "list"))
        self.assertEqual(self.cli_json("devices", "show", str(mid))["tickets"][0]["id"], 1)
        self.assertIn("No such device", self.command("devices", "show", "99", status=1))


class CatalogueWeb(WebCase):
    def test_device_page_lists_all_repairs_for_one_path_and_prefills_only_that_path(self):
        data = dict(customer=1, device_type="Consoles", brand="Nintendo", model="Switch 2", serial="0054-A")
        self.assertEqual(self.post("/tickets/new", data)[0], 303)
        self.assertEqual(self.post("/tickets/new", dict(data, serial="0055-B"))[0], 303)
        mid = self.cli_json("devices", "list", "--search", "switch 2")[0]["id"]
        url = f"/devices/{mid}"
        status, _, catalogue = self.get("/devices/")
        self.assertEqual(status, 200)
        self.assertIn('href="/devices/"', self.get("/")[2])
        self.assertIn(f'href="{url}"', catalogue)
        self.assertNotIn("0054-A", catalogue)
        detail = self.get(url)[2]
        for tid in (7, 8):
            self.assertIn(f'href="/tickets/{tid}"', detail)
            self.assertIn(f'href="{url}"', self.get(f"/tickets/{tid}")[2])
        self.assertNotIn('href="/tickets/1"', detail)
        self.assertIn(f'href="/tickets/new?device={mid}"', detail)
        new = self.get(f"/tickets/new?device={mid}")[2]
        self.assertIn('value="Switch 2"', new)
        self.assertNotIn("0055-B", new)
        self.assertEqual(self.get('/devices/99999')[0], 404)
        self.assertEqual(self.get('/tickets/new?device=99999')[0], 404)

    def test_live_filters_and_escaped_freetext(self):
        data = dict(device_type="Decks", brand="Lab & Co", model="<script>test</script>")
        self.post("/tickets/new", data)
        self.assertNotIn('Decks', self.get('/devices/')[2])
        self.post("/tickets/new", dict(data, customer=1))
        headers = {"HX-Request": "true", "HX-Target": "devices-results"}
        status, _, result = self.get('/devices/?q=test+lab', headers=headers)
        self.assertEqual(status, 200)
        self.assertNotIn('<html', result)
        self.assertIn('Lab &amp; Co', result)
        self.assertNotIn('<script>test', result)
        self.assertNotIn('Nintendo', result)
        result = self.get('/devices/?device_type=Smartphones&brand=Apple', headers=headers)[2]
        self.assertIn('iPhone 15', result)
        self.assertNotIn('iPad', result)
        self.assertNotIn('Samsung', result)
