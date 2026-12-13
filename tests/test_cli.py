import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout

from lablord import cli, db


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def run_cli(self, *argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(["--data-dir", self.tmp.name, *argv], default_data_dir=self.tmp.name)
        return code, buf.getvalue()

    def test_flow(self):
        self.assertEqual(self.run_cli("seed")[0], 0)
        code, out = self.run_cli("customers", "list", "--json")
        self.assertEqual(code, 0)
        self.assertGreaterEqual(len(json.loads(out)), 3)
        code, out = self.run_cli("tickets", "list", "--picked-up", "--unpaid", "--json")
        self.assertEqual(code, 0)
        self.assertGreaterEqual(len(json.loads(out)), 1)
        code, out = self.run_cli("stats", "--json")
        self.assertEqual(code, 0)
        self.assertIsNotNone(json.loads(out)["repair_rate"])

    def test_error_exit(self):
        self.run_cli("seed")
        self.assertEqual(self.run_cli("tickets", "show", "999")[0], 1)
        self.assertEqual(self.run_cli("tickets", "edit", "1", "--parts", "-5")[0], 1)

    def test_lock_via_cli(self):
        self.run_cli("seed")
        # seed ticket 3 is closed and paid -> prices locked
        self.assertEqual(self.run_cli("tickets", "edit", "3", "--parts", "1.00")[0], 1)

    def test_edit_lock_no_partial(self):
        self.run_cli("seed")
        code, _ = self.run_cli("tickets", "edit", "3", "--brand", "Changed", "--parts", "1.00")
        self.assertEqual(code, 1)
        _, out = self.run_cli("tickets", "show", "3", "--json")
        self.assertEqual(json.loads(out)["brand"], "Acme")

    def test_write_flow(self):
        self.assertEqual(self.run_cli("customers", "add", "--name", "Test", "--phone", "555")[0], 0)
        self.assertEqual(self.run_cli("tickets", "new", "--customer", "1", "--brand", "Acme")[0], 0)
        self.assertEqual(self.run_cli("tickets", "set", "1", "--status", "closed")[0], 0)
        self.assertEqual(self.run_cli("tickets", "edit", "1", "--parts", "1.00", "--repair", "2.00")[0], 0)
        self.assertEqual(self.run_cli("tickets", "set", "1", "--paid", "yes")[0], 0)
        self.assertEqual(self.run_cli("tickets", "set", "1", "--repaired", "yes")[0], 0)

        _, out = self.run_cli("tickets", "show", "1", "--json")
        t = json.loads(out)
        self.assertEqual((t["closed"], t["paid"], t["repaired"]), (1, 1, 1))
        self.assertEqual((t["parts_cents"], t["repair_cents"]), (100, 200))

        self.assertEqual(self.run_cli("customers", "edit", "1", "--mail", "x@example.test")[0], 0)
        _, out = self.run_cli("customers", "show", "1", "--json")
        self.assertEqual(json.loads(out)["customer"]["mail"], "x@example.test")

        self.assertEqual(self.run_cli("tickets", "delete", "1", "--yes")[0], 0)
        self.assertEqual(self.run_cli("customers", "delete", "1", "--yes")[0], 0)

    def test_repair_deletes_require_confirmation(self):
        self.run_cli("seed")
        self.assertEqual(self.run_cli("tickets", "delete", "1")[0], 1)
        self.assertEqual(self.run_cli("customers", "delete", "1", "--cascade")[0], 1)
        _, out = self.run_cli("tickets", "list", "--json")
        self.assertEqual(len(json.loads(out)), 6)
        self.assertEqual(self.run_cli("tickets", "delete", "1", "--yes")[0], 0)
        self.assertEqual(self.run_cli("customers", "delete", "1", "--cascade", "--yes")[0], 0)
        _, out = self.run_cli("tickets", "list", "--json")
        self.assertEqual(len(json.loads(out)), 4)

    def test_usage_exit(self):
        with self.assertRaises(SystemExit) as cm:
            cli.main(["--data-dir", self.tmp.name, "tickets", "set", "1"], default_data_dir=self.tmp.name)
        self.assertEqual(cm.exception.code, 2)

    def test_schema_version_error(self):
        self.run_cli("seed")
        con = db.connect(self.tmp.name)
        con.execute("PRAGMA user_version=99")
        con.commit()
        con.close()
        self.assertEqual(self.run_cli("stats")[0], 1)
        self.assertEqual(self.run_cli("serve", "--port", "8000")[0], 1)
