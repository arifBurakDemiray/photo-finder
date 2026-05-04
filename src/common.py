"""Shared helpers for the photo migration toolkit."""
from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path
from typing import Iterator, Optional

from PIL import Image

try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
except ImportError:
    print(
        "warning: pillow-heif not installed — HEIC EXIF will be unreadable",
        file=sys.stderr,
    )

MEDIA_EXTENSIONS = {
    # Images
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp",
    ".heic", ".heif", ".dng", ".tif", ".tiff",
    # Videos
    ".mp4", ".mov", ".3gp", ".mkv", ".avi", ".webm", ".m4v",
}

# EXIF DateTimeOriginal lives inside the Exif sub-IFD (tag 0x8769), not the
# top-level IFD0. Pillow's getexif() returns IFD0 only — you have to descend.
EXIF_IFD_PHOTO = 0x8769
EXIF_TAG_DATETIME_ORIGINAL = 36867
EXIF_TAG_DATETIME = 306  # IFD0 modify-date fallback


def is_media(path: Path) -> bool:
    return path.suffix.lower() in MEDIA_EXTENSIONS


def iter_media(root: Path) -> Iterator[Path]:
    for dirpath, _, filenames in os.walk(root):
        for name in filenames:
            p = Path(dirpath) / name
            if is_media(p):
                yield p


def sha256_file(path: Path, chunk_size: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for buf in iter(lambda: f.read(chunk_size), b""):
            h.update(buf)
    return h.hexdigest()


def read_exif_datetime_original(path: Path) -> Optional[str]:
    """Return EXIF DateTimeOriginal as a string, or None if absent/unparseable."""
    try:
        with Image.open(path) as img:
            exif = img.getexif()
            if not exif:
                return None
            photo_ifd = exif.get_ifd(EXIF_IFD_PHOTO)
            value = photo_ifd.get(EXIF_TAG_DATETIME_ORIGINAL)
            if value:
                return str(value).strip("\x00 ")
            value = exif.get(EXIF_TAG_DATETIME)
            return str(value).strip("\x00 ") if value else None
    except Exception:
        return None
