import sqlite3
import stat
import tempfile
import threading
import unittest
from pathlib import Path

from lablord import db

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


class Migration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_v1_to_v3(self):
        con = sqlite3.connect(Path(self.tmp.name) / "lablord.db")
        con.executescript(V1_SCHEMA)
        con.execute("INSERT INTO customers (name) VALUES ('Ada')")
        con.execute(
            "INSERT INTO tickets (customer_id, status, picked_up, paid, repaired, parts_cents) "
            "VALUES (1, 'closed', 1, 0, NULL, 4500)"
        )
        con.execute("INSERT INTO tickets (customer_id, status) VALUES (1, 'open')")
        con.execute("PRAGMA user_version=1")
        con.commit()
        con.close()

        con = db.connect(self.tmp.name)
        self.addCleanup(con.close)
        self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
        rows = con.execute(
            "SELECT closed, picked_up, paid, repaired, parts_cents FROM tickets ORDER BY id"
        ).fetchall()
        self.assertEqual(rows[0]["closed"], 1)
        self.assertEqual(rows[0]["picked_up"], 1)
        self.assertEqual(rows[0]["paid"], 0)
        self.assertEqual(rows[0]["repaired"], 0)
        self.assertEqual(rows[0]["parts_cents"], 4500)
        self.assertEqual(rows[1]["closed"], 0)
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn("tickets_old", tables)
        columns = {r[1] for r in con.execute("PRAGMA table_info(tickets)")}
        self.assertNotIn("status", columns)

    def test_migrated_schema_matches_fresh(self):
        old = Path(self.tmp.name) / "old"
        old.mkdir()
        con = sqlite3.connect(old / "lablord.db")
        con.executescript(V1_SCHEMA)
        con.execute("PRAGMA user_version=1")
        con.commit()
        con.close()

        migrated = db.connect(old)
        self.addCleanup(migrated.close)
        fresh = db.connect(Path(self.tmp.name) / "fresh")
        self.addCleanup(fresh.close)

        def schema_map(c):
            return {r[0]: r[1].replace('"', '') for r in c.execute(
                "SELECT name, sql FROM sqlite_master WHERE type IN ('table','index') AND sql IS NOT NULL")}

        self.assertEqual(schema_map(migrated), schema_map(fresh))

    def test_v2_to_v3(self):
        con = db.connect(self.tmp.name)
        con.execute("INSERT INTO customers (name) VALUES ('Ada')")
        con.execute("INSERT INTO tickets (customer_id, parts_cents) VALUES (1, 4500)")
        # Strip the v3 additions back to a genuine v2 database.
        for table in ("ticket_parts", "components", "categories", "locations"):
            con.execute(f"DROP TABLE {table}")
        con.execute("PRAGMA user_version=2")
        con.commit()
        con.close()

        con = db.connect(self.tmp.name)
        self.addCleanup(con.close)
        self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
        self.assertEqual(con.execute("SELECT name FROM customers").fetchone()[0], "Ada")
        self.assertEqual(con.execute("SELECT parts_cents FROM tickets").fetchone()[0], 4500)
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"locations", "categories", "components", "ticket_parts"} <= tables)

    def test_failed_migration_rolls_back(self):
        con = sqlite3.connect(Path(self.tmp.name) / "lablord.db")
        con.executescript(V1_SCHEMA)
        con.execute("INSERT INTO customers (name) VALUES ('Ada')")
        con.execute("INSERT INTO tickets (customer_id, status) VALUES (1, 'closed')")
        con.execute("PRAGMA user_version=1")
        con.commit()
        con.close()

        original = db._run_script
        calls = 0

        def fail_second_step(connection, script):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("migration failed")
            original(connection, script)

        db._run_script = fail_second_step
        try:
            with self.assertRaisesRegex(RuntimeError, "migration failed"):
                db.connect(self.tmp.name)
        finally:
            db._run_script = original

        con = sqlite3.connect(Path(self.tmp.name) / "lablord.db")
        self.addCleanup(con.close)
        self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], 1)
        self.assertEqual(con.execute("SELECT status FROM tickets").fetchone()[0], "closed")
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn("tickets_old", tables)
        self.assertNotIn("components", tables)

    def test_concurrent_first_connect(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        errors = []

        def open_db():
            try:
                con = db.connect(tmp.name)
                con.close()
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=open_db) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        con = db.connect(tmp.name)
        self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
        con.close()

    def test_private_permissions(self):
        root = Path(self.tmp.name) / "private"
        db.connect(root).close()
        self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((root / "lablord.db").stat().st_mode), 0o600)
