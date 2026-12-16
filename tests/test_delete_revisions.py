import re
from unittest.mock import patch

from helpers import Seeded, WebCase
from lablord import cli, core, inventory


class CliDeletes(Seeded):
    def test_scripts_cannot_confirm_the_latest_record_blindly(self):
        for kind in ("parts", "tickets", "customers"):
            with self.subTest(kind=kind):
                before = list(self.con.iterdump())
                error = self.command(kind, "delete", "1", "--yes", status=1)
                self.assertIn("--expected-revision", error)
                self.assertIn(f"{kind} show 1 --json", error)
                self.assertEqual(list(self.con.iterdump()), before)

    def test_scripts_must_supply_reviewed_revision(self):
        for kind, change in (
                ("parts", lambda: inventory.update_component(self.con, 1, notes="sorted")),
                ("tickets", lambda: core.edit_ticket(self.con, 1, diagnosis_report="New diagnosis")),
                ("customers", lambda: core.edit_customer(self.con, 1, company="New company"))):
            with self.subTest(kind=kind):
                review = self.cli_json(kind, "show", "1")
                self.assertIn("delete_revision", review)
                change()
                before = list(self.con.iterdump())
                args = (kind, "delete", "1", "--yes", "--expected-revision")
                error = self.command(*args, review["delete_revision"], status=1)
                self.assertIn("changed since confirmation", error)
                self.assertEqual(list(self.con.iterdump()), before)
                current = self.cli_json(kind, "show", "1")
                self.command(*args, current["delete_revision"])
                self.command(kind, "show", "1", status=1)

    def test_customer_review_is_one_snapshot_and_cascade_is_atomic(self):
        self.con.execute("PRAGMA journal_mode=WAL").fetchone()
        original = core.list_tickets

        def edit_during_review(con, **kwargs):
            rows = original(con, **kwargs)
            core.edit_ticket(self.con, 4, repair_report="Later work")
            return rows

        with patch.object(core, "list_tickets", edit_during_review):
            review = self.cli_json("customers", "show", "1")
        self.assertEqual(review["delete_revision"], review["cascade_snapshot"])
        self.assertNotIn("Later work", [r["repair_report"] for r in review["tickets"]])
        before = list(self.con.iterdump())
        args = ("customers", "delete", "1", "--cascade", "--yes")
        for flag in ("--expected-cascade", "--expected-revision"):
            self.assertIn("changed since confirmation", self.command(*args, flag, review["delete_revision"], status=1))
        fresh = self.cli_json("customers", "show", "1")["delete_revision"]
        error = self.command(*args, "--expected-revision", fresh, "--expected-cascade", review["cascade_snapshot"], status=1)
        self.assertIn("disagree", error)
        self.assertEqual(list(self.con.iterdump()), before)
        self.command(*args, "--expected-revision", fresh)
        self.assertFalse(core.list_tickets(self.con, customer_id=1))
        self.assertEqual(inventory.get_component(self.con, 2)["quantity"], 180)

    def test_interactive_confirmation_is_not_a_write_lock(self):
        for kind, change in (
                ("parts", lambda: inventory.adjust_quantity(self.con, 1, 5)),
                ("tickets", lambda: core.update_prices(self.con, 1, 500, 300)),
                ("customers", lambda: core.edit_ticket(self.con, 4, repair_report="Still working"))):
            with self.subTest(kind=kind):
                def confirm(*args):
                    change()
                    return True

                with patch.object(cli, "_confirm", confirm):
                    self.assertIn("changed since confirmation", self.command(kind, "delete", "1", status=1))
                with patch.object(cli, "_confirm", return_value=True):
                    self.command(kind, "delete", "1")


class WebDeletes(WebCase):
    def confirmation(self, path):
        status, _, page = self.get(path)
        self.assertEqual(status, 200)
        return dict(re.findall(
            r'name="(delete_generation|delete_snapshot|expected_closed|expected_photos|cascade_snapshot)" value="([^"]*)"',
            page))

    def assert_stale(self, path, form):
        before = list(self.con.iterdump())
        status, headers, body = self.post(path + "/delete", form)
        self.assertEqual(status, 200 if path.startswith("/customers/") else 409)
        self.assertNotIn("location", headers)
        self.assertIn("changed since confirmation", body)
        self.assertEqual(list(self.con.iterdump()), before)

    def test_web_cannot_omit_revision_even_with_valid_generation(self):
        for path in ("/tickets/1", "/customers/1", "/parts/1"):
            with self.subTest(path=path):
                form = self.confirmation(path)
                form.pop("cascade_snapshot" if path.startswith("/customers/") else "delete_snapshot")
                self.assert_stale(path, form)

    def test_ticket_and_customer_check_photo_edits_even_if_the_gallery_refreshed(self):
        self.con.execute("INSERT INTO ticket_photos(ticket_id,stage,storage_key,mime,size_bytes,sha256) "
                         "VALUES (1,'intake',?,'image/png',1,?)", ("a" * 32, "b" * 64))
        self.con.commit()
        forms = {path: self.confirmation(path) for path in ("/tickets/1", "/customers/1")}
        self.con.execute("UPDATE ticket_photos SET caption='New caption'")
        self.con.commit()
        forms["/tickets/1"]["expected_photos"] = core.ticket_photo_scope(self.con, 1)[1]
        for path, form in forms.items():
            self.assert_stale(path, form)

    def test_ticket_delete_refuses_new_work(self):
        for field in ("report", "price"):
            with self.subTest(field=field):
                tid = core.create_ticket(self.con, 1)
                core.add_ticket_part(self.con, tid, 1)
                path = f"/tickets/{tid}"
                form = self.confirmation(path)
                if field == "report":
                    core.edit_ticket(self.con, tid, repair_report="Just repaired")
                else:
                    core.update_prices(self.con, tid, 100, 200, 300)
                self.assert_stale(path, form)

    def test_customer_delete_refuses_changed_contact_or_linked_work(self):
        for cascade in (False, True):
            for field in ("contact", "price"):
                with self.subTest(cascade=cascade, field=field):
                    cid = core.add_customer(self.con, "Shop client")
                    core.add_ticket_part(self.con, core.create_ticket(self.con, cid), 1)
                    tid = core.create_ticket(self.con, cid)
                    path = f"/customers/{cid}"
                    form = self.confirmation(path)
                    if cascade:
                        form["cascade"] = "1"
                    if field == "contact":
                        core.edit_customer(self.con, cid, phone="555")
                    else:
                        core.update_prices(self.con, tid, 50, 250)
                    self.assert_stale(path, form)

    def test_linked_stock_and_lines_are_checked_even_after_reversal(self):
        for path in ("/tickets/1", "/customers/1"):
            with self.subTest(path=path):
                form = self.confirmation(path)
                inventory.adjust_quantity(self.con, 2, 1)
                self.assert_stale(path, form)
                core.add_ticket_part(self.con, 1, 2, 1)
                self.assert_stale(path, form)
                core.set_ticket_part_qty(self.con, 1, 2, 2)
                inventory.adjust_quantity(self.con, 2, -1)
                self.assert_stale(path, form)

    def test_status_refresh_cannot_confirm_a_report_hidden_by_a_draft(self):
        path = "/tickets/1"
        fields = dict(re.findall(r'name="(report_snapshot|state_snapshot)" value="([^"]+)"', self.get(path)[2]))
        core.edit_ticket(self.con, 1, repair_report="CLI work")
        status, _, page = self.post(path, {**fields, "action": "status", "state": "waiting",
                                           "repair_report": "Browser draft"}, headers={"HX-Request": "true"})
        self.assertEqual(status, 200)
        self.assertIn("Browser draft", page)
        self.assertIn('id="repair-footer"', page)
        self.assertNotIn('name="delete_snapshot"', page)
        self.assertIn('href="/tickets/1"', page)
        self.assertEqual(core.get_ticket(self.con, 1)["repair_report"], "CLI work")

    def test_no_js_report_save_cannot_confirm_unseen_status_changes(self):
        for field, omit_snapshot in (("repaired", False), ("paid", False), ("picked_up", False), ("repaired", True)):
            with self.subTest(field=field, omit_snapshot=omit_snapshot):
                tid = core.create_ticket(self.con, 1)
                core.set_status(self.con, tid, "closed")
                path = f"/tickets/{tid}"
                form = dict(re.findall(r'name="(report_snapshot|state_snapshot)" value="([^"]+)"', self.get(path)[2]))
                self.assertEqual(form["state_snapshot"], "not-repaired,0,0")
                if omit_snapshot:
                    form.pop("state_snapshot")
                core.set_toggle(self.con, tid, field, 1)
                status, _, page = self.post(path, {**form, "action": "report", "repair_report": "Bench work",
                                                   "state": "not-repaired", "payment": "0", "pickup": "0"})
                self.assertEqual(status, 200)
                self.assertEqual(core.get_ticket(self.con, tid)["repair_report"], "Bench work")
                self.assertIn('value="not-repaired" selected', page)
                self.assertNotIn('name="delete_snapshot"', page)
                self.assertIn(f'href="{path}">reload the repair</a>', page)
                self.assertEqual(self.post(path + "/delete", self.confirmation(path))[0], 303)
                self.assertEqual(self.get(path)[0], 404)

    def test_partial_refusal_cannot_renew_unseen_customer_contact(self):
        path = "/customers/1"
        form = self.confirmation(path)
        core.edit_customer(self.con, 1, notes="New private details")
        status, _, partial = self.post(path + "/delete", form, headers={"HX-Request": "true"})
        self.assertEqual(status, 200)
        self.assertIn("changed since confirmation", partial)
        self.assertNotIn('name="cascade_snapshot"', partial)
        self.assertIn('href="/customers/1"', partial)
        self.assertEqual(self.post(path + "/delete", self.confirmation(path))[0], 303)

    def test_unrelated_intake_does_not_invalidate_ticket_confirmation(self):
        path = "/tickets/1"
        form = self.confirmation(path)
        core.create_ticket(self.con, 1, reported_issue="Other device")
        self.assertEqual(self.post(path + "/delete", form)[0], 303)

    def test_part_delete_refuses_stock_change(self):
        pid = inventory.create_component(self.con, "Chip", quantity=5)
        path = f"/parts/{pid}"
        form = self.confirmation(path)
        inventory.adjust_quantity(self.con, pid, 10)
        self.assert_stale(path, form)
