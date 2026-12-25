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
