import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

from lablord import core, db, inventory, money, seed
from helpers import Store


class Money(unittest.TestCase):
    def test_exact(self):
        self.assertEqual(money.parse_cents("0.10") + money.parse_cents("0.20"), money.parse_cents("0.30"))

    def test_format(self):
        self.assertEqual(money.format_cents(1234), "12.34")
        self.assertEqual(money.format_cents(5), "0.05")

    def test_reject_invalid_or_overflowing_amounts(self):
        for bad in ("-5", "12.345", "abc", "", "NaN", "1e17", "1e30", "9" * 32):
            with self.subTest(amount=bad), self.assertRaises(ValueError):
                money.parse_cents(bad)


class StateRules(Store):
    def setUp(self):
        super().setUp()
        self.cid = core.add_customer(self.con, "Test")
        self.tid = core.create_ticket(self.con, self.cid, device_type="laptop")

    def test_toggle_gated_open(self):
        for field in ("paid", "picked_up", "repaired"):
            with self.subTest(field=field), self.assertRaises(core.RuleError):
                core.set_toggle(self.con, self.tid, field, 1)

    def test_invalid_core_values_cannot_corrupt_totals_or_repair_rate(self):
        core.set_status(self.con, self.tid, "closed")
        for amount in (-1, 1.5, 2**63):
            with self.assertRaises(core.RuleError):
                core.update_prices(self.con, self.tid, 100, amount)
        with self.assertRaises(core.RuleError):
            core.set_toggle(self.con, self.tid, "repaired", 2)
        self.assertEqual(core.get_ticket(self.con, self.tid)["parts_cents"], 0)
        self.assertEqual(core.stats(self.con)["repair_rate"], 0)

    def test_auto_reopen_resets_repaired(self):
        core.set_status(self.con, self.tid, "closed")
        core.set_toggle(self.con, self.tid, "repaired", 1)
        core.set_toggle(self.con, self.tid, "picked_up", 1)
        core.set_toggle(self.con, self.tid, "picked_up", 0)
        t = core.get_ticket(self.con, self.tid)
        self.assertEqual(t["closed"], 0)
        self.assertEqual(t["repaired"], 0)
        self.assertEqual(t["picked_up"], 0)

    def test_price_lock(self):
        core.set_status(self.con, self.tid, "closed")
        core.set_toggle(self.con, self.tid, "paid", 1)
        with self.assertRaises(core.RuleError):
            core.update_prices(self.con, self.tid, 100, 200)

    def test_only_a_price_change_clears_paid(self):
        core.set_status(self.con, self.tid, "closed")
        core.set_toggle(self.con, self.tid, "paid", 1)
        core.set_status(self.con, self.tid, "open")
        core.update_prices(self.con, self.tid, 0, 0)
        self.assertEqual(core.get_ticket(self.con, self.tid)["paid"], 1)
        core.update_prices(self.con, self.tid, 100, 200)
        t = core.get_ticket(self.con, self.tid)
        self.assertEqual(t["paid"], 0)
        self.assertEqual(t["parts_cents"] + t["repair_cents"], 300)

    def test_reopen_persists_toggles(self):
        core.set_status(self.con, self.tid, "closed")
        core.set_toggle(self.con, self.tid, "picked_up", 1)
        core.set_toggle(self.con, self.tid, "paid", 1)
        core.set_status(self.con, self.tid, "open")
        t = core.get_ticket(self.con, self.tid)
        self.assertEqual(t["picked_up"], 1)
        self.assertEqual(t["paid"], 1)
        self.assertEqual(t["repaired"], 0)

    def test_price_write_waits_for_payment_and_respects_lock(self):
        tid = self.tid
        core.set_status(self.con, tid, "closed")
        started = threading.Event()

        def change_price():
            with closing(db.connect(self.root)) as con:
                started.set()
                core.update_prices(con, tid, 100, 0)

        with ThreadPoolExecutor(max_workers=1) as pool:
            with db.transaction(self.con):
                core.set_toggle(self.con, tid, "paid", 1)
                attempt = pool.submit(change_price)
                self.assertTrue(started.wait(5))
            with self.assertRaisesRegex(core.RuleError, "locked"):
                attempt.result(timeout=10)
        self.assertEqual(core.get_ticket(self.con, tid)["parts_cents"], 0)

    def test_anonymize(self):
        core.delete_customer(self.con, self.cid)
        self.assertIsNone(core.get_ticket(self.con, self.tid)["customer_id"])

    def test_cascade(self):
        core.delete_customer(self.con, self.cid, cascade=True)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM tickets").fetchone()[0], 0)


class Customers(Store):
    def test_name_required(self):
        with self.assertRaises(core.RuleError):
            core.add_customer(self.con, "   ")
        cid = core.add_customer(self.con, "Ada")
        with self.assertRaises(core.RuleError):
            core.edit_customer(self.con, cid, name="")
        self.assertEqual(core.get_customer(self.con, cid)["name"], "Ada")
        trimmed = core.add_customer(self.con, "  Grace  ")
        self.assertEqual(core.get_customer(self.con, trimmed)["name"], "Grace")


class StatsAndSeed(Store):
    def test_stats_use_one_snapshot_across_a_concurrent_commit(self):
        self.con.execute("PRAGMA journal_mode=WAL").fetchone()
        writer = db.connect(self.root)
        self.addCleanup(writer.close)
        customer = core.add_customer(self.con, "Customer")
        ticket = core.create_ticket(self.con, customer)
        part = inventory.create_component(self.con, "Test part")
        reader = self.con

        class InterleavedReader:
            committed = False

            def execute(self, *args, **kwargs):
                cursor = reader.execute(*args, **kwargs)
                if not self.committed:
                    with db.transaction(writer):
                        core.set_status(writer, ticket, "closed")
                        core.set_toggle(writer, ticket, "repaired", 1)
                        core.set_toggle(writer, ticket, "picked_up", 1)
                        inventory.adjust_quantity(writer, part, 1)
                    self.committed = True
                return cursor

        self.assertEqual(core.stats(InterleavedReader()), {
            "pending_repairs": 1, "awaiting_pickup": 0, "pending_payments": 0, "repaired_yes": 0,
            "repaired_no": 0, "repair_rate": None, "out_of_stock": 1,
        })
        self.assertEqual(core.stats(reader), {
            "pending_repairs": 0, "awaiting_pickup": 0, "pending_payments": 1, "repaired_yes": 1,
            "repaired_no": 0, "repair_rate": 1.0, "out_of_stock": 0,
        })

    def test_seed_guard(self):
        seed.seed(self.con)
        with self.assertRaises(core.RuleError):
            seed.seed(self.con)

    def test_seed_failure_rolls_back_and_reseed_does_not_reuse_ids(self):
        cid = core.add_customer(self.con, "Keep")
        with patch.object(core, "add_customer", side_effect=OSError("disk failure")), self.assertRaises(OSError):
            seed.seed(self.con, force=True)
        self.assertEqual(core.get_customer(self.con, cid)["name"], "Keep")
        seed.seed(self.con, force=True)
        self.assertGreater(core.list_customers(self.con)[0]["id"], cid)
        ticket = core.list_tickets(self.con, status="open")[-1]
        self.assertEqual(len(core.list_ticket_parts(self.con, ticket["id"])), 2)


class Search(Store):
    def test_search_injection(self):
        core.add_customer(self.con, "Safe")
        rows = core.list_customers(self.con, "'; DROP TABLE customers; --")
        self.assertEqual(rows, [])
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM customers").fetchone()[0], 1)

    def test_unicode_case(self):
        core.add_customer(self.con, "ΑΘΗΝΑ Παπαδοπούλου")
        core.add_customer(self.con, "Straße Cafe")
        core.add_customer(self.con, "Νίκη")
        for q in ("αθηνα", "ΑΘΗΝΑ", "Αθηνα", "νικη", "ΝΙΚΗ", "strasse"):
            self.assertEqual(len(core.list_customers(self.con, q)), 1, q)

    def test_customer_search_location(self):
        core.add_customer(self.con, "Location Test", location="London")
        self.assertEqual(len(core.list_customers(self.con, "london")), 1)

    def test_wildcard_escape(self):
        core.add_customer(self.con, "100% Cafe")
        core.add_customer(self.con, "Plain Cafe")
        self.assertEqual(len(core.list_customers(self.con, "%")), 1)
        self.assertEqual(len(core.list_customers(self.con, "100%")), 1)

    def test_ticket_search_unicode(self):
        cid = core.add_customer(self.con, "Νίκη")
        core.create_ticket(self.con, cid, device_type="Φορητός", brand="Acme", reported_issue="οθόνη")
        self.assertEqual(len(core.list_tickets(self.con, "φορητός")), 1)
        self.assertEqual(len(core.list_tickets(self.con, "ΦΟΡΗΤΟΣ")), 1)
        self.assertEqual(len(core.list_tickets(self.con, "'; DROP TABLE tickets; --")), 0)

    def test_ticket_search_all_text_fields(self):
        cid = core.add_customer(self.con, "C")
        tid = core.create_ticket(self.con, cid, device_type="laptop", brand="Acme", model="X1", serial="SN-9", reported_issue="no power")
        core.edit_ticket(self.con, tid, repair_report="replaced the flux capacitor")
        for q in ("laptop", "acme", "x1", "sn-9", "power", "capacitor"):
            self.assertEqual(len(core.list_tickets(self.con, q)), 1, q)
