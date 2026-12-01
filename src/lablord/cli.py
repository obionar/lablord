import argparse
import json
import sqlite3
import sys

from . import core, db, export, money, seed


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
    if getattr(args, "json", False):
        print(json.dumps(data))
    else:
        print(human)


def _customer_line(c):
    return f"{c['id']:>4}  {c['name']:<20} {c['phone'] or '':<12} {c['mail'] or ''}"


def _ticket_line(t):
    total = t["parts_cents"] + t["repair_cents"]
    flags = ("P" if t["picked_up"] else "-") + ("$" if t["paid"] else "-") + {1: "R", 0: "r"}[t["repaired"]]
    name = t.get("customer_name") or "(anonymized)"
    return f"{t['id']:>4}  {t['status']:<6} {flags}  {name:<18} {t['device_type'] or '':<10} {money.format_cents(total):>9}"


def _build_parser():
    parser = argparse.ArgumentParser(prog="lablord", description="LabLord — repair-shop manager.")
    parser.add_argument("--data-dir", metavar="PATH", help="data directory (default: app data/)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    cust = sub.add_parser("customers").add_subparsers(dest="action", required=True)
    p = cust.add_parser("list"); p.add_argument("--search"); p.add_argument("--json", action="store_true")
    p = cust.add_parser("add"); p.add_argument("--name", required=True)
    for f in ("phone", "mail", "location", "notes"):
        p.add_argument(f"--{f}")
    p = cust.add_parser("show"); p.add_argument("id", type=int); p.add_argument("--json", action="store_true")
    p = cust.add_parser("edit"); p.add_argument("id", type=int)
    for f in ("name", "phone", "mail", "location", "notes"):
        p.add_argument(f"--{f}")
    p = cust.add_parser("delete"); p.add_argument("id", type=int); p.add_argument("--cascade", action="store_true")

    tick = sub.add_parser("tickets").add_subparsers(dest="action", required=True)
    p = tick.add_parser("list"); p.add_argument("--search"); p.add_argument("--status", choices=["open", "closed"])
    p.add_argument("--picked-up", action="store_true"); p.add_argument("--unpaid", action="store_true")
    p.add_argument("--customer", type=int); p.add_argument("--json", action="store_true")
    p = tick.add_parser("new"); p.add_argument("--customer", type=int, required=True)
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
    p = tick.add_parser("delete"); p.add_argument("id", type=int)

    p = sub.add_parser("stats"); p.add_argument("--json", action="store_true")
    p = sub.add_parser("export"); p.add_argument("--out")
    p = sub.add_parser("seed"); p.add_argument("--force", action="store_true")
    p = sub.add_parser("serve"); p.add_argument("--port", type=int, default=8000)
    return parser


def _dispatch(con, args):
    cmd, action = args.cmd, getattr(args, "action", None)
    if cmd == "customers":
        if action == "list":
            rows = _rows(core.list_customers(con, args.search))
            _emit(args, rows, "\n".join(_customer_line(c) for c in rows) or "(no customers)")
        elif action == "add":
            cid = core.add_customer(con, args.name, phone=args.phone, mail=args.mail, location=args.location, notes=args.notes)
            print(f"customer {cid}")
        elif action == "show":
            c = dict(core.get_customer(con, args.id))
            tickets = _ticket_rows(core.list_tickets(con, customer_id=args.id))
            if args.json:
                print(json.dumps({"customer": c, "tickets": tickets}))
            else:
                print("\n".join(f"{k}: {v}" for k, v in c.items()))
                print("\nrepairs:")
                print("\n".join(_ticket_line(t) for t in tickets) or "(none)")
        elif action == "edit":
            fields = {f: getattr(args, f) for f in core.CUSTOMER_FIELDS if getattr(args, f) is not None}
            core.edit_customer(con, args.id, **fields)
            print(f"customer {args.id} updated")
        elif action == "delete":
            core.delete_customer(con, args.id, cascade=args.cascade)
            print(f"customer {args.id} deleted")
    elif cmd == "tickets":
        if action == "list":
            rows = _ticket_rows(core.list_tickets(con, search=args.search, status=args.status,
                         picked_up=1 if args.picked_up else None, paid=0 if args.unpaid else None, customer_id=args.customer))
            _emit(args, rows, "\n".join(_ticket_line(t) for t in rows) or "(no tickets)")
        elif action == "new":
            tid = core.create_ticket(con, args.customer, device_type=args.device_type, brand=args.brand,
                                     model=args.model, serial=args.serial, reported_issue=args.issue)
            print(f"ticket {tid}")
        elif action == "show":
            t = dict(core.get_ticket(con, args.id))
            t["status"] = "closed" if t["closed"] else "open"
            t["total_cents"] = t["parts_cents"] + t["repair_cents"]
            if args.json:
                print(json.dumps(t))
            else:
                print("\n".join(f"{k}: {v}" for k, v in t.items()))
        elif action == "edit":
            if args.parts is not None or args.repair is not None:
                t = core.get_ticket(con, args.id)
                parts = money.parse_cents(args.parts) if args.parts is not None else t["parts_cents"]
                repair = money.parse_cents(args.repair) if args.repair is not None else t["repair_cents"]
                core.update_prices(con, args.id, parts, repair)
            mapping = {"device_type": "device_type", "brand": "brand", "model": "model",
                       "serial": "serial", "reported_issue": "issue", "repair_report": "report"}
            fields = {col: getattr(args, attr) for col, attr in mapping.items() if getattr(args, attr) is not None}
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
            core.delete_ticket(con, args.id)
            print(f"ticket {args.id} deleted")
    elif cmd == "stats":
        s = core.stats(con)
        if args.json:
            print(json.dumps(s))
        else:
            rate = f"{s['repair_rate']:.0%}" if s["repair_rate"] is not None else "n/a"
            print(f"pending repairs:  {s['pending_repairs']}")
            print(f"pending payments: {s['pending_payments']}")
            print(f"repair rate:      {rate} ({s['repaired_yes']} yes / {s['repaired_no']} no)")
    elif cmd == "export":
        export.export(con, args.out)
    elif cmd == "seed":
        seed.seed(con, force=args.force)
        nc = con.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
        nt = con.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
        print(f"seeded {nc} customers, {nt} tickets")
    return 0


def main(argv=None, default_data_dir=None):
    args = _build_parser().parse_args(argv)
    data_dir = args.data_dir or default_data_dir
    if data_dir is None:
        print("error: no data directory (pass --data-dir)", file=sys.stderr)
        return 1
    if args.cmd == "serve":
        try:
            from .web.app import run
        except ImportError:
            print("error: serve needs web deps; run: python3 -m venv .venv && .venv/bin/pip install -r requirements.txt", file=sys.stderr)
            return 1
        try:
            db.connect(data_dir).close()
            return run(data_dir, args.port)
        except (OSError, OverflowError, sqlite3.Error, RuntimeError) as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
    con = None
    try:
        con = db.connect(data_dir)
        return _dispatch(con, args)
    except (core.RuleError, ValueError, OSError, sqlite3.Error, RuntimeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        if con is not None:
            con.close()
