# Inventory writes use db.atomic; _move_stock joins its caller's transaction.
import sqlite3
from hashlib import sha256
from urllib.parse import urlparse

from . import db, history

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
    try:
        parsed = urlparse(value)
    except ValueError:
        raise ValidationError("Datasheet URL must start with http:// or https://.", "datasheet_url")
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
    prefix, separator, value = ref.partition(":")
    selector = prefix.lower() if separator else ""
    name = value.strip() if selector == "name" else ref
    id_text = value.strip() if selector == "id" else ref
    digits = id_text[1:] if selector == "id" and id_text.startswith(("+", "-")) else id_text
    rid = None
    if selector != "name" and digits.isdecimal():
        try:
            rid = int(id_text)
        except ValueError:  # Python may reject extremely long decimal strings.
            pass
        if not _valid_id(rid):
            rid = None
    if selector == "id":
        if rid is None:
            raise ValidationError(f"Invalid {label.lower()} ID: {id_text}", label.lower())
        return _resolve(con, table, rid, label)

    # Resolve both interpretations against one snapshot; the same row is not ambiguous.
    by_id, by_name = con.execute(
        f"SELECT (SELECT id FROM {table} WHERE id=?), "
        f"(SELECT id FROM {table} WHERE ifold(name)=ifold(?))",
        (rid, name),
    ).fetchone()
    if by_id is not None and by_name is not None and by_id != by_name:
        raise ValidationError(
            f"Ambiguous {label.lower()} reference {ref!r}; use id:{by_id} or name:{ref}.", label.lower(),
        )
    if by_id is not None:
        return by_id
    if by_name is not None:
        return by_name
    raise ValidationError(f"{label} not found: {ref}", label.lower())


def _name_taken(con, table, name, exclude=None):
    return con.execute(f"SELECT 1 FROM {table} WHERE ifold(name)=ifold(?) AND id IS NOT ?",
                       (name, exclude)).fetchone() is not None


def resolve_category(con, ref):
    return _resolve(con, "categories", ref, "Category")


def resolve_location(con, ref):
    return _resolve(con, "locations", ref, "Location")


COMPONENT_FROM = (
    " FROM components c "
    "LEFT JOIN categories cat ON cat.id = c.category_id "
    "LEFT JOIN locations loc ON loc.id = c.location_id "
)
COMPONENTS = "SELECT c.*, cat.name AS category_name, loc.name AS location_name" + COMPONENT_FROM
COMPONENT_ORDER = " ORDER BY c.name COLLATE NOCASE, c.value COLLATE NOCASE, c.package COLLATE NOCASE, c.id"
SEARCH_TEXT = (
    "ifold(COALESCE(c.name,'') || ' ' || COALESCE(c.value,'') || ' ' || "
    "COALESCE(c.package,'') || ' ' || COALESCE(c.notes,'') || ' ' || "
    "COALESCE(cat.name,'') || ' ' || COALESCE(loc.name,''))"
)


def list_components(con, search=None, category=None, location=None, stock=None, limit=None):
    sql = COMPONENTS + "WHERE 1=1"
    params = []
    if search:
        search = str(search)
        if len(search) > MAX_SEARCH:
            raise ValidationError(f"Search is too long (max {MAX_SEARCH} characters).", "search")
        for term in search.split():
            sql += f" AND {SEARCH_TEXT} LIKE ? ESCAPE '\\'"
            params.append(db.like_pattern(term))
    if category is not None:
        sql += " AND c.category_id IS ?"
        params.append(resolve_category(con, category))
    if location is not None:
        sql += " AND c.location_id IS ?"
        params.append(resolve_location(con, location))
    if stock not in (None, "", "any"):
        if stock == "in":
            sql += " AND c.quantity > 0"
        elif stock == "out":
            sql += " AND c.quantity = 0"
        else:
            raise ValidationError("Stock filter must be 'in' or 'out'.", "stock")
    sql += COMPONENT_ORDER
    if limit is not None:
        if not isinstance(limit, int) or limit < 1:
            raise ValidationError("Limit must be a positive whole number.", "limit")
        sql += " LIMIT ?"
        params.append(limit)
    return con.execute(sql, params).fetchall()


def component_choices(con, *, eager_limit=None):
    """Stream picker fields only. Return None if the caller should defer the whole list."""
    if eager_limit is not None and con.execute("SELECT 1 FROM components LIMIT 1 OFFSET ?", (eager_limit,)).fetchone():
        return None
    return con.execute("SELECT c.id, c.name, c.value, c.package, loc.name, c.quantity, cat.name"
                       + COMPONENT_FROM + COMPONENT_ORDER)


def get_component(con, cid):
    if not _valid_id(cid):
        raise NotFound(f"part {cid}")
    row = con.execute(COMPONENTS + "WHERE c.id=?", (cid,)).fetchone()
    if row is None:
        raise NotFound(f"part {cid}")
    return row


@db.atomic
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
    cur = con.execute(
        "INSERT INTO components (name, category_id, location_id, quantity, value, package, notes, datasheet_url) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (name, cid, lid, qty, value, package, notes, datasheet_url),
    )
    return cur.lastrowid


@db.atomic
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
    con.execute(f"UPDATE components SET {', '.join(sets)} WHERE id=?", params)


def _move_stock(con, cid, delta, *, ticket=None, event="Stock adjustment"):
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
    with history.movement(ticket, event):
        row = con.execute(
            "UPDATE components SET quantity=quantity+?, updated_at=datetime('now') "
            "WHERE id=? AND quantity+? BETWEEN 0 AND ? RETURNING quantity",
            (delta, cid, delta, MAX_QUANTITY),
        ).fetchone()
    if row is not None:
        return row[0]
    row = con.execute("SELECT quantity FROM components WHERE id=?", (cid,)).fetchone()
    if row is None:
        raise NotFound(f"part {cid}")
    if delta < 0:
        raise ValidationError(f"Only {row['quantity']} in stock; cannot remove {-delta}.", "delta")
    raise ValidationError(f"Quantity cannot exceed {MAX_QUANTITY}.", "delta")


@db.atomic
def adjust_quantity(con, cid, delta):
    return _move_stock(con, cid, delta)


def component_delete_scope(con, cid):
    with db.transaction(con, immediate=False):
        part = get_component(con, cid)
        head = con.execute(
            "SELECT max(id) FROM record_history WHERE kind='parts' AND record_id=?", (cid,)).fetchone()[0]
        links = tuple(tuple(row) for row in con.execute(
            "SELECT ticket_id, quantity FROM ticket_parts WHERE component_id=? ORDER BY ticket_id", (cid,)))
        state = (db.store_generation(con), tuple(part), head, links)
        return part, sha256(repr(state).encode()).hexdigest()


@db.atomic
def delete_component(con, cid, *, expected_revision=None):
    if not _valid_id(cid):
        raise NotFound(f"part {cid}")
    used = con.execute("SELECT COUNT(*) FROM ticket_parts WHERE component_id=?", (cid,)).fetchone()[0]
    if used:
        raise ValidationError(f"Part is used in {used} ticket(s); remove it from them first.", "form")
    if expected_revision is not None and expected_revision != component_delete_scope(con, cid)[1]:
        raise ValidationError("Part or stock changed since confirmation. Review the current part before deleting.", "form")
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


@db.atomic
def _create_named(con, table, label, name, notes):
    name = _text(name, f"{label} name", MAX_NAME, required=True)
    notes = _text(notes, "Notes", MAX_NOTES)
    if _name_taken(con, table, name):
        raise ValidationError(f"A {label.lower()} named '{name}' already exists.", "name")
    try:
        cur = con.execute(f"INSERT INTO {table} (name, notes) VALUES (?,?)", (name, notes))
    except sqlite3.IntegrityError:
        raise ValidationError(f"A {label.lower()} named '{name}' already exists.", "name")
    return cur.lastrowid


@db.atomic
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


def _named_delete_scope(con, table, label, column, rid):
    with db.transaction(con, immediate=False):
        row = _get_named(con, table, label, column, rid)
        ids = tuple(p[0] for p in con.execute(
            f"SELECT id FROM components WHERE {column}=? ORDER BY id", (rid,)))
    return row, sha256(repr((table, rid, row["name"], ids)).encode()).hexdigest()


@db.atomic
def _delete_named(con, table, label, column, rid, expected):
    if expected is None:
        row = _get_named(con, table, label, column, rid)
    else:
        row, snapshot = _named_delete_scope(con, table, label, column, rid)
        if expected != snapshot:
            noun = label.lower()
            raise ValidationError(f"The {noun} or its linked parts changed since confirmation. "
                                  f"Review the current {noun} before deleting.")
    con.execute(f"DELETE FROM {table} WHERE id=?", (rid,))
    return row["part_count"]


def create_category(con, name, notes=None):
    return _create_named(con, "categories", "Category", name, notes)


def update_category(con, cid, **changes):
    _update_named(con, "categories", "Category", cid, **changes)


def get_category(con, cid):
    return _get_named(con, "categories", "Category", "category_id", cid)


def list_categories(con):
    return _list_named(con, "categories", "category_id")


def category_delete_scope(con, cid):
    return _named_delete_scope(con, "categories", "Category", "category_id", cid)


def delete_category(con, cid, *, expected=None):
    return _delete_named(con, "categories", "Category", "category_id", cid, expected)


def create_location(con, name, notes=None):
    return _create_named(con, "locations", "Location", name, notes)


def update_location(con, lid, **changes):
    _update_named(con, "locations", "Location", lid, **changes)


def get_location(con, lid):
    return _get_named(con, "locations", "Location", "location_id", lid)


def list_locations(con):
    return _list_named(con, "locations", "location_id")


def location_delete_scope(con, lid):
    return _named_delete_scope(con, "locations", "Location", "location_id", lid)


def delete_location(con, lid, *, expected=None):
    return _delete_named(con, "locations", "Location", "location_id", lid, expected)
