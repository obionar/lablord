"""Concurrent bench changes must not silently override an operator's decision."""
import re

from helpers import WebCase
from lablord import core, inventory


def hidden(page, name):
    return re.search(fr'name="{name}" value="([^"]*)"', page)[1]


class Payment(WebCase):
    def status_form(self, tid, **changes):
        page = self.get(f"/tickets/{tid}")[2]
        fields = {k: hidden(page, k) for k in ("state_snapshot", "prices_snapshot")}
        for k in ("parts", "repair", "diagnosis"):
            fields[k] = re.search(fr'name="{k}"[^>]*value="([^"]*)"', page)[1]
        return dict(fields, action="status", **changes)

    def test_return_and_payment_reject_concurrent_repricing(self):
        core.update_prices(self.con, 2, 0, 1000)
        form = self.status_form(2, payment="1", pickup="0", repair_report="Unsaved note")
        core.update_prices(self.con, 2, 0, 25000)
        before = dict(core.get_ticket(self.con, 2))
        for hx in (False, True):
            with self.subTest(hx=hx):
                _, _, body = self.post("/tickets/2", form, headers={"HX-Request": "true"} if hx else {})
                self.assertEqual(dict(core.get_ticket(self.con, 2)), before)
                self.assertTrue("Prices changed" in body and "Unsaved note" in body)

    def test_payment_needs_snapshot_and_no_unsaved_charges_even_for_return(self):
        form = self.status_form(2, payment="1", pickup="0")
        before = dict(core.get_ticket(self.con, 2))
        for variant in (dict(form, diagnosis="4.56"), dict(form, repair=""),
                        {k: v for k, v in form.items() if k != "prices_snapshot"}):
            self.post("/tickets/2", variant)
            self.assertEqual(dict(core.get_ticket(self.con, 2)), before)
        self.post("/tickets/2", form)
        ticket = core.get_ticket(self.con, 2)
        self.assertEqual((ticket["paid"], ticket["closed"], ticket["picked_up"]), (1, 0, 0))

    def test_locked_prices_and_handoff_after_price_change(self):
        core.set_toggle(self.con, 3, "paid", 0)
        core.update_prices(self.con, 3, 300, 1500, 100)
        core.set_toggle(self.con, 3, "paid", 1)
        form = self.status_form(3, pickup="1", repair_report="Unsaved note")
        core.set_toggle(self.con, 3, "paid", 0)
        core.update_prices(self.con, 3, 500, 4000, 400)
        core.set_toggle(self.con, 3, "paid", 1)
        _, _, body = self.post("/tickets/3", form, headers={"HX-Request": "true"})
        self.assertFalse(core.get_ticket(self.con, 3)["picked_up"])
        self.assertTrue("Prices changed" in body and "Unsaved note" in body)
        for key, price in (("parts", "5.00"), ("diagnosis", "4.00"), ("repair", "40.00")):
            self.assertEqual(re.search(fr'id="{key}"[^>]*value="([^"]*)"', body)[1], price)
        self.assertIn('>49.00</output>', body)
        self.assertIn('Previous form', body)
        self.post("/tickets/3", self.status_form(3, pickup="1"))
        self.assertTrue(core.get_ticket(self.con, 3)["picked_up"])


class PartSelection(WebCase):
    def test_changed_part_identity_requires_a_new_selection(self):
        path = "/tickets/1"
        pid = inventory.create_component(self.con, "Resistor", quantity=8, value="10k", package="0805")
        for field, new in (("value", "100k"), ("package", "0402"), ("name", "SMD resistor")):
            with self.subTest(field=field):
                choice = re.search(fr'<option value="({pid}(?::[^"]+)?)"', self.get(path)[2])[1]
                form = dict(action="add-part", part_id=choice, qty="2", parts_snapshot="1")
                inventory.update_component(self.con, pid, **{field: new})
                _, _, body = self.post(path, form, headers={"HX-Request": "true"})
                self.assertEqual(inventory.get_component(self.con, pid)["quantity"], 8)
                self.assertNotIn(pid, [row["component_id"] for row in core.list_ticket_parts(self.con, 1)])
                self.assertTrue("Part changed" in body and 'value="2"' in body)
        fresh = re.search(fr'<option value="({pid}:[^"]+)"', self.get(path)[2])[1]
        inventory.adjust_quantity(self.con, pid, 1)
        self.post(path, dict(form, part_id=fresh))
        self.assertEqual(inventory.get_component(self.con, pid)["quantity"], 7)

    def test_no_bare_id_bypass(self):
        before = inventory.get_component(self.con, 3)["quantity"]
        self.post("/tickets/1", dict(action="add-part", part_id="3", qty="1", parts_snapshot="1"))
        self.assertEqual(inventory.get_component(self.con, 3)["quantity"], before)
