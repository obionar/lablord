import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout

from lablord import cli, core, db, seed


class PhotoConfirmations(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = root.name
        self.con = db.connect(self.root)
        self.addCleanup(self.con.close)
        seed.seed(self.con)
        self.attach("a")

    def attach(self, key):
        self.con.execute("INSERT INTO ticket_photos(ticket_id,stage,storage_key,mime,size_bytes,sha256) "
                         "VALUES (1,'intake',?,'image/png',1,?)", (key * 32, key * 64))
        self.con.commit()

    def command(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            status = cli.main(["--data-dir", self.root, *args])
        return status, output.getvalue()

    def test_cascade_rejects_direct_photo_row_replacement(self):
        _, before = core.customer_cascade_scope(self.con, 1)
        self.con.execute("DELETE FROM ticket_photos")
        self.attach("b")
        with self.assertRaises(core.RuleError):
            core.delete_customer(self.con, 1, cascade=True, expected_cascade=before)
        self.assertEqual(core.get_ticket(self.con, 1)["customer_id"], 1)

    def test_cli_requires_review_and_rejects_stale_photo(self):
        args = ("tickets", "delete", "1", "--yes")
        self.assertEqual(self.command(*args)[0], 1)
        info = json.loads(self.command("tickets", "show", "1", "--json")[1])
        self.assertEqual(info["photo_count"], 1)
        self.con.execute("UPDATE ticket_photos SET caption='changed'")
        self.con.commit()
        current = json.loads(self.command("tickets", "show", "1", "--json")[1])
        args += ("--expected-revision", current["delete_revision"])
        self.assertEqual(self.command(*args, "--expected-photos", info["photo_snapshot"])[0], 1)
        self.assertEqual(self.command(*args, "--expected-photos", current["photo_snapshot"])[0], 0)
        self.assertEqual(self.con.execute("SELECT count(*) FROM ticket_photos").fetchone()[0], 0)

    def test_reseed_refuses_photos(self):
        with self.assertRaises(core.RuleError):
            seed.seed(self.con, force=True)
        self.assertEqual(self.con.execute("SELECT count(*) FROM ticket_photos").fetchone()[0], 1)

    def test_customer_unlink_preserves_photos_after_review(self):
        details = json.loads(self.command("customers", "show", "1", "--json")[1])
        self.assertEqual(details["photo_count"], 1)
        args = ("customers", "delete", "1", "--yes")
        self.assertEqual(self.command(*args)[0], 1)
        self.assertEqual(self.command(*args, "--expected-cascade", details["cascade_snapshot"])[0], 0)
        self.assertIsNone(core.get_ticket(self.con, 1)["customer_id"])
        self.assertEqual(core.ticket_photo_scope(self.con, 1)[0], 1)

    def test_ticket_handler_photo_intake_redirect(self):
        from lablord.web import tickets
        result = tickets.act_ticket_create(self.con, None, {"customer": "1", "add_photos": "1"}, False)
        self.assertRegex(result.headers["Location"], r"^/tickets/[0-9]+/photos")

    def test_backup_and_restore_cli(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "backup"
            restored = Path(tmp) / "restored"
            self.con.execute("DELETE FROM ticket_photos")
            self.con.commit()
            self.assertEqual(self.command("backup", str(dest))[0], 0)
            self.assertEqual(self.command("restore", str(dest), "--to", str(restored))[0], 0)
            self.assertTrue((restored / db.FILENAME).is_file())
            self.assertEqual(self.command("restore", str(dest), "--to", self.root)[0], 1)
