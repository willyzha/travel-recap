"""Stage 3: Headless Playwright + FFmpeg 60 fps MP4 Video Renderer."""

from __future__ import annotations

import base64
import concurrent.futures
import functools
import http.server
import os
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, List, Optional, Tuple
from urllib.parse import urlencode

from playwright.sync_api import sync_playwright

from core.config import Config, PROJECT_ROOT, RENDERER_DIR, load_config


class _DualRootHandler(http.server.SimpleHTTPRequestHandler):
    """Serves /renderer/* from core/renderer and /data/* + /assets/* from the active job/workspace dir."""

    renderer_dir: Path = RENDERER_DIR

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def translate_path(self, path: str) -> str:
        clean = path.split("?", 1)[0].split("#", 1)[0]
        if clean == "/renderer" or clean.startswith("/renderer/"):
            rel = clean[len("/renderer/"):].lstrip("/") if clean.startswith("/renderer/") else ""
            return str((self.renderer_dir / rel).resolve())
        return super().translate_path(path)


class _LocalStaticServer:
    """Ephemeral localhost-only HTTP server serving renderer/, data/, and assets/."""

    def __init__(self, data_root: Path, renderer_dir: Path = RENDERER_DIR, port: int = 0) -> None:
        self.data_root = data_root
        self.renderer_dir = renderer_dir
        self.port = port
        self._httpd: Optional[socketserver.TCPServer] = None
        self._thread: Optional[threading.Thread] = None

    def __enter__(self) -> "_LocalStaticServer":
        r_dir = self.renderer_dir

        class BoundHandler(_DualRootHandler):
            renderer_dir = r_dir

        handler = functools.partial(BoundHandler, directory=str(self.data_root))
        socketserver.TCPServer.allow_reuse_address = True
        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", self.port), handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def resolve_ffmpeg_binary() -> str:
    """Prefer system ffmpeg (often compiled with NVENC), else fall back to bundled imageio-ffmpeg."""
    sys_ffmpeg = shutil.which("ffmpeg")
    if sys_ffmpeg:
        return sys_ffmpeg
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


def _popen_kwargs() -> dict:
    """Prevent flashing console windows on Windows when spawning FFmpeg from a windowed app."""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


@functools.lru_cache(maxsize=8)
def ffmpeg_supports_encoder(ffmpeg_bin: str, encoder: str) -> bool:
    """Verify FFmpeg both lists `encoder` and can actually initialize it on this hardware."""
    try:
        res = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            **_popen_kwargs(),
        )
        if encoder not in res.stdout:
            return False
        # Hardware encoders (e.g. h264_nvenc) are often compiled into static Windows FFmpeg binaries
        # even on PCs without an NVIDIA GPU or compatible driver. Probe with a real 1-frame encode.
        if "nvenc" in encoder:
            probe = subprocess.run(
                [
                    ffmpeg_bin,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=black:s=256x256:d=0.1",
                    "-frames:v",
                    "1",
                    "-c:v",
                    encoder,
                    "-preset",
                    "p5",
                    "-pix_fmt",
                    "yuv420p",
                    "-f",
                    "null",
                    "-",
                ],
                capture_output=True,
                text=True,
                timeout=12,
                check=False,
                **_popen_kwargs(),
            )
            return probe.returncode == 0
        return True
    except Exception:
        return False


def resolve_browser_launch_kwargs(use_gpu: bool = False) -> dict:
    """Build Playwright Chromium launch arguments with WebGL enabled across Linux/Windows/macOS."""
    args = [
        "--enable-webgl",
        "--ignore-gpu-blocklist",
        "--disable-dev-shm-usage",
        "--no-sandbox",
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "--disable-backgrounding-occluded-windows",
    ]

    if use_gpu:
        if sys.platform == "win32":
            args.extend(["--use-gl=angle", "--use-angle=d3d11", "--enable-gpu-rasterization"])
        elif sys.platform == "darwin":
            args.extend(["--use-gl=angle", "--use-angle=metal", "--enable-gpu-rasterization"])
        else:
            # gl-egl is required in headless NVIDIA Linux containers so Chromium uses the GPU
            args.extend(["--use-gl=angle", "--use-angle=gl-egl", "--enable-gpu-rasterization"])
    else:
        # Software WebGL via SwiftShader works reliably on headless Linux servers, VMs & desktop GPUs
        args.extend(["--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader"])

    launch_kwargs: dict = {"headless": True, "args": args}

    # Check if Playwright's bundled chromium exists; if not, fall back to system Chrome/Chromium/Edge
    for candidate in (
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    ):
        if candidate and Path(candidate).exists():
            launch_kwargs["_fallback_executable"] = candidate
            break

    return launch_kwargs


def build_ffmpeg_command(
    ffmpeg_bin: str,
    config: Config,
    output_path: Path,
    frame_format: str = "jpeg",
) -> Tuple[List[str], str]:
    """Construct the FFmpeg command to encode piped frames (+ optional audio) to MP4."""
    input_codec = "mjpeg" if frame_format == "jpeg" else "png"

    cmd: List[str] = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "image2pipe",
        "-framerate",
        str(config.fps),
        "-vcodec",
        input_codec,
        "-i",
        "-",
    ]

    has_audio = bool(config.audio_path and config.audio_path.exists())
    if config.audio_path and not has_audio:
        print(f"[Stage 3] Warning: AUDIO_PATH '{config.audio_path}' does not exist; rendering silent video.")

    if has_audio:
        cmd.extend(["-stream_loop", "-1", "-i", str(config.audio_path)])

    chosen_encoder = "libx264"
    if config.use_nvenc:
        if ffmpeg_supports_encoder(ffmpeg_bin, "h264_nvenc"):
            chosen_encoder = "h264_nvenc"
            cmd.extend(
                [
                    "-c:v",
                    "h264_nvenc",
                    "-preset",
                    "p5",
                    "-rc",
                    "vbr",
                    "-cq",
                    "24",
                    "-b:v",
                    "0",
                    "-maxrate",
                    "10M",
                    "-bufsize",
                    "20M",
                    "-profile:v",
                    "high",
                    "-level",
                    "4.2",
                    "-pix_fmt",
                    "yuv420p",
                ]
            )
        else:
            print(
                "[Stage 3] Warning: USE_NVENC=true requested, but FFmpeg does not report h264_nvenc. "
                "Falling back to CPU libx264."
            )

    if chosen_encoder == "libx264":
        cmd.extend(
            [
                "-c:v",
                "libx264",
                "-preset",
                "medium",
                "-crf",
                "23",
                "-maxrate",
                "10M",
                "-bufsize",
                "20M",
                "-profile:v",
                "high",
                "-level",
                "4.2",
                "-pix_fmt",
                "yuv420p",
            ]
        )

    if has_audio:
        fade_dur = min(2.0, max(0.5, config.outro_sec * 0.5))
        fade_start = max(0.0, config.duration_sec - fade_dur)
        cmd.extend(
            [
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-af",
                f"afade=t=out:st={fade_start:.2f}:d={fade_dur:.2f}",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-shortest",
            ]
        )

    cmd.extend(["-movflags", "+faststart", str(output_path)])
    return cmd, chosen_encoder


def _capture_frame_bytes(cdp, cdp_params: dict, page, t_sec: float, frame_format: str) -> bytes:
    """Capture frame via CDP with retry + Playwright fallback for transient EGL surface blips."""
    last_err: Optional[Exception] = None
    for attempt in range(4):
        try:
            shot = cdp.send("Page.captureScreenshot", cdp_params)
            return base64.b64decode(shot["data"])
        except Exception as exc:
            last_err = exc
            time.sleep(0.08 * (attempt + 1))
            try:
                page.evaluate("([t, wait]) => window.setFrameTime(t, wait)", [t_sec, False])
            except Exception:
                pass
    # Final fallback to Playwright's high-level screenshot API
    try:
        if frame_format == "png":
            return page.screenshot(type="png")
        return page.screenshot(type="jpeg", quality=93)
    except Exception:
        raise last_err  # type: ignore[misc]


def _launch_chromium(pw, use_gpu: bool):
    kwargs = resolve_browser_launch_kwargs(use_gpu=use_gpu)
    fallback_exe = kwargs.pop("_fallback_executable", None)
    try:
        return pw.chromium.launch(**kwargs)
    except Exception as first_err:
        if fallback_exe:
            print(f"[Stage 3] Playwright Chromium not installed; using system browser: {fallback_exe}")
            kwargs["executable_path"] = fallback_exe
            return pw.chromium.launch(**kwargs)
        raise RuntimeError(
            "No Chromium browser found. Run `.venv/bin/playwright install chromium` or install google-chrome."
        ) from first_err


def _render_frame_chunk(
    chunk_idx: int,
    start_frame: int,
    end_frame: int,
    total_frames: int,
    scene_url: str,
    width: int,
    height: int,
    fps: int,
    duration_sec: float,
    use_nvenc: bool,
    ffmpeg_bin: str,
    frame_format: str,
    chunk_mp4: Path,
    snapshot_frames: List[int],
    snapshots_dir: Optional[Path],
) -> Tuple[int, int]:
    """Worker function: renders [start_frame, end_frame) in an isolated browser + FFmpeg pipe."""
    input_codec = "mjpeg" if frame_format == "jpeg" else "png"
    cmd: List[str] = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "image2pipe",
        "-framerate",
        str(fps),
        "-vcodec",
        input_codec,
        "-i",
        "-",
    ]

    if use_nvenc and ffmpeg_supports_encoder(ffmpeg_bin, "h264_nvenc"):
        cmd.extend(
            [
                "-c:v",
                "h264_nvenc",
                "-preset",
                "p5",
                "-rc",
                "vbr",
                "-cq",
                "24",
                "-b:v",
                "0",
                "-maxrate",
                "10M",
                "-bufsize",
                "20M",
                "-profile:v",
                "high",
                "-level",
                "4.2",
                "-pix_fmt",
                "yuv420p",
            ]
        )
    else:
        cmd.extend(
            [
                "-c:v",
                "libx264",
                "-preset",
                "medium",
                "-crf",
                "23",
                "-maxrate",
                "10M",
                "-bufsize",
                "20M",
                "-profile:v",
                "high",
                "-level",
                "4.2",
                "-pix_fmt",
                "yuv420p",
            ]
        )
    cmd.append(str(chunk_mp4))

    snap_set = set(snapshot_frames)
    chunk_count = end_frame - start_frame
    t0 = time.monotonic()

    with sync_playwright() as pw:
        browser = _launch_chromium(pw, use_gpu=use_nvenc)
        context = browser.new_context(
            viewport={"width": width, "height": height},
            device_scale_factor=1,
        )
        page = context.new_page()
        page.goto(scene_url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_function(
            "() => window.__REWIND_READY__ === true || window.__REWIND_ERROR__ !== null",
            timeout=60000,
        )
        init_err = page.evaluate("() => window.__REWIND_ERROR__")
        if init_err:
            browser.close()
            raise RuntimeError(f"[Worker {chunk_idx}] Renderer init failed:\n{init_err}")

        if chunk_idx == 0:
            webgl_info = page.evaluate(
                """() => {
                    const c = document.createElement('canvas');
                    const gl = c.getContext('webgl2') || c.getContext('webgl');
                    if (!gl) return 'NO_WEBGL';
                    const ext = gl.getExtension('WEBGL_debug_renderer_info');
                    return ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER);
                }"""
            )
            print(f"[Stage 3] WebGL Renderer: {webgl_info}", flush=True)

        # Pre-warm satellite tiles densely across this chunk's time range so every tile is cached in GPU VRAM
        chunk_t_start = start_frame / float(fps)
        chunk_t_end = (end_frame - 1) / float(fps)
        warmup_steps = max(10, min(24, int((chunk_t_end - chunk_t_start) * 3) + 4))
        for i in range(warmup_steps + 1):
            wt = chunk_t_start + (i / warmup_steps) * max(0.0, chunk_t_end - chunk_t_start)
            page.evaluate("([t, wait]) => window.setFrameTime(t, wait)", [wt, True])

        cdp = context.new_cdp_session(page)
        cdp_params = (
            {"format": "png"}
            if frame_format == "png"
            else {"format": "jpeg", "quality": 93}
        )

        ff_proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE, **_popen_kwargs())
        assert ff_proc.stdin is not None
        pipe_err: Optional[Exception] = None
        try:
            for offset, frame_idx in enumerate(range(start_frame, end_frame)):
                t_sec = frame_idx / float(fps)
                # Always ensure tiles are loaded (instant ~1 rAF when cached; pauses briefly only if a new tile is in flight)
                page.evaluate("([t, wait]) => window.setFrameTime(t, wait)", [t_sec, True])

                if offset % 30 == 0 and page.evaluate("() => Boolean(window.__WEBGL_LOST__)"):
                    raise RuntimeError(f"[Worker {chunk_idx}] WebGL context lost at frame {frame_idx}!")

                frame_bytes = _capture_frame_bytes(cdp, cdp_params, page, t_sec, frame_format)

                if frame_idx in snap_set and snapshots_dir:
                    ext = "png" if frame_format == "png" else "jpg"
                    (snapshots_dir / f"frame_{frame_idx:05d}.{ext}").write_bytes(frame_bytes)

                try:
                    ff_proc.stdin.write(frame_bytes)
                except (BrokenPipeError, OSError) as exc:
                    pipe_err = exc
                    break

                done_n = offset + 1
                if done_n % max(1, fps) == 0 or done_n == chunk_count:
                    elapsed = time.monotonic() - t0
                    rate = done_n / max(0.01, elapsed)
                    pct = done_n / chunk_count * 100.0
                    print(
                        f"[Worker {chunk_idx}] {done_n}/{chunk_count} frames ({pct:5.1f}%) | "
                        f"{rate:4.2f} f/s",
                        flush=True,
                    )
        finally:
            try:
                ff_proc.stdin.close()
            except OSError:
                pass
            stderr_out = ff_proc.stderr.read().decode("utf-8", errors="replace") if ff_proc.stderr else ""
            ret = ff_proc.wait()
            browser.close()

        if ret != 0 or pipe_err is not None:
            detail = stderr_out.strip() or str(pipe_err or "unknown pipe error")
            raise RuntimeError(f"[Worker {chunk_idx}] FFmpeg exited with {ret}:\n{detail}")

    return chunk_idx, chunk_count


def _concat_chunks(
    ffmpeg_bin: str,
    chunk_files: List[Path],
    config: Config,
    output_path: Path,
) -> None:
    """Losslessly concatenate rendered MP4 chunks and optionally mix background audio."""
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as tf:
        concat_list = Path(tf.name)
        for p in chunk_files:
            escaped = p.resolve().as_posix().replace("'", "'\\''")
            tf.write(f"file '{escaped}'\n")

    try:
        cmd: List[str] = [
            ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_list),
        ]

        has_audio = bool(config.audio_path and config.audio_path.exists())
        if config.audio_path and not has_audio:
            print(f"[Stage 3] Warning: AUDIO_PATH '{config.audio_path}' does not exist; rendering silent video.")

        if has_audio:
            fade_dur = min(2.0, max(0.5, config.outro_sec * 0.5))
            fade_start = max(0.0, config.duration_sec - fade_dur)
            cmd.extend(
                [
                    "-stream_loop",
                    "-1",
                    "-i",
                    str(config.audio_path),
                    "-map",
                    "0:v:0",
                    "-map",
                    "1:a:0",
                    "-c:v",
                    "copy",
                    "-af",
                    f"afade=t=out:st={fade_start:.2f}:d={fade_dur:.2f}",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "192k",
                    "-shortest",
                ]
            )
        else:
            cmd.extend(["-c:v", "copy"])

        cmd.extend(["-movflags", "+faststart", str(output_path)])
        res = subprocess.run(cmd, capture_output=True, text=True, check=False, **_popen_kwargs())
        if res.returncode != 0:
            raise RuntimeError(f"FFmpeg concat failed ({res.returncode}):\n{res.stderr}")
    finally:
        concat_list.unlink(missing_ok=True)


def render_video(
    config: Config,
    output_path: Optional[Path] = None,
    lossless_frames: bool = False,
    save_snapshots_dir: Optional[Path] = None,
    workers: int = 0,
    progress_cb: Optional[Callable[[int, int], None]] = None,
) -> Path:
    """Render the MapLibre 3D globe scene frame-by-frame into a smooth MP4 via Playwright + FFmpeg."""
    config.ensure_dirs()
    if not config.trip_data_path.exists():
        raise FileNotFoundError(
            f"Missing {config.trip_data_path}. Run Stage 1 first (or pass --demo)."
        )

    target_mp4 = output_path or config.output_video_path
    target_mp4.parent.mkdir(parents=True, exist_ok=True)
    if save_snapshots_dir:
        save_snapshots_dir.mkdir(parents=True, exist_ok=True)

    ffmpeg_bin = resolve_ffmpeg_binary()
    frame_format = "png" if lossless_frames else "jpeg"
    total_frames = max(1, int(round(config.duration_sec * config.fps)))

    if workers <= 0:
        if config.use_nvenc or total_frames < 240:
            effective_workers = 1
        else:
            cpu_n = os.cpu_count() or 2
            effective_workers = min(4, max(1, cpu_n // 3))
    else:
        effective_workers = max(1, min(workers, total_frames))

    query = urlencode(
        {
            "capture": "1",
            "duration": f"{config.duration_sec:.3f}",
            "intro": f"{config.intro_sec:.3f}",
            "outro": f"{config.outro_sec:.3f}",
            "theme": config.theme,
            "units": config.units,
            "data": "/data/trip_data.json",
        }
    )

    serve_root = config.work_dir or PROJECT_ROOT

    encoder_label = "h264_nvenc" if (config.use_nvenc and ffmpeg_supports_encoder(ffmpeg_bin, "h264_nvenc")) else "libx264"
    print(
        f"[Stage 3] Rendering {total_frames} frames ({config.duration_sec:.1f}s @ {config.fps} fps, "
        f"{config.output_width}x{config.output_height}, theme={config.theme}, units={config.units}, encoder={encoder_label}, workers={effective_workers})...",
        flush=True,
    )

    t_start = time.monotonic()

    # On GPU (Quadro P1000 4 GB VRAM), Chromium's EGL compositor gradually accumulates VRAM
    # across consecutive CDP Page.captureScreenshot calls. Recycling the browser sequentially
    # every ~400 frames keeps VRAM safely around ~1.1 GB / 4.0 GB and prevents WebGL OOM/white frames.
    gpu_chunk_size = 400
    use_sequential_gpu_chunks = config.use_nvenc and effective_workers == 1 and total_frames > gpu_chunk_size

    if effective_workers > 1 or use_sequential_gpu_chunks:
        snapshot_frames = (
            [
                int(total_frames * 0.04),
                int(total_frames * 0.30),
                int(total_frames * 0.65),
                int(total_frames * 0.95),
            ]
            if save_snapshots_dir
            else []
        )

        with _LocalStaticServer(serve_root, RENDERER_DIR) as server, tempfile.TemporaryDirectory(
            prefix="rewind_chunks_"
        ) as tmp_dir_str:
            scene_url = f"{server.base_url}/renderer/index.html?{query}"
            tmp_dir = Path(tmp_dir_str)
            chunk_files: List[Path] = []

            if use_sequential_gpu_chunks:
                num_chunks = (total_frames + gpu_chunk_size - 1) // gpu_chunk_size
                print(
                    f"[Stage 3] Using {num_chunks} sequential GPU chunks ({gpu_chunk_size} frames each) "
                    f"to keep Quadro VRAM low and prevent WebGL context loss.",
                    flush=True,
                )
                for idx in range(num_chunks):
                    s_f = idx * gpu_chunk_size
                    e_f = min(total_frames, s_f + gpu_chunk_size)
                    chunk_mp4 = tmp_dir / f"chunk_{idx:02d}.mp4"
                    chunk_files.append(chunk_mp4)
                    _render_frame_chunk(
                        idx,
                        s_f,
                        e_f,
                        total_frames,
                        scene_url,
                        config.output_width,
                        config.output_height,
                        config.fps,
                        config.duration_sec,
                        config.use_nvenc,
                        ffmpeg_bin,
                        frame_format,
                        chunk_mp4,
                        snapshot_frames,
                        save_snapshots_dir,
                    )
                    if progress_cb:
                        progress_cb(e_f, total_frames)
            else:
                futures = []
                base = total_frames // effective_workers
                rem = total_frames % effective_workers
                cursor = 0

                with concurrent.futures.ProcessPoolExecutor(max_workers=effective_workers) as pool:
                    for idx in range(effective_workers):
                        length = base + (1 if idx < rem else 0)
                        s_f = cursor
                        e_f = cursor + length
                        cursor = e_f
                        chunk_mp4 = tmp_dir / f"chunk_{idx:02d}.mp4"
                        chunk_files.append(chunk_mp4)
                        futures.append(
                            pool.submit(
                                _render_frame_chunk,
                                idx,
                                s_f,
                                e_f,
                                total_frames,
                                scene_url,
                                config.output_width,
                                config.output_height,
                                config.fps,
                                config.duration_sec,
                                config.use_nvenc,
                                ffmpeg_bin,
                                frame_format,
                                chunk_mp4,
                                snapshot_frames,
                                save_snapshots_dir,
                            )
                        )

                    completed_frames = 0
                    for fut in concurrent.futures.as_completed(futures):
                        _, cnt = fut.result()
                        completed_frames += cnt
                        if progress_cb:
                            progress_cb(min(total_frames, completed_frames), total_frames)

            print("[Stage 3] Concatenating rendered chunks with FFmpeg...", flush=True)
            _concat_chunks(ffmpeg_bin, chunk_files, config, target_mp4)

        elapsed_total = time.monotonic() - t_start
        size_mb = target_mp4.stat().st_size / (1024 * 1024)
        print(f"[Stage 3] Done! Saved {target_mp4} ({size_mb:.2f} MB) in {elapsed_total:.1f}s.")
        return target_mp4

    ffmpeg_cmd, _ = build_ffmpeg_command(ffmpeg_bin, config, target_mp4, frame_format=frame_format)

    with _LocalStaticServer(serve_root, RENDERER_DIR) as server:
        scene_url = f"{server.base_url}/renderer/index.html?{query}"

        with sync_playwright() as pw:
            browser = _launch_chromium(pw, use_gpu=config.use_nvenc)
            context = browser.new_context(
                viewport={"width": config.output_width, "height": config.output_height},
                device_scale_factor=1,
            )
            page = context.new_page()

            console_errors: List[str] = []
            page.on(
                "console",
                lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
            )
            page.on("pageerror", lambda err: console_errors.append(str(err)))

            print(f"[Stage 3] Loading 3D globe scene at {scene_url}")
            page.goto(scene_url, wait_until="domcontentloaded", timeout=60000)

            # Log active WebGL renderer to confirm hardware GPU vs SwiftShader
            webgl_info = page.evaluate(
                """() => {
                    const c = document.createElement('canvas');
                    const gl = c.getContext('webgl2') || c.getContext('webgl');
                    if (!gl) return 'NO_WEBGL';
                    const ext = gl.getExtension('WEBGL_debug_renderer_info');
                    return ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER);
                }"""
            )
            print(f"[Stage 3] WebGL Renderer: {webgl_info}", flush=True)

            # Wait until MapLibre globe + trip_data.json + hero photos are ready
            page.wait_for_function(
                "() => window.__REWIND_READY__ === true || window.__REWIND_ERROR__ !== null",
                timeout=60000,
            )
            init_err = page.evaluate("() => window.__REWIND_ERROR__")
            if init_err:
                browser.close()
                raise RuntimeError(f"Renderer initialization failed:\n{init_err}")

            # Pre-warm satellite tiles across key timestamps so the 60 fps pass stays crisp & fast
            warmup_steps = min(24, max(8, int(config.duration_sec)))
            print(f"[Stage 3] Pre-warming satellite map tiles ({warmup_steps} keyframes)...")
            for i in range(warmup_steps + 1):
                wt = (i / warmup_steps) * config.duration_sec
                page.evaluate("([t, wait]) => window.setFrameTime(t, wait)", [wt, True])

            # Snapshot keyframes (intro, journey mid-flight, stop dwell + photo card, outro) if requested
            snapshot_frames = set()
            if save_snapshots_dir:
                snapshot_frames = {
                    int(total_frames * 0.05),
                    int(total_frames * 0.30),
                    int(total_frames * 0.52),
                    int(total_frames * 0.94),
                }

            # Direct CDP screenshot is significantly faster than Playwright's high-level page.screenshot()
            cdp = context.new_cdp_session(page)
            cdp_params = (
                {"format": "png"}
                if frame_format == "png"
                else {"format": "jpeg", "quality": 93}
            )

            # Start FFmpeg stdin pipe
            ff_proc = subprocess.Popen(
                ffmpeg_cmd,
                stdin=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **_popen_kwargs(),
            )
            assert ff_proc.stdin is not None
            pipe_err: Optional[Exception] = None

            try:
                for frame_idx in range(total_frames):
                    t_sec = frame_idx / float(config.fps)
                    page.evaluate("([t, wait]) => window.setFrameTime(t, wait)", [t_sec, True])

                    frame_bytes = _capture_frame_bytes(cdp, cdp_params, page, t_sec, frame_format)

                    if frame_idx in snapshot_frames and save_snapshots_dir:
                        ext = "png" if frame_format == "png" else "jpg"
                        (save_snapshots_dir / f"frame_{frame_idx:05d}.{ext}").write_bytes(frame_bytes)

                    try:
                        ff_proc.stdin.write(frame_bytes)
                    except (BrokenPipeError, OSError) as exc:
                        pipe_err = exc
                        break

                    if (frame_idx + 1) % max(1, config.fps) == 0 or frame_idx == total_frames - 1:
                        if progress_cb:
                            progress_cb(frame_idx + 1, total_frames)
                        elapsed = time.monotonic() - t_start
                        pct = (frame_idx + 1) / total_frames * 100.0
                        rate = (frame_idx + 1) / max(0.01, elapsed)
                        eta = (total_frames - (frame_idx + 1)) / max(0.01, rate)
                        print(
                            f"[Stage 3]   {frame_idx + 1}/{total_frames} frames ({pct:5.1f}%) | "
                            f"{rate:4.1f} frames/s | ETA {eta:5.1f}s",
                            flush=True,
                        )
            finally:
                try:
                    ff_proc.stdin.close()
                except OSError:
                    pass
                stderr_out = ff_proc.stderr.read().decode("utf-8", errors="replace") if ff_proc.stderr else ""
                ret = ff_proc.wait()
                browser.close()

            if ret != 0 or pipe_err is not None:
                detail = stderr_out.strip() or str(pipe_err or "unknown pipe error")
                raise RuntimeError(f"FFmpeg exited with code {ret}:\n{detail}")

            if console_errors:
                print(f"[Stage 3] Note: {len(console_errors)} browser console warnings/errors occurred.")

    elapsed_total = time.monotonic() - t_start
    size_mb = target_mp4.stat().st_size / (1024 * 1024)
    print(f"[Stage 3] Done! Saved {target_mp4} ({size_mb:.2f} MB) in {elapsed_total:.1f}s.")
    return target_mp4


def run_preview_server(config: Config, port: int = 8765) -> None:
    """Start a local HTTP server so you can preview the interactive 3D globe in a browser."""
    query = urlencode(
        {
            "duration": f"{config.duration_sec:.3f}",
            "intro": f"{config.intro_sec:.3f}",
            "outro": f"{config.outro_sec:.3f}",
            "theme": config.theme,
            "units": config.units,
            "data": "/data/trip_data.json",
        }
    )
    serve_root = config.work_dir or PROJECT_ROOT
    with _LocalStaticServer(serve_root, RENDERER_DIR, port=port) as server:
        url = f"{server.base_url}/renderer/index.html?{query}"
        print(f"[Preview] Open in browser: {url}")
        print("[Preview] Press Ctrl+C to stop.")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            print("\n[Preview] Stopped.")
            sys.exit(0)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Stage 3 standalone video renderer (no Immich dependencies).")
    parser.add_argument("--output", type=Path, default=None, help="Output MP4 path.")
    parser.add_argument("--resolution", type=str, default=None, help="Override WIDTHxHEIGHT.")
    parser.add_argument("--fps", type=int, default=None, help="Override FPS.")
    parser.add_argument("--duration", type=float, default=None, help="Override DURATION_SEC.")
    parser.add_argument("--intro", type=float, default=None, help="Override INTRO_SEC.")
    parser.add_argument("--outro", type=float, default=None, help="Override OUTRO_SEC.")
    parser.add_argument("--theme", choices=["editorial", "apple"], default=None, help="Visual style theme.")
    parser.add_argument("--units", choices=["km", "mi"], default=None, help="Distance units ('km' or 'mi').")
    parser.add_argument("--nvenc", action="store_true", help="Force GPU WebGL + h264_nvenc.")
    parser.add_argument("--workers", type=int, default=0, help="Render worker count (1 for GPU).")
    parser.add_argument("--lossless-frames", action="store_true", help="Pipe PNG frames instead of JPEG.")
    parser.add_argument("--save-snapshots", type=Path, default=None, help="Optional keyframe snapshot dir.")
    args = parser.parse_args()

    cfg = load_config()
    if args.resolution:
        w_str, h_str = args.resolution.lower().split("x", 1)
        cfg.output_width, cfg.output_height = int(w_str), int(h_str)
    if args.fps is not None:
        cfg.fps = args.fps
    if args.duration is not None:
        cfg.duration_sec = args.duration
    if args.intro is not None:
        cfg.intro_sec = args.intro
    if args.outro is not None:
        cfg.outro_sec = args.outro
    if args.theme is not None:
        cfg.theme = args.theme
    if args.units is not None:
        cfg.units = args.units
    if args.nvenc:
        cfg.use_nvenc = True

    render_video(
        config=cfg,
        output_path=args.output,
        lossless_frames=args.lossless_frames,
        save_snapshots_dir=args.save_snapshots,
        workers=args.workers,
    )
