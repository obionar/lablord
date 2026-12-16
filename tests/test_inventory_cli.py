import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from lablord import cli, db, inventory


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--data-dir", self.tmp.name, *argv], default_data_dir=Path(self.tmp.name) / "shop")
        return code, out.getvalue(), err.getvalue()

    def test_seed_and_list_json(self):
        self.assertEqual(self.run_cli("seed")[0], 0)
        with mock.patch.object(cli, "_parts_table") as table:
            code, out, _ = self.run_cli("parts", "list", "--json")
            table.assert_not_called()
        self.assertEqual(code, 0)
        rows = json.loads(out)
        self.assertEqual(len(rows), 28)
        self.assertEqual(rows[0]["name"], "1 MΩ resistor")

    def test_search_and_filters(self):
        self.run_cli("seed")
        code, out, _ = self.run_cli("parts", "list", "--search", "100 nf", "--json")
        self.assertEqual(code, 0)
        self.assertEqual([r["name"] for r in json.loads(out)], ["100 nF ceramic capacitor"])
        code, out, _ = self.run_cli("parts", "list", "--stock", "out", "--json")
        self.assertEqual(len(json.loads(out)), 3)
        code, out, _ = self.run_cli("parts", "list", "--category", "none", "--json")
        self.assertEqual([r["name"] for r in json.loads(out)], ["Uncategorized probe tip"])

    def test_add_show_edit_adjust_delete(self):
        self.run_cli("seed")
        code, out, _ = self.run_cli("parts", "add", "--name", "Test resistor", "--category", "Resistors",
                                    "--location", "Drawer A1", "--qty", "5", "--value", "1 kΩ")
        self.assertEqual(code, 0)
        pid = int(out.strip().split()[-1])
        code, out, _ = self.run_cli("parts", "show", str(pid), "--json")
        self.assertEqual(json.loads(out)["quantity"], 5)
        self.assertEqual(self.run_cli("parts", "edit", str(pid), "--value", "2 kΩ", "--notes", "changed")[0], 0)
        code, out, _ = self.run_cli("parts", "adjust", str(pid), "-2")
        self.assertEqual(code, 0)
        self.assertIn("5 -> 3", out)
        revision = json.loads(self.run_cli("parts", "show", str(pid), "--json")[1])["delete_revision"]
        self.assertEqual(self.run_cli("parts", "delete", str(pid), "--yes", "--expected-revision", revision)[0], 0)
        self.assertEqual(self.run_cli("parts", "show", str(pid))[0], 1)

    def test_adjust_below_zero_fails(self):
        self.run_cli("seed")
        code, _, err = self.run_cli("parts", "adjust", "4", "-1")
        self.assertEqual(code, 1)
        self.assertIn("Only 0", err)
        code, out, _ = self.run_cli("parts", "show", "4", "--json")
        self.assertEqual(json.loads(out)["quantity"], 0)

    def test_adjust_reports_only_its_own_stock_change(self):
        self.run_cli("seed")
        other = db.connect(self.tmp.name)
        self.addCleanup(other.close)
        adjust = inventory.adjust_quantity

        def concurrent_adjust(con, pid, delta):
            adjust(other, pid, 3)
            return adjust(con, pid, delta)

        with mock.patch.object(inventory, "adjust_quantity", side_effect=concurrent_adjust):
            code, out, _ = self.run_cli("parts", "adjust", "1", "1")
        self.assertEqual(code, 0)
        self.assertIn("243 -> 244", out)

    def test_huge_quantity_fails_cleanly(self):
        self.run_cli("seed")
        code, _, err = self.run_cli("parts", "add", "--name", "Huge", "--qty", "9" * 30)
        self.assertEqual(code, 1)
        self.assertIn("Quantity cannot exceed", err)
        code, _, err = self.run_cli("parts", "adjust", "1", "9" * 30)
        self.assertEqual(code, 1)
        self.assertIn("Adjustment cannot exceed", err)

    def test_export_refuses_database_path(self):
        self.run_cli("seed")
        code, _, err = self.run_cli("export", "--out", str(Path(self.tmp.name) / "lablord.db"))
        self.assertEqual(code, 1)
        self.assertIn("refusing to overwrite the live database", err)

    def test_delete_without_yes_noninteractive_fails(self):
        self.run_cli("seed")
        code, _, err = self.run_cli("parts", "delete", "1")
        self.assertEqual(code, 1)
        self.assertIn("--yes", err)

    def test_category_crud(self):
        self.run_cli("seed")
        code, out, _ = self.run_cli("categories", "add", "--name", "Sensors")
        self.assertEqual(code, 0)
        cid = int(out.strip().split()[-1])
        self.assertEqual(self.run_cli("categories", "edit", str(cid), "--name", "Sensors and modules")[0], 0)
        code, out, _ = self.run_cli("categories", "show", str(cid), "--json")
        self.assertEqual(json.loads(out)["name"], "Sensors and modules")
        code, out, _ = self.run_cli("categories", "list", "--json")
        self.assertEqual(len(json.loads(out)), 8)
        self.assertEqual(self.run_cli("categories", "delete", str(cid), "--yes")[0], 0)

    def test_category_delete_warns_about_parts(self):
        self.run_cli("seed")
        code, out, _ = self.run_cli("categories", "delete", "1", "--yes")
        self.assertEqual(code, 0)
        self.assertIn("5 part(s) will become uncategorized", out)

    def test_interactive_named_delete_rejects_changed_link_set(self):
        self.run_cli("seed")
        with db.connect(self.tmp.name) as other:
            for kind, field, count, unlink in (("categories", "category", 5, "uncategorized"),
                                              ("locations", "location", 3, "unplaced")):
                with self.subTest(kind=kind):
                    def confirm(prompt):
                        self.assertIn(f"{field} 1", prompt)
                        inventory.update_component(other, 1, **{field: None})
                        inventory.create_component(other, "Replacement", **{field: 1})
                        return "yes"

                    with mock.patch("sys.stdin.isatty", return_value=True), mock.patch("builtins.input", confirm):
                        code, out, err = self.run_cli(kind, "delete", "1")
                    self.assertIn(f"{count} part(s) will become {unlink}", out)
                    self.assertEqual(code, 1)
                    self.assertIn("changed since confirmation", err)
                    self.assertEqual(len(inventory.list_components(other, **{field: 1})), count)

    def test_duplicate_category_error(self):
        self.run_cli("seed")
        code, _, err = self.run_cli("categories", "add", "--name", "resistors")
        self.assertEqual(code, 1)
        self.assertIn("already exists", err)

    def test_unknown_part_error(self):
        self.run_cli("seed")
        self.assertEqual(self.run_cli("parts", "show", "999")[0], 1)

    def test_huge_id_fails_cleanly(self):
        self.run_cli("seed")
        code, _, err = self.run_cli("parts", "show", "999999999999999999999999")
        self.assertEqual(code, 1)
        self.assertIn("part 999", err)

    def test_export_json_file(self):
        self.run_cli("seed")
        out_path = Path(self.tmp.name) / "backup.json"
        self.assertEqual(self.run_cli("export", "--out", str(out_path))[0], 0)
        data = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertEqual(len(data["components"]), 28)

    def test_export_sql_file(self):
        self.run_cli("seed")
        out_path = Path(self.tmp.name) / "backup.sql"
        self.assertEqual(self.run_cli("export", "--out", str(out_path))[0], 0)
        self.assertIn("CREATE TABLE components", out_path.read_text(encoding="utf-8"))

    def test_seed_refuses_non_empty(self):
        self.run_cli("seed")
        code, _, err = self.run_cli("seed")
        self.assertEqual(code, 1)
        self.assertIn("not empty", err)
        with mock.patch("sys.stdin", io.StringIO()):
            code, _, err = self.run_cli("seed", "--force")
        self.assertEqual(code, 1)
        self.assertIn("--yes", err)
        self.assertEqual(self.run_cli("seed", "--force", "--yes")[0], 0)

    def test_usage_exit(self):
        with self.assertRaises(SystemExit) as cm:
            cli.main(["--data-dir", self.tmp.name, "parts", "adjust", "1"], default_data_dir=self.tmp.name)
        self.assertEqual(cm.exception.code, 2)

    def test_schema_version_error(self):
        self.run_cli("seed")
        con = db.connect(self.tmp.name)
        con.execute("PRAGMA user_version=99")
        con.commit()
        con.close()
        self.assertEqual(self.run_cli("parts", "list")[0], 1)


if __name__ == "__main__":
    unittest.main()
