# photo-finder

Cross-device photo/video migration verification and per-device cleanup
toolkit for Android, using ADB. Built for the case where you've migrated
photos from one phone to another and want to verify nothing was lost,
fix corrupted file timestamps, and clean up duplicate albums/files —
without pulling gigabytes over USB unnecessarily.

## What it does

- **On-device hashing**: SHA-256 every image/video on each phone via
  `adb shell sha256sum` — only the manifest (~700KB for 10k files)
  crosses USB, not the bytes.
- **Cross-device parity**: SQL diff of two manifests reveals which files
  are missing on the new phone, byte-identical, or moved/renamed.
- **Targeted rescue**: pull only the files that didn't make it across,
  push them to the new phone under a sandboxed `MigrationRescue/`
  folder.
- **Date fix**: read EXIF DateTimeOriginal (or fall back to filename
  pattern parsing) and `touch -t` filesystem mtimes on device. No bytes
  modified — only timestamps.
- **Per-device dedup**: find folders sharing a basename and merge them
  into one canonical location; or find byte-identical files at multiple
  paths and remove redundant copies.

## Requirements

- Python 3.10+
- `adb` (`brew install android-platform-tools` on macOS)
- A USB-connected Android device with USB debugging enabled

## Quick start

\`\`\`bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# Hash both phones (on-device, ~minutes)
python src/hash_device.py --db data/manifests/source.sqlite --device <serial-1>
python src/hash_device.py --db data/manifests/target.sqlite --device <serial-2>

# Diff
python src/parity.py --old data/manifests/source.sqlite \\
                     --new data/manifests/target.sqlite \\
                     --out data/reports/
python src/categorize_parity.py
\`\`\`

## Tools

| Script | Purpose |
|---|---|
| `hash_device.py` | On-device SHA-256, parallel `--workers`, `--skip-existing` |
| `parity.py` | Diff two manifests by SHA-256 |
| `categorize_parity.py` | Filter system noise (thumbnails, app caches) from parity output |
| `pull_device.py` | Discover and pull files from device (`--paths-from CSV` for targeted pulls) |
| `push_device.py` | Mirror local files back to a device under a target prefix |
| `fix_dates.py` | Set mtime from EXIF or filename via on-device `touch -t` |
| `find_duplicate_albums.py` | Find folders sharing a basename across paths |
| `merge_albums.py` | Apply album merges via on-device `mv`/`rm` |
| `find_duplicates.py` | Find byte-identical files at multiple paths |

All write-actions default to `--dry-run` and require `--apply` to mutate.

## License

MIT
