"""Catalogue identity is a type/brand/model path, never a serial or a customer."""

import unicodedata


FIELDS = ("device_type", "brand", "model")


def clean(value):
    return " ".join((value or "").split())


def key(value):
    return unicodedata.normalize("NFC", clean(value)).casefold()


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
        "SELECT id FROM device_models WHERE ifnull(type_id,0)=? AND ifnull(brand_id,0)=? AND model_key=?",
        (type_id or 0, brand_id or 0, key(model)),
    ).fetchone()
    if row:
        return row[0]
    return con.execute(
        "INSERT INTO device_models(type_id, brand_id, model, model_key) VALUES (?,?,?,?)",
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


_PATHS = """
    SELECT m.id, coalesce(t.name,'') AS device_type, coalesce(b.name,'') AS brand, m.model,
           (SELECT count(*) FROM ticket_devices td WHERE td.model_id=m.id) AS tickets
    FROM device_models m
    LEFT JOIN device_types t ON t.id=m.type_id
    LEFT JOIN device_brands b ON b.id=m.brand_id
"""


def catalogue(con, search="", device_type="", brand=""):
    from .db import fold
    sql = _PATHS + " WHERE 1=1"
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


def get_model(con, mid):
    row = con.execute(_PATHS + " WHERE m.id=?", (mid,)).fetchone()
    return dict(row) if row else None


def paths(con):
    """Only reusable labels; no customer, serial, record IDs or ticket details."""
    return [[row[k] for k in FIELDS] for row in catalogue(con)]
