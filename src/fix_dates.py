"""Fix filesystem mtime on device's photos to match EXIF DateTimeOriginal.

Workflow:
  1. Discover image paths on device (auto, via pull_device.discover).
  2. For each file, fetch a small header (default 128KB) via
     'adb exec-out head -c'. Cheap — far less than full file.
  3. Parse EXIF DateTimeOriginal locally. If absent, fall back to
     parsing the date from the filename (handles screenshots,
     WhatsApp, standard camera filenames).
  4. Run 'touch -t YYYYMMDDhhmm.ss' on the device for each file with
     a parseable date. Touches batched per adb shell call.

Default mode is --dry-run (prints plan only). Use --apply to commit.
The operation is idempotent — re-running --apply sets the same mtime.

Usage:
    python src/fix_dates.py --device AKSC025905002381            # dry-run
    python src/fix_dates.py --device AKSC025905002381 --apply    # commit
"""
from __future__ import annotations

import argparse
import concurrent.futures
import re
import shlex
import subprocess
import sys
from datetime import datetime
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageFile, UnidentifiedImageError
from tqdm import tqdm

ImageFile.LOAD_TRUNCATED_IMAGES = True  # tolerate the missing tail

try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
except ImportError:
    print("warning: pillow-heif not installed — HEIC EXIF will be unreadable",
          file=sys.stderr)

sys.path.insert(0, str(Path(__file__).parent))
from pull_device import (  # noqa: E402
    auto_discover_roots,
    device_label,
    discover,
    list_connected_devices,
    load_paths_from_file,
    resolve_serial,
    run_adb,
)

DEFAULT_HEADER_BYTES = 128 * 1024
EXIF_IFD_PHOTO = 0x8769
EXIF_TAG_DATETIME_ORIGINAL = 36867
EXIF_TAG_DATETIME = 306
TOUCH_BATCH_SIZE = 100

# Filename date patterns, ordered most-specific first. Each match must
# yield a 6-tuple (Y, M, D, h, m, s) or 3-tuple (Y, M, D).
FILENAME_PATTERNS: list[re.Pattern[str]] = [
    # IMG_20210830_142030.jpg, VID_..., Screenshot_..., PXL_...
    re.compile(r"(?:^|/)[A-Za-z]+[_-]?(\d{4})(\d{2})(\d{2})[_-](\d{2})(\d{2})(\d{2})"),
    # 20210830_142030.jpg (camera default on some devices)
    re.compile(r"(?:^|/)(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})"),
    # IMG20250811105253.jpg (Honor / Huawei camera default)
    re.compile(r"(?:^|/)IMG(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})"),
    # IMG-YYYYMMDD-WAxxxx.jpg (WhatsApp, no time)
    re.compile(r"(?:^|/)[A-Za-z]+-(\d{4})(\d{2})(\d{2})-WA"),
]


def fetch_header(serial: str, remote_path: str, n_bytes: int) -> bytes:
    """Fetch first n_bytes of remote_path via 'adb exec-out head -c'."""
    cmd = [
        "adb", "-s", serial, "exec-out",
        f"head -c {n_bytes} {shlex.quote(remote_path)}",
    ]
    result = subprocess.run(cmd, capture_output=True, check=False)
    return result.stdout


def parse_exif_datetime(header_bytes: bytes) -> str | None:
    """Return DateTimeOriginal as 'YYYY:MM:DD HH:MM:SS', or None."""
    try:
        with Image.open(BytesIO(header_bytes)) as img:
            exif = img.getexif()
            if not exif:
                return None
            ifd = exif.get_ifd(EXIF_IFD_PHOTO)
            value = ifd.get(EXIF_TAG_DATETIME_ORIGINAL)
            if not value:
                value = exif.get(EXIF_TAG_DATETIME)
            return str(value).strip("\x00 ") if value else None
    except (UnidentifiedImageError, OSError, ValueError, KeyError, TypeError):
        return None


def parse_filename_datetime(path: str) -> str | None:
    """Try to recover 'YYYY:MM:DD HH:MM:SS' from common filename patterns."""
    now_year = datetime.now().year
    for pat in FILENAME_PATTERNS:
        m = pat.search(path)
        if not m:
            continue
        groups = m.groups()
        try:
            if len(groups) == 6:
                y, mo, d, h, mi, s = (int(g) for g in groups)
            elif len(groups) == 3:
                y, mo, d = (int(g) for g in groups)
                h, mi, s = 12, 0, 0
            else:
                continue
            dt = datetime(y, mo, d, h, mi, s)
        except ValueError:
            continue
        if 2000 <= dt.year <= now_year + 1:
            return dt.strftime("%Y:%m:%d %H:%M:%S")
    return None


def to_touch_string(date_str: str) -> str | None:
    """Convert 'YYYY:MM:DD HH:MM:SS' to touch -t format YYYYMMDDhhmm.ss."""
    try:
        dt = datetime.strptime(date_str, "%Y:%m:%d %H:%M:%S")
        return dt.strftime("%Y%m%d%H%M.%S")
    except ValueError:
        return None


def discover_date(serial: str, path: str, header_bytes: int
                  ) -> tuple[str, str | None, str]:
    """Return (path, touch_string or None, source_label)."""
    header = fetch_header(serial, path, header_bytes)
    if header:
        exif_dt = parse_exif_datetime(header)
        if exif_dt:
            ts = to_touch_string(exif_dt)
            if ts:
                return (path, ts, "exif")
    fname_dt = parse_filename_datetime(path)
    if fname_dt:
        ts = to_touch_string(fname_dt)
        if ts:
            return (path, ts, "filename")
    return (path, None, "none")


def run_touch_batch(serial: str, batch: list[tuple[str, str]]) -> tuple[int, str]:
    """Run a batch of touches in one adb shell call. Returns (success_count, stderr)."""
    parts = [f"touch -t {ts} {shlex.quote(path)}" for path, ts in batch]
    # `;` (not `&&`) so one failure doesn't abort the rest.
    cmd = " ; ".join(parts)
    result = run_adb(["shell", cmd], serial=serial, check=False)
    err = (result.stderr or "").strip()
    # Each failed touch emits a stderr line. Count successes by subtracting.
    err_lines = [
        line for line in err.splitlines()
        if line.strip() and "touch:" in line
    ]
    return (len(batch) - len(err_lines), err)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", help="ADB serial (auto-detect if only one)")
    parser.add_argument("--remote-root", action="append", default=None,
                        help="Remote root to scan (repeatable; default: auto-discover)")
    parser.add_argument("--paths-from", type=Path,
                        help="Skip discovery; read remote paths from CSV/text")
    parser.add_argument("--header-bytes", type=int, default=DEFAULT_HEADER_BYTES,
                        help=f"Bytes per file for EXIF parse (default {DEFAULT_HEADER_BYTES})")
    parser.add_argument("--workers", type=int, default=8,
                        help="Parallel header-fetch workers")
    parser.add_argument("--apply", action="store_true",
                        help="Actually run touch on device (without this: dry-run)")
    parser.add_argument("--out", type=Path,
                        help="Write per-file plan to this CSV")
    parser.add_argument("--list-devices", action="store_true",
                        help="List connected devices and exit")
    args = parser.parse_args(argv)

    if args.list_devices:
        for s in list_connected_devices():
            print(f"{s:<20} {device_label(s)}")
        return 0

    serial = resolve_serial(args.device)
    print(f"Using device: {serial} ({device_label(serial)})")

    if args.paths_from:
        if not args.paths_from.is_file():
            sys.exit(f"error: --paths-from file not found: {args.paths_from}")
        paths = load_paths_from_file(args.paths_from)
        print(f"Loaded {len(paths)} paths from {args.paths_from}")
    else:
        roots = args.remote_root if args.remote_root else auto_discover_roots(serial)
        paths = discover(serial, roots)

    if not paths:
        print("No images found.")
        return 1

    print(f"\nFetching first {args.header_bytes // 1024}KB of each of "
          f"{len(paths)} files...")

    plan: list[tuple[str, str]] = []
    counts = {"exif": 0, "filename": 0, "none": 0}

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as ex:
        futures = [
            ex.submit(discover_date, serial, p, args.header_bytes)
            for p in paths
        ]
        for fut in tqdm(
            concurrent.futures.as_completed(futures),
            total=len(paths), desc="EXIF", unit="file",
        ):
            path, ts, source = fut.result()
            counts[source] += 1
            if ts:
                plan.append((path, ts))

    print(
        f"\nDate sources: exif={counts['exif']}, filename={counts['filename']}, "
        f"none={counts['none']}"
    )
    print(f"Plan: {len(plan)} files have a date that can be applied.")

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with open(args.out, "w") as f:
            f.write("rel_path,touch_str\n")
            for p, t in plan:
                f.write(f'"{p}",{t}\n')
        print(f"Wrote plan to {args.out}")

    if not plan:
        return 0

    print("\nSample plan (first 10):")
    for p, t in plan[:10]:
        try:
            dt = datetime.strptime(t, "%Y%m%d%H%M.%S")
            iso = dt.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            iso = t
        print(f"  {iso}  ←  ...{p[-70:]}")

    if not args.apply:
        print("\n--apply not given — dry run, no mtimes changed.")
        print("Re-run with --apply to commit the changes.")
        return 0

    print(f"\nApplying touches in batches of {TOUCH_BATCH_SIZE}...")
    total_ok = 0
    err_examples: list[str] = []
    with tqdm(total=len(plan), desc="touch", unit="file") as pbar:
        for i in range(0, len(plan), TOUCH_BATCH_SIZE):
            batch = plan[i:i + TOUCH_BATCH_SIZE]
            ok, err = run_touch_batch(serial, batch)
            total_ok += ok
            if err and len(err_examples) < 5:
                err_examples.append(err.splitlines()[0][:200])
            pbar.update(len(batch))

    print(f"\nDone. {total_ok}/{len(plan)} mtimes updated.")
    if err_examples:
        print("Sample errors:")
        for e in err_examples:
            print(f"  {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
