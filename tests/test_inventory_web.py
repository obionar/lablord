import re
from urllib.parse import quote

from lablord import core as repair_core
from lablord import inventory as core
from helpers import WebCase


class StaleEdits(WebCase):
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


class Parts(WebCase):
    def test_bad_fields_do_not_create_parts_or_mistake_category_ids_for_names(self):
        numeric = core.create_category(self.con, "999")
        for field, value, error in (("datasheet_url", "https://[bad", "Datasheet URL must"),
                                    ("category", "999", "Category not found"),
                                    ("quantity", "-3", "Quantity cannot be negative"),
                                    ("quantity", "9" * 30, "Quantity cannot exceed")):
            with self.subTest(field=field, value=value):
                status, _, body = self.post("/parts/new", {"name": "Invalid part", field: value})
                self.assertEqual(status, 200)
                self.assertIn(error, body)
        self.assertEqual(core.get_category(self.con, numeric)["part_count"], 0)
        self.assertFalse(core.list_components(self.con, search="Invalid part"))

    def test_invalid_adjustments_preserve_stock(self):
        for delta, error in (("1.5", "whole number"), ("9" * 30, "cannot exceed"), ("-241", "Only 240")):
            status, _, body = self.post("/parts/1/adjust", {"delta": delta}, headers={"HX-Request": "true"})
            self.assertEqual(status, 200)
            self.assertIn(error, body)
            self.assertEqual(core.get_component(self.con, 1)["quantity"], 240)

    def test_adjustment_refreshes_filtered_results(self):
        form = {"delta": "1", "return_to": "/parts/?stock=out"}
        status, headers, _ = self.post("/parts/4/adjust", form, headers={"HX-Request": "true"})
        self.assertEqual(status, 200)
        self.assertEqual(headers["hx-refresh"], "true")
        self.assertNotIn('id="part-4"', self.get(form["return_to"])[2])

    def test_rejected_inventory_forms_keep_notes(self):
        for area, noun in (("parts", "part"), ("categories", "category"), ("locations", "location")):
            with self.subTest(area=area):
                _, _, body = self.post(f"/{area}/new", {"name": "", "notes": "\nDraft"},
                                       headers={"HX-Request": "true"})
                self.assertIn(f'hx-target="#{noun}-form"', body)
                notes, = re.findall(r'<textarea[^>]* name="notes"[^>]*>(.*?)</textarea>', body, re.S)
                self.assertEqual(notes.removeprefix("\n"), "\nDraft")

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

    def test_create_error_preserves_initial_quantity(self):
        status, _, body = self.post("/parts/new", {"name": "", "quantity": "7"})
        self.assertEqual(status, 200)
        self.assertIn("Name is required.", body)
        self.assertRegex(body, r'name="quantity"[^>]*value="7"')

    def test_adjust_plain_and_htmx(self):
        status, headers, _ = self.post("/parts/1/adjust", {"delta": "5", "return_to": "/parts/1"})
        self.assertEqual(status, 303)
        self.assertIn("notice=stock-adjusted", headers["location"])
        self.assertEqual(core.get_component(self.con, 1)["quantity"], 245)

        status, _, body = self.post("/parts/1/adjust", {"delta": "-1", "return_to": "/"},
                                    headers={"HX-Request": "true"})
        self.assertEqual(status, 200)
        self.assertIn('id="part-1"', body)
        self.assertIn('hx-swap-oob="true"', body)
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

    def test_adjust_rejects_external_return_to(self):
        for target in ("https://evil.example/", "/\\evil.example", "//evil.example"):
            status, headers, _ = self.post("/parts/1/adjust", {"delta": "1", "return_to": target})
            self.assertEqual(status, 303)
            self.assertEqual(headers["location"], "/parts/?notice=stock-adjusted")

    def test_htmx_save_error_returns_form_and_notice(self):
        status, _, body = self.post("/parts/1", {**self.edit_snapshot("/parts/1"), "name": "", "category": "1", "location": "1"},
                                    headers={"HX-Request": "true"})
        self.assertEqual(status, 200)
        self.assertIn("Name is required.", body)
        self.assertIn("Check the highlighted fields.", body)
        self.assertEqual(core.get_component(self.con, 1)["name"], "10 kΩ resistor")


class CategoriesAndLocations(WebCase):
    def test_duplicate_rename_is_rejected(self):
        for path, duplicate in (("/categories/1", "capacitors"), ("/locations/1", "drawer a2")):
            form = {**self.edit_snapshot(path), "name": duplicate}
            status, _, body = self.post(path, form, headers={"HX-Request": "true"})
            self.assertEqual(status, 200)
            self.assertIn("already exists", body)
            self.assertIn('hx-swap-oob="true"', body)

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
