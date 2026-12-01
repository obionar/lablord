from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlparse

import bottle
from jinja2 import Environment, FileSystemLoader, select_autoescape

from .. import core, db, money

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
    host = host or ""
    hostname = urlparse(f"//{host}").hostname
    if hostname not in LOOPBACK:
        return "forbidden host"
    if method == "POST":
        if sec_fetch_site == "cross-site":
            return "cross-site request blocked"
        if origin:
            parsed = urlparse(origin)
            if parsed.hostname not in LOOPBACK or parsed.netloc.lower() != host.lower():
                return "cross-origin request blocked"
    return None


def make_env(shop_name="LabLord"):
    env = Environment(loader=FileSystemLoader(str(TEMPLATES)), autoescape=select_autoescape(["html"]))
    env.filters["cents"] = money.format_cents
    env.globals.update(shop_name=shop_name)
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
    return Result(200, render("dashboard.html", stats=core.stats(con)))


def page_customers(con, render, q="", notice=None):
    rows, truncated = _capped(core.list_customers(con, q or None, limit=501))
    return Result(200, render("customers_list.html", customers=rows, q=q, notice=notice, truncated=truncated))


def frag_customers(con, render, q=""):
    rows, truncated = _capped(core.list_customers(con, q or None, limit=501))
    return Result(200, render("_customers_table.html", customers=rows, q=q, truncated=truncated))


def page_customer_new(con, render):
    return Result(200, render("customer_form.html", customer=None, data={}, errors={}, notice=None, tickets=[]))


def page_customer(con, render, cid, notice=None):
    cust = _customer(con, cid)
    tickets, truncated = _capped(core.list_tickets(con, customer_id=cid, limit=501))
    data = {k: cust[k] for k in core.CUSTOMER_FIELDS}
    return Result(200, render("customer_form.html", customer=cust, data=data, errors={}, notice=notice,
                              tickets=tickets, truncated=truncated))


def page_tickets(con, render, q="", status="", picked="", paid="", customer=None, notice=None):
    pu = {"yes": 1, "no": 0}.get(picked)
    pd = {"yes": 1, "no": 0}.get(paid)
    rows, truncated = _capped(core.list_tickets(con, q or None, status or None, pu, pd, customer, limit=501))
    return Result(200, render("tickets_list.html", tickets=rows, q=q, status=status,
                              picked=picked, paid=paid, customer=customer, notice=notice, truncated=truncated))


def frag_tickets(con, render, q="", status="", picked="", paid="", customer=None):
    pu = {"yes": 1, "no": 0}.get(picked)
    pd = {"yes": 1, "no": 0}.get(paid)
    rows, truncated = _capped(core.list_tickets(con, q or None, status or None, pu, pd, customer, limit=501))
    return Result(200, render("_tickets_table.html", tickets=rows, truncated=truncated))


def page_ticket_new(con, render, customer_id=None):
    customers = [dict(r) for r in core.list_customers(con)]
    data = {k: "" for k in core.TICKET_FIELDS}
    return Result(200, render("ticket_form.html", ticket=None, data=data, errors={}, notice=None,
                              customers=customers, customer_id=customer_id, locked=False, total=0, parts="0.00", repair="0.00"))


def page_ticket(con, render, tid, notice=None):
    t = _ticket(con, tid)
    return Result(200, render("ticket_form.html", **_ticket_kw(con, t, None, {}, notice)))


def _ticket_kw(con, t, form, errors, notice):
    data = {k: t[k] for k in core.TICKET_FIELDS}
    if form:
        for k in core.TICKET_FIELDS:
            if k in form:
                data[k] = form[k]
    customer = core.get_customer(con, t["customer_id"]) if t["customer_id"] else None
    return dict(ticket=t, data=data, errors=errors or {}, notice=notice, customer=customer,
                locked=core.prices_locked(t), total=t["parts_cents"] + t["repair_cents"],
                parts=money.format_cents(t["parts_cents"]), repair=money.format_cents(t["repair_cents"]))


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
    return Result(200 if htmx else 303, "", {"HX-Redirect" if htmx else "Location": f"/customers/{cid}"})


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

def _ticket_result(con, render, tid, form, errors, notice, htmx, parts=None, repair=None):
    t = _ticket(con, tid)
    kw = _ticket_kw(con, t, form, errors, notice)
    if parts is not None:
        kw["parts"] = parts
    if repair is not None:
        kw["repair"] = repair
    if htmx:
        return Result(200, render("_ticket_form.html", **kw) + render("_notice_oob.html", notice=notice))
    if errors:
        return Result(200, render("ticket_form.html", **kw))
    return Result(303, "", {"Location": f"/tickets/{tid}?saved=1"})


def act_ticket_create(con, render, form, htmx):
    customers = [dict(r) for r in core.list_customers(con)]
    cid = _int_or_none(form.get("customer"))
    fields = {k: form.get(k) for k in core.TICKET_FIELDS}
    try:
        tid = core.create_ticket(con, cid or 0, **fields)
    except core.RuleError:
        kw = dict(ticket=None, data=form, errors={"customer": "Choose a customer."},
                  notice=_notice("error", "Choose a customer."), customers=customers,
                  customer_id=cid, locked=False, total=0, parts="0.00", repair="0.00")
        if htmx:
            return Result(200, render("_ticket_form.html", **kw) + render("_notice_oob.html", notice=kw["notice"]))
        return Result(200, render("ticket_form.html", **kw))
    return Result(200 if htmx else 303, "", {"HX-Redirect" if htmx else "Location": f"/tickets/{tid}"})


def act_ticket_save(con, render, tid, form, htmx):
    _ticket(con, tid)
    section = form.get("section")
    if section == "text":
        allowed = [k for k in core.TICKET_FIELDS if k != "repair_report"]
    elif section == "report":
        allowed = ["repair_report"]
    else:
        allowed = core.TICKET_FIELDS
    fields = {k: form.get(k) for k in allowed if k in form}
    core.edit_ticket(con, tid, **fields)
    return _ticket_result(con, render, tid, None, None, _notice("success", "Ticket saved."), htmx)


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
        for field in ("picked_up", "paid", "repaired"):
            val = 1 if form.get(field) in ("1", "yes", "on") else 0
            if val != t[field]:
                core.set_toggle(con, tid, field, val)
                t = _ticket(con, tid)
                if not t["closed"]:
                    break
    return _ticket_result(con, render, tid, form, None, _notice("success", "State updated."), htmx)


def act_ticket_prices(con, render, tid, form, htmx):
    t = _ticket(con, tid)
    parts_raw, repair_raw = form.get("parts"), form.get("repair")
    try:
        parts = money.parse_cents(parts_raw) if parts_raw not in (None, "") else t["parts_cents"]
        repair = money.parse_cents(repair_raw) if repair_raw not in (None, "") else t["repair_cents"]
    except ValueError as e:
        return _ticket_result(con, render, tid, form, {"prices": str(e)}, _notice("error", str(e)), htmx,
                              parts=parts_raw, repair=repair_raw)
    try:
        core.update_prices(con, tid, parts, repair)
    except core.RuleError as e:
        return _ticket_result(con, render, tid, form, {}, _notice("error", str(e)), htmx)
    return _ticket_result(con, render, tid, form, None, _notice("success", "Prices updated."), htmx)


def act_ticket_delete(con, render, tid, htmx):
    _ticket(con, tid)
    core.delete_ticket(con, tid)
    return Result(200 if htmx else 303, "", {"HX-Redirect" if htmx else "Location": "/tickets/"})


# --- app -------------------------------------------------------------------

def create_app(data_dir, shop_name="LabLord"):
    app = bottle.Bottle()
    env = make_env(shop_name)

    def render(name, **kw):
        if "active" not in kw:
            try:
                p = bottle.request.path
                kw["active"] = "dashboard" if p == "/" else "customers" if p.startswith("/customers") else "tickets" if p.startswith("/tickets") else ""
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
        bottle.response.set_header("X-Frame-Options", "DENY")
        bottle.response.set_header("Content-Security-Policy", "frame-ancestors 'none'")
        for k, v in result.headers.items():
            bottle.response.set_header(k, v)
        return result.body

    def handle(fn, *a, **k):
        try:
            return apply(fn(*a, **k))
        except NotFound as e:
            bottle.response.status = 404
            return render("404.html", message=str(e))
        except OverflowError:
            bottle.response.status = 404
            return render("404.html", message="record")

    @app.hook("before_request")
    def guard():
        err = check_request(bottle.request.method, bottle.request.headers.get("Host"),
                            bottle.request.headers.get("Origin"), bottle.request.headers.get("Sec-Fetch-Site"))
        if err:
            bottle.abort(403, err)

    def form():
        return {k: bottle.request.forms.get(k) for k in bottle.request.forms}

    def query():
        return bottle.request.query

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

    @app.get("/customers/search")
    def customers_search():
        with conn() as c:
            return handle(frag_customers, c, render, query().get("q", ""))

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

    @app.get("/tickets/search")
    def tickets_search():
        q = query()
        with conn() as c:
            return handle(frag_tickets, c, render, q.get("q", ""), q.get("status", ""),
                          q.get("picked", ""), q.get("paid", ""),
                          _int_or_none(q.get("customer")))

    @app.get("/tickets/new")
    def ticket_new():
        cid = _int_or_none(query().get("customer"))
        with conn() as c:
            return handle(page_ticket_new, c, render, cid)

    @app.get("/tickets/<tid:int>")
    def ticket(tid):
        notice = _notice("success", "Saved.") if query().get("saved") else None
        with conn() as c:
            return handle(page_ticket, c, render, tid, notice)

    @app.post("/tickets/new")
    def ticket_create():
        with conn() as c:
            return handle(act_ticket_create, c, render, form(), htmx())

    @app.post("/tickets/<tid:int>")
    def ticket_save(tid):
        with conn() as c:
            return handle(act_ticket_save, c, render, tid, form(), htmx())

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

    @app.get("/static/<path:path>")
    def static(path):
        return bottle.static_file(path, root=str(STATIC))

    return app


def run(data_dir, port=8000):
    import config
    app = create_app(data_dir, getattr(config, "SHOP_NAME", "LabLord"))
    app.run(host="127.0.0.1", port=port, quiet=True)
    return 0
