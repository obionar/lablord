import json
import os
import re
import socket
import stat
import subprocess
import tempfile
from pathlib import Path

from . import db


UNIT_NAME = "lablord.service"
_BUS_NAME = "org.freedesktop.systemd1"
_UNIT_OBJECT = "/org/freedesktop/systemd1/unit/lablord_2eservice"


class ServiceError(RuntimeError):
    pass


def notify_ready() -> bool:
    """Send systemd readiness from the main process after binding the listener."""
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return False
    if address.startswith("@"):
        address = "\0" + address[1:]
    elif not address.startswith("/"):
        raise ServiceError("could not notify systemd of readiness: invalid NOTIFY_SOCKET")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.settimeout(1)
            sock.sendto(b"READY=1", address)
    except (OSError, ValueError) as exc:
        raise ServiceError(f"could not notify systemd of readiness: {exc}") from exc
    return True


def _app_dir():
    return Path(__file__).resolve().parents[2]


def _venv_python():
    return _app_dir() / ".venv" / "bin" / "python"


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
        "Type=notify",
        "NotifyAccess=main",
        "TimeoutStartSec=30s",
    ]
    if scope == "system":
        lines.append(f"User={user}")
    lines += [
        f"ExecStart={_quote(_venv_python())} {_quote(app_dir / 'bin' / 'lablord')} "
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


def _write_unit(path, content, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{UNIT_NAME}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        os.chmod(tmp, mode)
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
        message = f"systemctl {' '.join(args)} failed: {detail or 'unknown error'}"
        if args and args[0] in ("start", "restart"):
            option = "--user-unit" if scope == "user" else "--unit"
            message += f". Inspect startup logs with: journalctl {option}={UNIT_NAME} -n 50"
        raise ServiceError(message)
    return result.stdout


def _require_system_root(scope):
    if scope == "system" and (not hasattr(os, "geteuid") or os.geteuid() != 0):
        raise ServiceError("system service commands require root; run with sudo")


def install(data_dir, port=8000, scope="user", user=None):
    _require_system_root(scope)
    data_dir = Path(data_dir).resolve()
    database = data_dir / db.FILENAME
    if not database.is_file():
        raise ServiceError(f"no initialized database at {database}; run lablord init first")
    venv_python = _venv_python()
    if not venv_python.is_file() or not os.access(venv_python, os.X_OK):
        raise ServiceError(f"project virtualenv is missing at {venv_python}; run sh bin/setup-venv first")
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
    try:
        old_mode = path.lstat().st_mode
    except FileNotFoundError:
        old_unit = None
    else:
        if not stat.S_ISREG(old_mode):
            raise ServiceError(f"refusing to replace non-regular unit at {path}")
        old_unit = path.read_bytes()
    fields = "LoadState,ActiveState,UnitFileState,FragmentPath"
    output = _systemctl(scope, "show", "--all", f"--property={fields}", UNIT_NAME)
    state = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    active = state.get("ActiveState")
    enabled = state.get("UnitFileState")
    if old_unit is None:
        restorable = state.get("LoadState") == "not-found" and active == "inactive"
    else:
        fragment = state.get("FragmentPath")
        restorable = (state.get("LoadState") == "loaded" and active in ("active", "inactive", "failed")
                      and fragment and Path(fragment).resolve() == path.resolve()
                      and enabled in ("enabled", "disabled", "enabled-runtime"))
    if not restorable:
        raise ServiceError(f"cannot safely replace {UNIT_NAME}: unexpected systemd unit or state")

    _write_unit(path, render_unit(data_dir, port, scope, user).encode("utf-8"))
    enabling = restarting = False
    try:
        _systemctl(scope, "daemon-reload")
        restarting = True
        _systemctl(scope, "restart", UNIT_NAME)
        if enabled != "enabled":
            enabling = True
            _systemctl(scope, "enable", UNIT_NAME)
    except (ServiceError, KeyboardInterrupt) as exc:
        errors = []

        def attempt(action, *args, **kwargs):
            try:
                action(*args, **kwargs)
                return True
            except (OSError, ServiceError) as error:
                errors.append(str(error))
                return False

        if restarting and active != "active":
            attempt(_systemctl, scope, "stop", UNIT_NAME)
        if enabling:
            attempt(_systemctl, scope, "disable", "--no-reload", UNIT_NAME)
        if old_unit is None:
            restored = attempt(path.unlink, missing_ok=True)
        else:
            restored = attempt(_write_unit, path, old_unit, stat.S_IMODE(old_mode))
        if restored:
            if enabling and enabled == "enabled-runtime":
                attempt(_systemctl, scope, "enable", "--runtime", "--no-reload", UNIT_NAME)
            reloaded = attempt(_systemctl, scope, "daemon-reload")
            if reloaded and restarting and active == "active":
                attempt(_systemctl, scope, "reset-failed", UNIT_NAME)
                attempt(_systemctl, scope, "restart", UNIT_NAME)
        if errors:
            raise ServiceError(f"{exc or 'install interrupted'}; rollback incomplete: {'; '.join(errors)}") from exc
        raise
    return path


def control(action, scope):
    _require_system_root(scope)
    _systemctl(scope, action, UNIT_NAME)


def _configured_target(scope):
    # `systemctl show ExecStart` joins arguments with spaces and loses their
    # boundaries. Use the actual argv rather than guessing where a path ends.
    command = ["busctl", f"--{scope}", "--auto-start=no", "--json=short", "get-property", _BUS_NAME,
               _UNIT_OBJECT, f"{_BUS_NAME}.Service", "ExecStartEx"]
    try:
        result = subprocess.run(command, capture_output=True, encoding="utf-8",
                                check=True, timeout=5)
        reply = json.loads(result.stdout)
        if reply["type"] != "a(sasasttttuii)":
            return None, None
        [record] = reply["data"]
        executable, argv, flags = record[:3]
        python, launcher, data_flag, data_dir, action, port_flag, port = argv
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return None, None
    if not isinstance(argv, list) or not all(isinstance(arg, str) for arg in argv):
        return None, None
    if (flags != [] or executable != python or not python.startswith("/")
            or not re.fullmatch(r"(?:python|pypy)(?:[0-9]+(?:\.[0-9]+)*)?", Path(python).name)
            or not launcher.startswith("/") or not launcher.endswith("/bin/lablord")
            or "$" in launcher.replace("$$", "")
            or (data_flag, action, port_flag) != ("--data-dir", "serve", "--port")):
        return None, None

    if (not data_dir.startswith("/") or "$" in data_dir.replace("$$", "")
            or any(ord(char) < 32 or ord(char) == 127 for char in data_dir)):
        data_dir = None
    else:
        data_dir = data_dir.replace("$$", "$")
    url = None
    if 1 <= len(port) <= 5 and port.isascii() and port.isdecimal() and 1 <= int(port) <= 65535:
        url = f"http://127.0.0.1:{int(port)}"
    return data_dir, url


def _service_user(scope, properties):
    user = properties.get("User")
    if user is None or properties.get("DynamicUser") == "yes":
        return user or None
    if user and not (user.isascii() and user.isdecimal()):
        return user

    import pwd

    uid = int(user) if user else (os.geteuid() if scope == "user" else 0)
    try:
        return pwd.getpwuid(uid).pw_name
    except (KeyError, OverflowError):
        return str(uid)


def status(scope: str) -> dict:
    """Return manager state and configured service target, not an HTTP probe.

    Target fields are strings or None when the manager cannot expose an
    unambiguous value. No unit-file or CLI-default fallback is used.
    """
    if scope not in ("user", "system"):
        raise ServiceError(f"unknown service scope: {scope}")
    fields = "LoadState,ActiveState,SubState,Type,User,DynamicUser,RootDirectory,RootImage"
    output = _systemctl(scope, "show", "--all", f"--property={fields}", UNIT_NAME)
    properties = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    load_state = properties.get("LoadState")
    state = properties.get("ActiveState")
    if not load_state or not state:
        raise ServiceError(f"systemctl show did not report state for {UNIT_NAME}")
    data_dir = url = user = None
    if load_state == "loaded":
        data_dir, url = _configured_target(scope)
        if properties.get("RootDirectory") not in (None, "", "/") or properties.get("RootImage"):
            # A path in the service's filesystem need not refer to the same host directory.
            data_dir = None
        user = _service_user(scope, properties)
    return {"scope": scope, "load_state": load_state, "state": state,
            "sub_state": properties.get("SubState") or None,
            "unit_type": properties.get("Type") or None,
            "data_dir": data_dir, "url": url, "user": user}
