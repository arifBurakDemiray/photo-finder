"""Filter parity report CSVs into 'real user content' vs 'noise'.

Reads:  data/reports/{missing_on_new,extra_on_new}.csv
Writes: data/reports/real_{missing,extras}.csv  (real user content only)
        data/reports/noise_{missing,extras}.csv (filtered-out items)

Noise patterns are tuned for cross-OEM migrations (Coloros, Honor,
Samsung One UI, etc.) and capture the categories that don't represent
user-authored content:
  - gallery/system thumbnails (regenerated automatically)
  - WhatsApp/Telegram stickers (downloadable from app)
  - app caches under /Android/data and /Android/media/.../cache
  - theme/wallpaper previews
  - cloud-drive offline caches

Usage:
    python src/categorize_parity.py
"""
from __future__ import annotations

import argparse
import csv
import re
import sys
from pathlib import Path

# Each pattern is (regex, label). First match wins. If no pattern matches,
# the row is classified as 'real' user content.
NOISE_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"/\.thumbnails/", re.IGNORECASE),                "gallery thumbnails"),
    (re.compile(r"/\.thumbs?/", re.IGNORECASE),                   "app thumbs"),
    (re.compile(r"/WhatsApp Stickers/", re.IGNORECASE),           "whatsapp stickers"),
    (re.compile(r"/WhatsApp Backup Excluded Stickers/"),          "whatsapp excluded stickers"),
    (re.compile(r"/WhatsApp Animated Gifs/", re.IGNORECASE),      "whatsapp animated gifs"),
    (re.compile(r"/WhatsApp Profile Photos/", re.IGNORECASE),     "whatsapp profile photos"),
    (re.compile(r"/WallPaper/", re.IGNORECASE),                   "wallpaper"),
    (re.compile(r"/\.Statuses/"),                                 "whatsapp statuses"),
    (re.compile(r"/Android/data/.*/cache/", re.IGNORECASE),       "app cache"),
    (re.compile(r"/Android/data/.*/\.recycler/", re.IGNORECASE),  "app recycle bin"),
    (re.compile(r"/Android/media/.*/cache/", re.IGNORECASE),      "app media cache"),
    (re.compile(r"/CloudDrive/\.fileContent/", re.IGNORECASE),    "cloud drive cache"),
    (re.compile(r"/Themes/\.cache/", re.IGNORECASE),              "theme cache"),
    (re.compile(r"/ThemeStore/.*/\.data/previews/", re.IGNORECASE), "theme store previews"),
    (re.compile(r"/Wallpapers/\.system/", re.IGNORECASE),         "system wallpapers"),
    (re.compile(r"/\.UserCenter/", re.IGNORECASE),                "user center cache"),
    (re.compile(r"/\.system/", re.IGNORECASE),                    "system files"),
    # Coloros gallery timeline cache (this user's old phone)
    (re.compile(r"/com\.coloros\.gallery3d/cache/timeline/"),     "coloros gallery cache"),
    # Samsung Health accessory data
    (re.compile(r"/com\.sec\.android\.app\.shealth/"),            "samsung health"),
    # Google Play Services internal files (network probes, etc.)
    (re.compile(r"/com\.google\.android\.gms/files/"),            "gms internal files"),
]


def classify(path: str) -> str | None:
    """Return noise label, or None if path looks like real user content."""
    for pattern, label in NOISE_PATTERNS:
        if pattern.search(path):
            return label
    return None


def split_csv(in_path: Path, real_out: Path, noise_out: Path) -> tuple[int, int, dict[str, int]]:
    real = 0
    noise = 0
    by_label: dict[str, int] = {}

    with open(in_path, newline="") as f_in, \
         open(real_out, "w", newline="") as f_real, \
         open(noise_out, "w", newline="") as f_noise:
        reader = csv.reader(f_in)
        header = next(reader)
        w_real = csv.writer(f_real)
        w_noise = csv.writer(f_noise)
        w_real.writerow(header)
        w_noise.writerow(header + ["noise_label"])

        for row in reader:
            if not row:
                continue
            path = row[0]
            label = classify(path)
            if label is None:
                w_real.writerow(row)
                real += 1
            else:
                w_noise.writerow(row + [label])
                by_label[label] = by_label.get(label, 0) + 1
                noise += 1

    return real, noise, by_label


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reports-dir", type=Path, default=Path("data/reports"),
                        help="Directory containing the parity CSVs (default: data/reports)")
    args = parser.parse_args(argv)

    rdir = args.reports_dir
    sources = [
        ("missing_on_new.csv", "real_missing.csv", "noise_missing.csv"),
        ("extra_on_new.csv",   "real_extras.csv",  "noise_extras.csv"),
    ]

    for src_name, real_name, noise_name in sources:
        src = rdir / src_name
        if not src.is_file():
            print(f"skip: {src} not found", file=sys.stderr)
            continue
        real, noise, by_label = split_csv(src, rdir / real_name, rdir / noise_name)
        print(f"\n{src_name}: {real + noise} rows → real={real}, noise={noise}")
        print("  noise breakdown:")
        for label, n in sorted(by_label.items(), key=lambda kv: -kv[1]):
            print(f"    {n:>5}  {label}")

    print(f"\nWrote real_*.csv and noise_*.csv to {rdir}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
