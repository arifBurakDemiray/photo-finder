"""Compare two manifests (old vs new device) and emit parity reports.

Outputs three CSVs in --out:
  missing_on_new.csv     files on old whose SHA-256 is absent on new
  extra_on_new.csv       files on new whose SHA-256 is absent on old
  moved_or_renamed.csv   same SHA-256, different rel_path (informational)

Byte-for-byte equality (SHA-256) is the source of truth.

Usage:
    python src/parity.py --old data/manifests/old.sqlite \\
                         --new data/manifests/new.sqlite \\
                         --out data/reports/
"""
from __future__ import annotations

import argparse
import csv
import sqlite3
import sys
from pathlib import Path

QUERIES = {
    "missing_on_new.csv": """
        SELECT o.rel_path, o.sha256, o.size, o.exif_datetime_original
        FROM old.files o
        WHERE NOT EXISTS (SELECT 1 FROM new.files n WHERE n.sha256 = o.sha256)
        ORDER BY o.rel_path
    """,
    "extra_on_new.csv": """
        SELECT n.rel_path, n.sha256, n.size, n.exif_datetime_original
        FROM new.files n
        WHERE NOT EXISTS (SELECT 1 FROM old.files o WHERE o.sha256 = n.sha256)
        ORDER BY n.rel_path
    """,
    "moved_or_renamed.csv": """
        SELECT o.rel_path AS old_path, n.rel_path AS new_path,
               o.sha256, o.size
        FROM old.files o
        JOIN new.files n ON n.sha256 = o.sha256
        WHERE o.rel_path != n.rel_path
        ORDER BY o.rel_path
    """,
}


def run_parity(old_db: Path, new_db: Path, out_dir: Path) -> dict[str, int]:
    out_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(":memory:")
    conn.execute("ATTACH DATABASE ? AS old", (str(old_db),))
    conn.execute("ATTACH DATABASE ? AS new", (str(new_db),))

    summary: dict[str, int] = {}
    for filename, sql in QUERIES.items():
        cur = conn.execute(sql)
        cols = [d[0] for d in cur.description]
        rows = cur.fetchall()
        out_path = out_dir / filename
        with open(out_path, "w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(cols)
            writer.writerows(rows)
        summary[filename] = len(rows)

    summary["_old_total"] = conn.execute("SELECT COUNT(*) FROM old.files").fetchone()[0]
    summary["_new_total"] = conn.execute("SELECT COUNT(*) FROM new.files").fetchone()[0]
    return summary


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--old", type=Path, required=True, help="Old phone manifest .sqlite")
    parser.add_argument("--new", type=Path, required=True, help="New phone manifest .sqlite")
    parser.add_argument("--out", type=Path, required=True, help="Output directory for CSVs")
    args = parser.parse_args(argv)

    for db in (args.old, args.new):
        if not db.is_file():
            print(f"error: manifest not found: {db}", file=sys.stderr)
            return 2

    s = run_parity(args.old, args.new, args.out)

    print(f"\nManifests: old={s['_old_total']} files, new={s['_new_total']} files")
    print(f"  missing_on_new.csv:    {s['missing_on_new.csv']}")
    print(f"  extra_on_new.csv:      {s['extra_on_new.csv']}")
    print(f"  moved_or_renamed.csv:  {s['moved_or_renamed.csv']}")
    if s["missing_on_new.csv"] == 0:
        print("\nParity OK: every old-phone image exists byte-identical on new phone.")
    else:
        print(
            f"\n{s['missing_on_new.csv']} file(s) from old phone NOT on new phone — "
            "see missing_on_new.csv."
        )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
