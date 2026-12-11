"""Local single-operator credentials. No web dependencies."""
import getpass
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import sys
import tempfile
import warnings


FILENAME = ".operator"


def derive(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=2**17, r=8, p=1,
                          maxmem=192 * 1024**2, dklen=32)


def load(root):
    path = Path(root) / FILENAME
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_size > 2048:
        raise ValueError("unsafe operator file")
    record = json.loads(path.read_bytes())
    if not isinstance(record, list) or len(record) != 3 or not all(isinstance(s, str) for s in record):
        raise ValueError("invalid operator file")
    name, salt, digest = record
    salt, digest = bytes.fromhex(salt), bytes.fromhex(digest)
    if not name or not name.isprintable() or len(name) > 80 or len(salt) != 16 or len(digest) != 32:
        raise ValueError("invalid operator file")
    return name, salt, digest


def save(root, name, password, *, reset=False):
    if not name or name != name.strip() or len(name) > 80 or not name.isprintable():
        raise ValueError("enter a printable username of up to 80 characters")
    if not 15 <= len(password) <= 256:
        raise ValueError("use a password of 15 to 256 characters")
    path = Path(root) / FILENAME
    salt = secrets.token_bytes(16)
    record = [name, salt.hex(), derive(password, salt).hex()]
    with tempfile.NamedTemporaryFile(dir=root, mode="w", delete=False) as out:
        tmp = Path(out.name)
        try:
            json.dump(record, out)
            out.flush()
            os.fsync(out.fileno())
            if reset:
                tmp.replace(path)
            else:
                os.link(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def configure(root, action):
    if not sys.stdin.isatty():
        raise ValueError("operator setup requires an interactive terminal")
    reset = action == "passwd"
    if not reset and (root / FILENAME).exists():
        raise ValueError("operator already configured; use auth passwd")
    try:
        name = load(root)[0] if reset else input("Username: ").strip()
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            password = getpass.getpass("New password (15–256 characters): ")
            if password != getpass.getpass("Confirm password: "):
                raise ValueError("passwords do not match")
    except (EOFError, getpass.GetPassWarning) as exc:
        raise ValueError("secure terminal input unavailable") from exc
    save(root, name, password, reset=reset)
    print("Operator credentials saved.")
    return 0
