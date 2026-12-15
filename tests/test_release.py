from contextlib import closing
import sqlite3
from unittest.mock import patch

from helpers import Client, Scratch
from lablord import core, db, seed
from lablord.web.app import create_app
from lablord.web.inventory import _local_path


class Release(Scratch):
    def test_blank_store_never_initialized_by_normal_commands(self):
        path = self.root / db.FILENAME
        path.touch()
        with patch("lablord.web.app.run") as start:
            for command in ("stats", "serve"):
                self.assertIn("uninitialized", self.command(command, status=1))
                self.assertEqual(path.stat().st_size, 0)
            start.assert_not_called()
    def test_retained_photo_files_block_reset_and_reseed(self):
        db.initialize(self.root)
        folder = self.root / "photos" / "original"
        folder.mkdir(parents=True)
        image = folder / "retained.jpg"
        image.write_bytes(b"private")
        with self.assertRaisesRegex(RuntimeError, "photos"):
            db.initialize(self.root, overwrite=True)
        with closing(db.connect(self.root)) as con:
            with self.assertRaisesRegex(core.RuleError, "photos"):
                seed.seed(con, force=True)
        self.assertEqual(image.read_bytes(), b"private")
    def test_seed_rotates_generation(self):
        with closing(db.connect(self.root)) as con:
            seed.seed(con)
            before = db.store_generation(con)
            self.assertTrue(before)
            seed.seed(con, force=True)
            self.assertNotEqual(before, db.store_generation(con))
    def test_bad_origin_preserves_headers(self):
        client = Client(create_app(self.root, demo=True))
        status, headers, _ = client.post("/login", headers={"Origin": "http://["})
        self.assertEqual(status, 403)
        self.assertEqual(headers["x-frame-options"], "DENY")
    def test_invalid_stock_return_path_falls_back(self):
        self.assertEqual(_local_path("http://["), "/")
    def test_internal_error_headers(self):
        app = create_app(self.root, demo=True)
        with patch("lablord.web.app.check_request", side_effect=RuntimeError("private detail")):
            status, headers, body = Client(app).get("/login")
        self.assertEqual(status, 500)
        self.assertNotIn("private detail", body)
        self.assertEqual(headers.get("cache-control"), "no-store")
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(headers.get("content-security-policy"), "frame-ancestors 'none'")
    def test_login_uses_escaped_shop_name(self):
        client = Client(create_app(self.root, "Lab & Shop", demo=True))
        self.assertEqual(client.get("/login")[2].count("Lab &amp; Shop"), 2)
    def test_quantity_bounds_on_new_and_existing_v5(self):
        with closing(db.connect(self.root)) as con:
            con.execute("INSERT INTO components(name, quantity) VALUES ('ok', 1000000000)")
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute("INSERT INTO components(name, quantity) VALUES ('bad', 1000000001)")
            con.execute("DROP TRIGGER IF EXISTS stock_update_range")
            con.commit()
        with closing(db.connect(self.root, create=False)) as con:
            for invalid in (1000000001, 0.5):
                with self.assertRaises(sqlite3.IntegrityError):
                    con.execute("UPDATE components SET quantity=?", (invalid,))
