"""Private record history. Only LabLord connections install these TEMP triggers.

Capture database values, including changes made by foreign keys. Migrations and
raw backup restores run before installation and never create synthetic edits.
"""

import json
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from uuid import uuid4

from . import money


_action = ContextVar("history_action", default=None)


@contextmanager
def action():
    token = _action.set(uuid4().hex)
    try:
        yield
    finally:
        _action.reset(token)


def _log(con, source, kind, rid, event, changes, related=None, related_id=None):
    con.execute(
        "INSERT INTO record_history(action_id, source, kind, record_id, event, changes, related, related_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (_action.get() or uuid4().hex, source, kind, rid, event, json.dumps(changes, ensure_ascii=False),
         related, related_id),
    )


def catalogue_event(con, source, mid, event, old, new):
    # The catalogue has one timeline, including edits to models without repairs.
    path = " / ".join(old[field] or "—" for field in ("device_type", "brand", "model"))
    _log(con, source, "devices", 0, f"Model #{mid} · {event} · {path}", _diff(old, new))


def _diff(old, new):
    # A browser posts an empty string for a blank optional field stored as NULL.
    # Neither is a change from the other. Preserve real clears and numeric zeros.
    return {k: (old.get(k), new.get(k)) for k in dict.fromkeys((*old, *new))
            if old.get(k) != new.get(k) and {old.get(k), new.get(k)} != {None, ""}}


_movement = ContextVar("history_movement", default=None)


@contextmanager
def movement(ticket, event):
    token = _movement.set((ticket, event))
    try:
        yield
    finally:
        _movement.reset(token)


_REFERENCES = {"locations": "location", "categories": "category"}


def _reference_change(con, source, table, old, new):
    # Before DELETE the old name is still available; SET NULL follows later.
    if not old or old["name"] == new.get("name"):
        return
    name = _REFERENCES[table]
    changes = {name: (old["name"], new.get("name"))}
    if not new:
        changes[name + "_id"] = (old["id"], None)
    for (pid,) in con.execute(f"SELECT id FROM components WHERE {name}_id=?", (old["id"],)):
        _log(con, source, "parts", pid, name.title() + (" renamed" if new else " removed"), changes)


def _redact_deleted(con, kind, rid):
    # Keep the operational facts, not an undeletable copy of private text.
    retain = {"used", "closed", "waiting_parts", "repaired", "paid", "paid_at", "picked_up", "picked_up_at",
              "parts_cents", "repair_cents", "diagnosis_cents", "report_needs_review"}
    rows = con.execute("SELECT id, changes FROM record_history WHERE kind=? AND record_id=?",
                       (kind, rid)).fetchall()
    for key, raw in rows:
        changes = json.loads(raw)
        kept = {field: pair for field, pair in changes.items() if field in retain}
        if kept != changes:
            con.execute("UPDATE record_history SET changes=? WHERE id=?", (json.dumps(kept), key))


def _record(con, source, table, old, new):
    if table in _REFERENCES:
        return _reference_change(con, source, table, old, new)
    row = new or old
    if table == "ticket_photos":
        changes = _diff(old, new)
        for field in ("id", "ticket_id"):
            changes.pop(field, None)
        if changes:
            event = "added" if not old else "removed" if not new else "edited"
            _log(con, source, "tickets", row["ticket_id"], f"Photo #{row['id']} {event}", changes)
        return
    if table == "ticket_parts":
        used = old.get("quantity", 0), new.get("quantity", 0)
        if used[0] != used[1]:
            _log(con, source, "tickets", row["ticket_id"], "Parts used", {"used": used},
                 "parts", row["component_id"])
        return
    rid = row["id"]
    if table == "components":
        if _movement.get():
            ticket, event = _movement.get()
            _log(con, source, "parts", rid, event, _diff(old, new), "tickets" if ticket else None, ticket)
            return
        table = "parts"
    if table == "tickets" and old.get("customer_id") != new.get("customer_id"):
        for row, event in ((old, "Ticket unlinked"), (new, "Ticket linked")):
            if row.get("customer_id"):
                _log(con, source, "customers", row["customer_id"], event, {}, "tickets", rid)
    if not new:
        if table != "parts":
            _redact_deleted(con, table, rid)
        _log(con, source, table, rid, "Deleted", {})
        return
    changes = _diff(old, new)
    changes.pop("id", None)
    if table == "parts":
        for ref, name in _REFERENCES.items():
            key = name + "_id"
            if key not in changes:
                continue
            labels = []
            for value in changes[key]:
                label = con.execute(f"SELECT name FROM {ref} WHERE id=?", (value,)).fetchone()
                labels.append(label[0] if label else None)
            if changes[key][0] and labels[0] is None:
                del changes[key]  # The parent deletion already recorded this SET NULL.
            else:
                changes[name] = labels
    if changes:
        _log(con, source, table, rid, "Updated" if old else "Created", changes)


# Explicit projections exclude internal timestamps and sensitive file metadata.
_FIELDS = {
    "locations": "id name",
    "categories": "id name",
    "components": "id name category_id location_id quantity value package notes datasheet_url",
    "ticket_parts": "ticket_id component_id quantity",
    "ticket_photos": "id ticket_id stage caption",
    "customers": "id name phone mail location notes company",
    "tickets": ("id customer_id device_type brand model serial reported_issue diagnosis_report repair_report "
                "report_needs_review closed waiting_parts repaired picked_up paid picked_up_at paid_at "
                "diagnosis_cents parts_cents repair_cents"),
}


def install(con, source):
    # Trigger identifiers and column lists come only from the fixed schema map.
    # The callback writes on this connection, inside the originating statement.
    def capture(table, op, *values):
        keys = _FIELDS[table].split()
        old = {} if op == "INSERT" else dict(zip(keys, values))
        new = {} if op == "DELETE" else dict(zip(keys, values[-len(keys):]))
        _record(con, source, table, old, new)

    con.create_function("ll_capture", -1, capture)
    for table, fields in _FIELDS.items():
        for op, sides in (("INSERT", ["NEW"]), ("UPDATE", ["OLD", "NEW"]), ("DELETE", ["OLD"])):
            args = ", ".join(f"{side}.{field}" for side in sides for field in fields.split())
            timing = "BEFORE" if op == "DELETE" and table in _REFERENCES else "AFTER"
            con.execute(f"CREATE TEMP TRIGGER track_{table}_{op} {timing} {op} ON main.{table} "
                        f"BEGIN SELECT ll_capture('{table}', '{op}', {args}); END")


def page(con, kind, rid, *, before=None, limit=30):
    rows = con.execute(
        "SELECT * FROM record_history WHERE kind=? AND record_id=? AND id<? ORDER BY id DESC LIMIT ?",
        (kind, rid, before if before is not None else 2**63 - 1, limit + 1),
    ).fetchall()
    entries = [dict(row) for row in rows[:limit]]
    for entry in entries:
        entry["changes"] = json.loads(entry["changes"])
    started = con.execute("SELECT occurred_at FROM record_history WHERE kind='system' AND record_id=0").fetchone()[0]
    return {"started": started, "entries": entries, "next": entries[-1]["id"] if len(rows) > limit else None}


RECORDS = {"customers": "customers", "tickets": "tickets", "parts": "components"}
_LABELS = {"mail": "Email", "used": "Quantity used", "quantity": "Stock", "closed": "Status",
           "waiting_parts": "Waiting for parts", "repair_cents": "Labour", "parts_cents": "Parts charge",
           "diagnosis_cents": "Diagnosis charge", "report_needs_review": "Awaiting report approval",
           "repair_report": "Final report", "diagnosis_report": "Diagnosis", "customer_id": "Customer"}


def _display(key, value):
    if value is None:
        return "—"
    if value == "":
        return "(empty)"
    if key in {"paid_at", "picked_up_at"}:
        return local_time(value)
    if key.endswith("_cents"):
        return money.format_cents(value)
    if key == "closed":
        return "Closed" if value else "Open"
    if key in {"waiting_parts", "repaired", "picked_up", "paid", "report_needs_review", "archived"}:
        return "Yes" if value else "No"
    if key.endswith("_id"):
        return f"#{value}"
    return str(value)


def local_time(stamp):
    try:
        parsed = datetime.fromisoformat(stamp)
    except ValueError:
        return stamp  # Preserve an unrecognised legacy date without guessing.
    if parsed.tzinfo is None:  # SQLite datetime('now') stores UTC without an offset.
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")


def fields(entry):
    for key, (old, new) in entry["changes"].items():
        if key in {"location_id", "category_id"} and key[:-3] in entry["changes"]:
            continue
        label = _LABELS.get(key, key.replace("_", " ").capitalize())
        if key == "quantity" and old is not None and new is not None:
            label += f" ({new - old:+d})"
        yield label, _display(key, old), _display(key, new)


def timeline(con, kind, rid, *, before=None):
    table = RECORDS.get(kind)
    if not table or not con.execute(f"SELECT 1 FROM {table} WHERE id=?", (rid,)).fetchone():
        raise ValueError("No such record")
    if before is not None and not 0 < before < 2**63:
        raise ValueError("Invalid history cursor")
    data = page(con, kind, rid, before=before)
    for link, table in RECORDS.items():
        refs = [row for row in data["entries"] if row["related"] == link]
        if refs:
            marks = ",".join("?" for _ in refs)
            ids = [row["related_id"] for row in refs]
            live = {row[0] for row in con.execute(f"SELECT id FROM {table} WHERE id IN ({marks})", ids)}
            for row in refs:
                row["available"] = row["related_id"] in live
    return data


def text(data):
    yield "Tracking since " + local_time(data["started"])
    for entry in data["entries"]:
        line = f"{local_time(entry['occurred_at'])} · {entry['source']} · {entry['event']}"
        if entry["related"]:
            line += f" · {entry['related']} #{entry['related_id']}"
        yield line
        for label, old, new in fields(entry):
            yield f"  {label}: {old} → {new}"
    if data["next"]:
        yield f"More: --before {data['next']}"
