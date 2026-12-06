"""Photo storage: uploads are re-encoded without metadata and kept as files outside the database.

- Privacy: phone photos carry EXIF/XMP (GPS position, device, owner name). Every stored copy is re-encoded from pixels
  only, so nothing but the picture leaves the server through the image endpoints. Callers that need the capture time
  (walk/feeding verification) read it from the original bytes *before* calling save_image().
- Size: files go to HELLOPUPPY_MEDIA_DIR (default backend/data/media/) as YYYY/MM/<random>.<ext>; the database keeps
  only `images.storage_path`. Very old SQLite databases kept photos in an `image_data` BLOB column:
  tools/migrate_sqlite_to_postgres.py moves those to files with save_legacy_photo().
- Hosts without a persistent disk (Render free web services lose local files on every restart): set
  HELLOPUPPY_MEDIA_STORE=db and photos go to the `image_blobs` table instead, under a storage_path starting with "db/".
  HELLOPUPPY_MEDIA_MAX_SIDE (pixels, optional) shrinks large photos first so a small free database lasts longer.
"""

from __future__ import annotations

import io
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

try:  # iPhone photos are HEIC by default and Galaxy's "high efficiency" photos are HEIF: let Pillow open them
    from pillow_heif import register_heif_opener
    register_heif_opener()
except ImportError:  # optional: without it HEIC uploads are rejected with a clear message
    pass

DEFAULT_MEDIA_DIR = Path(__file__).parent / "data" / "media"
EXTENSIONS = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
FORMATS = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP"}
DB_PREFIX = "db/"


def media_dir() -> Path:
    configured = os.getenv("HELLOPUPPY_MEDIA_DIR")
    return Path(configured).expanduser().resolve() if configured else DEFAULT_MEDIA_DIR


def stores_in_database() -> bool:
    return os.getenv("HELLOPUPPY_MEDIA_STORE", "file").strip().lower() == "db"


def _max_side() -> int:
    try:
        return max(0, int(os.getenv("HELLOPUPPY_MEDIA_MAX_SIDE", "0")))
    except ValueError:
        return 0


def strip_metadata(data: bytes, mime: str) -> bytes:
    """Re-encode the pixels only (orientation applied first, so the picture still looks the same)."""
    image = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
    keep_alpha = mime != "image/jpeg" and (image.mode in ("RGBA", "LA") or "transparency" in image.info)
    image = image.convert("RGBA" if keep_alpha else "RGB")
    if (limit := _max_side()) and max(image.size) > limit:
        image.thumbnail((limit, limit), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    options = {"JPEG": {"quality": 90, "optimize": True}, "PNG": {"optimize": True}, "WEBP": {"quality": 90}}[FORMATS[mime]]
    # No exif=/icc_profile=/pnginfo= arguments: Pillow then writes no metadata blocks at all.
    image.save(out, FORMATS[mime], **options)
    return out.getvalue()


def _write(data: bytes, mime: str) -> str:
    now = datetime.now(timezone.utc)
    relative = Path(f"{now:%Y}") / f"{now:%m}" / f"{secrets.token_hex(16)}.{EXTENSIONS[mime]}"
    target = media_dir() / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(".part")
    temporary.write_bytes(data)
    temporary.replace(target)  # never leave a half-written photo under the final name
    return relative.as_posix()


def _write_db(db: Any, data: bytes, mime: str) -> str:
    storage_path = f"{DB_PREFIX}{secrets.token_hex(16)}.{EXTENSIONS[mime]}"
    db.execute("INSERT INTO image_blobs(storage_path, data) VALUES(%s, %s)", (storage_path, data))
    return storage_path


def save_image(data: bytes, mime: str, db: Any = None) -> str:
    """Strip metadata, store the photo and return the path to keep in images.storage_path.

    With HELLOPUPPY_MEDIA_STORE=db the photo is written through `db` (the caller's transaction), so it is saved
    together with its images row or not at all.
    """
    cleaned = strip_metadata(data, mime)
    if stores_in_database():
        if db is None:
            from .database import transaction
            with transaction() as own:
                return _write_db(own, cleaned, mime)
        return _write_db(db, cleaned, mime)
    return _write(cleaned, mime)


def read_image(storage_path: str) -> bytes:
    if storage_path.startswith(DB_PREFIX):
        from .database import db_connection
        with db_connection() as db:
            row = db.execute("SELECT data FROM image_blobs WHERE storage_path=%s", (storage_path,)).fetchone()
        if row is None:
            raise FileNotFoundError(storage_path)
        return bytes(row["data"])
    path = (media_dir() / storage_path).resolve()
    if media_dir().resolve() not in path.parents:  # storage_path only ever comes from _write, but never escape media_dir
        raise FileNotFoundError(storage_path)
    return path.read_bytes()


def save_legacy_photo(data: bytes, mime: str) -> str:
    """Like save_image() for a photo taken out of an old database: an unreadable one is kept as it was, not lost."""
    try:
        cleaned = strip_metadata(data, mime)
    except Exception:
        cleaned = data
    return _write(cleaned, mime)
