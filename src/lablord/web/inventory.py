# Inventory web handlers (moved from lablord-inventory). Testable functions;
# routes live in app.py. Shares Result/NotFound/_notice with the repair side.
from urllib.parse import parse_qs, urlencode, urlparse

import bottle

from .. import db, inventory as core
from .app import Result, NotFound, _notice, _edit_snapshot, _STALE_EDIT

PAGE_LIMIT = 200
PART_FIELDS = ("name", "category_id", "location_id", "value", "package", "notes", "datasheet_url")
NAMED_FIELDS = ("name", "notes")

NOTICES = {
    "part-saved": ("success", "Part saved."),
    "part-created": ("success", "Part created."),
    "part-deleted": ("success", "Part deleted."),
    "stock-adjusted": ("success", "Stock updated."),
    "stock-failed": ("error", "Could not adjust stock; the quantity may have changed. Try again."),
    "category-saved": ("success", "Category saved."),
    "category-created": ("success", "Category created."),
    "category-deleted": ("success", "Category deleted; its parts are now uncategorized."),
    "location-saved": ("success", "Location saved."),
    "location-created": ("success", "Location created."),
    "location-deleted": ("success", "Location deleted; its parts are now unplaced."),
}

NAMED = {
    "categories": {
        "label": "Category",
        "noun": "category",
        "plural": "categories",
        "filter": "category",
        "empty": "No parts in this category yet.",
        "unlink": "uncategorized",
        "get": core.get_category,
        "list": core.list_categories,
        "create": core.create_category,
        "update": core.update_category,
        "delete": core.delete_category,
    },
    "locations": {
        "label": "Location",
        "noun": "location",
        "plural": "locations",
        "filter": "location",
        "empty": "No parts in this location yet.",
        "unlink": "unplaced",
        "get": core.get_location,
        "list": core.list_locations,
        "create": core.create_location,
        "update": core.update_location,
        "delete": core.delete_location,
    },
}


def notice_for(query):
    code = query.get("notice", "")
    if code in NOTICES:
        return _notice(*NOTICES[code])
    return None


def _ref(value):
    if value in (None, ""):
        return None
    if value == "none":
        return "none"
    try:
        return int(value)
    except (TypeError, ValueError):
        bottle.abort(400, "Invalid filter value.")


def _with_notice(path, code):
    sep = "&" if "?" in path else "?"
    return f"{path}{sep}notice={code}"


def _local_path(value):
    parsed = urlparse(value or "")
    if (parsed.scheme or parsed.netloc or "\\" in parsed.path
            or not parsed.path.startswith("/") or parsed.path.startswith("//")):
        return "/"
    return parsed.path + (f"?{parsed.query}" if parsed.query else "")


def _current_url():
    try:
        path = bottle.request.path
        pairs = [(k, v) for k, v in bottle.request.query.decode().allitems() if k != "notice"]
        qs = urlencode(pairs)
        return path + (f"?{qs}" if qs else "")
    except RuntimeError:
        return "/"


def _part(con, pid):
    try:
        return core.get_component(con, pid)
    except core.NotFound:
        raise NotFound(f"part {pid}")


def _part_data(form):
    return {
        "name": form.get("name") or "",
        "category_id": form.get("category") or "",
        "location_id": form.get("location") or "",
        "quantity": form.get("quantity") or "",
        "value": form.get("value") or "",
        "package": form.get("package") or "",
        "notes": form.get("notes") or "",
        "datasheet_url": form.get("datasheet_url") or "",
    }


def _form_ref(value):
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        raise core.ValidationError("Invalid selection.", "form")


def _part_data_from_row(part):
    return {k: (part[k] if part[k] is not None else "") for k in PART_FIELDS}


def _part_kw(con, part, data, errors, notice, snapshot=None):
    return dict(
        part=part,
        edit_snapshot=_edit_snapshot("part", part, PART_FIELDS) if part and snapshot is None else snapshot,
        data=data,
        errors=errors or {},
        notice=notice,
        categories=[dict(r) for r in core.list_categories(con)],
        locations=[dict(r) for r in core.list_locations(con)],
        action=f"/parts/{part['id']}" if part else "/parts/new",
        back_url="/parts/",
        back_label="Back to parts",
    )


def _part_result(con, render, pid, data, errors, notice, htmx, snapshot=None):
    if errors:
        kw = _part_kw(con, _part(con, pid), data, errors, notice, snapshot)
        if htmx:
            return Result(200, render("_part_form.html", **kw)
                          + render("_notice_oob.html", notice=notice))
        return Result(200, render("part_form.html", **kw))
    target = f"/parts/{pid}?notice=part-saved"
    return Result(200 if htmx else 303, "", {"HX-Redirect" if htmx else "Location": target})


def _part_new_result(con, render, data, errors, notice, htmx):
    kw = _part_kw(con, None, data, errors, notice)
    if htmx:
        return Result(200, render("_part_form.html", **kw) + render("_notice_oob.html", notice=notice))
    return Result(200, render("part_new.html", **kw))


# --- pages -----------------------------------------------------------------

def page_parts(con, render, q="", category=None, location=None, stock="", notice=None):
    rows = [dict(r) for r in core.list_components(con, search=q or None, category=category,
                                                   location=location, stock=stock or None, limit=PAGE_LIMIT + 1)]
    truncated = len(rows) > PAGE_LIMIT
    rows = rows[:PAGE_LIMIT]
    return Result(200, render(
        "parts_list.html", parts=rows, truncated=truncated, q=q, category=category,
        location=location, stock=stock, categories=[dict(r) for r in core.list_categories(con)],
        locations=[dict(r) for r in core.list_locations(con)],
        has_filters=bool(q or category is not None or location is not None or stock),
        return_to=_current_url(), notice=notice,
    ))


def page_part(con, render, pid, notice=None):
    part = _part(con, pid)
    return Result(200, render("part_form.html", **_part_kw(con, part, _part_data_from_row(part), None, notice)))


def page_part_new(con, render, category=None, location=None):
    data = {"name": "", "category_id": category or "", "location_id": location or "",
            "value": "", "package": "", "notes": "", "datasheet_url": ""}
    return Result(200, render("part_new.html", **_part_kw(con, None, data, None, None)))


def _named_row(con, spec, rid):
    try:
        return spec["get"](con, rid)
    except core.NotFound:
        raise NotFound(f"{spec['noun']} {rid}")


def _named_kw(con, spec, row, data, errors, notice, snapshot=None):
    rows = [dict(r) for r in core.list_components(con, **{spec["filter"]: row["id"]},
                                                  limit=PAGE_LIMIT + 1)]
    truncated = len(rows) > PAGE_LIMIT
    rows = rows[:PAGE_LIMIT]
    return dict(
        spec=spec, row=row, data=data, errors=errors or {}, notice=notice,
        edit_snapshot=_edit_snapshot(spec["noun"], row, NAMED_FIELDS) if snapshot is None else snapshot,
        parts=rows, truncated=truncated, return_to=f"/{spec['plural']}/{row['id']}",
        empty_message=spec["empty"], action=f"/{spec['plural']}/{row['id']}",
        target=f"#{spec['noun']}-form", back_url=f"/{spec['plural']}/",
        back_label=f"Back to {spec['plural']}",
    )


def _named_new_kw(spec, data, errors, notice):
    return dict(
        spec=spec, data=data, errors=errors or {}, notice=notice,
        action=f"/{spec['plural']}/new", target=f"#{spec['noun']}-form",
        back_url=f"/{spec['plural']}/", back_label=f"Back to {spec['plural']}",
    )


def page_named_list(kind, con, render, notice=None):
    spec = NAMED[kind]
    return Result(200, render("named_list.html", spec=spec,
                              rows=[dict(r) for r in spec["list"](con)], notice=notice))


def page_named(kind, con, render, rid, notice=None):
    spec = NAMED[kind]
    row = _named_row(con, spec, rid)
    data = {"name": row["name"], "notes": row["notes"] or ""}
    return Result(200, render("named_form.html",
                              **_named_kw(con, spec, row, data, None, notice)))


def page_named_new(kind, con, render):
    spec = NAMED[kind]
    return Result(200, render("named_new.html",
                              **_named_new_kw(spec, {"name": "", "notes": ""}, None, None)))


def _named_result(kind, con, render, rid, data, errors, notice, htmx, snapshot=None):
    spec = NAMED[kind]
    if errors:
        kw = _named_kw(con, spec, _named_row(con, spec, rid), data, errors, notice, snapshot)
        if htmx:
            return Result(200, render("_named_form.html", **kw)
                          + render("_notice_oob.html", notice=notice))
        return Result(200, render("named_form.html", **kw))
    target = f"/{spec['plural']}/{rid}?notice={spec['noun']}-saved"
    return Result(200 if htmx else 303, "", {"HX-Redirect" if htmx else "Location": target})


def _named_new_result(kind, render, data, errors, notice, htmx):
    spec = NAMED[kind]
    kw = _named_new_kw(spec, data, errors, notice)
    if htmx:
        return Result(200, render("_named_form.html", **kw)
                      + render("_notice_oob.html", notice=notice))
    return Result(200, render("named_new.html", **kw))


# --- part actions ----------------------------------------------------------

def act_part_create(con, render, form, htmx):
    data = _part_data(form)
    try:
        pid = core.create_component(
            con, data["name"], category=_form_ref(data["category_id"]), location=_form_ref(data["location_id"]),
            quantity=form.get("quantity") or 0, value=data["value"], package=data["package"],
            notes=data["notes"], datasheet_url=data["datasheet_url"],
        )
    except core.ValidationError as e:
        errors = {e.field or "form": str(e)}
        return _part_new_result(con, render, data, errors, _notice("error", str(e)), htmx)
    return Result(200 if htmx else 303, "", {"HX-Redirect" if htmx else "Location": f"/parts/{pid}?notice=part-created"})


def act_part_save(con, render, pid, form, htmx):
    snapshot = form.get("edit_snapshot", "")
    data = _part_data(form)
    try:
        with db.transaction(con):
            if snapshot != _edit_snapshot("part", _part(con, pid), PART_FIELDS):
                raise core.ValidationError(_STALE_EDIT, "form")
            core.update_component(con, pid, name=data["name"], category=_form_ref(data["category_id"]),
                                  location=_form_ref(data["location_id"]), value=data["value"], package=data["package"],
                                  notes=data["notes"], datasheet_url=data["datasheet_url"])
    except core.ValidationError as e:
        errors = {e.field or "form": str(e)}
        return _part_result(con, render, pid, data, errors, _notice("error", str(e)), htmx, snapshot)
    return _part_result(con, render, pid, data, None, _notice("success", "Part saved."), htmx)


def act_part_adjust(con, render, pid, form, htmx):
    _part(con, pid)
    return_to = _local_path(form.get("return_to"))
    if return_to == "/":
        return_to = "/parts/"
    message = None
    try:
        delta = int(form.get("delta") or "")
        core.adjust_quantity(con, pid, delta)
    except ValueError:
        message = "Adjustment must be a whole number."
    except core.ValidationError as e:
        message = str(e)
    if message:
        if htmx:
            part = _part(con, pid)
            return Result(200, render("_part_row.html", p=part, return_to=return_to)
                          + render("_notice_oob.html", notice=_notice("error", message)))
        return Result(303, "", {"Location": _with_notice(return_to, "stock-failed")})
    if htmx:
        part = _part(con, pid)
        stock = parse_qs(urlparse(return_to).query).get("stock", [""])[0]
        if (stock == "out" and part["quantity"] > 0) or (stock == "in" and part["quantity"] == 0):
            return Result(200, "", {"HX-Refresh": "true"})
        return Result(200, render("_part_row.html", p=part, return_to=return_to)
                      + render("_notice_oob.html", notice=_notice("success", "Stock updated.")))
    return Result(303, "", {"Location": _with_notice(return_to, "stock-adjusted")})


def act_part_delete(con, render, pid, htmx):
    part = _part(con, pid)
    try:
        core.delete_component(con, pid)
    except core.ValidationError as e:
        kw = _part_kw(con, part, _part_data_from_row(part), {}, _notice("error", str(e)))
        return Result(409, render("part_form.html", **kw))
    return Result(200 if htmx else 303, "", {"HX-Redirect" if htmx else "Location": "/parts/?notice=part-deleted"})


# --- category and location actions -----------------------------------------

def act_named_create(kind, con, render, form, htmx):
    spec = NAMED[kind]
    data = {"name": form.get("name") or "", "notes": form.get("notes") or ""}
    try:
        rid = spec["create"](con, data["name"], notes=data["notes"])
    except core.ValidationError as e:
        errors = {e.field or "form": str(e)}
        return _named_new_result(kind, render, data, errors, _notice("error", str(e)), htmx)
    target = f"/{spec['plural']}/{rid}?notice={spec['noun']}-created"
    return Result(200 if htmx else 303, "", {"HX-Redirect" if htmx else "Location": target})


def act_named_save(kind, con, render, rid, form, htmx):
    spec = NAMED[kind]
    snapshot = form.get("edit_snapshot", "")
    data = {"name": form.get("name") or "", "notes": form.get("notes") or ""}
    try:
        with db.transaction(con):
            if snapshot != _edit_snapshot(spec["noun"], _named_row(con, spec, rid), NAMED_FIELDS):
                raise core.ValidationError(_STALE_EDIT, "form")
            spec["update"](con, rid, name=data["name"], notes=data["notes"])
    except core.ValidationError as e:
        errors = {e.field or "form": str(e)}
        return _named_result(kind, con, render, rid, data, errors, _notice("error", str(e)), htmx, snapshot)
    return _named_result(kind, con, render, rid, data, None,
                         _notice("success", f"{spec['label']} saved."), htmx)


def act_named_delete(kind, con, render, rid, htmx):
    spec = NAMED[kind]
    _named_row(con, spec, rid)
    spec["delete"](con, rid)
    target = f"/{spec['plural']}/?notice={spec['noun']}-deleted"
    return Result(200 if htmx else 303, "", {"HX-Redirect" if htmx else "Location": target})
