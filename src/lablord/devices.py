"""Catalogue identity is a type/brand/model path, never a serial or a customer."""

import unicodedata


FIELDS = ("device_type", "brand", "model")


def clean(value):
    return " ".join((value or "").split())


def key(value):
    return unicodedata.normalize("NFC", clean(value)).casefold()


def validate_catalogue(con, *, has_archive=True):
    """Every stored path must resolve back to itself, even without any repairs."""
    for table in ("device_types", "device_brands"):
        for pid, name, stored in con.execute(f"SELECT id, name, name_key FROM {table}"):
            if not isinstance(name, str) or not stored or key(name) != stored:
                raise ValueError(f"device label in {table} at id {pid}")
    if con.execute("PRAGMA foreign_key_check(device_models)").fetchone():
        raise ValueError("device model parent")
    for mid, type_id, brand_id, model, stored in con.execute(
            "SELECT id, type_id, brand_id, model, model_key FROM device_models"):
        if (not isinstance(model, str) or key(model) != stored
                or (type_id is None and brand_id is None and not stored)):
            raise ValueError(f"device path for model {mid}")
    if has_archive:
        invalid = con.execute("""
            SELECT id FROM device_models m
            WHERE typeof(archived) != 'integer' OR archived NOT IN (0,1)
               OR (archived=1 AND EXISTS (SELECT 1 FROM ticket_devices WHERE model_id=m.id))
            LIMIT 1
        """).fetchone()
        if invalid:
            raise ValueError(f"archive state for device model {invalid[0]}")


def _named(con, table, value):
    if not value:
        return None
    # The table is always a code constant. Keep the first spelling in the catalogue.
    row = con.execute(f"SELECT id FROM {table} WHERE name_key=?", (key(value),)).fetchone()
    if row:
        return row[0]
    return con.execute(f"INSERT INTO {table}(name, name_key) VALUES (?,?)", (value, key(value))).lastrowid


def resolve(con, device_type, brand, model):
    """Called under the ticket writer's lock. Never invent missing fields."""
    device_type, brand, model = map(clean, (device_type, brand, model))
    if not (device_type or brand or model):
        return None
    type_id = _named(con, "device_types", device_type)
    brand_id = _named(con, "device_brands", brand)
    row = con.execute(
        "SELECT id, archived FROM device_models WHERE ifnull(type_id,0)=? AND ifnull(brand_id,0)=? AND model_key=?",
        (type_id or 0, brand_id or 0, key(model)),
    ).fetchone()
    if row:
        if row[1]:
            from .core import RuleError
            raise RuleError("This model is archived. Restore it in Manage Devices first.")
        return row[0]
    return con.execute(
        "INSERT INTO device_models(type_id, brand_id, model, model_key, archived) VALUES (?,?,?,?,0)",
        (type_id, brand_id, model, key(model)),
    ).lastrowid


def link(con, tid, path):
    model_id = resolve(con, *path)
    if model_id is None:
        con.execute("DELETE FROM ticket_devices WHERE ticket_id=?", (tid,))
    else:
        con.execute("INSERT INTO ticket_devices(ticket_id, model_id) VALUES (?,?) "
                    "ON CONFLICT(ticket_id) DO UPDATE SET model_id=excluded.model_id "
                    "WHERE model_id<>excluded.model_id", (tid, model_id))


def backfill(con):
    for row in con.execute("SELECT id, device_type, brand, model FROM tickets ORDER BY id"):
        link(con, row[0], row[1:])


def _paths_sql(include_archived):
    extra = ", m.archived" if include_archived else ""
    where = "1=1" if include_archived else "m.archived=0"
    return f"""
        SELECT m.id, coalesce(t.name,'') AS device_type, coalesce(b.name,'') AS brand, m.model,
               (SELECT count(*) FROM ticket_devices td WHERE td.model_id=m.id) AS tickets{extra}
        FROM device_models m
        LEFT JOIN device_types t ON t.id=m.type_id
        LEFT JOIN device_brands b ON b.id=m.brand_id
        WHERE {where}"""


def catalogue(con, search="", device_type="", brand="", *, include_archived=False):
    from .db import fold
    sql = _paths_sql(include_archived)
    values = []
    if device_type:
        sql += " AND t.name_key=?"
        values.append(key(device_type))
    if brand:
        sql += " AND b.name_key=?"
        values.append(key(brand))
    # Match terms literally, across the full path, in any order.
    terms = fold(search[:500]).split()
    rows = con.execute(sql + " ORDER BY t.name_key, b.name_key, m.model_key", values)
    results = []
    for row in rows:
        if terms:
            text = fold(" ".join(row[k] for k in FIELDS))
            if not all(term in text for term in terms):
                continue
        results.append(dict(row))
    return results


def get_model(con, mid, *, include_archived=False):
    row = con.execute(_paths_sql(include_archived) + " AND m.id=?", (mid,)).fetchone()
    return dict(row) if row else None


def paths(con):
    """Only reusable labels; no customer, serial, record IDs or ticket details."""
    return [[row[k] for k in FIELDS] for row in catalogue(con)]
