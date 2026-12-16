import re
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

from lablord import core, db
from lablord import inventory as inv
from helpers import Seeded, WebCase


class CoreRules(Seeded):
    def line(self, tid, pid):
        rows = [r for r in core.list_ticket_parts(self.con, tid) if r["component_id"] == pid]
        return rows[0] if rows else None

    def stock(self, pid):
        return inv.get_component(self.con, pid)["quantity"]

    def test_repeated_adds_accumulate_and_removal_restores_stock(self):
        core.add_ticket_part(self.con, 1, 3, 2)
        core.add_ticket_part(self.con, 1, 3, 3)
        self.assertEqual(self.line(1, 3)["quantity"], 5)
        self.assertEqual(self.stock(3), 90)
        core.remove_ticket_part(self.con, 1, 3)
        self.assertIsNone(self.line(1, 3))
        self.assertEqual(self.stock(3), 95)

    def check_concurrent_restore(self, operation, args, missing):
        barrier = threading.Barrier(2)

        def worker():
            with closing(db.connect(self.root)) as con:
                barrier.wait(timeout=5)
                operation(con, *args)

        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(worker) for _ in range(2)]
            errors = [future.exception(timeout=10) for future in attempts]
        self.assertCountEqual([type(e) for e in errors], [type(None), missing], errors)
        self.assertEqual(self.stock(2), 180)

    def test_concurrent_remove_restores_once(self):
        self.check_concurrent_restore(core.remove_ticket_part, (1, 2), inv.NotFound)

    def test_concurrent_delete_restores_once(self):
        self.check_concurrent_restore(core.delete_ticket, (1,), core.RuleError)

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
        for bad in (0, -1, "1.5", "x", inv.MAX_QUANTITY + 1):
            with self.subTest(qty=bad), self.assertRaises(inv.ValidationError):
                core.add_ticket_part(self.con, 1, 3, bad)
        self.assertEqual(self.stock(3), 95)

    def test_line_quantity_cap(self):
        pid = inv.create_component(self.con, "Bulk", quantity=inv.MAX_QUANTITY)
        core.add_ticket_part(self.con, 1, pid, inv.MAX_QUANTITY - 1)
        inv.adjust_quantity(self.con, pid, 1)  # Enough stock; only the line cap can reject this.
        with self.assertRaises(inv.ValidationError):
            core.add_ticket_part(self.con, 1, pid, 2)
        self.assertEqual(self.line(1, pid)["quantity"], inv.MAX_QUANTITY - 1)
        self.assertEqual(self.stock(pid), 2)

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


class Web(WebCase):
    def choice(self, pid):
        return re.search(fr'<option value="({pid}:[a-f0-9]+)"', self.get("/tickets/1")[2])[1]

    def test_add_part_htmx_preserves_unsaved_text(self):
        form = {"action": "add-part", "part_id": self.choice(3), "qty": "4", "brand": "TypedBrand", "repair_report": "unsaved note"}
        status, headers, body = self.post("/tickets/1", form, headers={"HX-Request": "true"})
        self.assertEqual(status, 200)
        self.assertIn("Part added.", body)
        # Only the parts section is swapped, so other unsaved fields stay in the browser untouched.
        self.assertEqual(headers["hx-retarget"], "#repair-parts")
        self.assertNotIn('name="brand"', body)
        self.assertIsNone(self.con.execute("SELECT repair_report FROM tickets WHERE id=1").fetchone()[0])
        self.assertEqual(inv.get_component(self.con, 3)["quantity"], 91)
        self.post("/tickets/1", {"action": "remove-part:3"}, headers={"HX-Request": "true"})
        self.assertEqual(inv.get_component(self.con, 3)["quantity"], 95)

    def test_locked_window(self):
        _, _, body = self.get("/tickets/3")
        self.assertNotIn('id="part_id"', body)
        status, _, body = self.post("/tickets/3", {"action": "add-part", "part_id": self.choice(3), "qty": "1"},
                                           headers={"HX-Request": "true"})
        self.assertEqual(status, 200)
        self.assertIn("locked", body)
        self.assertEqual(inv.get_component(self.con, 3)["quantity"], 95)

    def test_part_resubmission_does_not_consume_stock_twice(self):
        form = {"action": "add-part", "parts_snapshot": "1", "part_id": self.choice(3), "qty": "2",
                "repair_report": "Unsubmitted draft"}
        status, _, body = self.post("/tickets/1", form)
        self.assertEqual(status, 200)
        self.assertIn("Unsubmitted draft", body)
        status, _, body = self.post("/tickets/1", form)
        self.assertEqual(status, 200)
        self.assertIn("Parts on this repair changed", body)
        self.assertEqual(inv.get_component(self.con, 3)["quantity"], 93)
        lines = core.list_ticket_parts(self.con, 1)
        self.assertEqual([p["quantity"] for p in lines if p["component_id"] == 3], [2])

    def test_blank_submitted_quantity_does_not_consume_stock(self):
        status, _, body = self.post("/tickets/1", {
            "action": "add-part", "parts_snapshot": "1", "part_id": self.choice(3), "qty": "",
        })
        self.assertEqual(status, 200)
        self.assertIn("Quantity must be a whole number.", body)
        self.assertEqual(inv.get_component(self.con, 3)["quantity"], 95)
        self.assertNotIn(3, [p["component_id"] for p in core.list_ticket_parts(self.con, 1)])
