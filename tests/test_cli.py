import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from lablord import cli, db


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def run_cli(self, *argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(["--data-dir", self.tmp.name, *argv], default_data_dir=Path(self.tmp.name) / "shop")
        return code, buf.getvalue()

    def test_missing_store_is_not_created_by_stats(self):
        self.assertEqual(self.run_cli("stats", "--json")[0], 1)
        self.assertFalse((Path(self.tmp.name) / db.FILENAME).exists())

    def test_create_commands_return_json_ids(self):
        self.run_cli("init")
        code, out = self.run_cli("customers", "add", "--name", "Bench Customer", "--json")
        self.assertEqual(code, 0)
        cid = json.loads(out)["id"]
        code, out = self.run_cli("tickets", "new", "--customer", str(cid),
                                 "--issue=Powers off — intermittently", "--json")
        self.assertEqual(code, 0)
        tid = json.loads(out)["id"]
        code, out = self.run_cli("tickets", "show", str(tid), "--json")
        self.assertEqual(code, 0)
        ticket = json.loads(out)
        self.assertEqual((ticket["customer_id"], ticket["reported_issue"]),
                         (cid, "Powers off — intermittently"))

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

    def test_awaiting_pickup_excludes_open_and_picked_up_tickets(self):
        self.run_cli("seed")
        _, out = self.run_cli("tickets", "list", "--json")
        expected = [t["id"] for t in json.loads(out) if t["closed"] and not t["picked_up"]]
        self.assertTrue(expected)
        code, out = self.run_cli("tickets", "list", "--awaiting-pickup", "--json")
        self.assertEqual(code, 0)
        self.assertEqual([t["id"] for t in json.loads(out)], expected)

    def test_error_exit(self):
        self.run_cli("seed")
        self.assertEqual(self.run_cli("tickets", "show", "999")[0], 1)
        self.assertEqual(self.run_cli("tickets", "edit", "1", "--parts", "-5")[0], 1)

    def test_ticket_edit_without_fields_fails(self):
        self.run_cli("seed")
        for tid in ("1", "999"):
            code, out = self.run_cli("tickets", "edit", tid)
            self.assertEqual((code, out), (1, ""))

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
        self.assertEqual(self.run_cli("init")[0], 0)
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

    def test_customer_cascade_refuses_new_ticket_added_after_confirmation(self):
        from unittest.mock import patch

        from lablord import core

        self.run_cli("seed")

        def concurrent_intake(*args):
            with db.transaction(other):
                core.create_ticket(other, 1, model="New intake")
            return True

        other = db.connect(self.tmp.name)
        self.addCleanup(other.close)
        with patch.object(cli, "_confirm", side_effect=concurrent_intake):
            self.assertEqual(self.run_cli("customers", "delete", "1", "--cascade")[0], 1)
        self.assertEqual(len(core.list_tickets(other, customer_id=1)), 3)
        self.assertEqual(core.get_customer(other, 1)["id"], 1)

    def test_ticket_delete_refuses_status_change_during_confirmation(self):
        from unittest.mock import patch
        from lablord import core, inventory

        self.run_cli("seed")
        other = db.connect(self.tmp.name)
        self.addCleanup(other.close)
        balance = inventory.get_component(other, 2)["quantity"]

        def close_during_prompt(label, *args):
            core.set_status(other, 1, "closed")
            return True

        with patch.object(cli, "_confirm", side_effect=close_during_prompt) as confirm:
            self.assertEqual(self.run_cli("tickets", "delete", "1")[0], 1)
        self.assertIn("parts used return to stock", confirm.call_args.args[0])
        self.assertEqual(core.get_ticket(other, 1)["closed"], 1)
        self.assertEqual(inventory.get_component(other, 2)["quantity"], balance)

    def test_customer_cascade_with_expected_snapshot_refuses_stale_agent_confirmation(self):
        self.run_cli("seed")
        _, out = self.run_cli("customers", "show", "1", "--json")
        snapshot = json.loads(out)["cascade_snapshot"]
        self.assertEqual(self.run_cli("tickets", "new", "--customer", "1")[0], 0)
        args = ("customers", "delete", "1", "--cascade", "--yes", "--expected-cascade")
        self.assertEqual(self.run_cli(*args, snapshot)[0], 1)
        _, out = self.run_cli("customers", "show", "1", "--json")
        refreshed = json.loads(out)
        self.assertEqual(len(refreshed["tickets"]), 3)
        self.assertEqual(self.run_cli(*args, refreshed["cascade_snapshot"])[0], 0)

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
