import re
import sqlite3
from contextlib import closing

from helpers import Scratch, Store, WebCase
from lablord import core, db


class Upgrade(Scratch):
    def test_v5_import_becomes_private_without_guessing_event_dates(self):
        with closing(sqlite3.connect(self.root / db.FILENAME)) as old:
            old.executescript(db.SCHEMA + db.MIGRATE_4_TO_5)
            old.execute("INSERT INTO customers(name,notes) VALUES ('Test',?)",
                        ("Regular\nCompany: Parts Co\nRepairFlow repairs customer #1",))
            for report in ("RepairFlow repairs #4 — waiting_parts / in_shop / free\nprivate",
                           "RepairFlow tickets #7 / 1 — new\nprivate", "Tested OK"):
                old.execute("INSERT INTO tickets(customer_id,repair_report) VALUES (1,?)", (report,))
            raw = ("RepairFlow repairs #8 — completed_repaired / picked_up / paid\n"
                   "diagnosis_report: Internal\nSecond line\nfinal_report: Ready\nTested\n"
                   "closed_at: 2025-01-03\ndiagnosis_cents: 500\nlabour_cents: 2000\n"
                   "parts_price_cents: 100\nparts_cost_cents: 10\namount_paid_cents: 2600")
            old.execute("INSERT INTO tickets(customer_id,repair_report,repair_cents,parts_cents,closed,paid) "
                        "VALUES (1,?,2500,100,1,1)", (raw,))
            prefixed = ("\n" + raw, "Operator note: " + raw,
                        "Operator note\nRepairFlow tickets #17 / 1 — new\nprivate")
            old.executemany("INSERT INTO tickets(customer_id,repair_report) VALUES (1,?)",
                            ((report,) for report in prefixed))
            old.commit()
        for _ in range(2):
            with closing(db.connect(self.root, create=False)) as con:
                self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
                customer = core.get_customer(con, 1)
                self.assertEqual(customer["company"], "Parts Co")
                self.assertIn("Regular", customer["notes"])
                self.assertNotIn("Company:", customer["notes"])
                for tid in (1, 2):
                    row = core.get_ticket(con, tid)
                    self.assertIn("private", row["import_history"])
                    self.assertFalse(row["repair_report"])
                    self.assertIsNone(row["paid_at"])
                    self.assertEqual(row["waiting_parts"], tid == 1)
                self.assertEqual(core.get_ticket(con, 3)["repair_report"], "Tested OK")
                row = core.get_ticket(con, 4)
                self.assertEqual(row["import_history"], raw)
                self.assertEqual(row["diagnosis_report"], "Internal\nSecond line")
                self.assertEqual(row["repair_report"], "Ready\nTested")
                self.assertTrue(row["report_needs_review"])
                self.assertEqual((row["diagnosis_cents"], row["repair_cents"]), (500, 2000))
                for tid, report in enumerate(prefixed, start=5):
                    with self.subTest(tid=tid):
                        row = core.get_ticket(con, tid)
                        self.assertEqual(row["import_history"], report)
                        self.assertFalse(row["repair_report"])

    def test_v5_backup_can_be_restored_and_upgraded(self):
        from lablord import backup
        with closing(sqlite3.connect(self.root / db.FILENAME)) as con:
            con.executescript(db.SCHEMA + db.MIGRATE_4_TO_5)
            backup.create(con, self.root / "archive")
        restored = backup.restore(self.root / "archive", self.root / "restored")
        with closing(db.connect(restored, create=False)) as con:
            self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)

    def test_edited_total_and_ambiguous_labels_are_not_reinterpreted(self):
        with closing(sqlite3.connect(self.root / db.FILENAME)) as old:
            old.executescript(db.SCHEMA + db.MIGRATE_4_TO_5)
            history = ("RepairFlow repairs #9 — completed_repaired / shipped / paid\n"
                       "final_report: Done\ndiagnosis_cents: 500\nlabour_cents: 0\n"
                       "parts_price_cents: 0\nparts_cost_cents: 0\namount_paid_cents: 500")
            for report in (history, history.replace("Done", "Done\nfinal_report: second")):
                old.execute("INSERT INTO tickets(repair_report,repair_cents) VALUES (?,100)", (report,))
            old.commit()
        with closing(db.connect(self.root, create=False)) as con:
            self.assertEqual(core.get_ticket(con, 1)["diagnosis_cents"], 0)
            self.assertEqual(core.get_ticket(con, 1)["repair_cents"], 100)
            self.assertFalse(core.get_ticket(con, 2)["repair_report"])
            self.assertIn("second", core.get_ticket(con, 2)["import_history"])


class Bench(Store):
    def setUp(self):
        super().setUp()
        self.tid = core.create_ticket(self.con, core.add_customer(self.con, "Shop"))

    def row(self):
        return core.get_ticket(self.con, self.tid)

    def test_times_follow_transitions_not_repeated_saves(self):
        core.set_status(self.con, self.tid, "closed")
        for field in ("paid", "picked_up"):
            core.set_toggle(self.con, self.tid, field, 1)
            self.assertTrue(self.row()[field + "_at"])
        self.con.execute("UPDATE tickets SET paid_at='2001-01-01',picked_up_at='2001-01-01'")
        for field in ("paid", "picked_up"):
            core.set_toggle(self.con, self.tid, field, 1)
            self.assertEqual(self.row()[field + "_at"], "2001-01-01")
        core.set_toggle(self.con, self.tid, "picked_up", 0)
        self.assertIsNone(self.row()["picked_up_at"])
        self.assertTrue(self.row()["paid_at"])
        core.update_prices(self.con, self.tid, 1, 2)
        self.assertIsNone(self.row()["paid_at"])
    def test_waiting_and_overdue_are_open_subsets(self):
        self.command("tickets", "set", "1", "--status", "waiting")
        self.assertTrue(self.row()["waiting_parts"])
        self.assertEqual(len(core.list_tickets(self.con, status="open")), 1)
        self.assertEqual(len(self.cli_json("tickets", "list", "--status", "waiting")), 1)
        self.assertFalse(core.list_tickets(self.con, status="overdue"))
        self.con.execute("UPDATE tickets SET created_at=datetime('now','-7 days')")
        self.assertEqual(core.list_tickets(self.con, status="overdue")[0]["days_open"], 7)
        core.set_status(self.con, 1, "closed")
        self.assertFalse(self.row()["waiting_parts"])
        self.assertFalse(core.list_tickets(self.con, status="overdue"))

    def test_diagnosis_is_a_distinct_locked_charge(self):
        self.command("tickets", "edit", "1", "--diagnosis", "20.00", "--diagnosis-report", "Internal",
                     "--parts", "1.25", "--repair", "2.50", "--report", "Fixed")
        row = self.cli_json("tickets", "show", "1")
        self.assertEqual(row["total_cents"], 2375)
        self.assertEqual(row["diagnosis_report"], "Internal")
        self.assertEqual(row["repair_report"], "Fixed")
        core.update_prices(self.con, 1, 200, 300)
        self.assertEqual(self.row()["diagnosis_cents"], 2000)
        core.set_status(self.con, 1, "closed")
        core.set_toggle(self.con, 1, "paid", 1)
        with self.assertRaises(core.RuleError):
            core.update_prices(self.con, 1, 200, 300, 100)


    def test_company_is_editable_and_searchable(self):
        self.command("customers", "edit", "1", "--company", "Parts & Co")
        self.assertEqual(self.cli_json("customers", "list", "--search", "PARTS")[0]["company"], "Parts & Co")
        self.assertEqual(core.list_tickets(self.con, search="parts & co")[0]["id"], self.tid)


class BenchPage(WebCase):
    def test_print_hides_private_sections_without_has_support(self):
        css = self.get("/static/style.css")[2]
        print_css = css.rsplit("@media print", 1)[1]
        hidden = set()
        for selectors in re.findall(r"([^{}]+)\{\s*display:\s*none\b", print_css):
            if ":has(" not in selectors:  # Older browsers discard the entire selector list.
                hidden.update(s.strip() for s in selectors.split(","))
        for selector in (".repair-ticket .repair-screen", "#ticket-update", "#session-warning", "#photos", "#photo-view",
                         ".record-history", ".catalogue-editor"):
            self.assertIn(selector, hidden)

    def test_private_notes_are_searchable_but_not_printed(self):
        path = "/tickets/1"
        body = self.get(path)[2]
        self.assertIn('name="diagnosis_report"', body)
        snapshot = re.search(r'name="report_snapshot" value="([^"]+)"', body)[1]
        form = dict(action="report", report_snapshot=snapshot, diagnosis_report="Supplier cost",
                    repair_report="Checked output")
        self.post(path, form)
        self.assertEqual(core.get_ticket(self.con, 1)["diagnosis_report"], "Supplier cost")
        self.assertEqual(len(core.list_tickets(self.con, search="supplier cost")), 1)
        printed = self.get(path)[2].split('id="repair-print"')[1].split('</article>')[0]
        self.assertIn("Checked output", printed)
        self.assertNotIn("Supplier cost", printed)
        core.edit_ticket(self.con, 1, diagnosis_report="Fresh")
        self.post(path, form)
        self.assertEqual(core.get_ticket(self.con, 1)["diagnosis_report"], "Fresh")
    def test_waiting_queue_and_dates(self):
        tid = core.create_ticket(self.con, core.add_customer(self.con, "Bench"), model="SignalGenerator")
        path = f"/tickets/{tid}"
        self.con.execute("UPDATE tickets SET created_at=datetime('now','-9 days') WHERE id=?", (tid,))
        self.con.commit()
        self.post(path, dict(action="status", state_snapshot="open,0,0", state="waiting"))
        self.assertTrue(core.get_ticket(self.con, tid)["waiting_parts"])
        self.assertIn("Waiting for parts", self.get("/tickets/?status=waiting")[2])
        self.assertIn("Overdue", self.get("/")[2])
        self.assertIn("SignalGenerator", self.get("/tickets/?status=overdue")[2])
        snapshot = re.search(r'name="prices_snapshot" value="([^"]+)"', self.get(path)[2])[1]
        self.post(path, dict(action="status", state_snapshot="waiting,0,0", state="repaired", payment="1",
                             pickup="1", prices_snapshot=snapshot))
        current = core.get_ticket(self.con, tid)
        self.assertFalse(current["waiting_parts"])
        for field in ("picked_up_at", "paid_at"):
            self.assertTrue(current[field])
            self.assertIn(current[field], self.get(path)[2])
        self.assertNotIn("SignalGenerator", self.get("/tickets/?status=waiting")[2])

    def test_company_and_diagnosis_print_boundary(self):
        cid = core.add_customer(self.con, "Lee", company="Amplifier Co")
        tid = core.create_ticket(self.con, cid, diagnosis_report="Private diagnosis", repair_report="Checked")
        path = f"/tickets/{tid}"
        self.assertIn("Amplifier Co", self.get(f"/customers/{cid}")[2])
        self.assertIn("Amplifier Co", self.get("/tickets/new")[2])
        body = self.get(path)[2]
        self.assertIn('name="diagnosis"', body)
        snapshot = re.search(r'name="prices_snapshot" value="([^"]+)"', body)[1]
        self.post(path, dict(action="prices", prices_snapshot=snapshot, parts="1", repair="2", diagnosis="5"))
        self.assertEqual(core.get_ticket(self.con, tid)["diagnosis_cents"], 500)
        printed = self.get(path)[2].split('id="repair-print"')[1].split('</article>')[0]
        self.assertIn("Amplifier Co", printed)
        self.assertIn("5.00", printed)
        self.assertIn("8.00", printed)
        self.assertNotIn("Private diagnosis", printed)
        self.assertIn("Checked", printed)

    def test_inferred_final_report_requires_approval_to_print(self):
        self.con.execute("UPDATE tickets SET report_needs_review=1, repair_report='Candidate', "
                         "import_history='Private history' WHERE id=1")
        self.con.commit()
        path = "/tickets/1"
        body = self.get(path)[2]
        self.assertNotIn("Candidate", body.split('id="repair-print"')[1].split('</article>')[0])
        snapshot = re.findall(r'name="report_snapshot" value="([^"]+)"', body)[0]
        self.post(path, dict(action="report", report_snapshot=snapshot, repair_report="Candidate",
                             diagnosis_report="New diagnosis", approve_report="0"))
        self.assertEqual(core.get_ticket(self.con, 1)["diagnosis_report"], "New diagnosis")
        body = self.get(path)[2]
        self.assertNotIn("Candidate", body.split('id="repair-print"')[1].split('</article>')[0])
        snapshot = re.findall(r'name="report_snapshot" value="([^"]+)"', body)[0]
        self.post(path, dict(action="report", report_snapshot=snapshot, repair_report="Candidate",
                             approve_report="1"))
        printed = self.get(path)[2].split('id="repair-print"')[1].split('</article>')[0]
        self.assertIn("Candidate", printed)
        self.assertNotIn("Private history", printed)

    def test_company_at_intake(self):
        self.post("/tickets/new", {"new_customer_name": "Test shop", "new_customer_company": "ACME"})
        self.assertEqual(core.list_customers(self.con, search="Test shop")[0]["company"], "ACME")
