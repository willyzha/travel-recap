#!/usr/bin/env python3
"""Standalone Desktop App launcher for Travel Recap (Zero-CLR / Zero-pythonnet).

Starts the shared FastAPI backend on an ephemeral localhost port in DESKTOP_MODE,
opens a native frameless desktop app window using Edge/Chrome `--app=` mode
(falling back cleanly to the default browser), and supports `--smoke-test` so CI
can verify the frozen binary on real Windows, macOS, and Linux runners before
publishing a release.
"""

from __future__ import annotations

import argparse
import multiprocessing
import os
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path
from typing import List, Optional

import uvicorn


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _ensure_stdio_streams() -> None:
    """Ensure sys.stdout and sys.stderr are never None in PyInstaller --windowed builds."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        log_dir = Path.home() / ".cache" / "travel-recap"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_fh = (log_dir / "desktop.log").open("a", encoding="utf-8", buffering=1)
    except Exception:
        log_fh = open(os.devnull, "w", encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = log_fh
    if sys.stderr is None:
        sys.stderr = log_fh


def _find_app_browser() -> Optional[str]:
    """Find a Chromium-based browser (Edge/Chrome/Brave) that supports native `--app=` windows."""
    system = platform.system()
    candidates: List[str] = []
    if system == "Windows":
        candidates = [
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
        ]
    elif system == "Darwin":
        candidates = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ]
    else:
        for name in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge", "brave-browser"):
            found = shutil.which(name)
            if found:
                candidates.append(found)

    for cand in candidates:
        if cand and Path(cand).exists():
            return cand
    return None


def _run_smoke_test(base_url: str) -> int:
    """Verify frozen desktop binary end-to-end (HTML, API, demo scan, FFmpeg & Playwright driver)."""
    import json
    from core.config import RENDERER_DIR
    from core.render_video import resolve_ffmpeg_binary

    print(f"[SmokeTest] Checking {base_url} ...", flush=True)
    # 1. Verify UI HTML loads
    with urllib.request.urlopen(f"{base_url}/", timeout=10) as r:
        html = r.read().decode("utf-8")
        assert r.status == 200 and "Travel Recap" in html, "UI HTML failed to load"

    # 2. Verify capabilities endpoint
    with urllib.request.urlopen(f"{base_url}/api/capabilities", timeout=10) as r:
        caps = json.loads(r.read().decode("utf-8"))
        assert caps.get("desktop_mode") is True, f"Expected desktop_mode=True, got {caps}"
        print(f"[SmokeTest] Capabilities OK: v{caps.get('version')}", flush=True)

    # 3. Verify bundled renderer assets exist
    assert (RENDERER_DIR / "index.html").exists(), f"Missing renderer index.html in {RENDERER_DIR}"
    assert (RENDERER_DIR / "vendor" / "maplibre-gl.js").exists(), "Missing bundled maplibre-gl.js"
    assert (RENDERER_DIR / "vendor" / "fonts.css").exists(), "Missing bundled fonts.css"

    # 4. Verify FFmpeg binary is resolvable
    ff = resolve_ffmpeg_binary()
    assert ff and Path(ff).exists(), f"FFmpeg binary missing: {ff}"
    print(f"[SmokeTest] FFmpeg OK: {ff}", flush=True)

    # 5. Verify Playwright driver is bundled
    import playwright._impl._driver as pw_driver

    drv_exec, drv_cli = pw_driver.compute_driver_executable()
    assert Path(drv_exec).exists(), f"Playwright driver missing: {drv_exec}"
    print(f"[SmokeTest] Playwright driver OK: {drv_exec} ({drv_cli})", flush=True)

    # 6. Verify demo scan endpoint works end-to-end (GeoNames + clustering + thumbnails)
    req = urllib.request.Request(
        f"{base_url}/api/scan",
        data=json.dumps({"source": "demo", "year": 2026, "show_photos": True, "units": "mi"}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        scan_res = json.loads(r.read().decode("utf-8"))
        stops = scan_res.get("trip_data", {}).get("stops") or []
        assert len(stops) >= 4, f"Expected >=4 demo stops, got {len(stops)}"
        print(f"[SmokeTest] Demo scan OK: {len(stops)} stops detected.", flush=True)

    print("[SmokeTest] ALL CHECKS PASSED!", flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--smoke-test", action="store_true")
    args, _ = parser.parse_known_args()

    _ensure_stdio_streams()
    os.environ["DESKTOP_MODE"] = "1"
    if not os.getenv("RECAP_JOBS_DIR"):
        cache_root = Path.home() / ".cache" / "travel-recap" / "jobs"
        os.environ["RECAP_JOBS_DIR"] = str(cache_root)

    if not getattr(sys, "frozen", False):
        root_dir = str(Path(__file__).resolve().parents[1])
        if root_dir not in sys.path:
            sys.path.insert(0, root_dir)

    from web.app import app

    port = _find_free_port()
    base_url = f"http://127.0.0.1:{port}"

    server_cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_config=None)
    server = uvicorn.Server(server_cfg)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()

    # Wait briefly for localhost server to bind
    ready = False
    for _ in range(50):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                ready = True
                break
        except OSError:
            time.sleep(0.1)

    if not ready:
        print("[Desktop] Failed to start local server.", file=sys.stderr, flush=True)
        return 1

    if args.smoke_test:
        try:
            rc = _run_smoke_test(base_url)
        finally:
            server.should_exit = True
        return rc

    browser_bin = _find_app_browser()
    if browser_bin:
        # Dedicated ephemeral profile dir so `--app=` runs as a standalone process we can wait on cleanly
        profile_dir = tempfile.mkdtemp(prefix="travel_recap_ui_")
        try:
            cmd = [
                browser_bin,
                f"--app={base_url}/",
                f"--user-data-dir={profile_dir}",
                "--window-size=1140,860",
                "--no-first-run",
                "--no-default-browser-check",
            ]
            proc = subprocess.Popen(cmd)
            proc.wait()
        finally:
            server.should_exit = True
            shutil.rmtree(profile_dir, ignore_errors=True)
        return 0

    # Fallback: open default system browser and wait until Ctrl+C / shutdown
    webbrowser.open(f"{base_url}/")
    try:
        while t.is_alive():
            time.sleep(0.5)
    except KeyboardInterrupt:
        server.should_exit = True
    return 0


if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main())
