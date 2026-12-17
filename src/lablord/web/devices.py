"""Authenticated browse and intake views for the local device catalogue."""

from .. import core, db, devices
from .common import NotFound, Result


def catalogue_page(con, render, query, partial=False):
    q = query.get("q", "")[:500]
    kind = query.get("device_type", "")
    brand = query.get("brand", "")
    choices = {}
    with db.transaction(con, immediate=False):
        models = devices.catalogue(con, q, kind, brand)
        if not partial:
            pairs = con.execute("""
                SELECT DISTINCT t.name, b.name FROM device_models m
                LEFT JOIN device_types t ON t.id=m.type_id LEFT JOIN device_brands b ON b.id=m.brand_id
                WHERE m.archived=0
                ORDER BY t.name_key, b.name_key""")
            brands = set()
            for name, make in pairs:
                if make:
                    brands.add(make)
                if name:
                    branch = choices.setdefault(name, [])
                    if make:
                        branch.append(make)
            choices[""] = sorted(brands, key=db.fold)
    template = "_devices_results.html" if partial else "devices.html"
    return Result(200, render(template, models=models, q=q, kind=kind, brand=brand, choices=choices, partial=partial))


def model_page(con, render, mid):
    with db.transaction(con, immediate=False):
        model = devices.get_model(con, mid)
        if not model:
            raise NotFound("device")
        tickets = core.list_tickets(con, model_id=mid)
    return Result(200, render("device.html", model=model, tickets=tickets))
