import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from lablord import core, db


class Migration(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.src = Path(temp.name) / "old.db"
        self.out = Path(temp.name) / "review"
        with closing(sqlite3.connect(self.src)) as con:
            con.executescript("""
                CREATE TABLE customers AS SELECT 7 id,'Alex' name,'12' phone,'a@example.org' email,
                    'Town' address,'company: AmpCo' notes,'2025-01-02T03:04:05Z' created_at;
                CREATE TABLE tickets AS SELECT 8 id,7 customer_id,'Amp' device_type,'A' brand,'B' model,
                    'S' serial,'Noise' reported_issue,'repaired' stage,1 closed,0 picked_up,
                    '2025-01-03T03:04:05Z' created_at,'2025-01-04T03:04:05Z' updated_at,'old' legacy_id;
                CREATE TABLE ticket_events AS SELECT 1 id,8 ticket_id,'work' kind,'Fixed' body,
                    NULL replaces_id,'2025-01-04' created_at;
                CREATE TABLE payment_transactions(id);
                CREATE TABLE payment_quotes(id);
            """)

    def test_import_history_marks_actual_import_not_fictional_past_edits(self):
        from lablord.repairflow import convert
        convert([self.src], self.out)
        with closing(db.connect(self.out, create=False)) as con:
            entries = con.execute("SELECT source, occurred_at FROM record_history WHERE kind='tickets'").fetchall()
            self.assertTrue(entries)
            self.assertEqual({row['source'] for row in entries}, {'import'})
            self.assertTrue(all(not row['occurred_at'].startswith('2025-01-03') for row in entries))

    def test_legacy(self):
        from lablord.repairflow import convert
        convert([self.src], self.out)
        with closing(db.connect(self.out, create=False)) as con:
            row = con.execute("SELECT t.*,c.mail FROM tickets t JOIN customers c ON c.id=t.customer_id").fetchone()
            self.assertEqual((row["mail"], row["created_at"], row["repaired"], row["paid"]),
                             ("a@example.org", "2025-01-03 03:04:05", 1, 0))
            self.assertIn("Fixed", row["import_history"])
            self.assertFalse(row["repair_report"])
            for query in ("repairflow tickets #8", "work #1"):
                self.assertEqual([t["id"] for t in core.list_tickets(con, search=query)], [row["id"]])
        with self.assertRaises(FileExistsError):
            convert([self.src], self.out)

    def make_repairs(self):
        second = self.src.with_name("other.db")
        with closing(sqlite3.connect(second)) as con:
            con.execute("ATTACH ? AS old", (str(self.src),))
            con.executescript("""
                CREATE TABLE customers AS SELECT *,1 shop_id,NULL deleted_at FROM old.customers;
                CREATE TABLE devices AS SELECT 1 id,1 shop_id,7 customer_id,'XYZ' serial,NULL notes,
                    'Amp' type,'A' brand,'B' model;
                CREATE TABLE repairs AS SELECT *,1 shop_id,1 device_id,'completed_repaired' repair_status,
                    'shipped' delivery_status,'paid' payment_status,'2025-01-04' closed_at,
                    20 diagnosis_cents,30 labour_cents,50 parts_price_cents,100 amount_paid_cents,
                    NULL intake_notes,'Internal' diagnosis_report,'Done' final_report,NULL close_note,
                    NULL reopen_note,NULL waiver_reason,NULL promised_at,NULL delivered_at,
                    NULL repaired_at,NULL waived_at,0 parts_cost_cents FROM old.tickets;
                CREATE TABLE payments AS SELECT 8 repair_id,100 amount_cents,'cash' method,NULL note,
                    '2025-01-04' paid_at,1 id;
                CREATE TABLE parts(id,repair_id,description,part_number,qty,line_price_cents);
                CREATE TABLE photos(id);
            """)
        return second

    def test_open_paid_repair_is_rejected(self):
        from lablord.repairflow import convert
        second = self.make_repairs()
        with closing(sqlite3.connect(second)) as con:
            con.execute("UPDATE repairs SET closed_at=NULL, delivery_status='in_shop', repair_status='in_progress'")
            con.commit()
        with self.assertRaisesRegex(ValueError, "Open paid repair"):
            convert([second], self.out)
        self.assertFalse((self.out / db.FILENAME).exists())

    def test_open_free_repair_is_accepted(self):
        from lablord.repairflow import convert
        second = self.make_repairs()
        with closing(sqlite3.connect(second)) as con:
            con.executescript("""
                UPDATE repairs SET closed_at=NULL, delivery_status='in_shop', repair_status='pending',
                    payment_status='free', amount_paid_cents=0, diagnosis_cents=0, labour_cents=0, parts_price_cents=0;
                DELETE FROM payments;
            """)
        convert([second], self.out)
        with closing(db.connect(self.out, create=False)) as con:
            row = con.execute("SELECT closed,paid,parts_cents,repair_cents FROM tickets").fetchone()
            self.assertEqual(tuple(row), (0, 0, 0, 0))

    def test_repairs(self):
        from lablord.repairflow import convert
        second = self.make_repairs()
        convert([self.src, second], self.out)
        with closing(db.connect(self.out, create=False)) as con:
            self.assertEqual(con.execute("SELECT count(DISTINCT customer_id) FROM tickets").fetchone()[0], 2)
            row = con.execute("SELECT parts_cents,repair_cents,paid,picked_up FROM tickets WHERE serial='XYZ'").fetchone()
            self.assertEqual(tuple(row), (50, 30, 1, 1))
            info = con.execute("SELECT * FROM tickets WHERE serial='XYZ'").fetchone()
            self.assertEqual(info["diagnosis_cents"], 20)
            self.assertEqual(info["repair_report"], "Done")
            self.assertEqual(info["diagnosis_report"], "Internal")
            self.assertEqual(info["paid_at"], "2025-01-04 00:00:00")
            self.assertIsNone(info["picked_up_at"])
            self.assertEqual(con.execute("SELECT count(*) FROM customers WHERE company='AmpCo'").fetchone()[0], 2)

    def test_latest_payment_is_compared_in_utc(self):
        from lablord.repairflow import convert
        second = self.make_repairs()
        with closing(sqlite3.connect(second)) as con:
            con.executescript("""
                UPDATE payments SET amount_cents=60, paid_at='2025-01-04T09:00:00-01:00';
                INSERT INTO payments VALUES (8,40,'cash',NULL,'2025-01-04T10:00:00+03:00',2);
            """)
        convert([second], self.out)
        with closing(db.connect(self.out, create=False)) as con:
            row = con.execute("SELECT paid_at, import_history FROM tickets").fetchone()
            self.assertEqual(row["paid_at"], "2025-01-04 10:00:00")
            self.assertIn("2025-01-04T09:00:00-01:00", row["import_history"])

    def test_preview_and_rejection(self):
        from lablord.repairflow import main
        before = self.src.read_bytes()
        self.assertEqual(main([str(self.src)])["tickets"], 1)
        self.assertEqual(self.src.read_bytes(), before)
        with self.assertRaises(ValueError):
            main([str(self.src), str(self.src), "--output", str(self.out)])
        self.assertFalse((self.out / db.FILENAME).exists())
