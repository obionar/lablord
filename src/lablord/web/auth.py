"""One operator, process-local sessions shared by both listeners."""
import hmac
import secrets
from threading import Lock
import time

import bottle
from bottle import request, response

from .. import operator


PUBLIC = {"/static/style.css", "/static/fonts/InterVariable.woff2", "/static/favicon.svg"}
COOKIE = "lablord_session"


def cookie(name, value):
    response.set_cookie(name, value, path="/", httponly=True, samesite="Lax",
                        secure=request.urlparts.scheme == "https")


def _photo_batch():
    # Bottle ties the per-file spool threshold to its total form memory limit.
    # Separate them for this request only; never change process-wide limits.
    if not 0 <= request.content_length <= 68 * 1024**2 or request.chunked:
        bottle.abort(413, "Photo batch too large or missing length.")
    if not request.content_type.startswith("multipart/form-data"):
        return
    _, options = bottle._parse_http_header(request.headers["Content-Type"])[0]
    streams = request.environ["lablord.uploads"] = [request.body]
    parser = bottle._MultipartParser(streams[0], options.get("boundary"), request.content_length,
                                     mem_limit=256 * 1024, memfile_limit=16 * 1024, charset="utf8")
    post = bottle.FormsDict()
    post.recode_unicode = False
    for index, part in enumerate(parser.parse()):
        streams.append(part.file)
        if index >= 10:
            bottle.abort(400, "Too many form fields.")
        if part.filename:
            post[part.name] = bottle.FileUpload(part.file, part.name, part.filename, part.headerlist)
        elif part.is_buffered():
            post[part.name] = part.value
        else:
            bottle.abort(413, "Form field too large.")
    request.environ["bottle.request.post"] = post


def _close_uploads():
    for stream in request.environ.pop("lablord.uploads", ()):
        stream.close()


def verify_csrf(expected):
    token = request.headers.get("X-CSRF-Token") or request.forms.get("_csrf", "")
    if not expected or not expected.isascii() or not token.isascii() or not secrets.compare_digest(expected, token):
        bottle.abort(403, "Form expired. Sign in again before retrying.")


class Operator:
    def __init__(self, data_dir, app, render, *, demo=False):
        self.demo = None
        self.cookie_name = COOKIE
        if demo:
            salt = secrets.token_bytes(16)
            self.demo = ("demo", salt, operator.derive("demo", salt))
            self.cookie_name = "lablord_demo"
        self.root = data_dir
        self.render = render
        self.sessions = {}
        self.login_key = secrets.token_bytes(32)
        self.lock = Lock()
        self.login_lock = Lock()
        self.failures = self.retry_at = 0
        app.add_hook("after_request", _close_uploads)
        app.get("/login", callback=self.login_form)
        app.post("/login", callback=self.login)
        app.post("/logout", callback=self.logout)
        app.get("/profile", callback=self.profile)
        app.get("/session", callback=self.session)

    def guard(self):
        if request.path in PUBLIC and request.method in ("GET", "HEAD"):
            return
        try:
            record = self.demo or operator.load(self.root)
        except (OSError, ValueError, RecursionError):
            bottle.abort(503, "Local operator setup required.")
        request.environ["lablord.operator"] = record
        if request.path == "/login":
            return
        sid = request.get_cookie(self.cookie_name)
        with self.lock:
            session = self.sessions.get(sid)
        if not session or session[0] != record[2]:
            if (request.method == "GET" and not request.headers.get("HX-Request")
                    and not request.path.endswith("/version") and request.path != "/session"):
                bottle.redirect("/login", 303)
            bottle.abort(401, "Sign in again. No changes were saved.")
        request.environ["lablord.csrf"] = session[1]
        if request.method not in ("HEAD", "GET", "OPTIONS"):
            if request.path.endswith("/photos"):
                try:
                    _photo_batch()
                except UnicodeDecodeError:
                    bottle.abort(400, "Invalid form encoding.")
            verify_csrf(session[1])

    def login_token(self, nonce):
        return hmac.digest(self.login_key, nonce.encode(), "sha256").hex()

    def login_form(self, error=""):
        # Opening a second tab must not invalidate an existing sign-in form.
        nonce = request.get_cookie("lablord_login") or secrets.token_urlsafe(32)
        cookie("lablord_login", nonce)
        request.environ["lablord.csrf"] = self.login_token(nonce)
        return self.render("login.html", error=error, demo=bool(self.demo))

    def login(self):
        if request.content_length < 0 or request.content_length > 8192:
            bottle.abort(413, "Sign-in request too large.")
        nonce = request.get_cookie("lablord_login")
        verify_csrf(nonce and self.login_token(nonce))
        try:
            form = request.forms.decode()
        except UnicodeDecodeError:
            bottle.abort(400, "Invalid encoding.")
        name, salt, digest = request.environ["lablord.operator"]
        # Serialize memory-intensive hashes across the TCP and socket listeners.
        with self.login_lock:
            if time.monotonic() < self.retry_at:
                response.status = 429
                return self.login_form("Please wait before trying again.")
            actual = operator.derive(form.get("password", ""), salt)
            if not secrets.compare_digest(actual, digest) or form.get("username") != name:
                self.failures += 1
                if self.failures >= 5:
                    self.retry_at = time.monotonic() + 30
                response.status = 401
                return self.login_form("Sign-in failed.")
            self.failures = 0
        sid = secrets.token_urlsafe(32)
        with self.lock:
            self.sessions.pop(request.get_cookie(self.cookie_name), None)
            if len(self.sessions) >= 64:
                self.sessions.pop(next(iter(self.sessions)))
            self.sessions[sid] = digest, secrets.token_urlsafe(32)
        cookie(self.cookie_name, sid)
        bottle.redirect("/", 303)

    def logout(self):
        with self.lock:
            self.sessions.pop(request.get_cookie(self.cookie_name), None)
        response.delete_cookie(self.cookie_name, path="/")
        bottle.redirect("/login", 303)

    def profile(self):
        return self.render("profile.html", username=request.environ["lablord.operator"][0])

    def session(self):
        response.content_type = "text/plain; charset=UTF-8"
        return request.environ["lablord.csrf"]
