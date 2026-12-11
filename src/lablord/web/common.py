from hashlib import sha256
import json


class NotFound(Exception):
    pass


class Result:
    def __init__(self, status=200, body="", headers=None):
        self.status = status
        self.body = body
        self.headers = headers or {}


def _redirect(target, htmx):
    return Result(200 if htmx else 303, "", {"HX-Redirect" if htmx else "Location": target})


def _notice(kind, text):
    return {"kind": kind, "text": text}


def _int_or_none(v):
    try:
        value = int(v)
    except (TypeError, ValueError):
        return None
    return value if -2**63 <= value <= 2**63 - 1 else None


def _capped(rows):
    rows = [dict(r) for r in rows]
    return rows[:500], len(rows) > 500


def _snapshot(values):
    return sha256(json.dumps(values).encode()).hexdigest()


_STALE_EDIT = "This record changed or the form is out of date. Your draft was not saved. Copy your changes, then reload to review the saved values."


def _edit_snapshot(kind, row, fields):
    return _snapshot([kind, row["id"], *(row[key] for key in fields)])
