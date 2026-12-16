import json
import re
import sqlite3
from contextlib import closing
from unittest.mock import patch
from urllib.parse import quote

from lablord import core, db, inventory, seed
from helpers import WebCase


def ticket_snapshots(body):
    return dict(re.findall(r'name="(details_snapshot|report_snapshot|prices_snapshot)" value="([^"]+)"', body))


def delete_confirmation(body):
    return dict(re.findall(r'name="(expected_closed|delete_generation|delete_snapshot|cascade_snapshot)" value="([^"]+)"', body))


class Pages(WebCase):
    def test_normal_and_error_pages_deny_framing(self):
        for path, expected in (("/", 200), ("/missing", 404), ("/parts/999", 404), ("/parts/?category=abc", 400)):
            status, headers, body = self.get(path)
            self.assertEqual(status, expected, path)
            self.assertIn("<html", body.lower())
            self.assertEqual(headers["x-frame-options"], "DENY")
            self.assertEqual(headers["content-security-policy"], "frame-ancestors 'none'")
        self.assertEqual(self.post("/")[0], 405)

    def test_invalid_queries_ids_and_form_encoding(self):
        huge = "9" * 24
        for path in ("/parts/" + huge, "/categories/" + huge, "/tickets/" + huge):
            self.assertEqual(self.get(path)[0], 404, path)
        for query in ("category=" + huge, "stock=low", "q=%FF", "q=" + "x" * 501):
            self.assertEqual(self.get("/parts/?" + query)[0], 400, query)
        for area in ("customers", "parts"):
            self.assertEqual(self.post(f"/{area}/new", raw_body=b"name=%FF")[0], 400)

    def test_private_history_is_not_cached(self):
        body = self.get("/customers/")[2]
        self.assertIn('"historyCacheSize":0', body)
        self.assertLess(body.index("/static/app.js"), body.index("/static/htmx.min.js"))
        self.assertIn('localStorage.removeItem("htmx-history-cache")', self.get("/static/app.js")[2])

    def test_live_search_returns_only_results_and_accessible_count(self):
        for area in ("parts", "customers", "tickets"):
            with self.subTest(area=area):
                headers = {"HX-Request": "true", "HX-Target": area + "-results"}
                status, _, body = self.get(f"/{area}/?q=no-such-match", headers=headers)
                self.assertEqual(status, 200)
                self.assertIn(f'id="{area}-results"', body)
                self.assertIn(f'id="{area}-status"', body)
                self.assertIn("shown: 0.", body)
                self.assertNotIn("<header", body)
                self.assertIn("<header", self.get(f"/{area}/")[2])

    def test_textareas_preserve_saved_leading_newlines(self):
        core.edit_customer(self.con, 1, notes="\nNotes")
        core.edit_ticket(self.con, 1, reported_issue="\nIssue", repair_report="\nReport")
        customer = self.get("/customers/1")[2]
        ticket = self.get("/tickets/1")[2]
        for field, value, body in (("notes", "Notes", customer), ("reported_issue", "Issue", ticket),
                                   ("repair_report", "Report", ticket)):
            with self.subTest(field=field):
                # HTML consumes one initial LF after the opening tag.
                content, = re.findall(rf'<textarea[^>]* name="{field}"[^>]*>(.*?)</textarea>', body, re.S)
                self.assertEqual(content.removeprefix("\n"), "\n" + value)

    def test_customer_repair_cap_does_not_truncate_delete_scope(self):
        cid = core.add_customer(self.con, "Bulk")
        with self.con:
            self.con.executemany("INSERT INTO tickets (customer_id) VALUES (?)", [(cid,)] * 501)
        body = self.get(f"/customers/{cid}")[2]
        self.assertIn("Showing the first 500", body)
        self.assertEqual(delete_confirmation(body)["cascade_snapshot"], core.customer_cascade_scope(self.con, cid)[1])

    def test_utf8_intake_search_and_escaping(self):
        name = "Ωmega <script>x</script>"
        status, headers, _ = self.post("/customers/new", {"name": name})
        self.assertEqual(status, 303)
        cid = headers["location"].split("?")[0].split("/")[-1]
        self.assertEqual(core.get_customer(self.con, int(cid))["name"], name)
        body = self.get("/customers/?q=" + quote("Ωmega"))[2]
        self.assertIn("Ωmega &lt;script&gt;", body)
        self.assertNotIn(name, body)
        status, headers, _ = self.post("/tickets/new", {"customer": cid, "reported_issue": "µF fault Ω"})
        self.assertEqual(status, 303)
        tid = int(headers["location"].split("?")[0].split("/")[-1])
        self.assertEqual(core.get_ticket(self.con, tid)["reported_issue"], "µF fault Ω")

    def test_dashboard_counts_include_repairs_beyond_the_preview(self):
        for _ in range(6):
            core.set_status(self.con, core.create_ticket(self.con, 1), "closed")
        page = self.get("/")[2]
        for title, filters in (("Open repairs", {"status": "open"}),
                               ("Awaiting pickup", {"status": "closed", "picked_up": 0}),
                               ("Picked up unpaid", {"picked_up": 1, "paid": 0})):
            count = len(core.list_tickets(self.con, **filters))
            queue = page.split(f'{title} <span class="ms-muted">({count})</span>', 1)
            self.assertEqual(len(queue), 2, title)
            self.assertEqual(queue[1].split("</section>", 1)[0].count("<li>"), min(count, 5))

    def test_queue_status_follows_payment_and_reopening(self):
        for tid, label in ((1, "Open"), (3, "Awaiting pickup"), (2, "Payment due")):
            page = self.get(f"/tickets/?q=%23{tid}")[2]
            self.assertIn(f'ticket-status">{label}</span>', page)
            self.assertEqual(page.count('ticket-status">'), 1)
        core.set_toggle(self.con, 2, "paid", 1)
        self.assertIn('ticket-status">Complete</span>', self.get("/tickets/?q=%232")[2])
        core.set_status(self.con, 2, "open")
        self.assertIn('ticket-status">Open</span>', self.get("/tickets/?q=%232")[2])


class Actions(WebCase):
    def test_invalid_or_locked_price_edits_leave_both_prices_untouched(self):
        for tid, amount, error in ((1, "", "enter an amount"), (1, "-5", "non-negative"), (3, "2", "prices are locked")):
            path = f"/tickets/{tid}"
            before = core.get_ticket(self.con, tid)
            form = {**ticket_snapshots(self.get(path)[2]), "action": "prices", "parts": "1.00", "repair": amount}
            for headers in ({}, {"HX-Request": "true"}):
                with self.subTest(tid=tid, amount=amount, headers=headers):
                    status, _, body = self.post(path, form, headers=headers)
                    self.assertEqual(status, 200)
                    self.assertIn(error, body)
                    self.assertEqual(core.get_ticket(self.con, tid), before)

    def test_open_ticket_cannot_be_paid(self):
        form = {"action": "status", "state": "open", "payment": "1", "state_snapshot": "open,0,0"}
        self.assertIn("can only change while closing", self.post("/tickets/1", form)[2])
        self.assertFalse(core.get_ticket(self.con, 1)["paid"])

    def test_ticket_requires_existing_or_new_customer(self):
        before = core.list_tickets(self.con)
        for customer in ("", "999999"):
            status, _, body = self.post("/tickets/new", {"customer": customer, "model": "Draft model"})
            self.assertEqual(status, 200)
            self.assertIn("Draft model", body)
            self.assertEqual(core.list_tickets(self.con), before)

    def test_large_part_picker_loads_on_demand_without_saving_drafts(self):
        with db.transaction(self.con):
            self.con.executemany("INSERT INTO components(name) VALUES (?)", [(f"Spare {i}",) for i in range(201)])
            pid = inventory.create_component(self.con, "Last <spare>", quantity=3)
        path = "/tickets/1"
        body = self.get(path)[2]
        self.assertIn('value="load-parts"', body)
        self.assertNotIn('id="part_id"', body)
        form = {**ticket_snapshots(body), "action": "load-parts", "repair_report": "Draft"}
        for headers in ({}, {"HX-Request": "true"}):
            status, response, body = self.post(path, form, headers=headers)
            self.assertEqual(status, 200)
            choice = re.search(fr'<option value="({pid}:[a-f0-9]+)"', body)[1]
            self.assertIn("Last &lt;spare&gt; (3 in stock)", body)
            if headers:
                self.assertEqual(response["hx-retarget"], "#repair-parts")
            else:
                self.assertIn("Draft", body)
        self.assertIsNone(core.get_ticket(self.con, 1)["repair_report"])
        self.post(path, dict(form, action="add-part", parts_snapshot="1", part_id=choice, qty="2"))
        self.assertEqual(inventory.get_component(self.con, pid)["quantity"], 1)

    def test_removed_ticket_part_selection_survives_rejection(self):
        pid = inventory.create_component(self.con, "Temporary part")
        path = "/tickets/1"
        choice = re.search(fr'<option value="({pid}:[a-f0-9]+)"', self.get(path)[2])[1]
        inventory.delete_component(self.con, pid)

        for headers in ({}, {"HX-Request": "true"}):
            with self.subTest(headers=headers):
                status, _, body = self.post(path, {"action": "add-part", "part_id": choice, "qty": "3",
                                                     "parts_snapshot": "1"}, headers=headers)
                self.assertEqual(status, 200)
                self.assertIn(f'<option value="{choice}" selected>Part #{pid} is unavailable</option>', body)
                self.assertRegex(body, r'name="qty"[^>]*value="3"')

    def test_ticket_freshness_changes_only_for_changed_sections(self):
        path = "/tickets/1"
        status, headers, body = self.get(path + "/version")
        self.assertEqual(status, 200)
        self.assertEqual(headers["cache-control"], "no-store")
        original = json.loads(body)
        self.assertEqual(set(original), {"details_snapshot", "prices_snapshot", "report_snapshot", "state_snapshot", "parts_version", "customer_version"})
        self.assertIn('name="parts_version" value="' + original["parts_version"] + '"', self.get(path)[2])

        core.edit_ticket(self.con, 1, repair_report="CLI update")
        current = json.loads(self.get(path + "/version")[2])
        self.assertEqual({key for key in original if original[key] != current[key]}, {"report_snapshot"})

        core.set_ticket_part_qty(self.con, 1, 2, 1)
        latest = json.loads(self.get(path + "/version")[2])
        self.assertEqual({key for key in current if current[key] != latest[key]}, {"parts_version"})

        core.edit_customer(self.con, 1, name="Augusta Lovelace")
        renamed = json.loads(self.get(path + "/version")[2])
        self.assertEqual({key for key in latest if latest[key] != renamed[key]}, {"customer_version"})
        self.assertIn('name="customer_version" value="' + renamed["customer_version"] + '"', self.get(path)[2])

        core.delete_customer(self.con, 1)
        anonymized = json.loads(self.get(path + "/version")[2])
        self.assertEqual({key for key in renamed if renamed[key] != anonymized[key]}, {"customer_version"})
        self.assertIn('name="customer_version" value="' + anonymized["customer_version"] + '"', self.get(path)[2])

        core.delete_ticket(self.con, 1)
        self.assertEqual(self.get(path + "/version")[0], 404)

    def test_stale_ticket_forms_preserve_drafts_without_overwriting_other_edits(self):
        snapshots = ticket_snapshots(self.get("/tickets/1")[2])
        self.assertEqual(len(snapshots), 3)
        core.edit_ticket(self.con, 1, brand="New CLI brand", repair_report="New CLI report")
        core.update_prices(self.con, 1, 1500, 0)
        form = {**snapshots, "brand": "Acme", "model": "Browser model", "repair_report": "Browser report",
                "parts": "0.00", "repair": "25.00"}
        for action, draft in (("details", "Browser model"), ("report", "Browser report"), ("prices", "25.00")):
            for headers in ({}, {"HX-Request": "true"}):
                status, _, body = self.post("/tickets/1", {**form, "action": action}, headers=headers)
                self.assertEqual(status, 200)
                self.assertIn("changed since this form was opened", body)
                self.assertIn(draft, body)
        ticket = core.get_ticket(self.con, 1)
        self.assertEqual((ticket["brand"], ticket["repair_report"], ticket["parts_cents"], ticket["repair_cents"]),
                         ("New CLI brand", "New CLI report", 1500, 0))

    def test_customer_save(self):
        path = "/customers/1"
        snapshot = self.edit_snapshot(path)
        status, headers, _ = self.post(path, {**snapshot, "name": "Ada2"}, headers={"HX-Request": "true"})
        self.assertEqual(status, 200)
        self.assertEqual(headers["hx-redirect"], path + "?saved=1")
        self.assertEqual(core.get_customer(self.con, 1)["name"], "Ada2")

    def test_customer_delete_defaults_to_unlinking_repairs(self):
        for cid, cascade in ((1, False), (2, True)):
            path = f"/customers/{cid}"
            confirmation = delete_confirmation(self.get(path)[2])
            if cascade:
                confirmation["cascade"] = "1"
            self.assertEqual(self.post(path + "/delete", confirmation)[0], 303)
            self.assertEqual(self.get(path)[0], 404)
        self.assertIsNone(core.get_ticket(self.con, 1)["customer_id"])
        self.assertEqual(self.get("/tickets/2")[0], 404)

    def test_web_cascade_refuses_replaced_ticket_even_when_count_is_unchanged(self):
        cid = core.add_customer(self.con, "Concurrent Customer")
        original = core.create_ticket(self.con, cid)
        path = f"/customers/{cid}"
        confirmation = delete_confirmation(self.get(path)[2])
        self.assertIn("cascade_snapshot", confirmation)
        core.delete_ticket(self.con, original)
        added = core.create_ticket(self.con, cid)
        status, _, body = self.post(path + "/delete", {**confirmation, "cascade": "1"})
        self.assertEqual(status, 200)
        self.assertIn("repair list changed", body)
        self.assertEqual(core.get_ticket(self.con, added)["customer_id"], cid)

    def test_customer_page_cannot_confirm_a_ticket_added_during_render(self):
        self.con.execute("PRAGMA journal_mode=WAL").fetchone()
        cid = core.add_customer(self.con, "Concurrent Customer")
        original = core.create_ticket(self.con, cid, model="OriginalModel")
        _, original_scope = core.customer_cascade_scope(self.con, cid)
        path = f"/customers/{cid}"
        list_tickets = core.list_tickets

        def replace_after_list(connection, *args, **kwargs):
            rows = list_tickets(connection, *args, **kwargs)
            with db.transaction(self.con):
                core.edit_customer(self.con, cid, name="Renamed Customer")
                core.delete_ticket(self.con, original)
                core.create_ticket(self.con, cid, model="ReplacementModel")
                core.create_ticket(self.con, cid, model="SecondReplacementModel")
            return rows

        with patch.object(core, "list_tickets", side_effect=replace_after_list):
            _, _, body = self.get(path)
        self.assertIn("OriginalModel", body)
        self.assertNotIn("ReplacementModel", body)
        self.assertIn("Delete <strong>Concurrent Customer</strong>", body)
        self.assertIn("Also delete their repairs (1, all shown above)", body)
        confirmation = delete_confirmation(body)
        self.assertEqual(confirmation["cascade_snapshot"], original_scope)
        status, _, body = self.post(path + "/delete", {**confirmation, "cascade": "1"})
        self.assertEqual(status, 200)
        self.assertIn("repair list changed", body)
        self.assertEqual({row["model"] for row in core.list_tickets(self.con, customer_id=cid)},
                         {"ReplacementModel", "SecondReplacementModel"})

    def test_stale_htmx_cascade_swaps_only_repair_management(self):
        confirmation = delete_confirmation(self.get("/customers/1")[2])
        _, _, body = self.post("/customers/1/delete", {**confirmation, "cascade": "1", "cascade_snapshot": "stale"},
                                 headers={"HX-Request": "true"})
        self.assertIn('id="customer-repair-management"', body)
        self.assertIn("repair list changed", body)
        self.assertNotIn('id="customer-form"', body)

    def test_ticket_delete(self):
        path = "/tickets/1"
        original = self.get(path)[2]
        self.assertIn("Parts used return to stock", original)
        confirmation = delete_confirmation(original)
        before = inventory.get_component(self.con, 2)["quantity"]
        core.set_status(self.con, 1, "closed")

        status, _, body = self.post(path + "/delete", confirmation)
        self.assertEqual(status, 409)
        self.assertIn("Review the current repair before deleting", body)
        self.assertIn("Parts used stay consumed", body)
        self.assertEqual(core.get_ticket(self.con, 1)["closed"], 1)
        self.assertEqual(inventory.get_component(self.con, 2)["quantity"], before)
        self.assertEqual(self.post(path + "/delete")[0], 409)

        refreshed = delete_confirmation(body)
        self.assertEqual(self.post(path + "/delete", refreshed)[0], 303)
        self.assertEqual(self.get(path)[0], 404)
        self.assertEqual(inventory.get_component(self.con, 2)["quantity"], before)

    def test_ticket_delete_confirmation_changes_on_reset_and_survives_reopen(self):
        path = "/tickets/1"
        original_app = self.client
        db_file = self.root / db.FILENAME
        before_open = db_file.read_bytes()
        original = delete_confirmation(original_app.get(path)[2])
        self.assertEqual(db_file.read_bytes(), before_open)
        self.con.close()
        db.initialize(self.root, populate=seed.seed, overwrite=True)
        same_process = delete_confirmation(original_app.get(path)[2])
        restarted_app = self.new_client(self.root)
        after_restart = delete_confirmation(restarted_app.get(path)[2])

        self.assertEqual(original["expected_closed"], after_restart["expected_closed"])
        self.assertNotEqual(original, after_restart)
        self.assertNotEqual(same_process, after_restart)

        db.initialize(self.root, populate=seed.seed, overwrite=True)
        restarted_app = self.new_client(self.root)
        for stale in (original, after_restart):
            status, _, body = restarted_app.post(path + "/delete", stale)
            self.assertEqual(status, 409)
            self.assertIn("Confirmation is out of date", body)

        current = db.connect(self.root, create=False)
        self.addCleanup(current.close)
        self.assertEqual(core.get_ticket(current, 1)["model"], "X1")
        self.assertEqual(inventory.get_component(current, 2)["quantity"], 178)

    def test_all_delete_forms_expire_on_reset_and_restore(self):
        paths = ("/tickets/1", "/customers/1", "/parts/1", "/categories/1", "/locations/1")
        self.con.close()
        first = {path: delete_confirmation(self.get(path)[2]) for path in paths}
        for path, data in first.items():
            self.assertTrue(data.get("delete_generation"), path)
        db.initialize(self.root, populate=seed.seed, overwrite=True)
        backup = self.root / "backup.sql"
        self.command("export", "--out", str(backup))
        with closing(db.connect(self.root, create=False)) as source:
            generation = db.store_generation(source)
        restored = self.root / "restored"
        restored.mkdir()
        with closing(sqlite3.connect(restored / db.FILENAME)) as con:
            con.executescript(backup.read_text())
            # A database-only restore must not inherit the original form identity.
            self.assertIsNotNone(generation)
            self.assertIsNone(db.store_generation(con))
        reopened = self.new_client(restored)
        for path, old in first.items():
            with self.subTest(path=path):
                self.assertEqual(self.post(path + "/delete", old)[0], 409)
                current = delete_confirmation(self.get(path)[2])
                self.assertEqual(reopened.post(path + "/delete", current)[0], 409)
                self.assertEqual(reopened.get(path)[0], 200)

    def test_repair_actions_preserve_drafts_and_require_saved_prices_before_payment(self):
        path = "/tickets/1"
        status, _, body = self.post(path, {"action": "status", "state": "closed", "state_snapshot": "open,0,0"})
        self.assertEqual(status, 200)
        self.assertIn("Choose a valid repair status", body)
        self.assertFalse(core.get_ticket(self.con, 1)["closed"])

        draft = {"state": "repaired", "state_snapshot": "open,0,0", "repair_report": "Private draft", "parts": "45.50"}
        status, _, body = self.post(path, {**draft, "action": "status"})
        self.assertEqual(status, 200)
        self.assertIn('value="45.50"', body)
        self.assertIn("Private draft", body)
        self.assertNotIn("Private draft", body.split('class="repair-print"')[1])
        ticket = core.get_ticket(self.con, 1)
        self.assertEqual((ticket["closed"], ticket["repaired"], ticket["parts_cents"]), (1, 1, 0))
        self.assertIsNone(ticket["repair_report"])

        _, _, body = self.post(path, {**ticket_snapshots(self.get(path)[2]), "action": "status", "state_snapshot": "repaired,0,0", "payment": "1", "parts": "45.50"})
        self.assertIn("Save your price changes", body)
        self.assertFalse(core.get_ticket(self.con, 1)["paid"])
        self.post(path, {**ticket_snapshots(self.get(path)[2]), "action": "status", "state_snapshot": "repaired,0,0", "pickup": "1", "payment": "1"})
        self.post(path, {"action": "status", "state_snapshot": "repaired,1,1", "pickup": "0"})
        ticket = core.get_ticket(self.con, 1)
        self.assertEqual((ticket["closed"], ticket["repaired"], ticket["picked_up"], ticket["paid"]), (0, 0, 0, 1))

        _, headers, _ = self.post(path, {**ticket_snapshots(self.get(path)[2]), "action": "prices", "parts": "45.50"},
                                    headers={"HX-Request": "true"})
        self.assertEqual(headers["hx-retarget"], "#repair-prices")
        self.assertEqual(core.get_ticket(self.con, 1)["paid"], 0)

    def test_stale_status_preserves_payment_and_replayed_return_keeps_ticket_open(self):
        path = "/tickets/2"
        core.set_toggle(self.con, 2, "paid", 1)
        form = {"action": "status", "state": "not-repaired", "payment": "0", "pickup": "1",
                "state_snapshot": "repaired,0,1", "repair_report": "Private draft"}
        _, _, body = self.post(path, form)
        self.assertIn("Status changed since this form", body)
        self.assertIn('name="state_snapshot" value="repaired,1,1"', body)
        self.assertIn('value="not-repaired" selected', body)
        self.assertIn("Private draft", body)
        self.assertEqual(core.get_ticket(self.con, 2)["paid"], 1)

        form.update(state="repaired", payment="1", pickup="0", state_snapshot="repaired,1,1")
        status, _, _ = self.post(path, form)
        self.assertEqual(status, 200)  # The report draft prevents a redirect.
        _, _, body = self.post(path, form)
        self.assertIn("Status changed since this form", body)
        self.assertFalse(core.get_ticket(self.con, 2)["closed"])

    def test_partial_report_and_price_saves_skip_catalog(self):
        snapshots = ticket_snapshots(self.get("/tickets/1")[2])
        with patch.object(inventory, "component_choices", side_effect=AssertionError("unexpected catalog query")):
            for action, fields in (("report", {"repair_report": "Report"}), ("prices", {"parts": "3.00"})):
                status, headers, body = self.post(
                    "/tickets/1", {**snapshots, "action": action, **fields}, headers={"HX-Request": "true"},
                )
                self.assertEqual(status, 200)
                self.assertEqual(headers["hx-retarget"], f"#repair-{action}")
                self.assertNotIn('id="repair-parts"', body)
                self.assertIn('id="repair-print"', body)

    def test_details_and_report_save_only_their_own_fields(self):
        form = {**ticket_snapshots(self.get("/tickets/1")[2]), "brand": "Saved device", "repair_report": "Draft report"}
        status, _, body = self.post("/tickets/1", {**form, "action": "details"})
        self.assertEqual(status, 200)
        self.assertIn("Draft report", body)
        ticket = core.get_ticket(self.con, 1)
        self.assertEqual(ticket["brand"], "Saved device")
        self.assertIsNone(ticket["repair_report"])

        status, headers, _ = self.post("/tickets/1",
            {**form, "action": "report", "brand": "Draft device"}, headers={"HX-Request": "true"})
        self.assertEqual(status, 200)
        self.assertEqual(headers["hx-retarget"], "#repair-report")
        ticket = core.get_ticket(self.con, 1)
        self.assertEqual(ticket["brand"], "Saved device")
        self.assertEqual(ticket["repair_report"], "Draft report")

    def test_new_customer_intake_and_filtered_back_link(self):
        status, _, body = self.post("/tickets/new", {
            "customer": "1", "new_customer_name": "New Person", "model": "Draft model",
        })
        self.assertEqual(status, 200)
        self.assertIn("Draft model", body)
        self.assertEqual(len(core.list_customers(self.con, "New Person")), 0)
        status, headers, _ = self.post("/tickets/new", {
            "new_customer_name": "New Person", "new_customer_phone": "555-0173",
            "model": "New device",
        })
        self.assertEqual(status, 303)
        tid = int(headers["location"].split("?")[0].split("/")[-1])
        self.assertEqual(core.list_tickets(self.con, f"#{tid}")[0]["model"], "New device")
        self.assertEqual(core.list_tickets(self.con, str(tid))[0]["id"], tid)
        _, _, body = self.get(f"/tickets/{tid}?back=%2Ftickets%2F%3Fstatus%3Dopen")
        self.assertIn('href="/tickets/?status=open"', body)
        _, _, body = self.get(f"/tickets/{tid}?back=//another.example/")
        self.assertIn('href="/tickets/">← Back to repairs', body)
