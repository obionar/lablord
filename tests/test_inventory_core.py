import json
import tempfile
import unittest
from pathlib import Path

from lablord import core as repair_core
from lablord import db, export, seed
from lablord import inventory as core


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.con = db.connect(self.tmp.name)
        seed.seed(self.con)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.con.close)


class SeedAndModel(Base):
    def test_seed_counts(self):
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM components").fetchone()[0], 28)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM categories").fetchone()[0], 7)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM locations").fetchone()[0], 6)

    def test_list_order_and_joins(self):
        rows = core.list_components(self.con)
        self.assertEqual(len(rows), 28)
        self.assertEqual(rows[0]["name"], "1 MΩ resistor")
        self.assertEqual(rows[0]["category_name"], "Resistors")
        self.assertEqual(rows[0]["location_name"], "Drawer A2")

    def test_create_by_names_and_validation(self):
        cid = core.create_component(self.con, "Test part", category="Resistors", location="Drawer A1",
                                    quantity=5, value="1 kΩ", package="0805")
        part = core.get_component(self.con, cid)
        self.assertEqual(part["category_name"], "Resistors")
        self.assertEqual(part["location_name"], "Drawer A1")
        self.assertEqual(part["quantity"], 5)

    def test_name_required(self):
        with self.assertRaises(core.ValidationError):
            core.create_component(self.con, "  ")

    def test_negative_quantity_rejected(self):
        with self.assertRaises(core.ValidationError):
            core.create_component(self.con, "Bad", quantity=-1)

    def test_quantity_upper_bound(self):
        with self.assertRaises(core.ValidationError):
            core.create_component(self.con, "Too many", quantity=core.MAX_QUANTITY + 1)

    def test_adjust_upper_bound(self):
        cid = core.create_component(self.con, "Full", quantity=core.MAX_QUANTITY)
        with self.assertRaises(core.ValidationError):
            core.adjust_quantity(self.con, cid, 1)
        self.assertEqual(core.get_component(self.con, cid)["quantity"], core.MAX_QUANTITY)
        with self.assertRaises(core.ValidationError):
            core.adjust_quantity(self.con, cid, core.MAX_QUANTITY + 1)

    def test_bad_url_rejected(self):
        with self.assertRaises(core.ValidationError):
            core.create_component(self.con, "Bad", datasheet_url="javascript:alert(1)")
        with self.assertRaises(core.ValidationError):
            core.create_component(self.con, "Bad", datasheet_url="example.com")

    def test_unknown_category_rejected(self):
        with self.assertRaises(core.ValidationError):
            core.create_component(self.con, "Bad", category="No such category")

    def test_huge_ids_are_not_found(self):
        huge = core.MAX_SQLITE_INT + 1
        with self.assertRaises(core.NotFound):
            core.get_component(self.con, huge)
        with self.assertRaises(core.NotFound):
            core.adjust_quantity(self.con, huge, 1)
        with self.assertRaises(core.NotFound):
            core.delete_component(self.con, huge)
        with self.assertRaises(core.NotFound):
            core.get_category(self.con, huge)
        with self.assertRaises(core.NotFound):
            core.get_location(self.con, huge)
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

    def test_delete_component(self):
        core.delete_component(self.con, 1)
        with self.assertRaises(core.NotFound):
            core.get_component(self.con, 1)


class SearchAndFilters(Base):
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

    def test_search_no_results(self):
        self.assertEqual(core.list_components(self.con, search="zzzzz"), [])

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

    def test_search_length_limit(self):
        with self.assertRaises(core.ValidationError):
            core.list_components(self.con, search="x" * (core.MAX_SEARCH + 1))

    def test_category_filter_by_name_and_none(self):
        rows = core.list_components(self.con, category="Resistors")
        self.assertEqual(len(rows), 5)
        rows = core.list_components(self.con, category="none")
        self.assertEqual([r["name"] for r in rows], ["Uncategorized probe tip"])

    def test_location_filter_by_name_and_none(self):
        rows = core.list_components(self.con, location="Shelf C")
        self.assertEqual(len(rows), 4)
        rows = core.list_components(self.con, location="none")
        self.assertEqual([r["name"] for r in rows], ["Spare enclosure"])

    def test_stock_filter(self):
        rows = core.list_components(self.con, stock="out")
        self.assertEqual(len(rows), 3)
        rows = core.list_components(self.con, stock="in")
        self.assertEqual(len(rows), 25)

    def test_combined_filters(self):
        rows = core.list_components(self.con, search="capacitor", category="Capacitors", stock="out")
        self.assertEqual([r["name"] for r in rows], ["1 µF ceramic capacitor"])

    def test_invalid_stock_rejected(self):
        with self.assertRaises(core.ValidationError):
            core.list_components(self.con, stock="low")

    def test_limit(self):
        self.assertEqual(len(core.list_components(self.con, limit=5)), 5)
        with self.assertRaises(core.ValidationError):
            core.list_components(self.con, limit=0)


class Stock(Base):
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


class CategoriesAndLocations(Base):
    def test_create_duplicate_category(self):
        with self.assertRaises(core.ValidationError):
            core.create_category(self.con, "resistors")
        self.assertEqual(len(core.list_categories(self.con)), 7)

    def test_rename_category(self):
        core.update_category(self.con, 1, name="Fixed resistors", notes="Renamed")
        row = core.get_category(self.con, 1)
        self.assertEqual(row["name"], "Fixed resistors")
        self.assertEqual(row["notes"], "Renamed")

    def test_delete_category_sets_null(self):
        count = core.delete_category(self.con, 1)
        self.assertEqual(count, 5)
        self.assertIsNone(core.get_component(self.con, 1)["category_id"])
        self.assertEqual(core.get_component(self.con, 1)["category_name"], None)
        self.assertEqual(len(core.list_categories(self.con)), 6)

    def test_delete_location_sets_null(self):
        count = core.delete_location(self.con, 1)
        self.assertEqual(count, 3)
        self.assertIsNone(core.get_component(self.con, 1)["location_id"])

    def test_category_part_count(self):
        self.assertEqual(core.get_category(self.con, 1)["part_count"], 5)
        self.assertEqual(core.get_location(self.con, 1)["part_count"], 3)

    def test_duplicate_location(self):
        with self.assertRaises(core.ValidationError):
            core.create_location(self.con, "drawer a1")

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
        cid = core.create_category(self.con, "0805")
        pid = core.create_component(self.con, "SMD resistor", category="0805")
        self.assertEqual(core.get_component(self.con, pid)["category_id"], cid)
        self.assertEqual(len(core.list_components(self.con, category="0805")), 1)

    def test_unicode_duplicate_location(self):
        cid = core.create_location(self.con, "Ω shelf")
        with self.assertRaises(core.ValidationError):
            core.create_location(self.con, "ω shelf")
        self.assertEqual(core.resolve_location(self.con, "ω SHELF"), cid)


class ExportAndSeed(Base):
    def test_export_json_shape(self):
        out = Path(self.tmp.name) / "x.json"
        export.export(self.con, str(out))
        data = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(data["schema_version"], db.SCHEMA_VERSION)
        self.assertEqual(len(data["components"]), 28)
        self.assertIn("exported_at", data)

    def test_export_refuses_database_path(self):
        with self.assertRaises(ValueError):
            export.export(self.con, str(Path(self.tmp.name) / "lablord.db"))
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM components").fetchone()[0], 28)

    def test_seed_refuses_non_empty(self):
        with self.assertRaises(repair_core.RuleError):
            seed.seed(self.con)

    def test_seed_force_reseeds(self):
        core.delete_component(self.con, 1)
        seed.seed(self.con, force=True)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM components").fetchone()[0], 28)

    def test_schema_version_guard(self):
        self.con.execute("PRAGMA user_version=99")
        self.con.commit()
        self.con.close()
        with self.assertRaises(RuntimeError):
            db.connect(self.tmp.name)


if __name__ == "__main__":
    unittest.main()
