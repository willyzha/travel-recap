"""Stage 3: Headless Playwright + FFmpeg 60 fps MP4 Video Renderer."""

from __future__ import annotations

import base64
import concurrent.futures
import contextlib
import ctypes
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


class RenderCancelledError(Exception):
    """Raised when a video render is aborted via cancel_event."""


def _popen_kwargs() -> dict:
    """Prevent flashing console windows on Windows when spawning FFmpeg from a windowed app."""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


@contextlib.contextmanager
def _prevent_system_sleep():
    """Keep Windows/macOS (including Windows 11 Modern Standby GPUs) awake while rendering."""
    if sys.platform == "win32":
        ES_CONTINUOUS = 0x80000000
        ES_SYSTEM_REQUIRED = 0x00000001
        ES_DISPLAY_REQUIRED = 0x00000002
        try:
            ctypes.windll.kernel32.SetThreadExecutionState(
                ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED
            )
        except Exception:
            pass
        try:
            yield
        finally:
            try:
                ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
            except Exception:
                pass
    elif sys.platform == "darwin" and shutil.which("caffeinate"):
        proc = None
        try:
            proc = subprocess.Popen(
                ["caffeinate", "-di", "-w", str(os.getpid())],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            proc = None
        try:
            yield
        finally:
            if proc is not None:
                try:
                    proc.terminate()
                except Exception:
                    pass
    else:
        yield


def _probe_encoder_args(ffmpeg_bin: str, enc_args: List[str]) -> bool:
    """Run a fast 1-frame null encode to prove an FFmpeg hardware encoder works on this GPU/driver."""
    try:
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
                *enc_args,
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
    except Exception:
        return False


@functools.lru_cache(maxsize=4)
def detect_best_hardware_encoder(ffmpeg_bin: str) -> Tuple[Optional[str], List[str]]:
    """Probe available hardware H.264 encoders in priority order and return (name, ffmpeg_args)."""
    try:
        res = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            **_popen_kwargs(),
        )
        listed = res.stdout
    except Exception:
        return None, []

    candidates: List[Tuple[str, List[str]]] = [
        # Modern NVIDIA NVENC (Maxwell/Pascal/Turing/Ampere/Ada/Blackwell + recent drivers)
        (
            "h264_nvenc",
            [
                "-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "24",
                "-b:v", "0", "-maxrate", "10M", "-bufsize", "20M",
                "-profile:v", "high", "-level", "4.2",
            ],
        ),
        # Legacy NVIDIA NVENC preset fallback (older drivers / Kepler GTX 7xx on older FFmpeg)
        (
            "h264_nvenc",
            [
                "-c:v", "h264_nvenc", "-preset", "fast", "-rc", "vbr", "-cq", "24",
                "-b:v", "0", "-maxrate", "10M", "-bufsize", "20M",
                "-profile:v", "high", "-level", "4.2",
            ],
        ),
    ]
    if sys.platform == "darwin":
        candidates.append(
            (
                "h264_videotoolbox",
                [
                    "-c:v", "h264_videotoolbox", "-b:v", "8M", "-maxrate", "10M",
                    "-bufsize", "20M", "-profile:v", "high",
                ],
            )
        )
    if sys.platform == "win32":
        # Windows Media Foundation hardware H.264 — leverages Windows GPU drivers (NVIDIA/Intel/AMD)
        candidates.extend(
            [
                (
                    "h264_mf",
                    ["-c:v", "h264_mf", "-rate_control", "cbr", "-b:v", "8M", "-maxrate", "10M"],
                ),
                (
                    "h264_qsv",
                    ["-c:v", "h264_qsv", "-preset", "medium", "-global_quality", "23", "-maxrate", "10M"],
                ),
                (
                    "h264_amf",
                    ["-c:v", "h264_amf", "-quality", "balanced", "-rc", "cqp", "-qp_i", "23", "-qp_p", "23"],
                ),
            ]
        )

    for enc_name, enc_args in candidates:
        if enc_name in listed and _probe_encoder_args(ffmpeg_bin, enc_args):
            return enc_name, enc_args
    return None, []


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
        if encoder == "h264_nvenc":
            hw_name, _ = detect_best_hardware_encoder(ffmpeg_bin)
            return hw_name == "h264_nvenc"
        if any(tok in encoder for tok in ("nvenc", "qsv", "amf", "mf", "videotoolbox")):
            return _probe_encoder_args(ffmpeg_bin, ["-c:v", encoder])
        return True
    except Exception:
        return False


def resolve_effective_gpu_webgl(config: Config) -> bool:
    """Decide whether Chromium should use hardware GPU WebGL (D3D11/Metal/EGL) vs CPU SwiftShader."""
    if config.use_gpu_webgl is not None:
        return bool(config.use_gpu_webgl)
    # Windows (D3D11) and macOS (Metal) desktops have hardware GPUs even when FFmpeg uses libx264
    if sys.platform in {"win32", "darwin"}:
        return True
    return bool(config.use_nvenc)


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


def _resolve_video_encoder_args(ffmpeg_bin: str, use_hw: bool) -> Tuple[List[str], str]:
    """Choose best working hardware H.264 encoder when use_hw=True, else fast CPU libx264."""
    if use_hw:
        hw_name, hw_args = detect_best_hardware_encoder(ffmpeg_bin)
        if hw_name and hw_args:
            return [*hw_args, "-pix_fmt", "yuv420p"], hw_name
        print(
            "[Stage 3] Note: No compatible hardware H.264 encoder available on this driver; "
            "using CPU libx264 (3D globe WebGL still uses your GPU)."
        )
    return (
        [
            "-c:v",
            "libx264",
            "-preset",
            "fast",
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
        ],
        "libx264",
    )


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

    enc_args, chosen_encoder = _resolve_video_encoder_args(ffmpeg_bin, use_hw=config.use_nvenc)
    cmd.extend(enc_args)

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


def _launch_scene_page(pw, scene_url: str, width: int, height: int, use_gpu: bool):
    """Launch Chromium and load the MapLibre 3D globe scene, falling back to SwiftShader if GPU WebGL fails."""
    attempts = [True, False] if use_gpu else [False]
    last_err: Optional[Exception] = None
    for gpu_flag in attempts:
        browser = None
        try:
            browser = _launch_chromium(pw, use_gpu=gpu_flag)
            context = browser.new_context(
                viewport={"width": width, "height": height},
                device_scale_factor=1,
            )
            page = context.new_page()
            console_errors: List[str] = []
            page.on(
                "console",
                lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
            )
            page.on("pageerror", lambda err: console_errors.append(str(err)))

            page.goto(scene_url, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_function(
                "() => window.__REWIND_READY__ === true || window.__REWIND_ERROR__ !== null",
                timeout=60000,
            )
            init_err = page.evaluate("() => window.__REWIND_ERROR__")
            webgl_info = page.evaluate(
                """() => {
                    const c = document.createElement('canvas');
                    const gl = c.getContext('webgl2') || c.getContext('webgl');
                    if (!gl) return 'NO_WEBGL';
                    const ext = gl.getExtension('WEBGL_debug_renderer_info');
                    return ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER);
                }"""
            )
            if init_err or webgl_info == "NO_WEBGL":
                err_msg = init_err or "WebGL unavailable"
                browser.close()
                browser = None
                if gpu_flag:
                    print(f"[Stage 3] Hardware WebGL unavailable ({err_msg}); falling back to SwiftShader.", flush=True)
                    continue
                raise RuntimeError(f"Renderer init failed:\n{err_msg}")
            return browser, context, page, str(webgl_info), console_errors
        except Exception as exc:
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    pass
            last_err = exc
            if gpu_flag:
                print(f"[Stage 3] Hardware WebGL launch failed ({exc}); falling back to SwiftShader.", flush=True)
                continue
            raise
    raise last_err or RuntimeError("Failed to launch Chromium renderer.")


def _check_cancel(cancel_event: Optional[threading.Event]) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise RenderCancelledError("Render cancelled by user.")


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
    use_gpu_webgl: Optional[bool] = None,
    progress_cb: Optional[Callable[[int, int], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    on_renderer_info: Optional[Callable[[str, str], None]] = None,
) -> Tuple[int, int]:
    """Worker function: renders [start_frame, end_frame) in an isolated browser + FFmpeg pipe."""
    _check_cancel(cancel_event)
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
    enc_args, chosen_encoder = _resolve_video_encoder_args(ffmpeg_bin, use_hw=use_nvenc)
    cmd.extend(enc_args)
    cmd.append(str(chunk_mp4))

    snap_set = set(snapshot_frames)
    chunk_count = end_frame - start_frame
    t0 = time.monotonic()
    gpu_flag = use_nvenc if use_gpu_webgl is None else bool(use_gpu_webgl)

    with sync_playwright() as pw:
        browser, context, page, webgl_info, _ = _launch_scene_page(pw, scene_url, width, height, use_gpu=gpu_flag)
        if chunk_idx == 0:
            print(f"[Stage 3] WebGL Renderer: {webgl_info} | Video Encoder: {chosen_encoder}", flush=True)
            if on_renderer_info:
                on_renderer_info(webgl_info, chosen_encoder)

        # Pre-warm satellite tiles densely across this chunk's time range so every tile is cached in GPU VRAM
        chunk_t_start = start_frame / float(fps)
        chunk_t_end = (end_frame - 1) / float(fps)
        warmup_steps = max(10, min(24, int((chunk_t_end - chunk_t_start) * 3) + 4))
        try:
            for i in range(warmup_steps + 1):
                _check_cancel(cancel_event)
                wt = chunk_t_start + (i / warmup_steps) * max(0.0, chunk_t_end - chunk_t_start)
                page.evaluate("([t, wait]) => window.setFrameTime(t, wait)", [wt, True])
        except RenderCancelledError:
            browser.close()
            raise

        cdp = context.new_cdp_session(page)
        cdp_params = (
            {"format": "png"}
            if frame_format == "png"
            else {"format": "jpeg", "quality": 93}
        )

        ff_proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE, **_popen_kwargs())
        assert ff_proc.stdin is not None
        pipe_err: Optional[Exception] = None
        cancelled = False
        try:
            for offset, frame_idx in enumerate(range(start_frame, end_frame)):
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break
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
                    if progress_cb:
                        progress_cb(start_frame + done_n, total_frames)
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
            if cancelled:
                try:
                    ff_proc.terminate()
                except Exception:
                    pass
            stderr_out = ff_proc.stderr.read().decode("utf-8", errors="replace") if ff_proc.stderr else ""
            ret = ff_proc.wait()
            browser.close()

        if cancelled:
            chunk_mp4.unlink(missing_ok=True)
            raise RenderCancelledError("Render cancelled by user.")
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
    cancel_event: Optional[threading.Event] = None,
    on_renderer_info: Optional[Callable[[str, str], None]] = None,
) -> Path:
    """Render the MapLibre 3D globe scene frame-by-frame into a smooth MP4 via Playwright + FFmpeg."""
    _check_cancel(cancel_event)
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
    gpu_webgl = resolve_effective_gpu_webgl(config)

    if workers <= 0:
        if config.use_nvenc or gpu_webgl or total_frames < 240:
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
            "basemap": config.basemap,
            "data": "/data/trip_data.json",
        }
    )

    serve_root = config.work_dir or PROJECT_ROOT

    _, encoder_label = _resolve_video_encoder_args(ffmpeg_bin, use_hw=config.use_nvenc)
    print(
        f"[Stage 3] Rendering {total_frames} frames ({config.duration_sec:.1f}s @ {config.fps} fps, "
        f"{config.output_width}x{config.output_height}, theme={config.theme}, units={config.units}, "
        f"basemap={config.basemap}, gpu_webgl={gpu_webgl}, encoder={encoder_label}, workers={effective_workers})...",
        flush=True,
    )

    t_start = time.monotonic()

    # On discrete GPUs (2-4 GB VRAM like GTX 770 / Quadro P1000), Chromium's compositor accumulates
    # VRAM across consecutive CDP screenshots. Recycling the browser every ~400 frames keeps VRAM low.
    gpu_chunk_size = 400
    use_sequential_gpu_chunks = (config.use_nvenc or gpu_webgl) and effective_workers == 1 and total_frames > gpu_chunk_size

    with _prevent_system_sleep():
        return _render_video_inner(
            config=config,
            target_mp4=target_mp4,
            ffmpeg_bin=ffmpeg_bin,
            frame_format=frame_format,
            total_frames=total_frames,
            gpu_webgl=gpu_webgl,
            effective_workers=effective_workers,
            use_sequential_gpu_chunks=use_sequential_gpu_chunks,
            gpu_chunk_size=gpu_chunk_size,
            query=query,
            serve_root=serve_root,
            t_start=t_start,
            save_snapshots_dir=save_snapshots_dir,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
            on_renderer_info=on_renderer_info,
        )


def _render_video_inner(
    *,
    config: Config,
    target_mp4: Path,
    ffmpeg_bin: str,
    frame_format: str,
    total_frames: int,
    gpu_webgl: bool,
    effective_workers: int,
    use_sequential_gpu_chunks: bool,
    gpu_chunk_size: int,
    query: str,
    serve_root: Path,
    t_start: float,
    save_snapshots_dir: Optional[Path],
    progress_cb: Optional[Callable[[int, int], None]],
    cancel_event: Optional[threading.Event],
    on_renderer_info: Optional[Callable[[str, str], None]],
) -> Path:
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
                    f"to keep GPU VRAM low and prevent WebGL context loss.",
                    flush=True,
                )
                for idx in range(num_chunks):
                    _check_cancel(cancel_event)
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
                        use_gpu_webgl=gpu_webgl,
                        progress_cb=progress_cb,
                        cancel_event=cancel_event,
                        on_renderer_info=on_renderer_info,
                    )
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
                                gpu_webgl,
                            )
                        )

                    completed_frames = 0
                    for fut in concurrent.futures.as_completed(futures):
                        _check_cancel(cancel_event)
                        _, cnt = fut.result()
                        completed_frames += cnt
                        if progress_cb:
                            progress_cb(min(total_frames, completed_frames), total_frames)

            _check_cancel(cancel_event)
            print("[Stage 3] Concatenating rendered chunks with FFmpeg...", flush=True)
            _concat_chunks(ffmpeg_bin, chunk_files, config, target_mp4)

        elapsed_total = time.monotonic() - t_start
        size_mb = target_mp4.stat().st_size / (1024 * 1024)
        print(f"[Stage 3] Done! Saved {target_mp4} ({size_mb:.2f} MB) in {elapsed_total:.1f}s.")
        return target_mp4

    ffmpeg_cmd, chosen_enc = build_ffmpeg_command(ffmpeg_bin, config, target_mp4, frame_format=frame_format)

    with _LocalStaticServer(serve_root, RENDERER_DIR) as server:
        scene_url = f"{server.base_url}/renderer/index.html?{query}"

        with sync_playwright() as pw:
            print(f"[Stage 3] Loading 3D globe scene at {scene_url}")
            browser, context, page, webgl_info, console_errors = _launch_scene_page(
                pw, scene_url, config.output_width, config.output_height, use_gpu=gpu_webgl
            )
            print(f"[Stage 3] WebGL Renderer: {webgl_info} | Video Encoder: {chosen_enc}", flush=True)
            if on_renderer_info:
                on_renderer_info(webgl_info, chosen_enc)

            # Pre-warm satellite tiles across key timestamps so the 60 fps pass stays crisp & fast
            warmup_steps = min(24, max(8, int(config.duration_sec)))
            print(f"[Stage 3] Pre-warming satellite map tiles ({warmup_steps} keyframes)...")
            try:
                for i in range(warmup_steps + 1):
                    _check_cancel(cancel_event)
                    wt = (i / warmup_steps) * config.duration_sec
                    page.evaluate("([t, wait]) => window.setFrameTime(t, wait)", [wt, True])
            except RenderCancelledError:
                browser.close()
                raise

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
            cancelled = False

            try:
                for frame_idx in range(total_frames):
                    if cancel_event is not None and cancel_event.is_set():
                        cancelled = True
                        break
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
                if cancelled:
                    try:
                        ff_proc.terminate()
                    except Exception:
                        pass
                stderr_out = ff_proc.stderr.read().decode("utf-8", errors="replace") if ff_proc.stderr else ""
                ret = ff_proc.wait()
                browser.close()

            if cancelled:
                target_mp4.unlink(missing_ok=True)
                raise RenderCancelledError("Render cancelled by user.")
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
            "basemap": config.basemap,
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
    parser.add_argument("--basemap", choices=["esri", "physical", "sentinel", "sentinel_dark"], default=None, help="Earth color/style ('esri', 'physical', 'sentinel', or 'sentinel_dark').")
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
    if args.basemap is not None:
        cfg.basemap = args.basemap
    if args.nvenc:
        cfg.use_nvenc = True

    render_video(
        config=cfg,
        output_path=args.output,
        lossless_frames=args.lossless_frames,
        save_snapshots_dir=args.save_snapshots,
        workers=args.workers,
    )
