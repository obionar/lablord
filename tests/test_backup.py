import hashlib
import io
import shutil
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from lablord import backup, core, db, devices, export, photos, seed
from helpers import Scratch, Seeded


def contents(folder):
    return {p.relative_to(folder): hashlib.sha256(p.read_bytes()).digest() for p in folder.rglob("*") if p.is_file()}


class ArchiveProtection(Scratch):
    def test_legacy_archive_cannot_be_a_working_store(self):
        with closing(sqlite3.connect(self.root / db.FILENAME)) as con:
            con.executescript(db.SCHEMA + db.MIGRATE_4_TO_5)
            backup.create(con, self.live)
        before = contents(self.live)
        commands = (("stats", "--json"), ("customers", "add", "--name", "No"),
                    ("seed", "--force", "--yes"), ("init", "--force", "--yes"),
                    ("init", "--demo", "--force", "--yes"), ("backup", str(self.root / "copy")))
        for index, args in enumerate(commands):
            with self.subTest(args=args):
                archive = self.root / f"archive-{index}"
                shutil.copytree(self.live, archive)
                code, _, err = self.run_cli("--data-dir", str(archive), *args)
                self.assertEqual(contents(archive), before)
                self.assertEqual(code, 1, err)
                self.assertIn("restore", err)

    def test_restore_cannot_write_into_its_own_archive(self):
        with closing(db.connect(self.root)) as con:
            backup.create(con, self.live)
        with self.assertRaisesRegex(ValueError, "archive"):
            backup.restore(self.live, self.live / "nested")
        self.assertFalse((self.live / "nested").exists())

    def test_direct_archive_open_and_reset_are_blocked(self):
        with closing(db.connect(self.root)) as con:
            backup.create(con, self.live)
        before = contents(self.live)
        self.demo.mkdir()
        (self.demo / db.FILENAME).symlink_to(self.live / db.FILENAME)
        hardlink = self.root / "alias"
        hardlink.mkdir()
        (hardlink / db.FILENAME).hardlink_to(self.live / db.FILENAME)
        for folder in (self.live, self.demo, hardlink):
            with self.subTest(folder=folder):
                with self.assertRaisesRegex(RuntimeError, "restore"):
                    db.connect(folder, create=False).close()
                with self.assertRaisesRegex(RuntimeError, "restore"):
                    db.initialize(folder, overwrite=True)
        self.assertEqual(contents(self.live), before)


def historical_schema(version):
    migrations = (db.MIGRATE_4_TO_5, db.MIGRATE_5_TO_6, db.MIGRATE_6_TO_7, db.MIGRATE_7_TO_8, db.MIGRATE_8_TO_9)
    return db.SCHEMA + "".join(migrations[:version - 4])


class SchemaChecks(Scratch):
    def test_cli_backup_preserves_raw_formats_and_restores_migrate_with_photos_and_history(self):
        from PIL import Image

        stream = io.BytesIO()
        Image.new("RGB", (40, 20), "blue").save(stream, "PNG")
        for version in (5, 6, 7, 8, 9):
            with self.subTest(version=version):
                store = self.root / str(version)
                store.mkdir()
                archive = self.root / f"archive-{version}"
                target = self.root / f"target-{version}"
                with closing(sqlite3.connect(store / db.FILENAME)) as con:
                    con.row_factory = sqlite3.Row
                    con.executescript(historical_schema(version) + """
                        INSERT INTO customers(name) VALUES ('Δοκιμή');
                        INSERT INTO tickets(customer_id, model, serial) VALUES (1, 'Amp', '001');
                        INSERT INTO components(name, quantity) VALUES ('Jack', 4);
                        INSERT INTO ticket_parts VALUES (1, 1, 2);
                    """)
                    if version >= 8:
                        con.executescript("""
                            INSERT INTO device_models(id, model, model_key) VALUES (10, 'Amp', 'amp');
                            INSERT INTO ticket_devices VALUES (1, 10);
                        """)
                    if version >= 9:
                        con.executescript("INSERT INTO device_models(model, model_key, archived) "
                                          "VALUES ('Retired', 'retired', 1)")
                    stream.seek(0)
                    photo = photos.add_photo(con, 1, stream, "intake", "Αρχική εικόνα")
                before = contents(store)
                code, _, err = self.run_cli("--data-dir", str(store), "backup", str(archive))
                self.assertEqual(code, 0, err)
                self.assertEqual(contents(store), before)
                snapshot = contents(archive)
                backup.restore(archive, target)
                with closing(sqlite3.connect(target / db.FILENAME)) as raw:
                    self.assertEqual(raw.execute("PRAGMA user_version").fetchone()[0], version)
                    self.assertTrue(db.store_generation(raw))
                with closing(db.connect(target, create=False)) as con:
                    core.set_status(con, 1, "closed")
                    history = con.execute("SELECT * FROM record_history ORDER BY id").fetchall()
                    self.assertGreater(len(history), 1)
                    after = backup.create(con, self.root / f"after-{version}")
                again = backup.restore(after, self.root / f"again-{version}")
                with closing(db.connect(again, create=False)) as con:
                    self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
                    self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                    self.assertFalse(con.execute("PRAGMA foreign_key_check").fetchall())
                    self.assertEqual(con.execute("SELECT * FROM record_history ORDER BY id").fetchall(), history)
                    self.assertEqual(core.get_customer(con, 1)["name"], "Δοκιμή")
                    self.assertEqual(core.get_ticket(con, 1)["serial"], "001")
                    self.assertEqual(core.list_ticket_parts(con, 1)[0]["quantity"], 2)
                    linked = con.execute("SELECT m.id, model, archived FROM ticket_devices td JOIN device_models m "
                                         "ON m.id=td.model_id WHERE ticket_id=1").fetchone()
                    self.assertEqual(tuple(linked), (10 if version >= 8 else 1, "Amp", 0))
                    if version >= 9:
                        self.assertEqual(con.execute("SELECT model FROM device_models WHERE archived=1").fetchone()[0],
                                         "Retired")
                    restored = photos.get_photo(con, 1, photo["id"])
                    self.assertEqual(restored["caption"], "Αρχική εικόνα")
                    self.assertEqual(photos.path_for(con, restored).read_bytes(), stream.getvalue())
                self.assertEqual(contents(archive), snapshot)

    def test_cli_backup_rejects_missing_table_without_upgrading_first(self):
        with closing(sqlite3.connect(self.root / db.FILENAME)) as con:
            con.executescript(historical_schema(5) + "DROP TABLE ticket_parts")
        before = contents(self.root)
        self.assertIn("ticket_parts", self.command("backup", str(self.live), status=1))
        self.assertEqual(contents(self.root), before)

    def test_incomplete_stores_fail_backup_and_checksummed_restore(self):
        cases = (
            (5, "DROP TABLE ticket_parts"),
            (6, "ALTER TABLE tickets DROP COLUMN diagnosis_report"),
            (7, "DROP TABLE record_history"),
            (7, "DELETE FROM record_history"),
            (8, "DROP TABLE ticket_parts"),
            (8, "ALTER TABLE ticket_photos RENAME COLUMN mime TO missing"),
            (8, "DROP TABLE ticket_devices; CREATE TABLE ticket_devices ("
                "ticket_id INTEGER PRIMARY KEY, model_id INTEGER NOT NULL)"),
            (8, "DROP TABLE ticket_devices; CREATE TABLE ticket_devices ("
                "ticket_id INTEGER PRIMARY KEY REFERENCES tickets(id) ON DELETE CASCADE, "
                "model_id INTEGER REFERENCES device_models(id)); INSERT INTO tickets DEFAULT VALUES; "
                "INSERT INTO ticket_devices VALUES (1, NULL)"),
            (8, "DROP INDEX device_path"),
            (8, "INSERT INTO tickets(brand) VALUES ('Brand')"),
            (8, "INSERT INTO tickets(brand, model) VALUES ('Brand', 'Amp'); "
                "INSERT INTO device_models(model, model_key) VALUES ('Amp', 'amp'); "
                "INSERT INTO ticket_devices VALUES (1, 1)"),
            (8, "INSERT INTO tickets(model) VALUES ('Amp'); "
                "INSERT INTO device_models(model, model_key) VALUES ('Other', 'other'); "
                "INSERT INTO ticket_devices VALUES (1, 1)"),
            (8, "INSERT INTO tickets(model) VALUES ('Amp'); "
                "INSERT INTO device_models(model, model_key) VALUES ('Amp', 'other'); "
                "INSERT INTO ticket_devices VALUES (1, 1)"),
            (8, "INSERT INTO tickets(device_type) VALUES ('  '); "
                "INSERT INTO device_models(model, model_key) VALUES ('', ''); "
                "INSERT INTO ticket_devices VALUES (1, 1)"),
            (8, "INSERT INTO tickets(serial) VALUES (CAST(x'80' AS TEXT))"),
            (8, "PRAGMA user_version=9"),
            (8, "ALTER TABLE device_models ADD COLUMN archived INTEGER NOT NULL DEFAULT 0"),
            # A damaged schema can lack the CHECK: even unused models must have valid flags.
            (8, "ALTER TABLE device_models ADD COLUMN archived INTEGER NOT NULL DEFAULT 0; "
                "PRAGMA user_version=9; INSERT INTO device_models(model, model_key, archived) VALUES ('Amp','amp',2)"),
            (9, "INSERT INTO tickets(model) VALUES ('Amp'); "
                "INSERT INTO device_models(model, model_key, archived) VALUES ('Amp', 'amp', 1); "
                "INSERT INTO ticket_devices VALUES (1, 1)"),
            (9, "PRAGMA user_version=10"),
            *((version, damage) for version in (8, 9) for damage in (
                "INSERT INTO device_models(model, model_key) VALUES ('  ', '')",
                "INSERT INTO device_models(model, model_key) VALUES ('Amp', 'wrong')",
                "INSERT INTO device_types(name, name_key) VALUES ('Stage', 'wrong')",
                "INSERT INTO device_brands(name, name_key) VALUES ('   ', '')",
                "INSERT INTO device_brands(name, name_key) VALUES ('Brand', 'wrong'); "
                "INSERT INTO device_models(brand_id, model, model_key) VALUES (1, '', '')",
            )),
            *((8, f"ALTER TABLE device_models ADD COLUMN archived {definition}; PRAGMA user_version=9")
              for definition in ("INTEGER NOT NULL DEFAULT 1 CHECK (archived IN (0,1))",
                                 "INTEGER NOT NULL", "TEXT NOT NULL DEFAULT 0", "INTEGER DEFAULT 0")),
        )
        for index, (version, damage) in enumerate(cases):
            store = self.root / str(index)
            store.mkdir()
            path = store / db.FILENAME
            with closing(sqlite3.connect(path)) as con:
                con.executescript(historical_schema(version) + damage)
                self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertFalse(con.execute("PRAGMA foreign_key_check").fetchall())
                with self.subTest(operation="backup", damage=damage):
                    dest = store / "backup"
                    before = contents(store)
                    with self.assertRaisesRegex(ValueError, "backup"):
                        backup.create(con, dest)
                    self.assertFalse(dest.exists())
                    self.assertEqual(contents(store), before)
            # Simulate an archive produced by an older, less strict writer.
            (store / "manifest.json").write_text(json.dumps({db.FILENAME: hashlib.sha256(path.read_bytes()).hexdigest()}))
            before = contents(store)
            with self.subTest(operation="restore", damage=damage):
                dest = self.root / f"restore-{index}"
                with self.assertRaisesRegex(ValueError, "backup"):
                    backup.restore(store, dest)
                self.assertFalse(dest.exists())
                self.assertEqual(contents(store), before)


class Backup(Scratch):
    def setUp(self):
        super().setUp()
        self.store = self.live
        self.archive = self.root / "archive"
        self.target = self.root / "restored"
        self.con = self.enterContext(closing(db.connect(self.store)))
        seed.seed(self.con)

    def test_snapshot_preserves_normalized_partial_and_blank_device_paths(self):
        cid = core.add_customer(self.con, "Customer")
        first = core.create_ticket(self.con, cid, device_type="Café Straße")
        second = core.create_ticket(self.con, cid, device_type="  CAFE\u0301   STRASSE ")
        blank = core.create_ticket(self.con, cid, model=" \t ")
        before = contents(self.store)
        backup.create(self.con, self.archive)
        self.assertEqual(contents(self.store), before)
        backup.restore(self.archive, self.target)
        with closing(db.connect(self.target, create=False)) as restored:
            links = dict(restored.execute("SELECT ticket_id, model_id FROM ticket_devices"))
            self.assertEqual(links[first], links[second])
            self.assertNotIn(blank, links)
            self.assertTrue(any(not model["tickets"] for model in devices.catalogue(restored)))

    def test_private_snapshot_without_credentials(self):
        (self.store / ".operator").write_text("private")
        self.con.execute("PRAGMA journal_mode=WAL")
        core.edit_ticket(self.con, 1, model="updated")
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

    def test_each_restore_renews_only_the_staged_copy_generation(self):
        generation = db.store_generation(self.con)
        self.assertTrue(generation)
        backup.create(self.con, self.archive)
        before = contents(self.archive)
        generations = {generation}
        for dest in (self.target, self.demo):
            backup.restore(self.archive, dest)
            with closing(sqlite3.connect(dest / db.FILENAME)) as con:
                fresh = db.store_generation(con)
                self.assertTrue(fresh)
                self.assertNotIn(fresh, generations)
                generations.add(fresh)
        self.assertEqual(contents(self.archive), before)
        self.assertEqual(db.store_generation(self.con), generation)

    def test_failed_generation_renewal_never_publishes(self):
        backup.create(self.con, self.archive)
        before = contents(self.archive)

        def fail(con):
            self.assertFalse((self.target / db.FILENAME).exists())
            raise RuntimeError("generation error")

        with patch.object(db, "renew_generation", fail), self.assertRaisesRegex(RuntimeError, "generation error"):
            backup.restore(self.archive, self.target)
        self.assertFalse(self.target.exists())
        self.assertEqual(contents(self.archive), before)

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
            with self.assertRaisesRegex(RuntimeError, "restore"):
                db.connect(self.archive, create=False).close()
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
