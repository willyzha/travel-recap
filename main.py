#!/usr/bin/env python3
"""Single CLI entrypoint for the Travel Recap 3D globe video generator (Immich-agnostic)."""

from __future__ import annotations

import argparse
from pathlib import Path

from core.clustering import run_stage1, upload_video_to_immich
from core.config import PROJECT_ROOT, load_config
from core.render_video import render_video, run_preview_server


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Self-hosted 3D globe Travel Recap video generator (Local Folder, Immich, or Demo)."
    )
    parser.add_argument("--env", type=Path, default=None, help="Path to .env file.")
    parser.add_argument(
        "--source",
        choices=["local", "immich", "demo"],
        default=None,
        help="Photo source: 'local' (EXIF photo folder), 'immich' (Immich server), or 'demo'.",
    )
    parser.add_argument(
        "--folder",
        type=Path,
        default=None,
        help="Path to local photo folder (implies --source local).",
    )
    parser.add_argument("--dry-run", action="store_true", help="Stop after Stage 1 clustering and print itinerary table.")
    parser.add_argument("--skip-fetch", action="store_true", help="Render directly from existing data/trip_data.json.")
    parser.add_argument("--demo", action="store_true", help="Shortcut for --source demo.")
    parser.add_argument("--preview", action="store_true", help="Launch interactive browser preview after Stage 1.")
    parser.add_argument("--output", type=Path, default=None, help="Custom output MP4 path (or directory).")
    parser.add_argument("--year", type=int, default=None, help="Target year (e.g. 2025 or 2026).")
    parser.add_argument("--title", type=str, default=None, help="Override title (e.g. '2025 Travel Recap').")
    parser.add_argument("--resolution", type=str, default=None, help="Override OUTPUT_RESOLUTION (1080x1920 or 1920x1080).")
    parser.add_argument("--fps", type=int, default=None, help="Override FPS (default 30).")
    parser.add_argument("--duration", type=float, default=None, help="Override DURATION_SEC.")
    parser.add_argument("--outro", type=float, default=None, help="Override OUTRO_SEC (final spinning globe duration).")
    parser.add_argument("--units", choices=["km", "mi"], default=None, help="Distance display units ('km' or 'mi').")
    parser.add_argument("--theme", choices=["editorial", "apple"], default=None, help="Visual theme ('editorial' or 'apple').")
    parser.add_argument("--basemap", choices=["esri", "physical", "sentinel", "sentinel_dark"], default=None, help="Earth color/style ('esri', 'physical', 'sentinel', or 'sentinel_dark').")
    parser.add_argument("--no-photos", action="store_true", help="Exclude all photos and animate travelling locations only.")
    parser.add_argument("--auto-home", action="store_true", help="Auto-detect primary home base from photo density.")
    parser.add_argument("--lossless-frames", action="store_true", help="Pipe PNG frames to FFmpeg instead of JPEG.")
    parser.add_argument("--save-snapshots", type=Path, default=None, help="Optional directory for keyframe snapshots.")
    parser.add_argument("--workers", type=int, default=0, help="Parallel Chromium workers (0 = auto).")
    parser.add_argument("--people-mode", choices=["any", "me", "no_people"], default=None, help="Highlight people filter.")
    parser.add_argument("--itinerary", type=Path, default=None, help="Hand-verified editable itinerary JSON.")
    parser.add_argument("--export-itinerary", type=Path, default=None, help="Export detected stops to editable itinerary JSON.")
    parser.add_argument("--preview-photos", action="store_true", help="Export hero thumbnails & contact sheet without rendering MP4.")
    parser.add_argument("--pick-photos", action="store_true", help="Launch local 1-click Top-6 photo picker UI.")
    parser.add_argument("--gpu-rank", action="store_true", help="Enable Stage B remote GPU aesthetic/YOLO ranking.")
    parser.add_argument("--no-gpu-rank", action="store_true", help="Disable Stage B remote GPU ranking.")
    parser.add_argument("--remote-gpu", action="store_true", help="Offload Stage 3 rendering to ssh gpu-worker (NVENC).")
    parser.add_argument("--upload", action="store_true", help="Opt-in: upload finalized MP4 to Immich after saving locally.")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    config = load_config(args.env)

    if args.demo:
        config.source = "demo"
    elif args.folder is not None:
        config.source = "local"
        config.local_folder = args.folder.expanduser().resolve()
    elif args.source is not None:
        config.source = args.source

    if args.year is not None:
        old_year = str(config.year)
        config.year = args.year
        if old_year in config.title_text:
            config.title_text = config.title_text.replace(old_year, str(args.year))
    if args.title is not None:
        config.title_text = args.title.strip()
    if args.resolution:
        w_str, h_str = args.resolution.lower().split("x", 1)
        config.output_width = int(w_str)
        config.output_height = int(h_str)
    if args.fps is not None:
        config.fps = args.fps
    if args.duration is not None:
        config.duration_sec = args.duration
    if args.outro is not None:
        config.outro_sec = args.outro
    if config.intro_sec + config.outro_sec >= config.duration_sec:
        config.intro_sec = min(config.intro_sec, config.duration_sec * 0.15)
        config.outro_sec = min(config.outro_sec, config.duration_sec * 0.30)
    if args.units is not None:
        config.units = args.units
    if args.theme is not None:
        config.theme = args.theme
    if args.basemap is not None:
        config.basemap = args.basemap
    if args.people_mode is not None:
        config.photo_people_mode = args.people_mode
    if args.auto_home:
        config.auto_detect_home_base = True
    if args.no_photos:
        config.show_photos = False
        config.gpu_photo_ranking = False
    if args.gpu_rank:
        config.gpu_photo_ranking = True
    if args.no_gpu_rank:
        config.gpu_photo_ranking = False

    # Allow --output to be either a target folder or an explicit .mp4 path
    target_output: Path | None = args.output
    if target_output is not None and (target_output.is_dir() or target_output.suffix.lower() != ".mp4"):
        target_output = target_output.expanduser().resolve() / config.output_video_path.name

    # Stage 1: Ingest, cluster, geocode, route & select highlights
    if not args.skip_fetch:
        trip_data = run_stage1(
            config,
            dry_run=args.dry_run,
            preview_photos=(args.preview_photos or args.pick_photos),
            itinerary_path=args.itinerary,
            export_itinerary_path=args.export_itinerary,
            title_override=(args.title.strip() if args.title is not None else None),
        )
        if not trip_data.get("stops"):
            print("No travel stops detected; aborting render.")
            return 1

    if args.pick_photos:
        from core.photo_picker import run_photo_picker

        run_photo_picker(config, itinerary_path=args.itinerary or (config.data_dir / "itinerary.json"))
        return 0

    if args.dry_run or args.preview_photos:
        print("[Dry Run] Completed Stage 1 clustering. Skipping video rendering.")
        return 0

    if args.preview:
        run_preview_server(config)
        return 0

    # Stage 2 & 3: Render MP4 to local output folder (default behavior — no Immich upload unless --upload)
    if args.remote_gpu:
        import subprocess

        remote_script = PROJECT_ROOT / "remote_render.sh"
        extra_args = [
            "--year", str(config.year),
            "--theme", config.theme,
            "--units", config.units,
            "--basemap", config.basemap,
        ]
        if args.resolution:
            extra_args.extend(["--resolution", args.resolution])
        if args.fps is not None:
            extra_args.extend(["--fps", str(args.fps)])
        if args.duration is not None:
            extra_args.extend(["--duration", str(args.duration)])
        if args.outro is not None:
            extra_args.extend(["--outro", str(args.outro)])
        if not config.show_photos:
            extra_args.append("--no-photos")
        if args.lossless_frames:
            extra_args.append("--lossless-frames")

        subprocess.run([str(remote_script), *extra_args], check=True)
        mp4_path = config.output_video_path
        if target_output is not None and target_output != mp4_path:
            import shutil

            target_output.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(mp4_path, target_output)
            mp4_path = target_output
    else:
        mp4_path = render_video(
            config=config,
            output_path=target_output,
            lossless_frames=args.lossless_frames,
            save_snapshots_dir=args.save_snapshots,
            workers=args.workers,
        )

    print(f"[Done] Output video saved to: {mp4_path}")

    if args.upload:
        upload_video_to_immich(mp4_path, config)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
