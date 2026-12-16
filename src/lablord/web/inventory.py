from urllib.parse import parse_qs, urlencode, urlparse

import bottle

from .. import db, inventory as core
from .common import Result, _notice, _redirect, _edit_snapshot, _STALE_EDIT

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
        "empty": "No parts in this category yet.",
        "unlink": "uncategorized",
        "get": core.get_category,
        "delete_scope": core.category_delete_scope,
        "list": core.list_categories,
        "create": core.create_category,
        "update": core.update_category,
        "delete": core.delete_category,
    },
    "locations": {
        "label": "Location",
        "noun": "location",
        "plural": "locations",
        "empty": "No parts in this location yet.",
        "unlink": "unplaced",
        "get": core.get_location,
        "delete_scope": core.location_delete_scope,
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
    try:
        parsed = urlparse(value or "")
    except ValueError:
        return "/"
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


def _part_data(form):
    return {key: form.get(key.removesuffix("_id"), "") for key in (*PART_FIELDS, "quantity")}


def _form_ref(value):
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        raise core.ValidationError("Invalid selection.", "form")


def _part_fields(data):
    return dict(name=data["name"], category=_form_ref(data["category_id"]), location=_form_ref(data["location_id"]),
                value=data["value"], package=data["package"], notes=data["notes"], datasheet_url=data["datasheet_url"])


def _part_kw(con, part, data=None, errors=None, notice=None, snapshot=None, *, htmx=False):
    return dict(
        part=part,
        delete_store=db.store_generation(con) if part and not htmx else None,
        edit_snapshot=_edit_snapshot("part", part, PART_FIELDS) if part and snapshot is None else snapshot,
        data=data if data is not None else {k: part[k] or "" for k in PART_FIELDS},
        saved={k.removesuffix("_id"): part[k] for k in PART_FIELDS} if part and errors else None,
        errors=errors or {},
        notice=notice,
        categories=core.list_categories(con),
        locations=core.list_locations(con),
        action=f"/parts/{part['id']}" if part else "/parts/new",
        back_url="/parts/",
        back_label="Back to parts",
    )


def _form_error(render, htmx, name, kw):
    if htmx:
        return Result(200, render(f"_{name}_form.html", **kw) + render("_notice_oob.html", notice=kw["notice"]))
    page = "form" if kw.get("part") or kw.get("row") else "new"
    return Result(200, render(f"{name}_{page}.html", **kw))


# --- pages -----------------------------------------------------------------

def parts_from_query(con, render, q, partial=False):
    category = _ref(q.get("category"))
    location = _ref(q.get("location"))
    stock = q.get("stock", "")
    if stock not in ("", "in", "out"):
        bottle.abort(400, "Invalid stock filter.")
    return page_parts(con, render, q.get("q", "").strip(), category, location, stock, notice_for(q), partial=partial)


def page_parts(con, render, q="", category=None, location=None, stock="", notice=None, *, partial=False):
    rows = core.list_components(con, search=q, category=category, location=location, stock=stock, limit=PAGE_LIMIT + 1)
    results = dict(parts=rows[:PAGE_LIMIT], truncated=len(rows) > PAGE_LIMIT, return_to=_current_url(),
                   has_filters=bool(q or category is not None or location is not None or stock))
    if partial:
        return Result(200, render("_parts_results.html", **results))
    return Result(200, render("parts_list.html", **results, q=q, category=category, location=location, stock=stock,
                              categories=core.list_categories(con), locations=core.list_locations(con), notice=notice))


def page_part(con, render, pid, notice=None):
    with db.transaction(con, immediate=False):
        part, revision = core.component_delete_scope(con, pid)
        kw = _part_kw(con, part, notice=notice)
    return Result(200, render("part_form.html", delete_snapshot=revision, **kw))


def page_part_new(con, render, category=None, location=None):
    data = _part_data({"category": category or "", "location": location or ""})
    return Result(200, render("part_new.html", **_part_kw(con, None, data)))


def _named_kw(con, spec, rid, data, errors, notice, snapshot=None):
    with db.transaction(con, immediate=False):
        row, delete_snapshot = spec["delete_scope"](con, rid)
        rows = core.list_components(con, **{spec["noun"]: rid}, limit=PAGE_LIMIT + 1)
    if data is None:
        data = {"name": row["name"], "notes": row["notes"] or ""}
    kw = _named_form(spec, data, errors, notice, row, snapshot)
    return dict(kw, delete_store=db.store_generation(con), delete_snapshot=delete_snapshot,
                parts=rows[:PAGE_LIMIT], truncated=len(rows) > PAGE_LIMIT,
                return_to=kw["action"], empty_message=spec["empty"])


def _named_form(spec, data, errors, notice, row=None, snapshot=None):
    if row and snapshot is None:
        snapshot = _edit_snapshot(spec["noun"], row, NAMED_FIELDS)
    return dict(
        spec=spec, row=row, data=data, errors=errors or {}, notice=notice, edit_snapshot=snapshot,
        saved={k: row[k] for k in NAMED_FIELDS} if row and errors else None,
        action=f"/{spec['plural']}/{row['id'] if row else 'new'}", target=f"#{spec['noun']}-form",
        back_url=f"/{spec['plural']}/", back_label=f"Back to {spec['plural']}",
    )


def page_named_list(con, render, kind, notice=None):
    spec = NAMED[kind]
    return Result(200, render("named_list.html", spec=spec,
                               rows=spec["list"](con), notice=notice))


def page_named(con, render, kind, rid, notice=None):
    spec = NAMED[kind]
    return Result(200, render("named_form.html",
                              **_named_kw(con, spec, rid, None, None, notice)))


def page_named_new(con, render, kind):
    spec = NAMED[kind]
    return Result(200, render("named_new.html",
                              **_named_form(spec, {"name": "", "notes": ""}, None, None)))


# --- part actions ----------------------------------------------------------

def act_part_create(con, render, form, htmx):
    data = _part_data(form)
    try:
        pid = core.create_component(con, quantity=data["quantity"] or 0, **_part_fields(data))
    except core.ValidationError as e:
        errors = {e.field or "form": str(e)}
        kw = _part_kw(con, None, data, errors, _notice("error", str(e)))
        return _form_error(render, htmx, "part", kw)
    return _redirect(f"/parts/{pid}?notice=part-created", htmx)


def act_part_save(con, render, pid, form, htmx):
    snapshot = form.get("edit_snapshot", "")
    data = _part_data(form)
    try:
        with db.transaction(con):
            part = core.get_component(con, pid)
            if snapshot != _edit_snapshot("part", part, PART_FIELDS):
                raise core.ValidationError(_STALE_EDIT, "form")
            core.update_component(con, pid, **_part_fields(data))
    except core.ValidationError as e:
        errors = {e.field or "form": str(e)}
        kw = _part_kw(con, part, data, errors, _notice("error", str(e)), snapshot, htmx=htmx)
        return _form_error(render, htmx, "part", kw)
    return _redirect(f"/parts/{pid}?notice=part-saved", htmx)


def act_part_adjust(con, render, pid, form, htmx):
    return_to = _local_path(form.get("return_to"))
    if return_to == "/":
        return_to = "/parts/"
    message = None
    try:
        core.adjust_quantity(con, pid, form.get("delta"))
    except core.ValidationError as e:
        message = str(e)
    if not htmx:
        code = "stock-failed" if message else "stock-adjusted"
        return Result(303, "", {"Location": _with_notice(return_to, code)})
    part = core.get_component(con, pid)
    if return_to == f"/parts/{pid}":
        body = render("_part_stock.html", part=part)
    else:
        stock = parse_qs(urlparse(return_to).query).get("stock", [""])[0]
        if not message and ((stock == "out" and part["quantity"] > 0) or (stock == "in" and part["quantity"] == 0)):
            return Result(200, "", {"HX-Refresh": "true"})
        body = render("_part_row.html", p=part, return_to=return_to)
    notice = _notice("error", message) if message else _notice("success", "Stock updated.")
    return Result(200, body + render("_notice_oob.html", notice=notice))


def act_part_delete(con, render, pid, form, htmx):
    try:
        core.delete_component(con, pid, expected_revision=form.get("delete_snapshot", ""))
    except core.ValidationError as e:
        result = page_part(con, render, pid, _notice("error", str(e)))
        result.status = 409
        return result
    return _redirect("/parts/?notice=part-deleted", htmx)


# --- category and location actions -----------------------------------------

def act_named_create(con, render, kind, form, htmx):
    spec = NAMED[kind]
    data = {"name": form.get("name") or "", "notes": form.get("notes") or ""}
    try:
        rid = spec["create"](con, data["name"], notes=data["notes"])
    except core.ValidationError as e:
        errors = {e.field or "form": str(e)}
        kw = _named_form(spec, data, errors, _notice("error", str(e)))
        return _form_error(render, htmx, "named", kw)
    return _redirect(f"/{kind}/{rid}?notice={spec['noun']}-created", htmx)


def act_named_save(con, render, kind, rid, form, htmx):
    spec = NAMED[kind]
    snapshot = form.get("edit_snapshot", "")
    data = {"name": form.get("name") or "", "notes": form.get("notes") or ""}
    try:
        with db.transaction(con):
            row = spec["get"](con, rid)
            if snapshot != _edit_snapshot(spec["noun"], row, NAMED_FIELDS):
                raise core.ValidationError(_STALE_EDIT, "form")
            spec["update"](con, rid, name=data["name"], notes=data["notes"])
    except core.ValidationError as e:
        errors = {e.field or "form": str(e)}
        notice = _notice("error", str(e))
        kw = (_named_form(spec, data, errors, notice, row, snapshot) if htmx else
              _named_kw(con, spec, rid, data, errors, notice, snapshot))
        return _form_error(render, htmx, "named", kw)
    return _redirect(f"/{kind}/{rid}?notice={spec['noun']}-saved", htmx)


def act_named_delete(con, render, kind, rid, form, htmx):
    spec = NAMED[kind]
    try:
        spec["delete"](con, rid, expected=form.get("delete_snapshot", ""))
    except core.ValidationError as e:
        kw = _named_kw(con, spec, rid, None, None, _notice("error", str(e)))
        return Result(409, render("named_form.html", **kw))
    return _redirect(f"/{kind}/?notice={spec['noun']}-deleted", htmx)
