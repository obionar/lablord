from . import db


class RuleError(Exception):
    pass


TOGGLES = ("picked_up", "paid", "repaired")
CUSTOMER_FIELDS = ("name", "phone", "mail", "location", "notes")
TICKET_FIELDS = ("device_type", "brand", "model", "serial", "reported_issue", "repair_report")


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


def prices_locked(t):
    return bool(t["closed"]) and bool(t["paid"])


def add_customer(con, name, **fields):
    name = (name or "").strip()
    if not name:
        raise RuleError("customer name is required")
    with con:
        cur = con.execute(
            "INSERT INTO customers (name, phone, mail, location, notes) VALUES (?,?,?,?,?)",
            (name, fields.get("phone"), fields.get("mail"), fields.get("location"), fields.get("notes")),
        )
        return cur.lastrowid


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
    with con:
        con.execute(f"UPDATE customers SET {clause} WHERE id=?", (*sets.values(), cid))


def delete_customer(con, cid, cascade=False):
    get_customer(con, cid)
    with con:
        if cascade:
            con.execute("DELETE FROM tickets WHERE customer_id=?", (cid,))
        con.execute("DELETE FROM customers WHERE id=?", (cid,))


def create_ticket(con, customer_id, **fields):
    get_customer(con, customer_id)
    with con:
        cur = con.execute(
            "INSERT INTO tickets (customer_id, device_type, brand, model, serial, reported_issue, repair_report) "
            "VALUES (?,?,?,?,?,?,?)",
            (customer_id, *(fields.get(k) for k in TICKET_FIELDS)),
        )
        return cur.lastrowid


def edit_ticket(con, tid, **fields):
    get_ticket(con, tid)
    sets = {k: fields[k] for k in TICKET_FIELDS if k in fields}
    if not sets:
        return
    clause = ", ".join(f"{k}=?" for k in sets)
    with con:
        con.execute(
            f"UPDATE tickets SET {clause}, updated_at=datetime('now') WHERE id=?", (*sets.values(), tid)
        )


def set_status(con, tid, status):
    if status not in ("open", "closed"):
        raise RuleError("status must be open or closed")
    get_ticket(con, tid)
    with con:
        if status == "open":
            con.execute(
                "UPDATE tickets SET closed=0, repaired=0, updated_at=datetime('now') WHERE id=?", (tid,)
            )
        else:
            con.execute("UPDATE tickets SET closed=1, updated_at=datetime('now') WHERE id=?", (tid,))


def set_toggle(con, tid, field, value):
    if field not in TOGGLES:
        raise RuleError(f"unknown toggle {field}")
    t = get_ticket(con, tid)
    if not t["closed"]:
        raise RuleError("toggles can only be set on a closed ticket")
    with con:
        if field == "picked_up" and t["picked_up"] == 1 and value == 0:
            con.execute(
                "UPDATE tickets SET picked_up=0, closed=0, repaired=0, updated_at=datetime('now') WHERE id=?",
                (tid,),
            )
        else:
            con.execute(
                f"UPDATE tickets SET {field}=?, updated_at=datetime('now') WHERE id=?", (value, tid)
            )


def update_prices(con, tid, parts_cents, repair_cents):
    t = get_ticket(con, tid)
    if prices_locked(t):
        raise RuleError("prices are locked while the ticket is closed and paid")
    with con:
        con.execute(
            "UPDATE tickets SET parts_cents=?, repair_cents=?, paid=0, updated_at=datetime('now') WHERE id=?",
            (parts_cents, repair_cents, tid),
        )


def delete_ticket(con, tid):
    get_ticket(con, tid)
    with con:
        con.execute("DELETE FROM tickets WHERE id=?", (tid,))


def _like_pattern(search):
    s = db.fold(search).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{s}%"


def list_customers(con, search=None, limit=None):
    sql = "SELECT * FROM customers"
    params = []
    if search:
        p = _like_pattern(search)
        sql += " WHERE ifold(name) LIKE ? ESCAPE '\\' OR ifold(phone) LIKE ? ESCAPE '\\' OR ifold(mail) LIKE ? ESCAPE '\\' OR ifold(location) LIKE ? ESCAPE '\\'"
        params += [p, p, p, p]
    sql += " ORDER BY id"
    if limit:
        sql += " LIMIT ?"
        params.append(limit)
    return con.execute(sql, params).fetchall()


def list_tickets(con, search=None, status=None, picked_up=None, paid=None, customer_id=None, limit=None):
    if status and status not in ("open", "closed"):
        status = None
    sql = (
        "SELECT t.*, c.name AS customer_name FROM tickets t "
        "LEFT JOIN customers c ON c.id = t.customer_id WHERE 1=1"
    )
    params = []
    if search:
        p = _like_pattern(search)
        sql += (
            " AND (ifold(c.name) LIKE ? ESCAPE '\\' OR ifold(t.device_type) LIKE ? ESCAPE '\\' "
            "OR ifold(t.brand) LIKE ? ESCAPE '\\' OR ifold(t.model) LIKE ? ESCAPE '\\' "
            "OR ifold(t.serial) LIKE ? ESCAPE '\\' OR ifold(t.reported_issue) LIKE ? ESCAPE '\\' "
            "OR ifold(t.repair_report) LIKE ? ESCAPE '\\')"
        )
        params += [p] * 7
    if status:
        sql += " AND t.closed=?"
        params.append(1 if status == "closed" else 0)
    if picked_up is not None:
        sql += " AND t.picked_up=?"
        params.append(picked_up)
    if paid is not None:
        sql += " AND t.paid=?"
        params.append(paid)
    if customer_id is not None:
        sql += " AND t.customer_id=?"
        params.append(customer_id)
    sql += " ORDER BY t.closed ASC, t.id DESC"
    if limit:
        sql += " LIMIT ?"
        params.append(limit)
    return con.execute(sql, params).fetchall()


def stats(con):
    def count(sql):
        return con.execute(sql).fetchone()[0]

    yes = count("SELECT COUNT(*) FROM tickets WHERE closed=1 AND repaired=1")
    no = count("SELECT COUNT(*) FROM tickets WHERE closed=1 AND repaired=0")
    return {
        "pending_repairs": count("SELECT COUNT(*) FROM tickets WHERE closed=0"),
        "pending_payments": count("SELECT COUNT(*) FROM tickets WHERE picked_up=1 AND paid=0"),
        "repaired_yes": yes,
        "repaired_no": no,
        "repair_rate": yes / (yes + no) if yes + no else None,
    }
