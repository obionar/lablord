"""Disposable stores, CLI capture and a WSGI client for unittest discovery."""
import hashlib
import io
import json
import re
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode
from wsgiref.util import setup_testing_defaults

from lablord import cli, db, operator, seed


class Scratch(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.live = self.root / "data"
        self.demo = self.root / "demo"

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(args, default_data_dir=self.live, default_demo_data_dir=self.demo)
        return code, out.getvalue(), err.getvalue()

    def command(self, *args, status=0):
        """Run against the scratch store, returning stdout or the expected failure's stderr."""
        code, out, err = self.run_cli("--data-dir", str(self.root), *args)
        self.assertEqual(code, status, (args, out, err))
        return err if status else out

    def cli_json(self, *args):
        return json.loads(self.command(*args, "--json"))


class Store(Scratch):
    def setUp(self):
        super().setUp()
        self.con = self.enterContext(closing(db.connect(self.root)))


class Seeded(Store):
    def setUp(self):
        super().setUp()
        seed.seed(self.con)


class Client:
    def __init__(self, application, root=None):
        self.application = application
        self.cookie = self.csrf = ""
        if root:
            if not (Path(root) / operator.FILENAME).exists():
                operator.save(root, "desk", "synthetic test password")
            self.login()

    def login_form(self):
        _, headers, body = self.get("/login")
        self.cookie = headers["set-cookie"].split(";")[0]
        return re.search(r'name="_csrf" value="([^"]+)"', body)[1]

    def login(self):
        status, headers, _ = self.post("/login", {"username": "desk", "password": "synthetic test password",
                                                   "_csrf": self.login_form()})
        if status != 303:
            raise AssertionError(f"Fixture login failed: HTTP {status}")
        self.cookie = headers["set-cookie"].split(";")[0]
        _, session, self.csrf = self.get("/session")
        self.store = session["x-store"]

    def request(self, method, path, data=None, headers=None, host="127.0.0.1:8001", raw_body=None):
        path, _, qs = path.partition("?")
        if method == "POST" and hasattr(self, "store") and path not in ("/login", "/logout"):
            data = {"_store": self.store, **(data or {})}
        body = raw_body if raw_body is not None else urlencode(data or {}).encode()
        env = {
            "REQUEST_METHOD": method, "PATH_INFO": path, "QUERY_STRING": qs,
            "SERVER_NAME": "127.0.0.1", "SERVER_PORT": "8001", "SERVER_PROTOCOL": "HTTP/1.1",
            "wsgi.input": io.BytesIO(body), "CONTENT_LENGTH": str(len(body)),
            "CONTENT_TYPE": "application/x-www-form-urlencoded",
            "HTTP_HOST": host, "HTTP_COOKIE": self.cookie,
        }
        setup_testing_defaults(env)
        if method == "POST" and self.csrf and path != "/login":
            env["HTTP_X_CSRF_TOKEN"] = self.csrf
        for key, value in (headers or {}).items():
            env["HTTP_" + key.upper().replace("-", "_")] = value
        captured = {}

        def start_response(status, response_headers, exc_info=None):
            captured["status"] = int(status.split()[0])
            captured["headers"] = {k.lower(): v for k, v in response_headers}

        iterator = self.application(env, start_response)
        try:
            raw = b"".join(iterator)
        finally:
            if hasattr(iterator, "close"):
                iterator.close()
        ctype = captured["headers"].get("content-type", "")
        encoding = "utf-8" if "text/" in ctype or "json" in ctype else "latin-1"
        return captured["status"], captured["headers"], raw.decode(encoding)

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, data=None, **kw):
        return self.request("POST", path, data=data, **kw)


class WebCase(Seeded):
    def setUp(self):
        super().setUp()
        self.client = self.new_client(self.root)
        self.app = self.client.application
        self.get, self.post = self.client.get, self.client.post

    def new_client(self, root):
        from lablord.web.app import create_app

        # Only speed up fixture login. Auth tests use Client directly with real scrypt.
        with patch.object(operator, "derive", lambda password, salt: hashlib.sha256(salt + password.encode()).digest()):
            return Client(create_app(root), root)

    def edit_snapshot(self, path):
        return dict(re.findall(r'name="(edit_snapshot)" value="([^"]*)"', self.get(path)[2]))

    def delete_snapshot(self, path):
        return dict(re.findall(r'name="(delete_snapshot|delete_generation)" value="([^"]*)"', self.get(path)[2]))
