"""Find folders on a device that share a basename across different parent
paths — candidates for merging into one canonical location.

Reads a SQLite manifest from hash_device.py. Groups folders by basename
(last path component). Within each group with 2+ folders, computes
SHA-256 overlap so you can see how much content is truly duplicated.

For each group, picks a 'canonical' target by these rules:
  1. Folder with the largest count of files-unique-to-it (preserves
     content that doesn't exist elsewhere).
  2. Tiebreak: shallowest path (fewer slashes = more canonical).

Output: a human-readable summary + a CSV with one row per (group,
folder) pair so you can hand-edit which to merge.

Usage:
    python src/find_duplicate_albums.py --db data/manifests/target.sqlite
    python src/find_duplicate_albums.py --db data/manifests/target.sqlite --min-size 10
"""
from __future__ import annotations

import argparse
import csv
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True,
                        help="SQLite manifest from hash_device.py")
    parser.add_argument("--min-size", type=int, default=3,
                        help="Skip folders with fewer than N files (default 3)")
    parser.add_argument("--out", type=Path,
                        default=Path("data/reports/duplicate_albums.csv"),
                        help="Output CSV path")
    args = parser.parse_args(argv)

    if not args.db.is_file():
        sys.exit(f"error: manifest not found: {args.db}")

    conn = sqlite3.connect(args.db)
    rows = conn.execute("SELECT rel_path, sha256 FROM files").fetchall()
    conn.close()

    # parent_dir -> list of (filename, sha256)
    folders: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for rel_path, sha in rows:
        if "/" not in rel_path:
            continue
        parent, name = rel_path.rsplit("/", 1)
        folders[parent].append((name, sha))

    # Drop tiny folders — system caches, single-file leftovers
    folders = {p: f for p, f in folders.items() if len(f) >= args.min_size}

    # Group by basename
    by_basename: dict[str, list[str]] = defaultdict(list)
    for parent in folders:
        basename = parent.rsplit("/", 1)[-1] or parent
        by_basename[basename].append(parent)

    duplicate_groups = {b: ps for b, ps in by_basename.items() if len(ps) >= 2}
    if not duplicate_groups:
        print("No duplicate album candidates found.")
        return 0

    # Pre-compute SHA sets
    sha_sets: dict[str, set[str]] = {
        p: {sha for _, sha in folders[p]} for p in folders
    }

    # Sort groups by total file count
    def group_size(b: str) -> int:
        return sum(len(folders[p]) for p in duplicate_groups[b])

    sorted_groups = sorted(duplicate_groups.keys(), key=group_size, reverse=True)

    csv_rows = []
    print(f"Found {len(duplicate_groups)} basename(s) with multiple folder "
          f"instances.\n")

    for basename in sorted_groups:
        paths = duplicate_groups[basename]
        total_files = sum(len(folders[p]) for p in paths)

        # Canonical: most files unique to it (would lose most data if removed)
        def canonical_score(p: str) -> tuple[int, int]:
            others: set[str] = set()
            for q in paths:
                if q != p:
                    others |= sha_sets[q]
            unique = sha_sets[p] - others
            return (len(unique), -p.count("/"))

        canonical = max(paths, key=canonical_score)

        # Total unique SHAs across the group (the "real" album size after merge)
        all_shas: set[str] = set()
        for p in paths:
            all_shas |= sha_sets[p]

        print(f"=== {basename}  "
              f"({len(paths)} folders, {total_files} files, "
              f"{len(all_shas)} distinct after dedup) ===")
        for p in paths:
            files_in_p = len(folders[p])
            sha_in_p = len(sha_sets[p])
            others_union: set[str] = set()
            for q in paths:
                if q != p:
                    others_union |= sha_sets[q]
            unique_here = sha_sets[p] - others_union
            shared_with_canonical = (
                sha_sets[p] & sha_sets[canonical] if p != canonical else sha_sets[p]
            )
            mark = "  ← canonical" if p == canonical else ""
            print(f"  {p}{mark}")
            print(f"     files={files_in_p}  unique_sha={sha_in_p}  "
                  f"only_here={len(unique_here)}  "
                  f"overlap_w_canonical={len(shared_with_canonical)}")
            csv_rows.append({
                "basename": basename,
                "folder": p,
                "file_count": files_in_p,
                "unique_sha": sha_in_p,
                "only_here": len(unique_here),
                "overlap_w_canonical": len(shared_with_canonical),
                "is_canonical": p == canonical,
            })
        print()

    args.out.parent.mkdir(parents=True, exist_ok=True)
    with open(args.out, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=[
            "basename", "folder", "file_count", "unique_sha",
            "only_here", "overlap_w_canonical", "is_canonical",
        ])
        writer.writeheader()
        writer.writerows(csv_rows)

    print(f"Wrote: {args.out}")
    print("\nNext step: review this list, then we'll write a merge script "
          "that consolidates each group into its canonical folder.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
