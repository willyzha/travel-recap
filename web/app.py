"""FastAPI server for Travel Recap (shared by Container Web App and Desktop pywebview App)."""

from __future__ import annotations

import asyncio
import json
import os
import platform
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from core import __version__
from core.clustering import (
    _finalize_trip_dict,
    enrich_road_routes,
    run_stage1,
    search_cities_offline,
    upload_video_to_immich,
)
from core.config import Config, DEFAULT_HOME_BASES, HomeBase, IS_FROZEN, PROJECT_ROOT, RENDERER_DIR
from core.models import haversine_km
from core.providers.immich import ImmichClient
from core.render_video import ffmpeg_supports_encoder, render_video, resolve_ffmpeg_binary
from web.jobs import JobManager, JobState

WEB_DIR = PROJECT_ROOT / "web"
STATIC_DIR = WEB_DIR / "static"

JOBS_ROOT_ENV = os.getenv("RECAP_JOBS_DIR", "").strip()
job_manager = JobManager(Path(JOBS_ROOT_ENV) if JOBS_ROOT_ENV else None)

# Strictly in-memory Immich session store (never written to disk)
_SESSIONS: Dict[str, Dict[str, Any]] = {}

# In-memory desktop lifecycle tracker (prevents Edge/Chrome single-instance handoff from killing localhost server)
DESKTOP_LIFECYCLE: Dict[str, Any] = {
    "seen_client": False,
    "last_heartbeat": 0.0,
    "shutdown_requested_at": 0.0,
}


def _is_desktop_mode() -> bool:
    return os.getenv("DESKTOP_MODE", "0").strip().lower() in {"1", "true", "yes"}


def _default_output_dir() -> str:
    env_dir = os.getenv("DEFAULT_OUTPUT_DIR", "").strip()
    if env_dir:
        return str(Path(env_dir).expanduser().resolve())
    for cand in (Path.home() / "Videos", Path.home() / "Movies", Path.home() / "Desktop", PROJECT_ROOT / "output"):
        if cand.exists():
            return str(cand)
    return str(PROJECT_ROOT / "output")


def _nvenc_available() -> bool:
    try:
        ff = resolve_ffmpeg_binary()
        return ffmpeg_supports_encoder(ff, "h264_nvenc")
    except Exception:
        return False


# ---------- Pydantic Request Models ----------
class ImmichAuthRequest(BaseModel):
    immich_url: str = Field(..., min_length=4)
    email: Optional[str] = None
    password: Optional[str] = None
    api_key: Optional[str] = None


class ScanRequest(BaseModel):
    source: str = Field("local", pattern="^(local|immich|demo)$")
    local_folder: Optional[str] = None
    session_id: Optional[str] = None
    year: int = Field(2026, ge=1990, le=2100)
    title: Optional[str] = None
    subtitle: str = "Willy"
    theme: str = Field("editorial", pattern="^(editorial|apple)$")
    units: str = Field("km", pattern="^(km|mi)$")
    show_photos: bool = True
    people_mode: str = Field("any", pattern="^(any|me|no_people)$")
    auto_detect_home_base: bool = True
    home_base_name: Optional[str] = None
    home_base_lat: Optional[float] = None
    home_base_lon: Optional[float] = None
    include_partners: bool = False
    start_from_home_base: bool = True
    min_cluster_photos: int = Field(3, ge=1, le=50)
    min_trip_distance_km: float = Field(0.0, ge=0.0, le=1000.0)


class StopEdit(BaseModel):
    index: int
    label: str
    transport_mode: Optional[str] = None
    skip_photo: bool = False
    deleted: bool = False


class ItineraryUpdateRequest(BaseModel):
    title: Optional[str] = None
    subtitle: Optional[str] = None
    units: Optional[str] = Field(None, pattern="^(km|mi)$")
    theme: Optional[str] = Field(None, pattern="^(editorial|apple)$")
    show_photos: Optional[bool] = None
    stops: List[StopEdit]


class RenderRequest(BaseModel):
    theme: str = Field("editorial", pattern="^(editorial|apple)$")
    units: str = Field("km", pattern="^(km|mi)$")
    show_photos: bool = True
    resolution: str = Field("1080x1920", pattern=r"^\d+x\d+$")
    fps: int = Field(60, ge=24, le=60)
    duration_sec: float = Field(40.0, ge=10.0, le=180.0)
    output_dir: Optional[str] = None
    use_nvenc: Optional[bool] = None


# ---------- FastAPI App ----------
app = FastAPI(title="Travel Recap", version=__version__)

# Expose bundled fonts so Web/Desktop UI shares the exact Playfair/DM Sans typography
fonts_dir = RENDERER_DIR / "vendor"
if fonts_dir.exists():
    app.mount("/vendor", StaticFiles(directory=str(fonts_dir)), name="vendor")


@app.get("/", response_class=HTMLResponse)
def index_page() -> HTMLResponse:
    if _is_desktop_mode():
        DESKTOP_LIFECYCLE["seen_client"] = True
        DESKTOP_LIFECYCLE["last_heartbeat"] = time.time()
        DESKTOP_LIFECYCLE["shutdown_requested_at"] = 0.0
    html_path = STATIC_DIR / "index.html"
    if not html_path.exists():
        raise HTTPException(status_code=500, detail="Missing web/static/index.html")
    return HTMLResponse(html_path.read_text(encoding="utf-8"))


@app.get("/api/capabilities")
def get_capabilities() -> Dict[str, Any]:
    return {
        "version": __version__,
        "desktop_mode": _is_desktop_mode(),
        "default_immich_url": os.getenv("IMMICH_URL", "").strip(),
        "default_output_dir": _default_output_dir(),
        "default_home_base": {
            "name": DEFAULT_HOME_BASES[0].name,
            "lat": DEFAULT_HOME_BASES[0].lat,
            "lon": DEFAULT_HOME_BASES[0].lon,
        },
        "nvenc_available": _nvenc_available(),
    }


@app.get("/api/cities")
def search_cities(q: str = Query(..., min_length=2)) -> Dict[str, Any]:
    return {"cities": search_cities_offline(q, limit=8)}


@app.post("/api/auth/immich")
def auth_immich(req: ImmichAuthRequest) -> Dict[str, Any]:
    url = req.immich_url.strip().rstrip("/")
    try:
        if req.api_key and req.api_key.strip():
            client = ImmichClient(base_url=url, api_key=req.api_key.strip())
            me = client.verify_credentials()
            sess_data = {
                "immich_url": url,
                "api_key": req.api_key.strip(),
                "bearer_token": "",
                "key_id": "",
                "user_name": str(me.get("name") or me.get("email") or "Immich User"),
                "created_at": time.time(),
            }
        elif req.email and req.password:
            res = ImmichClient.login_and_mint_scoped_key(url, req.email.strip(), req.password, allow_upload=True)
            sess_data = {
                "immich_url": url,
                "api_key": res["api_key"],
                "bearer_token": res["bearer_token"],
                "key_id": res["key_id"],
                "user_name": res["user_name"],
                "created_at": time.time(),
            }
        else:
            raise HTTPException(status_code=400, detail="Provide either email+password or an Immich API key.")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    sid = uuid.uuid4().hex
    _SESSIONS[sid] = sess_data
    return {
        "session_id": sid,
        "user_name": sess_data["user_name"],
        "immich_url": url,
        "scoped_key": bool(sess_data["key_id"]),
    }


@app.post("/api/auth/logout")
def logout_immich(session_id: str = Query(...)) -> Dict[str, Any]:
    sess = _SESSIONS.pop(session_id, None)
    if sess and sess.get("key_id") and sess.get("api_key"):
        try:
            ImmichClient(base_url=sess["immich_url"], api_key=sess["api_key"]).revoke_temp_key(sess["key_id"])
        except Exception:
            pass
    return {"ok": True}


@app.post("/api/scan")
def scan_photos(req: ScanRequest) -> Dict[str, Any]:
    job = job_manager.create_job(session_id=req.session_id)
    job_manager.update(job.job_id, status="scanning", stage="scan", message="Starting scan...", progress=0.05)

    immich_url = ""
    immich_api_key = ""
    immich_bearer = ""
    if req.source == "immich":
        sess = _SESSIONS.get(req.session_id or "")
        if not sess:
            raise HTTPException(status_code=401, detail="Not signed in to Immich. Sign in first.")
        immich_url = sess["immich_url"]
        immich_api_key = sess["api_key"]
        immich_bearer = sess["bearer_token"]
    elif req.source == "local":
        if not req.local_folder or not Path(req.local_folder).expanduser().is_dir():
            raise HTTPException(status_code=400, detail="Please select a valid local photo folder.")

    home_bases = list(DEFAULT_HOME_BASES)
    if req.home_base_name and req.home_base_lat is not None and req.home_base_lon is not None:
        home_bases = [HomeBase(name=req.home_base_name, lat=req.home_base_lat, lon=req.home_base_lon, radius_km=35.0)]

    cfg = Config(
        source=req.source,
        local_folder=Path(req.local_folder).expanduser().resolve() if req.local_folder else None,
        immich_url=immich_url or "http://localhost:2283",
        immich_api_key=immich_api_key,
        immich_bearer_token=immich_bearer,
        year=req.year,
        title_text=(req.title.strip() if req.title else f"{req.year} Travel Recap"),
        subtitle_text=req.subtitle.strip(),
        include_partners=req.include_partners,
        theme=req.theme,
        units=req.units,
        show_photos=req.show_photos,
        photo_people_mode=req.people_mode,
        home_bases=home_bases,
        auto_detect_home_base=req.auto_detect_home_base,
        start_from_home_base=req.start_from_home_base,
        min_cluster_photos=req.min_cluster_photos,
        min_trip_distance_km=req.min_trip_distance_km,
        gpu_photo_ranking=False,
        work_dir=job.work_dir,
    )
    job.config = cfg

    try:
        def _cb(msg: str, frac: float) -> None:
            job_manager.update(job.job_id, status="scanning", stage="scan", message=msg, progress=frac)

        trip_data = run_stage1(cfg, dry_run=False, progress_cb=_cb)
        job.trip_data = trip_data
        job_manager.update(job.job_id, status="ready", stage="ready", message="Itinerary ready", progress=1.0)
        return {"job_id": job.job_id, "trip_data": trip_data}
    except Exception as exc:
        job_manager.update(job.job_id, status="error", stage="error", message=str(exc), error=str(exc))
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.put("/api/jobs/{job_id}/itinerary")
def update_itinerary(job_id: str, req: ItineraryUpdateRequest) -> Dict[str, Any]:
    job = job_manager.get_job(job_id)
    if not job or not job.trip_data or not job.config:
        raise HTTPException(status_code=404, detail="Job not found")

    cfg = job.config
    if req.title is not None:
        cfg.title_text = req.title.strip()
    if req.subtitle is not None:
        cfg.subtitle_text = req.subtitle.strip()
    if req.units is not None:
        cfg.units = req.units
    if req.theme is not None:
        cfg.theme = req.theme
    if req.show_photos is not None:
        cfg.show_photos = req.show_photos

    old_by_idx = {int(s["index"]): s for s in (job.trip_data.get("stops") or [])}
    new_stops: List[Dict[str, Any]] = []

    for edit in req.stops:
        if edit.deleted:
            continue
        base = old_by_idx.get(edit.index)
        if not base:
            continue
        st = dict(base)
        st["index"] = len(new_stops)
        st["label"] = edit.label.strip() or st["label"]
        st["city"] = st["label"].split(",")[0].strip()
        if st["index"] == 0:
            st["distance_from_prev_km"] = 0.0
            st["transport_mode"] = None
            st["route_coords"] = None
        else:
            prev = new_stops[-1]
            st["distance_from_prev_km"] = round(
                haversine_km(prev["lat"], prev["lon"], st["lat"], st["lon"]), 1
            )
            mode = (edit.transport_mode or st.get("transport_mode") or "flight").lower()
            if mode in {"road", "roadtrip", "drive"}:
                st["transport_mode"] = "drive"
            elif mode in {"train", "rail", "hsr"}:
                st["transport_mode"] = "train"
            else:
                st["transport_mode"] = "flight"
        st["skip_photo"] = bool(edit.skip_photo) or (not cfg.show_photos)
        if st["skip_photo"]:
            st["hero_photo_path"] = ""
        new_stops.append(st)

    updated = _finalize_trip_dict(
        title=cfg.title_text,
        subtitle=cfg.subtitle_text,
        year=cfg.year,
        config=cfg,
        stops=new_stops,
        home_bases=cfg.home_bases,
    )
    enrich_road_routes(updated, cfg)
    cfg.trip_data_path.write_text(json.dumps(updated, indent=2), encoding="utf-8")
    job.trip_data = updated
    return {"job_id": job_id, "trip_data": updated}


@app.post("/api/jobs/{job_id}/render")
def start_render(job_id: str, req: RenderRequest) -> Dict[str, Any]:
    job = job_manager.get_job(job_id)
    if not job or not job.config or not job.trip_data:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.status in {"queued", "rendering"}:
        raise HTTPException(status_code=409, detail="Render already in progress for this job.")

    cfg = job.config
    w_str, h_str = req.resolution.split("x", 1)
    cfg.output_width = int(w_str)
    cfg.output_height = int(h_str)
    cfg.fps = req.fps
    cfg.duration_sec = req.duration_sec
    cfg.theme = req.theme
    cfg.units = req.units
    cfg.show_photos = req.show_photos
    if req.use_nvenc is not None:
        cfg.use_nvenc = req.use_nvenc
    else:
        cfg.use_nvenc = _nvenc_available()

    # Keep trip_data.json synchronized with latest units & show_photos toggle
    job.trip_data["units"] = cfg.units
    job.trip_data["show_photos"] = cfg.show_photos
    cfg.trip_data_path.write_text(json.dumps(job.trip_data, indent=2), encoding="utf-8")

    export_dir = Path(req.output_dir).expanduser().resolve() if req.output_dir else None

    def _do_render(j: JobState) -> None:
        assert j.config is not None
        job_manager.update(j.job_id, status="rendering", stage="render", message="Starting 3D globe renderer...", progress=0.04)

        def _on_frame(done: int, total: int) -> None:
            pct = 0.05 + 0.90 * (done / max(1, total))
            job_manager.update(
                j.job_id,
                status="rendering",
                stage="render",
                message=f"Rendering frames ({done:,} / {total:,})...",
                progress=pct,
            )

        # Keep single-process worker when frozen in PyInstaller desktop bundles to avoid spawning duplicate GUI processes
        render_workers = 1 if (j.config.use_nvenc or IS_FROZEN) else 0
        mp4 = render_video(config=j.config, workers=render_workers, progress_cb=_on_frame)
        j.output_path = mp4

        if export_dir is not None:
            export_dir.mkdir(parents=True, exist_ok=True)
            dest = export_dir / mp4.name
            shutil.copy2(mp4, dest)
            j.exported_path = dest

        job_manager.update(j.job_id, status="done", stage="done", message="Video ready!", progress=1.0)

    job_manager.submit_render(job_id, _do_render)
    return {"ok": True, "job": job.to_public_dict()}


@app.get("/api/jobs/{job_id}")
def get_job_status(job_id: str) -> Dict[str, Any]:
    job = job_manager.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job.to_public_dict()


@app.get("/api/jobs/{job_id}/events")
async def stream_job_events(job_id: str) -> StreamingResponse:
    job = job_manager.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    async def _gen():
        last_sent = ""
        while True:
            cur = job_manager.get_job(job_id)
            if not cur:
                break
            payload = json.dumps(cur.to_public_dict())
            if payload != last_sent:
                yield f"data: {payload}\n\n"
                last_sent = payload
            if cur.status in {"done", "error"}:
                break
            await asyncio.sleep(0.5)

    return StreamingResponse(_gen(), media_type="text/event-stream")


@app.get("/api/jobs/{job_id}/photos/{filename}")
def get_job_photo(job_id: str, filename: str) -> FileResponse:
    job = job_manager.get_job(job_id)
    if not job or not job.config:
        raise HTTPException(status_code=404, detail="Job not found")
    safe_name = Path(filename).name
    p = job.config.photos_dir / safe_name
    if not p.exists():
        raise HTTPException(status_code=404, detail="Thumbnail not found")
    return FileResponse(p, media_type="image/jpeg")


@app.get("/api/jobs/{job_id}/preview")
def preview_job_video(job_id: str) -> FileResponse:
    job = job_manager.get_job(job_id)
    if not job or not job.output_path or not job.output_path.exists():
        raise HTTPException(status_code=404, detail="Rendered video not found")
    return FileResponse(job.output_path, media_type="video/mp4")


@app.get("/api/jobs/{job_id}/download")
def download_job_video(job_id: str) -> FileResponse:
    job = job_manager.get_job(job_id)
    if not job or not job.output_path or not job.output_path.exists():
        raise HTTPException(status_code=404, detail="Rendered video not found")
    return FileResponse(
        job.output_path,
        media_type="video/mp4",
        filename=job.output_path.name,
    )


@app.post("/api/jobs/{job_id}/upload-immich")
def upload_job_to_immich(job_id: str) -> Dict[str, Any]:
    job = job_manager.get_job(job_id)
    if not job or not job.config or not job.output_path or not job.output_path.exists():
        raise HTTPException(status_code=404, detail="Rendered video not found")
    if job.config.source != "immich":
        raise HTTPException(status_code=400, detail="Job is not connected to an Immich session.")
    try:
        res = upload_video_to_immich(job.output_path, job.config)
        return {"ok": True, "asset_id": res.get("id"), "status": res.get("status", "created")}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


# ---------- Native Desktop OS Folder Dialogs (DESKTOP_MODE=1 only) ----------
class NativeOpenRequest(BaseModel):
    path: str


def _pick_folder_native(title: str = "Select Folder") -> Optional[str]:
    system = platform.system()
    if system == "Darwin":
        try:
            script = f'POSIX path of (choose folder with prompt "{title}")'
            res = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, check=False)
            out = res.stdout.strip()
            return out if (res.returncode == 0 and out) else None
        except Exception:
            return None

    # Windows & Linux: use built-in tkinter native OS folder picker (zero .NET/pythonnet dependencies)
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        try:
            root.attributes("-topmost", True)
        except Exception:
            pass
        chosen = filedialog.askdirectory(title=title)
        root.destroy()
        return str(chosen) if chosen else None
    except Exception:
        pass

    if system == "Linux" and shutil.which("zenity"):
        res = subprocess.run(["zenity", "--file-selection", "--directory", f"--title={title}"], capture_output=True, text=True, check=False)
        out = res.stdout.strip()
        return out if (res.returncode == 0 and out) else None

    return None


@app.post("/api/native/pick-folder")
def native_pick_folder(title: str = Query("Select Folder")) -> Dict[str, Any]:
    if not _is_desktop_mode():
        raise HTTPException(status_code=403, detail="Native folder dialogs are only available in Desktop mode.")
    chosen = _pick_folder_native(title=title)
    return {"path": chosen}


@app.post("/api/native/open-folder")
def native_open_folder(req: NativeOpenRequest) -> Dict[str, Any]:
    if not _is_desktop_mode():
        raise HTTPException(status_code=403, detail="Native file reveal is only available in Desktop mode.")
    target = Path(req.path).expanduser().resolve()
    if not target.exists():
        raise HTTPException(status_code=404, detail="Path does not exist.")
    folder = target.parent if target.is_file() else target
    system = platform.system()
    if system == "Darwin":
        subprocess.Popen(["open", "-R", str(target)] if target.is_file() else ["open", str(folder)])
    elif system == "Windows":
        subprocess.Popen(["explorer", f"/select,{target}"] if target.is_file() else ["explorer", str(folder)])
    else:
        subprocess.Popen(["xdg-open", str(folder)])
    return {"ok": True}


@app.post("/api/native/heartbeat")
def native_heartbeat() -> Dict[str, Any]:
    DESKTOP_LIFECYCLE["seen_client"] = True
    DESKTOP_LIFECYCLE["last_heartbeat"] = time.time()
    DESKTOP_LIFECYCLE["shutdown_requested_at"] = 0.0
    return {"ok": True}


@app.post("/api/native/shutdown")
def native_shutdown() -> Dict[str, Any]:
    DESKTOP_LIFECYCLE["shutdown_requested_at"] = time.time()
    return {"ok": True}
