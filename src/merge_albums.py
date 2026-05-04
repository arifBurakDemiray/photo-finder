"""Merge duplicate album folders by moving non-canonical content into the
canonical folder and removing redundant copies.

Reads:
  --db:     SQLite manifest from hash_device.py (for SHA-256 of every file)
  --report: duplicate_albums.csv from find_duplicate_albums.py

For each group in the report:
  canonical = the row with is_canonical=true
  For each source (non-canonical) folder, for each file:
    if file's SHA already in canonical:        action = 'rm'
    elif filename collides with different SHA: action = 'mv' with .dupN suffix
    else:                                       action = 'mv' (preserve name)
  After processing source's files, attempt rmdir on the source folder.
  After all groups, recursively try rmdir on any newly-empty parents
  (stopping at protected roots like /sdcard).

Default skips groups whose folder paths contain known-cache patterns
(.thumbnails, /Honor/CloudDrive/.fileContent/, /Honor/Themes/.cache/,
/Android/data/.../cache/) — pass --include-noise to override.

Default mode is dry-run. Pass --apply to mutate.

Usage:
    python src/merge_albums.py --db data/manifests/target.sqlite \\
                               --report data/reports/duplicate_albums.csv \\
                               --device AKSC025905002381
    # then, after reviewing the plan:
    python src/merge_albums.py --db data/manifests/target.sqlite \\
                               --report data/reports/duplicate_albums.csv \\
                               --device AKSC025905002381 --apply
"""
from __future__ import annotations

import argparse
import csv
import re
import shlex
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path
from typing import NamedTuple

from tqdm import tqdm

sys.path.insert(0, str(Path(__file__).parent))
from pull_device import (  # noqa: E402
    device_label,
    list_connected_devices,
    resolve_serial,
    run_adb,
)


SKIP_PATTERNS = [
    re.compile(r"/\.thumbnails(?:/|$)"),
    re.compile(r"/Honor/CloudDrive/\.fileContent/"),
    re.compile(r"/Honor/Themes/\.cache/"),
    re.compile(r"/Android/data/.*/cache/"),
    re.compile(r"/\.cache(?:/|$)"),
]

# Never recursively rmdir into these — they're storage roots.
PROTECTED_PATHS = {
    "/", "/sdcard", "/storage", "/storage/emulated",
    "/storage/emulated/0", "/storage/emulated/1",
    "/storage/self", "/storage/self/primary",
}


def is_skip_path(path: str) -> bool:
    return any(p.search(path) for p in SKIP_PATTERNS)


class Action(NamedTuple):
    op: str            # 'rm' | 'mv' | 'rmdir'
    src: str
    dst: str | None


def split_filename(name: str) -> tuple[str, str]:
    if "." not in name:
        return (name, "")
    stem, ext = name.rsplit(".", 1)
    return (stem, "." + ext)


def plan_group(
    canonical: str,
    sources: list[str],
    files_by_folder: dict[str, list[tuple[str, str]]],
) -> list[Action]:
    actions: list[Action] = []
    canonical_files = files_by_folder.get(canonical, [])
    canonical_shas = {sha for _, sha in canonical_files}
    canonical_filenames = {name for name, _ in canonical_files}

    for source in sources:
        for fname, sha in files_by_folder.get(source, []):
            source_path = f"{source}/{fname}"
            if sha in canonical_shas:
                actions.append(Action("rm", source_path, None))
                continue
            target_name = fname
            if target_name in canonical_filenames:
                stem, ext = split_filename(fname)
                n = 1
                while f"{stem}.dup{n}{ext}" in canonical_filenames:
                    n += 1
                target_name = f"{stem}.dup{n}{ext}"
            target_path = f"{canonical}/{target_name}"
            actions.append(Action("mv", source_path, target_path))
            canonical_filenames.add(target_name)
            canonical_shas.add(sha)
        actions.append(Action("rmdir", source, None))

    return actions


def execute_actions(serial: str, actions: list[Action],
                    batch_size: int = 50) -> tuple[int, list[str]]:
    """Execute actions in batches via adb shell. Returns (count, error samples)."""
    errors: list[str] = []
    pbar = tqdm(total=len(actions), desc="Applying", unit="op")
    try:
        for i in range(0, len(actions), batch_size):
            batch = actions[i:i + batch_size]
            parts: list[str] = []
            for a in batch:
                if a.op == "rm":
                    parts.append(f"rm {shlex.quote(a.src)}")
                elif a.op == "mv":
                    assert a.dst is not None
                    parent = a.dst.rsplit("/", 1)[0]
                    parts.append(f"mkdir -p {shlex.quote(parent)}")
                    parts.append(f"mv {shlex.quote(a.src)} {shlex.quote(a.dst)}")
                elif a.op == "rmdir":
                    # Tolerate non-empty / non-existent — informational only.
                    parts.append(
                        f"rmdir {shlex.quote(a.src)} 2>/dev/null || true"
                    )
            cmd = " ; ".join(parts)
            result = run_adb(["shell", cmd], serial=serial, check=False)
            err = (result.stderr or "").strip()
            if err and len(errors) < 10:
                errors.append(err.splitlines()[0][:200])
            pbar.update(len(batch))
    finally:
        pbar.close()
    return len(actions), errors


def cleanup_empty_parents(serial: str, source_paths: list[str]) -> None:
    """Try to rmdir each ancestor of source_paths, deepest first."""
    parents: set[str] = set()
    for p in source_paths:
        parts = p.split("/")
        for i in range(len(parts) - 1, 1, -1):
            parent = "/".join(parts[:i])
            if parent in PROTECTED_PATHS or not parent:
                continue
            parents.add(parent)
    if not parents:
        return
    sorted_parents = sorted(parents, key=lambda p: -p.count("/"))
    print(f"\nAttempting cleanup of {len(sorted_parents)} potentially-empty "
          "parent directories...")
    BATCH = 100
    for i in range(0, len(sorted_parents), BATCH):
        batch = sorted_parents[i:i + BATCH]
        cmd = " ; ".join(
            f"rmdir {shlex.quote(p)} 2>/dev/null || true" for p in batch
        )
        run_adb(["shell", cmd], serial=serial, check=False)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True,
                        help="SQLite manifest from hash_device.py")
    parser.add_argument("--report", type=Path, required=True,
                        help="duplicate_albums.csv from find_duplicate_albums.py")
    parser.add_argument("--device", help="ADB serial (auto-detect if only one)")
    parser.add_argument("--basename", action="append", default=None,
                        help="Limit to these basename(s). Repeatable.")
    parser.add_argument("--exclude", action="append", default=[],
                        help="Skip these basename(s). Repeatable.")
    parser.add_argument("--include-noise", action="store_true",
                        help="Don't auto-skip cache/theme/thumbnail patterns")
    parser.add_argument("--apply", action="store_true",
                        help="Actually run mv/rm/rmdir on device")
    parser.add_argument("--out", type=Path,
                        help="Write per-action plan to this CSV")
    parser.add_argument("--list-devices", action="store_true",
                        help="List connected devices and exit")
    args = parser.parse_args(argv)

    if args.list_devices:
        for s in list_connected_devices():
            print(f"{s:<20} {device_label(s)}")
        return 0

    serial = resolve_serial(args.device)
    print(f"Using device: {serial} ({device_label(serial)})")

    if not args.db.is_file():
        sys.exit(f"error: manifest not found: {args.db}")
    if not args.report.is_file():
        sys.exit(f"error: report not found: {args.report}")

    conn = sqlite3.connect(args.db)
    rows = conn.execute("SELECT rel_path, sha256 FROM files").fetchall()
    conn.close()

    files_by_folder: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for rel_path, sha in rows:
        if "/" not in rel_path:
            continue
        parent, name = rel_path.rsplit("/", 1)
        files_by_folder[parent].append((name, sha))

    groups: dict[str, list[dict[str, str]]] = defaultdict(list)
    with open(args.report, newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            groups[row["basename"]].append(row)

    if not groups:
        print("No groups in report.")
        return 0

    target_basenames = (
        set(args.basename) if args.basename else set(groups.keys())
    )
    target_basenames -= set(args.exclude)

    selected: list[str] = []
    skipped_noise: list[str] = []
    for b, gs in groups.items():
        if b not in target_basenames:
            continue
        if not args.include_noise and any(is_skip_path(r["folder"]) for r in gs):
            skipped_noise.append(b)
            continue
        selected.append(b)

    if skipped_noise:
        print(f"\nAuto-skipped (cache/theme/thumbnail): "
              f"{', '.join(sorted(skipped_noise))}")

    if not selected:
        print("\nNothing selected to merge.")
        return 0

    all_actions: list[tuple[str, list[Action]]] = []
    all_sources: list[str] = []
    for b in selected:
        rows_g = groups[b]
        canonical_row = next(
            (r for r in rows_g if r["is_canonical"].lower() == "true"), None
        )
        if canonical_row is None:
            print(f"warning: no canonical row for '{b}', skipping")
            continue
        canonical = canonical_row["folder"]
        sources = [r["folder"] for r in rows_g if r["folder"] != canonical]
        actions = plan_group(canonical, sources, files_by_folder)
        all_actions.append((b, actions))
        all_sources.extend(sources)

    total_rm = sum(1 for _, acts in all_actions for a in acts if a.op == "rm")
    total_mv = sum(1 for _, acts in all_actions for a in acts if a.op == "mv")
    total_rmdir = sum(1 for _, acts in all_actions for a in acts if a.op == "rmdir")

    print(f"\nPlan across {len(all_actions)} group(s): "
          f"{total_rm} rm, {total_mv} mv, {total_rmdir} rmdir")
    for b, acts in all_actions:
        rm = sum(1 for a in acts if a.op == "rm")
        mv = sum(1 for a in acts if a.op == "mv")
        print(f"  {b:35} rm={rm:>5}  mv={mv:>5}")

    flat = [a for _, acts in all_actions for a in acts]
    print("\nSample (first 10 actions):")
    for a in flat[:10]:
        if a.op == "mv":
            print(f"  mv  {a.src}")
            print(f"   -> {a.dst}")
        elif a.op == "rm":
            print(f"  rm  {a.src}")
        elif a.op == "rmdir":
            print(f"  rmdir {a.src}")

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with open(args.out, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["basename", "op", "src", "dst"])
            for b, acts in all_actions:
                for a in acts:
                    w.writerow([b, a.op, a.src, a.dst or ""])
        print(f"\nWrote plan: {args.out}")

    if not args.apply:
        print("\n--apply not given — dry run, no changes made.")
        print("Re-run with --apply to commit.")
        return 0

    print("\nApplying...")
    n, errs = execute_actions(serial, flat)
    print(f"Done. {n} ops attempted.")
    if errs:
        print("Sample errors (some are expected — e.g. rmdir on non-empty):")
        for e in errs[:5]:
            print(f"  {e}")

    cleanup_empty_parents(serial, all_sources)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
