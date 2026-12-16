import io
from contextlib import chdir
from unittest import mock

from lablord import cli, core, db, inventory
from helpers import Scratch, Seeded


class Cli(Scratch):
    def test_blank_data_dir_cannot_select_or_reset_a_store(self):
        alternate = self.root / " alternate "
        self.assertEqual(self.run_cli("init")[0], 0)
        self.assertEqual(self.run_cli("customers", "add", "--name", "Keep me")[0], 0)
        self.assertEqual(self.run_cli("--data-dir", str(alternate), "init")[0], 0)
        paths = [store / db.FILENAME for store in (self.live, alternate)]
        before = [path.read_bytes() for path in paths]

        with chdir(self.root):
            for option in (("--data-dir", ""), ("--data-dir=",), ("--data-dir", " \t")):
                for command in (("customers", "add", "--name", "Wrong shop"), ("init", "--force", "--yes")):
                    with self.subTest(option=option, command=command):
                        with self.assertRaises(SystemExit) as error:
                            self.run_cli(*option, *command)
                        self.assertEqual(error.exception.code, 2)
        self.assertEqual(set(self.root.iterdir()), {self.live, alternate})
        self.assertEqual([path.read_bytes() for path in paths], before)

    def test_missing_store_is_not_created_by_stats(self):
        self.command("stats", "--json", status=1)
        self.assertFalse((self.root / db.FILENAME).exists())

    def test_seed_requires_explicit_overwrite(self):
        self.command("seed")
        self.assertIn("not empty", self.command("seed", status=1))
        with mock.patch("sys.stdin", io.StringIO()):
            self.assertIn("--yes", self.command("seed", "--force", status=1))
        self.command("seed", "--force", "--yes")

    def test_future_database_is_rejected(self):
        self.command("init")
        con = db.connect(self.root)
        con.execute("PRAGMA user_version=99")
        con.close()
        with self.assertRaises(RuntimeError):
            db.connect(self.root)
        for args in (("stats",), ("parts", "list"), ("serve",)):
            with self.subTest(args=args), mock.patch("lablord.web.app.run") as run:
                self.command(*args, status=1)
                run.assert_not_called()

    def test_incomplete_commands_report_usage_errors(self):
        for args in (("tickets", "set", "1"), ("parts", "adjust", "1")):
            with self.subTest(args=args), self.assertRaises(SystemExit) as error:
                self.command(*args)
            self.assertEqual(error.exception.code, 2)

    def test_cli_table_numbers_are_not_truncated(self):
        table = cli._table(["ID", "Qty"], [4, 6], [(10000, 1000000000)])
        self.assertIn("10000", table)
        self.assertIn("1000000000", table)

    def test_intake_prices_and_payment(self):
        self.command("init")
        cid = self.cli_json("customers", "add", "--name", "Bench Customer")["id"]
        tid = str(self.cli_json("tickets", "new", "--customer", str(cid), "--issue=Powers off — intermittently")["id"])
        self.command("tickets", "edit", tid, "--parts", "1.00", "--repair", "2.05")
        for field, value in (("--status", "closed"), ("--paid", "yes"), ("--repaired", "yes")):
            self.command("tickets", "set", tid, field, value)
        t = self.cli_json("tickets", "show", tid)
        self.assertEqual((t["customer_id"], t["reported_issue"]), (cid, "Powers off — intermittently"))
        self.assertEqual((t["closed"], t["paid"], t["repaired"]), (1, 1, 1))
        self.assertEqual((t["parts_cents"], t["repair_cents"]), (100, 205))


class Repairs(Seeded):
    def test_awaiting_pickup_excludes_open_and_collected_tickets(self):
        expected = [t["id"] for t in self.cli_json("tickets", "list") if t["closed"] and not t["picked_up"]]
        self.assertTrue(expected)
        self.assertEqual([t["id"] for t in self.cli_json("tickets", "list", "--awaiting-pickup")], expected)

    def test_rejected_edits_are_atomic(self):
        self.command("tickets", "edit", "1", status=1)
        self.command("tickets", "edit", "1", "--parts", "-5", status=1)
        self.command("tickets", "edit", "3", "--brand", "Changed", "--parts", "1.00", status=1)
        self.assertEqual(self.cli_json("tickets", "show", "3")["brand"], "Acme")

    def test_deletes_require_confirmation(self):
        with mock.patch("sys.stdin", io.StringIO()):
            for args in (("tickets", "delete", "1"), ("customers", "delete", "1", "--cascade"),
                         ("parts", "delete", "1")):
                self.assertIn("--yes", self.command(*args, status=1))
        self.assertEqual(len(core.list_tickets(self.con)), 6)
        self.assertEqual(inventory.get_component(self.con, 1)["quantity"], 240)
        ticket = self.cli_json("tickets", "show", "1")
        self.command("tickets", "delete", "1", "--yes", "--expected-revision", ticket["delete_revision"])
        customer = self.cli_json("customers", "show", "1")
        self.command("customers", "delete", "1", "--cascade", "--yes", "--expected-revision", customer["delete_revision"])
        self.assertEqual(len(core.list_tickets(self.con)), 4)

    def test_cascade_requires_current_snapshot(self):
        snapshot = self.cli_json("customers", "show", "1")["cascade_snapshot"]
        self.command("tickets", "new", "--customer", "1")
        args = ("customers", "delete", "1", "--cascade", "--yes", "--expected-cascade")
        self.command(*args, snapshot, status=1)
        refreshed = self.cli_json("customers", "show", "1")
        self.assertEqual(len(refreshed["tickets"]), 3)
        self.command(*args, refreshed["cascade_snapshot"])

    def test_customer_cascade_refuses_new_ticket_added_after_confirmation(self):
        def concurrent_intake(*args):
            core.create_ticket(self.con, 1, model="New intake")
            return True

        with mock.patch.object(cli, "_confirm", concurrent_intake):
            self.command("customers", "delete", "1", "--cascade", status=1)
        self.assertEqual(len(core.list_tickets(self.con, customer_id=1)), 3)

    def test_ticket_delete_refuses_status_change_during_confirmation(self):
        balance = inventory.get_component(self.con, 2)["quantity"]

        def close_during_prompt(label, *args):
            self.assertIn("parts used return to stock", label)
            core.set_status(self.con, 1, "closed")
            return True

        with mock.patch.object(cli, "_confirm", close_during_prompt):
            self.command("tickets", "delete", "1", status=1)
        self.assertEqual(core.get_ticket(self.con, 1)["closed"], 1)
        self.assertEqual(inventory.get_component(self.con, 2)["quantity"], balance)

    def test_ticket_parts_adjust_stock_and_reject_stale_or_impossible_quantities(self):
        args = ("tickets", "parts", "set-qty", "1", "--part", "2")
        for qty, expected, status, saved in ((4, 2, 0, 4), (3, 2, 1, 4), (181, 4, 1, 4), (1, 4, 0, 1)):
            with self.subTest(qty=qty):
                self.command(*args, "--qty", str(qty), "--expected-qty", str(expected), status=status)
                lines = self.cli_json("tickets", "parts", "list", "1")
                self.assertEqual([p["quantity"] for p in lines if p["component_id"] == 2], [saved])
                self.assertEqual(inventory.get_component(self.con, 2)["quantity"], 180 - saved)
        self.command("tickets", "parts", "remove", "1", "--part", "2")
        self.assertEqual(inventory.get_component(self.con, 2)["quantity"], 180)
        self.assertIn("locked", self.command("tickets", "parts", "add", "3", "--part", "3", status=1))


class Inventory(Seeded):
    def test_add_search_edit_adjust_delete(self):
        self.command("categories", "add", "--name", "Sensors")
        self.command("parts", "add", "--name", "Test sensor", "--category", "Sensors", "--qty", "5")
        part, = self.cli_json("parts", "list", "--search", "sensor", "--category", "Sensors")
        pid = str(part["id"])
        self.command("parts", "edit", pid, "--value", "2 kΩ")
        self.assertIn("5 -> 3", self.command("parts", "adjust", pid, "-2"))
        self.command("parts", "adjust", pid, "-4", status=1)
        changed = self.cli_json("parts", "show", pid)
        self.assertEqual((changed["quantity"], changed["value"]), (3, "2 kΩ"))
        self.command("parts", "delete", pid, "--yes", "--expected-revision", changed["delete_revision"])
        self.command("parts", "show", pid, status=1)

    def test_out_of_range_numbers_are_user_errors(self):
        huge = "9" * 30
        self.command("parts", "show", huge, status=1)
        self.command("parts", "add", "--name", "Huge", "--qty", huge, status=1)
        self.command("parts", "adjust", "1", huge, status=1)
        self.assertEqual(inventory.get_component(self.con, 1)["quantity"], 240)
