import hashlib
import io
import shutil
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from lablord import backup, core, db, export, photos, seed
from helpers import Scratch, Seeded


class Backup(Scratch):
    def setUp(self):
        super().setUp()
        self.store = self.live
        self.archive = self.root / "archive"
        self.target = self.root / "restored"
        self.con = self.enterContext(closing(db.connect(self.store)))
        seed.seed(self.con)

    def test_private_snapshot_without_credentials(self):
        (self.store / ".operator").write_text("private")
        self.con.execute("PRAGMA journal_mode=WAL")
        with db.transaction(self.con):
            self.con.execute("UPDATE tickets SET model='updated' WHERE id=1")
        backup.create(self.con, self.archive)
        self.assertEqual({p.name for p in self.archive.iterdir()}, {db.FILENAME, "manifest.json"})
        backup.restore(self.archive, self.target)
        self.assertFalse((self.target / ".operator").exists())
        with closing(db.connect(self.target, create=False)) as restored:
            self.assertEqual(restored.execute("SELECT model FROM tickets WHERE id=1").fetchone()[0], "updated")
        for folder in (self.archive, self.target):
            for path in [folder, *folder.rglob("*")]:
                self.assertEqual(path.stat().st_mode & 0o077, 0)
        with self.assertRaises(FileExistsError):
            backup.create(self.con, self.archive)
        with self.assertRaises(FileExistsError):
            backup.restore(self.archive, self.target)
        self.assertTrue((self.target / db.FILENAME).exists())

    def original(self):
        from PIL import Image
        stream = io.BytesIO()
        Image.new("RGB", (40, 20), "red").save(stream, "PNG")
        stream.seek(0)
        row = photos.add_photo(self.con, 1, stream, "intake")
        return photos.path_for(self.con, row).relative_to(self.store)

    def test_only_referenced_originals(self):
        photo = self.original()
        (self.store / photo.parent / "orphan").write_bytes(b"orphan")
        backup.create(self.con, self.archive)
        self.assertEqual(list((self.archive / photo.parent).iterdir()), [self.archive / photo])
        self.assertFalse((self.archive / "photos/preview").exists())
        manifest = json.loads((self.archive / "manifest.json").read_text())
        for path in (Path(db.FILENAME), photo):
            self.assertEqual(manifest[str(path)], hashlib.sha256((self.archive / path).read_bytes()).hexdigest())

    def test_broken_link_rejected(self):
        self.original()
        self.con.execute("PRAGMA foreign_keys=OFF")
        with db.transaction(self.con):
            self.con.execute("UPDATE ticket_photos SET ticket_id=9999")
        with self.assertRaisesRegex(ValueError, "foreign key"):
            backup.create(self.con, self.archive)
        self.assertFalse(self.archive.exists())

    def test_invalid_original_rejected(self):
        photo = self.store / self.original()
        photo.write_bytes(b"broken")
        with self.assertRaises(ValueError):
            backup.create(self.con, self.archive)
        self.assertFalse(self.archive.exists())

    def test_restore_rebuilds_both_sizes_and_preserves_links(self):
        photo = self.original()
        self.assertEqual(self.run_cli("backup", str(self.archive))[0], 0)
        self.assertEqual(self.run_cli("restore", str(self.archive), "--to", str(self.target))[0], 0)
        self.assertEqual(self.run_cli("restore", str(self.archive), "--to", str(self.store))[0], 1)
        self.assertEqual((self.target / photo).read_bytes(), (self.store / photo).read_bytes())
        for kind in ("preview", "thumb"):
            self.assertTrue(any((self.target / "photos" / kind).iterdir()))
        with closing(db.connect(self.target, create=False)) as restored:
            sql = "SELECT * FROM ticket_photos"
            self.assertEqual(restored.execute(sql).fetchall(), self.con.execute(sql).fetchall())

    def test_restore_rebuilds_renditions_of_16_bit_grayscale_png(self):
        from PIL import Image

        image = Image.new("I;16", (1920, 1080), 16384)
        image.paste(Image.new("I;16", (960, 1080), 49152), (960, 0))
        stream = io.BytesIO()
        image.save(stream, "PNG")
        stream.seek(0)
        row = photos.add_photo(self.con, 1, stream, "intake", "Grayscale")
        other = core.get_ticket(self.con, 2)

        backup.create(self.con, self.archive)
        backup.restore(self.archive, self.target)
        with closing(db.connect(self.target, create=False)) as restored:
            self.assertEqual(core.get_ticket(restored, 2), other)
            self.assertEqual(photos.get_photo(restored, 1, row["id"]), row)
            self.assertEqual(photos.path_for(restored, row).read_bytes(), stream.getvalue())
        for kind, size in (("thumb", (320, 180)), ("preview", (1600, 900))):
            with Image.open(self.target / "photos" / kind / row["storage_key"]) as rendition:
                self.assertEqual((rendition.format, rendition.size), ("JPEG", size))
                levels = rendition.convert("L").tobytes()
                self.assertAlmostEqual(levels[0], 64, delta=2)
                self.assertAlmostEqual(levels[-1], 191, delta=2)

    def test_restore_rejects_bad_files(self):
        photo = self.original()
        backup.create(self.con, self.archive)
        original = self.archive / photo
        data = original.read_bytes()
        original.unlink()
        with self.assertRaises(FileNotFoundError):
            backup.restore(self.archive, self.target)
        original.symlink_to(self.store / photo)
        with self.assertRaises(ValueError):
            backup.restore(self.archive, self.target)
        original.unlink()
        original.write_bytes(bytes(len(data)))
        with self.assertRaisesRegex(ValueError, "checksum"):
            backup.restore(self.archive, self.target)
        original.write_bytes(data)
        (self.archive / db.FILENAME).write_bytes(b"corrupt")
        with self.assertRaisesRegex(ValueError, "checksum"):
            backup.restore(self.archive, self.target)
        self.assertFalse(self.target.exists())

    def test_snapshot_blocks_other_writers_until_original_copied(self):
        photo = self.original()
        other = self.enterContext(closing(db.connect(self.store, create=False)))
        other.execute("PRAGMA busy_timeout=0")
        copy = shutil.copyfile

        def competing_writer(src, dst):
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"), db.transaction(other):
                other.execute("DELETE FROM ticket_photos")
            with src.open("rb") as stream, self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                photos.add_photo(other, 1, stream, "other")
            return copy(src, dst)

        with patch.object(shutil, "copyfile", competing_writer):
            backup.create(self.con, self.archive)
        with db.transaction(other):
            other.execute("DELETE FROM ticket_photos")
            (self.store / photo).unlink()
        self.assertTrue((self.archive / photo).is_file())

    def test_cannot_join_existing_transaction(self):
        with db.transaction(self.con), self.assertRaises(ValueError):
            backup.create(self.con, self.archive)

    def test_invalid_key_cannot_create_unrestorable_backup(self):
        photo = self.store / self.original()
        photo.rename(photo.with_name("not-a-key"))
        with db.transaction(self.con):
            self.con.execute("UPDATE ticket_photos SET storage_key='not-a-key'")
        with self.assertRaisesRegex(ValueError, "storage key"):
            backup.create(self.con, self.archive)

    def test_manifest_must_cover_all_originals(self):
        photo = self.original()
        backup.create(self.con, self.archive)
        path = self.archive / "manifest.json"
        manifest = json.loads(path.read_text())
        del manifest[str(photo)]
        path.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "manifest"):
            backup.restore(self.archive, self.target)
        self.assertFalse(self.target.exists())


class Export(Seeded):
    def add_photo_metadata(self):
        with db.transaction(self.con):
            self.con.execute("""INSERT INTO ticket_photos
                (ticket_id, stage, caption, uploaded_at, storage_key, mime, size_bytes, sha256)
                VALUES (1, 'intake', 'board', datetime('now'), ?, 'image/png', 123, ?)""",
                ("a" * 32, "b" * 64))

    def test_json_preserves_every_table_including_photo_metadata(self):
        self.add_photo_metadata()
        out = self.root / "backup.json"
        self.command("export", "--out", str(out))
        self.assertEqual(out.stat().st_mode & 0o777, 0o600)
        data = json.loads(out.read_text())
        self.assertEqual(data["schema_version"], db.SCHEMA_VERSION)
        tables = self.con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
        for (table,) in tables:
            rows = self.con.execute(f"SELECT * FROM {table}")
            self.assertCountEqual(data[table], [dict(row) for row in rows], table)

    def test_sql_restores_data_and_retired_ids(self):
        self.add_photo_metadata()
        retired = core.add_customer(self.con, "Deleted")
        core.delete_customer(self.con, retired)
        out = self.root / "x.sql"
        self.command("export", "--out", str(out))
        text = out.read_text()
        transaction, _, _ = text.rpartition("COMMIT;")
        self.assertIn(f"PRAGMA user_version={db.SCHEMA_VERSION};", transaction)
        for enabled in (0, 1):
            with self.subTest(foreign_keys=enabled):
                con = sqlite3.connect(":memory:")
                self.addCleanup(con.close)
                con.execute(f"PRAGMA foreign_keys={enabled}")
                con.executescript(text)
                self.assertEqual(con.execute("PRAGMA foreign_keys").fetchone()[0], 1)
                self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
                self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(con.execute("PRAGMA foreign_key_check").fetchall(), [])
                for table, order in export.TABLES:
                    sql = f"SELECT * FROM {table} ORDER BY {order}"
                    self.assertEqual(con.execute(sql).fetchall(), [tuple(row) for row in self.con.execute(sql)])
                self.assertGreater(core.add_customer(con, "New"), retired)

    def test_export_refuses_live_database(self):
        error = self.command("export", "--out", str(self.root / db.FILENAME), status=1)
        self.assertIn("refusing to overwrite the live database", error)
        self.assertEqual(len(self.cli_json("tickets", "list")), 6)

    def test_sql_export_refuses_nul_without_replacing_backup(self):
        core.add_customer(self.con, "A", notes="before\0after")
        path = self.root / "backup.sql"
        path.write_text("previous")
        with self.assertRaisesRegex(ValueError, "zero byte"):
            export.export(self.con, path)
        self.assertEqual(path.read_text(), "previous")
