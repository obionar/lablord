import os
import subprocess
import sys
import tempfile
from pathlib import Path

from . import db


UNIT_NAME = "lablord.service"


class ServiceError(RuntimeError):
    pass


def _app_dir():
    return Path(__file__).resolve().parents[2]


def _python():
    venv_python = _app_dir() / ".venv" / "bin" / "python"
    if venv_python.is_file() and os.access(venv_python, os.X_OK):
        return venv_python.absolute()
    return Path(sys.executable).absolute()


def _unit_path(scope):
    if scope == "system":
        return Path("/etc/systemd/system") / UNIT_NAME
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return config_home.expanduser().resolve() / "systemd" / "user" / UNIT_NAME


def _quote(value):
    text = str(value)
    if any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise ServiceError("service paths cannot contain control characters")
    text = text.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    return f'"{text}"'


def render_unit(data_dir, port=8000, scope="user", user=None):
    app_dir = _app_dir()
    lines = [
        "[Unit]",
        "Description=LabLord repair shop",
        "After=network.target",
        "",
        "[Service]",
        "Type=simple",
    ]
    if scope == "system":
        lines.append(f"User={user}")
    lines += [
        f"ExecStart={_quote(_python())} {_quote(app_dir / 'bin' / 'lablord')} "
        f"--data-dir {_quote(Path(data_dir).resolve())} serve --port {port}",
        "Environment=PYTHONUNBUFFERED=1",
        "Restart=on-failure",
        "RestartSec=3",
        "UMask=0077",
        "",
        "[Install]",
        "WantedBy=" + ("multi-user.target" if scope == "system" else "default.target"),
        "",
    ]
    return "\n".join(lines)


def _write_unit(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{UNIT_NAME}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _systemctl(scope, *args):
    command = ["systemctl"]
    if scope == "user":
        command.append("--user")
    command.extend(args)
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False)
    except OSError as exc:
        raise ServiceError(f"could not run systemctl: {exc}") from exc
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise ServiceError(f"systemctl {' '.join(args)} failed: {detail or 'unknown error'}")


def _require_system_root(scope):
    if scope == "system" and (not hasattr(os, "geteuid") or os.geteuid() != 0):
        raise ServiceError("system service commands require root; run with sudo")


def install(data_dir, port=8000, scope="user", user=None):
    _require_system_root(scope)
    data_dir = Path(data_dir).resolve()
    database = data_dir / db.FILENAME
    if not database.is_file():
        raise ServiceError(f"no initialized database at {database}; run lablord init first")
    if user is not None and scope != "system":
        raise ServiceError("--user requires --scope system")
    if scope == "system":
        import pwd

        user = user or os.environ.get("SUDO_USER")
        if not user:
            raise ServiceError("system service install needs a non-root --user USER")
        try:
            account = pwd.getpwnam(user)
        except KeyError as exc:
            raise ServiceError(f"unknown service user: {user}") from exc
        if account.pw_uid == 0:
            raise ServiceError("system service install needs a non-root --user USER")
        if database.stat().st_uid != account.pw_uid:
            raise ServiceError(f"{database} must be owned by service user {user}")
        user = account.pw_uid
    path = _unit_path(scope)
    _write_unit(path, render_unit(data_dir, port, scope, user))
    _systemctl(scope, "daemon-reload")
    _systemctl(scope, "enable", UNIT_NAME)
    _systemctl(scope, "restart", UNIT_NAME)
    return path


def control(action, scope):
    _require_system_root(scope)
    _systemctl(scope, action, UNIT_NAME)
