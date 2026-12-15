import os
import sqlite3
import tempfile
import unicodedata
from contextlib import closing, contextmanager
from functools import wraps
from pathlib import Path
from uuid import uuid4

SCHEMA_VERSION = 5
FILENAME = "lablord.db"

_TICKET_TABLE = """
CREATE TABLE tickets (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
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
"""

_TICKET_INDEXES = """
CREATE INDEX idx_tickets_customer ON tickets(customer_id);
CREATE INDEX idx_tickets_closed ON tickets(closed);
"""

_REPAIR_TABLES = f"""
CREATE TABLE customers (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  name       TEXT NOT NULL,
  phone      TEXT,
  mail       TEXT,
  location   TEXT,
  notes      TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
{_TICKET_TABLE}
{_TICKET_INDEXES}
"""

_INVENTORY_TABLES = """
CREATE TABLE locations (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  name       TEXT NOT NULL COLLATE NOCASE UNIQUE,
  notes      TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE categories (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  name       TEXT NOT NULL COLLATE NOCASE UNIQUE,
  notes      TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE components (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  name          TEXT NOT NULL,
  category_id   INTEGER REFERENCES categories(id) ON DELETE SET NULL,
  location_id   INTEGER REFERENCES locations(id) ON DELETE SET NULL,
  quantity      INTEGER NOT NULL DEFAULT 0 CHECK (quantity >= 0),
  value         TEXT,
  package       TEXT,
  notes         TEXT,
  datasheet_url TEXT,
  created_at    TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at    TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX idx_components_category ON components(category_id);
CREATE INDEX idx_components_location ON components(location_id);
CREATE INDEX idx_components_name ON components(name COLLATE NOCASE);
CREATE TABLE ticket_parts (
  ticket_id    INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
  component_id INTEGER NOT NULL REFERENCES components(id) ON DELETE RESTRICT,
  quantity     INTEGER NOT NULL CHECK (quantity > 0),
  PRIMARY KEY (ticket_id, component_id)
);
CREATE INDEX idx_ticket_parts_component ON ticket_parts(component_id);
"""

SCHEMA = f"""
{_REPAIR_TABLES}
{_INVENTORY_TABLES}
PRAGMA user_version=4;
"""

MIGRATE_4_TO_5 = f"""
CREATE TABLE IF NOT EXISTS ticket_photos (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  ticket_id   INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
  stage       TEXT NOT NULL CHECK (stage IN ('intake','during','final','other')),
  caption     TEXT NOT NULL DEFAULT '',
  uploaded_at TEXT NOT NULL DEFAULT (datetime('now')),
  storage_key TEXT NOT NULL UNIQUE,
  mime        TEXT NOT NULL,
  size_bytes  INTEGER NOT NULL CHECK (size_bytes > 0),
  sha256      TEXT NOT NULL,
  UNIQUE (ticket_id, stage, sha256)
);
PRAGMA user_version={SCHEMA_VERSION};
"""

MIGRATE_1_TO_2 = f"""
ALTER TABLE tickets RENAME TO tickets_old;
{_TICKET_TABLE}
INSERT INTO tickets (id, customer_id, device_type, brand, model, serial, reported_issue, repair_report,
                     closed, picked_up, paid, repaired, parts_cents, repair_cents, created_at, updated_at)
SELECT id, customer_id, device_type, brand, model, serial, reported_issue, repair_report,
       CASE WHEN status = 'closed' THEN 1 ELSE 0 END, picked_up, paid, COALESCE(repaired, 0),
       parts_cents, repair_cents, created_at, updated_at
FROM tickets_old;
DROP TABLE tickets_old;
{_TICKET_INDEXES}
PRAGMA user_version=2;
"""

MIGRATE_2_TO_3 = f"""
{_INVENTORY_TABLES}
PRAGMA user_version=3;
"""


def fold(s):
    if s is None:
        return None
    if s.isascii():
        return s.lower()
    s = unicodedata.normalize("NFKD", s.casefold())
    return "".join(c for c in s if not unicodedata.combining(c))


def like_pattern(search):
    s = fold(search).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{s}%"


def _run_script(con, script):
    for statement in script.split(";"):
        if statement.strip():
            con.execute(statement)


@contextmanager
def transaction(con, *, immediate=True):
    outer = not con.in_transaction
    if outer:
        con.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
    try:
        yield
        if outer:
            con.commit()
    except BaseException:
        if outer:
            con.rollback()
        raise


def atomic(fn):
    @wraps(fn)
    def wrapped(con, *args, **kwargs):
        with transaction(con):
            return fn(con, *args, **kwargs)
    return wrapped


def _migrate_ids(con):
    for table in ("customers", "tickets", "locations", "categories", "components"):
        sql = con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()[0]
        if "AUTOINCREMENT" in sql.upper():
            continue
        indexes = [row[0] for row in con.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name=? AND sql IS NOT NULL", (table,))]
        new_sql = sql.replace(f"CREATE TABLE {table}", f"CREATE TABLE {table}_new", 1)
        new_sql = new_sql.replace("INTEGER PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT", 1)
        con.execute(new_sql)
        con.execute(f"INSERT INTO {table}_new SELECT * FROM {table}")
        con.execute(f"DROP TABLE {table}")
        con.execute(f"ALTER TABLE {table}_new RENAME TO {table}")
        for index in indexes:
            con.execute(index)


def _ensure_stock_bounds(con):
    # Additive v5 guards keep old snapshots usable without rebuilding linked tables.
    count = con.execute("SELECT count(*) FROM sqlite_master WHERE type='trigger' "
                        "AND name IN ('stock_insert_range', 'stock_update_range')").fetchone()[0]
    if count == 2:
        return
    with transaction(con):
        for action in ("INSERT", "UPDATE"):
            con.execute(
                f"CREATE TRIGGER IF NOT EXISTS stock_{action.lower()}_range BEFORE {action} ON components "
                "WHEN typeof(NEW.quantity) != 'integer' OR NEW.quantity NOT BETWEEN 0 AND 1000000000 "
                "BEGIN SELECT RAISE(ABORT, 'invalid stock quantity'); END")


def connect(data_dir, *, create=True):
    data_dir = Path(data_dir)
    db_path = data_dir / FILENAME
    if create:
        data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        con = sqlite3.connect(db_path)
    else:
        con = sqlite3.connect(db_path.resolve().as_uri() + "?mode=rw", uri=True)
    try:
        os.chmod(db_path, 0o600)
        con.row_factory = sqlite3.Row
        con.create_function("ifold", 1, fold, deterministic=True)
        con.execute("PRAGMA busy_timeout=5000")
        version = con.execute("PRAGMA user_version").fetchone()[0]
        if version != SCHEMA_VERSION:
            # Two first-run processes can both see an old version; the write lock
            # and the second version check make only one of them apply each step.
            con.execute("PRAGMA foreign_keys=OFF")
            con.execute("BEGIN IMMEDIATE")
            version = con.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                if not create:
                    raise RuntimeError("Refusing uninitialized database. Check the path or restore a backup.")
                _run_script(con, SCHEMA)
            elif version == 1:
                _run_script(con, MIGRATE_1_TO_2)
                _run_script(con, MIGRATE_2_TO_3)
            elif version == 2:
                _run_script(con, MIGRATE_2_TO_3)
            elif version not in (3, 4, SCHEMA_VERSION):
                raise RuntimeError(f"unsupported schema version {version}")
            if version in (1, 2, 3):
                _migrate_ids(con)
            if version < 5:
                _run_script(con, MIGRATE_4_TO_5)
                if con.execute("PRAGMA foreign_key_check").fetchone():
                    raise RuntimeError("foreign key check failed after migration")
            con.commit()
        _ensure_stock_bounds(con)
        # Migration rebuilds tables with foreign keys disabled; enforce them for all normal operations.
        con.execute("PRAGMA foreign_keys=ON")
    except BaseException:
        con.close()  # rolls back any open migration transaction
        raise
    return con


def renew_generation(con):
    con.execute("DROP VIEW IF EXISTS store_identity")
    # SQLite view definitions cannot bind parameters; only embed a generated UUID.
    con.execute(f"CREATE VIEW store_identity AS SELECT '{uuid4().hex}' AS generation")


def store_generation(con):
    # Existing stores need no migration or metadata write on open.
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='view' AND name='store_identity'").fetchone():
        return con.execute("SELECT generation FROM store_identity").fetchone()[0]
    return None


def has_photo_files(data_dir):
    """Treat unknown entries and symlinks as private data, never follow them."""
    root = Path(data_dir) / "photos"
    if root.is_symlink():
        return True
    if not root.exists():
        return False
    return any(item.is_symlink() or not item.is_dir() or any(item.iterdir())
               for item in root.iterdir())


def initialize(data_dir, populate=None, overwrite=False):
    """Build a fresh database beside the target, then publish it in one step."""
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = data_dir / FILENAME
    exists = f"database already exists at {target}; use --force to replace it"
    if not overwrite and (target.exists() or target.is_symlink()):
        raise FileExistsError(exists)

    if has_photo_files(data_dir):
        raise RuntimeError("Cannot initialize over retained repair photos. Use a fresh directory.")
    with tempfile.TemporaryDirectory(dir=data_dir, prefix=".lablord-init-") as tmp:
        con = connect(tmp)
        try:
            renew_generation(con)
            if populate is not None:
                populate(con)
            if con.execute("PRAGMA foreign_key_check").fetchone():
                raise RuntimeError("foreign key check failed after initialization")
        finally:
            con.close()
        staged = Path(tmp) / FILENAME
        if overwrite:
            if any(target.with_name(target.name + suffix).exists()
                   for suffix in ("-journal", "-wal", "-shm")):
                raise RuntimeError(f"SQLite sidecar files exist for {target}; stop the app before replacing it")
            if target.exists():
                # Inspect without migrating the database being replaced.
                with closing(sqlite3.connect(target.resolve().as_uri() + "?mode=rw", uri=True)) as old:
                    old.execute("BEGIN IMMEDIATE")
                    if has_photo_files(data_dir) or (
                            old.execute("SELECT 1 FROM sqlite_master WHERE name='ticket_photos'").fetchone()
                            and old.execute("SELECT 1 FROM ticket_photos LIMIT 1").fetchone()):
                        raise RuntimeError("Cannot reset a database with repair photos. Use a fresh directory.")
                    os.replace(staged, target)
            else:
                os.link(staged, target)
        else:
            try:
                os.link(staged, target)
            except FileExistsError as exc:
                raise FileExistsError(exists) from exc
    return target.resolve()
