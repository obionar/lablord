from contextlib import closing, contextmanager, nullcontext
from functools import partial
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlparse
from socketserver import ThreadingMixIn
from secrets import token_bytes
from uuid import uuid4
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

import bottle
from jinja2 import Environment, FileSystemLoader, select_autoescape

from .. import core, db, history, inventory, money, photos
from . import inventory as inv, management
from .devices import catalogue_page, model_page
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
            try:
                parsed = urlparse(origin)
            except ValueError:
                return "invalid origin"
            if parsed.hostname not in LOOPBACK or parsed.netloc.lower() != host:
                return "cross-origin request blocked"
    return None


def make_env(shop_name="LabLord"):
    env = Environment(loader=FileSystemLoader(str(TEMPLATES)), autoescape=select_autoescape(["html"]))
    env.filters["cents"] = money.format_cents
    env.globals.update(shop_name=shop_name, app_name=shop_name, photos=photos)
    return env


def page_dashboard(con, render):
    with db.transaction(con, immediate=False):
        stats = core.stats(con)
        queues = [
            ("Open repairs", stats["pending_repairs"], "/tickets/?status=open",
             core.list_tickets(con, status="open", limit=5)),
            ("Awaiting pickup", stats["awaiting_pickup"], "/tickets/?status=closed&picked=no",
             core.list_tickets(con, status="closed", picked_up=0, limit=5)),
            ("Picked up unpaid", stats["pending_payments"], "/tickets/?picked=yes&paid=no",
             core.list_tickets(con, picked_up=1, paid=0, limit=5)),
        ]
    return Result(200, render("dashboard.html", stats=stats, queues=queues))


def create_app(data_dir, shop_name="LabLord", *, demo=False):
    app = bottle.Bottle()
    env = make_env(shop_name)
    # Expire old forms even if a restored backup has the same store generation.
    delete_session = uuid4().hex
    env.globals["delete_session"] = delete_session

    def render(name, **kw):
        kw.setdefault("active", bottle.request.path.split("/", 2)[1] or "dashboard")
        request_env = bottle.request.environ
        return env.get_template(name).render(csrf=request_env.get("lablord.csrf", ""),
                                             store=request_env.get("lablord.store", ""), **kw)

    @contextmanager
    def conn():
        with closing(db.connect(data_dir, create=False, source="web")) as c:
            # Old databases without a generation cannot prove continuity across restarts.
            generation = db.store_generation(c)
            # Legacy SQL dumps copied the generation. A different file is not a restart.
            stat = (Path(data_dir) / db.FILENAME).stat()
            binding = f"{generation or delete_session}:{stat.st_dev}:{stat.st_ino}"
            identity = sha256(binding.encode()).hexdigest()
            bottle.request.environ["lablord.store"] = identity
            bottle.response.set_header("X-Store", identity)
            if bottle.request.method == "POST":
                values = bottle.request.forms.getall("_store")
                if values != [identity]:
                    raise changed_store()
                c.form_generation = generation
            try:
                yield c
            except db.StoreChanged:
                raise changed_store()

    def changed_store():
        return bottle.HTTPError(409, "Store changed or form is outdated. Nothing saved. "
                                "Copy your draft and reopen the correct record.", **{"X-Store-Changed": "1"})

    def apply(result):
        bottle.response.status = result.status
        for k, v in result.headers.items():
            bottle.response.set_header(k, v)
        return result.body

    from .auth import Operator
    operator = Operator(data_dir, app, render, demo=demo)

    @app.hook("before_request")
    def guard():
        err = check_request(bottle.request.method, bottle.request.headers.get("Host"),
                            bottle.request.headers.get("Origin"), bottle.request.headers.get("Sec-Fetch-Site"))
        if err:
            bottle.abort(403, err)
        operator.guard()
        if bottle.request.path == "/session":
            with conn():  # Include current identity; resuming must never refresh an old store binding.
                pass

    @app.hook("after_request")
    def security_headers():
        bottle.response.set_header("Cache-Control", "no-store")
        bottle.response.set_header("X-Content-Type-Options", "nosniff")
        # no-referrer makes browsers send Origin: null on ordinary form posts.
        bottle.response.set_header("Referrer-Policy", "same-origin")
        bottle.response.set_header("X-Frame-Options", "DENY")
        bottle.response.set_header("Content-Security-Policy", "frame-ancestors 'none'")

    @app.error(500)
    def internal_error(error):
        # Bottle replaces the response after after_request on uncaught errors.
        security_headers()
        return "Internal server error."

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

    def query():
        return _decode(bottle.request.query)

    def live_search(area):
        headers = bottle.request.headers
        return headers.get("HX-Request") == "true" and headers.get("HX-Target") == f"{area}-results"

    def stale_delete(htmx):
        message = "Confirmation is out of date. Reload and review the current record before deleting."
        if htmx:
            return Result(200, render("_notice_oob.html", notice=_notice("error", message)), {"HX-Reswap": "none"})
        return Result(409, render("404.html", heading="Delete not confirmed", message=message))

    def route(path, handler, *, post=False, delete=False):
        @app.route(path, method="POST" if post or delete else "GET")
        def dispatch(**params):
            if post or delete:
                form = dict(_decode(bottle.request.forms))
                form.pop("_csrf", None)
                form.pop("_store", None)
                params.update(form=form, htmx=bottle.request.headers.get("HX-Request") == "true")
            try:
                with conn() as c:
                    # Check the same open database that will perform the delete.
                    if delete and form.get("delete_generation") != f"{delete_session}:{db.store_generation(c) or ''}":
                        return apply(stale_delete(params["htmx"]))
                    return apply(handler(c, render, **params))
            except (NotFound, inventory.NotFound, OverflowError) as e:
                bottle.response.status = 404
                return render("404.html", message="record" if isinstance(e, OverflowError) else str(e))
            except inventory.ValidationError as e:
                bottle.abort(400, str(e))

    def customer(c, render, cid):
        notice = _notice("success", "Saved.") if query().get("saved") else None
        return page_customer(c, render, cid, notice)

    def customer_delete(c, render, cid, form, htmx):
        return act_customer_delete(c, render, cid, form.get("cascade") == "1", htmx, form.get("cascade_snapshot", ""))

    def ticket(c, render, tid):
        q = query()
        notice = _notice("success", "Saved.") if q.get("saved") else None
        return page_ticket(c, render, tid, notice, q.get("back"))

    def part_new(c, render):
        q = query()
        category = inv._ref(q.get("category"))
        location = inv._ref(q.get("location"))
        return inv.page_part_new(c, render, "" if category == "none" else category, "" if location == "none" else location)

    def record_history(c, render, kind, rid):
        raw = query().get("before")
        before = _int_or_none(raw)
        if raw is not None and (before is None or before <= 0):
            bottle.abort(400, "Invalid history cursor")
        with db.transaction(c, immediate=False):
            try:
                if kind == "devices" and rid == 0:
                    data = history.page(c, kind, rid, before=before)
                else:
                    data = history.timeline(c, kind, rid, before=before)
            except ValueError as exc:
                raise NotFound("No such record") from exc
            original = core.get_ticket(c, rid)["import_history"] if kind == "tickets" and not before else None
        template = "_history.html" if live_search("history") else "history.html"
        return Result(body=render(template, active=kind, kind=kind, rid=rid, data=data, original=original,
                                  before=before, fields=history.fields, local_time=history.local_time))

    route("/history/<kind>/<rid:int>", record_history)
    route("/", page_dashboard)
    route("/customers/", lambda c, r: customers_from_query(c, r, query(), live_search("customers")))
    route("/customers/new", page_customer_new)
    route("/customers/<cid:int>", customer)
    route("/customers/new", act_customer_create, post=True)
    route("/customers/<cid:int>", act_customer_save, post=True)
    route("/customers/<cid:int>/delete", customer_delete, delete=True)

    route("/tickets/", lambda c, r: tickets_from_query(c, r, query(), live_search("tickets")))
    route("/devices/", lambda c, r: catalogue_page(c, r, query(), live_search("devices")))
    route("/devices/<mid:int>", model_page)
    route("/devices/manage", lambda c, r: management.page(c, r, query()))
    review_key = token_bytes(32)

    def manage(c, render, form, htmx, *, confirm):
        return management.submit(c, render, form, htmx, confirm=confirm,
                                 secret=review_key, store=bottle.request.environ["lablord.store"])

    route("/devices/manage/preview", partial(manage, confirm=False), post=True)
    route("/devices/manage/apply", partial(manage, confirm=True), post=True)
    route("/tickets/new", lambda c, r: page_ticket_new(c, r, _int_or_none(query().get("customer")),
                                                      _int_or_none(query().get("device"))))
    route("/tickets/<tid:int>", ticket)
    route("/tickets/<tid:int>/version", lambda c, r, tid: ticket_version(c, tid))
    route("/tickets/new", act_ticket_create, post=True)
    route("/tickets/<tid:int>", save_ticket, post=True)
    route("/tickets/<tid:int>/delete", act_ticket_delete, delete=True)

    route("/parts/", lambda c, r: inv.parts_from_query(c, r, query(), live_search("parts")))
    route("/parts/new", part_new)
    route("/parts/<pid:int>", lambda c, r, pid: inv.page_part(c, r, pid, inv.notice_for(query())))
    route("/parts/new", inv.act_part_create, post=True)
    route("/parts/<pid:int>", inv.act_part_save, post=True)
    route("/parts/<pid:int>/adjust", inv.act_part_adjust, post=True)
    route("/parts/<pid:int>/delete", inv.act_part_delete, delete=True)

    named = "/<kind:re:" + "|".join(inv.NAMED) + ">/"
    route(named, lambda c, r, kind: inv.page_named_list(c, r, kind, inv.notice_for(query())))
    route(named + "new", inv.page_named_new)
    route(named + "<rid:int>", lambda c, r, kind, rid: inv.page_named(c, r, kind, rid, inv.notice_for(query())))
    route(named + "new", inv.act_named_create, post=True)
    route(named + "<rid:int>", inv.act_named_save, post=True)
    route(named + "<rid:int>/delete", inv.act_named_delete, delete=True)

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
