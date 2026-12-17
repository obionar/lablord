"""Reviewed, all-or-nothing edits of reusable device paths, not physical devices."""
from hashlib import sha256

from . import core, db, devices, history
from .core import RuleError


ACTIONS = {"move": "Move to category", "category": "Rename category", "brand": "Rename brand",
           "model": "Rename model", "merge": "Merge duplicates", "archive": "Archive unused",
           "restore": "Restore from archive"}
_PARENTS = {"category": ("device_type", "device_types"), "brand": ("brand", "device_brands")}


def _path(row):
    return tuple(devices.key(row[field]) for field in devices.FIELDS)


def _label(value):
    label = devices.clean(value)
    if not label or len(label) > 200 or not label.isprintable():
        raise RuleError("Enter a name between 1 and 200 printable characters.")
    return label


def _scope(con, models, action, ids, value):
    if action not in ACTIONS or not ids or any(type(i) is not int or i not in models for i in ids):
        raise RuleError("Select one or more current models and choose an action.")
    selected = [models[i] for i in sorted(ids)]
    if len(set(ids)) != len(ids) or any(bool(row["archived"]) != (action == "restore") for row in selected):
        raise RuleError("Choose distinct archived models to restore, or active models for other actions.")
    if action in ("archive", "restore"):
        if any(row["tickets"] for row in selected):
            raise RuleError("Only models with no linked repairs can be archived or restored.")
        return selected, {"archived": int(action == "archive")}, None
    if action == "merge":
        if not (value.isascii() and value.isdecimal() and len(value) <= 19):
            raise RuleError("Choose a destination model.")
        target = models.get(int(value))
        if not target or target["archived"] or target["id"] in ids:
            raise RuleError("The destination must be an active model outside your selection.")
        return selected, {"archived": 1}, None
    name = _label(value)
    if action == "move":
        match = con.execute("SELECT id, name FROM device_types WHERE name_key=?", (devices.key(name),)).fetchone()
        # Bind the reviewed category ID or its absence to the revision, not just its spelling.
        return selected, {"device_type": match["name"] if match else name}, match["id"] if match else None
    if len(selected) != 1:
        raise RuleError("Choose one model to identify the name to change.")
    if action == "model":
        return selected, {"model": name}, None
    field, table = _PARENTS[action]
    current = selected[0][field]
    if not current:
        raise RuleError("A missing name is not a shared label. Select a model with a recorded name.")
    # Rename the one reviewed parent in place; a rename never consolidates labels.
    key, dest = devices.key(current), devices.key(name)
    labels = dict(con.execute(f"SELECT name_key, id FROM {table} WHERE name_key IN (?,?)", (key, dest)))
    if dest in labels and labels[dest] != labels[key]:
        raise RuleError(f"That {action} already exists. A shared rename cannot combine labels.")
    # Shared labels also belong to archived paths. Preview these explicitly.
    scope = [m for m in models.values() if m[field] == current]
    return scope, {field: name}, (labels[key], key, dest)


def _linked(con, row, digest):
    tickets = []
    for ticket in con.execute("""
            SELECT t.*, (SELECT max(id) FROM record_history WHERE kind='tickets' AND record_id=t.id) AS last_edit
            FROM ticket_devices td JOIN tickets t ON t.id=td.ticket_id WHERE td.model_id=? ORDER BY t.id""",
                              (row["id"],)):
        if _path(ticket) != _path(row):
            raise RuleError("Inconsistent device link. Check the shop before changing the catalogue.")
        tickets.append(ticket["id"])
        digest.update(repr(tuple(ticket)).encode())
    return tickets


def _plan(con, action, ids, value):
    try:
        devices.validate_catalogue(con)
    except ValueError as exc:
        raise RuleError("Inconsistent device catalogue. Check the shop before changing it.") from exc
    models = {row["id"]: row for row in devices.catalogue(con, include_archived=True)}
    selected, edits, parent = _scope(con, models, action, ids, value)
    occupied = {_path(row): mid for mid, row in models.items()}
    # Include the catalogue ledger head so reverting a change cannot revive an old approval.
    head = con.execute("SELECT max(id) FROM record_history WHERE kind='devices' AND record_id=0").fetchone()[0]
    digest = sha256(repr((db.store_generation(con), head, action, ids, value, parent)).encode())
    target = models[int(value)] if action == "merge" else None
    if target:
        _linked(con, target, digest)
        digest.update(repr(target).encode())
    changes = []
    for old in selected:
        new = {**old, **edits}
        if old == new:
            continue
        if occupied.setdefault(_path(new), old["id"]) != old["id"]:
            raise RuleError("That path already exists or two selections would coincide. Review duplicates and merge explicitly.")
        tickets = _linked(con, old, digest)
        changes.append(dict(old=old, new=new, tickets=tickets))
    if not changes:
        raise RuleError("No changes to preview.")
    digest.update(repr(changes).encode())
    return dict(changes=changes, target=target, count=sum(len(c["tickets"]) for c in changes), edits=edits,
                parent=parent, revision=digest.hexdigest())


def preview(con, action, ids, value):
    with db.transaction(con, immediate=False):
        return _plan(con, action, ids, value)


def _merge_repairs(con, changes, target):
    moved = set()
    for change in changes:
        fields = {k: target[k] for k in devices.FIELDS if change["old"][k] != target[k]}
        for tid in change["tickets"]:
            core.edit_ticket(con, tid, **fields)
            moved.add(tid)
    # A path resolving successfully is not enough: verify the exact ID before archiving anything.
    linked = con.execute("SELECT ticket_id FROM ticket_devices WHERE model_id=?", (target["id"],))
    if not moved.issubset(tid for tid, in linked):
        raise RuleError("Not every repair linked to the reviewed destination. Nothing was merged.")


@db.atomic
def apply(con, action, ids, value, *, expected, source="app"):
    plan = _plan(con, action, ids, value)
    if plan["revision"] != expected:
        raise RuleError("The catalogue or a repair changed. Preview the changes again.")
    edits = plan["edits"]
    if action in _PARENTS:
        field, table = _PARENTS[action]
        pid, key, dest = plan["parent"]
        if not con.execute(f"UPDATE {table} SET name=?, name_key=? WHERE id=? AND name_key=?",
                           (edits[field], dest, pid, key)).rowcount:
            raise RuleError("The shared label changed. Preview the changes again.")
    if action == "merge":
        _merge_repairs(con, plan["changes"], plan["target"])
    for change in plan["changes"]:
        old, new = change["old"], change["new"]
        mid = old["id"]
        if "archived" in edits:
            con.execute("UPDATE device_models SET archived=? WHERE id=?", (edits["archived"], mid))
        elif action == "model":
            con.execute("UPDATE device_models SET model=?, model_key=? WHERE id=?",
                        (new["model"], devices.key(new["model"]), mid))
        elif action == "move":
            type_id = devices._named(con, "device_types", new["device_type"])
            con.execute("UPDATE device_models SET type_id=? WHERE id=?", (type_id, mid))
        if "archived" not in edits:
            for tid in change["tickets"]:
                core.edit_ticket(con, tid, **edits)
        event = ACTIONS[action]
        if action == "merge":
            event += f" into #{plan['target']['id']}"
        history.catalogue_event(con, source, mid, event, old, new)
