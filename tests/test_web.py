import json
import re
import tempfile
import unittest

from lablord import core, db, inventory, seed
from lablord.web import app as web


def render_factory():
    env = web.make_env()

    def render(name, **kw):
        return env.get_template(name).render(**kw)

    return render


def ticket_snapshots(client, path):
    _, _, body = client.get(path)
    return dict(re.findall(r'name="(details_snapshot|report_snapshot|prices_snapshot)" value="([^"]+)"', body))


def delete_confirmation(body):
    return dict(re.findall(r'name="(expected_closed|delete_generation|delete_snapshot|cascade_snapshot)" value="([^"]+)"', body))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.con = db.connect(self.tmp.name)
        seed.seed(self.con)
        self.render = render_factory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.con.close)


class Guards(unittest.TestCase):
    def test_host(self):
        self.assertIsNotNone(web.check_request("GET", "evil.example", None, None))
        self.assertIsNone(web.check_request("GET", "127.0.0.1:8000", None, None))
        self.assertIsNone(web.check_request("GET", "[::1]:8000", None, None))

    def test_csrf(self):
        self.assertIsNotNone(web.check_request("POST", "127.0.0.1:8000", "http://evil.example", None))
        self.assertIsNotNone(web.check_request("POST", "127.0.0.1:8000", None, "cross-site"))
        self.assertIsNotNone(web.check_request("POST", "127.0.0.1:8000", "http://127.0.0.1:9999", None))
        self.assertIsNotNone(web.check_request("POST", "127.0.0.1:8000", "http://localhost:8000", None))
        self.assertIsNone(web.check_request("POST", "127.0.0.1:8000", "http://127.0.0.1:8000", None))
        self.assertIsNone(web.check_request("POST", "127.0.0.1:8000", None, None))


class Pages(Base):
    def test_textareas_preserve_saved_leading_newlines(self):
        core.edit_customer(self.con, 1, notes="\nNotes")
        core.edit_ticket(self.con, 1, reported_issue="\nIssue", repair_report="\nReport")
        customer = web.page_customer(self.con, self.render, 1).body
        ticket = web.page_ticket(self.con, self.render, 1).body
        for field, value, body in (("notes", "Notes", customer), ("reported_issue", "Issue", ticket),
                                   ("repair_report", "Report", ticket)):
            with self.subTest(field=field):
                # HTML consumes one initial LF after the opening tag.
                content, = re.findall(rf'<textarea[^>]* name="{field}"[^>]*>(.*?)</textarea>', body, re.S)
                self.assertEqual(content.removeprefix("\n"), "\n" + value)

    def test_dashboard(self):
        r = web.page_dashboard(self.con, self.render)
        self.assertEqual(r.status, 200)
        self.assertIn("Dashboard", r.body)

    def test_dashboard_pending_payments_link(self):
        r = web.page_dashboard(self.con, self.render)
        self.assertIn('href="/tickets/?picked=yes&amp;paid=no"', r.body)
        self.assertIn(">Unpaid</a>", r.body)
        self.assertNotIn("Who owes me", r.body)

    def test_tickets_have_no_owes_button(self):
        r = web.page_tickets(self.con, self.render)
        self.assertNotIn("Who owes me", r.body)

    def test_tickets_filters_apply_on_change(self):
        r = web.page_tickets(self.con, self.render)
        self.assertEqual(r.body.count('hx-trigger="change"'), 3)
        self.assertIn(">Find</button>", r.body)
        self.assertNotIn("Apply filters", r.body)

    def test_customers_search_is_instant_with_find_fallback(self):
        r = web.page_customers(self.con, self.render)
        self.assertIn('hx-trigger="input changed delay:150ms, search"', r.body)
        self.assertIn(">Find</button>", r.body)
        self.assertNotIn(">Search</button>", r.body)

    def test_ticket_new_picker_targets_wrapper_and_shows_phone(self):
        r = web.page_ticket_new(self.con, self.render)
        self.assertIn('hx-target="#ticket-form"', r.body)
        self.assertIn("Ada Lovelace — 555-0101", r.body)

    def test_customer_filter_is_preserved(self):
        r = web.page_tickets(self.con, self.render, customer=1)
        self.assertIn('name="customer" value="1"', r.body)

    def test_customer_repairs_are_capped(self):
        cid = core.add_customer(self.con, "Bulk")
        with self.con:
            for _ in range(501):
                self.con.execute("INSERT INTO tickets (customer_id, brand) VALUES (?, 'Acme')", (cid,))
        r = web.page_customer(self.con, self.render, cid)
        self.assertIn("Showing the first 500", r.body)

    def test_id_bounds(self):
        self.assertEqual(web._int_or_none("5"), 5)
        self.assertIsNone(web._int_or_none(str(2**63)))

    def test_ticket_forms_mark_sections(self):
        r = web.page_ticket(self.con, self.render, 1)
        self.assertIn('id="repair-work"', r.body)
        self.assertIn('name="action" value="details"', r.body)
        self.assertIn('name="action" value="prices"', r.body)

    def test_404(self):
        with self.assertRaises(web.NotFound):
            web.page_ticket(self.con, self.render, 999)

    def test_autoescape(self):
        cid = core.add_customer(self.con, "<script>x</script>")
        r = web.page_customer(self.con, self.render, cid)
        self.assertIn("&lt;script&gt;", r.body)
        self.assertNotIn("<script>x</script>", r.body)

    def test_search(self):
        r = web.page_tickets(self.con, self.render, q="phone")
        self.assertIn("ms-table--link-rows", r.body)
        self.assertIn("<td>P2</td>", r.body)

    def test_live_search_targets_page_url(self):
        # hx-select needs the results wrapper and status in the response, so the
        # live-search URL must be the page, not a bare fragment endpoint.
        r = web.page_tickets(self.con, self.render)
        self.assertIn('hx-get="/tickets/"', r.body)
        self.assertIn('hx-select="#tickets-results > *"', r.body)
        self.assertIn('id="tickets-status"', r.body)
        r = web.page_customers(self.con, self.render)
        self.assertIn('hx-get="/customers/"', r.body)
        self.assertIn('hx-select="#customers-results > *"', r.body)
        self.assertIn('id="customers-status"', r.body)

    def test_invalid_status_ignored(self):
        self.assertEqual(len(core.list_tickets(self.con, status="bogus")), 6)

    def test_limit(self):
        self.assertEqual(len(core.list_tickets(self.con, limit=2)), 2)
        self.assertEqual(len(core.list_customers(self.con, limit=1)), 1)

    def test_cap_boundary(self):
        rows, truncated = web._capped([{"id": i} for i in range(500)])
        self.assertEqual(len(rows), 500)
        self.assertFalse(truncated)
        rows, truncated = web._capped([{"id": i} for i in range(501)])
        self.assertEqual(len(rows), 500)
        self.assertTrue(truncated)


class Polish(Base):
    def test_ticket_queue_shows_one_status_and_no_total(self):
        for tid, label in ((1, "Open"), (3, "Awaiting pickup"), (2, "Payment due")):
            page = web.page_tickets(self.con, self.render, q=f"#{tid}").body
            self.assertIn(f'ticket-status">{label}</span>', page)
            self.assertEqual(page.count('ticket-status">'), 1)
            self.assertNotIn(">Total</th>", page)
        core.set_toggle(self.con, 2, "paid", 1)
        self.assertIn('ticket-status">Complete</span>', web.page_tickets(self.con, self.render, q="#2").body)
        core.set_status(self.con, 2, "open")
        self.assertIn('ticket-status">Open</span>', web.page_tickets(self.con, self.render, q="#2").body)
        self.assertIn("105.00", web.page_customer(self.con, self.render, 2).body)

    def test_result_counts_and_live_status(self):
        r = web.page_tickets(self.con, self.render)
        self.assertIn('Results (6)', r.body)
        self.assertIn('id="tickets-status"', r.body)
        r = web.page_customers(self.con, self.render)
        self.assertIn('Customers <span class="ms-muted">(4)</span>', r.body)
        self.assertIn('id="customers-status"', r.body)

    def test_clear_button_only_on_tickets(self):
        self.assertIn(">Clear</a>", web.page_tickets(self.con, self.render).body)
        self.assertIn(">Clear</a>", web.page_tickets(self.con, self.render, q="phone").body)
        self.assertNotIn(">Clear</a>", web.page_customers(self.con, self.render).body)
        self.assertNotIn(">Clear</a>", web.page_customers(self.con, self.render, q="ada").body)

    def test_ticket_meta_line(self):
        r = web.page_ticket(self.con, self.render, 1)
        self.assertIn("Updated ", r.body)
        self.assertIn("data-local-time", r.body)
        details = r.body.split('id="repair-details"')[1].split('</section>')[0]
        for item in ("Repair #1 · Acme X1", "Ada Lovelace", 'id="serial"', "Print summary"):
            self.assertIn(item, details)

    def test_delete_confirms_name_record(self):
        r = web.page_ticket(self.con, self.render, 1)
        self.assertIn("Delete repair #1", r.body)
        self.assertIn("Parts used return to stock", r.body)
        r = web.page_customer(self.con, self.render, 1)
        self.assertIn("Delete <strong>Ada Lovelace</strong>", r.body)

    def test_dashboard_out_of_stock_link(self):
        r = web.page_dashboard(self.con, self.render)
        self.assertIn("Out of stock", r.body)
        self.assertIn('href="/parts/?stock=out"', r.body)
        self.assertIn("ms-panel--link", r.body)

    def test_print_chrome_hidden(self):
        r = web.page_ticket(self.con, self.render, 1)
        self.assertIn('class="repair-print"', r.body)


class Actions(Base):
    def test_removed_ticket_part_selection_survives_rejection(self):
        from lablord import inventory
        from test_inventory_web import Client

        client = Client(web.create_app(self.tmp.name), self.tmp.name)
        pid = inventory.create_component(self.con, "Temporary part")
        path = "/tickets/1"
        self.assertIn(f'<option value="{pid}"', client.get(path)[2])
        inventory.delete_component(self.con, pid)

        for headers in ({}, {"HX-Request": "true"}):
            with self.subTest(headers=headers):
                status, _, body = client.post(path, {"action": "add-part", "part_id": str(pid), "qty": "3",
                                                     "parts_snapshot": "1"}, headers=headers)
                self.assertEqual(status, 200)
                self.assertIn(f'<option value="{pid}" selected>Part #{pid} is unavailable</option>', body)
                self.assertIn('id="qty" name="qty" type="number" min="1" step="1" value="3"', body)

    def test_ticket_freshness_changes_only_for_changed_sections(self):
        from test_inventory_web import Client

        client = Client(web.create_app(self.tmp.name), self.tmp.name)
        path = "/tickets/1"
        status, headers, body = client.get(path + "/version")
        self.assertEqual(status, 200)
        self.assertEqual(headers["cache-control"], "no-store")
        original = json.loads(body)
        self.assertEqual(set(original), {"details_snapshot", "prices_snapshot", "report_snapshot", "state_snapshot", "parts_version", "customer_version"})
        self.assertIn('name="parts_version" value="' + original["parts_version"] + '"', client.get(path)[2])

        core.edit_ticket(self.con, 1, repair_report="CLI update")
        current = json.loads(client.get(path + "/version")[2])
        self.assertEqual({key for key in original if original[key] != current[key]}, {"report_snapshot"})

        core.set_ticket_part_qty(self.con, 1, 2, 1)
        latest = json.loads(client.get(path + "/version")[2])
        self.assertEqual({key for key in current if current[key] != latest[key]}, {"parts_version"})

        core.edit_customer(self.con, 1, name="Augusta Lovelace")
        renamed = json.loads(client.get(path + "/version")[2])
        self.assertEqual({key for key in latest if latest[key] != renamed[key]}, {"customer_version"})
        self.assertIn('name="customer_version" value="' + renamed["customer_version"] + '"', client.get(path)[2])

        core.delete_customer(self.con, 1)
        anonymized = json.loads(client.get(path + "/version")[2])
        self.assertEqual({key for key in renamed if renamed[key] != anonymized[key]}, {"customer_version"})
        self.assertIn('name="customer_version" value="' + anonymized["customer_version"] + '"', client.get(path)[2])

        core.delete_ticket(self.con, 1)
        self.assertEqual(client.get(path + "/version")[0], 404)

    def test_stale_ticket_forms_preserve_drafts_without_overwriting_other_edits(self):
        from test_inventory_web import Client

        client = Client(web.create_app(self.tmp.name), self.tmp.name)
        snapshots = ticket_snapshots(client, "/tickets/1")
        self.assertEqual(len(snapshots), 3)
        core.edit_ticket(self.con, 1, brand="New CLI brand", repair_report="New CLI report")
        core.update_prices(self.con, 1, 1500, 0)
        form = {**snapshots, "brand": "Acme", "model": "Browser model", "repair_report": "Browser report",
                "parts": "0.00", "repair": "25.00"}
        for action, draft in (("details", "Browser model"), ("report", "Browser report"), ("prices", "25.00")):
            for headers in ({}, {"HX-Request": "true"}):
                status, _, body = client.post("/tickets/1", {**form, "action": action}, headers=headers)
                self.assertEqual(status, 200)
                self.assertIn("changed since this form was opened", body)
                self.assertIn(draft, body)
        ticket = core.get_ticket(self.con, 1)
        self.assertEqual((ticket["brand"], ticket["repair_report"], ticket["parts_cents"], ticket["repair_cents"]),
                         ("New CLI brand", "New CLI report", 1500, 0))

    def test_status_negotiation_and_open_gating(self):
        r = web.act_repair_action(self.con, self.render, 1,
                                  {"action": "status", "state": "repaired", "state_snapshot": "open,0,0"}, False)
        self.assertEqual(r.status, 303)
        r = web.act_repair_action(self.con, self.render, 1,
                                  {"action": "status", "state": "open", "state_snapshot": "repaired,0,0"}, True)
        self.assertEqual(r.status, 200)
        self.assertFalse(core.get_ticket(self.con, 1)["closed"])
        r = web.act_repair_action(self.con, self.render, 1,
                                  {"action": "status", "state": "open", "payment": "1", "state_snapshot": "open,0,0"}, True)
        self.assertIn("can only change while closing", r.body)
        self.assertEqual(core.get_ticket(self.con, 1)["paid"], 0)

    def test_price_lock(self):
        r = web.act_ticket_prices(self.con, self.render, 3, {"parts": "1.00", "repair": "2.00"}, True)
        self.assertIn("ms-notice--error", r.body)
        r = web.act_ticket_prices(self.con, self.render, 3, {"parts": "1.00", "repair": "2.00"}, False)
        self.assertEqual(r.status, 200)
        self.assertIn("prices are locked", r.body)
        self.assertNotIn("Location", r.headers)

    def test_price_validation_preserves(self):
        r = web.act_ticket_prices(self.con, self.render, 1, {"parts": "-5", "repair": "2.00"}, True)
        self.assertIn("ms-notice--error", r.body)
        self.assertIn("-5", r.body)

    def test_blank_price_is_rejected_not_ignored(self):
        before = core.get_ticket(self.con, 1)["repair_cents"]
        r = web.act_ticket_prices(self.con, self.render, 1, {"parts": "1.00", "repair": ""}, True)
        self.assertIn("ms-notice--error", r.body)
        self.assertNotIn("Prices updated", r.body)
        self.assertIn("enter an amount (0 for none)", r.body)
        self.assertEqual(core.get_ticket(self.con, 1)["repair_cents"], before)

    def test_prices_success_clears_paid(self):
        core.set_status(self.con, 3, "open")
        r = web.act_ticket_prices(self.con, self.render, 3, {"parts": "1.00", "repair": "2.00"}, True)
        self.assertIn("ms-notice--success", r.body)
        self.assertEqual(core.get_ticket(self.con, 3)["paid"], 0)

    def test_customer_create_validation(self):
        r = web.act_customer_create(self.con, self.render, {"name": ""}, True)
        self.assertIn("ms-error", r.body)
        ok = web.act_customer_create(self.con, self.render, {"name": "New"}, False)
        self.assertEqual(ok.status, 303)

    def test_customer_save(self):
        from test_inventory_web import Client

        client = Client(web.create_app(self.tmp.name), self.tmp.name)
        path = "/customers/1"
        snapshot = dict(re.findall(r'name="(edit_snapshot)" value="([^"]+)"', client.get(path)[2]))
        status, headers, _ = client.post(path, {**snapshot, "name": "Ada2"}, headers={"HX-Request": "true"})
        self.assertEqual(status, 200)
        self.assertEqual(headers["hx-redirect"], path + "?saved=1")
        self.assertIn("Delete <strong>Ada2</strong>", client.get(headers["hx-redirect"])[2])

    def test_ticket_save_keeps_sections_separate(self):
        web.act_ticket_save(self.con, self.render, 1, {"section": "text", "brand": "NewBrand", "repair_report": "stale"}, True)
        t = core.get_ticket(self.con, 1)
        self.assertEqual(t["brand"], "NewBrand")
        self.assertIsNone(t["repair_report"])
        web.act_ticket_save(self.con, self.render, 1, {"section": "report", "brand": "StaleBrand", "repair_report": "fixed"}, True)
        t = core.get_ticket(self.con, 1)
        self.assertEqual(t["brand"], "NewBrand")
        self.assertEqual(t["repair_report"], "fixed")

    def test_ticket_create_deleted_customer(self):
        r = web.act_ticket_create(self.con, self.render, {"customer": "999999"}, True)
        self.assertIn("That customer no longer exists.", r.body)

    def test_ticket_create_requires_customer(self):
        r = web.act_ticket_create(self.con, self.render, {"customer": ""}, True)
        self.assertIn("ms-error", r.body)

    def test_customer_delete_cascade(self):
        cid = core.add_customer(self.con, "Doomed")
        core.create_ticket(self.con, cid)
        web.act_customer_delete(self.con, self.render, cid, True, False)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM tickets WHERE customer_id=?", (cid,)).fetchone()[0], 0)
        cid2 = core.add_customer(self.con, "Keep")
        tid2 = core.create_ticket(self.con, cid2)
        web.act_customer_delete(self.con, self.render, cid2, False, False)
        self.assertIsNone(core.get_ticket(self.con, tid2)["customer_id"])

    def test_web_cascade_refuses_replaced_ticket_even_when_count_is_unchanged(self):
        from test_inventory_web import Client

        client = Client(web.create_app(self.tmp.name), self.tmp.name)
        cid = core.add_customer(self.con, "Concurrent Customer")
        original = core.create_ticket(self.con, cid)
        path = f"/customers/{cid}"
        _, _, body = client.get(path)
        match = re.search(r'name="cascade_snapshot" value="([^"]+)"', body)
        if match is None:
            self.fail("customer page did not render a cascade snapshot")
        snapshot = match[1]
        core.delete_ticket(self.con, original)
        added = core.create_ticket(self.con, cid)
        status, _, body = client.post(path + "/delete", {**delete_confirmation(body), "cascade": "1", "cascade_snapshot": snapshot})
        self.assertEqual(status, 200)
        self.assertIn("repair list changed", body)
        self.assertEqual(core.get_ticket(self.con, added)["customer_id"], cid)

    def test_customer_page_cannot_confirm_a_ticket_added_during_render(self):
        from unittest.mock import patch

        from test_inventory_web import Client

        self.con.execute("PRAGMA journal_mode=WAL").fetchone()
        cid = core.add_customer(self.con, "Concurrent Customer")
        original = core.create_ticket(self.con, cid, model="OriginalModel")
        _, original_scope = core.customer_cascade_scope(self.con, cid)
        path = f"/customers/{cid}"
        client = Client(web.create_app(self.tmp.name), self.tmp.name)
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
            _, _, body = client.get(path)
        self.assertIn("OriginalModel", body)
        self.assertNotIn("ReplacementModel", body)
        self.assertIn("Delete <strong>Concurrent Customer</strong>", body)
        self.assertIn("Also delete their repairs (1, all shown above)", body)
        snapshot, = re.findall(r'name="cascade_snapshot" value="([^"]+)"', body)
        self.assertEqual(snapshot, original_scope)
        status, _, body = client.post(path + "/delete", {**delete_confirmation(body), "cascade": "1", "cascade_snapshot": snapshot})
        self.assertEqual(status, 200)
        self.assertIn("repair list changed", body)
        self.assertEqual({row["model"] for row in core.list_tickets(self.con, customer_id=cid)},
                         {"ReplacementModel", "SecondReplacementModel"})

    def test_stale_htmx_cascade_swaps_only_repair_management(self):
        from test_inventory_web import Client

        client = Client(web.create_app(self.tmp.name), self.tmp.name)
        confirmation = delete_confirmation(client.get("/customers/1")[2])
        _, _, body = client.post("/customers/1/delete", {**confirmation, "cascade": "1", "cascade_snapshot": "stale"},
                                 headers={"HX-Request": "true"})
        self.assertIn('id="customer-repair-management"', body)
        self.assertIn("repair list changed", body)
        self.assertNotIn('id="customer-form"', body)

    def test_ticket_delete(self):
        from test_inventory_web import Client
        from lablord import inventory

        client = Client(web.create_app(self.tmp.name), self.tmp.name)
        path = "/tickets/1"
        original = client.get(path)[2]
        self.assertIn("Parts used return to stock", original)
        confirmation = delete_confirmation(original)
        before = inventory.get_component(self.con, 2)["quantity"]
        core.set_status(self.con, 1, "closed")

        status, _, body = client.post(path + "/delete", confirmation)
        self.assertEqual(status, 409)
        self.assertIn("Review the current repair before deleting", body)
        self.assertIn("Parts used stay consumed", body)
        self.assertEqual(core.get_ticket(self.con, 1)["closed"], 1)
        self.assertEqual(inventory.get_component(self.con, 2)["quantity"], before)
        self.assertEqual(client.post(path + "/delete")[0], 409)

        refreshed = delete_confirmation(body)
        self.assertEqual(client.post(path + "/delete", refreshed)[0], 303)
        self.assertEqual(client.get(path)[0], 404)
        self.assertEqual(inventory.get_component(self.con, 2)["quantity"], before)

    def test_ticket_delete_confirmation_changes_on_reset_and_survives_reopen(self):
        from pathlib import Path

        from lablord import inventory
        from test_inventory_web import Client

        path = "/tickets/1"
        original_app = Client(web.create_app(self.tmp.name), self.tmp.name)
        db_file = Path(self.tmp.name) / db.FILENAME
        before_open = db_file.read_bytes()
        original = delete_confirmation(original_app.get(path)[2])
        self.assertEqual(db_file.read_bytes(), before_open)
        self.con.close()
        db.initialize(self.tmp.name, populate=seed.seed, overwrite=True)
        same_process = delete_confirmation(original_app.get(path)[2])
        restarted_app = Client(web.create_app(self.tmp.name), self.tmp.name)
        after_restart = delete_confirmation(restarted_app.get(path)[2])

        self.assertEqual(original["expected_closed"], after_restart["expected_closed"])
        self.assertNotEqual(original, after_restart)
        self.assertNotEqual(same_process, after_restart)

        db.initialize(self.tmp.name, populate=seed.seed, overwrite=True)
        restarted_app = Client(web.create_app(self.tmp.name), self.tmp.name)
        for stale in (original, after_restart):
            status, _, body = restarted_app.post(path + "/delete", stale)
            self.assertEqual(status, 409)
            self.assertIn("Confirmation is out of date", body)

        current = db.connect(self.tmp.name, create=False)
        self.addCleanup(current.close)
        self.assertEqual(core.get_ticket(current, 1)["model"], "X1")
        self.assertEqual(inventory.get_component(current, 2)["quantity"], 178)

    def test_all_delete_forms_expire_on_reset_and_restore(self):
        import sqlite3
        from contextlib import closing
        from pathlib import Path

        from lablord import export
        from test_inventory_web import Client

        paths = ("/tickets/1", "/customers/1", "/parts/1", "/categories/1", "/locations/1")
        self.con.close()
        app = Client(web.create_app(self.tmp.name), self.tmp.name)
        first = {path: delete_confirmation(app.get(path)[2]) for path in paths}
        for path, data in first.items():
            self.assertTrue(data.get("delete_generation"), path)
        db.initialize(self.tmp.name, populate=seed.seed, overwrite=True)
        scratch = Path(self.tmp.name)
        backup = scratch / "backup.sql"
        with closing(db.connect(scratch, create=False)) as source:
            export.export(source, backup)
            generation = db.store_generation(source)
        restored = scratch / "restored"
        restored.mkdir()
        with closing(sqlite3.connect(restored / db.FILENAME)) as con:
            con.executescript(backup.read_text())
            self.assertEqual(db.store_generation(con), generation)
        reopened = Client(web.create_app(restored), restored)
        for path, old in first.items():
            with self.subTest(path=path):
                self.assertEqual(app.post(path + "/delete", old)[0], 409)
                current = delete_confirmation(app.get(path)[2])
                self.assertEqual(reopened.post(path + "/delete", current)[0], 409)
                self.assertEqual(reopened.get(path)[0], 200)

    def test_repair_actions_preserve_drafts_and_require_saved_prices_before_payment(self):
        from test_inventory_web import Client

        client = Client(web.create_app(self.tmp.name), self.tmp.name)
        path = "/tickets/1"
        status, _, body = client.post(path, {"action": "status", "state": "closed", "state_snapshot": "open,0,0"})
        self.assertEqual(status, 200)
        self.assertIn("Choose a valid repair status", body)
        self.assertFalse(core.get_ticket(self.con, 1)["closed"])

        draft = {"state": "repaired", "state_snapshot": "open,0,0", "repair_report": "Private draft", "parts": "45.50"}
        status, _, body = client.post(path, {**draft, "action": "status"})
        self.assertEqual(status, 200)
        self.assertIn('value="45.50"', body)
        self.assertIn("Private draft", body)
        self.assertNotIn("Private draft", body.split('class="repair-print"')[1])
        ticket = core.get_ticket(self.con, 1)
        self.assertEqual((ticket["closed"], ticket["repaired"], ticket["parts_cents"]), (1, 1, 0))
        self.assertIsNone(ticket["repair_report"])

        _, _, body = client.post(path, {"action": "status", "state_snapshot": "repaired,0,0", "payment": "1", "parts": "45.50"})
        self.assertIn("Save your price changes", body)
        self.assertFalse(core.get_ticket(self.con, 1)["paid"])
        client.post(path, {"action": "status", "state_snapshot": "repaired,0,0", "pickup": "1", "payment": "1"})
        client.post(path, {"action": "status", "state_snapshot": "repaired,1,1", "pickup": "0"})
        ticket = core.get_ticket(self.con, 1)
        self.assertEqual((ticket["closed"], ticket["repaired"], ticket["picked_up"], ticket["paid"]), (0, 0, 0, 1))

        _, headers, _ = client.post(path, {**ticket_snapshots(client, path), "action": "prices", "parts": "45.50"},
                                    headers={"HX-Request": "true"})
        self.assertEqual(headers["hx-retarget"], "#repair-prices")

    def test_stale_status_preserves_payment_and_replayed_return_keeps_ticket_open(self):
        from test_inventory_web import Client

        client = Client(web.create_app(self.tmp.name), self.tmp.name)
        path = "/tickets/2"
        core.set_toggle(self.con, 2, "paid", 1)
        form = {"action": "status", "state": "not-repaired", "payment": "0", "pickup": "1",
                "state_snapshot": "repaired,0,1", "repair_report": "Private draft"}
        _, _, body = client.post(path, form)
        self.assertIn("Status changed since this form", body)
        self.assertIn('name="state_snapshot" value="repaired,1,1"', body)
        self.assertIn('value="not-repaired" selected', body)
        self.assertIn("Private draft", body)
        self.assertEqual(core.get_ticket(self.con, 2)["paid"], 1)

        form.update(state="repaired", payment="1", pickup="0", state_snapshot="repaired,1,1")
        status, _, _ = client.post(path, form)
        self.assertEqual(status, 200)  # The report draft prevents a redirect.
        _, _, body = client.post(path, form)
        self.assertIn("Status changed since this form", body)
        self.assertFalse(core.get_ticket(self.con, 2)["closed"])

    def test_partial_report_and_price_saves_skip_catalog(self):
        from unittest.mock import patch

        from test_inventory_web import Client

        client = Client(web.create_app(self.tmp.name), self.tmp.name)
        snapshots = ticket_snapshots(client, "/tickets/1")
        with patch.object(inventory, "list_components", side_effect=AssertionError("unexpected catalog query")):
            for action, fields in (("report", {"repair_report": "Report"}), ("prices", {"parts": "3.00"})):
                status, headers, body = client.post(
                    "/tickets/1", {**snapshots, "action": action, **fields}, headers={"HX-Request": "true"},
                )
                self.assertEqual(status, 200)
                self.assertEqual(headers["hx-retarget"], f"#repair-{action}")
                self.assertNotIn('id="repair-parts"', body)
                self.assertIn('id="repair-print"', body)

    def test_details_and_report_save_only_their_own_fields(self):
        from test_inventory_web import Client

        client = Client(web.create_app(self.tmp.name), self.tmp.name)
        form = {**ticket_snapshots(client, "/tickets/1"), "brand": "Saved device", "repair_report": "Draft report"}
        status, _, body = client.post("/tickets/1", {**form, "action": "details"})
        self.assertEqual(status, 200)
        self.assertIn("Draft report", body)
        ticket = core.get_ticket(self.con, 1)
        self.assertEqual(ticket["brand"], "Saved device")
        self.assertIsNone(ticket["repair_report"])

        status, headers, _ = client.post("/tickets/1",
            {**form, "action": "report", "brand": "Draft device"}, headers={"HX-Request": "true"})
        self.assertEqual(status, 200)
        self.assertEqual(headers["hx-retarget"], "#repair-report")
        ticket = core.get_ticket(self.con, 1)
        self.assertEqual(ticket["brand"], "Saved device")
        self.assertEqual(ticket["repair_report"], "Draft report")

    def test_new_customer_intake_and_filtered_back_link(self):
        from test_inventory_web import Client

        client = Client(web.create_app(self.tmp.name), self.tmp.name)
        status, _, body = client.post("/tickets/new", {
            "customer": "1", "new_customer_name": "New Person", "model": "Draft model",
        })
        self.assertEqual(status, 200)
        self.assertIn("Draft model", body)
        self.assertEqual(len(core.list_customers(self.con, "New Person")), 0)
        status, headers, _ = client.post("/tickets/new", {
            "new_customer_name": "New Person", "new_customer_phone": "555-0173",
            "model": "New device",
        })
        self.assertEqual(status, 303)
        tid = int(headers["location"].split("?")[0].split("/")[-1])
        self.assertEqual(core.list_tickets(self.con, f"#{tid}")[0]["model"], "New device")
        self.assertEqual(core.list_tickets(self.con, str(tid))[0]["id"], tid)
        _, _, body = client.get(f"/tickets/{tid}?back=%2Ftickets%2F%3Fstatus%3Dopen")
        self.assertIn('href="/tickets/?status=open"', body)
        _, _, body = client.get(f"/tickets/{tid}?back=//another.example/")
        self.assertIn('href="/tickets/">← Back to repairs', body)
