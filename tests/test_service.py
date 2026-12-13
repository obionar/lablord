import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lablord import db, service


class Service(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_user_unit_uses_absolute_paths_and_portable_target(self):
        text = service.render_unit(self.tmp.name, port=8123, scope="user")
        self.assertIn(str(service._app_dir() / "bin" / "lablord"), text)
        self.assertIn(f"--data-dir \"{Path(self.tmp.name).resolve()}\"", text)
        self.assertIn("serve --port 8123", text)
        self.assertIn("WantedBy=default.target", text)
        self.assertNotIn("User=", text)

    def test_system_unit_sets_user_and_target(self):
        text = service.render_unit(self.tmp.name, scope="system", user="lablord")
        self.assertIn("User=lablord", text)
        self.assertIn("WantedBy=multi-user.target", text)

    def test_install_requires_initialized_database(self):
        with self.assertRaisesRegex(service.ServiceError, "run lablord init first"):
            service.install(self.tmp.name)

    def test_user_install_writes_enables_and_starts(self):
        db.connect(self.tmp.name).close()
        config_home = Path(self.tmp.name) / "config"
        with mock.patch.dict("os.environ", {"XDG_CONFIG_HOME": str(config_home)}), \
                mock.patch.object(service, "_systemctl") as systemctl:
            path = service.install(self.tmp.name, port=8123)
        self.assertEqual(path, config_home / "systemd" / "user" / "lablord.service")
        self.assertTrue(path.is_file())
        self.assertIn("serve --port 8123", path.read_text(encoding="utf-8"))
        self.assertEqual(systemctl.call_args_list, [
            mock.call("user", "daemon-reload"),
            mock.call("user", "enable", "lablord.service"),
            mock.call("user", "restart", "lablord.service"),
        ])

    def test_system_scope_requires_root(self):
        db.connect(self.tmp.name).close()
        with mock.patch.object(service.os, "geteuid", return_value=1000):
            with self.assertRaisesRegex(service.ServiceError, "require root"):
                service.install(self.tmp.name, scope="system", user="lablord")

    def test_start_and_stop_use_selected_scope(self):
        with mock.patch.object(service, "_systemctl") as systemctl, \
                mock.patch.object(service.os, "geteuid", return_value=0):
            service.control("start", "user")
            service.control("stop", "system")
        self.assertEqual(systemctl.call_args_list, [
            mock.call("user", "start", "lablord.service"),
            mock.call("system", "stop", "lablord.service"),
        ])


if __name__ == "__main__":
    unittest.main()
