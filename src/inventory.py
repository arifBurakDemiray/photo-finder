"""Build a manifest (SQLite DB) of all images under a directory.

Records: relative path, size, SHA-256, filesystem mtime, EXIF DateTimeOriginal.
Resumable: skips files already in the manifest with matching size+mtime.

Usage:
    python src/inventory.py data/old --db data/manifests/old.sqlite
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

from tqdm import tqdm

from common import iter_media, read_exif_datetime_original, sha256_file

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    rel_path                TEXT PRIMARY KEY,
    size                    INTEGER NOT NULL,
    sha256                  TEXT NOT NULL,
    mtime                   REAL NOT NULL,
    exif_datetime_original  TEXT,
    scanned_at              TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_files_sha256 ON files(sha256);
"""


def build_manifest(root: Path, db_path: Path) -> tuple[int, int, int]:
    conn = sqlite3.connect(db_path)
    conn.executescript(SCHEMA)

    images = list(iter_media(root))
    written = 0
    skipped = 0
    no_exif = 0

    for path in tqdm(images, desc=f"Scanning {root.name}", unit="file"):
        rel = str(path.relative_to(root))
        stat = path.stat()
        size = stat.st_size
        mtime = stat.st_mtime

        existing = conn.execute(
            "SELECT size, mtime FROM files WHERE rel_path = ?", (rel,)
        ).fetchone()
        if existing and existing[0] == size and abs(existing[1] - mtime) < 1e-6:
            skipped += 1
            continue

        digest = sha256_file(path)
        exif_dt = read_exif_datetime_original(path)
        if exif_dt is None:
            no_exif += 1
        scanned_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

        conn.execute(
            """
            INSERT OR REPLACE INTO files
              (rel_path, size, sha256, mtime, exif_datetime_original, scanned_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (rel, size, digest, mtime, exif_dt, scanned_at),
        )
        written += 1
        if written % 100 == 0:
            conn.commit()

    conn.commit()
    conn.close()
    return written, skipped, no_exif


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="Directory to scan")
    parser.add_argument("--db", type=Path, required=True, help="SQLite manifest path")
    args = parser.parse_args(argv)

    if not args.root.is_dir():
        print(f"error: {args.root} is not a directory", file=sys.stderr)
        return 2

    args.db.parent.mkdir(parents=True, exist_ok=True)
    written, skipped, no_exif = build_manifest(args.root.resolve(), args.db)
    print(
        f"Done. Hashed {written} new/changed files, skipped {skipped} unchanged, "
        f"{no_exif} without readable EXIF DateTimeOriginal."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
