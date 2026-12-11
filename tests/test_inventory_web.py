import io
import re
import tempfile
import unittest
from pathlib import Path
from urllib.parse import quote, urlencode

from lablord import core as repair_core
from lablord import db, seed
from lablord import inventory as core
from lablord.web import app as web


class Client:
    def __init__(self, application, root=None):
        self.application = application
        self.cookie = self.csrf = ""
        if root:
            from lablord import operator
            if not (Path(root) / operator.FILENAME).exists():
                operator.save(root, "desk", "synthetic test password")
            self.login()

    def login(self):
        _, headers, body = self.get("/login")
        self.cookie = headers["set-cookie"].split(";")[0]
        token = re.search(r'name="_csrf" value="([^"]+)"', body)[1]
        status, headers, _ = self.post("/login", {"username": "desk", "password": "synthetic test password", "_csrf": token})
        assert status == 303, status
        self.cookie = headers["set-cookie"].split(";")[0]
        self.csrf = self.get("/session")[2]

    def request(self, method, path, data=None, headers=None, host="127.0.0.1:8001", raw_body=None):
        path, _, qs = path.partition("?")
        body = raw_body if raw_body is not None else (urlencode(data or {}).encode() if method == "POST" else b"")
        env = {
            "REQUEST_METHOD": method,
            "PATH_INFO": path,
            "QUERY_STRING": qs,
            "SERVER_NAME": "127.0.0.1",
            "SERVER_PORT": "8001",
            "SERVER_PROTOCOL": "HTTP/1.1",
            "wsgi.version": (1, 0),
            "wsgi.url_scheme": "http",
            "wsgi.input": io.BytesIO(body),
            "wsgi.errors": io.StringIO(),
            "wsgi.multithread": False,
            "wsgi.multiprocess": False,
            "wsgi.run_once": False,
            "CONTENT_LENGTH": str(len(body)),
            "CONTENT_TYPE": "application/x-www-form-urlencoded",
            "HTTP_HOST": host,
        }
        env["HTTP_COOKIE"] = self.cookie
        if method == "POST" and self.csrf and path != "/login":
            env["HTTP_X_CSRF_TOKEN"] = self.csrf
        for key, value in (headers or {}).items():
            env["HTTP_" + key.upper().replace("-", "_")] = value
        captured = {}

        def start_response(status, response_headers, exc_info=None):
            captured["status"] = int(status.split()[0])
            captured["headers"] = {k.lower(): v for k, v in response_headers}

        iterator = self.application(env, start_response)
        try:
            raw = b"".join(iterator)
        finally:
            close = getattr(iterator, "close", None)
            if close:
                close()
        ctype = captured["headers"].get("content-type", "")
        encoding = "utf-8" if "text/" in ctype or "json" in ctype else "latin-1"
        return captured["status"], captured["headers"], raw.decode(encoding)

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, data=None, **kw):
        return self.request("POST", path, data=data, **kw)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.con = db.connect(self.tmp.name)
        seed.seed(self.con)
        self.app = web.create_app(self.tmp.name)
        self.client = Client(self.app, self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.con.close)

    def get(self, path, **kw):
        return self.client.get(path, **kw)

    def post(self, path, data=None, **kw):
        return self.client.post(path, data=data, **kw)

    def edit_snapshot(self, path):
        return dict(re.findall(r'name="(edit_snapshot)" value="([^"]*)"', self.get(path)[2]))

    def delete_snapshot(self, path):
        return dict(re.findall(r'name="(delete_snapshot|delete_generation)" value="([^"]*)"', self.get(path)[2]))


class StaleEdits(Base):
    def test_stale_forms_keep_draft_without_overwriting_newer_values(self):
        cases = (
            ("/customers/1", repair_core.edit_customer, repair_core.get_customer,
             {"name": "Ada Lovelace", "phone": "555-0101"}, "phone", "555-0200"),
            ("/parts/1", core.update_component, core.get_component,
             {"name": "10 kΩ resistor", "category": "1", "location": "1", "value": "10 kΩ"},
             "value", "12 kΩ"),
            ("/categories/1", core.update_category, core.get_category,
             {"name": "Resistors"}, "name", "Resistors and trimmers"),
            ("/locations/1", core.update_location, core.get_location,
             {"name": "Drawer A1"}, "name", "Top drawer"),
        )
        for path, edit, get, fields, key, new_value in cases:
            for headers in ({}, {"HX-Request": "true"}):
                with self.subTest(path=path, htmx=bool(headers)):
                    edit(self.con, 1, **{key: fields[key]})
                    form = {**fields, **self.edit_snapshot(path), "notes": "Unsaved notes draft"}
                    edit(self.con, 1, **{key: new_value})
                    status, _, body = self.post(path, form, headers=headers)
                    self.assertEqual(get(self.con, 1)[key], new_value)
                    self.assertEqual(status, 200)
                    self.assertIn("Your draft was not saved", body)
                    self.assertIn("Unsaved notes draft", body)
                    retry = dict(re.findall(r'name="(edit_snapshot)" value="([^"]*)"', body))
                    self.assertEqual(retry, {"edit_snapshot": form["edit_snapshot"]})
                    self.post(path, {**form, **retry}, headers=headers)
                    self.assertEqual(get(self.con, 1)[key], new_value)

    def test_part_form_can_save_after_stock_only_change(self):
        path = "/parts/1"
        form = {**self.edit_snapshot(path), "name": "Updated resistor", "category": "1", "location": "1"}
        balance = core.adjust_quantity(self.con, 1, 5)
        self.assertEqual(self.post(path, form)[0], 303)
        part = core.get_component(self.con, 1)
        self.assertEqual((part["name"], part["quantity"]), ("Updated resistor", balance))

    def test_part_conflict_keeps_removed_category_and_location_in_draft(self):
        path = "/parts/1"
        form = {**self.edit_snapshot(path), "name": "Draft resistor", "category": "1", "location": "1"}
        core.delete_category(self.con, 1)
        core.delete_location(self.con, 1)
        for headers in ({}, {"HX-Request": "true"}):
            with self.subTest(htmx=bool(headers)):
                status, _, body = self.post(path, form, headers=headers)
                self.assertEqual(status, 200)
                self.assertIn("Your draft was not saved", body)
                self.assertIn('<option value="1" selected>Unavailable category (#1)</option>', body)
                self.assertIn('<option value="1" selected>Unavailable location (#1)</option>', body)
        part = core.get_component(self.con, 1)
        self.assertEqual((part["name"], part["category_id"], part["location_id"]), ("10 kΩ resistor", None, None))


class Guards(unittest.TestCase):
    def test_host(self):
        self.assertIsNotNone(web.check_request("GET", "evil.example", None, None))
        self.assertIsNone(web.check_request("GET", "127.0.0.1:8001", None, None))
        self.assertIsNone(web.check_request("GET", "localhost:8001", None, None))
        self.assertIsNone(web.check_request("GET", "LOCALHOST:8001", None, None))
        self.assertIsNone(web.check_request("GET", "[::1]:8001", None, None))
        self.assertIsNone(web.check_request("GET", "::1", None, None))
        self.assertIsNotNone(web.check_request("GET", "[::1]:8001.evil", None, None))
        self.assertIsNotNone(web.check_request("GET", "127.0.0.1:abc", None, None))
        self.assertIsNotNone(web.check_request("GET", "localhost:", None, None))

    def test_post_origin_and_fetch_site(self):
        self.assertIsNotNone(web.check_request("POST", "127.0.0.1:8001", "http://evil.example", None))
        self.assertIsNotNone(web.check_request("POST", "127.0.0.1:8001", None, "cross-site"))
        self.assertIsNone(web.check_request("POST", "127.0.0.1:8001", "http://127.0.0.1:8001", "same-origin"))

    def test_bad_host_rejected_over_http(self):
        app = web.create_app(tempfile.mkdtemp())
        status, _, _ = Client(app).get("/", host="evil.example")
        self.assertEqual(status, 403)

    def test_cross_site_post_rejected_over_http(self):
        tmp = tempfile.mkdtemp()
        app = web.create_app(tmp)
        status, _, _ = Client(app).post("/parts/new", {"name": "x"}, headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(status, 403)


class Pages(Base):
    def test_rejected_inventory_forms_keep_notes(self):
        for area, noun in (("parts", "part"), ("categories", "category"), ("locations", "location")):
            with self.subTest(area=area):
                _, _, body = self.post(f"/{area}/new", {"name": "", "notes": "\nDraft"},
                                       headers={"HX-Request": "true"})
                self.assertIn(f'hx-target="#{noun}-form"', body)
                notes, = re.findall(r'<textarea[^>]* name="notes"[^>]*>(.*?)</textarea>', body, re.S)
                self.assertEqual(notes.removeprefix("\n"), "\nDraft")

    def test_inventory_navigation(self):
        for area in ("parts", "categories", "locations"):
            for suffix in ("", "new", "1"):
                with self.subTest(area=area, suffix=suffix):
                    status, _, body = self.get(f"/{area}/{suffix}")
                    self.assertEqual(status, 200)
                    navs = re.findall(r'<nav[^>]*>(.*?)</nav>', body, re.S)
                    self.assertEqual(len(navs), 2)
                    self.assertEqual(re.findall(r'href="(/[^"]+)"', navs[0]),
                                     ["/customers/", "/tickets/", "/parts/"])
                    self.assertIn('aria-current="page">Inventory</a>', navs[0])
                    self.assertIn(f'aria-current="page">{area.capitalize()}</a>', navs[1])

    def test_live_filters_share_a_latest_request_scope(self):
        for path in ("/parts/", "/tickets/", "/customers/"):
            with self.subTest(path=path):
                _, _, body = self.get(path)
                form, = re.findall(r'<form[^>]*role="search"[^>]*>', body)
                self.assertIn('hx-sync="closest form:replace"', form)

    def test_home_lists_parts_and_search(self):
        status, _, body = self.get("/parts/")
        self.assertEqual(status, 200)
        self.assertIn("Find parts", body)
        self.assertEqual(body.count('<tr id="part-'), 28)
        self.assertIn("Parts <span class=\"ms-muted\">(28)</span>", body)

        status, _, body = self.get("/parts/?q=100+nf")
        self.assertEqual(status, 200)
        self.assertIn("100 nF ceramic capacitor", body)
        self.assertEqual(body.count('<tr id="part-'), 1)

    def test_filters_and_clear(self):
        _, _, body = self.get("/parts/?category=none")
        self.assertIn("Uncategorized probe tip", body)
        self.assertEqual(body.count('<tr id="part-'), 1)
        self.assertIn("Clear", body)

        _, _, body = self.get("/parts/?location=none")
        self.assertIn("Spare enclosure", body)
        self.assertEqual(body.count('<tr id="part-'), 1)

        _, _, body = self.get("/parts/?stock=out")
        self.assertEqual(body.count('<tr id="part-'), 3)

    def test_empty_search_state(self):
        _, _, body = self.get("/parts/?q=zzzzz")
        self.assertIn("No parts match", body)
        self.assertIn("Clear filters", body)

    def test_part_detail_and_links(self):
        status, _, body = self.get("/parts/4")
        self.assertEqual(status, 200)
        self.assertIn("1 MΩ resistor", body)
        self.assertIn("out of stock", body)
        status, _, body = self.get("/parts/1")
        self.assertEqual(status, 200)
        self.assertIn("10 kΩ resistor", body)
        self.assertIn("Delete part", body)
        self.assertIn("/categories/1", body)
        self.assertIn("/locations/1", body)

    def test_part_new_page(self):
        status, _, body = self.get("/parts/new")
        self.assertEqual(status, 200)
        self.assertIn("New part", body)
        self.assertIn("Initial quantity", body)
        _, _, body = self.get("/parts/new?category=1&location=2")
        self.assertIn('value="1" selected', body)

    def test_categories_and_locations_pages(self):
        status, _, body = self.get("/categories/")
        self.assertEqual(status, 200)
        self.assertEqual(body.count('class="ms-row-link"'), 7)
        status, _, body = self.get("/categories/1")
        self.assertEqual(status, 200)
        self.assertIn("5 part(s) will become uncategorized", body)
        self.assertEqual(body.count('<tr id="part-'), 5)

        status, _, body = self.get("/locations/")
        self.assertEqual(status, 200)
        self.assertEqual(body.count('class="ms-row-link"'), 6)
        status, _, body = self.get("/locations/1")
        self.assertIn("3 part(s) will become unplaced", body)

    def test_not_found(self):
        status, headers, body = self.get("/parts/999")
        self.assertEqual(status, 404)
        self.assertIn("<html", body.lower())
        self.assertIn("Not found", body)
        self.assertIn('href="/categories/"', body)
        self.assertEqual(headers["x-frame-options"], "DENY")

    def test_unknown_route_is_full_page(self):
        status, _, body = self.get("/nope")
        self.assertEqual(status, 404)
        self.assertIn("<html", body.lower())
        self.assertIn("Not found", body)

    def test_huge_ids_do_not_crash(self):
        status, _, _ = self.get("/parts/999999999999999999999999")
        self.assertEqual(status, 404)
        status, _, _ = self.get("/categories/999999999999999999999999")
        self.assertEqual(status, 404)
        status, _, _ = self.get("/parts/?category=999999999999999999999999")
        self.assertEqual(status, 400)

    def test_wrong_method_is_full_page(self):
        status, _, body = self.post("/")
        self.assertEqual(status, 405)
        self.assertIn("Method not allowed", body)

    def test_security_headers(self):
        _, headers, _ = self.get("/")
        self.assertEqual(headers["x-frame-options"], "DENY")
        self.assertEqual(headers["content-security-policy"], "frame-ancestors 'none'")

    def test_invalid_filter_is_400(self):
        status, _, body = self.get("/parts/?category=abc")
        self.assertEqual(status, 400)
        self.assertIn("Bad request", body)
        self.assertIn("Invalid filter value.", body)
        status, _, body = self.get("/parts/?stock=low")
        self.assertEqual(status, 400)
        self.assertIn("Invalid stock filter.", body)

    def test_bad_encoding_is_400(self):
        status, _, body = self.get("/parts/?q=%FF")
        self.assertEqual(status, 400)
        self.assertIn("Invalid character encoding.", body)
        status, _, body = self.post("/parts/new", raw_body=b"name=%FF&quantity=1")
        self.assertEqual(status, 400)
        self.assertIn("Invalid character encoding.", body)

    def test_too_long_search_is_400(self):
        status, _, body = self.get("/parts/?q=" + "x" * 501)
        self.assertEqual(status, 400)
        self.assertIn("Search is too long", body)

    def test_static_assets(self):
        _, _, body = self.get("/")
        self.assertEqual(re.findall(r'<link rel="stylesheet" href="([^"]+)"', body), ["/static/style.css"])
        self.assertNotIn("<style>", body)
        for path in ("/static/style.css", "/static/htmx.min.js",
                     "/static/favicon.svg", "/static/fonts/InterVariable.woff2"):
            status, _, _ = self.get(path)
            self.assertEqual(status, 200, path)

    def test_white_only(self):
        _, _, body = self.get("/")
        _, _, css = self.get("/static/style.css")
        self.assertIn("color-scheme: light;", css)
        self.assertNotIn("prefers-color-scheme: dark", css)
        self.assertNotIn("prefers-color-scheme: dark", body)
        self.assertNotIn("theme", body.lower())

    def test_html_escaped(self):
        core.create_component(self.con, "<script>alert(1)</script>")
        _, _, body = self.get("/parts/")
        self.assertNotIn("<script>alert(1)</script>", body)
        self.assertIn("&lt;script&gt;", body)

    def test_unicode_form_and_search(self):
        status, headers, _ = self.post("/parts/new", {
            "name": "10 µF capacitor Ω", "quantity": "4", "value": "10 µF", "notes": "Ω ok",
        })
        self.assertEqual(status, 303)
        pid = int(headers["location"].split("/")[2].split("?")[0])
        part = core.get_component(self.con, pid)
        self.assertEqual(part["name"], "10 µF capacitor Ω")
        self.assertEqual(part["notes"], "Ω ok")
        _, _, body = self.get("/parts/?q=" + quote("µF"))
        self.assertIn("10 µF capacitor Ω", body)
        self.assertEqual(body.count('<tr id="part-'), 4)


class PartActions(Base):
    def test_create_edit_delete_flow(self):
        status, headers, _ = self.post("/parts/new", {
            "name": "Test resistor", "category": "1", "location": "1",
            "quantity": "5", "value": "1 kΩ", "package": "0805", "notes": "n",
            "datasheet_url": "https://example.com/ds.pdf",
        })
        self.assertEqual(status, 303)
        location = headers["location"]
        self.assertRegex(location, r"^/parts/\d+\?notice=part-created$")
        pid = int(location.split("/")[2].split("?")[0])

        status, _, body = self.get(location)
        self.assertIn("Part created.", body)
        self.assertIn("Test resistor", body)

        status, headers, _ = self.post(f"/parts/{pid}", {
            **self.edit_snapshot(f"/parts/{pid}"),
            "name": "Test resistor v2", "category": "", "location": "2",
            "value": "2 kΩ", "package": "", "notes": "", "datasheet_url": "",
        })
        self.assertEqual(status, 303)
        self.assertIn("part-saved", headers["location"])
        part = core.get_component(self.con, pid)
        self.assertEqual(part["name"], "Test resistor v2")
        self.assertIsNone(part["category_id"])
        self.assertEqual(part["location_name"], "Drawer A2")

        status, headers, _ = self.post(f"/parts/{pid}/delete", self.delete_snapshot(f"/parts/{pid}"))
        self.assertEqual(status, 303)
        self.assertEqual(headers["location"], "/parts/?notice=part-deleted")
        status, _, _ = self.get(f"/parts/{pid}")
        self.assertEqual(status, 404)

    def test_delete_used_part_stays_on_part_page(self):
        pid = self.con.execute("SELECT component_id FROM ticket_parts LIMIT 1").fetchone()[0]
        status, _, body = self.post(f"/parts/{pid}/delete", self.delete_snapshot(f"/parts/{pid}"))
        self.assertEqual(status, 409)
        self.assertIn("Part is used in 1 ticket(s)", body)
        self.assertIn(f'action="/parts/{pid}/delete"', body)
        self.assertEqual(self.get(f"/parts/{pid}")[0], 200)

    def test_create_validation_error_keeps_form(self):
        status, _, body = self.post("/parts/new", {"name": "", "quantity": "0"})
        self.assertEqual(status, 200)
        self.assertIn("Name is required.", body)
        self.assertIn("New part", body)

    def test_create_bad_quantity(self):
        status, _, body = self.post("/parts/new", {"name": "Bad", "quantity": "-3"})
        self.assertEqual(status, 200)
        self.assertIn("Quantity cannot be negative.", body)

    def test_create_error_preserves_initial_quantity(self):
        status, _, body = self.post("/parts/new", {"name": "", "quantity": "7"})
        self.assertEqual(status, 200)
        self.assertIn("Name is required.", body)
        self.assertIn('id="quantity" name="quantity" type="number" min="0" step="1" value="7"', body)

    def test_adjust_decimal_htmx_message(self):
        status, _, body = self.post("/parts/1/adjust", {"delta": "1.5", "return_to": "/"},
                                    headers={"HX-Request": "true"})
        self.assertEqual(status, 200)
        self.assertIn("Adjustment must be a whole number.", body)
        self.assertNotIn("invalid literal", body)
        self.assertEqual(core.get_component(self.con, 1)["quantity"], 240)

    def test_return_to_strips_notice(self):
        _, _, body = self.get("/parts/?notice=stock-adjusted")
        self.assertIn('name="return_to" value="/parts/"', body)
        self.assertNotIn('name="return_to" value="/?notice', body)

    def test_adjust_plain_and_htmx(self):
        status, headers, _ = self.post("/parts/1/adjust", {"delta": "5", "return_to": "/parts/1"})
        self.assertEqual(status, 303)
        self.assertIn("notice=stock-adjusted", headers["location"])
        self.assertEqual(core.get_component(self.con, 1)["quantity"], 245)

        status, _, body = self.post("/parts/1/adjust", {"delta": "-1", "return_to": "/"},
                                    headers={"HX-Request": "true"})
        self.assertEqual(status, 200)
        self.assertIn('id="part-1"', body)
        self.assertIn("244", body)
        self.assertIn('class="ms-wrap" hx-swap-oob="true"', body)
        self.assertIn('id="part-1-inc"', body)
        self.assertEqual(core.get_component(self.con, 1)["quantity"], 244)

    def test_detail_adjust_replaces_only_the_stock_panel_on_success_and_error(self):
        path = "/parts/1"
        self.assertIn('hx-target="#part-stock"', self.get(path)[2])
        form = {**self.edit_snapshot(path), "name": "Draft resistor", "notes": "Draft notes"}
        for delta, balance, message in (("3", 243, "Stock updated."), ("-244", 243, "Only 243 in stock")):
            with self.subTest(delta=delta):
                status, headers, body = self.post(path + "/adjust", {"delta": delta, "return_to": path},
                                                  headers={"HX-Request": "true"})
                self.assertEqual(status, 200)
                self.assertNotIn("hx-redirect", headers)
                self.assertIn('id="part-stock"', body)
                self.assertIn(f'class="ms-qty">{balance}</span>', body)
                self.assertIn(message, body)
                self.assertNotIn('id="part-form"', body)
        self.assertEqual(core.get_component(self.con, 1)["name"], "10 kΩ resistor")
        self.assertEqual(core.get_component(self.con, 1)["quantity"], 243)
        self.assertEqual(self.post(path, form)[0], 303)
        self.assertEqual(core.get_component(self.con, 1)["notes"], "Draft notes")

    def test_huge_quantity_is_a_field_error(self):
        status, _, body = self.post("/parts/new", {"name": "Huge", "quantity": "9" * 30})
        self.assertEqual(status, 200)
        self.assertIn("Quantity cannot exceed", body)
        status, _, body = self.post("/parts/1/adjust", {"delta": "9" * 30, "return_to": "/"},
                                    headers={"HX-Request": "true"})
        self.assertEqual(status, 200)
        self.assertIn("Adjustment cannot exceed", body)
        self.assertEqual(core.get_component(self.con, 1)["quantity"], 240)

    def test_adjust_below_zero_htmx_shows_error(self):
        status, _, body = self.post("/parts/4/adjust", {"delta": "-1", "return_to": "/"},
                                    headers={"HX-Request": "true"})
        self.assertEqual(status, 200)
        self.assertIn("Only 0 in stock", body)
        self.assertEqual(core.get_component(self.con, 4)["quantity"], 0)

    def test_adjust_rejects_external_return_to(self):
        status, headers, _ = self.post("/parts/1/adjust", {"delta": "1", "return_to": "https://evil.example/"})
        self.assertEqual(status, 303)
        self.assertEqual(headers["location"], "/parts/?notice=stock-adjusted")
        status, headers, _ = self.post("/parts/1/adjust", {"delta": "1", "return_to": "/\\evil.example"})
        self.assertEqual(status, 303)
        self.assertEqual(headers["location"], "/parts/?notice=stock-adjusted")

    def test_htmx_create_redirects(self):
        status, headers, _ = self.post("/parts/new", {"name": "HX part", "quantity": "1"},
                                       headers={"HX-Request": "true"})
        self.assertEqual(status, 200)
        self.assertIn("/parts/", headers["hx-redirect"])
        self.assertIn("notice=part-created", headers["hx-redirect"])

    def test_htmx_save_redirects(self):
        status, headers, _ = self.post("/parts/1", {**self.edit_snapshot("/parts/1"), "name": "Renamed", "category": "1", "location": "1"},
                                       headers={"HX-Request": "true"})
        self.assertEqual(status, 200)
        self.assertEqual(headers["hx-redirect"], "/parts/1?notice=part-saved")
        self.assertEqual(core.get_component(self.con, 1)["name"], "Renamed")

    def test_htmx_save_error_returns_form_and_notice(self):
        status, _, body = self.post("/parts/1", {**self.edit_snapshot("/parts/1"), "name": "", "category": "1", "location": "1"},
                                    headers={"HX-Request": "true"})
        self.assertEqual(status, 200)
        self.assertIn("Name is required.", body)
        self.assertIn("Check the highlighted fields.", body)
        self.assertEqual(core.get_component(self.con, 1)["name"], "10 kΩ resistor")


class CategoryLocationActions(Base):
    def test_delete_rejects_replaced_links_even_when_count_is_unchanged(self):
        for kind, field, unlink in (("categories", "category", "uncategorized"),
                                    ("locations", "location", "unplaced")):
            with self.subTest(kind=kind):
                path = f"/{kind}/1"
                form = self.delete_snapshot(path)
                parts = core.list_components(self.con, **{field: 1})
                replacement = core.create_component(self.con, "Replacement", **{field: 1})
                core.update_component(self.con, parts[0]["id"], **{field: None})
                status, _, body = self.post(path + "/delete", form)
                self.assertEqual(status, 409)
                self.assertIn("changed since confirmation", body)
                self.assertIn(f"{len(parts)} part(s) will become {unlink}", body)
                self.assertEqual(core.get_component(self.con, replacement)[field + "_id"], 1)
                self.assertEqual(self.post(path + "/delete", form)[0], 409)
                reviewed = dict(re.findall(r'name="(delete_snapshot|delete_generation)" value="([^"]*)"', body))
                self.assertEqual(self.post(path + "/delete", reviewed)[0], 303)
                self.assertIsNone(core.get_component(self.con, replacement)[field + "_id"])

    def test_delete_without_snapshot_does_not_remove_empty_category(self):
        cid = core.create_category(self.con, "Empty category")
        self.assertEqual(self.post(f"/categories/{cid}/delete")[0], 409)
        self.assertEqual(core.get_category(self.con, cid)["part_count"], 0)

    def test_category_crud(self):
        status, headers, _ = self.post("/categories/new", {"name": "Sensors", "notes": "modules"})
        self.assertEqual(status, 303)
        cid = int(headers["location"].split("/")[2].split("?")[0])

        status, _, body = self.get(headers["location"])
        self.assertIn("Category created.", body)
        self.assertIn("No parts in this category yet.", body)

        path = f"/categories/{cid}"
        status, headers, _ = self.post(path, {**self.edit_snapshot(path), "name": "Sensors and modules", "notes": ""})
        self.assertEqual(status, 303)
        self.assertIn("category-saved", headers["location"])

        status, headers, _ = self.post(path + "/delete", self.delete_snapshot(path))
        self.assertEqual(status, 303)
        self.assertEqual(headers["location"], "/categories/?notice=category-deleted")

    def test_category_duplicate_error(self):
        status, _, body = self.post("/categories/new", {"name": "resistors", "notes": ""})
        self.assertEqual(status, 200)
        self.assertIn("already exists", body)

    def test_htmx_category_duplicate_error(self):
        status, _, body = self.post("/categories/new", {"name": "resistors", "notes": ""},
                                    headers={"HX-Request": "true"})
        self.assertEqual(status, 200)
        self.assertIn("already exists", body)
        self.assertIn('hx-swap-oob="true"', body)

    def test_category_delete_unlinks_parts(self):
        status, headers, _ = self.post("/categories/1/delete", self.delete_snapshot("/categories/1"))
        self.assertEqual(status, 303)
        self.assertEqual(core.get_component(self.con, 1)["category_id"], None)
        _, _, body = self.get("/categories/?notice=category-deleted")
        self.assertIn("now uncategorized", body)

    def test_location_crud_and_delete(self):
        status, headers, _ = self.post("/locations/new", {"name": "Shelf Z", "notes": ""})
        self.assertEqual(status, 303)
        lid = int(headers["location"].split("/")[2].split("?")[0])
        _, _, body = self.get(headers["location"])
        self.assertIn("Location created.", body)
        path = f"/locations/{lid}"
        self.assertEqual(self.post(path, {**self.edit_snapshot(path), "name": "Shelf ZZ", "notes": ""})[0], 303)
        self.assertEqual(self.post(path + "/delete", self.delete_snapshot(path))[0], 303)

    def test_htmx_location_save_error(self):
        status, _, body = self.post("/locations/1", {**self.edit_snapshot("/locations/1"), "name": "drawer a2", "notes": ""},
                                    headers={"HX-Request": "true"})
        self.assertEqual(status, 200)
        self.assertIn("already exists", body)
        self.assertIn('hx-swap-oob="true"', body)

    def test_location_delete_unlinks_parts(self):
        self.post("/locations/1/delete", self.delete_snapshot("/locations/1"))
        self.assertIsNone(core.get_component(self.con, 1)["location_id"])
        _, _, body = self.get("/locations/?notice=location-deleted")
        self.assertIn("now unplaced", body)


class MergeHardening(Base):
    def test_repair_forms_utf8_recode(self):
        status, headers, _ = self.post("/customers/new", {"name": "Ωmega µF"})
        self.assertEqual(status, 303)
        cid = int(headers["location"].split("?")[0].rstrip("/").split("/")[-1])
        self.assertEqual(repair_core.get_customer(self.con, cid)["name"], "Ωmega µF")
        status, headers, _ = self.post("/tickets/new", {"customer": str(cid), "reported_issue": "µF fault Ω"})
        self.assertEqual(status, 303)
        tid = int(headers["location"].split("?")[0].rstrip("/").split("/")[-1])
        self.assertEqual(repair_core.get_ticket(self.con, tid)["reported_issue"], "µF fault Ω")

    def test_repair_search_utf8(self):
        repair_core.add_customer(self.con, "Ωmega")
        status, _, body = self.get("/customers/?q=" + quote("Ω"))
        self.assertEqual(status, 200)
        self.assertIn("Ωmega", body)

    def test_bad_encoding_repair_form_is_400(self):
        status, _, body = self.post("/customers/new", raw_body=b"name=%FF")
        self.assertEqual(status, 400)
        self.assertIn("Invalid character encoding.", body)

    def test_parts_forms_target_parts_url(self):
        _, _, body = self.get("/parts/")
        self.assertIn('action="/parts/"', body)
        self.assertIn('hx-get="/parts/"', body)
        self.assertNotIn('hx-get="/"', body)
        self.assertIn('href="/parts/">Clear', body)

    def test_error_pages_have_framing_headers(self):
        for path, expected in (("/nope", 404), ("/parts/?category=abc", 400)):
            status, headers, _ = self.get(path)
            self.assertEqual(status, expected)
            self.assertEqual(headers["x-frame-options"], "DENY")
            self.assertEqual(headers["content-security-policy"], "frame-ancestors 'none'")


if __name__ == "__main__":
    unittest.main()
