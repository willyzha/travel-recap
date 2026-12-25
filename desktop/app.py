#!/usr/bin/env python3
"""Standalone Desktop App launcher for Travel Recap.

Starts the shared FastAPI backend on an ephemeral localhost port in DESKTOP_MODE
and opens a native OS window via pywebview with native folder pickers so users
can select any local photo folder and output folder with zero Immich dependency.
"""

from __future__ import annotations

import multiprocessing
import os
import platform
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Optional

import uvicorn


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _reveal_in_file_manager(target: Path) -> None:
    folder = target.parent if target.is_file() else target
    system = platform.system()
    if system == "Darwin":
        if target.is_file():
            subprocess.Popen(["open", "-R", str(target)])
        else:
            subprocess.Popen(["open", str(folder)])
    elif system == "Windows":
        if target.is_file():
            subprocess.Popen(["explorer", "/select,", str(target)])
        else:
            subprocess.Popen(["explorer", str(folder)])
    else:
        subprocess.Popen(["xdg-open", str(folder)])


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


def main() -> int:
    _ensure_stdio_streams()
    os.environ["DESKTOP_MODE"] = "1"
    # Store desktop temporary jobs inside user's cache directory
    if not os.getenv("RECAP_JOBS_DIR"):
        cache_root = Path.home() / ".cache" / "travel-recap" / "jobs"
        os.environ["RECAP_JOBS_DIR"] = str(cache_root)

    from web.app import app

    port = _find_free_port()
    url = f"http://127.0.0.1:{port}/"

    server_cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_config=None)
    server = uvicorn.Server(server_cfg)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()

    # Wait briefly for localhost server to bind
    for _ in range(40):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.1)

    try:
        import webview  # type: ignore[import-untyped]
    except ImportError:
        print(f"[Desktop] pywebview not installed; opening {url} in default browser.")
        print("[Desktop] Install desktop extras (`pip install '.[desktop]'`) for native folder picker dialogs.")
        webbrowser.open(url)
        try:
            while t.is_alive():
                time.sleep(0.5)
        except KeyboardInterrupt:
            server.should_exit = True
        return 0

    window_holder: list = []

    class DesktopBridge:
        def pick_input_folder(self) -> Optional[str]:
            if not window_holder:
                return None
            res = window_holder[0].create_file_dialog(webview.FOLDER_DIALOG)
            return str(res[0]) if res else None

        def pick_output_folder(self) -> Optional[str]:
            if not window_holder:
                return None
            res = window_holder[0].create_file_dialog(webview.FOLDER_DIALOG)
            return str(res[0]) if res else None

        def open_output_folder(self, path_str: str) -> bool:
            p = Path(path_str).expanduser().resolve()
            if p.exists():
                _reveal_in_file_manager(p)
                return True
            return False

    bridge = DesktopBridge()
    win = webview.create_window(
        "Travel Recap",
        url=url,
        width=1140,
        height=840,
        min_size=(820, 620),
        js_api=bridge,
    )
    window_holder.append(win)
    webview.start()
    server.should_exit = True
    return 0


if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main())
