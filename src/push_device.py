"""Push a local mirror of files to a connected Android device.

Walks --local-root and pushes each file under --target-prefix on the
device, simplifying the path layout:

    storage/emulated/<n>/A/B  ->  <target-prefix>/A/B
    storage/<sd-id>/A/B       ->  <target-prefix>/_sd/A/B
    everything else           ->  <target-prefix>/<as-is>

Resumable via .pushed.txt checkpoint in --local-root.

Usage:
    python src/push_device.py --device AKSC025905002381 \\
                              --local-root data/rescue \\
                              --target-prefix /sdcard/MigrationRescue
"""
from __future__ import annotations

import argparse
import concurrent.futures
import shlex
import sys
from pathlib import Path

from tqdm import tqdm

sys.path.insert(0, str(Path(__file__).parent))
from pull_device import (  # noqa: E402
    device_label,
    list_connected_devices,
    resolve_serial,
    run_adb,
)


def remote_dest(local_rel: str, target_prefix: str) -> str:
    """Map a local-relative path to the corresponding device path."""
    target_prefix = target_prefix.rstrip("/")
    parts = local_rel.split("/")
    if len(parts) >= 4 and parts[0] == "storage" and parts[1] == "emulated":
        # storage/emulated/<n>/X/Y -> <prefix>/X/Y
        rest = "/".join(parts[3:])
    elif len(parts) >= 3 and parts[0] == "storage":
        # storage/<sd-id>/X/Y -> <prefix>/_sd/X/Y
        rest = "_sd/" + "/".join(parts[2:])
    else:
        rest = local_rel
    return f"{target_prefix}/{rest}"


def push_one(serial: str, local_path: Path, target_path: str) -> str:
    parent = target_path.rsplit("/", 1)[0]
    if parent:
        run_adb(
            ["shell", f"mkdir -p {shlex.quote(parent)}"],
            serial=serial, check=False,
        )
    result = run_adb(
        ["push", str(local_path), target_path],
        serial=serial, check=False,
    )
    if result.returncode != 0:
        return f"error: {local_path}: {result.stderr.strip()}"
    return "ok"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local-root", type=Path, required=True,
                        help="Local mirror root to push from")
    parser.add_argument("--target-prefix", required=True,
                        help="Path prefix on device (e.g. /sdcard/MigrationRescue)")
    parser.add_argument("--device", help="ADB serial (auto-detect if only one)")
    parser.add_argument("--workers", type=int, default=4,
                        help="Parallel push workers")
    parser.add_argument("--dry-run", action="store_true",
                        help="Print mapping summary only — do not push")
    parser.add_argument("--list-devices", action="store_true",
                        help="List connected devices and exit")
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

    local_root = args.local_root
    if not local_root.is_dir():
        sys.exit(f"error: --local-root {local_root} is not a directory")

    files: list[Path] = []
    for p in local_root.rglob("*"):
        if not p.is_file():
            continue
        if p.name.startswith(".pulled") or p.name.startswith(".pushed"):
            continue
        files.append(p)

    if not files:
        print(f"No files to push under {local_root}")
        return 0

    work: list[tuple[Path, str]] = []
    for f in files:
        rel = f.relative_to(local_root).as_posix()
        target = remote_dest(rel, args.target_prefix)
        work.append((f, target))

    print(f"\n{len(work)} file(s) to push under {args.target_prefix}")
    print("Sample mappings:")
    for f, t in work[:5]:
        print(f"  {f.relative_to(local_root)}")
        print(f"    -> {t}")
    if len(work) > 5:
        print(f"  ... and {len(work) - 5} more")

    if args.dry_run:
        print("\n--dry-run: not pushing.")
        return 0

    checkpoint = local_root / ".pushed.txt"
    pushed: set[str] = set()
    if checkpoint.exists():
        pushed = {
            line.strip()
            for line in checkpoint.read_text().splitlines()
            if line.strip()
        }
    to_push = [(l, t) for l, t in work if str(l) not in pushed]
    if pushed:
        print(f"\nCheckpoint: {len(pushed)} already pushed, {len(to_push)} new.")

    counts = {"ok": 0, "error": 0}
    errors: list[str] = []

    if to_push:
        with open(checkpoint, "a") as cp_f, \
             concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as ex:
            futures = {
                ex.submit(push_one, serial, l, t): (l, t)
                for l, t in to_push
            }
            for fut in tqdm(
                concurrent.futures.as_completed(futures),
                total=len(to_push), desc="Pushing", unit="file",
            ):
                l, _ = futures[fut]
                r = fut.result()
                if r == "ok":
                    counts["ok"] += 1
                    cp_f.write(str(l) + "\n")
                    cp_f.flush()
                else:
                    counts["error"] += 1
                    errors.append(r)

    print(
        f"\nPush: {counts['ok']} sent, {len(pushed)} skipped (checkpoint), "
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
