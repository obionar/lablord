"""Private repair photos. The ticket form never submits image data."""
import sqlite3

import bottle
from bottle import request, response

from .. import core, inventory, photos
from .common import NotFound, _int_or_none
from .tickets import _ticket


ROOT = "/tickets/<tid:int>/photos"


def _upload(con, tid, stage, caption):
    files = request.files.getall("photo")
    if not 1 <= len(files) <= 4:
        bottle.abort(400, "Choose one to four photos.")
    messages = []
    accepted = created = 0
    for i, upload in enumerate(files, 1):
        try:
            row, new = photos.upload_photo(con, tid, upload.file, stage, caption)
            if new:
                messages.append(f"{i}: Saved as photo #{row['id']}.")
                created += 1
            else:
                messages.append(f"{i}: Duplicate — photo #{row['id']} already in this stage, unchanged.")
            accepted += 1
        except inventory.ValidationError as e:
            messages.append(f"{i}: Failed — {e}")
        except (OSError, sqlite3.Error):
            messages.append(f"{i}: Failed — check disk space and permissions before retrying.")
    return messages, accepted, created


def install(app, conn, render):
    @app.route(ROOT, method=["GET", "POST"])
    @app.post(ROOT + "/<pid:int>/<action:re:edit|delete>")
    def gallery(tid, pid=None, action=None):
        with conn() as con:
            created = 0
            try:
                ticket = _ticket(con, tid)
                if request.method == "GET":
                    return render("photos.html", ticket=ticket, photo_rows=photos.list_photos(con, tid),
                                  standalone=True)
                data = request.forms.decode()
                stage, caption = data.get("stage", ""), data.get("caption", "")
                expected = data.get("expected", "")
                values = {}
                accepted = 1
                if action == "edit":
                    photos.edit_photo(con, tid, pid, stage, caption, expected)
                    messages = ["Photo saved."]
                elif action == "delete":
                    if data.get("confirm") != "yes":
                        bottle.abort(400, "Confirm photo deletion.")
                    photos.delete_photo(con, tid, pid, expected)
                    messages = ["Photo deleted."]
                else:
                    messages, accepted, created = _upload(con, tid, stage, caption)
                    values = dict(stage=stage, caption=caption if accepted < len(messages) else "")
            except inventory.ValidationError as e:
                response.status = 409
                messages, accepted = [str(e)], 0
                if action == "edit":
                    values = dict(draft_id=pid, draft=data)
            except (NotFound, inventory.NotFound, OverflowError):
                bottle.abort(404)
            except UnicodeDecodeError:
                bottle.abort(400, "Invalid character encoding.")

            rows = photos.list_photos(con, tid)
            if request.headers.get("Accept") == "application/json":
                result = dict(messages=messages, failed=accepted < len(messages))
                if action is None:
                    result["created"] = created
                if accepted:
                    result["count"], snapshot = core.photo_scope(rows)
                    result["html"] = render("_photo_list.html", ticket=ticket, photo_rows=rows,
                                            photo_snapshot=snapshot)
                return result
            return render("photos.html", ticket=ticket, photo_rows=rows, standalone=True,
                          messages=messages, **values)

    @app.get(ROOT + "/<pid:int>/<kind:re:thumb|preview|original|download>")
    def image(tid, pid, kind):
        with conn() as con:
            try:
                row = photos.get_photo(con, tid, pid)
                path = photos.path_for(con, row, "original" if kind == "download" else kind)
                response.content_type = row["mime"] if kind in ("original", "download") else "image/jpeg"
                if kind == "download":
                    ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}[row["mime"]]
                    response.set_header("Content-Disposition", f'attachment; filename="repair-{tid}-{pid}.{ext}"')
                return path.open("rb")
            except (inventory.NotFound, inventory.ValidationError, OverflowError, OSError):
                bottle.abort(404)

    @app.get(ROOT + "/view")
    def review(tid):
        ids = [_int_or_none(value) for value in request.query.getall("photo")]
        if not 1 <= len(ids) <= 2 or None in ids or len(ids) != len(set(ids)):
            bottle.abort(400, "Select one or two different photos.")
        with conn() as con:
            try:
                rows = photos.list_photos(con, tid)
            except OverflowError:
                bottle.abort(404)
        by_id = {row["id"]: row for row in rows}
        if not set(ids) <= by_id.keys():
            bottle.abort(404)
        return render("photo_view.html", tid=tid, rows=rows, selected=[by_id[i] for i in ids],
                      index=list(by_id).index(ids[0]))
