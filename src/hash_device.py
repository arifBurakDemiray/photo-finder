"""Compute SHA-256 of every image on a connected Android device — on the
device itself — and write the manifest to a local SQLite file.

No bulk file pull. Only path + hash crosses USB (~80 bytes per file).
Output schema matches inventory.py so parity.py works against either
manifest interchangeably.

Strategy:
  1. Reuse multi-root discovery from pull_device.py to enumerate paths.
  2. Verify the device's sha256sum works (single-arg probe).
  3. Probe batched mode by hashing one batch sequentially. If it returns
     0 results (some toybox builds don't accept multi-arg sha256sum),
     fall back to per-file mode (batch_size=1).
  4. Run remaining batches IN PARALLEL via a thread pool. Each parallel
     adb shell call spawns a separate sha256sum process on the device,
     using a separate CPU core. With --workers=4, expect ~4x speedup
     on multi-core phones.
  5. Stream results into SQLite from the main thread as worker futures
     complete (SQLite connections aren't thread-safe).

Usage:
    python src/hash_device.py --db data/manifests/target.sqlite --device <serial>
    python src/hash_device.py --db data/manifests/target.sqlite \\
                              --device <serial> --workers 8         # faster
    python src/hash_device.py --db data/manifests/target.sqlite \\
                              --device <serial> --skip-existing    # resume
"""
from __future__ import annotations

import argparse
import concurrent.futures
import shlex
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

from tqdm import tqdm

sys.path.insert(0, str(Path(__file__).parent))
from pull_device import (  # noqa: E402
    auto_discover_roots,
    canonicalize,
    device_label,
    discover,
    list_connected_devices,
    probe_device,
    resolve_serial,
    run_adb,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    rel_path                TEXT PRIMARY KEY,
    size                    INTEGER,
    sha256                  TEXT NOT NULL,
    mtime                   REAL,
    exif_datetime_original  TEXT,
    scanned_at              TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_files_sha256 ON files(sha256);
"""

DEFAULT_BATCH_SIZE = 200


def parse_sha256_lines(text: str) -> list[tuple[str, str]]:
    """Parse `<64-hex-hash>  <path>` lines from sha256sum output."""
    out = []
    for line in text.splitlines():
        line = line.rstrip("\r")
        if len(line) < 66:
            continue
        hash_str, sep, path = line.partition("  ")
        if not sep or len(hash_str) != 64:
            continue
        h = hash_str.lower()
        if any(c not in "0123456789abcdef" for c in h):
            continue
        out.append((path, h))
    return out


def hash_batch(serial: str, paths: list[str]
               ) -> tuple[list[tuple[str, str]], str]:
    """Run sha256sum on a batch of paths. Returns (results, stderr)."""
    quoted = " ".join(shlex.quote(p) for p in paths)
    result = run_adb(
        ["shell", f"sha256sum {quoted}"], serial=serial, check=False
    )
    return parse_sha256_lines(result.stdout), result.stderr


def verify_sha256sum(serial: str, sample_path: str) -> tuple[bool, str]:
    """Sanity-check that sha256sum runs on the device. Returns (ok, msg)."""
    result = run_adb(
        ["shell", f"sha256sum {shlex.quote(sample_path)}"],
        serial=serial, check=False,
    )
    parsed = parse_sha256_lines(result.stdout)
    if parsed:
        return True, ""
    msg = (result.stderr or result.stdout or "").strip()[:300]
    return False, msg


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True,
                        help="Output SQLite manifest path")
    parser.add_argument("--device", help="ADB serial (auto-detect if only one)")
    parser.add_argument("--remote-root", action="append", default=None,
                        help="Remote root to scan (repeatable; default: auto-discover)")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE,
                        help=f"Paths per sha256sum invocation (default {DEFAULT_BATCH_SIZE})")
    parser.add_argument("--paths-out", type=Path,
                        help="Optional: write the discovered remote paths here")
    parser.add_argument("--probe", action="store_true",
                        help="Print device storage diagnostics and exit")
    parser.add_argument("--list-devices", action="store_true",
                        help="List connected devices and exit")
    parser.add_argument("--skip-existing", action="store_true",
                        help="Skip files whose canonical path is already in --db. "
                             "Useful for adding videos to an image-only manifest "
                             "without re-hashing the images.")
    parser.add_argument("--workers", type=int, default=4,
                        help="Parallel sha256sum workers (default 4). Each "
                             "worker holds an adb shell call open in parallel; "
                             "scales linearly with device CPU cores.")
    args = parser.parse_args(argv)

    if args.list_devices:
        devices = list_connected_devices()
        if not devices:
            print("No devices connected.")
            return 1
        print(f"{'Serial':<20} Model")
        print(f"{'-' * 20} {'-' * 40}")
        for s in devices:
            print(f"{s:<20} {device_label(s)}")
        return 0

    serial = resolve_serial(args.device)
    print(f"Using device: {serial} ({device_label(serial)})")

    if args.probe:
        probe_device(serial)
        return 0

    roots = args.remote_root if args.remote_root else auto_discover_roots(serial)
    paths = discover(serial, roots)
    if not paths:
        print("\nNo images found.")
        probe_device(serial)
        return 1

    # --skip-existing: drop paths whose canonical form is already hashed.
    if args.skip_existing and args.db.is_file():
        conn = sqlite3.connect(args.db)
        existing = {
            row[0] for row in conn.execute("SELECT rel_path FROM files")
        }
        conn.close()
        before = len(paths)
        paths = [p for p in paths if canonicalize(p) not in existing]
        print(f"\nSkipping {before - len(paths)} files already in manifest "
              f"(--skip-existing).")

    print(f"\nTotal: {len(paths)} files to hash.")
    if not paths:
        print("Nothing new to hash.")
        return 0

    # Verify sha256sum is available before committing to a long run.
    print("Verifying sha256sum on device...")
    ok, msg = verify_sha256sum(serial, paths[0])
    if not ok:
        sys.exit(
            "error: sha256sum did not produce a parseable hash on device.\n"
            f"  probe path: {paths[0]}\n"
            f"  device output: {msg}\n"
            "Your device may use a non-standard hash tool. Try running\n"
            f"  adb -s {serial} shell sha256sum {shlex.quote(paths[0])}\n"
            "to see the raw output."
        )

    if args.paths_out:
        args.paths_out.parent.mkdir(parents=True, exist_ok=True)
        args.paths_out.write_text("\n".join(paths) + "\n")
        print(f"Wrote paths manifest: {args.paths_out}")

    args.db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(args.db)
    conn.executescript(SCHEMA)
    scanned_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    print(f"Hashing on device (batch size {args.batch_size}, "
          f"workers {args.workers})...")

    written = 0
    missing = 0
    stderr_examples: list[str] = []
    batch_size = args.batch_size

    def commit_batch_results(
        batch: list[str],
        results: list[tuple[str, str]],
        stderr: str,
    ) -> None:
        """Apply one batch's results: upsert into DB, count missing, sample stderr."""
        nonlocal written, missing, stderr_examples
        got = {p for p, _ in results}
        for p in batch:
            if p not in got:
                missing += 1
        if stderr.strip() and len(stderr_examples) < 5:
            non_perm = [
                line for line in stderr.splitlines()
                if "Permission denied" not in line and line.strip()
            ]
            if non_perm:
                stderr_examples.append(non_perm[0].strip()[:200])
        for path, sha in results:
            conn.execute(
                "INSERT OR REPLACE INTO files "
                "(rel_path, size, sha256, mtime, exif_datetime_original, scanned_at) "
                "VALUES (?, NULL, ?, NULL, NULL, ?)",
                (canonicalize(path), sha, scanned_at),
            )
            written += 1
        conn.commit()

    # Probe batched mode with the first batch. If it works, the rest run
    # in parallel. If it returns 0 results, fall back to per-file mode.
    pbar = tqdm(total=len(paths), desc="Hashing", unit="file")
    try:
        first_batch = paths[:batch_size]
        first_results, first_stderr = hash_batch(serial, first_batch)
        if batch_size > 1 and len(first_results) == 0:
            pbar.write(
                "warning: batched sha256sum returned 0 results on probe."
            )
            if first_stderr.strip():
                pbar.write(f"  stderr: {first_stderr.strip()[:200]}")
            pbar.write("  Falling back to per-file mode...")
            batch_size = 1
            # Re-hash the first file under the new mode.
            first_results, first_stderr = hash_batch(serial, paths[:1])
            commit_batch_results(paths[:1], first_results, first_stderr)
            pbar.update(1)
            remaining_start = 1
        else:
            commit_batch_results(first_batch, first_results, first_stderr)
            pbar.update(len(first_batch))
            remaining_start = len(first_batch)

        # Build remaining batches
        remaining = paths[remaining_start:]
        batches = [
            remaining[i:i + batch_size]
            for i in range(0, len(remaining), batch_size)
        ]

        # Parallel execution: workers run hash_batch concurrently;
        # results are committed sequentially on the main thread.
        if batches:
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=args.workers
            ) as ex:
                future_to_batch = {
                    ex.submit(hash_batch, serial, b): b for b in batches
                }
                for fut in concurrent.futures.as_completed(future_to_batch):
                    batch = future_to_batch[fut]
                    results, stderr = fut.result()
                    commit_batch_results(batch, results, stderr)
                    pbar.update(len(batch))
    finally:
        pbar.close()
        conn.close()

    print(f"\nDone. Wrote {written} hashes to {args.db}.")
    if missing:
        print(f"  {missing} files produced no hash (likely permission/access errors).")
    if stderr_examples:
        print("  Sample stderr from device:")
        for e in stderr_examples[:3]:
            print(f"    {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
