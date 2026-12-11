import io
import json
import os
import socket
import subprocess
import tempfile
import unittest
import uuid
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from lablord import cli, db, service


class Service(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_user_unit_uses_absolute_paths_and_portable_target(self):
        text = service.render_unit(self.tmp.name, port=8123, scope="user")
        self.assertIn('ExecStart="/usr/bin/python3" ', text)
        self.assertIn(str(service._app_dir() / "bin" / "lablord"), text)
        self.assertIn(f"--data-dir \"{Path(self.tmp.name).resolve()}\"", text)
        self.assertIn("serve --port 8123", text)
        self.assertIn("WantedBy=default.target", text)
        self.assertNotIn("User=", text)

    def test_unit_waits_for_main_process_readiness_with_timeout(self):
        text = service.render_unit(self.tmp.name)
        self.assertIn("Type=notify", text.splitlines())
        self.assertIn("NotifyAccess=main", text.splitlines())
        self.assertIn("TimeoutStartSec=30s", text.splitlines())

    def test_notify_ready_is_a_noop_outside_systemd(self):
        with mock.patch.dict(os.environ, clear=True):
            self.assertFalse(service.notify_ready())

    def test_notify_ready_sends_ready_datagram(self):
        address = str(Path(self.tmp.name).resolve() / "notify.sock")
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as receiver:
            receiver.bind(address)
            receiver.settimeout(1)
            with mock.patch.dict(os.environ, {"NOTIFY_SOCKET": address}):
                self.assertTrue(service.notify_ready())
            self.assertEqual(receiver.recv(64), b"READY=1")

    @unittest.skipUnless(os.name == "posix" and hasattr(os, "uname") and
                         os.uname().sysname == "Linux", "Linux abstract sockets")
    def test_notify_ready_supports_abstract_address(self):
        name = f"lablord-test-{uuid.uuid4().hex}"
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as receiver:
            receiver.bind("\0" + name)
            receiver.settimeout(1)
            with mock.patch.dict(os.environ, {"NOTIFY_SOCKET": "@" + name}):
                self.assertTrue(service.notify_ready())
            self.assertEqual(receiver.recv(64), b"READY=1")

    def test_notify_ready_reports_delivery_failure(self):
        address = str(Path(self.tmp.name).resolve() / "missing.sock")
        with mock.patch.dict(os.environ, {"NOTIFY_SOCKET": address}):
            with self.assertRaisesRegex(service.ServiceError, "readiness"):
                service.notify_ready()

    def test_system_unit_sets_user_and_target(self):
        text = service.render_unit(self.tmp.name, scope="system", user="lablord")
        self.assertIn("User=lablord", text)
        self.assertIn("WantedBy=multi-user.target", text)

    def test_install_requires_initialized_database(self):
        with self.assertRaisesRegex(service.ServiceError, "run lablord init first"):
            service.install(self.tmp.name)

    def test_serve_refuses_unwritable_database_directory_before_listening(self):
        db.connect(self.tmp.name).close()
        errors = io.StringIO()
        with mock.patch.object(tempfile, "NamedTemporaryFile", side_effect=PermissionError("denied")), \
             mock.patch("lablord.web.app.run", return_value=0) as run, \
             mock.patch.object(service, "notify_ready") as notify, redirect_stderr(errors):
            self.assertEqual(cli.main(["--data-dir", self.tmp.name, "serve"]), 1)
        self.assertIn(f"database directory is not writable: {self.tmp.name}", errors.getvalue())
        run.assert_not_called()
        notify.assert_not_called()

    def _install_with_failed_manager(self, phase, previous, enabled=False, active=False):
        root = Path(self.tmp.name)
        db.connect(root).close()
        unit = root / service.UNIT_NAME
        if previous is not None:
            unit.write_bytes(previous)
        started = active
        failure = False

        def systemctl(scope, action, *args):
            nonlocal enabled, started, failure
            if action == "show":
                return (f"LoadState={'loaded' if previous is not None else 'not-found'}\n"
                        f"FragmentPath={unit if previous is not None else ''}\n"
                        f"UnitFileState={enabled if isinstance(enabled, str) else 'enabled' if enabled else 'disabled'}\n"
                        f"ActiveState={'active' if started else 'inactive'}\n")
            if action == "enable":
                enabled = "enabled-runtime" if "--runtime" in args else True
            elif action == "disable":
                enabled = False
            elif action == "restart":
                started = True
            elif action == "stop":
                started = False
            if action == phase and not failure:
                failure = True
                raise service.ServiceError(f"{phase} failed")

        with mock.patch.object(service, "_unit_path", return_value=unit), \
             mock.patch.object(service, "_systemctl", side_effect=systemctl) as manager:
            with self.assertRaisesRegex(service.ServiceError, f"{phase} failed"):
                service.install(root)
        return unit, enabled, started, [call.args[1] for call in manager.call_args_list]

    def test_failed_new_install_removes_unit_and_partial_enablement(self):
        for phase in ("daemon-reload", "enable", "restart"):
            with self.subTest(phase=phase):
                unit, enabled, active, actions = self._install_with_failed_manager(phase, None)
                self.assertFalse(unit.exists())
                self.assertFalse(enabled)
                self.assertFalse(active)
                self.assertEqual(actions[-1], "daemon-reload")
                if phase == "restart":
                    self.assertNotIn("enable", actions)

    def test_failed_reinstall_restores_enabled_running_unit(self):
        previous = b"old install\r\n"
        unit, enabled, active, actions = self._install_with_failed_manager(
            "restart", previous, enabled=True, active=True)
        self.assertEqual(unit.read_bytes(), previous)
        self.assertTrue(enabled)
        self.assertTrue(active)
        self.assertEqual(actions.count("restart"), 2)
        self.assertNotIn("disable", actions)

    def test_failed_reinstall_restores_disabled_stopped_unit(self):
        previous = b"previous unit\n"
        unit, enabled, active, actions = self._install_with_failed_manager("restart", previous)
        self.assertEqual(unit.read_bytes(), previous)
        self.assertFalse(enabled)
        self.assertFalse(active)
        self.assertEqual(actions.count("restart"), 1)

    def test_partial_enable_failure_restores_runtime_enablement(self):
        unit, enabled, active, actions = self._install_with_failed_manager(
            "enable", b"old install\n", enabled="enabled-runtime", active=True)
        self.assertEqual(unit.read_bytes(), b"old install\n")
        self.assertEqual(enabled, "enabled-runtime")
        self.assertTrue(active)
        self.assertEqual(actions.count("enable"), 2)

    def test_install_refuses_to_replace_unit_shadowed_by_another_fragment(self):
        root = Path(self.tmp.name)
        db.connect(root).close()
        unit = root / service.UNIT_NAME
        unit.write_bytes(b"old unit")
        with mock.patch.object(service, "_unit_path", return_value=unit), \
             mock.patch.object(service, "_systemctl", return_value="LoadState=loaded\nActiveState=active\n"
                               "UnitFileState=enabled\nFragmentPath=/run/lablord.service\n") as manager:
            with self.assertRaisesRegex(service.ServiceError, "cannot safely replace"):
                service.install(root)
        self.assertEqual(unit.read_bytes(), b"old unit")
        self.assertEqual(manager.call_count, 1)

    def test_user_install_writes_enables_and_starts(self):
        db.connect(self.tmp.name).close()
        config_home = Path(self.tmp.name) / "config"
        with mock.patch.dict("os.environ", {"XDG_CONFIG_HOME": str(config_home)}), \
                mock.patch.object(service, "_systemctl", return_value="LoadState=not-found\n"
                                  "ActiveState=inactive\n") as systemctl:
            path = service.install(self.tmp.name, port=8123)
        self.assertEqual(path, config_home / "systemd" / "user" / "lablord.service")
        self.assertTrue(path.is_file())
        self.assertIn("serve --port 8123", path.read_text(encoding="utf-8"))
        self.assertEqual(systemctl.call_args_list, [
            mock.call("user", "show", "--all", "--property=LoadState,ActiveState,UnitFileState,FragmentPath",
                      "lablord.service"),
            mock.call("user", "daemon-reload"),
            mock.call("user", "restart", "lablord.service"),
            mock.call("user", "enable", "lablord.service"),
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

    def test_start_failure_points_to_the_matching_journal(self):
        failed = subprocess.CompletedProcess([], 1, stderr="startup failed")
        with mock.patch.object(service.subprocess, "run", return_value=failed), \
             mock.patch.object(service.os, "geteuid", return_value=0):
            for scope, option in (("user", "--user-unit"), ("system", "--unit")):
                with self.subTest(scope=scope), self.assertRaises(service.ServiceError) as error:
                    service.control("start", scope)
                self.assertIn("startup failed", str(error.exception))
                self.assertIn(f"journalctl {option}=lablord.service", str(error.exception))

    def _status(self, scope, properties, commands=None):
        def run(command, **_):
            if command[0] == "systemctl":
                self.assertIn("show", command)
                self.assertIn("lablord.service", command)
                self.assertEqual("--user" in command, scope == "user")
                return subprocess.CompletedProcess(command, 0, stdout=properties)
            self.assertEqual(command[0], "busctl")
            self.assertIn("get-property", command)
            self.assertIn("ExecStartEx", command)
            self.assertEqual("--user" in command, scope == "user")
            if commands is None:
                raise FileNotFoundError("busctl is not installed")
            records = [[args[0], args, [], 0, 0, 0, 0, 0, 0, 0] for args in commands]
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps({
                "type": "a(sasasttttuii)", "data": records,
            }))

        with mock.patch.object(service.subprocess, "run", side_effect=run), \
                mock.patch.object(service.os, "geteuid", return_value=1000):
            return service.status(scope)

    def test_system_status_reports_manager_target_without_root(self):
        # ExecStartEx preserves argv boundaries and represents a literal dollar as $$.
        data_dir = '/srv/Shop "A" % \\ $book --port 9999'
        result = self._status("system", "LoadState=loaded\nActiveState=active\nSubState=running\n"
                              "Type=notify\nUser=lablord\nDynamicUser=no\n", [
            ["/custom/venv/bin/python", "/custom checkout/bin/lablord", "--data-dir",
             data_dir.replace("$", "$$"), "serve", "--port", "8123"],
        ])
        self.assertEqual(result, {
            "scope": "system", "load_state": "loaded", "state": "active",
            "sub_state": "running", "unit_type": "notify", "data_dir": data_dir,
            "url": "http://127.0.0.1:8123", "user": "lablord",
        })

    def test_legacy_unit_reports_configured_target_not_web_readiness(self):
        with mock.patch("pwd.getpwuid", return_value=mock.Mock(pw_name="shop")):
            result = self._status("user", "LoadState=loaded\nActiveState=inactive\nSubState=dead\n"
                                  "Type=simple\nUser=\nDynamicUser=no\n", [
                ["/old/bin/python", "/old/bin/lablord", "--data-dir", "/legacy/shop",
                 "serve", "--port", "8000"],
            ])
        self.assertEqual(result["state"], "inactive")
        self.assertEqual(result["unit_type"], "simple")
        self.assertEqual(result["data_dir"], "/legacy/shop")
        self.assertEqual(result["url"], "http://127.0.0.1:8000")
        self.assertEqual(result["user"], "shop")

    def test_status_does_not_guess_at_unsupported_or_unavailable_target(self):
        properties = "LoadState=loaded\nActiveState=failed\nSubState=failed\nType=simple\nUser=shop\n"
        for commands in [None, [["/bin/sh", "-c", "lablord serve"]], [
            ["/usr/bin/python3", "/old/bin/lablord", "--data-dir", "/srv/${SHOP}",
             "serve", "--port", "8000"],
        ], [
            ["/usr/bin/python3", "/old/bin/lablord", "--data-dir", "relative/shop",
             "serve", "--port", "8000"],
        ]]:
            with self.subTest(commands=commands):
                result = self._status("system", properties, commands)
                self.assertEqual(result["state"], "failed")
                self.assertIsNone(result["data_dir"])
                self.assertEqual(result["user"], "shop")

    def test_status_ignores_target_when_execstart_is_not_python(self):
        result = self._status("system", "LoadState=loaded\nActiveState=failed\nUser=shop\n", [
            ["/bin/false", "/old/bin/lablord", "--data-dir", "/legacy/shop",
             "serve", "--port", "8000"],
        ])
        self.assertIsNone(result["data_dir"])
        self.assertIsNone(result["url"])

    def test_status_reports_not_found_without_guessing_a_target_or_runtime_user(self):
        result = self._status("system", "LoadState=not-found\nActiveState=inactive\nSubState=dead\n")
        self.assertEqual(result["load_state"], "not-found")
        self.assertIsNone(result["data_dir"])
        self.assertIsNone(result["url"])
        self.assertIsNone(result["user"])

    def test_status_surfaces_manager_connection_error(self):
        result = subprocess.CompletedProcess(["systemctl"], 1, stdout="", stderr="no manager")
        with mock.patch.object(service.subprocess, "run", return_value=result):
            with self.assertRaisesRegex(service.ServiceError, "no manager"):
                service.status("user")


if __name__ == "__main__":
    unittest.main()
