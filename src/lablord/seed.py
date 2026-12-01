from . import core


def seed(con, force=False):
    existing = con.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
    existing += con.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
    if existing and not force:
        raise core.RuleError("database is not empty; use --force to reseed")
    with con:
        con.execute("DELETE FROM tickets")
        con.execute("DELETE FROM customers")

    ada = core.add_customer(con, "Ada Lovelace", phone="555-0101", mail="ada@example.test", location="London")
    grace = core.add_customer(con, "Grace Hopper", phone="555-0102", mail="grace@example.test", location="New York")
    alan = core.add_customer(con, "Alan Turing", phone="555-0103", mail="alan@example.test", location="Manchester")
    core.add_customer(con, "Νίκη Παπαδοπούλου", phone="555-0104", mail="niki@example.test", location="Αθήνα")

    # open
    core.create_ticket(con, ada, device_type="laptop", brand="Acme", model="X1", serial="SN-001", reported_issue="no power")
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
