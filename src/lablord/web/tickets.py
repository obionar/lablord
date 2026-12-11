import json
from urllib.parse import parse_qsl, urlencode, urlsplit

import bottle

from .. import core, db, inventory, money, photos
from .common import NotFound, Result, _capped, _edit_snapshot, _int_or_none, _notice, _redirect, _snapshot

DETAIL_FIELDS = tuple(k for k in core.TICKET_FIELDS if k != "repair_report")
TICKET_SECTIONS = {"details": DETAIL_FIELDS, "report": ("repair_report",),
                   "prices": ("parts_cents", "repair_cents")}


def _ticket(con, tid):
    row = con.execute(
        "SELECT t.*, c.name AS customer_name FROM tickets t "
        "LEFT JOIN customers c ON c.id=t.customer_id WHERE t.id=?", (tid,)
    ).fetchone()
    if row is None:
        raise NotFound(f"ticket {tid}")
    return dict(row)


def tickets_from_query(con, render, q):
    notice = _notice("success", "Saved.") if q.get("saved") else None
    return page_tickets(con, render, q.get("q", ""), q.get("status", ""),
                        q.get("picked", ""), q.get("paid", ""), _int_or_none(q.get("customer")), notice)


def page_tickets(con, render, q="", status="", picked="", paid="", customer=None, notice=None):
    status = status if status in ("open", "closed") else ""
    picked = picked if picked in ("yes", "no") else ""
    paid = paid if paid in ("yes", "no") else ""
    pu = {"yes": 1, "no": 0}.get(picked)
    pd = {"yes": 1, "no": 0}.get(paid)
    rows, truncated = _capped(core.list_tickets(con, q or None, status or None, pu, pd, customer, limit=501))
    filters = {k: v for k, v in dict(q=q, status=status, picked=picked, paid=paid, customer=customer).items() if v}
    return Result(200, render("tickets_list.html", tickets=rows, q=q, status=status,
                              picked=picked, paid=paid, customer=customer, notice=notice, truncated=truncated,
                              queue_url="/tickets/?" + urlencode(filters) if filters else None))


def page_ticket_new(con, render, customer_id=None):
    data = {k: "" for k in core.TICKET_FIELDS}
    return Result(200, render("ticket_form.html", ticket=None, data=data, errors={}, notice=None,
                              customers=core.list_customers(con), customer_id=customer_id))


def page_ticket(con, render, tid, notice=None, back=None):
    with db.transaction(con, immediate=False):
        t = _ticket(con, tid)
        kw = _ticket_kw(con, t, {"back": back}, {}, notice)
    return Result(200, render("ticket_form.html", **kw))


def _queue_url(value):
    try:
        path = urlsplit(value or "")
    except ValueError:
        return "/tickets/"
    if path.scheme or path.netloc or path.path != "/tickets/":
        return "/tickets/"
    query = urlencode(parse_qsl(path.query))
    return f"/tickets/?{query}" if query else "/tickets/"


def _saved_repair_state(ticket):
    return {
        "state": ("repaired" if ticket["repaired"] else "not-repaired") if ticket["closed"] else "open",
        "payment": str(ticket["paid"]),
        "pickup": str(ticket["picked_up"]),
    }


def _repair_state_snapshot(state):
    return ",".join(state.values())


def _section_snapshot(ticket, section):
    return _edit_snapshot(section, ticket, TICKET_SECTIONS[section])


def _parts_version(parts):
    return _snapshot([tuple(part) for part in parts])


def _customer_version(t):
    return _snapshot([t["customer_id"], t["customer_name"]] if t["customer_id"] else None)


def ticket_version(con, tid):
    with db.transaction(con, immediate=False):
        ticket = _ticket(con, tid)
        versions = {f"{section}_snapshot": _section_snapshot(ticket, section) for section in TICKET_SECTIONS}
        versions["state_snapshot"] = _repair_state_snapshot(_saved_repair_state(ticket))
        versions["parts_version"] = _parts_version(core.list_ticket_parts(con, tid))
        versions["customer_version"] = _customer_version(ticket)
    return Result(200, json.dumps(versions), {"Content-Type": "application/json", "Cache-Control": "no-store"})


def _ticket_kw(con, t, form, errors, notice, *, fragment=None):
    include_parts = fragment in (None, "parts")
    data = {k: t[k] for k in core.TICKET_FIELDS}
    if form:
        for k in core.TICKET_FIELDS:
            if k in form:
                data[k] = form[k]
    customer = dict(id=t["customer_id"], name=t["customer_name"]) if t["customer_id"] else None
    form = form or {}
    locked = core.prices_locked(t)
    saved_state = _saved_repair_state(t)
    state = {key: form.get(key, value) for key, value in saved_state.items()}
    parts_used = core.list_ticket_parts(con, t["id"]) if include_parts else []
    photo_rows = photos.list_photos(con, t["id"]) if fragment is None else []
    return dict(ticket=t, data=data, errors=errors or {}, notice=notice, customer=customer,
                photo_rows=photo_rows, photo_snapshot=core.photo_scope(photo_rows)[1],
                customer_version=_customer_version(t),
                delete_store=db.store_generation(con) if fragment is None else None,
                locked=locked, total=t["parts_cents"] + t["repair_cents"],
                parts=form.get("parts", money.format_cents(t["parts_cents"])),
                repair=form.get("repair", money.format_cents(t["repair_cents"])),
                back=_queue_url(form.get("back")), selected_part=form.get("part_id", ""),
                part_qty=form.get("qty", "1"), state=state,
                state_snapshot=form.get("state_snapshot", _repair_state_snapshot(saved_state)),
                snapshots={section: form.get(f"{section}_snapshot", _section_snapshot(t, section))
                           for section in TICKET_SECTIONS},
                parts_used=parts_used, parts_version=_parts_version(parts_used) if include_parts else None,
                parts_catalog=[] if locked or not include_parts else [
                    dict(r, category_name=r["category_name"] or "Uncategorized")
                    for r in inventory.list_components(con)])


def save_ticket(con, render, tid, data, htmx):
    action = data.get("action", "details")
    for section, fields in TICKET_SECTIONS.items():
        input_names = ("parts", "repair") if section == "prices" else fields
        if action == section or any(name in data for name in input_names):
            data.setdefault(f"{section}_snapshot", "")
    if action in TICKET_SECTIONS:
        data["action"] = action
    handler = {"details": act_ticket_save, "report": act_ticket_save, "prices": act_ticket_prices,
               "add-part": act_ticket_part_add}.get(action)
    if action.startswith("remove-part:"):
        pid = _int_or_none(action.partition(":")[2])
        if pid is None:
            bottle.abort(400, "Invalid part.")
        return act_ticket_part_remove(con, render, tid, pid, data, htmx)
    return (handler or act_repair_action)(con, render, tid, data, htmx)


def _ticket_result(con, render, tid, form, errors, notice, htmx, section=None):
    t = _ticket(con, tid)
    partial = htmx and form and form.get("action") and section in ("details", "parts", "prices", "report")
    kw = _ticket_kw(con, t, form, errors, notice, fragment=section if partial else None)
    kw["notice_section"] = section
    if htmx:
        headers = {}
        if partial:
            target = f"#repair-{section}"
            headers = {"HX-Retarget": target, "HX-Reselect": target, "HX-Reswap": "outerHTML"}
            kw["partial"] = True
            body = render(f"_ticket_{section}.html", **kw) + render("_ticket_print.html", **kw)
            if section != "details":
                body += render("_ticket_meta.html", **kw)
        else:
            body = render("_ticket_form.html", **kw)
        return Result(200, body + render("_notice_oob.html", notice=notice, notice_section=section), headers)
    drafts = any((kw["data"][key] or "") != (t[key] or "") for key in core.TICKET_FIELDS)
    drafts |= any(kw[key] != money.format_cents(t[f"{key}_cents"]) for key in ("parts", "repair"))
    drafts |= bool(kw["selected_part"] or kw["part_qty"] != "1")
    drafts |= kw["state"] != _saved_repair_state(t)
    if drafts or errors or (notice and notice["kind"] == "error"):
        return Result(200, render("ticket_form.html", **kw))
    query = {"saved": "1"}
    if kw["back"] != "/tickets/":
        query["back"] = kw["back"]
    return Result(303, "", {"Location": f"/tickets/{tid}?{urlencode(query)}"})


def act_ticket_create(con, render, form, htmx):
    cid = _int_or_none(form.get("customer"))
    fields = {k: form.get(k) for k in core.TICKET_FIELDS}
    new_name = (form.get("new_customer_name") or "").strip()
    new_phone = (form.get("new_customer_phone") or "").strip()
    try:
        with db.transaction(con):
            if new_name and cid:
                raise core.RuleError("Choose an existing customer or enter a new one, not both.")
            if new_phone and not new_name:
                raise core.RuleError("Enter the new customer’s name.")
            if new_name:
                cid = core.add_customer(con, new_name, phone=new_phone or None)
            if not cid:
                raise core.RuleError("Choose a customer or enter a new one.")
            tid = core.create_ticket(con, cid, **fields)
    except core.RuleError as error:
        message = "That customer no longer exists. Choose another or enter a new one." if str(error).startswith("no customer ") else str(error)
        kw = dict(ticket=None, data=form, errors={"customer": message},
                  notice=_notice("error", message), customers=core.list_customers(con),
                  customer_id=cid, locked=False, total=0, parts="0.00", repair="0.00")
        if htmx:
            return Result(200, render("_ticket_form.html", **kw) + render("_notice_oob.html", notice=kw["notice"]))
        return Result(200, render("ticket_form.html", **kw))
    if form.get("add_photos") == "1":
        return _redirect(f"/tickets/{tid}/photos", htmx)
    return _redirect(f"/tickets/{tid}?saved=1", htmx)


def _ticket_section_conflict(con, render, ticket, form, htmx, section):
    key = f"{section}_snapshot"
    if key in form and form[key] != _section_snapshot(ticket, section):
        notice = _notice("error", "This section changed since this form was opened. Your draft was not saved. "
                         "Copy your changes, then reload to review the saved values before trying again.")
        return _ticket_result(con, render, ticket["id"], form, {}, notice, htmx, section=section)
    return None


@db.atomic
def act_ticket_save(con, render, tid, form, htmx):
    ticket = _ticket(con, tid)
    section = {"details": "text", "report": "report"}.get(form.get("action"), form.get("section"))
    if section == "text":
        allowed = DETAIL_FIELDS
    elif section == "report":
        allowed = ["repair_report"]
    else:
        allowed = core.TICKET_FIELDS
    target, message = ("report", "Repair report saved.") if section == "report" else ("details", "Repair details saved.")
    conflict = _ticket_section_conflict(con, render, ticket, form, htmx, target)
    if conflict:
        return conflict
    fields = {k: form[k] for k in allowed if k in form}
    core.edit_ticket(con, tid, **fields)
    form = {k: v for k, v in form.items() if k != f"{target}_snapshot"}
    return _ticket_result(con, render, tid, form, None, _notice("success", message), htmx, section=target)


@db.atomic
def act_repair_action(con, render, tid, form, htmx):
    action = form.get("action")
    if action == "review":
        return _ticket_result(con, render, tid, form, {}, _notice("error", "Use the button for the section you want to save."), htmx, section="actions")
    if action != "status":
        return _ticket_result(con, render, tid, form, {}, _notice("error", "Choose a repair action."), htmx, section="actions")
    ticket = _ticket(con, tid)
    current = _saved_repair_state(ticket)
    state_keys = {*current, "state_snapshot"}
    snapshot = form.get("state_snapshot", "")
    if snapshot != _repair_state_snapshot(current):
        refreshed = {key: value for key, value in form.items() if key not in state_keys}
        original = snapshot.split(",")
        if len(original) == len(current):
            for (key, saved), previous in zip(current.items(), original):
                if saved == previous and key in form:
                    refreshed[key] = form[key]
        notice = _notice("error", "Status changed since this form was opened. Review the current values before saving.")
        return _ticket_result(con, render, tid, refreshed, {}, notice, htmx, section="actions")
    state, payment, pickup = (form.get(key, current[key]) for key in current)
    try:
        if state not in ("open", "repaired", "not-repaired") or payment not in ("0", "1") or pickup not in ("0", "1"):
            raise core.RuleError("Choose a valid repair status, payment and pickup.")
        is_return = ticket["picked_up"] and pickup == "0" and (ticket["closed"] or state != "open")
        if state != "open" and payment == "1" and not is_return and not core.prices_locked(ticket):
            for key in ("parts", "repair"):
                amount = form.get(key)
                try:
                    changed = amount is not None and money.parse_cents(amount) != ticket[f"{key}_cents"]
                except ValueError:
                    changed = True
                if changed:
                    raise core.RuleError("Save your price changes before locking this repair.")
        if state == "open":
            if payment != current["payment"] or (pickup != current["pickup"] and not is_return):
                raise core.RuleError("Payment and pickup can only change while closing or while closed.")
            if is_return:
                core.set_toggle(con, tid, "picked_up", 0)
            elif ticket["closed"]:
                core.set_status(con, tid, "open")
        else:
            if not ticket["closed"]:
                core.set_status(con, tid, "closed")
            for field, value in (("paid", int(payment)), ("repaired", int(state == "repaired")), ("picked_up", int(pickup))):
                if ticket[field] != value:
                    core.set_toggle(con, tid, field, value)
    except core.RuleError as error:
        return _ticket_result(con, render, tid, form, {}, _notice("error", str(error)), htmx, section="actions")
    form = {key: value for key, value in form.items() if key not in state_keys}
    message = "Return recorded. Repair reopened." if is_return else "Status saved."
    return _ticket_result(con, render, tid, form, {}, _notice("success", message), htmx, section="actions")


@db.atomic
def act_ticket_prices(con, render, tid, form, htmx):
    t = _ticket(con, tid)
    conflict = _ticket_section_conflict(con, render, t, form, htmx, "prices")
    if conflict:
        return conflict
    parts_raw, repair_raw = form.get("parts"), form.get("repair")
    try:
        # An absent field keeps its price; a blank one is an error, not a silent no-op.
        parts = money.parse_cents(parts_raw) if parts_raw is not None else t["parts_cents"]
        repair = money.parse_cents(repair_raw) if repair_raw is not None else t["repair_cents"]
    except ValueError as e:
        return _ticket_result(con, render, tid, form, {"prices": str(e)}, _notice("error", str(e)), htmx, section="prices")
    try:
        core.update_prices(con, tid, parts, repair)
    except core.RuleError as e:
        return _ticket_result(con, render, tid, form, {}, _notice("error", str(e)), htmx, section="prices")
    form = {k: v for k, v in form.items() if k not in ("parts", "repair", "prices_snapshot")}
    if form.get("state_snapshot") == _repair_state_snapshot(_saved_repair_state(t)):
        form.pop("state_snapshot")
        if form.get("payment") == str(t["paid"]):
            form.pop("payment")
    return _ticket_result(con, render, tid, form, None, _notice("success", "Prices updated."), htmx, section="prices")


def act_ticket_delete(con, render, tid, form, htmx):
    try:
        expected_closed = form.get("expected_closed")
        if expected_closed not in ("0", "1"):
            raise core.RuleError("Confirmation is out of date. Review the current repair before deleting.")
        core.delete_ticket(con, tid, expected_closed=int(expected_closed),
                           expected_photos=form.get("expected_photos", ""))
    except core.RuleError as error:
        result = page_ticket(con, render, tid, _notice("error", str(error)))
        result.status = 409
        return result
    return _redirect("/tickets/", htmx)


def _expected_part_qty(form, pid):
    if "parts_snapshot" in form:
        qty = _int_or_none(form.get(f"part_qty_{pid}", "0"))
        if qty is None or qty < 0:
            raise core.RuleError("Invalid previous part quantity.")
        return qty
    return None


def act_ticket_part_add(con, render, tid, form, htmx):
    _ticket(con, tid)
    pid = _int_or_none(form.get("part_id"))
    if pid is None:
        return _ticket_result(con, render, tid, form, {}, _notice("error", "Choose a part."), htmx, section="parts")
    try:
        core.add_ticket_part(con, tid, pid, form.get("qty", ""), expected_qty=_expected_part_qty(form, pid))
    except (core.RuleError, inventory.ValidationError, inventory.NotFound) as e:
        return _ticket_result(con, render, tid, form, {}, _notice("error", str(e)), htmx, section="parts")
    return _ticket_result(con, render, tid, dict(form, part_id="", qty="1"), None,
                          _notice("success", "Part added."), htmx, section="parts")


def act_ticket_part_remove(con, render, tid, pid, form, htmx):
    _ticket(con, tid)
    try:
        core.remove_ticket_part(con, tid, pid, expected_qty=_expected_part_qty(form, pid))
    except (core.RuleError, inventory.ValidationError, inventory.NotFound) as e:
        return _ticket_result(con, render, tid, form, {}, _notice("error", str(e)), htmx, section="parts")
    return _ticket_result(con, render, tid, form, None, _notice("success", "Part removed; stock returned."), htmx, section="parts")
