import json
from datetime import datetime, timedelta, timezone
from unittest import mock

from lablord import core, db, seed
from helpers import Scratch


class InitAndDemo(Scratch):
    def test_creation_refuses_orphan_sidecars_before_touching_storage(self):
        for suffix in ("-wal", "-shm", "-journal"):
            for args in (("init",), ("init", "--demo"), ("init", "--force", "--yes"),
                         ("seed",), ("seed", "--force", "--yes"), None):
                with self.subTest(suffix=suffix, args=args):
                    folder = self.root / (str(args) + suffix)
                    folder.mkdir()
                    sidecar = folder / (db.FILENAME + suffix)
                    sidecar.write_bytes(b"recover me")
                    if args:
                        code, _, err = self.run_cli("--data-dir", str(folder), *args)
                        self.assertEqual(code, 1, err)
                        self.assertIn("sidecar", err)
                    else:
                        with self.assertRaisesRegex(RuntimeError, "sidecar"):
                            db.connect(folder).close()
                    self.assertEqual(list(folder.iterdir()), [sidecar])
                    self.assertEqual(sidecar.read_bytes(), b"recover me")

    def test_creation_refuses_dangling_database_symlink(self):
        for args in (("init",), ("init", "--force", "--yes"), ("seed",),
                     ("seed", "--force", "--yes"), ("stats",), None):
            with self.subTest(args=args):
                folder = self.root / str(args)
                recovery = folder / "recovery"
                recovery.mkdir(parents=True)
                link = folder / db.FILENAME
                target = recovery / "missing.db"
                link.symlink_to(target)
                sidecars = {target.name + suffix: b"recover me" for suffix in ("-wal", "-shm", "-journal")}
                for name, data in sidecars.items():
                    (recovery / name).write_bytes(data)
                if args:
                    code, _, err = self.run_cli("--data-dir", str(folder), *args)
                    self.assertEqual(code, 1, err)
                    self.assertIn("symlink", err)
                else:
                    with self.assertRaisesRegex(RuntimeError, "symlink"):
                        db.connect(folder).close()
                self.assertEqual(link.readlink(), target)
                self.assertEqual({p.name: p.read_bytes() for p in recovery.iterdir()}, sidecars)

    def test_forced_init_refuses_dangling_symlink_before_staging(self):
        link = self.root / db.FILENAME
        target = self.root / "missing.db"
        link.symlink_to(target)
        with self.assertRaisesRegex(RuntimeError, "symlink"):
            db.initialize(self.root, populate=lambda con: self.fail("started staging"), overwrite=True)
        self.assertEqual(link.readlink(), target)
        self.assertFalse(target.exists())

    def test_init_rechecks_for_sidecars_before_publication(self):
        sidecar = self.live / (db.FILENAME + "-wal")
        with self.assertRaisesRegex(RuntimeError, "sidecar"):
            db.initialize(self.live, populate=lambda con: sidecar.write_bytes(b"recover me"))
        self.assertEqual(list(self.live.iterdir()), [sidecar])
        self.assertEqual(sidecar.read_bytes(), b"recover me")

    def test_real_init_creates_empty_database(self):
        code, out, err = self.run_cli("init")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("initialized real database", out)
        con = db.connect(self.live)
        self.addCleanup(con.close)
        for table in seed.DEMO_COLUMNS:
            self.assertEqual(con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
        self.assertFalse(self.demo.exists())

    def test_demo_init_imports_six_month_fixture(self):
        code, out, err = self.run_cli("init", "--demo")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("initialized demo database", out)
        self.assertFalse(self.live.exists())
        con = db.connect(self.demo)
        self.addCleanup(con.close)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM customers").fetchone()[0], 65)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM tickets").fetchone()[0], 183)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM components").fetchone()[0], 57)
        self.assertGreater(con.execute("SELECT COUNT(*) FROM ticket_parts").fetchone()[0], 0)
        self.assertEqual(con.execute("PRAGMA foreign_key_check").fetchall(), [])

        dates = [datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S").date()
                 for row in con.execute("SELECT created_at FROM tickets")]
        self.assertEqual(len(set(dates)), 183)
        self.assertEqual(max(dates), datetime.now(timezone.utc).date() - timedelta(days=1))
        self.assertGreaterEqual((max(dates) - min(dates)).days, 180)
        self.assertLessEqual((max(dates) - min(dates)).days, 184)

        self.assertEqual(con.execute(
            "SELECT COUNT(*) FROM tickets t JOIN customers c ON t.customer_id=c.id WHERE t.created_at<c.created_at"
        ).fetchone()[0], 0)

    def test_init_refuses_overwrite_and_force_starts_fresh(self):
        self.assertEqual(self.run_cli("init", "--demo")[0], 0)
        con = db.connect(self.demo)
        core.add_customer(con, "Extra")
        con.close()
        code, _, err = self.run_cli("init", "--demo")
        self.assertEqual(code, 1)
        self.assertIn("already exists", err)
        code, _, err = self.run_cli("init", "--demo", "--force")
        self.assertEqual(code, 1)
        self.assertIn("--yes", err)
        self.assertEqual(self.run_cli("init", "--demo", "--force", "--yes")[0], 0)
        con = db.connect(self.demo)
        self.addCleanup(con.close)
        self.assertEqual(con.execute("SELECT MIN(id) FROM customers").fetchone()[0], 1)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM customers").fetchone()[0], 65)

    def test_failed_demo_import_keeps_existing_database(self):
        alternate = str(self.root / "alternate")
        self.assertEqual(self.run_cli("--data-dir", alternate, "init")[0], 0)
        con = db.connect(alternate)
        core.add_customer(con, "Keep me")
        con.close()
        bad = self.root / "bad.json"
        corrupt = json.loads(seed.DEMO_FIXTURE.read_text(encoding="utf-8"))
        corrupt["ticket_parts"][-1]["component_id"] = 99999
        bad.write_text(json.dumps(corrupt), encoding="utf-8")
        with mock.patch.object(seed, "DEMO_FIXTURE", bad):
            code, _, err = self.run_cli("--data-dir", alternate, "init", "--demo", "--force", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("invalid demo fixture", err)
        con = db.connect(alternate)
        self.addCleanup(con.close)
        self.assertEqual(con.execute("SELECT name FROM customers").fetchone()[0], "Keep me")

    def test_demo_command_initializes_once_and_runs_server(self):
        def fake_server(data_dir, port, *, ready, unix_socket, demo=False):
            self.assertTrue(demo)
            self.assertEqual(data_dir, self.demo)
            self.assertIsNone(unix_socket)
            self.assertTrue((data_dir / db.FILENAME).is_file())
            ready(f"http://127.0.0.1:{port}")
            return 0

        with mock.patch("lablord.web.app.run", side_effect=fake_server) as run:
            code, out, err = self.run_cli("demo", "--no-browser", "--port", "8123")
            self.assertEqual(run.call_args.args, (self.demo, 8123))
        self.assertEqual((code, err), (0, ""))
        self.assertIn("http://127.0.0.1:8123", out)
        self.assertIn("Ctrl+C", out)
        self.assertFalse(self.live.exists())
        with mock.patch.object(seed, "import_demo") as populate:
            with mock.patch("lablord.web.app.run", side_effect=fake_server):
                self.assertEqual(self.run_cli("demo", "--no-browser")[0], 0)
            populate.assert_not_called()

    def test_demo_does_not_open_an_existing_arbitrary_store(self):
        with mock.patch("lablord.web.app.run", return_value=0) as run:
            db.initialize(self.demo)
            self.assertEqual(self.run_cli("demo", "--no-browser")[0], 1)
            directory = self.root / "other-shop"
            db.initialize(directory)
            self.assertEqual(self.run_cli("--data-dir", str(directory), "demo", "--no-browser")[0], 1)
            run.assert_not_called()

    def test_demo_refuses_configured_shop(self):
        code, _, err = self.run_cli("--data-dir", str(self.live), "init", "--demo", "--force", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("separate from the configured shop", err)
        self.assertFalse(self.live.exists())

    def test_seed_requires_an_explicit_scratch_target(self):
        code, _, err = self.run_cli("seed")
        self.assertEqual(code, 1)
        self.assertIn("--data-dir", err)
        self.assertFalse(self.live.exists())

    def test_seed_rejects_an_alias_of_the_configured_shop(self):
        self.assertEqual(self.run_cli("init")[0], 0)
        scratch = self.root / "scratch"
        scratch.mkdir()
        (scratch / db.FILENAME).hardlink_to(self.live / db.FILENAME)
        code, _, err = self.run_cli("--data-dir", str(scratch), "seed")
        self.assertEqual(code, 1)
        self.assertIn("separate from the configured shop", err)

    def test_force_seed_confirmation_names_the_target(self):
        code, _, err = self.run_cli("--data-dir", str(self.demo), "seed", "--force")
        self.assertEqual(code, 1)
        self.assertIn(str(self.demo / db.FILENAME), err)

    def test_fresh_init_does_not_replace_database_created_while_staging(self):
        def competing_writer(_staged):
            existing = db.connect(self.live)
            try:
                core.add_customer(existing, "Created concurrently")
            finally:
                existing.close()

        with self.assertRaises(FileExistsError):
            db.initialize(self.live, populate=competing_writer)
        con = db.connect(self.live)
        self.addCleanup(con.close)
        self.assertEqual(con.execute("SELECT name FROM customers").fetchone()[0], "Created concurrently")

    def test_serve_requires_explicit_initialization(self):
        code, _, err = self.run_cli("serve")
        self.assertEqual(code, 1)
        self.assertIn("run lablord init first", err)
        self.assertFalse(self.live.exists())

    def test_service_status_reports_manager_target_without_opening_a_store(self):
        state = {"scope": "system", "data_dir": "/srv/bench", "url": "http://127.0.0.1:8123",
                 "runtime_user": "bench", "active_state": "active"}
        with mock.patch("lablord.service.status", return_value=state, create=True) as status:
            code, out, err = self.run_cli("service", "status", "--scope", "system", "--json")
        status.assert_called_once_with("system")
        self.assertEqual((code, json.loads(out), err), (0, state, ""))
        self.assertFalse(self.live.exists())

    def test_serve_notifies_only_at_web_ready_callback(self):
        self.assertEqual(self.run_cli("init")[0], 0)

        def fake_server(data_dir, port, *, ready, unix_socket):
            notify.assert_not_called()
            ready(f"http://127.0.0.1:{port}")
            notify.assert_called_once_with()
            return 0

        with mock.patch("lablord.service.notify_ready", create=True) as notify, \
             mock.patch("lablord.web.app.run", side_effect=fake_server):
            code, _, err = self.run_cli("serve")
        self.assertEqual((code, err), (0, ""))
