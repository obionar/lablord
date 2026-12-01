import os
import sqlite3
import unicodedata
from pathlib import Path

SCHEMA_VERSION = 2

SCHEMA = f"""
BEGIN IMMEDIATE;
CREATE TABLE customers (
  id         INTEGER PRIMARY KEY,
  name       TEXT NOT NULL,
  phone      TEXT,
  mail       TEXT,
  location   TEXT,
  notes      TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE tickets (
  id             INTEGER PRIMARY KEY,
  customer_id    INTEGER REFERENCES customers(id) ON DELETE SET NULL,
  device_type    TEXT,
  brand          TEXT,
  model          TEXT,
  serial         TEXT,
  reported_issue TEXT,
  repair_report  TEXT,
  closed         BOOLEAN NOT NULL DEFAULT FALSE,
  picked_up      BOOLEAN NOT NULL DEFAULT FALSE,
  paid           BOOLEAN NOT NULL DEFAULT FALSE,
  repaired       BOOLEAN NOT NULL DEFAULT FALSE,
  parts_cents    INTEGER NOT NULL DEFAULT 0,
  repair_cents   INTEGER NOT NULL DEFAULT 0,
  created_at     TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at     TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX idx_tickets_customer ON tickets(customer_id);
CREATE INDEX idx_tickets_closed ON tickets(closed);
PRAGMA user_version={SCHEMA_VERSION};
COMMIT;
"""

MIGRATE_1_TO_2 = f"""
BEGIN IMMEDIATE;
ALTER TABLE tickets RENAME TO tickets_old;
CREATE TABLE tickets (
  id             INTEGER PRIMARY KEY,
  customer_id    INTEGER REFERENCES customers(id) ON DELETE SET NULL,
  device_type    TEXT,
  brand          TEXT,
  model          TEXT,
  serial         TEXT,
  reported_issue TEXT,
  repair_report  TEXT,
  closed         BOOLEAN NOT NULL DEFAULT FALSE,
  picked_up      BOOLEAN NOT NULL DEFAULT FALSE,
  paid           BOOLEAN NOT NULL DEFAULT FALSE,
  repaired       BOOLEAN NOT NULL DEFAULT FALSE,
  parts_cents    INTEGER NOT NULL DEFAULT 0,
  repair_cents   INTEGER NOT NULL DEFAULT 0,
  created_at     TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at     TEXT NOT NULL DEFAULT (datetime('now'))
);
INSERT INTO tickets (id, customer_id, device_type, brand, model, serial, reported_issue, repair_report,
                     closed, picked_up, paid, repaired, parts_cents, repair_cents, created_at, updated_at)
SELECT id, customer_id, device_type, brand, model, serial, reported_issue, repair_report,
       CASE WHEN status = 'closed' THEN 1 ELSE 0 END, picked_up, paid, COALESCE(repaired, 0),
       parts_cents, repair_cents, created_at, updated_at
FROM tickets_old;
DROP TABLE tickets_old;
CREATE INDEX idx_tickets_customer ON tickets(customer_id);
CREATE INDEX idx_tickets_closed ON tickets(closed);
PRAGMA user_version={SCHEMA_VERSION};
COMMIT;
"""


def fold(s):
    if s is None:
        return None
    s = unicodedata.normalize("NFKD", s.casefold())
    return "".join(c for c in s if not unicodedata.combining(c))


def connect(data_dir):
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    db_path = data_dir / "lablord.db"
    con = sqlite3.connect(db_path)
    try:
        os.chmod(db_path, 0o600)
        con.row_factory = sqlite3.Row
        con.create_function("ifold", 1, fold, deterministic=True)
        # SQLite ignores ON DELETE SET NULL unless this is on per connection.
        con.execute("PRAGMA foreign_keys=ON")
        version = con.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            con.executescript(SCHEMA)
        elif version == 1:
            con.executescript(MIGRATE_1_TO_2)
        elif version != SCHEMA_VERSION:
            raise RuntimeError(f"unsupported schema version {version}")
    except BaseException:
        con.close()
        raise
    return con
