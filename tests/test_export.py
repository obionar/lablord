import io
import json
import sqlite3
import stat
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from lablord import db, export, seed


class Export(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.con = db.connect(self.tmp.name)
        seed.seed(self.con)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.con.close)

    def test_json_file(self):
        out = Path(self.tmp.name) / "x.json"
        export.export(self.con, str(out))
        data = json.loads(out.read_text())
        self.assertEqual(len(data["customers"]), 4)
        self.assertEqual(len(data["tickets"]), 6)
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)

    def test_json_covers_every_table(self):
        out = Path(self.tmp.name) / "x.json"
        export.export(self.con, str(out))
        tables = {r[0] for r in self.con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        self.assertLessEqual(tables, set(json.loads(out.read_text())))

    def test_sql_file(self):
        out = Path(self.tmp.name) / "x.sql"
        export.export(self.con, str(out))
        self.assertIn("CREATE TABLE", out.read_text())

    def add_photo_metadata(self):
        with db.transaction(self.con):
            self.con.execute("""INSERT INTO ticket_photos
                (ticket_id, stage, caption, uploaded_at, storage_key, mime, size_bytes, sha256)
                VALUES (1, 'intake', 'board', datetime('now'), ?, 'image/png', 123, ?)""",
                ("a" * 32, "b" * 64))

    def test_photo_metadata_without_files(self):
        self.add_photo_metadata()
        out = Path(self.tmp.name) / "photos.json"
        export.export(self.con, out)
        row = self.con.execute("SELECT * FROM ticket_photos").fetchone()
        self.assertEqual(json.loads(out.read_text())["ticket_photos"], [dict(row)])

    def test_sql_restores(self):
        self.add_photo_metadata()
        out = Path(self.tmp.name) / "x.sql"
        export.export(self.con, str(out))
        text = out.read_text()
        transaction, _, _ = text.rpartition("COMMIT;")
        self.assertIn(f"PRAGMA user_version={db.SCHEMA_VERSION};", transaction)
        for enabled in (0, 1):
            with self.subTest(foreign_keys=enabled):
                con = sqlite3.connect(":memory:")
                self.addCleanup(con.close)
                con.execute(f"PRAGMA foreign_keys={enabled}")
                con.executescript(text)
                self.assertEqual(con.execute("PRAGMA foreign_keys").fetchone()[0], 1)
                self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
                self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(con.execute("PRAGMA foreign_key_check").fetchall(), [])
                for table, order in export.TABLES:
                    sql = f"SELECT * FROM {table} ORDER BY {order}"
                    self.assertEqual(con.execute(sql).fetchall(), [tuple(row) for row in self.con.execute(sql)])

    def test_export_refuses_an_existing_output(self):
        out = Path(self.tmp.name) / "x.json"
        out.write_text("old")
        with self.assertRaises(FileExistsError):
            export.export(self.con, str(out))
        self.assertEqual(out.read_text(), "old")
        self.assertFalse(list(Path(self.tmp.name).glob(".x.json.*.tmp")))

    def test_stdout(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            export.export(self.con, None)
        self.assertEqual(len(json.loads(buf.getvalue())["tickets"]), 6)
