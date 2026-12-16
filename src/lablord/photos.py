"""Private repair originals and disposable JPEG renditions."""
import io
import os
import re
import sqlite3
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from . import db
from .inventory import NotFound, ValidationError, _text

STAGES = {"intake": "Intake", "during": "During repair", "final": "Final", "other": "Other"}
MAX_BYTES = 16 * 1024 * 1024
_SIZES = {"thumb": 320, "preview": 1600}
_KEY = re.compile("[0-9a-f]{32}")
_NO_CAPTION = object()


def list_photos(con, tid):
    return [dict(row) for row in con.execute(
        "SELECT * FROM ticket_photos WHERE ticket_id=? ORDER BY id", (tid,))]


def get_photo(con, tid, pid):
    row = con.execute("SELECT * FROM ticket_photos WHERE ticket_id=? AND id=?", (tid, pid)).fetchone()
    if row is None:
        raise NotFound("Photo not found.")
    return dict(row)


def _directory(con, kind):
    filename = con.execute("PRAGMA database_list").fetchone()[2]
    root = Path(filename).parent / "photos"
    if not filename or root.is_symlink() or (root / kind).is_symlink():
        raise ValidationError("Unsafe photo directory.")
    return root / kind


def _checked_key(key):
    if not isinstance(key, str) or not _KEY.fullmatch(key):
        raise ValidationError("Invalid photo key.")
    return key


def _path(con, row, kind):
    path = _directory(con, kind) / _checked_key(row["storage_key"])
    if path.is_symlink():
        raise ValidationError("Unsafe photo file.")
    return path


def _create(path):
    return os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb")


def path_for(con, row, kind="original"):
    if kind != "original" and kind not in _SIZES:
        raise ValidationError("Unknown photo size.")
    path = _path(con, row, kind)
    if path.is_file():
        return path
    if kind == "original":
        raise NotFound("Photo file missing.")
    with path_for(con, row).open("rb") as source, _decode(source.read(MAX_BYTES + 1)) as image:
        from PIL import ImageOps
        if image.mode == "I;16":
            # Pillow cannot reduce 16-bit PNGs directly. Scale first: convert alone clips midtones to white.
            image = image.point(lambda value: value / 257 + 0.5).convert("L")
        image.thumbnail((_SIZES[kind], _SIZES[kind]))
        preview = ImageOps.exif_transpose(image).convert("RGB")
        preview.info.clear()
    with db.transaction(con):
        if not con.execute("SELECT 1 FROM ticket_photos WHERE storage_key=?", (path.name,)).fetchone():
            raise NotFound("Photo no longer exists.")
        path.parent.mkdir(mode=0o700, exist_ok=True)
        pending = path.parent / (".pending-" + uuid4().hex)
        with _create(pending) as out:
            preview.save(out, "JPEG", quality=88)
        pending.replace(path)
    return path


def _caption(stage, caption):
    if not isinstance(stage, str) or stage not in STAGES:
        raise ValidationError("Choose a photo stage.", "stage")
    if not isinstance(caption, str) or "\0" in caption:
        raise ValidationError("Invalid photo caption.", "caption")
    return _text(caption, "caption", 500) or ""


def _decode(data):
    if len(data) > MAX_BYTES:
        raise ValidationError("Photo exceeds 16 MiB.")
    try:
        from PIL import Image
    except ImportError as exc:
        raise ValidationError("Photo processing requires Pillow.") from exc
    try:
        image = Image.open(io.BytesIO(data), formats=("JPEG", "PNG", "WEBP"))
        if image.width * image.height > 50_000_000:
            raise ValidationError("Photo exceeds 50 megapixels.")
        if getattr(image, "is_animated", False):
            raise ValidationError("Animated photos are not supported.")
        if image.format == "PNG":
            image.verify()  # load() alone accepts a missing end chunk.
            image = Image.open(io.BytesIO(data), formats=("PNG",))
        image.load()
        return image
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        raise ValidationError("Choose a valid JPEG, PNG or WebP photo.") from exc


def add_photo(con, tid, stream, stage, caption=_NO_CAPTION):
    """Return the photo row. A retry omitting the caption accepts the existing one."""
    return upload_photo(con, tid, stream, stage, caption)[0]


def upload_photo(con, tid, stream, stage, caption):
    """Return (photo row, created) from the same transaction as the duplicate check."""
    supplied = caption is not _NO_CAPTION
    caption = _caption(stage, caption if supplied else "")
    data = stream.read(MAX_BYTES + 1)
    with _decode(data) as image:
        mime = image.get_format_mimetype()
    digest = sha256(data).hexdigest()
    with db.transaction(con):
        if not con.execute("SELECT 1 FROM tickets WHERE id=?", (tid,)).fetchone():
            raise NotFound("Repair not found.")
        prior = con.execute("SELECT * FROM ticket_photos WHERE ticket_id=? AND stage=? AND sha256=?",
                            (tid, stage, digest)).fetchone()
        if prior:
            # The upload already matches the recorded digest. Compare every byte, including EOF.
            try:
                with path_for(con, prior).open("rb") as source:
                    intact = prior["size_bytes"] == len(data) and source.read(len(data) + 1) == data
            except (NotFound, OSError):
                intact = False
            if not intact:
                raise ValidationError(f"Photo #{prior['id']} original is missing, unreadable or damaged. "
                                      "Nothing was overwritten. Check your backup.")
            if supplied and caption != prior["caption"]:
                raise ValidationError(f"Photo #{prior['id']} already exists in this stage. "
                                      f"Different caption not saved. Use Edit photo #{prior['id']}.", "caption")
            return dict(prior), False
        key = uuid4().hex
        folder = _directory(con, "original")
        folder.parent.mkdir(mode=0o700, exist_ok=True)
        folder.mkdir(mode=0o700, exist_ok=True)
        with _create(folder / key) as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        cur = con.execute(
            "INSERT INTO ticket_photos(ticket_id,stage,caption,storage_key,mime,size_bytes,sha256) "
            "VALUES (?,?,?,?,?,?,?)", (tid, stage, caption, key, mime, len(data), digest))
        return get_photo(con, tid, cur.lastrowid), True


def snapshot(row):
    fields = (row["id"], row["ticket_id"], row["storage_key"], row["sha256"], row["stage"], row["caption"])
    return sha256(repr(fields).encode()).hexdigest()


def _confirmed(con, tid, pid, expected):
    row = get_photo(con, tid, pid)
    if snapshot(row) != expected:
        raise ValidationError("Photo changed. Review it before trying again.")
    return row


@db.atomic
def edit_photo(con, tid, pid, stage, caption, expected):
    _confirmed(con, tid, pid, expected)
    caption = _caption(stage, caption)
    try:
        con.execute("UPDATE ticket_photos SET stage=?, caption=? WHERE id=?", (stage, caption, pid))
    except sqlite3.IntegrityError as exc:
        raise ValidationError("This photo is already in that stage.") from exc
    return get_photo(con, tid, pid)


def delete_photo(con, tid, pid, expected):
    nested = con.in_transaction
    with db.transaction(con):
        row = _confirmed(con, tid, pid, expected)
        paths = [_path(con, row, kind) for kind in ("original", *_SIZES)]
        con.execute("DELETE FROM ticket_photos WHERE id=?", (pid,))
    # Never unlink before commit; nested callers can reconcile after committing.
    if not nested:
        for path in paths:
            path.unlink(missing_ok=True)


def reconcile(con):
    """Remove only managed files without committed references, excluding uploads in flight."""
    if con.in_transaction:
        raise ValidationError("Commit pending changes before cleaning up photos.")
    removed = 0
    with db.transaction(con):
        keys = {_checked_key(row[0]) for row in con.execute("SELECT storage_key FROM ticket_photos")}
        for kind in ("original", *_SIZES):
            folder = _directory(con, kind)
            if not folder.exists():
                continue
            for path in folder.iterdir():
                name = path.name if kind == "original" else path.name.removeprefix(".pending-")
                if (path.name not in keys and _KEY.fullmatch(name)
                        and not path.is_symlink() and path.is_file()):
                    path.unlink()
                    removed += 1
    return removed
