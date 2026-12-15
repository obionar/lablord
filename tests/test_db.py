import sqlite3
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

from lablord import core, db, inventory
from helpers import Scratch

V1_SCHEMA = """
CREATE TABLE customers (
  id         INTEGER PRIMARY KEY,
  name       TEXT NOT NULL,
  phone      TEXT,
  mail       TEXT,
  location   TEXT,
  notes      TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE tickets (
  id             INTEGER PRIMARY KEY,
  customer_id    INTEGER REFERENCES customers(id) ON DELETE SET NULL,
  device_type    TEXT,
  brand          TEXT,
  model          TEXT,
  serial         TEXT,
  reported_issue TEXT,
  repair_report  TEXT,
  status         TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','closed')),
  picked_up      INTEGER NOT NULL DEFAULT 0 CHECK (picked_up IN (0,1)),
  paid           INTEGER NOT NULL DEFAULT 0 CHECK (paid IN (0,1)),
  repaired       INTEGER CHECK (repaired IN (0,1)),
  parts_cents    INTEGER NOT NULL DEFAULT 0,
  repair_cents   INTEGER NOT NULL DEFAULT 0,
  created_at     TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at     TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX idx_tickets_customer ON tickets(customer_id);
CREATE INDEX idx_tickets_status ON tickets(status);
"""


class Migration(Scratch):
    def create_v1(self):
        with closing(sqlite3.connect(self.root / db.FILENAME)) as con:
            con.executescript(V1_SCHEMA + """
                INSERT INTO customers (name) VALUES ('Ada');
                INSERT INTO tickets (customer_id, status, picked_up, paid, repaired, parts_cents)
                    VALUES (1, 'closed', 1, 0, NULL, 4500);
                INSERT INTO tickets (customer_id, status) VALUES (1, 'open');
                PRAGMA user_version=1;
            """)

    def test_v1_upgrade(self):
        self.create_v1()
        con = self.enterContext(closing(db.connect(self.root)))
        self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
        rows = con.execute(
            "SELECT closed, picked_up, paid, repaired, parts_cents FROM tickets ORDER BY id"
        ).fetchall()
        self.assertEqual(tuple(rows[0]), (1, 1, 0, 0, 4500))
        self.assertEqual(rows[1]["closed"], 0)

    def test_migrated_schema_matches_fresh(self):
        self.create_v1()
        migrated = self.enterContext(closing(db.connect(self.root)))
        fresh = self.enterContext(closing(db.connect(self.root / "fresh")))

        def schema_map(c):
            return {r[0]: r[1].replace('"', '') for r in c.execute(
                "SELECT name, sql FROM sqlite_master WHERE type IN ('table','index') AND sql IS NOT NULL")}

        self.assertEqual(schema_map(migrated), schema_map(fresh))

    def test_v2_upgrade(self):
        con = db.connect(self.root)
        con.execute("INSERT INTO customers (name) VALUES ('Ada')")
        con.execute("INSERT INTO tickets (customer_id, parts_cents) VALUES (1, 4500)")
        for table in ("ticket_photos", "ticket_parts", "components", "categories", "locations"):
            con.execute(f"DROP TABLE {table}")
        con.execute("PRAGMA user_version=2")
        con.commit()
        con.close()

        con = db.connect(self.root)
        self.addCleanup(con.close)
        self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
        self.assertEqual(con.execute("SELECT name FROM customers").fetchone()[0], "Ada")
        self.assertEqual(con.execute("SELECT parts_cents FROM tickets").fetchone()[0], 4500)
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"locations", "categories", "components", "ticket_parts"} <= tables)

    def test_failed_migration_rolls_back(self):
        self.create_v1()
        with patch.object(db, "MIGRATE_2_TO_3", "CREATE TABLE broken(;"):
            with self.assertRaises(sqlite3.OperationalError):
                db.connect(self.root)

        con = self.enterContext(closing(sqlite3.connect(self.root / db.FILENAME)))
        self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], 1)
        self.assertEqual(con.execute("SELECT status FROM tickets WHERE id=1").fetchone()[0], "closed")
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn("tickets_old", tables)
        self.assertNotIn("components", tables)

    def test_concurrent_first_connect(self):
        barrier = threading.Barrier(4)

        def open_db(_):
            barrier.wait(timeout=5)
            with closing(db.connect(self.root)) as con:
                return con.execute("PRAGMA user_version").fetchone()[0]

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(open_db, range(4))), [db.SCHEMA_VERSION] * 4)

    def test_private_permissions(self):
        root = self.root / "private"
        db.connect(root).close()
        self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((root / "lablord.db").stat().st_mode), 0o600)

    def test_v3_migration_preserves_data_and_never_reuses_ids(self):
        old = sqlite3.connect(self.root / db.FILENAME)
        old.executescript(db.SCHEMA.replace(" AUTOINCREMENT", ""))
        old.execute("PRAGMA user_version=3")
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
            self.con = db.connect(self.root)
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
