from lablord import inventory as core
from helpers import Seeded


class Components(Seeded):
    def test_invalid_component_fields_are_rejected(self):
        for field, value in (("name", " "), ("category", "missing"), ("quantity", -1),
                             ("quantity", core.MAX_QUANTITY + 1), ("quantity", "1.5"),
                             ("datasheet_url", "javascript:alert(1)"), ("datasheet_url", "example.com"),
                             ("datasheet_url", "https://[bad")):
            with self.subTest(field=field, value=value), self.assertRaises(core.ValidationError):
                core.create_component(self.con, **{"name": "Bad", field: value})

    def test_create_by_names_and_validation(self):
        cid = core.create_component(self.con, "Test part", category="Resistors", location="Drawer A1",
                                    quantity=5, value="1 kΩ", package="0805")
        part = core.get_component(self.con, cid)
        self.assertEqual(part["category_name"], "Resistors")
        self.assertEqual(part["location_name"], "Drawer A1")
        self.assertEqual(part["quantity"], 5)

    def test_adjust_upper_bound(self):
        cid = core.create_component(self.con, "Full", quantity=core.MAX_QUANTITY)
        with self.assertRaises(core.ValidationError):
            core.adjust_quantity(self.con, cid, 1)
        self.assertEqual(core.get_component(self.con, cid)["quantity"], core.MAX_QUANTITY)
        with self.assertRaises(core.ValidationError):
            core.adjust_quantity(self.con, cid, core.MAX_QUANTITY + 1)

    def test_huge_ids_are_not_found(self):
        huge = core.MAX_SQLITE_INT + 1
        for operation in (core.get_component, core.delete_component, core.get_category, core.get_location):
            with self.subTest(operation=operation), self.assertRaises(core.NotFound):
                operation(self.con, huge)
        with self.assertRaises(core.NotFound):
            core.adjust_quantity(self.con, huge, 1)
        with self.assertRaises(core.ValidationError):
            core.list_components(self.con, category=huge)

    def test_update_and_clear(self):
        cid = core.create_component(self.con, "Test", category="Resistors", location="Drawer A1", value="1 kΩ")
        core.update_component(self.con, cid, value=None, category="none", location="none", notes="moved")
        part = core.get_component(self.con, cid)
        self.assertIsNone(part["value"])
        self.assertIsNone(part["category_id"])
        self.assertIsNone(part["location_id"])
        self.assertEqual(part["notes"], "moved")


class SearchAndFilters(Seeded):
    def test_filters_and_limits(self):
        for filters, count in (({"category": "Resistors"}, 5), ({"location": "Shelf C"}, 4),
                               ({"category": "none"}, 1), ({"location": "none"}, 1),
                               ({"stock": "out"}, 3), ({"stock": "in"}, 25), ({"limit": 5}, 5)):
            self.assertEqual(len(core.list_components(self.con, **filters)), count, filters)
        for filters in ({"stock": "low"}, {"search": "x" * (core.MAX_SEARCH + 1)}, {"limit": 0}):
            with self.subTest(filters=filters), self.assertRaises(core.ValidationError):
                core.list_components(self.con, **filters)

    def test_search_multi_term(self):
        rows = core.list_components(self.con, search="100 nf 0603")
        self.assertEqual([r["name"] for r in rows], ["100 nF ceramic capacitor"])

    def test_search_accent_and_case(self):
        rows = core.list_components(self.con, search="10 KΩ")
        self.assertGreaterEqual(len(rows), 1)
        rows = core.list_components(self.con, search="µF")
        self.assertGreaterEqual(len(rows), 1)

    def test_search_location_name(self):
        rows = core.list_components(self.con, search="drawer a1")
        self.assertTrue(rows)
        self.assertTrue(all(r["location_name"] == "Drawer A1" for r in rows))

    def test_search_uses_all_terms(self):
        rows = core.list_components(self.con, search="100 nf 0603 capacitor ceramic 50 v x7r zzz")
        self.assertEqual(rows, [])

    def test_search_literal_wildcards(self):
        core.create_component(self.con, "100% pure", notes="under_score")
        self.assertEqual([r["name"] for r in core.list_components(self.con, search="100%")],
                         ["100% pure"])
        self.assertEqual([r["name"] for r in core.list_components(self.con, search="under_score")],
                         ["100% pure"])
        self.assertEqual(core.list_components(self.con, search="underXscore"), [])

    def test_combined_filters(self):
        rows = core.list_components(self.con, search="capacitor", category="Capacitors", stock="out")
        self.assertEqual([r["name"] for r in rows], ["1 µF ceramic capacitor"])


class Stock(Seeded):
    def test_adjust_up_and_down(self):
        self.assertEqual(core.adjust_quantity(self.con, 1, 5), 245)
        self.assertEqual(core.adjust_quantity(self.con, 1, -10), 235)

    def test_adjust_below_zero_rejected_and_unchanged(self):
        cid = core.create_component(self.con, "One left", quantity=1)
        with self.assertRaises(core.ValidationError) as cm:
            core.adjust_quantity(self.con, cid, -2)
        self.assertIn("Only 1", str(cm.exception))
        self.assertEqual(core.get_component(self.con, cid)["quantity"], 1)

    def test_adjust_zero_rejected(self):
        with self.assertRaises(core.ValidationError):
            core.adjust_quantity(self.con, 1, 0)

    def test_adjust_missing(self):
        with self.assertRaises(core.NotFound):
            core.adjust_quantity(self.con, 999, 1)


class CategoriesAndLocations(Seeded):
    def test_duplicate_names_and_unlinking_parts(self):
        for field, name, create, delete, count in (
            ("category", "resistors", core.create_category, core.delete_category, 5),
            ("location", "drawer a1", core.create_location, core.delete_location, 3),
        ):
            with self.subTest(field=field):
                with self.assertRaises(core.ValidationError):
                    create(self.con, name)
                self.assertEqual(delete(self.con, 1), count)
                self.assertIsNone(core.get_component(self.con, 1)[field + "_id"])

    def test_colliding_numeric_references_require_an_explicit_selector(self):
        named_category = core.create_category(self.con, "01")
        named_location = core.create_location(self.con, "1")
        for field, value, rid in (("category", "01", named_category),
                                  ("location", "1", named_location)):
            with self.subTest(field=field):
                for operation in (lambda ref: core.create_component(self.con, "Part", **ref),
                                  lambda ref: core.update_component(self.con, 1, **ref),
                                  lambda ref: core.list_components(self.con, **ref)):
                    with self.assertRaisesRegex(core.ValidationError, r"Ambiguous.*id:1.*name:") as cm:
                        operation({field: value})
                    self.assertEqual(cm.exception.field, field)
                part = core.create_component(self.con, "By ID", **{field: "id:1"})
                self.assertEqual(core.get_component(self.con, part)[f"{field}_id"], 1)
                self.assertIn(part, [r["id"] for r in core.list_components(self.con, **{field: 1})])
                core.update_component(self.con, part, **{field: f"name:{value}"})
                self.assertEqual([r["id"] for r in core.list_components(self.con, **{field: f"name:{value}"})],
                                 [part])
                self.assertEqual(core.get_component(self.con, part)[f"{field}_id"], rid)

    def test_explicit_references_do_not_fall_back(self):
        location = core.create_location(self.con, "999")
        category = core.create_category(self.con, "none")
        self.assertEqual(core.resolve_location(self.con, "999"), location)
        self.assertEqual(core.resolve_category(self.con, "name:NoNe"), category)
        self.assertIsNone(core.resolve_category(self.con, "none"))
        for ref in ("id:999", "name:1", "id:one", "id:", "id:" + "9" * 5000):
            with self.subTest(ref=ref[:20]), self.assertRaises(core.ValidationError):
                core.resolve_location(self.con, ref)

    def test_numeric_reference_matching_one_row_is_unambiguous(self):
        self.assertEqual(core.resolve_category(self.con, "2"), 2)
        core.update_category(self.con, 2, name="02")
        self.assertEqual(core.resolve_category(self.con, "02"), 2)
        self.assertEqual(core.resolve_category(self.con, "id:02"), 2)

    def test_numeric_category_name(self):
        for name in ("0805", "²"):
            cid = core.create_category(self.con, name)
            pid = core.create_component(self.con, "SMD resistor", category=name)
            self.assertEqual(core.get_component(self.con, pid)["category_id"], cid)
            self.assertEqual(len(core.list_components(self.con, category=name)), 1)

    def test_unicode_duplicate_location(self):
        cid = core.create_location(self.con, "Ω shelf")
        with self.assertRaises(core.ValidationError):
            core.create_location(self.con, "ω shelf")
        self.assertEqual(core.resolve_location(self.con, "ω SHELF"), cid)
