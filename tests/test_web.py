import tempfile
import unittest

from lablord import core, db, seed
from lablord.web import app as web


def render_factory():
    env = web.make_env()

    def render(name, **kw):
        return env.get_template(name).render(**kw)

    return render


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
    def test_state_negotiation(self):
        h = web.act_ticket_state(self.con, self.render, 1, {"status": "closed"}, True)
        self.assertEqual(h.status, 200)
        n = web.act_ticket_state(self.con, self.render, 1, {"status": "open"}, False)
        self.assertEqual(n.status, 303)

    def test_state_gating(self):
        web.act_ticket_state(self.con, self.render, 1, {"status": "open", "paid": "1"}, True)
        self.assertEqual(core.get_ticket(self.con, 1)["paid"], 0)
        web.act_ticket_state(self.con, self.render, 2, {"status": "closed", "picked_up": "1", "paid": "1"}, True)
        self.assertEqual(core.get_ticket(self.con, 2)["paid"], 1)

    def test_state_return_auto_reopens(self):
        web.act_ticket_state(self.con, self.render, 2, {"status": "closed", "picked_up": "1"}, True)
        web.act_ticket_state(self.con, self.render, 2, {"status": "closed"}, True)
        t = core.get_ticket(self.con, 2)
        self.assertEqual(t["closed"], 0)
        self.assertEqual(t["picked_up"], 0)

    def test_unsaved_text_preserved_on_state(self):
        form = {"status": "closed", "paid": "1", "repair_report": "unsaved note", "brand": "TypedBrand"}
        r = web.act_ticket_state(self.con, self.render, 2, form, True)
        self.assertIn("unsaved note", r.body)
        self.assertIn("TypedBrand", r.body)

    def test_state_return_applies_payment_change(self):
        core.set_toggle(self.con, 3, "picked_up", 1)
        web.act_ticket_state(self.con, self.render, 3,
                             {"status": "closed", "picked_up": "0", "paid": "0", "repaired": "0"}, False)
        t = core.get_ticket(self.con, 3)
        self.assertEqual((t["closed"], t["picked_up"], t["paid"], t["repaired"]), (0, 0, 0, 0))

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

    def test_prices_success_clears_paid(self):
        web.act_ticket_state(self.con, self.render, 3, {"status": "open"}, False)
        r = web.act_ticket_prices(self.con, self.render, 3, {"parts": "1.00", "repair": "2.00"}, True)
        self.assertIn("ms-notice--success", r.body)
        self.assertEqual(core.get_ticket(self.con, 3)["paid"], 0)

    def test_customer_create_validation(self):
        r = web.act_customer_create(self.con, self.render, {"name": ""}, True)
        self.assertIn("ms-error", r.body)
        ok = web.act_customer_create(self.con, self.render, {"name": "New"}, False)
        self.assertEqual(ok.status, 303)

    def test_customer_save(self):
        r = web.act_customer_save(self.con, self.render, 1, {"name": "Ada2"}, False)
        self.assertEqual(r.status, 303)
        self.assertEqual(core.get_customer(self.con, 1)["name"], "Ada2")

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

    def test_ticket_delete(self):
        web.act_ticket_delete(self.con, self.render, 1, False)
        with self.assertRaises(web.NotFound):
            web.page_ticket(self.con, self.render, 1)

    def test_repair_actions_preserve_drafts_and_require_saved_prices_before_payment(self):
        from test_inventory_web import Client

        client = Client(web.create_app(self.tmp.name))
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

        _, headers, _ = client.post(path, {"action": "prices", "parts": "45.50"}, headers={"HX-Request": "true"})
        self.assertEqual(headers["hx-retarget"], "#repair-prices")

    def test_stale_status_preserves_payment_and_replayed_return_keeps_ticket_open(self):
        from test_inventory_web import Client

        client = Client(web.create_app(self.tmp.name))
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

        client = Client(web.create_app(self.tmp.name))
        with patch.object(web.inventory, "list_components", side_effect=AssertionError("unexpected catalog query")):
            for action, fields in (("report", {"repair_report": "Report"}), ("prices", {"parts": "3.00"})):
                status, headers, body = client.post(
                    "/tickets/1", {"action": action, **fields}, headers={"HX-Request": "true"},
                )
                self.assertEqual(status, 200)
                self.assertEqual(headers["hx-retarget"], f"#repair-{action}")
                self.assertNotIn('id="repair-parts"', body)
                self.assertIn('id="repair-print"', body)

    def test_details_and_report_save_only_their_own_fields(self):
        from test_inventory_web import Client

        client = Client(web.create_app(self.tmp.name))
        form = {"brand": "Saved device", "repair_report": "Draft report"}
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

        client = Client(web.create_app(self.tmp.name))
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
