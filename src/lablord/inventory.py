# Inventory core (moved from lablord-inventory). Callers own transaction
# boundaries (`with con:`); the only internal commit-free helper is _move_stock.
import sqlite3
from datetime import datetime, timezone
from urllib.parse import urlparse

from . import db

MAX_NAME = 200
MAX_TEXT = 200
MAX_NOTES = 5000
MAX_URL = 500
MAX_QUANTITY = 1_000_000_000
MAX_SEARCH = 500
MAX_SQLITE_INT = 2**63 - 1
MIN_SQLITE_INT = -(2**63)


def _valid_id(value):
    return isinstance(value, int) and MIN_SQLITE_INT <= value <= MAX_SQLITE_INT


class ValidationError(Exception):
    def __init__(self, message, field=None):
        super().__init__(message)
        self.field = field


class NotFound(Exception):
    pass


def _text(value, field, maxlen, required=False):
    value = (value or "").strip()
    if not value:
        if required:
            raise ValidationError(f"{field} is required.", field)
        return None
    if len(value) > maxlen:
        raise ValidationError(f"{field} is too long (max {maxlen} characters).", field)
    return value


def _quantity(value):
    try:
        qty = int(value)
    except (TypeError, ValueError):
        raise ValidationError("Quantity must be a whole number.", "quantity")
    if qty < 0:
        raise ValidationError("Quantity cannot be negative.", "quantity")
    if qty > MAX_QUANTITY:
        raise ValidationError(f"Quantity cannot exceed {MAX_QUANTITY}.", "quantity")
    return qty


def _url(value):
    value = _text(value, "Datasheet URL", MAX_URL)
    if value is None:
        return None
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValidationError("Datasheet URL must start with http:// or https://.", "datasheet_url")
    return value


def _resolve(con, table, ref, label):
    if ref is None or ref == "":
        return None
    if isinstance(ref, int):
        rid = ref
        if not _valid_id(rid) or con.execute(f"SELECT id FROM {table} WHERE id=?", (rid,)).fetchone() is None:
            raise ValidationError(f"{label} not found: {rid}", label.lower())
        return rid
    ref = str(ref).strip()
    if ref.lower() == "none":
        return None
    if ref.isdigit():
        rid = int(ref)
        if _valid_id(rid) and con.execute(f"SELECT id FROM {table} WHERE id=?", (rid,)).fetchone() is not None:
            return rid
    # Numeric names are legitimate (e.g. package "0805"); try the name when the id is absent.
    row = con.execute(f"SELECT id FROM {table} WHERE ifold(name)=ifold(?)", (ref,)).fetchone()
    if row is None:
        raise ValidationError(f"{label} not found: {ref}", label.lower())
    return row["id"]


def _name_taken(con, table, name, exclude=None):
    sql = f"SELECT id FROM {table} WHERE ifold(name)=ifold(?)"
    params = [name]
    if exclude is not None:
        sql += " AND id<>?"
        params.append(exclude)
    return con.execute(sql, params).fetchone() is not None


def resolve_category(con, ref):
    return _resolve(con, "categories", ref, "Category")


def resolve_location(con, ref):
    return _resolve(con, "locations", ref, "Location")


def _like(term):
    s = db.fold(term).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{s}%"


SEARCH_TEXT = (
    "ifold(COALESCE(c.name,'') || ' ' || COALESCE(c.value,'') || ' ' || "
    "COALESCE(c.package,'') || ' ' || COALESCE(c.notes,'') || ' ' || "
    "COALESCE(cat.name,'') || ' ' || COALESCE(loc.name,''))"
)


def list_components(con, search=None, category=None, location=None, stock=None, limit=None):
    sql = (
        "SELECT c.*, cat.name AS category_name, loc.name AS location_name "
        "FROM components c "
        "LEFT JOIN categories cat ON cat.id = c.category_id "
        "LEFT JOIN locations loc ON loc.id = c.location_id WHERE 1=1"
    )
    params = []
    if search:
        search = str(search)
        if len(search) > MAX_SEARCH:
            raise ValidationError(f"Search is too long (max {MAX_SEARCH} characters).", "search")
        for term in search.split():
            sql += f" AND {SEARCH_TEXT} LIKE ? ESCAPE '\\'"
            params.append(_like(term))
    if category is not None:
        if category == "none":
            sql += " AND c.category_id IS NULL"
        else:
            cid = resolve_category(con, category)
            if cid is None:
                sql += " AND c.category_id IS NULL"
            else:
                sql += " AND c.category_id=?"
                params.append(cid)
    if location is not None:
        if location == "none":
            sql += " AND c.location_id IS NULL"
        else:
            lid = resolve_location(con, location)
            if lid is None:
                sql += " AND c.location_id IS NULL"
            else:
                sql += " AND c.location_id=?"
                params.append(lid)
    if stock not in (None, "", "any"):
        if stock == "in":
            sql += " AND c.quantity > 0"
        elif stock == "out":
            sql += " AND c.quantity = 0"
        else:
            raise ValidationError("Stock filter must be 'in' or 'out'.", "stock")
    sql += " ORDER BY c.name COLLATE NOCASE, c.value COLLATE NOCASE, c.package COLLATE NOCASE, c.id"
    if limit is not None:
        if not isinstance(limit, int) or limit < 1:
            raise ValidationError("Limit must be a positive whole number.", "limit")
        sql += " LIMIT ?"
        params.append(limit)
    return con.execute(sql, params).fetchall()


def get_component(con, cid):
    if not _valid_id(cid):
        raise NotFound(f"part {cid}")
    row = con.execute(
        "SELECT c.*, cat.name AS category_name, loc.name AS location_name "
        "FROM components c "
        "LEFT JOIN categories cat ON cat.id = c.category_id "
        "LEFT JOIN locations loc ON loc.id = c.location_id WHERE c.id=?",
        (cid,),
    ).fetchone()
    if row is None:
        raise NotFound(f"part {cid}")
    return row


def create_component(con, name, category=None, location=None, quantity=0, value=None,
                     package=None, notes=None, datasheet_url=None):
    name = _text(name, "Name", MAX_NAME, required=True)
    cid = resolve_category(con, category)
    lid = resolve_location(con, location)
    qty = _quantity(quantity)
    value = _text(value, "Value", MAX_TEXT)
    package = _text(package, "Package", MAX_TEXT)
    notes = _text(notes, "Notes", MAX_NOTES)
    datasheet_url = _url(datasheet_url)
    with con:
        cur = con.execute(
            "INSERT INTO components (name, category_id, location_id, quantity, value, package, notes, datasheet_url) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (name, cid, lid, qty, value, package, notes, datasheet_url),
        )
    return cur.lastrowid


def update_component(con, cid, **changes):
    get_component(con, cid)
    allowed = {"name", "category", "location", "value", "package", "notes", "datasheet_url"}
    unknown = set(changes) - allowed
    if unknown:
        raise TypeError(f"unknown component fields: {', '.join(sorted(unknown))}")
    sets, params = [], []
    if "name" in changes:
        sets.append("name=?")
        params.append(_text(changes["name"], "Name", MAX_NAME, required=True))
    if "category" in changes:
        sets.append("category_id=?")
        params.append(resolve_category(con, changes["category"]))
    if "location" in changes:
        sets.append("location_id=?")
        params.append(resolve_location(con, changes["location"]))
    for field, maxlen in (("value", MAX_TEXT), ("package", MAX_TEXT), ("notes", MAX_NOTES)):
        if field in changes:
            sets.append(f"{field}=?")
            params.append(_text(changes[field], field.capitalize(), maxlen))
    if "datasheet_url" in changes:
        sets.append("datasheet_url=?")
        params.append(_url(changes["datasheet_url"]))
    if not sets:
        return
    sets.append("updated_at=datetime('now')")
    params.append(cid)
    with con:
        con.execute(f"UPDATE components SET {', '.join(sets)} WHERE id=?", params)


def _move_stock(con, cid, delta):
    """Atomic conditional stock movement; the caller owns the transaction."""
    if not _valid_id(cid):
        raise NotFound(f"part {cid}")
    try:
        delta = int(delta)
    except (TypeError, ValueError):
        raise ValidationError("Adjustment must be a whole number.", "delta")
    if delta == 0:
        raise ValidationError("Adjustment must not be zero.", "delta")
    if abs(delta) > MAX_QUANTITY:
        raise ValidationError(f"Adjustment cannot exceed {MAX_QUANTITY}.", "delta")
    cur = con.execute(
        "UPDATE components SET quantity=quantity+?, updated_at=datetime('now') "
        "WHERE id=? AND quantity+? >= 0 AND quantity+? <= ?",
        (delta, cid, delta, delta, MAX_QUANTITY),
    )
    if cur.rowcount == 0:
        row = con.execute("SELECT quantity FROM components WHERE id=?", (cid,)).fetchone()
        if row is None:
            raise NotFound(f"part {cid}")
        if delta < 0:
            raise ValidationError(f"Only {row['quantity']} in stock; cannot remove {-delta}.", "delta")
        raise ValidationError(f"Quantity cannot exceed {MAX_QUANTITY}.", "delta")
    return con.execute("SELECT quantity FROM components WHERE id=?", (cid,)).fetchone()["quantity"]


def adjust_quantity(con, cid, delta):
    with con:
        return _move_stock(con, cid, delta)


def delete_component(con, cid):
    if not _valid_id(cid):
        raise NotFound(f"part {cid}")
    used = con.execute("SELECT COUNT(*) FROM ticket_parts WHERE component_id=?", (cid,)).fetchone()[0]
    if used:
        raise ValidationError(f"Part is used in {used} ticket(s); remove it from them first.", "form")
    with con:
        cur = con.execute("DELETE FROM components WHERE id=?", (cid,))
    if cur.rowcount == 0:
        raise NotFound(f"part {cid}")


# --- categories and locations ----------------------------------------------

def _named_row(con, table, rid, label):
    if not _valid_id(rid):
        raise NotFound(f"{label.lower()} {rid}")
    row = con.execute(f"SELECT * FROM {table} WHERE id=?", (rid,)).fetchone()
    if row is None:
        raise NotFound(f"{label.lower()} {rid}")
    return row


def _create_named(con, table, label, name, notes):
    name = _text(name, f"{label} name", MAX_NAME, required=True)
    notes = _text(notes, "Notes", MAX_NOTES)
    if _name_taken(con, table, name):
        raise ValidationError(f"A {label.lower()} named '{name}' already exists.", "name")
    try:
        with con:
            cur = con.execute(f"INSERT INTO {table} (name, notes) VALUES (?,?)", (name, notes))
    except sqlite3.IntegrityError:
        raise ValidationError(f"A {label.lower()} named '{name}' already exists.", "name")
    return cur.lastrowid


def _update_named(con, table, label, rid, **changes):
    _named_row(con, table, rid, label)
    sets, params = [], []
    if "name" in changes:
        name = _text(changes["name"], f"{label} name", MAX_NAME, required=True)
        if _name_taken(con, table, name, exclude=rid):
            raise ValidationError(f"A {label.lower()} with that name already exists.", "name")
        sets.append("name=?")
        params.append(name)
    if "notes" in changes:
        sets.append("notes=?")
        params.append(_text(changes["notes"], "Notes", MAX_NOTES))
    if not sets:
        return
    params.append(rid)
    try:
        with con:
            con.execute(f"UPDATE {table} SET {', '.join(sets)} WHERE id=?", params)
    except sqlite3.IntegrityError:
        raise ValidationError(f"A {label.lower()} with that name already exists.", "name")


def _get_named(con, table, label, column, rid):
    if not _valid_id(rid):
        raise NotFound(f"{label.lower()} {rid}")
    row = con.execute(
        f"SELECT n.*, (SELECT COUNT(*) FROM components WHERE {column}=n.id) AS part_count "
        f"FROM {table} n WHERE n.id=?",
        (rid,),
    ).fetchone()
    if row is None:
        raise NotFound(f"{label.lower()} {rid}")
    return row


def _list_named(con, table, column):
    return con.execute(
        f"SELECT n.*, COUNT(p.id) AS part_count FROM {table} n "
        f"LEFT JOIN components p ON p.{column}=n.id "
        "GROUP BY n.id ORDER BY n.name COLLATE NOCASE"
    ).fetchall()


def _delete_named(con, table, label, column, rid):
    if not _valid_id(rid):
        raise NotFound(f"{label.lower()} {rid}")
    count = con.execute(f"SELECT COUNT(*) FROM components WHERE {column}=?", (rid,)).fetchone()[0]
    with con:
        cur = con.execute(f"DELETE FROM {table} WHERE id=?", (rid,))
    if cur.rowcount == 0:
        raise NotFound(f"{label.lower()} {rid}")
    return count


def create_category(con, name, notes=None):
    return _create_named(con, "categories", "Category", name, notes)


def update_category(con, cid, **changes):
    _update_named(con, "categories", "Category", cid, **changes)


def get_category(con, cid):
    return _get_named(con, "categories", "Category", "category_id", cid)


def list_categories(con):
    return _list_named(con, "categories", "category_id")


def delete_category(con, cid):
    return _delete_named(con, "categories", "Category", "category_id", cid)


def create_location(con, name, notes=None):
    return _create_named(con, "locations", "Location", name, notes)


def update_location(con, lid, **changes):
    _update_named(con, "locations", "Location", lid, **changes)


def get_location(con, lid):
    return _get_named(con, "locations", "Location", "location_id", lid)


def list_locations(con):
    return _list_named(con, "locations", "location_id")


def delete_location(con, lid):
    return _delete_named(con, "locations", "Location", "location_id", lid)


# --- export ----------------------------------------------------------------

def export_data(con):
    def rows(sql):
        return [dict(r) for r in con.execute(sql).fetchall()]

    return {
        "schema_version": db.SCHEMA_VERSION,
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "locations": rows("SELECT * FROM locations ORDER BY id"),
        "categories": rows("SELECT * FROM categories ORDER BY id"),
        "components": rows("SELECT * FROM components ORDER BY id"),
    }


def sql_dump(con):
    return "\n".join(con.iterdump())
