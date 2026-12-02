"""Prepare AWBW pixel-art sprites as square PNGs for Discord app emojis.

By default, assets are read from ``/data/awbw/public_html/terrain`` and written
to ``assets/app-emojis``. The generated PNGs are transparent 128x128 images,
with the original pixel art enlarged using nearest-neighbor scaling.
"""

from __future__ import annotations

import argparse
import csv
import io
import logging
import re
import struct
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path

from PIL import Image


logger = logging.getLogger("prepare_app_emojis")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
CANVAS_SIZE = 128
ART_SIZE = 120
ALPHA_CROP_PADDING = 1

COUNTRY_PREFIXES = (
    "os",
    "bm",
    "ge",
    "yc",
    "bh",
    "rf",
    "gs",
    "bd",
    "ab",
    "js",
    "ci",
    "pc",
    "tg",
    "pl",
    "ar",
    "wn",
    "aa",
    "ne",
    "sc",
    "uw",
)


@dataclass(frozen=True)
class EmojiAsset:
    name: str
    source: Path


def _assets(source_dir: Path) -> list[EmojiAsset]:
    assets = [
        EmojiAsset(f"aw_{prefix}", source_dir / "aw2" / f"{prefix}logo.gif")
        for prefix in COUNTRY_PREFIXES
    ]
    assets.append(EmojiAsset("aw_neutral", source_dir / "aw2" / "neutrallogo.gif"))

    portrait_dir = source_dir / "co-portraits" / "aw2"
    co_names = set()
    for portrait in sorted(portrait_dir.glob("small*.png")):
        co_name = portrait.stem.removeprefix("small").lower()
        co_names.add(co_name)
        assets.append(EmojiAsset(f"co_{co_name}", portrait))

    # AW2 omits several COs introduced in Dual Strike; use their DS portraits.
    ds_portrait_dir = source_dir / "co-portraits" / "ds"
    for portrait in sorted(ds_portrait_dir.glob("small*.png")):
        co_name = portrait.stem.removeprefix("small").lower()
        if co_name not in co_names:
            co_names.add(co_name)
            assets.append(EmojiAsset(f"co_{co_name}", portrait))

    property_sprites = {
        "prop_hq": "orangestarhq.gif",
        "prop_city": "neutralcity.gif",
        "prop_base": "neutralbase.gif",
        "prop_airport": "neutralairport.gif",
        "prop_port": "neutralport.gif",
        "prop_lab": "neutrallab.gif",
        "prop_comtower": "neutralcomtower.gif",
    }
    assets.extend(
        EmojiAsset(name, source_dir / "aw2" / filename)
        for name, filename in property_sprites.items()
    )

    unit_sprites = (
        "infantry",
        "mech",
        "apc",
        "recon",
        "tank",
        "md.tank",
        "neotank",
        "megatank",
        "anti-air",
        "artillery",
        "rocket",
        "missile",
        "piperunner",
        "t-copter",
        "b-copter",
        "fighter",
        "bomber",
        "stealth",
        "blackbomb",
        "blackboat",
        "lander",
        "cruiser",
        "sub",
        "battleship",
        "carrier",
    )
    assets.extend(
        EmojiAsset(
            f"unit_{re.sub(r'[^a-z0-9]+', '', sprite_name)}",
            source_dir / "aw2" / f"os{sprite_name}.gif",
        )
        for sprite_name in unit_sprites
    )

    assets.extend(
        [
            EmojiAsset("aw_league", source_dir / "league0.gif"),
            EmojiAsset("aw_coin", source_dir / "coin.gif"),
            EmojiAsset("action_create_game", source_dir / "move.gif"),
            EmojiAsset("action_view_games", source_dir / "aw1" / "gefighter.gif"),
            EmojiAsset("action_planner", source_dir / "moveplanner.gif"),
            EmojiAsset("action_map_analysis", source_dir / "userstats.gif"),
            EmojiAsset("action_favorites", source_dir / "favemaps.gif"),
        ]
    )
    return assets


def _strip_png_metadata(data: bytes) -> bytes:
    """Remove ancillary PNG chunks that some AWBW PNGs encode unusually."""
    if not data.startswith(PNG_SIGNATURE):
        raise ValueError("not a PNG image")

    kept_chunks = {b"IHDR", b"PLTE", b"tRNS", b"IDAT", b"IEND"}
    output = bytearray(PNG_SIGNATURE)
    offset = len(PNG_SIGNATURE)
    found_end = False

    while offset < len(data):
        if offset + 12 > len(data):
            raise ValueError("truncated PNG chunk")
        length = struct.unpack(">I", data[offset : offset + 4])[0]
        chunk_type = data[offset + 4 : offset + 8]
        chunk_end = offset + 12 + length
        if chunk_end > len(data):
            raise ValueError("truncated PNG data")
        chunk_data = data[offset + 8 : offset + 8 + length]

        if chunk_type in kept_chunks:
            output.extend(struct.pack(">I", length))
            output.extend(chunk_type)
            output.extend(chunk_data)
            crc = zlib.crc32(chunk_type + chunk_data) & 0xFFFFFFFF
            output.extend(struct.pack(">I", crc))

        offset = chunk_end
        if chunk_type == b"IEND":
            found_end = True
            break

    if not found_end:
        raise ValueError("PNG has no IEND chunk")
    return bytes(output)


def _load_image(source: Path) -> Image.Image:
    """Load the first sprite frame, including PNG data mislabeled as GIF."""
    data = source.read_bytes()
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.seek(0)
            return image.convert("RGBA")
    except Exception as original_error:
        if not data.startswith(PNG_SIGNATURE):
            raise original_error

        sanitized = _strip_png_metadata(data)
        with Image.open(io.BytesIO(sanitized)) as image:
            image.seek(0)
            return image.convert("RGBA")


def _make_emoji(source: Path) -> Image.Image:
    image = _load_image(source)
    alpha_bbox = image.getchannel("A").getbbox()
    if alpha_bbox:
        left, top, right, bottom = alpha_bbox
        image = image.crop(
            (
                max(0, left - ALPHA_CROP_PADDING),
                max(0, top - ALPHA_CROP_PADDING),
                min(image.width, right + ALPHA_CROP_PADDING),
                min(image.height, bottom + ALPHA_CROP_PADDING),
            )
        )

    width, height = image.size
    if width <= 0 or height <= 0:
        raise ValueError(f"invalid image size: {image.size}")

    if max(width, height) <= ART_SIZE:
        scale = max(1, ART_SIZE // max(width, height))
        size = (width * scale, height * scale)
    else:
        ratio = ART_SIZE / max(width, height)
        size = (max(1, int(width * ratio)), max(1, int(height * ratio)))

    image = image.resize(size, Image.Resampling.NEAREST)
    canvas = Image.new("RGBA", (CANVAS_SIZE, CANVAS_SIZE), (0, 0, 0, 0))
    position = ((CANVAS_SIZE - image.width) // 2, (CANVAS_SIZE - image.height) // 2)
    canvas.alpha_composite(image, position)
    return canvas


def _emoji_filename(name: str) -> str:
    safe_name = re.sub(r"[^a-z0-9_]", "_", name.lower())
    return f"{safe_name}.png"


def prepare(source_dir: Path, output_dir: Path) -> int:
    output_dir.mkdir(parents=True, exist_ok=True)
    assets = _assets(source_dir)
    manifest_path = output_dir / "emoji_manifest.csv"
    previous_uploads: set[str] = set()
    if manifest_path.is_file():
        with manifest_path.open(newline="", encoding="utf-8") as manifest_file:
            previous_uploads = {
                row["upload_file"]
                for row in csv.DictReader(manifest_file)
                if row.get("upload_file")
            }

    created: list[tuple[str, str, Path]] = []
    failures: list[str] = []
    seen_names: set[str] = set()

    for asset in assets:
        if asset.name in seen_names:
            failures.append(f"duplicate emoji name: {asset.name}")
            continue
        seen_names.add(asset.name)

        if not asset.source.is_file():
            failures.append(f"missing: {asset.source}")
            continue

        output_path = output_dir / _emoji_filename(asset.name)
        try:
            emoji = _make_emoji(asset.source)
            emoji.save(output_path, format="PNG", optimize=True, compress_level=9)
            created.append((asset.name, str(asset.source), output_path))
        except Exception as error:
            failures.append(f"could not read {asset.source}: {error}")

    current_uploads = {path.name for _, _, path in created}
    for stale_name in previous_uploads - current_uploads:
        stale_path = output_dir / stale_name
        if stale_path.parent == output_dir and stale_path.is_file():
            stale_path.unlink()

    with manifest_path.open("w", newline="", encoding="utf-8") as manifest_file:
        writer = csv.writer(manifest_file)
        writer.writerow(("emoji_name", "source_file", "upload_file"))
        writer.writerows(
            (name, source, path.name) for name, source, path in created
        )

    archive_path = output_dir / "battlemaps-app-emojis.zip"
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for _, _, path in created:
            archive.write(path, arcname=path.name)
        archive.write(manifest_path, arcname=manifest_path.name)

    print(f"Created {len(created)} emoji PNGs in {output_dir}")
    print(f"Manifest: {manifest_path}")
    print(f"Upload archive: {archive_path}")
    if failures:
        print("\nAssets to review:")
        for failure in failures:
            print(f"- {failure}")
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source-dir",
        type=Path,
        default=Path("/data/awbw/public_html/terrain"),
        help="AWBW terrain directory (default: %(default)s)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("assets/app-emojis"),
        help="directory for upload-ready PNGs (default: %(default)s)",
    )
    args = parser.parse_args()
    return prepare(args.source_dir, args.output_dir)


if __name__ == "__main__":
    raise SystemExit(main())
