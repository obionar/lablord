import io
import json
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout

from lablord import cli, core, db, seed
from lablord import inventory as inv
from lablord.web import app as web
from test_inventory_web import Client


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.con = db.connect(self.tmp.name)
        seed.seed(self.con)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.con.close)

    def line(self, tid, pid):
        rows = [r for r in core.list_ticket_parts(self.con, tid) if r["component_id"] == pid]
        return rows[0] if rows else None

    def stock(self, pid):
        return inv.get_component(self.con, pid)["quantity"]


class CoreRules(Base):
    def test_seed_lines_on_open_ticket(self):
        self.assertEqual(self.line(1, 2)["quantity"], 2)
        self.assertEqual(self.stock(2), 178)

    def test_add_consumes_and_list(self):
        core.add_ticket_part(self.con, 1, 3, 5)
        self.assertEqual(self.stock(3), 90)
        line = self.line(1, 3)
        self.assertEqual(line["quantity"], 5)
        self.assertEqual(line["name"], "100 Ω resistor")

    def test_duplicate_add_increments(self):
        core.add_ticket_part(self.con, 1, 3, 2)
        core.add_ticket_part(self.con, 1, 3, 3)
        self.assertEqual(self.line(1, 3)["quantity"], 5)
        self.assertEqual(self.stock(3), 90)

    def test_remove_restores(self):
        core.add_ticket_part(self.con, 1, 3, 5)
        core.remove_ticket_part(self.con, 1, 3)
        self.assertIsNone(self.line(1, 3))
        self.assertEqual(self.stock(3), 95)

    def test_insufficient_stock_is_atomic(self):
        with self.assertRaises(inv.ValidationError):
            core.add_ticket_part(self.con, 1, 4, 1)  # out of stock
        with self.assertRaises(inv.ValidationError):
            core.add_ticket_part(self.con, 1, 5, 16)  # only 15 in stock
        self.assertIsNone(self.line(1, 4))
        self.assertIsNone(self.line(1, 5))
        self.assertEqual(self.stock(5), 15)

    def test_locked_closed_paid(self):
        with self.assertRaises(core.RuleError):
            core.add_ticket_part(self.con, 3, 3, 1)
        with self.assertRaises(core.RuleError):
            core.remove_ticket_part(self.con, 3, 3)
        core.set_status(self.con, 3, "open")
        core.add_ticket_part(self.con, 3, 3, 1)
        self.assertEqual(self.line(3, 3)["quantity"], 1)

    def test_closed_unpaid_editable(self):
        core.add_ticket_part(self.con, 2, 3, 1)
        self.assertEqual(self.line(2, 3)["quantity"], 1)

    def test_delete_open_ticket_restores(self):
        core.add_ticket_part(self.con, 1, 3, 5)
        core.delete_ticket(self.con, 1)
        self.assertEqual(self.stock(3), 95)
        self.assertEqual(self.stock(2), 180)  # seed lines returned too
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM ticket_parts WHERE ticket_id=1").fetchone()[0], 0)

    def test_delete_closed_ticket_keeps_consumed(self):
        core.add_ticket_part(self.con, 2, 3, 5)
        core.delete_ticket(self.con, 2)
        self.assertEqual(self.stock(3), 90)

    def test_customer_cascade_per_ticket_state(self):
        core.add_ticket_part(self.con, 4, 3, 5)  # customer 1: ticket 1 open, ticket 4 closed
        core.delete_customer(self.con, 1, cascade=True)
        self.assertEqual(self.stock(2), 180)  # open ticket 1 restored
        self.assertEqual(self.stock(3), 90)   # closed ticket 4 stays consumed

    def test_part_delete_restrict_names_count(self):
        with self.assertRaises(inv.ValidationError) as cm:
            inv.delete_component(self.con, 2)
        self.assertIn("1 ticket(s)", str(cm.exception))
        core.remove_ticket_part(self.con, 1, 2)
        inv.delete_component(self.con, 2)
        with self.assertRaises(inv.NotFound):
            inv.get_component(self.con, 2)

    def test_qty_validation(self):
        for bad in (0, -1, "1.5", "x"):
            with self.assertRaises(inv.ValidationError):
                core.add_ticket_part(self.con, 1, 3, bad)
        with self.assertRaises(inv.ValidationError):
            core.add_ticket_part(self.con, 1, 3, inv.MAX_QUANTITY + 1)

    def test_line_quantity_cap(self):
        pid = inv.create_component(self.con, "Bulk", quantity=inv.MAX_QUANTITY)
        core.add_ticket_part(self.con, 1, pid, inv.MAX_QUANTITY - 1)
        with self.assertRaises(inv.ValidationError):
            core.add_ticket_part(self.con, 1, pid, 2)
        self.assertEqual(self.line(1, pid)["quantity"], inv.MAX_QUANTITY - 1)

    def test_parts_touch_ticket_timestamp(self):
        self.con.execute("UPDATE tickets SET updated_at='2000-01-01 00:00:00' WHERE id=1")
        self.con.commit()
        core.add_ticket_part(self.con, 1, 3, 1)
        self.assertNotEqual(core.get_ticket(self.con, 1)["updated_at"], "2000-01-01 00:00:00")
        self.con.execute("UPDATE tickets SET updated_at='2000-01-01 00:00:00' WHERE id=1")
        self.con.commit()
        core.remove_ticket_part(self.con, 1, 3)
        self.assertNotEqual(core.get_ticket(self.con, 1)["updated_at"], "2000-01-01 00:00:00")

    def test_concurrent_remove_restores_once(self):
        barrier = threading.Barrier(2)
        outcomes = []

        def remove():
            con = db.connect(self.tmp.name)
            try:
                barrier.wait(timeout=5)
                core.remove_ticket_part(con, 1, 2)
                outcomes.append("removed")
            except Exception as e:
                outcomes.append(e)
            finally:
                con.close()

        threads = [threading.Thread(target=remove) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(sum(result == "removed" for result in outcomes), 1, outcomes)
        self.assertEqual(sum(isinstance(result, inv.NotFound) for result in outcomes), 1, outcomes)
        self.assertEqual(self.stock(2), 180)

    def test_rejected_removal_does_not_change_parent_transaction(self):
        with db.transaction(self.con):
            with self.assertRaisesRegex(core.RuleError, "Parts on this repair changed"):
                core.remove_ticket_part(self.con, 1, 2, expected_qty=1)
        self.assertEqual(self.stock(2), 178)
        self.assertEqual(self.line(1, 2)["quantity"], 2)

    def test_unknown_part_and_ticket(self):
        with self.assertRaises(inv.NotFound):
            core.add_ticket_part(self.con, 1, 999, 1)
        with self.assertRaises(core.RuleError):
            core.add_ticket_part(self.con, 999, 3, 1)
        with self.assertRaises(inv.NotFound):
            core.remove_ticket_part(self.con, 1, 999)


class Cli(Base):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--data-dir", self.tmp.name, *argv], default_data_dir=self.tmp.name)
        return code, out.getvalue(), err.getvalue()

    def test_parts_verbs(self):
        code, out, _ = self.run_cli("tickets", "parts", "list", "1", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(out)), 2)
        self.assertEqual(self.run_cli("tickets", "parts", "add", "1", "--part", "3", "--qty", "4")[0], 0)
        self.assertEqual(self.stock(3), 91)
        self.assertEqual(self.run_cli("tickets", "parts", "remove", "1", "--part", "3")[0], 0)
        self.assertEqual(self.stock(3), 95)

    def test_set_quantity_updates_stock_by_delta_and_preserves_line_on_failure(self):
        def set_qty(qty, expected):
            return self.run_cli("tickets", "parts", "set-qty", "1", "--part", "2",
                                "--qty", str(qty), "--expected-qty", str(expected))

        self.assertEqual(set_qty(4, 2)[0], 0)
        self.assertEqual((self.line(1, 2)["quantity"], self.stock(2)), (4, 176))
        self.assertEqual(set_qty(3, 2)[0], 1)
        self.assertEqual(set_qty(181, 4)[0], 1)
        self.assertEqual((self.line(1, 2)["quantity"], self.stock(2)), (4, 176))
        self.assertEqual(set_qty(1, 4)[0], 0)
        self.assertEqual((self.line(1, 2)["quantity"], self.stock(2)), (1, 179))

    def test_locked_and_missing(self):
        code, _, err = self.run_cli("tickets", "parts", "add", "3", "--part", "3")
        self.assertEqual(code, 1)
        self.assertIn("locked", err)
        self.assertEqual(self.run_cli("tickets", "parts", "remove", "1", "--part", "999")[0], 1)


class Web(Base):
    def setUp(self):
        super().setUp()
        self.client = Client(web.create_app(self.tmp.name), self.tmp.name)

    def test_parts_window_renders(self):
        status, _, body = self.client.get("/tickets/1")
        self.assertEqual(status, 200)
        self.assertIn("Parts used", body)
        self.assertIn("4.7 kΩ resistor", body)
        self.assertIn("<optgroup", body)
        self.assertIn("in stock)", body)

    def test_add_part_htmx_preserves_unsaved_text(self):
        status, headers, body = self.client.post("/tickets/1",
                                           {"action": "add-part", "part_id": "3", "qty": "4", "brand": "TypedBrand", "repair_report": "unsaved note"},
                                           headers={"HX-Request": "true"})
        self.assertEqual(status, 200)
        self.assertIn("Part added.", body)
        # Only the parts section is swapped, so other unsaved fields stay in the browser untouched.
        self.assertEqual(headers["hx-retarget"], "#repair-parts")
        self.assertNotIn('name="brand"', body)
        self.assertIsNone(self.con.execute("SELECT repair_report FROM tickets WHERE id=1").fetchone()[0])
        self.assertEqual(self.stock(3), 91)

    def test_add_part_no_js_redirects(self):
        status, headers, _ = self.client.post("/tickets/1", {"action": "add-part", "part_id": "3", "qty": "1"})
        self.assertEqual(status, 303)
        self.assertEqual(headers["location"], "/tickets/1?saved=1")

    def test_insufficient_stock_inline_error(self):
        status, _, body = self.client.post("/tickets/1", {"action": "add-part", "part_id": "4", "qty": "1"},
                                           headers={"HX-Request": "true"})
        self.assertEqual(status, 200)
        self.assertIn("Only 0 in stock", body)
        self.assertIsNone(self.line(1, 4))
        status, _, body = self.client.post("/tickets/1", {"action": "add-part", "part_id": "4", "qty": "1"})
        self.assertEqual(status, 200)
        self.assertIn("Only 0 in stock", body)
        self.assertNotIn("Saved.", body)
        self.assertIsNone(self.line(1, 4))

    def test_remove_htmx_restores(self):
        status, _, body = self.client.post("/tickets/1", {"action": "remove-part:2"}, headers={"HX-Request": "true"})
        self.assertEqual(status, 200)
        self.assertIn("Part removed", body)
        self.assertEqual(self.stock(2), 180)

    def test_locked_window(self):
        _, _, body = self.client.get("/tickets/3")
        self.assertIn("Parts used", body)
        self.assertIn("Parts are locked while closed and paid.", body)
        status, _, body = self.client.post("/tickets/3", {"action": "add-part", "part_id": "3", "qty": "1"},
                                           headers={"HX-Request": "true"})
        self.assertEqual(status, 200)
        self.assertIn("locked", body)

    def test_choose_part_error(self):
        status, _, body = self.client.post("/tickets/1", {"action": "add-part", "part_id": "", "qty": "1"},
                                           headers={"HX-Request": "true"})
        self.assertEqual(status, 200)
        self.assertIn("Choose a part.", body)

    def test_part_resubmission_does_not_consume_stock_twice(self):
        form = {"action": "add-part", "parts_snapshot": "1", "part_id": "3", "qty": "2",
                "repair_report": "Unsubmitted draft"}
        status, _, body = self.client.post("/tickets/1", form)
        self.assertEqual(status, 200)
        self.assertIn("Unsubmitted draft", body)
        status, _, body = self.client.post("/tickets/1", form)
        self.assertEqual(status, 200)
        self.assertIn("Parts on this repair changed", body)
        self.assertEqual(self.stock(3), 93)
        self.assertEqual(self.line(1, 3)["quantity"], 2)

    def test_blank_submitted_quantity_does_not_consume_stock(self):
        status, _, body = self.client.post("/tickets/1", {
            "action": "add-part", "parts_snapshot": "1", "part_id": "3", "qty": "",
        })
        self.assertEqual(status, 200)
        self.assertIn("Quantity must be a whole number.", body)
        self.assertEqual(self.stock(3), 95)
        self.assertIsNone(self.line(1, 3))


if __name__ == "__main__":
    unittest.main()