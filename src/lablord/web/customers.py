from .. import core, db
from .common import NotFound, Result, _capped, _edit_snapshot, _notice, _redirect, _STALE_EDIT


def _customer(con, cid):
    row = con.execute("SELECT * FROM customers WHERE id=?", (cid,)).fetchone()
    if row is None:
        raise NotFound(f"customer {cid}")
    return dict(row)


def customers_from_query(con, render, query, partial=False):
    notice = _notice("success", "Saved.") if query.get("saved") else None
    return page_customers(con, render, query.get("q", ""), notice, partial=partial)


def page_customers(con, render, q="", notice=None, *, partial=False):
    rows, truncated = _capped(core.list_customers(con, q or None, limit=501))
    template = "_customers_results.html" if partial else "customers_list.html"
    return Result(200, render(template, customers=rows, q=q, notice=notice, truncated=truncated))


def page_customer_new(con, render):
    return Result(200, render("customer_form.html", customer=None, data={}, errors={}, notice=None, tickets=[]))


def _customer_repairs(con, cid):
    # Keep the capped display and the complete confirmation scope on one read snapshot.
    with db.transaction(con, immediate=False):
        customer = _customer(con, cid)
        tickets, truncated = _capped(core.list_tickets(con, customer_id=cid, limit=501))
        cascade_count, cascade_snapshot, photo_count = core.customer_delete_scope(con, cid, None if truncated else tickets)
    return dict(customer=customer, tickets=tickets, truncated=truncated,
                cascade_count=cascade_count, cascade_snapshot=cascade_snapshot, photo_count=photo_count,
                delete_store=db.store_generation(con))


def page_customer(con, render, cid, notice=None, *, cascade_notice=None):
    repairs = _customer_repairs(con, cid)
    data = {k: repairs["customer"][k] for k in core.CUSTOMER_FIELDS}
    return Result(200, render("customer_form.html", data=data, errors={}, notice=notice,
                              edit_snapshot=_edit_snapshot("customer", repairs["customer"], core.CUSTOMER_FIELDS),
                              cascade_notice=cascade_notice, **repairs))


def act_customer_create(con, render, form, htmx):
    name = (form.get("name") or "").strip()
    if not name:
        if htmx:
            return Result(200, render("_customer_form.html", customer=None, data=form, errors={"name": "Name is required."})
                          + render("_notice_oob.html", notice=_notice("error", "Name is required.")))
        return Result(200, render("customer_form.html", customer=None, data=form, errors={"name": "Name is required."},
                                  notice=_notice("error", "Name is required."), tickets=[]))
    fields = {k: form.get(k) for k in core.CUSTOMER_FIELDS if k != "name"}
    cid = core.add_customer(con, name, **fields)
    return _redirect(f"/customers/{cid}?saved=1", htmx)


def act_customer_save(con, render, cid, form, htmx):
    snapshot = form.get("edit_snapshot", "")
    name = (form.get("name") or "").strip()
    with db.transaction(con):
        customer = _customer(con, cid)
        if snapshot != _edit_snapshot("customer", customer, core.CUSTOMER_FIELDS):
            errors = {"form": _STALE_EDIT}
        elif not name:
            errors = {"name": "Name is required."}
        else:
            fields = {k: form[k] for k in core.CUSTOMER_FIELDS if k != "name" and k in form}
            core.edit_customer(con, cid, name=name, **fields)
            return _redirect(f"/customers/{cid}?saved=1", htmx)
    notice = _notice("error", next(iter(errors.values())))
    kw = dict(data=form, errors=errors, edit_snapshot=snapshot)
    if htmx:
        return Result(200, render("_customer_form.html", customer=customer, **kw)
                      + render("_notice_oob.html", notice=notice))
    return Result(200, render("customer_form.html", notice=notice, **kw, **_customer_repairs(con, cid)))


def act_customer_delete(con, render, cid, cascade, htmx, expected_cascade=None):
    _customer(con, cid)
    try:
        core.delete_customer(con, cid, cascade=cascade, expected_cascade=expected_cascade)
    except core.RuleError as error:
        notice = _notice("error", str(error))
        if htmx:
            return Result(200, render("_customer_repairs.html", cascade_notice=notice, **_customer_repairs(con, cid)))
        return page_customer(con, render, cid, cascade_notice=notice)
    return _redirect("/customers/", htmx)
