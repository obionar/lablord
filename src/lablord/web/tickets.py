import json
from urllib.parse import parse_qsl, urlencode, urlsplit

import bottle

from .. import core, db, devices, inventory, money, photos
from .common import NotFound, Result, _capped, _edit_snapshot, _int_or_none, _notice, _redirect, _snapshot
from .inventory import PAGE_LIMIT

REPORT_FIELDS = ("repair_report", "diagnosis_report")
DETAIL_FIELDS = tuple(k for k in core.TICKET_FIELDS if k not in REPORT_FIELDS)
TICKET_SECTIONS = {"details": DETAIL_FIELDS, "report": REPORT_FIELDS,
                   "prices": ("parts_cents", "repair_cents", "diagnosis_cents")}


def _ticket(con, tid):
    row = con.execute(
        "SELECT t.*, c.name AS customer_name, c.company AS customer_company FROM tickets t "
        "LEFT JOIN customers c ON c.id=t.customer_id WHERE t.id=?", (tid,)
    ).fetchone()
    if row is None:
        raise NotFound(f"ticket {tid}")
    return dict(row)


def tickets_from_query(con, render, q, partial=False):
    notice = _notice("success", "Saved.") if q.get("saved") else None
    return page_tickets(con, render, q.get("q", ""), q.get("status", ""),
                        q.get("picked", ""), q.get("paid", ""), _int_or_none(q.get("customer")), notice, partial=partial)


def page_tickets(con, render, q="", status="", picked="", paid="", customer=None, notice=None, *, partial=False):
    status = status if status in ("open", "closed", "waiting", "overdue") else ""
    picked = picked if picked in ("yes", "no") else ""
    paid = paid if paid in ("yes", "no") else ""
    pu = {"yes": 1, "no": 0}.get(picked)
    pd = {"yes": 1, "no": 0}.get(paid)
    rows, truncated = _capped(core.list_tickets(con, q or None, status or None, pu, pd, customer, limit=501))
    filters = {k: v for k, v in dict(q=q, status=status, picked=picked, paid=paid, customer=customer).items() if v}
    template = "_tickets_results.html" if partial else "tickets_list.html"
    return Result(200, render(template, tickets=rows, q=q, status=status,
                              picked=picked, paid=paid, customer=customer, notice=notice, truncated=truncated,
                              queue_url="/tickets/?" + urlencode(filters) if filters else None))


def page_ticket_new(con, render, customer_id=None, model_id=None):
    data = {k: "" for k in core.TICKET_FIELDS}
    if model_id is not None:
        model = devices.get_model(con, model_id)
        if not model:
            raise NotFound("device")
        data.update({field: model[field] for field in devices.FIELDS})
    return Result(200, render("ticket_form.html", ticket=None, data=data, errors={}, notice=None,
                              customers=core.list_customers(con), customer_id=customer_id, device_paths=devices.paths(con)))


def page_ticket(con, render, tid, notice=None, back=None):
    with db.transaction(con, immediate=False):
        t = _ticket(con, tid)
        kw = _ticket_kw(con, t, {"back": back}, notice)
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
        "state": ("repaired" if ticket["repaired"] else "not-repaired") if ticket["closed"] else (
            "waiting" if ticket["waiting_parts"] else "open"),
        "payment": str(ticket["paid"]),
        "pickup": str(ticket["picked_up"]),
    }


def _repair_state_snapshot(state):
    return ",".join(state.values())


def _section_snapshot(ticket, section):
    fields = TICKET_SECTIONS[section]
    if section == "report":
        fields += ("report_needs_review",)
    return _edit_snapshot(section, ticket, fields)


def _parts_version(parts):
    return _snapshot([tuple(part) for part in parts])


def _customer_version(t):
    return _snapshot([t["customer_id"], t["customer_name"], t["customer_company"]] if t["customer_id"] else None)


def ticket_version(con, tid):
    with db.transaction(con, immediate=False):
        ticket = _ticket(con, tid)
        versions = {f"{section}_snapshot": _section_snapshot(ticket, section) for section in TICKET_SECTIONS}
        versions["state_snapshot"] = _repair_state_snapshot(_saved_repair_state(ticket))
        versions["parts_version"] = _parts_version(core.parts_for_ticket(con, ticket))
        versions["customer_version"] = _customer_version(ticket)
    return Result(200, json.dumps(versions), {"Content-Type": "application/json", "Cache-Control": "no-store"})


def _part_choices(con, form):
    requested = form.get("action") == "load-parts" or "part_id" in form or "qty" in form
    rows = inventory.component_choices(con, eager_limit=None if requested else PAGE_LIMIT)
    if rows is None:
        return None
    groups = {}
    for pid, name, value, package, location, quantity, category in rows:
        label = " · ".join(filter(None, (name, value, package, location)))
        options = groups.setdefault(category or "Uncategorized", [])
        options.append((core.part_choice(pid, name, value, package), f"{label} ({quantity} in stock)"))
    return sorted(groups.items(), key=lambda group: group[0].lower())


def _ticket_kw(con, t, form, notice, *, fragment=None):
    include_parts = fragment in (None, "parts")
    data = {k: form.get(k, t[k]) for k in core.TICKET_FIELDS}
    customer = dict(id=t["customer_id"], name=t["customer_name"], company=t["customer_company"]) if t["customer_id"] else None
    locked = core.prices_locked(t)
    saved_prices = {key: money.format_cents(t[f"{key}_cents"]) for key in ("diagnosis", "parts", "repair")}
    prices = {key: form.get(key, value) for key, value in saved_prices.items()}
    previous_prices = None
    if locked:
        try:
            changed = _prices(t, form) != tuple(t[k] for k in TICKET_SECTIONS["prices"])
        except ValueError:
            changed = True
        if changed:
            previous_prices = prices
        prices = saved_prices
    saved_state = _saved_repair_state(t)
    state = {key: form.get(key, value) for key, value in saved_state.items()}
    parts_used = core.parts_for_ticket(con, t) if include_parts else []
    photo_rows = photos.list_photos(con, t["id"]) if fragment is None else []
    link = con.execute("SELECT model_id FROM ticket_devices WHERE ticket_id=?", (t["id"],)).fetchone()
    saved_snapshots = {key: _section_snapshot(t, key) for key in TICKET_SECTIONS}
    saved_snapshots["state"] = _repair_state_snapshot(saved_state)
    snapshots = {key: form.get(f"{key}_snapshot", saved) for key, saved in saved_snapshots.items()}
    # A full form response can redisplay a stale draft over newer saved work.
    # Never renew a destructive confirmation for sections the operator didn't see.
    can_confirm = fragment is None and snapshots == saved_snapshots
    return dict(ticket=t, data=data, notice=notice, customer=customer, model_id=link[0] if link else None,
                device_paths=devices.paths(con) if fragment in (None, "details") else [],
                photo_rows=photo_rows, photo_snapshot=core.photo_scope(photo_rows)[1],
                customer_version=_customer_version(t),
                delete_store=db.store_generation(con) if fragment is None else None,
                delete_snapshot=core.ticket_delete_revision(con, t["id"]) if can_confirm else None,
                locked=locked, total=core.total_cents(t),
                **prices, previous_prices=previous_prices,
                back=_queue_url(form.get("back")), selected_part=form.get("part_id", ""),
                 part_qty=form.get("qty", "1"), state=state, saved_state=saved_state,
                 saved_report={k: t[k] or "" for k in REPORT_FIELDS if data[k] != t[k]},
                 saved_details={k: t[k] or "" for k in DETAIL_FIELDS if data[k] != t[k]},
                state_snapshot=snapshots["state"],
                snapshots=snapshots,
                parts_used=parts_used, parts_version=_parts_version(parts_used) if include_parts else None,
                parts_catalog=_part_choices(con, form) if include_parts and not locked else None)


def save_ticket(con, render, tid, form, htmx):
    action = form.get("action", "details")
    if any(key in form for key in ("state", "payment", "pickup")):
        form.setdefault("state_snapshot", "")
    for section, fields in TICKET_SECTIONS.items():
        input_names = ("parts", "repair", "diagnosis") if section == "prices" else fields
        if action == section or any(name in form for name in input_names):
            form.setdefault(f"{section}_snapshot", "")
    if action in TICKET_SECTIONS:
        form["action"] = action
    if action == "load-parts":
        return _ticket_result(con, render, tid, form, htmx, "parts")
    handler = {"details": act_ticket_save, "report": act_ticket_save, "prices": act_ticket_prices,
               "add-part": act_ticket_part_add}.get(action)
    if action.startswith("remove-part:"):
        pid = _int_or_none(action.partition(":")[2])
        if pid is None:
            bottle.abort(400, "Invalid part.")
        return act_ticket_part_remove(con, render, tid, pid, form, htmx)
    return (handler or act_repair_action)(con, render, tid, form, htmx)


def _ticket_result(con, render, tid, form, htmx, section, notice=None):
    partial = htmx and form.get("action") and section in ("details", "parts", "prices", "report")
    with db.transaction(con, immediate=False):
        t = _ticket(con, tid)
        kw = _ticket_kw(con, t, form, notice, fragment=section if partial else None)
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
            # Refresh the deletion state without replacing pending photo uploads.
            body = render("_ticket_form.html", **kw) + render("_ticket_footer.html", refresh=True, **kw)
        return Result(200, body + render("_notice_oob.html", notice=notice, notice_section=section), headers)
    drafts = any((kw["data"][key] or "") != (t[key] or "") for key in core.TICKET_FIELDS)
    drafts |= any(kw[key] != money.format_cents(t[f"{key}_cents"]) for key in ("parts", "repair", "diagnosis"))
    drafts |= bool(kw["selected_part"] or kw["part_qty"] != "1")
    drafts |= kw["state"] != _saved_repair_state(t)
    if drafts or kw["previous_prices"] or not notice or notice["kind"] == "error":
        return Result(200, render("ticket_form.html", **kw))
    query = {"saved": "1"}
    if kw["back"] != "/tickets/":
        query["back"] = kw["back"]
    return Result(303, "", {"Location": f"/tickets/{tid}?{urlencode(query)}"})


def act_ticket_create(con, render, form, htmx):
    cid = _int_or_none(form.get("customer"))
    fields = {k: form.get(k) for k in core.TICKET_FIELDS}
    new_name = (form.get("new_customer_name") or "").strip()
    company = (form.get("new_customer_company") or "").strip()
    new_phone = (form.get("new_customer_phone") or "").strip()
    try:
        with db.transaction(con):
            if new_name and cid:
                raise core.RuleError("Choose an existing customer or enter a new one, not both.")
            if (company or new_phone) and not new_name:
                raise core.RuleError("Enter the new customer’s name.")
            if new_name:
                cid = core.add_customer(con, new_name, phone=new_phone or None, company=company or None)
            if not cid:
                raise core.RuleError("Choose a customer or enter a new one.")
            tid = core.create_ticket(con, cid, **fields)
    except core.RuleError as error:
        message = "That customer no longer exists. Choose another or enter a new one." if str(error).startswith("no customer ") else str(error)
        kw = dict(ticket=None, data=form, errors={"customer": message},
                  notice=_notice("error", message), customers=core.list_customers(con),
                  device_paths=devices.paths(con), customer_id=cid, locked=False, total=0, parts="0.00", repair="0.00")
        if htmx:
            return Result(200, render("_ticket_form.html", **kw) + render("_notice_oob.html", notice=kw["notice"]))
        return Result(200, render("ticket_form.html", **kw))
    if form.get("add_photos") == "1":
        return _redirect(f"/tickets/{tid}/photos", htmx)
    return _redirect(f"/tickets/{tid}?saved=1", htmx)


def _check_section(ticket, form, section):
    key = f"{section}_snapshot"
    if key in form and form[key] != _section_snapshot(ticket, section):
        raise core.RuleError("This section changed since this form was opened. Your draft was not saved. "
                             "Copy your changes, then reload to review the saved values before trying again.")


def act_ticket_save(con, render, tid, form, htmx):
    target = "report" if form.get("action", form.get("section")) == "report" else "details"
    fields = {k: form[k] for k in TICKET_SECTIONS[target] if k in form}
    try:
        with db.transaction(con):
            _check_section(_ticket(con, tid), form, target)
            core.edit_ticket(con, tid, approve_report=form.get("approve_report") == "1", **fields)
    except core.RuleError as error:
        notice = _notice("error", str(error))
    else:
        form = {k: v for k, v in form.items() if k not in fields and k != f"{target}_snapshot"}
        notice = _notice("success", "Repair report saved." if target == "report" else "Repair details saved.")
    return _ticket_result(con, render, tid, form, htmx, target, notice)


def act_repair_action(con, render, tid, form, htmx):
    try:
        if form.get("action") == "review":
            raise core.RuleError("Use the button for the section you want to save.")
        if form.get("action") != "status":
            raise core.RuleError("Choose a repair action.")
        form, notice = _save_status(con, tid, form)
    except core.RuleError as error:
        notice = _notice("error", str(error))
    return _ticket_result(con, render, tid, form, htmx, "actions", notice)


@db.atomic
def _save_status(con, tid, form):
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
        return refreshed, notice
    state, payment, pickup = (form.get(key, current[key]) for key in current)
    if state not in ("open", "waiting", "repaired", "not-repaired") or payment not in ("0", "1") or pickup not in ("0", "1"):
        raise core.RuleError("Choose a valid repair status, payment and pickup.")
    opening = state in ("open", "waiting")
    is_return = ticket["picked_up"] and pickup == "0" and (ticket["closed"] or not opening)
    # A combined payment + return applies payment before reopening the ticket.
    locking = not opening and payment == "1" and not core.prices_locked(ticket)
    handoff = not opening and pickup == "1" and not ticket["picked_up"]
    if locking or handoff:
        if form.get("prices_snapshot") != _section_snapshot(ticket, "prices"):
            raise core.RuleError("Prices changed or could not be verified. Reload and review charges before payment or pickup.")
        try:
            changed = _prices(ticket, form) != tuple(ticket[k] for k in TICKET_SECTIONS["prices"])
        except ValueError:
            changed = True
        if changed:
            raise core.RuleError("Save your price changes before payment or pickup.")
    if opening:
        if payment != current["payment"] or (pickup != current["pickup"] and not is_return):
            raise core.RuleError("Payment and pickup can only change while closing or while closed.")
        if is_return:
            core.set_toggle(con, tid, "picked_up", 0)
        if state != current["state"] or is_return:
            core.set_status(con, tid, state)
    else:
        if not ticket["closed"]:
            core.set_status(con, tid, "closed")
        for field, value in (("paid", int(payment)), ("repaired", int(state == "repaired")), ("picked_up", int(pickup))):
            if ticket[field] != value:
                core.set_toggle(con, tid, field, value)
    form = {key: value for key, value in form.items() if key not in state_keys}
    message = "Return recorded. Repair reopened." if is_return else "Status saved."
    return form, _notice("success", message)


def _prices(ticket, form):
    # An absent field keeps its price; a blank one is an error.
    return tuple(money.parse_cents(form[k]) if k in form else ticket[f"{k}_cents"] for k in ("parts", "repair", "diagnosis"))


def act_ticket_prices(con, render, tid, form, htmx):
    try:
        with db.transaction(con):
            t = _ticket(con, tid)
            _check_section(t, form, "prices")
            core.update_prices(con, tid, *_prices(t, form))
    except (ValueError, core.RuleError) as e:
        return _ticket_result(con, render, tid, form, htmx, "prices", _notice("error", str(e)))
    form = {k: v for k, v in form.items() if k not in ("parts", "repair", "diagnosis", "prices_snapshot")}
    if form.get("state_snapshot") == _repair_state_snapshot(_saved_repair_state(t)):
        form.pop("state_snapshot")
        if form.get("payment") == str(t["paid"]):
            form.pop("payment")
    return _ticket_result(con, render, tid, form, htmx, "prices", _notice("success", "Prices updated."))


def act_ticket_delete(con, render, tid, form, htmx):
    try:
        expected_closed = form.get("expected_closed")
        if expected_closed not in ("0", "1"):
            raise core.RuleError("Confirmation is out of date. Review the current repair before deleting.")
        core.delete_ticket(con, tid, expected_closed=int(expected_closed),
                           expected_photos=form.get("expected_photos", ""),
                           expected_revision=form.get("delete_snapshot", ""))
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
    choice = form.get("part_id", "")
    pid = _int_or_none(choice.partition(":")[0])
    try:
        if pid is None:
            raise core.RuleError("Choose a part.")
        core.add_ticket_part(con, tid, pid, form.get("qty", ""), expected_qty=_expected_part_qty(form, pid),
                             expected_choice=choice)
    except (core.RuleError, inventory.ValidationError, inventory.NotFound) as e:
        return _ticket_result(con, render, tid, form, htmx, "parts", _notice("error", str(e)))
    return _ticket_result(con, render, tid, dict(form, part_id="", qty="1"), htmx, "parts",
                          _notice("success", "Part added."))


def act_ticket_part_remove(con, render, tid, pid, form, htmx):
    try:
        core.remove_ticket_part(con, tid, pid, expected_qty=_expected_part_qty(form, pid))
    except (core.RuleError, inventory.ValidationError, inventory.NotFound) as e:
        return _ticket_result(con, render, tid, form, htmx, "parts", _notice("error", str(e)))
    return _ticket_result(con, render, tid, form, htmx, "parts", _notice("success", "Part removed; stock returned."))
