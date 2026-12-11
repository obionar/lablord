import os
import signal
import socket
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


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
