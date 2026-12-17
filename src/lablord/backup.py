"""Private local snapshots; never copy operator credentials or image caches."""

import hashlib
import json
import shutil
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from . import core, db, devices, history, inventory, photos


@contextmanager
def _destination(dest):
    dest = Path(dest)
    dest.mkdir(mode=0o700)
    try:
        yield dest
    except BaseException:
        shutil.rmtree(dest)
        raise


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _file(source, relative):
    path = source / relative
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError(f"unsafe backup file: {relative}")
    return path


def _requirements(con, table):
    # Only use names from our own DDL. Ignore column order and SQLite's internal key IDs.
    for row in con.execute('SELECT name, pk, "notnull", type, dflt_value FROM pragma_table_info(?)', (table,)):
        yield ("column", *row[:3])
        if table == "device_models" and row[0] == "archived":
            yield ("archived type and default", *row[3:])
    for row in con.execute("SELECT * FROM pragma_foreign_key_list(?)", (table,)):
        yield ("foreign key", *row[2:])
    for (name,) in con.execute('SELECT name FROM pragma_index_list(?) WHERE "unique" AND NOT partial', (table,)):
        yield ("unique", *(r[0] for r in con.execute("SELECT name FROM pragma_index_info(?)", (name,))))


def _check_schema(con, version):
    # integrity_check and foreign_key_check cannot detect a missing table or constraint.
    migrations = (db.MIGRATE_4_TO_5, db.MIGRATE_5_TO_6, db.MIGRATE_6_TO_7, db.MIGRATE_7_TO_8, db.MIGRATE_8_TO_9)
    if not 5 <= version <= 4 + len(migrations):
        raise ValueError("unsupported backup schema")
    # A mislabeled snapshot would bypass archive checks and fail the column addition on open.
    if version < 9 and con.execute("SELECT 1 FROM pragma_table_xinfo('device_models') "
                                   "WHERE name='archived' COLLATE NOCASE").fetchone():
        raise ValueError("unexpected archived column in legacy backup")
    with closing(sqlite3.connect(":memory:")) as reference:
        reference.executescript(db.SCHEMA + "".join(migrations[:version - 4]))
        tables = "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        present = {row[0] for row in con.execute(tables)}
        for (table,) in reference.execute(tables):
            if table not in present:
                raise ValueError(f"missing backup table: {table}")
            missing = set(_requirements(reference, table)) - set(_requirements(con, table))
            if missing:
                raise ValueError(f"incomplete backup schema for {table}: missing {sorted(missing)}")


def _check_device_links(con):
    # Foreign keys cannot detect a missing link or a link to a different path.
    rows = con.execute("""
        SELECT t.id, td.model_id, t.device_type, t.brand, t.model,
               coalesce(dt.name_key, ''), coalesce(b.name_key, ''), m.model_key
        FROM tickets t
        LEFT JOIN ticket_devices td ON td.ticket_id=t.id
        LEFT JOIN device_models m ON m.id=td.model_id
        LEFT JOIN device_types dt ON dt.id=m.type_id
        LEFT JOIN device_brands b ON b.id=m.brand_id
    """)
    for row in rows:
        path = tuple(map(devices.key, row[2:5]))
        if row["model_id"] is None:
            valid = not any(path)
        else:
            valid = any(path) and path == row[5:]
        if not valid:
            raise ValueError(f"invalid backup device link for ticket {row['id']}")


def _validate(con):
    version = con.execute("PRAGMA user_version").fetchone()[0]
    _check_schema(con, version)
    if con.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise ValueError("backup database integrity check failed")
    if con.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("backup foreign key check failed")
    # Exercise application reads on the snapshot without upgrading its format.
    core.stats(con)
    inventory.list_components(con, limit=1)
    tickets = core.list_tickets(con, limit=1)
    if tickets:
        core.parts_for_ticket(con, tickets[0])
    if version >= 7:
        history.page(con, "tickets", tickets[0]["id"] if tickets else 0, limit=1)
    if version >= 8:
        try:
            devices.validate_catalogue(con, has_archive=version >= 9)
        except ValueError as exc:
            raise ValueError(f"invalid backup {exc}") from exc
        _check_device_links(con)
    if version >= 9:
        devices.get_model(con, 1)


def _copy_originals(con, source, dest):
    con.row_factory = sqlite3.Row
    try:
        _validate(con)
    except (sqlite3.DatabaseError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError("unreadable backup database") from exc
    hashes = {}
    for row in con.execute("SELECT * FROM ticket_photos"):
        key = row["storage_key"]
        if not isinstance(key, str) or not photos._KEY.fullmatch(key):
            raise ValueError("invalid photo storage key")
        relative = Path("photos/original") / key
        target = dest / relative
        if not hashes:
            (dest / "photos").mkdir(mode=0o700)
            target.parent.mkdir(mode=0o700)
        target.touch(mode=0o600, exist_ok=False)
        shutil.copyfile(_file(source, relative), target)
        if target.stat().st_size != row["size_bytes"] or _digest(target) != row["sha256"]:
            raise ValueError(f"photo checksum mismatch: {key}")
        hashes[str(relative)] = row["sha256"]
    return hashes


def create(con, dest):
    if con.in_transaction:
        raise ValueError("backup requires an idle connection")
    source = Path(con.execute("PRAGMA database_list").fetchone()[2])
    db.check_working_store(source.parent)
    with db.transaction(con), _destination(dest) as dest:
        # Mark the archive before its database is visible to other commands.
        path = dest / db.BACKUP_MANIFEST
        path.touch(mode=0o600, exist_ok=False)
        snapshot = dest / db.FILENAME
        snapshot.touch(mode=0o600, exist_ok=False)
        # SQLite backup would wait on the write transaction on its own connection.
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as reader, \
                closing(sqlite3.connect(snapshot)) as target:
            reader.backup(target)
            target.execute("PRAGMA journal_mode=DELETE")
            manifest = _copy_originals(target, source.parent, dest)
        manifest[db.FILENAME] = _digest(snapshot)
        path.write_text(json.dumps(manifest, indent=2) + "\n")
    return dest


def restore(source, dest):
    source = Path(source).resolve(strict=True)
    if source in Path(dest).resolve().parents:
        raise ValueError("restore into a fresh directory outside the backup archive")
    with _destination(dest) as dest:
        manifest = json.loads(_file(source, db.BACKUP_MANIFEST).read_text())
        snapshot = dest / ".snapshot"
        snapshot.touch(mode=0o600)
        shutil.copyfile(_file(source, db.FILENAME), snapshot)
        if not isinstance(manifest, dict) or manifest.pop(db.FILENAME, None) != _digest(snapshot):
            raise ValueError("backup database checksum mismatch")
        with closing(sqlite3.connect(snapshot)) as con:
            if _copy_originals(con, source, dest) != manifest:
                raise ValueError("backup photo manifest mismatch")
            for row in con.execute("SELECT * FROM ticket_photos"):
                photos.path_for(con, row, "preview")
                photos.path_for(con, row, "thumb")
            # Invalidate outstanding forms before the restored DB becomes visible.
            with db.transaction(con):
                db.renew_generation(con)
        snapshot.rename(dest / db.FILENAME)
    return dest
