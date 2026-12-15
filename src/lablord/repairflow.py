"""Offline RepairFlow snapshots to a new LabLord review store, never a merge."""
import argparse
import sqlite3
import tempfile
from collections import Counter
from contextlib import closing
from pathlib import Path

from . import core, db


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def text(*lines):
    return "\n".join(str(line) for line in lines if line is not None and line != "")


def legacy(src, dest, customers, counts):
    for table in ("payment_quotes", "payment_transactions"):
        require(not src.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone(),
                "Legacy billing requires separate reconciliation")
    for r in src.execute("SELECT * FROM tickets ORDER BY id"):
        events = src.execute("SELECT * FROM ticket_events WHERE ticket_id=? ORDER BY id", (r["id"],))
        report = text(f"RepairFlow tickets #{r['id']} / {r['legacy_id']} — {r['stage']}",
                      *(f"{e['created_at']} {e['kind']} #{e['id']}"
                        + (f" replaces #{e['replaces_id']}" if e['replaces_id'] else "")
                        + f": {e['body']}" for e in events))
        ticket(dest, customers, r, report, r, r["closed"], r["picked_up"], False,
               r["stage"] == "repaired", 0, 0)
        counts["tickets"] += 1


def ticket(dest, customers, r, report, device, closed, returned, settled, repaired, parts, service,
           *, fee=0, paid_at=None, picked_up_at=None, waiting=False, diagnosis=None, final=None):
    require(r["customer_id"] in customers, "Missing or deleted ticket customer")
    tid = core.create_ticket(dest, customers[r["customer_id"]], device_type=r["device_type"],
                             brand=r["brand"], model=r["model"], serial=device["serial"],
                             reported_issue=r["reported_issue"], diagnosis_report=diagnosis, repair_report=final)
    core.update_prices(dest, tid, parts, service, fee)
    if closed:
        core.set_status(dest, tid, "closed")
        for field, value in (("picked_up", returned), ("paid", settled), ("repaired", repaired)):
            core.set_toggle(dest, tid, field, int(value))
    else:
        require(not (returned or settled or repaired), "Incompatible open ticket flags")
        if waiting:
            core.set_status(dest, tid, "waiting")
    dest.execute("UPDATE tickets SET created_at=datetime(?), updated_at=datetime(?), import_history=?, "
                 "paid_at=datetime(?), picked_up_at=datetime(?) WHERE id=?",
                 (r["created_at"], r["updated_at"], report, paid_at, picked_up_at, tid))


def repairs(src, dest, customers, counts):
    require(not src.execute("SELECT 1 FROM photos LIMIT 1").fetchone(), "Photos need separate migration")
    shops = {row[0] for row in src.execute("SELECT DISTINCT shop_id FROM customers")}
    require(len(shops) == 1, "Expected one shop")
    for r in src.execute("SELECT * FROM repairs ORDER BY id"):
        d = src.execute("SELECT * FROM devices WHERE id=?", (r["device_id"],)).fetchone()
        require(d and d["shop_id"] == r["shop_id"] in shops and d["customer_id"] == r["customer_id"],
                "Device or shop mismatch")
        closed = r["closed_at"] is not None
        delivery, payment = r["delivery_status"], r["payment_status"]
        require(delivery in ("in_shop", "picked_up", "shipped", "delivered"), "Unknown delivery")
        payments = src.execute("SELECT amount_cents, method, note, paid_at, datetime(paid_at) AS paid_at_utc "
                               "FROM payments WHERE repair_id=? ORDER BY id", (r["id"],)).fetchall()
        items = src.execute("SELECT * FROM parts WHERE repair_id=? ORDER BY id", (r["id"],))
        paid = sum(p["amount_cents"] for p in payments)
        parts = r["parts_price_cents"]
        fee, service = r["diagnosis_cents"], r["labour_cents"]
        total = parts + service + fee
        require(paid == r["amount_paid_cents"] and (
            (payment == "paid" and paid == total) or (payment == "free" and total == paid == 0)
            or (payment == "waived" and not paid) or (payment == "unpaid" and not paid)),
            "Partial or inconsistent payment requires reconciliation")
        require(closed or payment != "paid", "Open paid repair requires reconciliation")
        details = [f"RepairFlow repairs #{r['id']} — {r['repair_status']} / {delivery} / {payment}"]
        for field in ("intake_notes", "diagnosis_report", "final_report", "close_note", "reopen_note",
                      "waiver_reason", "promised_at", "repaired_at", "delivered_at", "closed_at", "waived_at",
                      "diagnosis_cents", "labour_cents", "parts_price_cents", "parts_cost_cents", "amount_paid_cents"):
            if r[field] is not None:
                details.append(f"{field}: {r[field]}")
        if d["notes"]:
            details.append(f"Device: {d['notes']}")
        for key in ("brand", "model", "device_type"):
            original = d["type" if key == "device_type" else key]
            if original and original != r[key]:
                details.append(f"Device {key}: {original}")
        for item in items:
            details.append(f"{item['qty']} × {item['description']} {item['part_number'] or ''}: "
                           f"{item['line_price_cents']} cents")
        for p in payments:
            details.append(f"{p['paid_at']} {p['method']}: {p['amount_cents']} cents {p['note'] or ''}")
        if payment == "waived":
            parts = service = fee = 0  # Keep the original quote only in private history.
        ticket(dest, customers, r, text(*details), d, closed, delivery != "in_shop",
               closed and payment != "unpaid", r["repair_status"] == "completed_repaired", parts, service,
               fee=fee, diagnosis=r["diagnosis_report"], final=r["final_report"],
               waiting=r["repair_status"] == "waiting_parts",
               picked_up_at=r["delivered_at"] if delivery != "in_shop" else None,
               paid_at=max((p["paid_at_utc"] for p in payments if p["paid_at_utc"]), default=None)
               if payment == "paid" else None)
        counts["repairs"] += 1


def convert(sources, output):
    counts = Counter()
    seen = set()

    def populate(dest):
        with db.transaction(dest):
            for path in sources:
                uri = Path(path).resolve().as_uri() + "?mode=ro"
                with closing(sqlite3.connect(uri, uri=True)) as src:
                    src.row_factory = sqlite3.Row
                    src.execute("PRAGMA trusted_schema=OFF")
                    src.execute("BEGIN")
                    require(src.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "Corrupt source")
                    require(not src.execute("PRAGMA foreign_key_check").fetchone(), "Broken source links")
                    tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    kinds = tables & {"tickets", "repairs"}
                    require(len(kinds) == 1 and not seen.intersection(kinds), "Expected one snapshot per format")
                    seen.update(kinds)
                    kind = kinds.pop()
                    customers = {}
                    for c in src.execute("SELECT * FROM customers ORDER BY id"):
                        if "deleted_at" in c.keys() and c["deleted_at"] is not None:
                            counts["deleted_skipped"] += 1
                            continue
                        company, notes = db.split_company(c["notes"])
                        cid = core.add_customer(dest, c["name"], phone=c["phone"], mail=c["email"],
                                                location=c["address"], company=company, notes=text(notes,
                                                f"RepairFlow {kind} customer #{c['id']}"))
                        dest.execute("UPDATE customers SET created_at=datetime(?) WHERE id=?", (c["created_at"], cid))
                        customers[c["id"]] = cid
                        counts["customers"] += 1
                    migrate = legacy if kind == "tickets" else repairs
                    migrate(src, dest, customers, counts)
            require(seen, "No source")
    output = Path(output)
    output.mkdir(mode=0o700)
    db.initialize(output, populate=populate)
    return counts

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sources", nargs="+", type=Path, help="offline SQLite snapshot, one per format")
    parser.add_argument("--output", type=Path, help="new private directory; omitted = disposable preview")
    args = parser.parse_args(argv)
    if args.output is not None:
        return convert(args.sources, args.output)
    with tempfile.TemporaryDirectory() as tmp:
        return convert(args.sources, Path(tmp) / "preview")


if __name__ == "__main__":
    print(dict(main()))
