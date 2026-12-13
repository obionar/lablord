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

    def test_sql_restores(self):
        out = Path(self.tmp.name) / "x.sql"
        export.export(self.con, str(out))
        restored = Path(self.tmp.name) / "restored"
        restored.mkdir()
        con = sqlite3.connect(restored / "lablord.db")
        con.executescript(out.read_text())
        con.close()
        con = db.connect(restored)
        self.addCleanup(con.close)
        self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM customers").fetchone()[0], 4)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM tickets").fetchone()[0], 6)

    def test_failed_export_keeps_old_file(self):
        out = Path(self.tmp.name) / "x.json"
        out.write_text("old")
        original = export.os.replace

        def fail(*args, **kwargs):
            raise OSError("boom")

        export.os.replace = fail
        try:
            with self.assertRaises(OSError):
                export.export(self.con, str(out))
        finally:
            export.os.replace = original
        self.assertEqual(out.read_text(), "old")
        self.assertFalse(list(Path(self.tmp.name).glob(".x.json.*.tmp")))

    def test_stdout(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            export.export(self.con, None)
        self.assertEqual(len(json.loads(buf.getvalue())["tickets"]), 6)
