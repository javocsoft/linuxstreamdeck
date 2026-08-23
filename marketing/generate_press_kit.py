#!/usr/bin/env python3
"""Build the LinuxStreamDeck press kit from canonical project assets.

The packaged SVG is the single source for every icon variant. The six
screenshots are copied from the reproducible marketing gallery, and the same
files are assembled into the download offered by the landing page.

Run this after regenerating the marketing gallery or changing the application
icon:

    .venv/bin/python marketing/generate_press_kit.py
"""

from __future__ import annotations

import hashlib
import shutil
import zipfile
from pathlib import Path

from PIL import Image


ROOT = Path(__file__).resolve().parent.parent
MARKETING = ROOT / "marketing"
PRESS_KIT = MARKETING / "press-kit"
ICONS = PRESS_KIT / "icons"
SCREENSHOTS = PRESS_KIT / "screenshots"
CANONICAL_ICON = ROOT / "packaging" / "com.javocsoft.LinuxStreamDeck.svg"
DOWNLOAD = (
    ROOT / "landing" / "assets" / "downloads" / "linuxstreamdeck-press-kit.zip"
)

ICON_SIZES = (1024, 512, 256, 128)
SCREENSHOT_NAMES = tuple(
    f"{index:02d}-{name}.png"
    for index, name in enumerate(
        (
            "main-window",
            "obs-and-live-feedback",
            "integrations-and-audio",
            "built-in-games",
            "animated-screensavers",
            "adaptive-device-layouts",
        ),
        start=1,
    )
)
PREVIEW_SIZE = 1200
PREVIEW_ICON_SIZE = 720


def rasterize_icon(size: int) -> Image.Image:
    """Rasterize the canonical SVG without introducing another dependency."""
    import gi

    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf

    pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_size(
        str(CANONICAL_ICON), size, size
    )
    mode = "RGBA" if pixbuf.get_has_alpha() else "RGB"
    return Image.frombytes(
        mode,
        (pixbuf.get_width(), pixbuf.get_height()),
        pixbuf.get_pixels(),
        "raw",
        mode,
        pixbuf.get_rowstride(),
    ).convert("RGBA")


def build_icons() -> None:
    ICONS.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(CANONICAL_ICON, ICONS / "linuxstreamdeck-icon.svg")

    for size in ICON_SIZES:
        rasterize_icon(size).save(
            ICONS / f"linuxstreamdeck-icon-{size}.png", optimize=True
        )

    icon = rasterize_icon(PREVIEW_ICON_SIZE)
    position = (
        (PREVIEW_SIZE - PREVIEW_ICON_SIZE) // 2,
        (PREVIEW_SIZE - PREVIEW_ICON_SIZE) // 2,
    )
    for name, color in (
        ("light", (255, 255, 255, 255)),
        ("dark", (14, 15, 19, 255)),
    ):
        preview = Image.new("RGBA", (PREVIEW_SIZE, PREVIEW_SIZE), color)
        preview.alpha_composite(icon, position)
        preview.convert("RGB").save(
            ICONS / f"linuxstreamdeck-icon-{name}.png", optimize=True
        )


def copy_supporting_files() -> None:
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    for name in SCREENSHOT_NAMES:
        source = MARKETING / name
        if not source.is_file():
            raise SystemExit(
                f"Missing {source.relative_to(ROOT)}; regenerate marketing first"
            )
        shutil.copyfile(source, SCREENSHOTS / name)
    shutil.copyfile(ROOT / "LICENSE", PRESS_KIT / "LICENSE.txt")


def write_checksums() -> None:
    paths = sorted(
        path
        for path in PRESS_KIT.rglob("*")
        if path.is_file() and path.name != "SHA256SUMS"
    )
    lines = [
        f"{hashlib.sha256(path.read_bytes()).hexdigest()}  "
        f"{path.relative_to(PRESS_KIT).as_posix()}"
        for path in paths
    ]
    (PRESS_KIT / "SHA256SUMS").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )


def build_download() -> None:
    """Create a byte-reproducible archive for the landing-page download."""
    DOWNLOAD.parent.mkdir(parents=True, exist_ok=True)
    paths = sorted(path for path in PRESS_KIT.rglob("*") if path.is_file())
    with zipfile.ZipFile(DOWNLOAD, "w") as archive:
        for path in paths:
            relative = path.relative_to(PRESS_KIT).as_posix()
            info = zipfile.ZipInfo(
                f"LinuxStreamDeck-press-kit/{relative}",
                date_time=(1980, 1, 1, 0, 0, 0),
            )
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, path.read_bytes(), compresslevel=9)


def main() -> None:
    build_icons()
    copy_supporting_files()
    write_checksums()
    build_download()
    print(
        f"Press kit: {len(ICON_SIZES) + 3} icon files, "
        f"{len(SCREENSHOT_NAMES)} screenshots"
    )
    print(f"Download: {DOWNLOAD.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
