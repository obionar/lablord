import json
import os
import tempfile
from pathlib import Path

from . import db


def _write_atomic(path, text):
    path = Path(path).resolve()
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def export(con, out=None):
    con.execute("BEGIN")
    try:
        if out and Path(out).suffix == ".sql":
            text = "\n".join(con.iterdump()) + f"\nPRAGMA user_version={db.SCHEMA_VERSION};\n"
        else:
            data = {
                "customers": [dict(r) for r in con.execute("SELECT * FROM customers ORDER BY id")],
                "tickets": [dict(r) for r in con.execute("SELECT * FROM tickets ORDER BY id")],
            }
            text = json.dumps(data, indent=2) + "\n"
    finally:
        con.commit()
    if out:
        _write_atomic(out, text)
    else:
        print(text, end="")
