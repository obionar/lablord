import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import core, db, devices


DEMO_FIXTURE = Path(__file__).with_name("fixtures") / "demo.json"
DEMO_COLUMNS = {
    "locations": ("id", "name", "notes", "created_at"),
    "categories": ("id", "name", "notes", "created_at"),
    "components": ("id", "name", "category_id", "location_id", "quantity", "value", "package",
                   "notes", "datasheet_url", "created_at", "updated_at"),
    "customers": ("id", "name", "phone", "mail", "location", "notes", "created_at"),
    "tickets": ("id", "customer_id", "device_type", "brand", "model", "serial", "reported_issue",
                "repair_report", "closed", "picked_up", "paid", "repaired", "parts_cents",
                "repair_cents", "created_at", "updated_at"),
    "ticket_parts": ("ticket_id", "component_id", "quantity"),
}

CATEGORIES = [
    (1, "Resistors", "Through-hole and SMD fixed resistors."),
    (2, "Capacitors", "Ceramic, electrolytic, and film capacitors."),
    (3, "Transistors", "Small-signal and power transistors."),
    (4, "Diodes", "Rectifiers, signal diodes, and Zeners."),
    (5, "Integrated circuits", "Op-amps, microcontrollers, and logic."),
    (6, "Connectors", "Headers, receptacles, and wire connectors."),
    (7, "Hardware", "Fasteners, standoffs, and enclosure parts."),
]

LOCATIONS = [
    (1, "Drawer A1", "Resistor cabinet, top drawer."),
    (2, "Drawer A2", "Resistor cabinet, lower drawer."),
    (3, "Drawer B1", "Capacitor cabinet."),
    (4, "Shelf C", "Connectors and larger parts."),
    (5, "Bin D", "Semiconductors and small signal parts."),
    (6, "Cabinet E", "ICs, power parts, and hardware."),
]

# name, category_id, location_id, quantity, value, package, notes, datasheet_url
COMPONENTS = [
    ("10 kΩ resistor", 1, 1, 240, "10 kΩ", "0805", "1% thin film", None),
    ("4.7 kΩ resistor", 1, 1, 180, "4.7 kΩ", "0805", "1% thin film", None),
    ("100 Ω resistor", 1, 2, 95, "100 Ω", "0603", "5%", None),
    ("1 MΩ resistor", 1, 2, 0, "1 MΩ", "0805", "Out of stock; reorder with next Mouser order.", None),
    ("10 kΩ trimmer", 1, 1, 15, "10 kΩ", "3296W", "Multi-turn, top adjust.", None),
    ("100 nF ceramic capacitor", 2, 3, 140, "100 nF", "0603", "50 V X7R", None),
    ("10 µF electrolytic capacitor", 2, 3, 36, "10 µF", "radial 5 mm", "25 V", None),
    ("470 µF electrolytic capacitor", 2, 4, 12, "470 µF", "radial 10 mm", "35 V, low ESR", None),
    ("1 µF ceramic capacitor", 2, 3, 0, "1 µF", "0805", "16 V; out of stock.", None),
    ("Ferrite bead", 2, 3, 22, "600 Ω @ 100 MHz", "0805", None, None),
    ("2N3904", 3, 5, 8, "NPN", "TO-92", "Small signal; low stock.", "https://example.com/2n3904"),
    ("2N2222", 3, 5, 41, "NPN", "TO-92", None, None),
    ("BC547", 3, 5, 64, "NPN", "TO-92", None, None),
    ("IRF540N", 3, 6, 6, "N-channel MOSFET", "TO-220", "100 V, 33 A", "https://example.com/irf540n"),
    ("1N4148", 4, 5, 186, "switching diode", "DO-35", None, None),
    ("1N4007", 4, 5, 120, "rectifier", "DO-41", "1000 V, 1 A", None),
    ("NE5532P", 5, 6, 41, "dual op-amp", "DIP-8", "Low noise", "https://example.com/ne5532"),
    ("LM358", 5, 6, 25, "dual op-amp", "DIP-8", None, None),
    ("ATmega328P", 5, 6, 4, "8-bit AVR", "DIP-28", "Arduino bootloader", "https://example.com/atmega328p"),
    ("ESP32-WROOM-32", 5, 6, 0, "Wi-Fi MCU", "module", "3.3 V; out of stock.", "https://example.com/esp32"),
    ("USB-C receptacle", 6, 4, 18, "16-pin", "SMD", "Power and data.", None),
    ("JST-XH 2-pin", 6, 4, 50, "2.5 mm", "through-hole", None, None),
    ("2.54 mm pin header", 6, 4, 300, "40-pin strip", "through-hole", "Break to length.", None),
    ("M3 hex nut", 7, 2, 85, "steel", "M3", "Zinc plated.", None),
    ("M3 10 mm screw", 7, 2, 120, "steel", "M3 × 10", "Socket head.", None),
    ("Heat-shrink tubing 2 mm", 7, 6, 30, "2:1", "1 m", "Black.", None),
    ("Uncategorized probe tip", None, 5, 3, None, None, "Test part with no category.", None),
    ("Spare enclosure", 7, None, 2, "ABS", "100 × 60 × 25 mm", "Unplaced; needs a shelf.", None),
]


# Only the bundled synthetic fixture has these known aliases. Never guess on a shop upgrade.
DEMO_TYPES = {
    "camera": "Cameras", "coffee machine": "Coffee machines", "console": "Consoles",
    "desktop": "Desktops", "dishwasher": "Dishwashers", "laptop": "Laptops",
    "microwave": "Microwaves", "monitor": "Monitors", "phone": "Smartphones",
    "power tool": "Power tools", "printer": "Printers", "router": "Routers",
    "tablet": "Tablets", "tv": "TVs", "vacuum": "Vacuums", "washing machine": "Washing machines",
}


def _demo_devices(con):
    # Examples for disposable stores only. No added customers or repair visits.
    for kind, brand, models in (
        ("Consoles", "Nintendo", ("Switch", "Switch Lite", "Switch OLED", "Switch 2")),
        ("Consoles", "Sony", ("PlayStation 4", "PlayStation 5")),
        ("Consoles", "Microsoft", ("Xbox Series S", "Xbox Series X")),
        ("Smartphones", "Apple", ("iPhone 14", "iPhone 15", "iPhone 15 Pro", "iPhone 16")),
        ("Smartphones", "Samsung", ("Galaxy S23", "Galaxy S24")),
        ("Smartphones", "Google", ("Pixel 8", "Pixel 9")),
        ("Tablets", "Apple", ("iPad Air", "iPad mini")),
    ):
        for model in models:
            devices.resolve(con, kind, brand, model)


@db.atomic
def seed(con, force=False):
    filename = con.execute("PRAGMA database_list").fetchone()[2]
    if ((filename and db.has_photo_files(Path(filename).parent))
            or con.execute("SELECT 1 FROM ticket_photos LIMIT 1").fetchone()):
        raise core.RuleError("Cannot reseed a database with repair photos. Use a fresh directory.")
    tables = ("ticket_parts", "tickets", "customers", "components", "categories", "locations")
    reset = (*tables, "device_models", "device_types", "device_brands")
    if not force:
        for table in reset:
            if con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]:
                raise core.RuleError("database is not empty; use --force to reseed")
    db.renew_generation(con)
    for table in reset:
        con.execute(f"DELETE FROM {table}")
    _demo_devices(con)

    ada = core.add_customer(con, "Ada Lovelace", phone="555-0101", mail="ada@example.test", location="London")
    grace = core.add_customer(con, "Grace Hopper", phone="555-0102", mail="grace@example.test", location="New York")
    alan = core.add_customer(con, "Alan Turing", phone="555-0103", mail="alan@example.test", location="Manchester")
    core.add_customer(con, "Νίκη Παπαδοπούλου", phone="555-0104", mail="niki@example.test", location="Αθήνα")

    # open
    t1 = core.create_ticket(con, ada, device_type="laptop", brand="Acme", model="X1", serial="SN-001", reported_issue="no power")
    # closed, picked up, unpaid (delayed payment), repaired yes
    t2 = core.create_ticket(con, grace, device_type="phone", brand="Acme", model="P2", serial="SN-002", reported_issue="cracked screen")
    core.set_status(con, t2, "closed")
    core.update_prices(con, t2, 4500, 6000)
    core.set_toggle(con, t2, "picked_up", 1)
    core.set_toggle(con, t2, "repaired", 1)
    # closed, paid, repaired yes
    t3 = core.create_ticket(con, alan, device_type="radio", brand="Acme", model="R3", serial="SN-003", reported_issue="no audio")
    core.set_status(con, t3, "closed")
    core.update_prices(con, t3, 1200, 3000)
    core.set_toggle(con, t3, "paid", 1)
    core.set_toggle(con, t3, "repaired", 1)
    # closed, repaired no
    t4 = core.create_ticket(con, ada, device_type="tablet", brand="Acme", model="T4", serial="SN-004", reported_issue="battery drain")
    core.set_status(con, t4, "closed")
    core.set_toggle(con, t4, "repaired", 0)
    # returned: picked up then returned, price edit clears paid
    t5 = core.create_ticket(con, grace, device_type="camera", brand="Acme", model="C5", serial="SN-005", reported_issue="lens error")
    core.set_status(con, t5, "closed")
    core.update_prices(con, t5, 2000, 5000)
    core.set_toggle(con, t5, "paid", 1)
    core.set_toggle(con, t5, "picked_up", 1)
    core.set_toggle(con, t5, "picked_up", 0)
    core.update_prices(con, t5, 2500, 5000)
    # closed, repaired no
    t6 = core.create_ticket(con, alan, device_type="monitor", brand="Acme", model="M6", serial="SN-006", reported_issue="flicker")
    core.set_status(con, t6, "closed")

    categories = {old: con.execute("INSERT INTO categories (name, notes) VALUES (?,?)", (name, notes)).lastrowid
                  for old, name, notes in CATEGORIES}
    locations = {old: con.execute("INSERT INTO locations (name, notes) VALUES (?,?)", (name, notes)).lastrowid
                 for old, name, notes in LOCATIONS}
    parts = []
    for name, category, location, quantity, value, package, notes, url in COMPONENTS:
        cur = con.execute(
            "INSERT INTO components (name, category_id, location_id, quantity, value, package, notes, datasheet_url) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (name, categories.get(category), locations.get(location), quantity, value, package, notes, url))
        parts.append(cur.lastrowid)
    # parts consumed by the open demo ticket (real rules, stock decremented)
    core.add_ticket_part(con, t1, parts[1], 2)
    core.add_ticket_part(con, t1, parts[14], 1)
    return {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}


@db.atomic
def import_demo(con):
    """Load the bundled snapshot, including stock remaining after repairs."""
    try:
        con.execute("CREATE VIEW demo_fixture AS SELECT 1 AS synthetic")
        data = json.loads(DEMO_FIXTURE.read_text(encoding="utf-8"))
        if data["fixture_version"] != 1:
            raise ValueError("unsupported fixture version")
        # SQLite writes UTC timestamps. End yesterday so a live edit never
        # predates a simulated intake or report from later today.
        yesterday = datetime.now(timezone.utc).date() - timedelta(days=1)
        delta = yesterday - date.fromisoformat(data["anchor_date"])
        for table, columns in DEMO_COLUMNS.items():
            if con.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                raise core.RuleError("database is not empty; demo import requires a fresh database")
            rows = data[table]
            if not isinstance(rows, list):
                raise ValueError(f"{table} must be a list")
            sql = f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})"
            for row in rows:
                if not isinstance(row, dict) or row.keys() != set(columns):
                    raise ValueError(f"unexpected columns in {table} row")
                if table == "tickets":
                    row["device_type"] = DEMO_TYPES.get(row["device_type"], row["device_type"])
                for column in ("created_at", "updated_at"):
                    if column in columns:
                        shifted = datetime.fromisoformat(row[column]) + delta
                        row[column] = shifted.isoformat(sep=" ", timespec="seconds")
                con.execute(sql, tuple(row[column] for column in columns))
        devices.backfill(con)
        _demo_devices(con)
    except (KeyError, TypeError, ValueError, sqlite3.IntegrityError) as exc:
        raise ValueError(f"invalid demo fixture: {exc}") from exc
