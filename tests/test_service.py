import json
import os
import signal
import socket
import stat
import subprocess
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from lablord import db, service
from helpers import Scratch

ROOT = Path(__file__).resolve().parents[1]


class Service(Scratch):
    def test_user_unit_uses_absolute_paths_and_portable_target(self):
        text = service.render_unit(self.root, port=8123, scope="user")
        self.assertIn('ExecStart="/usr/bin/python3" ', text)
        self.assertIn(str(service._app_dir() / "bin" / "lablord"), text)
        self.assertIn(f'--data-dir "{self.root}"', text)
        self.assertIn("serve --port 8123", text)
        self.assertIn("WantedBy=default.target", text)
        self.assertNotIn("User=", text)

        self.assertTrue({"Type=notify", "NotifyAccess=main", "TimeoutStartSec=30s"} <= set(text.splitlines()))

    def test_notify_ready_is_a_noop_outside_systemd(self):
        with mock.patch.dict(os.environ, clear=True):
            self.assertFalse(service.notify_ready())

    def check_notify(self, address):
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as receiver:
            receiver.bind("\0" + address[1:] if address.startswith("@") else address)
            receiver.settimeout(1)
            with mock.patch.dict(os.environ, {"NOTIFY_SOCKET": address}):
                self.assertTrue(service.notify_ready())
            self.assertEqual(receiver.recv(64), b"READY=1")

    def test_notify_ready_sends_ready_datagram(self):
        self.check_notify(str(self.root / "notify.sock"))

    @unittest.skipUnless(os.name == "posix" and hasattr(os, "uname") and
                         os.uname().sysname == "Linux", "Linux abstract sockets")
    def test_notify_ready_supports_abstract_address(self):
        self.check_notify(f"@lablord-test-{uuid.uuid4().hex}")

    def test_notify_ready_reports_delivery_failure(self):
        address = str(self.root / "missing.sock")
        with mock.patch.dict(os.environ, {"NOTIFY_SOCKET": address}):
            with self.assertRaisesRegex(service.ServiceError, "readiness"):
                service.notify_ready()

    def test_system_unit_sets_user_and_target(self):
        text = service.render_unit(self.root, scope="system", user="lablord")
        self.assertIn("User=lablord", text)
        self.assertIn("WantedBy=multi-user.target", text)

    def test_install_requires_initialized_database(self):
        with self.assertRaisesRegex(service.ServiceError, "run lablord init first"):
            service.install(self.root)

    def test_serve_refuses_unwritable_database_directory_before_listening(self):
        db.connect(self.root).close()
        with mock.patch.object(tempfile, "NamedTemporaryFile", side_effect=PermissionError("denied")), \
             mock.patch("lablord.web.app.run", return_value=0) as run, \
             mock.patch.object(service, "notify_ready") as notify:
            error = self.command("serve", status=1)
        self.assertIn(f"database directory is not writable: {self.root}", error)
        run.assert_not_called()
        notify.assert_not_called()

    def _install_with_failed_manager(self, phase, previous, enabled=False, active=False):
        root = self.root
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

    def test_failed_reinstall_restores_previous_unit_and_state(self):
        previous = b"old install\r\n"
        for phase, enabled, running, attempts in (("restart", True, True, 2), ("restart", False, False, 1),
                                                  ("enable", "enabled-runtime", True, 2)):
            with self.subTest(phase=phase, enabled=enabled):
                unit, restored, active, actions = self._install_with_failed_manager(phase, previous, enabled, running)
                self.assertEqual(unit.read_bytes(), previous)
                self.assertEqual((restored, active), (enabled, running))
                self.assertEqual(actions.count(phase), attempts)
                if enabled is True:
                    self.assertNotIn("disable", actions)

    def test_install_refuses_to_replace_unit_shadowed_by_another_fragment(self):
        root = self.root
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
        db.connect(self.root).close()
        config_home = self.root / "config"
        with mock.patch.dict("os.environ", {"XDG_CONFIG_HOME": str(config_home)}), \
                mock.patch.object(service, "_systemctl", return_value="LoadState=not-found\n"
                                  "ActiveState=inactive\n") as systemctl:
            path = service.install(self.root, port=8123)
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
        db.connect(self.root).close()
        with mock.patch.object(service.os, "geteuid", return_value=1000):
            with self.assertRaisesRegex(service.ServiceError, "require root"):
                service.install(self.root, scope="system", user="lablord")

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

        def launch(executable, directory):
            return [[executable, "/old/bin/lablord", "--data-dir", directory, "serve", "--port", "8000"]]

        # A known port is still usable when only the data directory is ambiguous.
        url = "http://127.0.0.1:8000"
        for commands, expected_url in (
            (None, None), ([["/bin/sh", "-c", "lablord serve"]], None),
            (launch("/bin/false", "/legacy/shop"), None),
            (launch("/usr/bin/python3", "/srv/${SHOP}"), url),
            (launch("/usr/bin/python3", "relative/shop"), url),
        ):
            with self.subTest(commands=commands):
                result = self._status("system", properties, commands)
                self.assertEqual(result["state"], "failed")
                self.assertIsNone(result["data_dir"])
                self.assertEqual(result["url"], expected_url)
                self.assertEqual(result["user"], "shop")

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


class UnixWeb(unittest.TestCase):
    def test_owner_only_listener_serves_lablord_and_recovers_after_termination(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            launcher = [ROOT / 'bin/lablord', '--data-dir', root / 'shop']
            subprocess.run([*launcher, 'init'], check=True, capture_output=True)
            path = root / 'private' / 'browser.sock'
            with socket.socket() as reserve:
                reserve.bind(('127.0.0.1', 0))
                port = str(reserve.getsockname()[1])
            for stop in (signal.SIGTERM, signal.SIGINT):
                with subprocess.Popen([*launcher, 'serve', '--port', port, '--unix-socket', path],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE) as server:
                    try:
                        deadline = time.monotonic() + 5
                        while True:
                            with socket.socket(socket.AF_UNIX) as client:
                                client.settimeout(1)
                                try:
                                    client.connect(os.fspath(path))
                                except (FileNotFoundError, ConnectionRefusedError):
                                    if server.poll() is not None:
                                        self.fail(server.communicate()[1].decode())
                                    self.assertLess(time.monotonic(), deadline)
                                    time.sleep(0.03)
                                    continue
                                client.sendall(b'GET / HTTP/1.0\r\nHost: localhost\r\n\r\n')
                                with client.makefile('rb') as response:
                                    body = response.read()
                                break
                        self.assertIn(b'503 Service Unavailable', body)
                        self.assertNotIn(b'Pending repairs', body)
                        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
                    finally:
                        if server.poll() is None:
                            server.send_signal(stop)
                            try:
                                server.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                server.kill()
                                server.wait()
            self.assertFalse(path.exists())
