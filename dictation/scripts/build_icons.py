#!/usr/bin/env python3
"""Render SVG icons to PNG previews (GdkPixbuf) and install hicolor copies."""
from __future__ import annotations
import shutil, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ICONS = ROOT / "icons"
NAMES = [
    "persian-dictation",
    "persian-dictation-idle",
    "persian-dictation-recording",
    "persian-dictation-recording-0",
    "persian-dictation-recording-1",
    "persian-dictation-recording-2",
    "persian-dictation-recording-3",
    "persian-dictation-processing",
    "persian-dictation-error",
]


def build(icons_dir: Path = ICONS) -> list[Path]:
    import gi
    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf

    out = []
    for name in NAMES:
        svg = icons_dir / f"{name}.svg"
        if not svg.exists():
            continue
        pix = GdkPixbuf.Pixbuf.new_from_file_at_size(str(svg), 64, 64)
        png = icons_dir / f"{name}.png"
        pix.savev(str(png), "png", [], [])
        out.append(png)
    return out


def install_hicolor(icons_dir: Path, home: Path | None = None) -> None:
    target_root = (home or Path.home()) / ".local" / "share" / "icons" / "hicolor" / "64x64" / "apps"
    target_root.mkdir(parents=True, exist_ok=True)
    for name in NAMES:
        src = icons_dir / f"{name}.png"
        if src.exists():
            shutil.copy2(src, target_root / f"{name}.png")


if __name__ == "__main__":
    paths = build()
    if "--install" in sys.argv:
        install_hicolor(ICONS)
    print("\n".join(str(p) for p in paths))
