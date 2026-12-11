import hashlib
import io
import shutil
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from lablord import backup, db, photos, seed


class Backup(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = root / "store"
        self.archive = root / "archive"
        self.target = root / "restored"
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
        backup.create(self.con, self.archive)
        backup.restore(self.archive, self.target)
        self.assertEqual((self.target / photo).read_bytes(), (self.store / photo).read_bytes())
        for kind in ("preview", "thumb"):
            self.assertTrue(any((self.target / "photos" / kind).iterdir()))
        with closing(db.connect(self.target, create=False)) as restored:
            sql = "SELECT * FROM ticket_photos"
            self.assertEqual(restored.execute(sql).fetchall(), self.con.execute(sql).fetchall())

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
