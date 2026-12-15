import re
from unittest.mock import patch

from lablord import db, operator
from lablord.web.app import create_app
from helpers import Client, Scratch


class Auth(Scratch):
    def setUp(self):
        super().setUp()
        db.connect(self.root).close()
        self.app = create_app(self.root)
        self.client = Client(self.app)

    def test_unconfigured_store_fails_closed(self):
        self.assertEqual(self.client.get("/")[0], 503)
        self.assertEqual(self.client.get("/login")[0], 503)

    def test_only_loopback_hosts_are_allowed(self):
        for host in ("127.0.0.1:8001", "localhost:8001", "LOCALHOST:8001", "[::1]:8001", "::1"):
            self.assertEqual(self.client.get("/", host=host)[0], 503, host)
        for host in ("evil.example", "[::1]:8001.evil", "127.0.0.1:abc", "localhost:"):
            self.assertEqual(self.client.get("/", host=host)[0], 403, host)

    def test_origin_and_fetch_site_checked_before_login(self):
        for headers in ({"Origin": "http://evil.example"}, {"Sec-Fetch-Site": "cross-site"},
                        {"Origin": "http://127.0.0.1:9999"}, {"Origin": "http://localhost:8001"}):
            self.assertEqual(self.client.post("/parts/new", headers=headers)[0], 403, headers)
        same = {"Origin": "http://127.0.0.1:8001", "Sec-Fetch-Site": "same-origin"}
        self.assertEqual(self.client.post("/parts/new", headers=same)[0], 503)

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
        self.assertFalse((self.root / operator.FILENAME).exists())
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
        path = self.root / operator.FILENAME
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("synthetic test password", path.read_text())
        path.chmod(0o644)
        self.assertEqual(c.get("/login")[0], 503)

    def test_second_login_page_does_not_invalidate_first_form(self):
        operator.save(self.root, "desk", "synthetic test password")
        c = self.client
        token = c.login_form()
        _, headers, _ = c.get("/login")
        c.cookie = headers.get("set-cookie", c.cookie).split(";")[0]
        self.assertEqual(c.post("/login", {"_csrf": token, "username": "desk", "password": "synthetic test password"})[0], 303)

    def test_login_throttle(self):
        operator.save(self.root, "desk", "synthetic test password")
        c = self.client
        for expected in [401] * 5 + [429]:
            token = c.login_form()
            self.assertEqual(c.post("/login", {"_csrf": token, "username": "desk", "password": "wrong"})[0], expected)
        with patch("lablord.web.auth.time.monotonic", return_value=10**12):
            c.login()
        self.assertEqual(c.get("/profile")[0], 200)

    def test_invalid_operator(self):
        path = self.root / operator.FILENAME
        path.touch(mode=0o600)
        path.write_text('["desk", "' + ' ' * 32 + '", "' + ' ' * 64 + '"]')
        self.assertEqual(self.client.get("/login")[0], 503)

    def test_terminal_setup_and_password_change(self):
        with patch("sys.stdin.isatty", return_value=False):
            self.command("auth", "setup", status=1)
        with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", return_value="desk"), \
                patch("getpass.getpass", return_value="synthetic test password"):
            self.command("auth", "setup")
            self.client.login()
            self.command("auth", "passwd")
        self.assertEqual(self.client.get("/session")[0], 401)

    def test_password_length_bounds(self):
        path = self.root / operator.FILENAME
        for length, accepted in ((5, False), (6, True), (257, False)):
            path.unlink(missing_ok=True)
            with self.subTest(length=length):
                if accepted:
                    operator.save(self.root, "desk", "x" * length)
                    self.assertTrue(path.is_file())
                else:
                    with self.assertRaises(ValueError):
                        operator.save(self.root, "desk", "x" * length)
                    self.assertFalse(path.exists())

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
