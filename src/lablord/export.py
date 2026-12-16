import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from . import db

TABLES = (("locations", "id"), ("categories", "id"), ("components", "id"),
          ("customers", "id"), ("tickets", "id"), ("ticket_parts", "ticket_id, component_id"),
          ("ticket_photos", "id"), ("record_history", "id"),
          ("device_types", "id"), ("device_brands", "id"), ("device_models", "id"),
          ("ticket_devices", "ticket_id"))


def _write_atomic(path, text):
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.link(tmp, path)
    except FileExistsError:
        raise FileExistsError(f"export destination already exists: {path}; choose a different --out path") from None
    finally:
        os.unlink(tmp)


def export(con, out=None):
    if out:
        target = Path(out).resolve()
        db_file = con.execute("PRAGMA database_list").fetchone()[2]
        if db_file and target == Path(db_file).resolve():
            raise ValueError("refusing to overwrite the live database; choose a different --out path")
    con.execute("BEGIN")
    try:
        if out and Path(out).suffix == ".sql":
            for table, _ in TABLES:
                columns = [row[1] for row in con.execute(f"PRAGMA table_info({table})") if row[2].upper() == "TEXT"]
                if columns and con.execute(
                    f"SELECT 1 FROM {table} WHERE " + " OR ".join(f"instr({col}, char(0)) > 0" for col in columns) + " LIMIT 1"
                ).fetchone():
                    raise ValueError(f"cannot export SQL: {table} contains a zero byte in text")
            dump = list(con.iterdump())
            # Even two imports of this dump must not share a form generation.
            # Omit only the identity view; restored stores use the per-app fallback.
            identity = con.execute("SELECT sql FROM sqlite_master WHERE type='view' AND name='store_identity'").fetchone()
            if identity:
                dump.remove(identity[0] + ";")
            # iterdump can emit child rows before their parent tables exist.
            dump.insert(-1, f"PRAGMA user_version={db.SCHEMA_VERSION};")
            text = "\n".join(["PRAGMA foreign_keys=OFF;", *dump, "PRAGMA foreign_keys=ON;", ""])
        else:
            data = {"schema_version": db.SCHEMA_VERSION,
                    "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            for table, order in TABLES:
                data[table] = [dict(r) for r in con.execute(f"SELECT * FROM {table} ORDER BY {order}")]
            text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    finally:
        con.commit()
    if out:
        _write_atomic(out, text)
        print(f"wrote {out}")
    else:
        print(text, end="")
