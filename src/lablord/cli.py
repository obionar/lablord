import argparse
import json
import sqlite3
import sys
import threading
import webbrowser
from pathlib import Path

from . import core, db, export, inventory, money, seed, service


def _rows(rows):
    return [dict(r) for r in rows]


def _ticket_rows(rows):
    out = []
    for r in rows:
        d = dict(r)
        d["status"] = "closed" if d["closed"] else "open"
        out.append(d)
    return out


def _emit(args, data, human):
    print(json.dumps(data) if getattr(args, "json", False) else human())


def _customer_line(c):
    return f"{c['id']:>4}  {c['name']:<20} {c['phone'] or '':<12} {c['mail'] or ''}"


def _ticket_line(t):
    total = t["parts_cents"] + t["repair_cents"]
    flags = ("P" if t["picked_up"] else "-") + ("$" if t["paid"] else "-") + {1: "R", 0: "r"}[t["repaired"]]
    name = t.get("customer_name") or "(anonymized)"
    return f"{t['id']:>4}  {t['status']:<6} {flags}  {name:<18} {t['device_type'] or '':<10} {money.format_cents(total):>9}"


def _cell(value, width):
    text = "" if value is None else str(value)
    if isinstance(value, str) and len(text) > width:
        text = text[: width - 1] + "…"
    return text.ljust(width)


def _table(headers, widths, rows):
    lines = ["  ".join(_cell(h, w) for h, w in zip(headers, widths)).rstrip()]
    lines.append("  ".join("-" * w for w in widths))
    for row in rows:
        lines.append("  ".join(_cell(v, w) for v, w in zip(row, widths)).rstrip())
    return "\n".join(lines)


def _parts_table(rows):
    return _table(
        ["ID", "Name", "Value", "Package", "Qty", "Category", "Location"],
        [4, 32, 18, 16, 6, 20, 18],
        [(r["id"], r["name"], r["value"], r["package"], r["quantity"],
          r["category_name"], r["location_name"]) for r in rows],
    )


def _named_table(rows):
    return _table(
        ["ID", "Name", "Parts"],
        [4, 32, 6],
        [(r["id"], r["name"], r["part_count"]) for r in rows],
    )


def _confirm(label, args, action="Delete"):
    if getattr(args, "yes", False):
        return True
    if not sys.stdin.isatty():
        raise inventory.ValidationError(f"{label}: pass --yes to confirm in non-interactive mode.")
    answer = input(f"{action} {label}? [y/N] ")
    if answer.strip().lower() in ("y", "yes"):
        return True
    print("cancelled")
    return False


def _port(value):
    try:
        port = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("port must be an integer") from exc
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return port


def _build_parser():
    from config import DEFAULT_PORT

    parser = argparse.ArgumentParser(prog="lablord", description="LabLord — repair-shop manager with parts inventory.")
    parser.add_argument("--data-dir", metavar="PATH", help="override the app's data/ or demo/ directory")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("auth", help="local browser credentials").add_argument("action", choices=("setup", "passwd"))
    cust = sub.add_parser("customers").add_subparsers(dest="action", required=True)
    p = cust.add_parser("list"); p.add_argument("--search"); p.add_argument("--json", action="store_true")
    p = cust.add_parser("add"); p.add_argument("--name", required=True)
    p.add_argument("--json", action="store_true")
    for f in ("phone", "mail", "location", "notes"):
        p.add_argument(f"--{f}")
    p = cust.add_parser("show"); p.add_argument("id", type=int); p.add_argument("--json", action="store_true")
    p = cust.add_parser("edit"); p.add_argument("id", type=int)
    for f in ("name", "phone", "mail", "location", "notes"):
        p.add_argument(f"--{f}")
    p = cust.add_parser("delete"); p.add_argument("id", type=int); p.add_argument("--cascade", action="store_true"); p.add_argument("--yes", action="store_true")
    p.add_argument("--expected-cascade", help="cascade_snapshot from customers show --json")

    tick = sub.add_parser("tickets").add_subparsers(dest="action", required=True)
    p = tick.add_parser("list"); p.add_argument("--search"); p.add_argument("--status", choices=["open", "closed"])
    pickup = p.add_mutually_exclusive_group()
    pickup.add_argument("--picked-up", action="store_true")
    pickup.add_argument("--awaiting-pickup", action="store_true", help="closed, not yet picked up")
    p.add_argument("--unpaid", action="store_true")
    p.add_argument("--customer", type=int); p.add_argument("--json", action="store_true")
    p = tick.add_parser("new"); p.add_argument("--customer", type=int, required=True)
    p.add_argument("--json", action="store_true")
    for f in ("device-type", "brand", "model", "serial", "issue"):
        p.add_argument(f"--{f}")
    p = tick.add_parser("show"); p.add_argument("id", type=int); p.add_argument("--json", action="store_true")
    p = tick.add_parser("edit"); p.add_argument("id", type=int)
    for f in ("device-type", "brand", "model", "serial", "issue", "report"):
        p.add_argument(f"--{f}")
    p.add_argument("--parts"); p.add_argument("--repair")
    p = tick.add_parser("set"); p.add_argument("id", type=int)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--status", choices=["open", "closed"]); g.add_argument("--picked-up", choices=["yes", "no"])
    g.add_argument("--paid", choices=["yes", "no"]); g.add_argument("--repaired", choices=["yes", "no"])
    p = tick.add_parser("delete"); p.add_argument("id", type=int); p.add_argument("--yes", action="store_true")
    p.add_argument("--expected-photos", help="photo_snapshot from tickets show --json")
    tp = tick.add_parser("parts").add_subparsers(dest="parts_action", required=True)
    p = tp.add_parser("list"); p.add_argument("id", type=int); p.add_argument("--json", action="store_true")
    p = tp.add_parser("add"); p.add_argument("id", type=int); p.add_argument("--part", type=int, required=True); p.add_argument("--qty", type=int, default=1)
    p = tp.add_parser("remove"); p.add_argument("id", type=int); p.add_argument("--part", type=int, required=True)
    p = tp.add_parser("set-qty", help="replace the quantity on an existing line atomically")
    p.add_argument("id", type=int)
    p.add_argument("--part", type=int, required=True)
    p.add_argument("--qty", type=int, required=True)
    p.add_argument("--expected-qty", type=int, help="fail if the current line quantity differs")

    parts = sub.add_parser("parts").add_subparsers(dest="action", required=True)
    p = parts.add_parser("list")
    p.add_argument("--search")
    p.add_argument("--category", help="category ID, name, id:ID, name:NAME, or 'none'")
    p.add_argument("--location", help="location ID, name, id:ID, name:NAME, or 'none'")
    p.add_argument("--stock", choices=["in", "out"])
    p.add_argument("--limit", type=int, default=200, help="0 means no limit")
    p.add_argument("--json", action="store_true")
    p = parts.add_parser("add")
    p.add_argument("--name", required=True)
    p.add_argument("--category", help="category ID, name, id:ID, name:NAME, or 'none'")
    p.add_argument("--location", help="location ID, name, id:ID, name:NAME, or 'none'")
    p.add_argument("--qty", type=int, default=0)
    for f in ("value", "package", "notes", "datasheet"):
        p.add_argument(f"--{f}")
    p = parts.add_parser("show")
    p.add_argument("id", type=int)
    p.add_argument("--json", action="store_true")
    p = parts.add_parser("edit")
    p.add_argument("id", type=int)
    for f in ("name", "category", "location", "value", "package", "notes", "datasheet"):
        p.add_argument(f"--{f}")
    p = parts.add_parser("adjust")
    p.add_argument("id", type=int)
    p.add_argument("delta", type=int)
    p = parts.add_parser("delete")
    p.add_argument("id", type=int)
    p.add_argument("--yes", action="store_true")

    for name, label in (("categories", "Category"), ("locations", "Location")):
        group = sub.add_parser(name).add_subparsers(dest="action", required=True)
        p = group.add_parser("list")
        p.add_argument("--json", action="store_true")
        p = group.add_parser("add")
        p.add_argument("--name", required=True)
        p.add_argument("--notes")
        p = group.add_parser("show")
        p.add_argument("id", type=int)
        p.add_argument("--json", action="store_true")
        p = group.add_parser("edit")
        p.add_argument("id", type=int)
        p.add_argument("--name")
        p.add_argument("--notes")
        p = group.add_parser("delete")
        p.add_argument("id", type=int)
        p.add_argument("--yes", action="store_true")

    p = sub.add_parser("stats"); p.add_argument("--json", action="store_true")
    p = sub.add_parser("export", help="SQL or JSON, metadata only, not photo originals"); p.add_argument("--out")
    p = sub.add_parser("backup", help="snapshot database and all original photos")
    p.add_argument("destination", type=Path)
    p = sub.add_parser("restore", help="verify and restore backup to a fresh directory")
    p.add_argument("source", type=Path); p.add_argument("--to", type=Path, required=True)
    p = sub.add_parser("photos-cleanup", help="remove orphan photo files after checking backups")
    p.add_argument("--yes", action="store_true")
    p = sub.add_parser("seed", help="load a small fixture into an explicit scratch --data-dir")
    p.add_argument("--force", action="store_true"); p.add_argument("--yes", action="store_true")
    p = sub.add_parser("init", help="create a fresh shop or demo database")
    p.add_argument("--demo", action="store_true", help="use demo/ and load six months of synthetic records")
    p.add_argument("--force", action="store_true", help="replace an existing database; stop the app first")
    p.add_argument("--yes", action="store_true", help="confirm replacement without prompting")

    p = sub.add_parser("demo", help="open a temporary demo in the browser")
    p.add_argument("--port", type=_port, default=DEFAULT_PORT, help="loopback port (default: %(default)s)")
    p.add_argument("--no-browser", action="store_true", help="print the URL without opening a browser")
    p = sub.add_parser("serve", help="serve the initialized shop database")
    p.add_argument("--port", type=_port, default=DEFAULT_PORT, help="loopback port (default: %(default)s)")
    p.add_argument("--unix-socket", type=Path, help="also listen on this Unix socket in a private directory")

    svc = sub.add_parser("service", help="manage a systemd service")
    actions = svc.add_subparsers(dest="service_action", required=True)
    for action in ("install", "start", "stop", "status"):
        p = actions.add_parser(action)
        p.add_argument("--scope", choices=["user", "system"], default="user",
                       help="systemd manager (default: user)")
        if action == "install":
            p.add_argument("--port", type=_port, default=DEFAULT_PORT, help="loopback port (default: %(default)s)")
            p.add_argument("--user", help="non-root runtime account for a system installation")
        elif action == "status":
            p.add_argument("--json", action="store_true", help="show service state and configured target")
    return parser


def _show_part(con, table, rid, json_output):
    getter = inventory.get_component if table == "components" else inventory.get_category if table == "categories" else inventory.get_location
    row = dict(getter(con, rid))
    if json_output:
        print(json.dumps(row, ensure_ascii=False, indent=2))
    else:
        print("\n".join(f"{k}: {v if v is not None else ''}" for k, v in row.items()))


def _dispatch(con, args):
    cmd, action = args.cmd, getattr(args, "action", None)
    if cmd == "customers":
        if action == "list":
            rows = _rows(core.list_customers(con, args.search))
            _emit(args, rows, lambda: "\n".join(map(_customer_line, rows)) or "(no customers)")
        elif action == "add":
            cid = core.add_customer(con, args.name, phone=args.phone, mail=args.mail, location=args.location, notes=args.notes)
            _emit(args, {"id": cid}, lambda: f"customer {cid}")
        elif action == "show":
            c = dict(core.get_customer(con, args.id))
            tickets = _ticket_rows(core.list_tickets(con, customer_id=args.id))
            if args.json:
                _, snapshot, count = core.customer_delete_scope(con, args.id, tickets)
                print(json.dumps({"customer": c, "tickets": tickets, "cascade_snapshot": snapshot, "photo_count": count}))
            else:
                print("\n".join(f"{k}: {v}" for k, v in c.items()))
                print("\nrepairs:")
                print("\n".join(_ticket_line(t) for t in tickets) or "(none)")
        elif action == "edit":
            fields = {f: getattr(args, f) for f in core.CUSTOMER_FIELDS if getattr(args, f) is not None}
            core.edit_customer(con, args.id, **fields)
            print(f"customer {args.id} updated")
        elif action == "delete":
            customer = core.get_customer(con, args.id)
            label = f"customer {args.id} ({customer['name']})"
            count, snapshot, photos = core.customer_delete_scope(con, args.id)
            if args.cascade:
                label += f" and their {count} repair(s)"
            if photos:
                label += f"; {photos} photo(s) " + ("removed" if args.cascade else "retained, may identify customer")
                if args.yes and not args.expected_cascade:
                    raise ValueError(f"{label}: review photos and pass --expected-cascade from customers show --json")
            if args.expected_cascade is not None:
                snapshot = args.expected_cascade
            if not _confirm(label, args):
                return 0
            core.delete_customer(con, args.id, cascade=args.cascade, expected_cascade=snapshot)
            print(f"customer {args.id} deleted")
    elif cmd == "tickets":
        if action == "parts":
            pa = args.parts_action
            if pa == "list":
                rows = _rows(core.list_ticket_parts(con, args.id))
                _emit(args, rows, lambda: _table(
                    ["Part", "Name", "Value", "Package", "Qty"],
                    [6, 32, 18, 16, 6],
                    [(r["component_id"], r["name"], r["value"], r["package"], r["quantity"]) for r in rows],
                ) if rows else "(no parts used)")
            elif pa == "add":
                core.add_ticket_part(con, args.id, args.part, args.qty)
                print(f"ticket {args.id}: part {args.part} x{args.qty}")
            elif pa == "remove":
                core.remove_ticket_part(con, args.id, args.part)
                print(f"ticket {args.id}: part {args.part} removed")
            elif pa == "set-qty":
                core.set_ticket_part_qty(con, args.id, args.part, args.qty, expected_qty=args.expected_qty)
                print(f"ticket {args.id}: part {args.part} quantity set to {args.qty}")
        elif action == "list":
            if args.awaiting_pickup and args.status == "open":
                raise ValueError("--awaiting-pickup cannot be combined with --status open")
            status = "closed" if args.awaiting_pickup else args.status
            picked_up = 0 if args.awaiting_pickup else 1 if args.picked_up else None
            rows = _ticket_rows(core.list_tickets(con, search=args.search, status=status,
                         picked_up=picked_up, paid=0 if args.unpaid else None, customer_id=args.customer))
            _emit(args, rows, lambda: "\n".join(map(_ticket_line, rows)) or "(no tickets)")
        elif action == "new":
            tid = core.create_ticket(con, args.customer, device_type=args.device_type, brand=args.brand,
                                     model=args.model, serial=args.serial, reported_issue=args.issue)
            _emit(args, {"id": tid}, lambda: f"ticket {tid}")
        elif action == "show":
            t = dict(core.get_ticket(con, args.id))
            t["photo_count"], t["photo_snapshot"] = core.ticket_photo_scope(con, args.id)
            t["status"] = "closed" if t["closed"] else "open"
            t["total_cents"] = t["parts_cents"] + t["repair_cents"]
            if args.json:
                print(json.dumps(t))
            else:
                print("\n".join(f"{k}: {v}" for k, v in t.items()))
        elif action == "edit":
            mapping = {"device_type": "device_type", "brand": "brand", "model": "model",
                       "serial": "serial", "reported_issue": "issue", "repair_report": "report"}
            fields = {col: getattr(args, attr) for col, attr in mapping.items() if getattr(args, attr) is not None}
            change_prices = args.parts is not None or args.repair is not None
            if not fields and not change_prices:
                raise ValueError("No fields to change.")
            if change_prices:
                t = core.get_ticket(con, args.id)
                parts = money.parse_cents(args.parts) if args.parts is not None else t["parts_cents"]
                repair = money.parse_cents(args.repair) if args.repair is not None else t["repair_cents"]
                core.update_prices(con, args.id, parts, repair)
            if fields:
                core.edit_ticket(con, args.id, **fields)
            print(f"ticket {args.id} updated")
        elif action == "set":
            if args.status:
                core.set_status(con, args.id, args.status)
            else:
                field = "picked_up" if args.picked_up else "paid" if args.paid else "repaired"
                raw = args.picked_up or args.paid or args.repaired
                core.set_toggle(con, args.id, field, 1 if raw == "yes" else 0)
            print(f"ticket {args.id} updated")
        elif action == "delete":
            ticket = core.get_ticket(con, args.id)
            device = " ".join(filter(None, (ticket["brand"], ticket["model"]))) or "unnamed device"
            stock = "parts used stay consumed" if ticket["closed"] else "parts used return to stock"
            count, snapshot = core.ticket_photo_scope(con, args.id)
            if args.yes and count and not args.expected_photos:
                raise ValueError(f"Review {count} photo(s) first; pass --expected-photos from tickets show --json")
            if not _confirm(f"ticket {args.id} ({device}; {stock}; {count} photo(s) removed)", args):
                return 0
            core.delete_ticket(con, args.id, expected_closed=ticket["closed"],
                               expected_photos=args.expected_photos if args.expected_photos is not None else snapshot)
            print(f"ticket {args.id} deleted")
    elif cmd == "parts":
        if action == "list":
            limit = None if args.limit == 0 else args.limit
            rows = _rows(inventory.list_components(con, search=args.search, category=args.category,
                                                   location=args.location, stock=args.stock, limit=limit))
            _emit(args, rows, lambda: _parts_table(rows) if rows else "(no parts)")
        elif action == "add":
            cid = inventory.create_component(con, args.name, category=args.category, location=args.location,
                                             quantity=args.qty, value=args.value, package=args.package,
                                             notes=args.notes, datasheet_url=args.datasheet)
            print(f"part {cid}")
        elif action == "show":
            _show_part(con, "components", args.id, args.json)
        elif action == "edit":
            mapping = {"name": "name", "category": "category", "location": "location",
                       "value": "value", "package": "package", "notes": "notes",
                       "datasheet_url": "datasheet"}
            changes = {col: getattr(args, attr) for col, attr in mapping.items() if getattr(args, attr) is not None}
            if not changes:
                raise inventory.ValidationError("No fields to change.")
            inventory.update_component(con, args.id, **changes)
            print(f"part {args.id} updated")
        elif action == "adjust":
            new = inventory.adjust_quantity(con, args.id, args.delta)
            print(f"part {args.id}: {new - args.delta} -> {new}")
        elif action == "delete":
            part = inventory.get_component(con, args.id)
            if not _confirm(f"part {args.id} ({part['name']})", args):
                return 0
            inventory.delete_component(con, args.id)
            print(f"part {args.id} deleted")
    elif cmd in ("categories", "locations"):
        is_cat = cmd == "categories"
        label = "Category" if is_cat else "Location"
        list_fn = inventory.list_categories if is_cat else inventory.list_locations
        add_fn = inventory.create_category if is_cat else inventory.create_location
        edit_fn = inventory.update_category if is_cat else inventory.update_location
        del_fn = inventory.delete_category if is_cat else inventory.delete_location
        if action == "list":
            rows = _rows(list_fn(con))
            _emit(args, rows, lambda: _named_table(rows) if rows else f"(no {cmd})")
        elif action == "add":
            rid = add_fn(con, args.name, notes=args.notes)
            print(f"{label.lower()} {rid}")
        elif action == "show":
            _show_part(con, cmd, args.id, args.json)
        elif action == "edit":
            changes = {k: getattr(args, k) for k in ("name", "notes") if getattr(args, k) is not None}
            if not changes:
                raise inventory.ValidationError("No fields to change.")
            edit_fn(con, args.id, **changes)
            print(f"{label.lower()} {args.id} updated")
        elif action == "delete":
            scope = inventory.category_delete_scope if is_cat else inventory.location_delete_scope
            row, snapshot = scope(con, args.id)
            count = row["part_count"]
            if count:
                print(f"{count} part(s) will become {'uncategorized' if is_cat else 'unplaced'}.")
            if not _confirm(f"{label.lower()} {args.id} ({row['name']})", args):
                return 0
            del_fn(con, args.id, expected=snapshot)
            print(f"{label.lower()} {args.id} deleted")
    elif cmd == "stats":
        s = core.stats(con)
        if args.json:
            print(json.dumps(s))
        else:
            rate = f"{s['repair_rate']:.0%}" if s["repair_rate"] is not None else "n/a"
            print(f"pending repairs:  {s['pending_repairs']}")
            print(f"pending payments: {s['pending_payments']}")
            print(f"repair rate:      {rate} ({s['repaired_yes']} yes / {s['repaired_no']} no)")
            print(f"out of stock:     {s['out_of_stock']}")
    elif cmd == "backup":
        from . import backup
        backup.create(con, args.destination)
        print(f"Backup created: {args.destination}")
    elif cmd == "photos-cleanup":
        from . import photos
        if _confirm("unreferenced photo files", args):
            photos.reconcile(con)
            print("Photo cleanup complete.")
    elif cmd == "export":
        export.export(con, args.out)
    elif cmd == "seed":
        counts = seed.seed(con, force=args.force)
        print(f"seeded {counts['customers']} customers, {counts['tickets']} tickets, "
              f"{counts['categories']} categories, {counts['locations']} locations, {counts['components']} parts")
    return 0


def _init(args, data_dir):
    target = data_dir / db.FILENAME
    replacing = args.force and (target.exists() or target.is_symlink())
    if replacing and not _confirm(str(target), args, action="Replace"):
        return 0
    path = db.initialize(data_dir, seed.import_demo if args.demo else None, overwrite=replacing)
    print(f"initialized {'demo' if args.demo else 'real'} database at {path}")
    return 0


def _serve(args, data_dir, default_demo_data_dir):
    from tempfile import NamedTemporaryFile

    is_demo = args.cmd == "demo"
    target = data_dir / db.FILENAME
    if not is_demo and not target.is_file():
        raise FileNotFoundError(f"no initialized database at {target}; run lablord init first")
    try:
        from .web.app import run
    except ModuleNotFoundError as exc:
        if exc.name not in {"bottle", "jinja2", "markupsafe"}:
            raise
        raise RuntimeError(f"{args.cmd} needs Debian web packages: install python3-bottle and python3-jinja2 "
                           "with apt, or run sh bin/setup-debian-deps as an unprivileged user") from exc
    if is_demo and not target.is_file():
        try:
            path = db.initialize(data_dir, populate=seed.import_demo)
        except FileExistsError:
            if not target.is_file():
                raise
        else:
            print(f"initialized demo database at {path}")
    if is_demo and (not default_demo_data_dir or data_dir != Path(default_demo_data_dir).resolve()):
        # Never grant a public login to an arbitrary database passed to --data-dir.
        from contextlib import closing
        with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)) as check:
            if not check.execute("SELECT 1 FROM sqlite_master WHERE type='view' AND name='demo_fixture'").fetchone():
                raise ValueError("not a demo store; initialize a fresh --demo directory")
    database_dir = target.resolve().parent
    try:
        with NamedTemporaryFile(dir=database_dir, prefix=".lablord-write-"):
            pass
    except OSError as exc:
        raise PermissionError(f"database directory is not writable: {database_dir}: {exc}") from exc
    db.connect(data_dir, create=False).close()

    def ready(url):
        if not is_demo:
            service.notify_ready()
        if is_demo:
            print("LabLord demo — explore six months of synthetic repair-shop activity.")
            print("Demo login: demo:demo — use synthetic data only.")
            print(f"Demo data: {data_dir}")
        print(f"Open {url} in your browser.")
        print("Press Ctrl+C to stop the server.", flush=True)
        if is_demo and not args.no_browser:
            threading.Thread(target=_open_browser, args=(url,), daemon=True).start()

    try:
        if is_demo:
            return run(data_dir, args.port, ready=ready, unix_socket=None, demo=True)
        return run(data_dir, args.port, ready=ready, unix_socket=args.unix_socket)
    except KeyboardInterrupt:
        print("\nServer stopped.")
        return 0


def _open_browser(url):
    try:
        if webbrowser.open(url):
            return
    except (OSError, webbrowser.Error):
        pass
    print(f"Could not open a browser automatically. Visit {url} to continue.", flush=True)


def _service(args, data_dir):
    if args.service_action == "status":
        state = service.status(args.scope)
        _emit(args, state, lambda: "\n".join(f"{key.replace('_', ' ')}: {value if value is not None else 'unknown'}"
                                             for key, value in state.items()))
    elif args.service_action == "install":
        path = service.install(data_dir, port=args.port, scope=args.scope, user=args.user)
        print(f"installed and started {args.scope} service: {path}")
        if args.scope == "user":
            print("To keep it running after logout and start it at boot, run: loginctl enable-linger $USER")
    else:
        service.control(args.service_action, args.scope)
        print(f"{args.scope} service: {args.service_action} completed")
    return 0


def main(argv=None, default_data_dir=None, default_demo_data_dir=None):
    args = _build_parser().parse_args(argv)
    con = None
    try:
        if args.cmd == "service" and args.service_action != "install":
            return _service(args, None)
        if args.cmd == "restore":
            from . import backup
            if default_data_dir and args.to.resolve() == Path(default_data_dir).resolve():
                raise ValueError("restore into a fresh directory separate from the configured shop")
            backup.restore(args.source, args.to)
            print(f"Restored to {args.to}. Review the store before switching.")
            return 0
        is_demo = args.cmd == "demo" or (args.cmd == "init" and args.demo)
        is_seed = args.cmd == "seed"
        if is_seed and not args.data_dir:
            raise ValueError("seed requires an explicit scratch --data-dir")
        selected = args.data_dir or (default_demo_data_dir if is_demo else default_data_dir)
        if selected is None:
            raise ValueError("no data directory (pass --data-dir)")
        data_dir = Path(selected).resolve()
        if (is_demo or is_seed) and default_data_dir is not None:
            live_db = (Path(default_data_dir) / db.FILENAME).resolve()
            demo_db = (data_dir / db.FILENAME).resolve()
            if demo_db == live_db or (demo_db.is_file() and live_db.is_file() and demo_db.samefile(live_db)):
                raise ValueError("choose a fixture directory separate from the configured shop database")
        if args.cmd == "init":
            return _init(args, data_dir)
        if args.cmd in ("demo", "serve"):
            return _serve(args, data_dir, default_demo_data_dir)
        if args.cmd == "service":
            return _service(args, data_dir)

        target = data_dir / db.FILENAME
        if is_seed and args.force and not _confirm(f"ALL existing data in {target.resolve()} and reseed", args):
            return 0
        if not is_seed and not target.is_file():
            raise FileNotFoundError(f"no initialized database at {target}; check --data-dir or run lablord init")
        if args.cmd == "auth":
            from . import operator
            return operator.configure(data_dir, action=args.action)
        con = db.connect(data_dir, create=is_seed)
        if args.cmd == "tickets" and args.action == "edit":
            with db.transaction(con):
                return _dispatch(con, args)
        return _dispatch(con, args)
    except (core.RuleError, inventory.ValidationError, inventory.NotFound,
            ValueError, OSError, sqlite3.Error, RuntimeError, OverflowError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        if con is not None:
            con.close()
