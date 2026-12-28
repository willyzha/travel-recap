#!/usr/bin/env python3
"""PyInstaller build script for packaging Travel Recap as a standalone desktop app."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def build() -> None:
    sep = ";" if os.name == "nt" else ":"
    assets_dir = ROOT / "desktop" / "assets"
    icon_args: list[str] = []
    if os.name == "nt" and (assets_dir / "icon.ico").exists():
        icon_args = ["--icon", str(assets_dir / "icon.ico")]
    elif sys.platform == "darwin" and (assets_dir / "icon.icns").exists():
        icon_args = ["--icon", str(assets_dir / "icon.icns")]
    elif (assets_dir / "icon.png").exists():
        icon_args = ["--icon", str(assets_dir / "icon.png")]

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--name",
        "TravelRecap",
        "--windowed",
        "--osx-bundle-identifier",
        "dev.wzhang.travelrecap",
        *icon_args,
        f"--add-data={ROOT / 'core' / 'renderer'}{sep}core/renderer",
        f"--add-data={ROOT / 'web' / 'static'}{sep}web/static",
        "--collect-data",
        "playwright",
        "--collect-binaries",
        "playwright",
        "--collect-data",
        "certifi",
        "--collect-data",
        "geonamescache",
        "--collect-data",
        "reverse_geocoder",
        "--collect-data",
        "searoute",
        "--collect-data",
        "imageio_ffmpeg",
        "--hidden-import",
        "uvicorn.logging",
        "--hidden-import",
        "uvicorn.loops.auto",
        "--hidden-import",
        "uvicorn.protocols.http.auto",
        "--hidden-import",
        "pillow_heif",
        str(ROOT / "desktop" / "app.py"),
    ]
    print("Running:", " ".join(cmd))
    subprocess.run(cmd, cwd=str(ROOT), check=True)


if __name__ == "__main__":
    build()
