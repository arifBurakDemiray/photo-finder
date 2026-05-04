"""Find files with identical SHA-256 on a single device — true byte
duplicates, independent of folder structure or filename.

Reads --db (manifest from hash_device.py). Groups files by sha256. For
each group with 2+ entries, picks one to keep using a path-priority
heuristic and marks the rest as removable.

Keeper priority (lower wins):
  /DCIM/Camera/        — gallery canonical
  /DCIM/<elsewhere>/   — gallery primary
  /Pictures/           — gallery secondary
  (default)            — anything else
  /Android/data/       — app sandbox (deprioritized)
  /storage-0/, /storage-1/, /MigrationRescue/  — migration containers
                          (deprioritized so the cleaner top-level path wins)
Tiebreak: fewer slashes, then alphabetic.

Default mode is dry-run + CSV report. Pass --apply to rm the
non-keeper duplicates on device via batched adb shell rm.

Usage:
    python src/find_duplicates.py --db data/manifests/target.sqlite
    python src/find_duplicates.py --db data/manifests/target.sqlite \\
                                  --device AKSC025905002381 --apply
"""
from __future__ import annotations

import argparse
import csv
import shlex
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

from tqdm import tqdm

sys.path.insert(0, str(Path(__file__).parent))
from pull_device import (  # noqa: E402
    device_label,
    list_connected_devices,
    resolve_serial,
    run_adb,
)

KEEP_PRIORITIES: list[tuple[str, int]] = [
    ("/DCIM/Camera/", 0),
    ("/DCIM/", 1),
    ("/Pictures/", 2),
    # Penalty tiers for paths we'd rather not keep
    ("/MigrationRescue/", 90),
    ("/storage-0/", 91),
    ("/storage-1/", 91),
    ("/Android/data/", 95),
    ("/Android/obb/", 95),
]
DEFAULT_TIER = 50


def keeper_priority(path: str) -> tuple[int, int, str]:
    """Lower tuple = preferred keeper."""
    tier = DEFAULT_TIER
    for pattern, prio in KEEP_PRIORITIES:
        if pattern in path:
            tier = prio
            break
    return (tier, path.count("/"), path)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True,
                        help="SQLite manifest from hash_device.py")
    parser.add_argument("--device",
                        help="ADB serial (required for --apply)")
    parser.add_argument("--out", type=Path,
                        default=Path("data/reports/duplicate_files.csv"),
                        help="Output CSV path")
    parser.add_argument("--apply", action="store_true",
                        help="Actually rm the non-keeper duplicates on device")
    parser.add_argument("--exclude-prefix", action="append", default=[],
                        help="Skip groups where ANY path starts with this prefix. "
                             "Repeatable.")
    parser.add_argument("--list-devices", action="store_true",
                        help="List connected devices and exit")
    args = parser.parse_args(argv)

    if args.list_devices:
        for s in list_connected_devices():
            print(f"{s:<20} {device_label(s)}")
        return 0

    if not args.db.is_file():
        sys.exit(f"error: manifest not found: {args.db}")

    conn = sqlite3.connect(args.db)
    rows = conn.execute("SELECT rel_path, sha256 FROM files").fetchall()
    conn.close()

    by_sha: dict[str, list[str]] = defaultdict(list)
    for path, sha in rows:
        by_sha[sha].append(path)

    dup_groups = {sha: ps for sha, ps in by_sha.items() if len(ps) >= 2}

    if args.exclude_prefix:
        before = len(dup_groups)
        dup_groups = {
            sha: ps for sha, ps in dup_groups.items()
            if not any(p.startswith(prefix)
                       for prefix in args.exclude_prefix
                       for p in ps)
        }
        print(f"Filtered out {before - len(dup_groups)} group(s) "
              f"matching --exclude-prefix.")

    if not dup_groups:
        print("No duplicate files found.")
        return 0

    total_files = sum(len(ps) for ps in dup_groups.values())
    removable = total_files - len(dup_groups)
    print(f"\nFound {len(dup_groups)} duplicate group(s), "
          f"{total_files} total files, {removable} removable copies.")

    csv_rows: list[dict] = []
    rm_paths: list[str] = []
    for sha, paths in dup_groups.items():
        sorted_paths = sorted(paths, key=keeper_priority)
        keep = sorted_paths[0]
        for p in sorted_paths:
            is_keep = (p == keep)
            csv_rows.append({
                "sha256": sha,
                "path": p,
                "is_keep": str(is_keep).lower(),
                "group_size": len(paths),
            })
            if not is_keep:
                rm_paths.append(p)

    args.out.parent.mkdir(parents=True, exist_ok=True)
    with open(args.out, "w", newline="") as f:
        writer = csv.DictWriter(
            f, fieldnames=["sha256", "path", "is_keep", "group_size"]
        )
        writer.writeheader()
        writer.writerows(csv_rows)
    print(f"Wrote: {args.out}")

    print("\nLargest duplicate groups:")
    sorted_groups = sorted(dup_groups.items(), key=lambda kv: -len(kv[1]))[:10]
    for sha, paths in sorted_groups:
        sorted_paths = sorted(paths, key=keeper_priority)
        keep = sorted_paths[0]
        print(f"\n  {sha[:12]}…  ({len(paths)} copies)")
        print(f"    KEEP {keep}")
        for p in sorted_paths[1:]:
            print(f"      rm {p}")

    if not args.apply:
        print(f"\n--apply not given. Would remove {len(rm_paths)} duplicate copies.")
        print("Re-run with --apply --device <serial> to commit.")
        return 0

    if not args.device:
        sys.exit("error: --apply requires --device <serial>")

    serial = resolve_serial(args.device)
    print(f"\nRemoving {len(rm_paths)} duplicate(s) on {serial} "
          f"({device_label(serial)})...")

    BATCH = 100
    errors: list[str] = []
    with tqdm(total=len(rm_paths), desc="rm", unit="file") as pbar:
        for i in range(0, len(rm_paths), BATCH):
            batch = rm_paths[i:i + BATCH]
            cmd = " ; ".join(f"rm {shlex.quote(p)}" for p in batch)
            result = run_adb(["shell", cmd], serial=serial, check=False)
            err = (result.stderr or "").strip()
            if err and len(errors) < 10:
                errors.append(err.splitlines()[0][:200])
            pbar.update(len(batch))

    print(f"\nDone. {len(rm_paths)} rm(s) attempted.")
    if errors:
        print("Sample errors:")
        for e in errors[:5]:
            print(f"  {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
