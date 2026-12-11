from contextlib import contextmanager, nullcontext
from pathlib import Path
from urllib.parse import urlparse
from socketserver import ThreadingMixIn
from uuid import uuid4
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

import bottle
from jinja2 import Environment, FileSystemLoader, select_autoescape

from .. import core, db, inventory, money, photos
from . import inventory as inv
from .common import NotFound, Result, _capped, _int_or_none, _notice
from .customers import (act_customer_create, act_customer_delete, act_customer_save,
                        customers_from_query, page_customer, page_customer_new, page_customers)
from .tickets import (act_repair_action, act_ticket_create, act_ticket_delete, act_ticket_part_add,
                      act_ticket_part_remove, act_ticket_prices, act_ticket_save, page_ticket,
                      page_ticket_new, page_tickets, save_ticket, ticket_version, tickets_from_query)

TEMPLATES = Path(__file__).parent / "templates"
STATIC = Path(__file__).parent / "static"
LOOPBACK = {"127.0.0.1", "localhost", "::1"}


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
    env.globals.update(shop_name=shop_name, app_name=shop_name, photos=photos)
    return env


def page_dashboard(con, render):
    return Result(200, render("dashboard.html", stats=core.stats(con),
                              open_repairs=core.list_tickets(con, status="open", limit=5),
                              awaiting_pickup=core.list_tickets(con, status="closed", picked_up=0, limit=5),
                              picked_up_unpaid=core.list_tickets(con, picked_up=1, paid=0, limit=5)))


def create_app(data_dir, shop_name="LabLord", *, demo=False):
    app = bottle.Bottle()
    env = make_env(shop_name)
    # Expire old forms even if a restored backup has the same store generation.
    delete_session = uuid4().hex
    env.globals["delete_session"] = delete_session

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
        return env.get_template(name).render(csrf=bottle.request.environ.get("lablord.csrf", ""), **kw)

    @contextmanager
    def conn():
        c = db.connect(data_dir, create=False)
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

    def handle_delete(c, data, fn, *args):
        # The generation is immutable for this open connection; reset publishes a different file.
        if data.get("delete_generation") != f"{delete_session}:{db.store_generation(c) or ''}":
            message = "Confirmation is out of date. Reload and review the current record before deleting."
            if htmx():
                return apply(Result(200, render("_notice_oob.html", notice=_notice("error", message)),
                                    {"HX-Reswap": "none"}))
            return apply(Result(409, render("404.html", heading="Delete not confirmed", message=message)))
        return handle(fn, *args)

    from .auth import Operator
    operator = Operator(data_dir, app, render, demo=demo)

    @app.hook("before_request")
    def guard():
        err = check_request(bottle.request.method, bottle.request.headers.get("Host"),
                            bottle.request.headers.get("Origin"), bottle.request.headers.get("Sec-Fetch-Site"))
        if err:
            bottle.abort(403, err)
        operator.guard()

    @app.hook("after_request")
    def security_headers():
        bottle.response.set_header("Cache-Control", "no-store")
        bottle.response.set_header("X-Content-Type-Options", "nosniff")
        # no-referrer makes browsers send Origin: null on ordinary form posts.
        bottle.response.set_header("Referrer-Policy", "same-origin")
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
        return {k: v for k, v in _decode(bottle.request.forms).items() if k != "_csrf"}

    def query():
        return _decode(bottle.request.query)

    @app.get("/")
    def dashboard():
        with conn() as c:
            return handle(page_dashboard, c, render)

    @app.get("/customers/")
    def customers():
        with conn() as c:
            return handle(customers_from_query, c, render, query())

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
        data = form()
        with conn() as c:
            return handle_delete(c, data, act_customer_delete, c, render, cid, data.get("cascade") == "1", htmx(),
                                 data.get("cascade_snapshot", ""))

    @app.get("/tickets/")
    def tickets():
        with conn() as c:
            return handle(tickets_from_query, c, render, query())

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

    @app.get("/tickets/<tid:int>/version")
    def ticket_version_route(tid):
        with conn() as c:
            return handle(ticket_version, c, tid)

    @app.post("/tickets/new")
    def ticket_create():
        with conn() as c:
            return handle(act_ticket_create, c, render, form(), htmx())

    @app.post("/tickets/<tid:int>")
    def ticket_save(tid):
        with conn() as c:
            return handle(save_ticket, c, render, tid, form(), htmx())

    @app.post("/tickets/<tid:int>/delete")
    def ticket_delete(tid):
        data = form()
        with conn() as c:
            return handle_delete(c, data, act_ticket_delete, c, render, tid, data, htmx())

    # --- inventory routes (handlers in web/inventory.py) --------------------

    @app.get("/parts/")
    def parts():
        with conn() as c:
            return handle(inv.parts_from_query, c, render, query())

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
            return handle_delete(c, form(), inv.act_part_delete, c, render, pid, htmx())

    named = "/<kind:re:" + "|".join(inv.NAMED) + ">/"

    @app.get(named)
    def named_list(kind):
        with conn() as c:
            return handle(inv.page_named_list, kind, c, render, inv.notice_for(query()))

    @app.get(named + "new")
    def named_new(kind):
        with conn() as c:
            return handle(inv.page_named_new, kind, c, render)

    @app.post(named + "new")
    def named_create(kind):
        with conn() as c:
            return handle(inv.act_named_create, kind, c, render, form(), htmx())

    @app.get(named + "<rid:int>")
    def named_detail(kind, rid):
        with conn() as c:
            return handle(inv.page_named, kind, c, render, rid, inv.notice_for(query()))

    @app.post(named + "<rid:int>")
    def named_save(kind, rid):
        with conn() as c:
            return handle(inv.act_named_save, kind, c, render, rid, form(), htmx())

    @app.post(named + "<rid:int>/delete")
    def named_delete(kind, rid):
        data = form()
        with conn() as c:
            return handle_delete(c, data, inv.act_named_delete, kind, c, render, rid, data, htmx())

    @app.get("/static/<path:path>")
    def static(path):
        return bottle.static_file(path, root=str(STATIC))

    from .photos import install
    install(app, conn, render)
    return app


def run(data_dir, port=None, *, ready=None, unix_socket=None, demo=False):
    import config

    if port is None:
        port = config.DEFAULT_PORT

    class QuietHandler(WSGIRequestHandler):
        def log_request(self, *args, **kwargs):
            pass

    app = create_app(data_dir, getattr(config, "SHOP_NAME", "LabLord"), demo=demo)
    # One thread per request, so an idle browser preconnect cannot block the rest.
    # Safe because every request opens its own DB connection.
    class ThreadingServer(ThreadingMixIn, WSGIServer):
        daemon_threads = True

    with make_server("127.0.0.1", port, app, server_class=ThreadingServer, handler_class=QuietHandler) as server:
        private_listener = nullcontext()
        if unix_socket is not None:
            from .unix import listener
            private_listener = listener(unix_socket, server, ThreadingServer, QuietHandler)
        with private_listener:
            if ready is not None:
                ready(f"http://127.0.0.1:{server.server_port}")
            server.serve_forever()
    return 0
