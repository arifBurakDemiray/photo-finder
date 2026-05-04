"""Discover image files on a connected Android device and pull them to a
local mirror.

Discovery searches multiple storage roots:
  - /sdcard, /storage/emulated/0, /storage/self/primary  (primary user
    storage; deduped via canonicalization)
  - /storage/<external-mount>/  (SD cards, OTG drives — discovered
    dynamically by listing /storage)
  - any path passed via --remote-root (overrides auto-discovery)

A per-root `find ... -print0` produces the path list. Sizes are not
fetched on-device (toybox stat behavior varies across builds); we rely
on a local checkpoint file for resumability instead.

Local layout: each remote path is mirrored at
    <local-root>/<remote-path-without-leading-slash>
so e.g. /sdcard/DCIM/IMG.jpg lands at <local-root>/sdcard/DCIM/IMG.jpg.

Usage:
    python src/pull_device.py --local-root data/old
    python src/pull_device.py --local-root data/old --probe        # diagnose only
    python src/pull_device.py --local-root data/old --remote-root /storage/1A2B-3C4D
"""
from __future__ import annotations

import argparse
import concurrent.futures
import csv
import shlex
import subprocess
import sys
from pathlib import Path

from tqdm import tqdm


def load_paths_from_file(path: Path) -> list[str]:
    """Load remote paths from a CSV (first column) or plain text (one per line)."""
    paths: list[str] = []
    if path.suffix.lower() == ".csv":
        with open(path, newline="") as f:
            reader = csv.reader(f)
            next(reader, None)  # skip header
            for row in reader:
                if row and row[0].startswith("/"):
                    paths.append(row[0])
    else:
        for line in path.read_text().splitlines():
            line = line.strip()
            if line.startswith("/"):
                paths.append(line)
    return paths

MEDIA_EXTS = (
    # Images
    "jpg", "jpeg", "png", "gif", "webp", "bmp",
    "heic", "heif", "dng", "tif", "tiff",
    # Videos
    "mp4", "mov", "3gp", "mkv", "avi", "webm", "m4v",
)

# /sdcard and /storage/self/primary are symlink chains that ultimately
# resolve to /storage/emulated/0. We canonicalize to dedupe results from
# these aliases — but treat /storage/<ext-mount>/ as a separate namespace.
PRIMARY_ALIAS_PREFIXES = (
    "/sdcard/",
    "/storage/self/primary/",
)
PRIMARY_CANONICAL = "/storage/emulated/0/"

# Subtrees that are technically "image files" but never user photos:
#   /Android/data/  scoped app private storage (caches, tile maps, etc.)
#   /Android/obb/   game expansion files
# /Android/media/ is intentionally NOT excluded — it's where modern apps
# (WhatsApp, Telegram) store user-visible received media.
EXCLUDE_PATH_FRAGMENTS = (
    "/Android/data/",
    "/Android/obb/",
)


def is_excluded(path: str) -> bool:
    return any(frag in path for frag in EXCLUDE_PATH_FRAGMENTS)


def run_adb(args: list[str], serial: str | None = None,
            check: bool = True) -> subprocess.CompletedProcess:
    cmd = ["adb"]
    if serial:
        cmd += ["-s", serial]
    cmd += args
    return subprocess.run(cmd, text=True, capture_output=True, check=check)


def list_connected_devices() -> list[str]:
    """Return serials of devices currently in 'device' state."""
    out = run_adb(["devices"]).stdout
    devices = []
    for line in out.splitlines()[1:]:
        line = line.strip()
        if "\t" in line:
            serial, state = line.split("\t", 1)
            if state == "device":
                devices.append(serial)
    return devices


def device_label(serial: str) -> str:
    """Return a 'Manufacturer Model' string for a device, or '?' on failure."""
    try:
        manufacturer = run_adb(
            ["shell", "getprop ro.product.manufacturer"], serial=serial, check=False
        ).stdout.strip()
        model = run_adb(
            ["shell", "getprop ro.product.model"], serial=serial, check=False
        ).stdout.strip()
        parts = [p for p in (manufacturer, model) if p]
        return " ".join(parts) if parts else "?"
    except Exception:
        return "?"


def resolve_serial(requested: str | None) -> str:
    devices = list_connected_devices()
    if requested:
        if requested not in devices:
            sys.exit(f"error: device '{requested}' not connected (have: {devices})")
        return requested
    if len(devices) == 1:
        return devices[0]
    if not devices:
        sys.exit("error: no Android devices connected. Run: adb devices")
    labelled = [f"{s} ({device_label(s)})" for s in devices]
    sys.exit(
        "error: multiple devices connected — choose one with --device <serial>:\n  "
        + "\n  ".join(labelled)
    )


def auto_discover_roots(serial: str) -> list[str]:
    """Return the candidate storage roots to scan on the device."""
    roots: list[str] = ["/sdcard"]

    # Enumerate /storage/* — yields "self", "emulated", and any external
    # mounts (SD cards, OTG drives like "1A2B-3C4D").
    result = run_adb(["shell", "ls /storage 2>/dev/null"], serial=serial, check=False)
    for entry in (line.strip() for line in result.stdout.splitlines()):
        if not entry:
            continue
        if entry == "self":
            # Symlink chain into /storage/emulated/<current-user>; covered below.
            continue
        if entry == "emulated":
            # Multi-user storage — enumerate each user (0 = primary, 1+ =
            # secondary users / work profile / Honor PrivateSpace).
            sub = run_adb(
                ["shell", "ls /storage/emulated 2>/dev/null"],
                serial=serial, check=False,
            )
            for user in (line.strip() for line in sub.stdout.splitlines()):
                if user:
                    roots.append(f"/storage/emulated/{user}")
            continue
        roots.append(f"/storage/{entry}")

    # Ensure /storage/emulated/0 is always tried even if the listing failed
    # (it's always accessible to the shell user on every Android build).
    if "/storage/emulated/0" not in roots:
        roots.append("/storage/emulated/0")

    return roots


def canonicalize(path: str) -> str:
    """Normalize primary-storage aliases so duplicates can be detected."""
    for alias in PRIMARY_ALIAS_PREFIXES:
        if path.startswith(alias):
            return PRIMARY_CANONICAL + path[len(alias):]
    return path


def discover_in_root(serial: str, root: str
                     ) -> tuple[list[str], subprocess.CompletedProcess]:
    # Flat OR chain: -type f -iname '*.jpg' -o -type f -iname '*.jpeg' ...
    # No \(...\) grouping (some toybox builds reject it) and no -print0
    # (likewise). Default-print + newline parsing works everywhere; the
    # only edge case it loses is filenames containing newlines, which
    # camera apps never produce.
    chain = " -o ".join(f"-type f -iname '*.{ext}'" for ext in MEDIA_EXTS)
    cmd = f"find {shlex.quote(root)} {chain} 2>/dev/null"
    result = run_adb(["shell", cmd], serial=serial, check=False)
    paths = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    return paths, result


def discover(serial: str, roots: list[str]) -> list[str]:
    """Search every root, dedupe via canonicalize, return combined path list."""
    print(f"Searching {len(roots)} root(s):")
    for r in roots:
        print(f"  - {r}")
    print()

    seen_canonical: set[str] = set()
    all_paths: list[str] = []
    excluded_total = 0

    for root in roots:
        paths, result = discover_in_root(serial, root)
        if not paths and result.returncode != 0:
            err = (result.stderr or "").strip()
            note = f" (err: {err[:80]})" if err else ""
            print(f"  {root:<40} 0 found{note}")
            continue
        new = 0
        excluded = 0
        for p in paths:
            if is_excluded(p):
                excluded += 1
                continue
            key = canonicalize(p)
            if key not in seen_canonical:
                seen_canonical.add(key)
                all_paths.append(p)
                new += 1
        dup = len(paths) - new - excluded
        excluded_total += excluded
        bits = []
        if dup:
            bits.append(f"{dup} dup")
        if excluded:
            bits.append(f"{excluded} excluded")
        suffix = f" ({', '.join(bits)})" if bits else ""
        print(f"  {root:<40} {len(paths):>6} found, {new:>6} new{suffix}")
    if excluded_total:
        print(f"\n  excluded {excluded_total} file(s) under /Android/data or /Android/obb "
              "(app sandboxes, not user photos)")
    return all_paths


def probe_device(serial: str) -> None:
    """Print diagnostics about device storage layout."""
    print("\n=== Device storage probe ===")
    probes = [
        ("/storage children", "ls /storage 2>&1"),
        ("/sdcard top-level", "ls /sdcard 2>&1 | head -30"),
        ("/storage/emulated/0 top-level", "ls /storage/emulated/0 2>&1 | head -30"),
        ("DCIM/Camera (if exists)", "ls /sdcard/DCIM/Camera 2>&1 | head -10"),
        ("Mounts (storage/fuse)",
         "cat /proc/mounts 2>/dev/null | grep -iE 'sdcard|storage|fuse|emulated' | head -15"),
    ]
    for label, cmd in probes:
        result = run_adb(["shell", cmd], serial=serial, check=False)
        out = (result.stdout or "").strip()
        print(f"\n[{label}]")
        if out:
            for line in out.splitlines()[:30]:
                print(f"  {line}")
        else:
            print("  (no output)")


def pull_one(serial: str, remote_path: str, local_root: Path) -> str:
    local_path = local_root / remote_path.lstrip("/")
    local_path.parent.mkdir(parents=True, exist_ok=True)
    result = run_adb(
        ["pull", "-a", remote_path, str(local_path)],
        serial=serial, check=False,
    )
    if result.returncode != 0:
        return f"error: {remote_path}: {result.stderr.strip()}"
    return "ok"


def print_breakdown(paths: list[str]) -> None:
    """Group by the first 4 path components for a meaningful breakdown."""
    by_dir: dict[str, int] = {}
    for p in paths:
        parts = p.split("/")
        # /storage/emulated/0/DCIM/Camera/foo.jpg → /storage/emulated/0/DCIM
        # /sdcard/Pictures/Screenshots/foo.png → /sdcard/Pictures
        depth = 5 if p.startswith("/storage/emulated/0/") else 3
        key = "/".join(parts[:depth]) if len(parts) > depth else "/".join(parts[:-1])
        by_dir[key] = by_dir.get(key, 0) + 1
    print("\nBreakdown by directory:")
    for d, n in sorted(by_dir.items(), key=lambda kv: -kv[1])[:20]:
        print(f"  {n:>6}  {d}")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local-root", type=Path, required=True,
                        help="Local destination root (e.g. data/old)")
    parser.add_argument("--remote-root", action="append", default=None,
                        help="Remote root to scan. Repeatable. "
                             "Default: auto-discover /sdcard, /storage/emulated/0, "
                             "and /storage/<external-mounts>")
    parser.add_argument("--device", help="ADB serial (auto-detect if only one)")
    parser.add_argument("--workers", type=int, default=4,
                        help="Parallel pull workers")
    parser.add_argument("--paths-out", type=Path,
                        help="Optional: write the discovered remote paths here (one per line)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Discover and report only — do not pull")
    parser.add_argument("--probe", action="store_true",
                        help="Print device storage diagnostics and exit")
    parser.add_argument("--list-devices", action="store_true",
                        help="List connected devices with model info and exit")
    parser.add_argument("--paths-from", type=Path,
                        help="Skip discovery; read remote paths from this CSV "
                             "(first column) or plain text file (one path per line)")
    args = parser.parse_args(argv)

    if args.list_devices:
        devices = list_connected_devices()
        if not devices:
            print("No devices connected. Run: adb devices")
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

    if args.paths_from:
        if not args.paths_from.is_file():
            sys.exit(f"error: --paths-from file not found: {args.paths_from}")
        paths = load_paths_from_file(args.paths_from)
        print(f"Loaded {len(paths)} paths from {args.paths_from}")
    else:
        if args.remote_root:
            roots = args.remote_root
        else:
            roots = auto_discover_roots(serial)
        paths = discover(serial, roots)

    if not paths:
        print("\nNo images found in any searched root.")
        probe_device(serial)
        print(
            "\nNext steps:\n"
            "  - If /storage shows an external mount (e.g. 1A2B-3C4D), re-run with:\n"
            "      python src/pull_device.py --local-root data/old "
            "--remote-root /storage/1A2B-3C4D\n"
            "  - If /sdcard listing is empty: phone may be locked. Unlock and retry.\n"
            "  - If photos are in a non-standard location: pass it explicitly with "
            "--remote-root /path/to/dir"
        )
        return 1

    print(f"\nTotal: {len(paths)} unique image files.")
    print_breakdown(paths)

    if args.paths_out:
        args.paths_out.parent.mkdir(parents=True, exist_ok=True)
        args.paths_out.write_text("\n".join(paths) + "\n")
        print(f"\nWrote paths manifest: {args.paths_out}")

    if args.dry_run:
        print("\n--dry-run: not pulling.")
        return 0

    args.local_root.mkdir(parents=True, exist_ok=True)

    # Resumability via append-only checkpoint of successful pulls.
    checkpoint = args.local_root / ".pulled.txt"
    pulled: set[str] = set()
    if checkpoint.exists():
        pulled = {
            line.strip()
            for line in checkpoint.read_text().splitlines()
            if line.strip()
        }
    to_pull = [p for p in paths if p not in pulled]
    if pulled:
        print(f"\nCheckpoint: {len(pulled)} already pulled, {len(to_pull)} new to fetch.")
    elif to_pull:
        print(f"\nPulling {len(to_pull)} files...")

    counts = {"ok": 0, "error": 0}
    errors: list[str] = []

    if to_pull:
        with open(checkpoint, "a") as cp_f, \
             concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as ex:
            futures = {
                ex.submit(pull_one, serial, p, args.local_root): p
                for p in to_pull
            }
            for fut in tqdm(
                concurrent.futures.as_completed(futures),
                total=len(to_pull), desc="Pulling", unit="file",
            ):
                p = futures[fut]
                r = fut.result()
                if r == "ok":
                    counts["ok"] += 1
                    cp_f.write(p + "\n")
                    cp_f.flush()
                else:
                    counts["error"] += 1
                    errors.append(r)

    print(
        f"\nPull: {counts['ok']} fetched, {len(pulled)} skipped (checkpoint), "
        f"{counts['error']} errors"
    )
    if errors:
        print("First 10 errors:")
        for e in errors[:10]:
            print(f"  {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
