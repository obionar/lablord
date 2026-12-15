"""Private local snapshots; never copy operator credentials or image caches."""

import hashlib
import json
import shutil
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from . import db, photos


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


def _copy_originals(con, source, dest):
    con.row_factory = sqlite3.Row
    if con.execute("PRAGMA user_version").fetchone()[0] not in (5, db.SCHEMA_VERSION):
        raise ValueError("unsupported backup schema")
    if con.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise ValueError("backup database integrity check failed")
    if con.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("backup foreign key check failed")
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
    with _destination(dest) as dest, db.transaction(con):
        snapshot = dest / db.FILENAME
        snapshot.touch(mode=0o600)
        # SQLite backup would wait on the write transaction on its own connection.
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as reader, \
                closing(sqlite3.connect(snapshot)) as target:
            reader.backup(target)
            target.execute("PRAGMA journal_mode=DELETE")
            manifest = _copy_originals(target, source.parent, dest)
        manifest[db.FILENAME] = _digest(snapshot)
        path = dest / "manifest.json"
        path.touch(mode=0o600)
        path.write_text(json.dumps(manifest, indent=2) + "\n")
    return dest


def restore(source, dest):
    source = Path(source).resolve(strict=True)
    with _destination(dest) as dest:
        manifest = json.loads(_file(source, "manifest.json").read_text())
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
        snapshot.rename(dest / db.FILENAME)
    return dest
