import io
import sqlite3
from contextlib import closing
from unittest.mock import patch

from PIL import Image

from lablord import core, db, inventory, photos, seed
from helpers import Store


class Photos(Store):
    def setUp(self):
        super().setUp()
        self.cid = core.add_customer(self.con, "Lee")
        self.tid = core.create_ticket(self.con, self.cid)

    def test_v4_upgrade_preserves_repair(self):
        old = self.root / "v4"
        old.mkdir()
        with closing(sqlite3.connect(old / db.FILENAME)) as source:
            source.executescript(db.SCHEMA)
            source.execute("INSERT INTO customers(id,name) VALUES (?, 'Lee')", (self.cid,))
            source.execute("INSERT INTO tickets(id,customer_id) VALUES (?,?)", (self.tid, self.cid))
            source.commit()
        con = db.connect(old, create=False)
        self.addCleanup(con.close)
        self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
        self.assertEqual(core.get_ticket(con, self.tid)["customer_id"], self.cid)
        self.assertEqual(con.execute("SELECT * FROM ticket_photos").fetchall(), [])

    def image(self, fmt="PNG", **options):
        data = io.BytesIO()
        Image.new("RGB", (640, 320), "blue").save(data, fmt, **options)
        return data.getvalue()

    def test_upload_and_retry_on_closed_repair(self):
        with self.con:
            self.con.execute("UPDATE tickets SET closed=1, paid=1")
        before = core.get_ticket(self.con, self.tid)
        data = self.image()
        row = photos.add_photo(self.con, self.tid, io.BytesIO(data), "final", " Ready ")
        self.assertEqual(row["caption"], "Ready")
        self.assertEqual(row["mime"], "image/png")
        self.assertEqual(row["size_bytes"], len(data))
        path = photos.path_for(self.con, row)
        self.assertEqual(path, self.root / "photos" / "original" / row["storage_key"])
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(photos.add_photo(self.con, self.tid, io.BytesIO(data), "final"), row)
        other = photos.add_photo(self.con, self.tid, io.BytesIO(data), "other")
        self.assertNotEqual(other["storage_key"], row["storage_key"])
        self.assertEqual(photos.list_photos(self.con, self.tid), [row, other])
        self.assertEqual(before, core.get_ticket(self.con, self.tid))
        with self.assertRaises(inventory.NotFound):
            photos.get_photo(self.con, core.create_ticket(self.con, self.cid), row["id"])

    def test_duplicate_requires_intact_original(self):
        data = self.image()
        for stage, damaged in (("intake", data[:-1]), ("during", b"!" + data[1:]),
                               ("final", data + b"!"), ("other", None)):
            with self.subTest(stage=stage):
                row = photos.add_photo(self.con, self.tid, io.BytesIO(data), stage)
                path = photos.path_for(self.con, row)
                path.rename(self.root / stage)
                if damaged is not None:
                    path.write_bytes(damaged)
                before = self.con.total_changes
                with self.assertRaisesRegex(inventory.ValidationError, "original"):
                    photos.add_photo(self.con, self.tid, io.BytesIO(data), stage)
                self.assertEqual(self.con.total_changes, before)
                self.assertEqual(path.read_bytes() if path.exists() else None, damaged)
                self.assertEqual(photos.get_photo(self.con, self.tid, row["id"]), row)

    def test_duplicate_cannot_change_caption(self):
        data = self.image()
        row = photos.add_photo(self.con, self.tid, io.BytesIO(data), "final", "Ready")
        before = self.con.total_changes
        for caption in ("New caption", ""):
            with self.assertRaisesRegex(inventory.ValidationError, "caption"):
                photos.add_photo(self.con, self.tid, io.BytesIO(data), "final", caption)
        self.assertEqual(self.con.total_changes, before)
        self.assertEqual(photos.list_photos(self.con, self.tid), [row])

    def test_force_cannot_orphan_photos(self):
        row = photos.add_photo(self.con, self.tid, io.BytesIO(self.image()), "final")
        with self.assertRaises(core.RuleError):
            seed.seed(self.con, force=True)
        with self.assertRaisesRegex(RuntimeError, "photos"):
            db.initialize(self.root, overwrite=True)
        con = db.connect(self.root, create=False)
        self.addCleanup(con.close)
        self.assertEqual(photos.list_photos(con, self.tid), [row])

    def test_cascade_rejects_replaced_photo(self):
        row = photos.add_photo(self.con, self.tid, io.BytesIO(self.image()), "intake")
        _, before = core.customer_cascade_scope(self.con, self.cid)
        photos.delete_photo(self.con, self.tid, row["id"], photos.snapshot(row))
        photos.add_photo(self.con, self.tid, io.BytesIO(self.image()), "final")
        with self.assertRaises(core.RuleError):
            core.delete_customer(self.con, self.cid, cascade=True, expected_cascade=before)
        self.assertEqual(core.get_ticket(self.con, self.tid)["customer_id"], self.cid)

    def test_cli_delete_retention_warnings(self):
        photos.add_photo(self.con, self.tid, io.BytesIO(self.image()), "intake")
        for args in (("tickets", "delete", str(self.tid)),
                     ("customers", "delete", str(self.cid), "--cascade")):
            with self.subTest(args=args):
                with patch("sys.stdin.isatty", return_value=False):
                    prompt = self.command(*args, status=1)
                review = self.command(*args, "--yes", status=1)
                for text in (prompt, review):
                    self.assertIn("photo reference", text)
                    self.assertIn("files remain", text)
                    self.assertIn("photos-cleanup", text)
                    self.assertIn("backups", text)
        unlink = self.command("customers", "delete", str(self.cid), "--yes", status=1)
        self.assertIn("captions", unlink)
        self.assertIn("backups", unlink)
        self.assertNotIn("photos-cleanup", unlink)

    def test_cli_ticket_deletion_requires_current_photo_review(self):
        row = photos.add_photo(self.con, self.tid, io.BytesIO(self.image()), "intake")
        args = ("tickets", "delete", str(self.tid), "--yes")
        self.command(*args, status=1)
        before = self.cli_json("tickets", "show", str(self.tid))
        self.assertEqual(before["photo_count"], 1)
        photos.edit_photo(self.con, self.tid, row["id"], "intake", "changed", photos.snapshot(row))
        current = self.cli_json("tickets", "show", str(self.tid))
        self.command(*args, "--expected-photos", current["photo_snapshot"], status=1)
        args += ("--expected-revision", current["delete_revision"])
        self.command(*args, status=1)
        self.command(*args, "--expected-photos", before["photo_snapshot"], status=1)
        self.command(*args, "--expected-photos", current["photo_snapshot"])
        self.assertEqual(self.con.execute("SELECT count(*) FROM ticket_photos").fetchone()[0], 0)

    def test_cli_customer_unlink_preserves_photos_after_review(self):
        row = photos.add_photo(self.con, self.tid, io.BytesIO(self.image()), "intake")
        details = self.cli_json("customers", "show", str(self.cid))
        self.assertEqual(details["photo_count"], 1)
        args = ("customers", "delete", str(self.cid), "--yes")
        self.command(*args, status=1)
        self.command(*args, "--expected-cascade", details["cascade_snapshot"])
        self.assertIsNone(core.get_ticket(self.con, self.tid)["customer_id"])
        self.assertEqual(photos.list_photos(self.con, self.tid), [row])
        self.assertTrue(photos.path_for(self.con, row).is_file())

    def test_reject_invalid_upload_before_writes(self):
        for data, stage, caption in [(b"bad", "other", ""), (self.image("GIF"), "other", ""),
                                     (self.image("JPEG")[:-30], "other", ""),
                                     (self.image(), "bad", ""), (self.image(), "other", "a\0b"),
                                     (self.image() + bytes(photos.MAX_BYTES), "other", "")]:
            with self.assertRaises(inventory.ValidationError):
                photos.add_photo(self.con, self.tid, io.BytesIO(data), stage, caption)
        self.assertFalse((self.root / "photos").exists())
        self.assertEqual(photos.list_photos(self.con, self.tid), [])

    def test_regenerate_private_oriented_derivatives(self):
        exif = Image.Exif()
        exif[274], exif[271] = 6, "private"
        for fmt in ("WEBP", "JPEG"):
            data = self.image(fmt, exif=exif.tobytes())
            row = photos.add_photo(self.con, self.tid, io.BytesIO(data), "during")
            self.assertEqual(row["mime"], "image/" + fmt.lower())
            for kind, bound in (("thumb", 320), ("preview", 1600)):
                path = photos.path_for(self.con, row, kind)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                path.unlink()
                with Image.open(photos.path_for(self.con, row, kind)) as image:
                    self.assertEqual(image.format, "JPEG")
                    self.assertEqual(image.height, min(bound, 640))
                    self.assertLess(image.width, image.height)
                    self.assertFalse(image.getexif())
            self.assertEqual(photos.path_for(self.con, row).read_bytes(), data)

    def test_stale_edit_delete_and_duplicate_move(self):
        data = self.image()
        row = photos.add_photo(self.con, self.tid, io.BytesIO(data), "other")
        photos.add_photo(self.con, self.tid, io.BytesIO(data), "final")
        paths = [photos.path_for(self.con, row, kind) for kind in ("original", "preview", "thumb")]
        args = (self.con, self.tid, row["id"])
        stale = photos.snapshot(row)
        with self.assertRaises(inventory.ValidationError):
            photos.edit_photo(*args, "final", "", stale)
        second = db.connect(self.root)
        self.addCleanup(second.close)
        updated = photos.edit_photo(second, self.tid, row["id"], "during", "new", stale)
        with self.assertRaises(inventory.ValidationError):
            photos.edit_photo(*args, "during", "old", stale)
        with self.assertRaises(inventory.ValidationError):
            photos.delete_photo(*args, stale)
        self.assertEqual(photos.get_photo(*args), updated)
        self.assertTrue(all(path.exists() for path in paths))
        photos.delete_photo(*args, photos.snapshot(updated))
        self.assertFalse(any(path.exists() for path in paths))
        with self.assertRaises(inventory.NotFound):
            photos.get_photo(*args)

    def test_explicit_cleanup_only_after_commit(self):
        data = self.image()
        row = photos.add_photo(self.con, self.tid, io.BytesIO(data), "other")
        path = photos.path_for(self.con, row)
        stray = path.parent / "notes"
        stray.write_text("keep")
        link = path.parent / ("1" * 32)
        link.symlink_to(stray)
        with self.assertRaises(inventory.ValidationError):
            with db.transaction(self.con):
                photos.delete_photo(self.con, self.tid, row["id"], photos.snapshot(row))
                photos.reconcile(self.con)
        self.assertEqual(photos.list_photos(self.con, self.tid), [row])
        self.assertEqual(path.read_bytes(), data)
        with patch("lablord.photos.os.fsync", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                photos.add_photo(self.con, self.tid, io.BytesIO(data), "during")
        self.assertEqual(photos.list_photos(self.con, self.tid), [row])
        photos.reconcile(self.con)
        self.assertEqual(set(path.parent.iterdir()), {path, link, stray})
        with self.con:
            self.con.execute("DELETE FROM tickets WHERE id=?", (self.tid,))
        self.assertTrue(path.exists())
        self.assertEqual(photos.list_photos(self.con, self.tid), [])
        photos.reconcile(self.con)
        self.assertEqual(set(path.parent.iterdir()), {link, stray})

    def test_incomplete_png_is_never_published(self):
        with self.assertRaises(inventory.ValidationError):
            photos.add_photo(self.con, self.tid, io.BytesIO(self.image()[:-12]), "other")

    def test_bad_key_or_symlink_never_escapes_store(self):
        row = photos.add_photo(self.con, self.tid, io.BytesIO(self.image()), "final")
        with self.assertRaises(inventory.ValidationError):
            photos.path_for(self.con, dict(row, storage_key="../../lablord.db"))
        (self.root / "photos" / "preview").symlink_to(self.root)
        with self.assertRaises(inventory.ValidationError):
            photos.path_for(self.con, row, "preview")
        self.assertFalse((self.root / row["storage_key"]).exists())

    def test_interrupted_preview_staging_can_be_reconciled(self):
        row = photos.add_photo(self.con, self.tid, io.BytesIO(self.image()), "final")
        folder = self.root / "photos" / "preview"
        folder.mkdir()
        pending = folder / (".pending-" + row["storage_key"])
        pending.write_bytes(b"incomplete")
        self.assertEqual(photos.reconcile(self.con), 1)
        self.assertFalse(pending.exists())
        self.assertTrue(photos.path_for(self.con, row).exists())

    def test_limit_pixels_before_decoding(self):
        import struct
        import zlib
        data = bytearray(self.image())
        struct.pack_into(">II", data, 16, 10_000, 5_001)
        struct.pack_into(">I", data, 29, zlib.crc32(data[12:29]))
        with self.assertRaisesRegex(inventory.ValidationError, "megapixels"):
            photos.add_photo(self.con, self.tid, io.BytesIO(data), "other")

    def test_invalid_key_type_is_rejected(self):
        with self.assertRaises(inventory.ValidationError):
            photos.path_for(self.con, {"storage_key": b"not-a-key"})

    def test_bad_metadata_blocks_cleanup(self):
        row = photos.add_photo(self.con, self.tid, io.BytesIO(self.image()), "final")
        path = photos.path_for(self.con, row)
        with self.con:
            self.con.execute("UPDATE ticket_photos SET storage_key='invalid'")
        with self.assertRaises(inventory.ValidationError):
            photos.reconcile(self.con)
        self.assertTrue(path.exists())
