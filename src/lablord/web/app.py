from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlparse

import bottle
from jinja2 import Environment, FileSystemLoader, select_autoescape

from .. import core, db, inventory, money

TEMPLATES = Path(__file__).parent / "templates"
STATIC = Path(__file__).parent / "static"
LOOPBACK = {"127.0.0.1", "localhost", "::1"}


class NotFound(Exception):
    pass


class Result:
    def __init__(self, status=200, body="", headers=None):
        self.status = status
        self.body = body
        self.headers = headers or {}


def check_request(method, host, origin, sec_fetch_site):
    host = (host or "").strip().lower()
    if host.startswith("["):
        hostname, sep, rest = host[1:].partition("]")
        if not sep or (rest and (not rest.startswith(":") or not rest[1:].isdigit())):
            return "forbidden host"
    elif host.count(":") == 1:
        hostname, port = host.split(":", 1)
        if not port.isdigit():
            return "forbidden host"
    else:
        hostname = host
    if hostname not in LOOPBACK:
        return "forbidden host"
    if method == "POST":
        if sec_fetch_site == "cross-site":
            return "cross-site request blocked"
        if origin:
            parsed = urlparse(origin)
            if parsed.hostname not in LOOPBACK or parsed.netloc.lower() != host:
                return "cross-origin request blocked"
    return None


def make_env(shop_name="LabLord"):
    env = Environment(loader=FileSystemLoader(str(TEMPLATES)), autoescape=select_autoescape(["html"]))
    env.filters["cents"] = money.format_cents
    env.globals.update(shop_name=shop_name, app_name=shop_name)
    return env


def _customer(con, cid):
    row = con.execute("SELECT * FROM customers WHERE id=?", (cid,)).fetchone()
    if row is None:
        raise NotFound(f"customer {cid}")
    return dict(row)


def _ticket(con, tid):
    row = con.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
    if row is None:
        raise NotFound(f"ticket {tid}")
    return dict(row)


def _notice(kind, text):
    return {"kind": kind, "text": text}


def _int_or_none(v):
    try:
        value = int(v)
    except (TypeError, ValueError):
        return None
    return value if -2**63 <= value <= 2**63 - 1 else None


def _capped(rows):
    rows = [dict(r) for r in rows]
    return rows[:500], len(rows) > 500


# --- pages -----------------------------------------------------------------

def page_dashboard(con, render):
    return Result(200, render("dashboard.html", stats=core.stats(con),
                              open_repairs=core.list_tickets(con, status="open", limit=5),
                              awaiting_pickup=core.list_tickets(con, status="closed", picked_up=0, limit=5),
                              picked_up_unpaid=core.list_tickets(con, picked_up=1, paid=0, limit=5)))


def page_customers(con, render, q="", notice=None):
    rows, truncated = _capped(core.list_customers(con, q or None, limit=501))
    return Result(200, render("customers_list.html", customers=rows, q=q, notice=notice, truncated=truncated))


def page_customer_new(con, render):
    return Result(200, render("customer_form.html", customer=None, data={}, errors={}, notice=None, tickets=[]))


def page_customer(con, render, cid, notice=None):
    cust = _customer(con, cid)
    tickets, truncated = _capped(core.list_tickets(con, customer_id=cid, limit=501))
    data = {k: cust[k] for k in core.CUSTOMER_FIELDS}
    return Result(200, render("customer_form.html", customer=cust, data=data, errors={}, notice=notice,
                              tickets=tickets, truncated=truncated))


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
    customers = [dict(r) for r in core.list_customers(con)]
    data = {k: "" for k in core.TICKET_FIELDS}
    return Result(200, render("ticket_form.html", ticket=None, data=data, errors={}, notice=None,
                              customers=customers, customer_id=customer_id, locked=False, total=0, parts="0.00", repair="0.00"))


def page_ticket(con, render, tid, notice=None, back=None):
    t = _ticket(con, tid)
    return Result(200, render("ticket_form.html", **_ticket_kw(con, t, {"back": back}, {}, notice)))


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


def _ticket_kw(con, t, form, errors, notice, *, include_parts=True):
    data = {k: t[k] for k in core.TICKET_FIELDS}
    if form:
        for k in core.TICKET_FIELDS:
            if k in form:
                data[k] = form[k]
    customer = core.get_customer(con, t["customer_id"]) if t["customer_id"] else None
    form = form or {}
    locked = core.prices_locked(t)
    saved_state = _saved_repair_state(t)
    state = {key: form.get(key, value) for key, value in saved_state.items()}
    return dict(ticket=t, data=data, errors=errors or {}, notice=notice, customer=customer,
                locked=locked, total=t["parts_cents"] + t["repair_cents"],
                parts=form.get("parts", money.format_cents(t["parts_cents"])),
                repair=form.get("repair", money.format_cents(t["repair_cents"])),
                back=_queue_url(form.get("back")), selected_part=form.get("part_id", ""),
                part_qty=form.get("qty", "1"), state=state,
                state_snapshot=form.get("state_snapshot", _repair_state_snapshot(saved_state)),
                parts_used=core.list_ticket_parts(con, t["id"]) if include_parts else [],
                parts_catalog=[] if locked or not include_parts else [
                    dict(r, category_name=r["category_name"] or "Uncategorized")
                    for r in inventory.list_components(con)])


# --- customer actions ------------------------------------------------------

def _customer_result(con, render, cid, form, errors, notice, htmx):
    cust = _customer(con, cid)
    tickets, truncated = _capped(core.list_tickets(con, customer_id=cid, limit=501))
    data = form if form is not None else {k: cust[k] for k in core.CUSTOMER_FIELDS}
    if htmx:
        body = render("_customer_form.html", customer=cust, data=data, errors=errors or {})
        return Result(200, body + render("_notice_oob.html", notice=notice))
    if errors:
        return Result(200, render("customer_form.html", customer=cust, data=data, errors=errors, notice=notice,
                                  tickets=tickets, truncated=truncated))
    return Result(303, "", {"Location": f"/customers/{cid}?saved=1"})


def act_customer_create(con, render, form, htmx):
    name = (form.get("name") or "").strip()
    if not name:
        if htmx:
            return Result(200, render("_customer_form.html", customer=None, data=form, errors={"name": "Name is required."})
                          + render("_notice_oob.html", notice=_notice("error", "Name is required.")))
        return Result(200, render("customer_form.html", customer=None, data=form, errors={"name": "Name is required."},
                                  notice=_notice("error", "Name is required."), tickets=[]))
    fields = {k: form.get(k) for k in core.CUSTOMER_FIELDS if k != "name"}
    cid = core.add_customer(con, name, **fields)
    return Result(200 if htmx else 303, "", {"HX-Redirect" if htmx else "Location": f"/customers/{cid}?saved=1"})


def act_customer_save(con, render, cid, form, htmx):
    _customer(con, cid)
    name = (form.get("name") or "").strip()
    if not name:
        return _customer_result(con, render, cid, form, {"name": "Name is required."}, _notice("error", "Name is required."), htmx)
    fields = {k: form.get(k) for k in core.CUSTOMER_FIELDS if k != "name"}
    core.edit_customer(con, cid, name=name, **fields)
    return _customer_result(con, render, cid, None, None, _notice("success", "Customer saved."), htmx)


def act_customer_delete(con, render, cid, cascade, htmx):
    _customer(con, cid)
    core.delete_customer(con, cid, cascade=cascade)
    return Result(200 if htmx else 303, "", {"HX-Redirect" if htmx else "Location": "/customers/"})


# --- ticket actions --------------------------------------------------------

def _ticket_result(con, render, tid, form, errors, notice, htmx, section=None):
    t = _ticket(con, tid)
    partial = htmx and form and form.get("action") and section in ("details", "parts", "prices", "report")
    kw = _ticket_kw(con, t, form, errors, notice, include_parts=not partial or section == "parts")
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
    return Result(200 if htmx else 303, "", {"HX-Redirect" if htmx else "Location": f"/tickets/{tid}?saved=1"})


def act_ticket_save(con, render, tid, form, htmx):
    _ticket(con, tid)
    section = {"details": "text", "report": "report"}.get(form.get("action"), form.get("section"))
    if section == "text":
        allowed = [k for k in core.TICKET_FIELDS if k != "repair_report"]
    elif section == "report":
        allowed = ["repair_report"]
    else:
        allowed = core.TICKET_FIELDS
    fields = {k: form.get(k) for k in allowed if k in form}
    core.edit_ticket(con, tid, **fields)
    target, message = ("report", "Repair report saved.") if section == "report" else ("details", "Repair details saved.")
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
def act_ticket_state(con, render, tid, form, htmx):
    t = _ticket(con, tid)
    current = "closed" if t["closed"] else "open"
    status = form.get("status") or current
    if status not in ("open", "closed"):
        status = current
    if status != current:
        core.set_status(con, tid, status)
    t = _ticket(con, tid)
    if t["closed"]:
        # picked_up=no can reopen the ticket; apply it last so no other choice is skipped.
        for field in ("paid", "repaired", "picked_up"):
            val = 1 if form.get(field) in ("1", "yes", "on") else 0
            if val != t[field]:
                core.set_toggle(con, tid, field, val)
                t = _ticket(con, tid)
                if not t["closed"]:
                    break
    return _ticket_result(con, render, tid, form, None, _notice("success", "State updated."), htmx)


@db.atomic
def act_ticket_prices(con, render, tid, form, htmx):
    t = _ticket(con, tid)
    parts_raw, repair_raw = form.get("parts"), form.get("repair")
    try:
        parts = money.parse_cents(parts_raw) if parts_raw not in (None, "") else t["parts_cents"]
        repair = money.parse_cents(repair_raw) if repair_raw not in (None, "") else t["repair_cents"]
    except ValueError as e:
        return _ticket_result(con, render, tid, form, {"prices": str(e)}, _notice("error", str(e)), htmx, section="prices")
    try:
        core.update_prices(con, tid, parts, repair)
    except core.RuleError as e:
        return _ticket_result(con, render, tid, form, {}, _notice("error", str(e)), htmx, section="prices")
    form = {k: v for k, v in form.items() if k not in ("parts", "repair")}
    if form.get("state_snapshot") == _repair_state_snapshot(_saved_repair_state(t)):
        form.pop("state_snapshot")
        if form.get("payment") == str(t["paid"]):
            form.pop("payment")
    return _ticket_result(con, render, tid, form, None, _notice("success", "Prices updated."), htmx, section="prices")


def act_ticket_delete(con, render, tid, htmx):
    _ticket(con, tid)
    core.delete_ticket(con, tid)
    return Result(200 if htmx else 303, "", {"HX-Redirect" if htmx else "Location": "/tickets/"})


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
        qty = form.get("qty", "" if form.get("action") == "add-part" else 1)
        core.add_ticket_part(con, tid, pid, qty, expected_qty=_expected_part_qty(form, pid))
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


# --- app -------------------------------------------------------------------

def create_app(data_dir, shop_name="LabLord"):
    from . import inventory as inv

    app = bottle.Bottle()
    env = make_env(shop_name)

    def render(name, **kw):
        if "active" not in kw:
            try:
                p = bottle.request.path
                kw["active"] = "dashboard" if p == "/" else \
                    "customers" if p.startswith("/customers") else \
                    "tickets" if p.startswith("/tickets") else \
                    "parts" if p.startswith("/parts") else \
                    "categories" if p.startswith("/categories") else \
                    "locations" if p.startswith("/locations") else ""
            except RuntimeError:
                kw["active"] = ""
        return env.get_template(name).render(**kw)

    @contextmanager
    def conn():
        c = db.connect(data_dir)
        try:
            yield c
        finally:
            c.close()

    def htmx():
        return bottle.request.headers.get("HX-Request") == "true"

    def apply(result):
        bottle.response.status = result.status
        for k, v in result.headers.items():
            bottle.response.set_header(k, v)
        return result.body

    def handle(fn, *a, **k):
        try:
            return apply(fn(*a, **k))
        except NotFound as e:
            bottle.response.status = 404
            return render("404.html", message=str(e))
        except inventory.ValidationError as e:
            bottle.response.status = 400
            return render("404.html", heading="Bad request", message=str(e))
        except OverflowError:
            bottle.response.status = 404
            return render("404.html", message="record")

    @app.hook("before_request")
    def guard():
        err = check_request(bottle.request.method, bottle.request.headers.get("Host"),
                            bottle.request.headers.get("Origin"), bottle.request.headers.get("Sec-Fetch-Site"))
        if err:
            bottle.abort(403, err)

    @app.hook("after_request")
    def security_headers():
        bottle.response.set_header("X-Frame-Options", "DENY")
        bottle.response.set_header("Content-Security-Policy", "frame-ancestors 'none'")

    @app.error(400)
    def bad_request(error):
        bottle.response.status = 400
        return render("404.html", heading="Bad request", message=getattr(error, "body", "Bad request."))

    @app.error(404)
    def not_found(error):
        bottle.response.status = 404
        return render("404.html", message="Page not found.")

    @app.error(405)
    def method_not_allowed(error):
        bottle.response.status = 405
        return render("404.html", heading="Method not allowed",
                      message="That action is not allowed here.")

    def _decode(values):
        try:
            return values.decode()
        except UnicodeDecodeError:
            bottle.abort(400, "Invalid character encoding.")

    def form():
        return {k: v for k, v in _decode(bottle.request.forms).items()}

    def query():
        return _decode(bottle.request.query)

    @app.get("/")
    def dashboard():
        with conn() as c:
            return handle(page_dashboard, c, render)

    @app.get("/customers/")
    def customers():
        q = query().get("q", "")
        notice = _notice("success", "Saved.") if query().get("saved") else None
        with conn() as c:
            return handle(page_customers, c, render, q, notice)

    @app.get("/customers/new")
    def customer_new():
        with conn() as c:
            return handle(page_customer_new, c, render)

    @app.get("/customers/<cid:int>")
    def customer(cid):
        notice = _notice("success", "Saved.") if query().get("saved") else None
        with conn() as c:
            return handle(page_customer, c, render, cid, notice)

    @app.post("/customers/new")
    def customer_create():
        with conn() as c:
            return handle(act_customer_create, c, render, form(), htmx())

    @app.post("/customers/<cid:int>")
    def customer_save(cid):
        with conn() as c:
            return handle(act_customer_save, c, render, cid, form(), htmx())

    @app.post("/customers/<cid:int>/delete")
    def customer_delete(cid):
        with conn() as c:
            return handle(act_customer_delete, c, render, cid, form().get("cascade") == "1", htmx())

    @app.get("/tickets/")
    def tickets():
        q = query()
        notice = _notice("success", "Saved.") if q.get("saved") else None
        with conn() as c:
            return handle(page_tickets, c, render, q.get("q", ""), q.get("status", ""),
                          q.get("picked", ""), q.get("paid", ""),
                          _int_or_none(q.get("customer")), notice)

    @app.get("/tickets/new")
    def ticket_new():
        cid = _int_or_none(query().get("customer"))
        with conn() as c:
            return handle(page_ticket_new, c, render, cid)

    @app.get("/tickets/<tid:int>")
    def ticket(tid):
        q = query()
        notice = _notice("success", "Saved.") if q.get("saved") else None
        with conn() as c:
            return handle(page_ticket, c, render, tid, notice, q.get("back"))

    @app.post("/tickets/new")
    def ticket_create():
        with conn() as c:
            return handle(act_ticket_create, c, render, form(), htmx())

    @app.post("/tickets/<tid:int>")
    def ticket_save(tid):
        data = form()
        action = data.get("action", "details")
        handler = {"details": act_ticket_save, "report": act_ticket_save, "prices": act_ticket_prices,
                   "add-part": act_ticket_part_add}.get(action)
        with conn() as c:
            if action.startswith("remove-part:"):
                pid = _int_or_none(action.partition(":")[2])
                if pid is None:
                    bottle.abort(400, "Invalid part.")
                return handle(act_ticket_part_remove, c, render, tid, pid, data, htmx())
            return handle(handler or act_repair_action, c, render, tid, data, htmx())

    @app.post("/tickets/<tid:int>/state")
    def ticket_state(tid):
        with conn() as c:
            return handle(act_ticket_state, c, render, tid, form(), htmx())

    @app.post("/tickets/<tid:int>/prices")
    def ticket_prices(tid):
        with conn() as c:
            return handle(act_ticket_prices, c, render, tid, form(), htmx())

    @app.post("/tickets/<tid:int>/delete")
    def ticket_delete(tid):
        with conn() as c:
            return handle(act_ticket_delete, c, render, tid, htmx())

    @app.post("/tickets/<tid:int>/parts")
    def ticket_part_add(tid):
        with conn() as c:
            return handle(act_ticket_part_add, c, render, tid, form(), htmx())

    @app.post("/tickets/<tid:int>/parts/<pid:int>/delete")
    def ticket_part_remove(tid, pid):
        with conn() as c:
            return handle(act_ticket_part_remove, c, render, tid, pid, form(), htmx())

    # --- inventory routes (handlers in web/inventory.py) --------------------

    @app.get("/parts/")
    def parts():
        q = query()
        category = inv._ref(q.get("category"))
        location = inv._ref(q.get("location"))
        stock = q.get("stock", "")
        if stock not in ("", "in", "out"):
            bottle.abort(400, "Invalid stock filter.")
        with conn() as c:
            return handle(inv.page_parts, c, render, q.get("q", "").strip(), category, location, stock, inv.notice_for(q))

    @app.get("/parts/new")
    def part_new():
        q = query()
        category = inv._ref(q.get("category"))
        location = inv._ref(q.get("location"))
        with conn() as c:
            return handle(inv.page_part_new, c, render, "" if category == "none" else category,
                          "" if location == "none" else location)

    @app.post("/parts/new")
    def part_create():
        with conn() as c:
            return handle(inv.act_part_create, c, render, form(), htmx())

    @app.get("/parts/<pid:int>")
    def part(pid):
        with conn() as c:
            return handle(inv.page_part, c, render, pid, inv.notice_for(query()))

    @app.post("/parts/<pid:int>")
    def part_save(pid):
        with conn() as c:
            return handle(inv.act_part_save, c, render, pid, form(), htmx())

    @app.post("/parts/<pid:int>/adjust")
    def part_adjust(pid):
        with conn() as c:
            return handle(inv.act_part_adjust, c, render, pid, form(), htmx())

    @app.post("/parts/<pid:int>/delete")
    def part_delete(pid):
        with conn() as c:
            return handle(inv.act_part_delete, c, render, pid, htmx())

    @app.get("/categories/")
    def categories():
        with conn() as c:
            return handle(inv.page_named_list, "categories", c, render, inv.notice_for(query()))

    @app.get("/categories/new")
    def category_new():
        with conn() as c:
            return handle(inv.page_named_new, "categories", c, render)

    @app.post("/categories/new")
    def category_create():
        with conn() as c:
            return handle(inv.act_named_create, "categories", c, render, form(), htmx())

    @app.get("/categories/<cid:int>")
    def category(cid):
        with conn() as c:
            return handle(inv.page_named, "categories", c, render, cid, inv.notice_for(query()))

    @app.post("/categories/<cid:int>")
    def category_save(cid):
        with conn() as c:
            return handle(inv.act_named_save, "categories", c, render, cid, form(), htmx())

    @app.post("/categories/<cid:int>/delete")
    def category_delete(cid):
        with conn() as c:
            return handle(inv.act_named_delete, "categories", c, render, cid, htmx())

    @app.get("/locations/")
    def locations():
        with conn() as c:
            return handle(inv.page_named_list, "locations", c, render, inv.notice_for(query()))

    @app.get("/locations/new")
    def location_new():
        with conn() as c:
            return handle(inv.page_named_new, "locations", c, render)

    @app.post("/locations/new")
    def location_create():
        with conn() as c:
            return handle(inv.act_named_create, "locations", c, render, form(), htmx())

    @app.get("/locations/<lid:int>")
    def location(lid):
        with conn() as c:
            return handle(inv.page_named, "locations", c, render, lid, inv.notice_for(query()))

    @app.post("/locations/<lid:int>")
    def location_save(lid):
        with conn() as c:
            return handle(inv.act_named_save, "locations", c, render, lid, form(), htmx())

    @app.post("/locations/<lid:int>/delete")
    def location_delete(lid):
        with conn() as c:
            return handle(inv.act_named_delete, "locations", c, render, lid, htmx())

    @app.get("/static/<path:path>")
    def static(path):
        return bottle.static_file(path, root=str(STATIC))

    return app


def run(data_dir, port=None):
    import config

    if port is None:
        port = config.DEFAULT_PORT
    app = create_app(data_dir, getattr(config, "SHOP_NAME", "LabLord"))
    app.run(host="127.0.0.1", port=port, quiet=True)
    return 0
