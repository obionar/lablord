import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from lablord import db, operator
from lablord.web.app import create_app
from test_inventory_web import Client


class Auth(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        db.connect(self.root).close()
        self.app = create_app(self.root)
        self.client = Client(self.app)

    def test_unconfigured_store_fails_closed(self):
        self.assertEqual(self.client.get("/")[0], 503)
        self.assertEqual(self.client.get("/login")[0], 503)

    def test_demo_credentials_do_not_configure_normal_serve(self):
        c = Client(create_app(self.root, demo=True))
        _, headers, page = c.get("/login")
        self.assertIn("demo:demo", page)
        c.cookie = headers["set-cookie"].split(";")[0]
        token, = re.findall(r'name="_csrf" value="([^"]+)"', page)
        status, headers, _ = c.post("/login", {"username": "demo", "password": "demo", "_csrf": token})
        self.assertEqual(status, 303)
        c.cookie = headers["set-cookie"].split(";")[0]
        self.assertEqual(c.get("/profile")[0], 200)
        self.assertFalse((Path(self.root) / operator.FILENAME).exists())
        self.assertEqual(self.client.get("/login")[0], 503)

    def test_setup_reset_and_logout(self):
        operator.save(self.root, "desk", "synthetic test password")
        with self.assertRaises(FileExistsError):
            operator.save(self.root, "desk", "not an overwrite")
        c = self.client
        self.assertEqual(c.get("/")[0], 303)
        self.assertEqual(c.get("/tickets/1/version")[0], 401)
        self.assertEqual(c.get("/tickets/", headers={"HX-Request": "true"})[0], 401)
        self.assertEqual(c.post("/login", {})[0], 403)
        c.login()
        self.assertIn("desk", c.get("/profile")[2])
        self.assertEqual(c.post("/logout", {}, headers={"X-CSRF-Token": "wrong"})[0], 403)
        with patch("time.time", return_value=2000000000):
            self.assertEqual(c.post("/customers/new", {"name": "Day later"})[0], 303)
        self.assertEqual(c.post("/logout", {})[0], 303)
        self.assertEqual(c.get("/profile")[0], 303)
        c.login()
        operator.save(self.root, "desk", "replacement test password", reset=True)
        self.assertEqual(c.post("/customers/new", {"name": "Denied"})[0], 401)

    def test_cookie_and_reset_boundary(self):
        c = Client(self.app, self.root)
        status, headers, body = c.get("/customers/new")
        self.assertEqual(status, 200)
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertIn(f'name="_csrf" value="{c.csrf}"', body)
        c.csrf = ""
        self.assertEqual(c.post("/customers/new", {"name": "blocked"})[0], 403)
        self.assertEqual(c.get("/logout")[0], 405)
        c.application = create_app(self.root)
        self.assertEqual(c.get("/session")[0], 401)
        path = Path(self.root) / operator.FILENAME
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("synthetic test password", path.read_text())
        path.chmod(0o644)
        self.assertEqual(c.get("/login")[0], 503)

    def test_second_login_page_does_not_invalidate_first_form(self):
        operator.save(self.root, "desk", "synthetic test password")
        c = self.client
        _, headers, page = c.get("/login")
        c.cookie = headers["set-cookie"].split(";")[0]
        token, = re.findall(r'name="_csrf" value="([^"]+)"', page)
        _, headers, _ = c.get("/login")
        c.cookie = headers.get("set-cookie", c.cookie).split(";")[0]
        self.assertEqual(c.post("/login", {"_csrf": token, "username": "desk", "password": "synthetic test password"})[0], 303)

    def test_login_throttle(self):
        operator.save(self.root, "desk", "synthetic test password")
        c = self.client
        for expected in [401] * 5 + [429]:
            _, headers, body = c.get("/login")
            c.cookie = headers["set-cookie"].split(";")[0]
            token = re.search(r'name="_csrf" value="([^"]+)"', body)[1]
            self.assertEqual(c.post("/login", {"_csrf": token, "username": "desk", "password": "wrong"})[0], expected)
        with patch("lablord.web.auth.time.monotonic", return_value=10**12):
            c.login()
        self.assertEqual(c.get("/profile")[0], 200)

    def test_invalid_operator(self):
        path = Path(self.root) / operator.FILENAME
        path.touch(mode=0o600)
        path.write_text('["desk", "' + ' ' * 32 + '", "' + ' ' * 64 + '"]')
        self.assertEqual(self.client.get("/login")[0], 503)

    def test_terminal_setup_and_password_change(self):
        from lablord import cli
        args = ["--data-dir", self.root, "auth"]
        with patch("sys.stdin.isatty", return_value=False):
            self.assertEqual(cli.main(args + ["setup"]), 1)
        with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", return_value="desk"), \
                patch("getpass.getpass", return_value="synthetic test password"):
            self.assertEqual(cli.main(args + ["setup"]), 0)
            self.client.login()
            self.assertEqual(cli.main(args + ["passwd"]), 0)
        self.assertEqual(self.client.get("/session")[0], 401)

    def test_no_js_submission_and_login_cookie(self):
        c = Client(self.app, self.root)
        c.csrf = ""
        _, _, page = c.get("/customers/new")
        token = re.search(r'name="_csrf" value="([^"]+)"', page)[1]
        self.assertEqual(c.post("/customers/new", {"name": "Counter", "_csrf": token})[0], 303)
        self.assertIn("Counter", c.get("/customers/")[2])
        self.assertEqual(c.get("/profile", headers={"Cookie": ""})[0], 303)
        headers = c.get("/login")[1]
        self.assertEqual(headers["referrer-policy"], "same-origin")
        self.assertIn("HttpOnly", headers["set-cookie"])
        self.assertIn("samesite=lax", headers["set-cookie"].lower())
