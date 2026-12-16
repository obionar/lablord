from hashlib import sha256

from . import db, devices, inventory, money


class RuleError(Exception):
    pass


TOGGLES = ("picked_up", "paid", "repaired")
CUSTOMER_FIELDS = ("name", "phone", "mail", "location", "notes", "company")
TICKET_FIELDS = ("device_type", "brand", "model", "serial", "reported_issue", "repair_report", "diagnosis_report")


def get_customer(con, cid):
    row = con.execute("SELECT * FROM customers WHERE id=?", (cid,)).fetchone()
    if row is None:
        raise RuleError(f"no customer {cid}")
    return row


def get_ticket(con, tid):
    row = con.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
    if row is None:
        raise RuleError(f"no ticket {tid}")
    return row


def total_cents(t):
    return t["parts_cents"] + t["repair_cents"] + t["diagnosis_cents"]


def prices_locked(t):
    return bool(t["closed"]) and bool(t["paid"])


@db.atomic
def add_customer(con, name, **fields):
    name = (name or "").strip()
    if not name:
        raise RuleError("customer name is required")
    cur = con.execute(
        "INSERT INTO customers (name, phone, mail, location, notes, company) VALUES (?,?,?,?,?,?)",
        (name, fields.get("phone"), fields.get("mail"), fields.get("location"), fields.get("notes"),
         fields.get("company")),
    )
    return cur.lastrowid


@db.atomic
def edit_customer(con, cid, **fields):
    get_customer(con, cid)
    if "name" in fields:
        fields["name"] = (fields["name"] or "").strip()
        if not fields["name"]:
            raise RuleError("customer name is required")
    sets = {k: fields[k] for k in CUSTOMER_FIELDS if k in fields}
    if not sets:
        return
    clause = ", ".join(f"{k}=?" for k in sets)
    con.execute(f"UPDATE customers SET {clause} WHERE id=?", (*sets.values(), cid))


def photo_scope(rows):
    values = sorted((p["ticket_id"], p["id"], p["storage_key"], p["stage"], p["caption"]) for p in rows)
    return len(values), sha256(repr(values).encode()).hexdigest() if values else ""


def ticket_photo_scope(con, tid):
    return photo_scope(con.execute("SELECT * FROM ticket_photos WHERE ticket_id=?", (tid,)))


def _repair_delete_scope(con, *, cid=None, tid=None):
    """Fingerprint the complete scope, never a capped list or a timestamp alone.

    Callers hold one read snapshot or the delete's write lock. History heads
    also catch changes reversed within the same second. Hash the rows too:
    external SQL and older stores need not have recorded history.
    """
    if tid is None:
        where, params = "t.customer_id=?", (cid,)
        customer = tuple(get_customer(con, cid))
        customer_head = con.execute(
            "SELECT max(id) FROM record_history WHERE kind='customers' AND record_id=?", (cid,)).fetchone()[0]
    else:
        where, params = "t.id=?", (tid,)
        cid = get_ticket(con, tid)["customer_id"]
        customer = tuple(get_customer(con, cid)) if cid is not None else None
        customer_head = None  # Another intake also logs against the customer, not this repair.
    digest = sha256(repr((db.store_generation(con), tid, customer, customer_head)).encode())
    tickets = []
    for row in con.execute(
            "SELECT t.*, d.model_id, (SELECT max(id) FROM record_history WHERE kind='tickets' AND record_id=t.id) "
            "FROM tickets t LEFT JOIN ticket_devices d ON d.ticket_id=t.id "
            f"WHERE {where} ORDER BY t.id", params):
        digest.update(repr(tuple(row)).encode())
        tickets.append({"id": row["id"], "closed": row["closed"]})
    for row in con.execute(
            "SELECT tp.*, c.*, (SELECT max(id) FROM record_history WHERE kind='parts' AND record_id=c.id) "
            "FROM tickets t JOIN ticket_parts tp ON tp.ticket_id=t.id JOIN components c ON c.id=tp.component_id "
            f"WHERE {where} ORDER BY t.id, c.id", params):
        digest.update(repr(tuple(row)).encode())
    photo_count = 0
    for row in con.execute(
            "SELECT p.* FROM tickets t JOIN ticket_photos p ON p.ticket_id=t.id "
            f"WHERE {where} ORDER BY p.id", params):
        digest.update(repr(tuple(row)).encode())
        photo_count += 1
    return tickets, digest.hexdigest(), photo_count


def ticket_delete_revision(con, tid):
    with db.transaction(con, immediate=False):
        return _repair_delete_scope(con, tid=tid)[1]


def customer_delete_scope(con, cid):
    with db.transaction(con, immediate=False):
        tickets, revision, count = _repair_delete_scope(con, cid=cid)
        return len(tickets), revision, count


def customer_cascade_scope(con, cid):
    return customer_delete_scope(con, cid)[:2]


@db.atomic
def delete_customer(con, cid, cascade=False, *, expected_cascade=None):
    tickets, snapshot, count = _repair_delete_scope(con, cid=cid)
    if (expected_cascade is not None or count) and expected_cascade != snapshot:
        raise RuleError("The customer or repair list changed since confirmation. "
                        "Review customer details, repairs, parts and photos before deleting.")
    if cascade:
        for t in tickets:
            _restore_parts_if_open(con, t)
        con.execute("DELETE FROM tickets WHERE customer_id=?", (cid,))
    con.execute("DELETE FROM customers WHERE id=?", (cid,))


@db.atomic
def create_ticket(con, customer_id, **fields):
    get_customer(con, customer_id)
    cur = con.execute(
        "INSERT INTO tickets (customer_id, device_type, brand, model, serial, reported_issue, repair_report, diagnosis_report) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (customer_id, *(fields.get(k) for k in TICKET_FIELDS)),
    )
    devices.link(con, cur.lastrowid, (fields.get(k) for k in devices.FIELDS))
    return cur.lastrowid


@db.atomic
def edit_ticket(con, tid, *, approve_report=False, **fields):
    ticket = get_ticket(con, tid)
    sets = {k: fields[k] for k in TICKET_FIELDS if k in fields}
    if approve_report and "repair_report" in sets:
        sets["report_needs_review"] = 0
    if not sets:
        return
    clause = ", ".join(f"{k}=?" for k in sets)
    con.execute(
        f"UPDATE tickets SET {clause}, updated_at=datetime('now') WHERE id=?", (*sets.values(), tid)
    )
    if any(k in sets for k in devices.FIELDS):
        devices.link(con, tid, (sets.get(k, ticket[k]) for k in devices.FIELDS))


@db.atomic
def set_status(con, tid, status):
    if status not in ("open", "waiting", "closed"):
        raise RuleError("status must be open, waiting or closed")
    change = "closed=1, waiting_parts=0" if status == "closed" else (
        "closed=0, repaired=0, waiting_parts=" + ("1" if status == "waiting" else "0"))
    if not con.execute(f"UPDATE tickets SET {change}, updated_at=datetime('now') WHERE id=?", (tid,)).rowcount:
        raise RuleError(f"no ticket {tid}")


@db.atomic
def set_toggle(con, tid, field, value):
    if field not in TOGGLES:
        raise RuleError(f"unknown toggle {field}")
    if not isinstance(value, int) or value not in (0, 1):
        raise RuleError("toggle value must be 0 or 1")
    t = get_ticket(con, tid)
    if not t["closed"]:
        raise RuleError("toggles can only be set on a closed ticket")
    if t[field] == value:
        return
    if field == "picked_up" and not value:
        con.execute(
            "UPDATE tickets SET picked_up=0, picked_up_at=NULL, closed=0, repaired=0, updated_at=datetime('now') WHERE id=?",
            (tid,),
        )
    else:
        stamp = ""
        if field in ("paid", "picked_up"):
            stamp = f", {field}_at=" + ("datetime('now')" if value else "NULL")
        con.execute(f"UPDATE tickets SET {field}=?{stamp}, updated_at=datetime('now') WHERE id=?", (value, tid))


@db.atomic
def update_prices(con, tid, parts_cents, repair_cents, diagnosis_cents=None):
    t = get_ticket(con, tid)
    if prices_locked(t):
        raise RuleError("prices are locked while the ticket is closed and paid")
    if diagnosis_cents is None:
        diagnosis_cents = t["diagnosis_cents"]
    charges = (parts_cents, repair_cents, diagnosis_cents)
    if not all(type(v) is int and 0 <= v <= money.MAX_CENTS for v in charges):
        raise RuleError("prices must be non-negative integer cents within range")
    if (t["parts_cents"], t["repair_cents"], t["diagnosis_cents"]) == charges:
        return
    con.execute(
        "UPDATE tickets SET parts_cents=?, repair_cents=?, diagnosis_cents=?, paid=0, paid_at=NULL, "
        "updated_at=datetime('now') WHERE id=?",
        (*charges, tid),
    )


@db.atomic
def delete_ticket(con, tid, *, expected_closed=None, expected_photos="", expected_revision=None):
    t = get_ticket(con, tid)
    if expected_closed is not None and t["closed"] != expected_closed:
        raise RuleError("Repair status changed since confirmation. Review the current repair before deleting.")
    if ticket_photo_scope(con, tid)[1] != expected_photos:
        raise RuleError("Repair photos changed since confirmation. Review photos before deleting.")
    if expected_revision is not None and expected_revision != ticket_delete_revision(con, tid):
        raise RuleError("Repair or linked records changed since confirmation. Review the current repair before deleting.")
    _restore_parts_if_open(con, t)
    con.execute("DELETE FROM tickets WHERE id=?", (tid,))


def _restore_parts_if_open(con, t):
    """Open ticket = work never finished: its parts go back to stock. Caller owns the transaction."""
    if not t["closed"]:
        for row in con.execute("SELECT component_id, quantity FROM ticket_parts WHERE ticket_id=?", (t["id"],)).fetchall():
            inventory._move_stock(con, row["component_id"], row["quantity"], ticket=t["id"], event="Restocked on deletion")


# --- ticket parts ----------------------------------------------------------

def list_ticket_parts(con, tid):
    return parts_for_ticket(con, get_ticket(con, tid))


def parts_for_ticket(con, ticket):
    return con.execute(
        "SELECT tp.component_id, tp.quantity, c.name, c.value, c.package "
        "FROM ticket_parts tp JOIN components c ON c.id=tp.component_id "
        "WHERE tp.ticket_id=? ORDER BY c.name COLLATE NOCASE, c.id", (ticket["id"],)
    ).fetchall()


def _ticket_part_qty(con, tid, pid, expected_qty):
    if not inventory._valid_id(pid):
        raise inventory.NotFound(f"part {pid}")
    row = con.execute(
        "SELECT t.closed, t.paid, COALESCE(p.quantity, 0) AS quantity FROM tickets t "
        "LEFT JOIN ticket_parts p ON p.ticket_id=t.id AND p.component_id=? WHERE t.id=?", (pid, tid)
    ).fetchone()
    if row is None:
        raise RuleError(f"no ticket {tid}")
    if prices_locked(row):
        raise RuleError("parts are locked while the ticket is closed and paid")
    qty = row["quantity"]
    if expected_qty is not None and expected_qty != qty:
        raise RuleError("Parts on this repair changed. Review the quantity before trying again.")
    return qty


def part_choice(pid, name, value, package):
    """Version the actual item being selected, independently of stock movement."""
    from json import dumps
    digest = sha256(dumps([pid, name, value, package]).encode()).hexdigest()
    return f"{pid}:{digest}"


@db.atomic
def add_ticket_part(con, tid, pid, qty=1, *, expected_qty=None, expected_choice=None):
    old = _ticket_part_qty(con, tid, pid, expected_qty)
    qty = inventory._quantity(qty)
    if qty == 0:
        raise inventory.ValidationError("Quantity must be at least 1.", "quantity")
    if old + qty > inventory.MAX_QUANTITY:
        raise inventory.ValidationError(f"Quantity cannot exceed {inventory.MAX_QUANTITY}.", "quantity")
    if expected_choice is not None:
        part = inventory.get_component(con, pid)
        if expected_choice != part_choice(pid, part["name"], part["value"], part["package"]):
            raise RuleError("Part changed. Select the current part again before adding it.")
    inventory._move_stock(con, pid, -qty, ticket=tid, event="Used on ticket")
    con.execute(
        "INSERT INTO ticket_parts (ticket_id, component_id, quantity) VALUES (?,?,?) "
        "ON CONFLICT(ticket_id, component_id) DO UPDATE SET quantity=quantity+excluded.quantity",
        (tid, pid, qty),
    )
    con.execute("UPDATE tickets SET updated_at=datetime('now') WHERE id=?", (tid,))


@db.atomic
def remove_ticket_part(con, tid, pid, *, expected_qty=None):
    old = _ticket_part_qty(con, tid, pid, expected_qty)
    if not old:
        raise inventory.NotFound(f"part {pid} on ticket {tid}")
    inventory._move_stock(con, pid, old, ticket=tid, event="Returned from ticket")
    con.execute("DELETE FROM ticket_parts WHERE ticket_id=? AND component_id=?", (tid, pid))
    con.execute("UPDATE tickets SET updated_at=datetime('now') WHERE id=?", (tid,))


@db.atomic
def set_ticket_part_qty(con, tid, pid, qty, *, expected_qty=None):
    old = _ticket_part_qty(con, tid, pid, expected_qty)
    if not old:
        raise inventory.NotFound(f"part {pid} on ticket {tid}")
    qty = inventory._quantity(qty)
    if qty == 0:
        raise inventory.ValidationError("Quantity must be at least 1; use remove to delete the line.", "quantity")
    if qty != old:
        inventory._move_stock(con, pid, old - qty, ticket=tid, event="Usage corrected")
        con.execute("UPDATE ticket_parts SET quantity=? WHERE ticket_id=? AND component_id=?", (qty, tid, pid))
        con.execute("UPDATE tickets SET updated_at=datetime('now') WHERE id=?", (tid,))


def list_customers(con, search=None, limit=None):
    sql = "SELECT * FROM customers"
    params = []
    if search:
        p = db.like_pattern(search)
        sql += " WHERE ifold(name) LIKE ? ESCAPE '\\' OR ifold(phone) LIKE ? ESCAPE '\\' OR ifold(mail) LIKE ? ESCAPE '\\' OR ifold(location) LIKE ? ESCAPE '\\'"
        sql += " OR ifold(company) LIKE ? ESCAPE '\\'"
        params += [p] * 5
    sql += " ORDER BY id"
    if limit:
        sql += " LIMIT ?"
        params.append(limit)
    return con.execute(sql, params).fetchall()


def list_tickets(con, search=None, status=None, picked_up=None, paid=None, customer_id=None, limit=None, model_id=None):
    if status and status not in ("open", "closed", "waiting", "overdue"):
        status = None
    sql = (
        "SELECT t.*, c.name AS customer_name, CASE WHEN NOT t.closed THEN "
        "CAST((strftime('%s','now')-strftime('%s',t.created_at))/86400 AS INTEGER) END AS days_open FROM tickets t "
        "LEFT JOIN customers c ON c.id = t.customer_id WHERE 1=1"
    )
    params = []
    if search:
        search = search.strip()
        number = search.removeprefix("#")
        is_id = number.isascii() and number.isdecimal() and len(number) <= 19 and int(number) <= 2**63 - 1
        if search.startswith("#") and is_id:
            sql += " AND t.id=?"
            params.append(int(number))
        else:
            sql += " AND ("
            if is_id:
                sql += "t.id=? OR "
                params.append(int(number))
            sql += (
                "ifold(c.company) LIKE ? ESCAPE '\\' OR ifold(c.name) LIKE ? ESCAPE '\\' OR ifold(t.device_type) LIKE ? ESCAPE '\\' "
                "OR ifold(t.brand) LIKE ? ESCAPE '\\' OR ifold(t.model) LIKE ? ESCAPE '\\' "
                "OR ifold(t.serial) LIKE ? ESCAPE '\\' OR ifold(t.reported_issue) LIKE ? ESCAPE '\\' "
                "OR ifold(t.diagnosis_report) LIKE ? ESCAPE '\\' OR ifold(t.repair_report) LIKE ? ESCAPE '\\' "
                "OR ifold(t.import_history) LIKE ? ESCAPE '\\')"
            )
            params += [db.like_pattern(search)] * 10
    if status:
        sql += " AND t.closed=?"
        params.append(1 if status == "closed" else 0)
    if status == "waiting":
        sql += " AND t.waiting_parts=1"
    if status == "overdue":
        sql += " AND days_open>=7"
    if picked_up is not None:
        sql += " AND t.picked_up=?"
        params.append(picked_up)
    if paid is not None:
        sql += " AND t.paid=?"
        params.append(paid)
    if model_id is not None:
        sql += " AND t.id IN (SELECT ticket_id FROM ticket_devices WHERE model_id=?)"
        params.append(model_id)
    if customer_id is not None:
        sql += " AND t.customer_id=?"
        params.append(customer_id)
    sql += " ORDER BY t.closed ASC, t.id DESC"
    if limit:
        sql += " LIMIT ?"
        params.append(limit)
    return con.execute(sql, params).fetchall()


def stats(con):
    # One statement keeps all dashboard counts on the same read snapshot.
    pending_repairs, awaiting_pickup, pending_payments, yes, no, out_of_stock = con.execute(
        "SELECT COUNT(CASE WHEN closed=0 THEN 1 END), "
        "COUNT(CASE WHEN closed=1 AND picked_up=0 THEN 1 END), "
        "COUNT(CASE WHEN picked_up=1 AND paid=0 THEN 1 END), "
        "COUNT(CASE WHEN closed=1 AND repaired=1 THEN 1 END), "
        "COUNT(CASE WHEN closed=1 AND repaired=0 THEN 1 END), "
        "(SELECT COUNT(*) FROM components WHERE quantity=0) "
        "FROM tickets"
    ).fetchone()
    return {
        "pending_repairs": pending_repairs,
        "awaiting_pickup": awaiting_pickup,
        "pending_payments": pending_payments,
        "repaired_yes": yes,
        "repaired_no": no,
        "repair_rate": yes / (yes + no) if yes + no else None,
        "out_of_stock": out_of_stock,
    }
