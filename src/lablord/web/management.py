"""Private catalogue editor. Only a reviewed, store-bound POST can write."""
import hmac

from .. import core, devices, management
from .common import Result, _int_or_none, _notice, _redirect


URL = "/devices/manage"


def page(con, render, query, *, selected=None, form=None, error=None, status=200):
    form = form or {}
    archived = query.get("archived") == "1" or form.get("action") == "restore"
    rows = devices.catalogue(con, include_archived=True)
    models = [m for m in rows if bool(m["archived"]) == archived]
    categories = sorted({m["device_type"] for m in models if m["device_type"]}, key=devices.key)
    notice = _notice("error", error) if error else None
    if query.get("saved") and not error:
        notice = _notice("success", "Catalogue updated. Changes are in History.")
    if selected is None:
        selected = {_int_or_none(query.get("model"))}
    return Result(status, render("manage_devices.html", models=models, archived=archived, categories=categories,
                                 selected=selected, form=form, actions=management.ACTIONS, notice=notice))


def submit(con, render, form, htmx, *, confirm, secret, store):
    action = form.get("action")
    ids = sorted((_int_or_none(k[5:]) or 0) for k, v in form.items() if k.startswith("pick_") and v == "1")
    value = form.get("target" if action == "merge" else "name", "")
    if action in ("archive", "restore"):
        value = ""

    def sign(revision):
        return hmac.digest(secret, f"{store}:{revision}".encode(), "sha256").hex()

    try:
        if confirm:
            revision = form.get("revision", "")
            if not hmac.compare_digest(sign(revision).encode(), form.get("proof", "").encode()):
                raise core.RuleError("Confirmation missing or expired. Preview the changes again.")
            management.apply(con, action, ids, value, expected=revision, source="web")
            return _redirect(URL + "?saved=1", htmx)
        plan = management.preview(con, action, ids, value)
    except core.RuleError as error:
        return page(con, render, {}, selected=set(ids), form=form, error=f"Nothing saved. {error}",
                    status=409 if confirm else 400)
    return Result(body=render("review_devices.html", plan=plan, action=action, title=management.ACTIONS[action],
                              ids=ids, value=value, proof=sign(plan["revision"])))
