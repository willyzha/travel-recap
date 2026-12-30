#!/usr/bin/env python3
"""Fast one-command generator for README horizontal & vertical sample MP4s + animated WebP previews.

Defaults are tuned for rapid iteration (~20-35s per clip on GPU, ~45-70s on CPU) while staying
crisp for GitHub README embeds:
  - 768x432 (16:9) & 432x768 (9:16) @ 20 fps, 20.0s (400 frames = 1 single browser pass)
  - Animated WebP previews at 640x360 / 360x640 @ 10 fps
  - Automatically updates file-size labels in README.md

Usage:
  .venv/bin/python scripts/render_samples.py                 # Local CPU/GPU render
  .venv/bin/python scripts/render_samples.py --remote-gpu    # Offload to ssh gpu-worker (NVENC)
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from core.clustering import run_stage1
from core.config import Config
from core.render_video import render_video, resolve_ffmpeg_binary


def _convert_to_webp(ffmpeg_bin: str, src_mp4: Path, dst_webp: Path, width: int) -> None:
    subprocess.run(
        [
            ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(src_mp4),
            "-vf",
            f"fps=10,scale={width}:-1:flags=lanczos",
            "-c:v",
            "libwebp",
            "-lossless",
            "0",
            "-compression_level",
            "4",
            "-q:v",
            "66",
            "-loop",
            "0",
            str(dst_webp),
        ],
        check=True,
    )


def _update_readme_labels(readme_path: Path, h_mp4: Path, v_mp4: Path, fps: int) -> None:
    if not readme_path.exists():
        return
    text = readme_path.read_text(encoding="utf-8")
    h_mb = h_mp4.stat().st_size / (1024 * 1024)
    v_mb = v_mp4.stat().st_size / (1024 * 1024)
    text = re.sub(
        r'(<a href="docs/sample-travel-recap\.mp4">)[^<]*(</a>)',
        rf"\g<1>Download {fps} fps Horizontal MP4 ({h_mb:.1f} MB)\g<2>",
        text,
    )
    text = re.sub(
        r'(<a href="docs/sample-travel-recap-vertical\.mp4">)[^<]*(</a>)',
        rf"\g<1>Download {fps} fps Vertical MP4 ({v_mb:.1f} MB)\g<2>",
        text,
    )
    readme_path.write_text(text, encoding="utf-8")


def _render_remote_gpu(
    work_dir: Path,
    host: str,
    h_res: str,
    v_res: str,
    fps: int,
    duration: float,
    intro: float,
    outro: float,
    theme: str,
    basemap: str,
    h_mp4: Path,
    v_mp4: Path,
) -> None:
    remote_dir = "/work/travel-rewind-2026"
    ts_sock = "/work/.tsp.sock"
    remote_py = "/opt/gpu-venv/bin/python3"

    subprocess.run(["ssh", host, f"mkdir -p {remote_dir}/{{core,data,assets/photos,output}}"], check=True)
    subprocess.run(
        [
            "rsync", "-az", "--delete",
            "--include=/core/",
            "--include=/core/__init__.py",
            "--include=/core/config.py",
            "--include=/core/models.py",
            "--include=/core/render_video.py",
            "--include=/core/renderer/",
            "--include=/core/renderer/**",
            "--exclude=*",
            f"{PROJECT_ROOT}/",
            f"{host}:{remote_dir}/",
        ],
        check=True,
    )
    subprocess.run(["rsync", "-az", "--delete", f"{work_dir}/data/", f"{host}:{remote_dir}/data/"], check=True)
    subprocess.run(
        ["rsync", "-az", "--delete", f"{work_dir}/assets/photos/", f"{host}:{remote_dir}/assets/photos/"],
        check=True,
    )

    jobs: list[tuple[str, str, Path]] = []
    for tag, res_str, local_out in (
        ("horizontal", h_res, h_mp4),
        ("vertical", v_res, v_mp4),
    ):
        remote_out = f"{remote_dir}/output/{local_out.name}"
        cmd = (
            f"TS_SOCKET={ts_sock} tsp env PYTHONPATH={remote_dir} USE_NVENC=true "
            f"{remote_py} -m core.render_video --nvenc --workers 1 "
            f"--resolution {res_str} --fps {fps} --duration {duration} "
            f"--intro {intro} --outro {outro} --theme {theme} --units km "
            f"--basemap {basemap} --output {remote_out}"
        )
        jid = subprocess.check_output(["ssh", host, cmd], text=True).strip()
        print(f"[Samples] Queued remote GPU job #{jid} ({tag}, {res_str} @ {fps}fps)")
        jobs.append((jid, remote_out, local_out))

    for jid, remote_out, local_out in jobs:
        subprocess.run(["ssh", host, f"TS_SOCKET={ts_sock} tsp -c {jid}"], check=True)
        rc = subprocess.check_output(
            ["ssh", host, f"TS_SOCKET={ts_sock} tsp -i {jid} | awk '/Exit status:/ {{print $NF}}'"],
            text=True,
        ).strip()
        if rc != "0":
            raise RuntimeError(f"Remote GPU job #{jid} failed with exit status {rc}")
        subprocess.run(["rsync", "-az", f"{host}:{remote_out}", str(local_out)], check=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Fast generator for GitHub README demo clips.")
    parser.add_argument("--remote-gpu", action="store_true", help="Offload renders to ssh gpu-worker.")
    parser.add_argument("--gpu-host", default="gpu-worker", help="SSH alias for remote GPU worker.")
    parser.add_argument("--h-res", default="768x432", help="Horizontal sample resolution (default: 768x432).")
    parser.add_argument("--v-res", default="432x768", help="Vertical sample resolution (default: 432x768).")
    parser.add_argument("--fps", type=int, default=18, help="Sample frame rate (default: 18).")
    parser.add_argument("--duration", type=float, default=30.0, help="Sample duration in seconds (default: 30.0).")
    parser.add_argument("--intro", type=float, default=1.8, help="Intro duration in seconds (default: 1.8).")
    parser.add_argument("--outro", type=float, default=14.0, help="Outro duration in seconds (default: 14.0).")
    parser.add_argument("--theme", choices=["editorial", "apple"], default="editorial")
    parser.add_argument("--basemap", choices=["esri", "physical", "sentinel", "sentinel_dark"], default="esri")
    parser.add_argument("--workers", type=int, default=0, help="Local Chromium worker count (0 = auto).")
    args = parser.parse_args()

    t0 = time.monotonic()
    docs_dir = PROJECT_ROOT / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    h_mp4 = docs_dir / "sample-travel-recap.mp4"
    v_mp4 = docs_dir / "sample-travel-recap-vertical.mp4"
    h_webp = docs_dir / "demo.webp"
    v_webp = docs_dir / "demo-vertical.webp"

    with tempfile.TemporaryDirectory(prefix="travel_recap_samples_") as tmp_str:
        work_dir = Path(tmp_str)
        hw, hh = (int(x) for x in args.h_res.lower().split("x", 1))
        vw, vh = (int(x) for x in args.v_res.lower().split("x", 1))

        cfg = Config(
            source="demo",
            year=2026,
            title_text="2026 Travel Recap",
            subtitle_text="",
            theme=args.theme,
            units="km",
            basemap=args.basemap,
            show_photos=True,
            output_width=hw,
            output_height=hh,
            fps=args.fps,
            duration_sec=args.duration,
            intro_sec=args.intro,
            outro_sec=args.outro,
            work_dir=work_dir,
        )
        run_stage1(cfg, dry_run=False)

        if args.remote_gpu:
            _render_remote_gpu(
                work_dir=work_dir,
                host=args.gpu_host,
                h_res=args.h_res,
                v_res=args.v_res,
                fps=args.fps,
                duration=args.duration,
                intro=args.intro,
                outro=args.outro,
                theme=args.theme,
                basemap=args.basemap,
                h_mp4=h_mp4,
                v_mp4=v_mp4,
            )
        else:
            render_video(cfg, output_path=h_mp4, workers=args.workers)
            cfg.output_width = vw
            cfg.output_height = vh
            render_video(cfg, output_path=v_mp4, workers=args.workers)

    ff = resolve_ffmpeg_binary()
    print("[Samples] Encoding animated WebP previews for GitHub README...")
    _convert_to_webp(ff, h_mp4, h_webp, width=640)
    _convert_to_webp(ff, v_mp4, v_webp, width=360)
    _update_readme_labels(PROJECT_ROOT / "README.md", h_mp4, v_mp4, args.fps)

    elapsed = time.monotonic() - t0
    for p in (h_mp4, v_mp4, h_webp, v_webp):
        print(f"  {p.relative_to(PROJECT_ROOT)}: {p.stat().st_size / (1024 * 1024):.2f} MB")
    print(f"[Samples] Finished all 4 sample assets in {elapsed:.1f}s.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
