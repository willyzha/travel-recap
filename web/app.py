"""FastAPI server for Travel Recap (shared by Container Web App and Desktop pywebview App)."""

from __future__ import annotations

import asyncio
import base64
import copy
import io
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageOps
from pydantic import BaseModel, Field
import requests
from urllib.parse import urlparse

from core import __version__
from core.clustering import (
    _finalize_trip_dict,
    _fold_text,
    _has_non_ascii,
    _resolve_stop_coords,
    enrich_road_routes,
    qualifier_conflicts_with_coords,
    resolve_known_city_offline,
    reverse_geocode_known_city_offline,
    run_stage1,
    search_cities_offline,
    upload_video_to_immich,
)
from core.config import Config, DEFAULT_HOME_BASES, HomeBase, IS_FROZEN, PROJECT_ROOT, RENDERER_DIR
from core.models import haversine_km, parse_iso_timestamp
from core.providers.demo import DemoProvider
from core.providers.immich import ImmichClient, ImmichProvider, normalize_immich_url
from core.providers.local_folder import LocalFolderProvider
from core.render_video import (
    detect_best_hardware_encoder,
    render_video,
    resolve_ffmpeg_binary,
)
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
    "update_shutdown": False,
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


def _detected_hardware_encoder() -> Optional[str]:
    try:
        ff = resolve_ffmpeg_binary()
        enc_name, _ = detect_best_hardware_encoder(ff)
        return enc_name
    except Exception:
        return None


def _nvenc_available() -> bool:
    return _detected_hardware_encoder() is not None


# ---------- Pydantic Request Models ----------
class ImmichAuthRequest(BaseModel):
    immich_url: str = Field(..., min_length=4)
    email: Optional[str] = None
    password: Optional[str] = None
    api_key: Optional[str] = None


class SecondaryHomeBaseInput(BaseModel):
    name: str
    lat: float
    lon: float
    radius_km: Optional[float] = None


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
    person_name: Optional[str] = None
    auto_detect_home_base: bool = True
    home_base_name: Optional[str] = None
    home_base_lat: Optional[float] = None
    home_base_lon: Optional[float] = None
    home_base_radius_km: float = Field(55.0, ge=5.0, le=200.0)
    secondary_home_bases: List[SecondaryHomeBaseInput] = Field(default_factory=list)
    include_partners: bool = False
    start_from_home_base: bool = True
    skip_home_base_photos: bool = True
    cluster_distance_km: float = Field(75.0, ge=5.0, le=300.0)
    cluster_time_hours: float = Field(72.0, ge=6.0, le=336.0)
    min_cluster_photos: int = Field(8, ge=1, le=100)
    min_trip_distance_km: float = Field(200.0, ge=0.0, le=2000.0)
    flight_threshold_km: float = Field(500.0, ge=100.0, le=3000.0)


class StopEdit(BaseModel):
    uid: Optional[str] = None
    index: Optional[int] = None
    label: str = ""
    map_location: Optional[str] = None
    nickname: Optional[str] = None
    lat: Optional[float] = None
    lon: Optional[float] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    transport_mode: Optional[str] = None
    skip_photo: bool = False
    deleted: bool = False


class SummaryOverrides(BaseModel):
    total_km: Optional[float] = Field(None, ge=0.0)
    total_flights: Optional[int] = Field(None, ge=0)
    total_drives: Optional[int] = Field(None, ge=0)
    total_trains: Optional[int] = Field(None, ge=0)
    total_cruises: Optional[int] = Field(None, ge=0)
    unique_cities: Optional[int] = Field(None, ge=0)
    furthest_city: Optional[str] = None
    furthest_distance_km: Optional[float] = Field(None, ge=0.0)


class ItineraryUpdateRequest(BaseModel):
    title: Optional[str] = None
    subtitle: Optional[str] = None
    units: Optional[str] = Field(None, pattern="^(km|mi)$")
    theme: Optional[str] = Field(None, pattern="^(editorial|apple)$")
    show_photos: Optional[bool] = None
    stops: List[StopEdit]
    summary_overrides: Optional[SummaryOverrides] = None


class StopPhotoRequest(BaseModel):
    asset_id: Optional[str] = None
    skip_photo: bool = False
    upload_filename: Optional[str] = None
    upload_base64: Optional[str] = None


class RenderRequest(BaseModel):
    theme: str = Field("editorial", pattern="^(editorial|apple)$")
    units: str = Field("km", pattern="^(km|mi)$")
    basemap: str = Field("esri", pattern="^(esri|physical|sentinel|sentinel_dark)$")
    show_photos: bool = True
    resolution: str = Field("1080x1920", pattern=r"^\d+x\d+$")
    fps: int = Field(30, ge=10, le=60)
    duration_sec: float = Field(50.0, ge=10.0, le=180.0)
    outro_sec: Optional[float] = Field(None, ge=4.0, le=45.0)
    draft: bool = False
    output_dir: Optional[str] = None
    use_nvenc: Optional[bool] = None
    use_gpu_webgl: Optional[bool] = None


# ---------- FastAPI App ----------
app = FastAPI(title="Travel Recap", version=__version__)

# Expose bundled fonts & MapLibre 3D globe renderer for Live Interactive Preview
fonts_dir = RENDERER_DIR / "vendor"
if fonts_dir.exists():
    app.mount("/vendor", StaticFiles(directory=str(fonts_dir)), name="vendor")
if RENDERER_DIR.exists():
    app.mount("/renderer", StaticFiles(directory=str(RENDERER_DIR), html=True), name="renderer")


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


@app.get("/favicon.ico")
def favicon() -> FileResponse:
    ico = STATIC_DIR / "favicon.ico"
    if not ico.exists():
        raise HTTPException(status_code=404, detail="Favicon not found")
    return FileResponse(ico, media_type="image/x-icon")


@app.get("/logo.png")
def app_logo() -> FileResponse:
    png = STATIC_DIR / "logo.png"
    if not png.exists():
        raise HTTPException(status_code=404, detail="Logo not found")
    return FileResponse(png, media_type="image/png")


@app.get("/api/capabilities")
def get_capabilities() -> Dict[str, Any]:
    hw_enc = _detected_hardware_encoder()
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
        "nvenc_available": hw_enc is not None,
        "hardware_encoder": hw_enc,
        "gpu_webgl_default": sys.platform in {"win32", "darwin"} or hw_enc is not None,
    }


GITHUB_REPO = os.getenv("TRAVEL_RECAP_GITHUB_REPO", "willyzha/travel-recap").strip() or "willyzha/travel-recap"
_UPDATE_CACHE: Dict[str, Any] = {"fetched_at": 0.0, "payload": None}


def _parse_semver(tag: str) -> tuple[int, ...]:
    cleaned = re.sub(r"^v", "", (tag or "").strip(), flags=re.IGNORECASE)
    cleaned = cleaned.split("-", 1)[0].split("+", 1)[0]
    parts = [int(p) for p in re.findall(r"\d+", cleaned)]
    return tuple(parts) if parts else (0,)


def _select_platform_asset(assets: List[Dict[str, Any]], system_name: Optional[str] = None) -> Optional[Dict[str, Any]]:
    sys_name = (system_name or platform.system()).lower()
    by_name = [(str(a.get("name") or ""), a) for a in assets if a.get("browser_download_url")]
    if sys_name == "windows":
        prefs = ("-windows-", "setup.exe", ".exe", ".zip")
        for n, a in by_name:
            nl = n.lower()
            if "windows" in nl and nl.endswith("-setup.exe"):
                return a
        for n, a in by_name:
            nl = n.lower()
            if "windows" in nl and (nl.endswith(".exe") or nl.endswith(".zip")):
                return a
        _ = prefs
    elif sys_name == "darwin":
        for n, a in by_name:
            nl = n.lower()
            if "macos" in nl and nl.endswith(".dmg"):
                return a
        for n, a in by_name:
            nl = n.lower()
            if "macos" in nl or nl.endswith(".dmg"):
                return a
    else:
        for n, a in by_name:
            nl = n.lower()
            if "linux" in nl and nl.endswith(".tar.gz"):
                return a
    return None


@app.get("/api/update/check")
def check_for_updates(force: bool = Query(False)) -> Dict[str, Any]:
    now = time.time()
    if not force and _UPDATE_CACHE["payload"] is not None and (now - _UPDATE_CACHE["fetched_at"]) < 900:
        return dict(_UPDATE_CACHE["payload"])

    api_url = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
    fallback_url = f"https://github.com/{GITHUB_REPO}/releases/latest"
    try:
        resp = requests.get(
            api_url,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": f"TravelRecap/{__version__}",
            },
            timeout=5,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"GitHub API returned HTTP {resp.status_code}")
        data = resp.json()
        tag = str(data.get("tag_name") or "").strip()
        latest_ver = re.sub(r"^v", "", tag, flags=re.IGNORECASE)
        cur_tuple = _parse_semver(__version__)
        latest_tuple = _parse_semver(latest_ver)
        update_available = bool(latest_ver and latest_tuple > cur_tuple)
        asset = _select_platform_asset(data.get("assets") or [])
        payload = {
            "ok": True,
            "current_version": __version__,
            "latest_version": latest_ver or __version__,
            "tag_name": tag or f"v{__version__}",
            "update_available": update_available,
            "release_url": str(data.get("html_url") or fallback_url),
            "download_url": str(asset.get("browser_download_url")) if asset else str(data.get("html_url") or fallback_url),
            "asset_name": str(asset.get("name")) if asset else None,
            "published_at": data.get("published_at"),
            "release_notes": str(data.get("body") or "").strip()[:1200],
            "desktop_mode": _is_desktop_mode(),
        }
        _UPDATE_CACHE["fetched_at"] = now
        _UPDATE_CACHE["payload"] = payload
        return dict(payload)
    except Exception as exc:
        return {
            "ok": False,
            "current_version": __version__,
            "latest_version": __version__,
            "update_available": False,
            "release_url": fallback_url,
            "download_url": fallback_url,
            "asset_name": None,
            "desktop_mode": _is_desktop_mode(),
            "error": str(exc),
        }


class UpdateInstallRequest(BaseModel):
    download_url: str = Field(..., min_length=12)
    asset_name: Optional[str] = None


@app.post("/api/update/install")
def install_update_desktop(req: UpdateInstallRequest) -> Dict[str, Any]:
    """Download the verified GitHub Release installer/DMG/archive into ~/Downloads and open it."""
    if not _is_desktop_mode():
        raise HTTPException(status_code=403, detail="One-click update installer is only available in Desktop mode.")

    parsed = urlparse(req.download_url.strip())
    allowed_hosts = {"github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com"}
    if parsed.scheme != "https" or (parsed.hostname or "").lower() not in allowed_hosts:
        raise HTTPException(status_code=400, detail="Refusing download URL outside official GitHub Releases.")
    if (parsed.hostname or "").lower() == "github.com" and f"/{GITHUB_REPO}/releases/".lower() not in parsed.path.lower():
        raise HTTPException(status_code=400, detail=f"URL does not match official repository {GITHUB_REPO}.")

    downloads_dir = Path.home() / "Downloads"
    downloads_dir.mkdir(parents=True, exist_ok=True)
    raw_name = Path(req.asset_name or Path(parsed.path).name or "TravelRecap-update").name
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", raw_name)
    dest = downloads_dir / safe_name

    try:
        with requests.get(
            req.download_url.strip(),
            stream=True,
            timeout=120,
            headers={"User-Agent": f"TravelRecap/{__version__}"},
            allow_redirects=True,
        ) as r:
            r.raise_for_status()
            with open(dest, "wb") as fh:
                for chunk in r.iter_content(chunk_size=262144):
                    if chunk:
                        fh.write(chunk)
    except Exception as exc:
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=502, detail=f"Failed to download update: {exc}") from exc

    system = platform.system()
    launched = False
    closing_for_update = False
    action_msg = f"Downloaded {dest.name} to {downloads_dir}"
    try:
        if system == "Windows":
            if dest.suffix.lower() == ".exe":
                # Mark session for seamless auto-resume once the updated app launches
                st_upd = _read_ui_state()
                st_upd["auto_resume_after_update"] = True
                _write_ui_state(st_upd)
                subprocess.Popen([str(dest)])
                launched = True
                closing_for_update = True
                # Shut down this TravelRecap.exe instance promptly so Inno Setup can overwrite DLLs without lock errors
                DESKTOP_LIFECYCLE["update_shutdown"] = True
                DESKTOP_LIFECYCLE["shutdown_requested_at"] = time.time()
                action_msg = f"Launched installer {dest.name} — your progress is saved and will auto-resume after updating."
            else:
                subprocess.Popen(["explorer", f"/select,{dest}"])
                action_msg = f"Downloaded {dest.name} and opened in Explorer."
        elif system == "Darwin":
            if dest.suffix.lower() == ".dmg":
                st_upd = _read_ui_state()
                st_upd["auto_resume_after_update"] = True
                _write_ui_state(st_upd)
                subprocess.Popen(["open", str(dest)])
                launched = True
                action_msg = f"Opened {dest.name} — drag TravelRecap to Applications; your progress will auto-resume when reopened."
            else:
                subprocess.Popen(["open", "-R", str(dest)])
                action_msg = f"Downloaded {dest.name} and revealed in Finder."
        else:
            if shutil.which("xdg-open"):
                subprocess.Popen(["xdg-open", str(downloads_dir)])
            action_msg = f"Downloaded {dest.name} to {downloads_dir}. Extract to finish updating."
    except Exception as exc:
        action_msg = f"Downloaded to {dest}, but could not auto-open ({exc})."

    return {
        "ok": True,
        "path": str(dest),
        "launched": launched,
        "closing_for_update": closing_for_update,
        "message": action_msg,
    }


@app.get("/api/cities")
def search_cities(q: str = Query(..., min_length=2)) -> Dict[str, Any]:
    return {"cities": search_cities_offline(q, limit=8)}


# ---------- Persistent UI Settings & Session Resume ----------
_SECRET_FORM_KEYS = {"password", "immich_password", "api_key", "immich_apikey", "bearer_token", "token"}


def _ui_state_path() -> Path:
    return job_manager.jobs_root.parent / "ui_state.json"


def _read_ui_state() -> Dict[str, Any]:
    p = _ui_state_path()
    default_state = {
        "form": {},
        "last_job_id": None,
        "dismissed_job_id": None,
        "auto_resume_after_update": False,
    }
    if not p.exists():
        return default_state
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return default_state
        return {
            "form": dict(raw.get("form") or {}),
            "last_job_id": raw.get("last_job_id"),
            "dismissed_job_id": raw.get("dismissed_job_id"),
            "auto_resume_after_update": bool(raw.get("auto_resume_after_update", False)),
        }
    except Exception:
        return default_state


def _write_ui_state(data: Dict[str, Any]) -> None:
    try:
        p = _ui_state_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        clean_form = {
            k: v
            for k, v in (data.get("form") or {}).items()
            if k.lower() not in _SECRET_FORM_KEYS
        }
        payload = {
            "form": clean_form,
            "last_job_id": data.get("last_job_id"),
            "dismissed_job_id": data.get("dismissed_job_id"),
            "auto_resume_after_update": bool(data.get("auto_resume_after_update", False)),
            "saved_at": time.time(),
        }
        tmp = p.parent / ".ui_state.json.tmp"
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp, p)
    except Exception:
        pass


def _record_last_job(job_id: str) -> None:
    st = _read_ui_state()
    st["last_job_id"] = job_id
    if st.get("dismissed_job_id") == job_id:
        st["dismissed_job_id"] = None
    _write_ui_state(st)


def _ensure_job_provider(job: JobState) -> None:
    """Lazily rebuild the photo provider for a job resumed from disk."""
    if job.provider is not None or job.config is None:
        return
    cfg = job.config
    try:
        if cfg.source == "demo":
            job.provider = DemoProvider(year=cfg.year)
        elif cfg.source == "local" and cfg.local_folder and cfg.local_folder.is_dir():
            job.provider = LocalFolderProvider(cfg.local_folder)
        elif cfg.source == "immich":
            # Re-bind if user has an active Immich session for the same server URL
            target_url = normalize_immich_url(cfg.immich_url)
            for sess in _SESSIONS.values():
                if normalize_immich_url(sess.get("immich_url", "")) == target_url:
                    cfg.immich_api_key = sess.get("api_key", "")
                    cfg.immich_bearer_token = sess.get("bearer_token", "")
                    job.provider = ImmichProvider(
                        base_url=target_url,
                        api_key=cfg.immich_api_key,
                        bearer_token=cfg.immich_bearer_token,
                        include_partners=cfg.include_partners,
                        cache_path=cfg.data_dir / "immich_meta_cache.json",
                    )
                    break
    except Exception:
        pass


class UiStateRequest(BaseModel):
    form: Dict[str, Any] = Field(default_factory=dict)
    last_job_id: Optional[str] = None


@app.get("/api/state")
def get_saved_state() -> Dict[str, Any]:
    st = _read_ui_state()
    preferred = st.get("last_job_id")
    dismissed = st.get("dismissed_job_id")
    job = job_manager.get_latest_resumable_job(preferred_job_id=preferred)
    resumable: Optional[Dict[str, Any]] = None
    if job and job.job_id != dismissed and job.trip_data:
        td = job.trip_data
        resumable = {
            "job_id": job.job_id,
            "title": td.get("title") or (job.config.title_text if job.config else "Travel Recap"),
            "year": td.get("year") or (job.config.year if job.config else 2026),
            "source": job.config.source if job.config else "local",
            "stop_count": len(td.get("stops") or []),
            "status": job.status,
            "has_video": bool(job.output_path and job.output_path.exists()),
            "video_name": job.output_path.name if job.output_path else None,
            "exported_path": str(job.exported_path) if job.exported_path else None,
            "updated_at": job.updated_at,
        }
    return {
        "form": st.get("form") or {},
        "resumable_job": resumable,
        "auto_resume_after_update": bool(st.get("auto_resume_after_update", False) and resumable is not None),
    }


@app.put("/api/state")
def save_ui_state(req: UiStateRequest) -> Dict[str, Any]:
    st = _read_ui_state()
    st["form"] = req.form
    if req.last_job_id is not None:
        st["last_job_id"] = req.last_job_id
    _write_ui_state(st)
    return {"ok": True}


@app.post("/api/state/clear-resume")
def clear_resumable_state() -> Dict[str, Any]:
    st = _read_ui_state()
    job = job_manager.get_latest_resumable_job(preferred_job_id=st.get("last_job_id"))
    st["dismissed_job_id"] = job.job_id if job else st.get("last_job_id")
    st["last_job_id"] = None
    st["auto_resume_after_update"] = False
    _write_ui_state(st)
    return {"ok": True}


@app.get("/api/jobs/{job_id}/resume")
def resume_job(job_id: str) -> Dict[str, Any]:
    job = job_manager.get_job(job_id)
    if not job or not job.trip_data or not job.config:
        raise HTTPException(status_code=404, detail="Saved session not found.")
    _ensure_job_provider(job)
    _migrate_job_locations(job)
    st = _read_ui_state()
    st["last_job_id"] = job.job_id
    st["auto_resume_after_update"] = False
    if st.get("dismissed_job_id") == job.job_id:
        st["dismissed_job_id"] = None
    _write_ui_state(st)
    return {
        "job_id": job.job_id,
        "job": job.to_public_dict(),
        "trip_data": job.trip_data,
        "config": job_manager._serialize_config(job.config),
    }


@app.post("/api/auth/immich")
def auth_immich(req: ImmichAuthRequest) -> Dict[str, Any]:
    try:
        url = normalize_immich_url(req.immich_url)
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


def _prepare_scan_job(req: ScanRequest) -> JobState:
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

    home_bases = [
        HomeBase(
            name=DEFAULT_HOME_BASES[0].name,
            lat=DEFAULT_HOME_BASES[0].lat,
            lon=DEFAULT_HOME_BASES[0].lon,
            radius_km=req.home_base_radius_km,
        )
    ]
    if req.home_base_name and req.home_base_lat is not None and req.home_base_lon is not None:
        home_bases = [
            HomeBase(
                name=req.home_base_name,
                lat=req.home_base_lat,
                lon=req.home_base_lon,
                radius_km=req.home_base_radius_km,
            )
        ]

    secondary_bases = [
        HomeBase(
            name=sb.name,
            lat=sb.lat,
            lon=sb.lon,
            radius_km=sb.radius_km if sb.radius_km is not None else req.home_base_radius_km,
        )
        for sb in req.secondary_home_bases
    ]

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
        person_name=(req.person_name or req.subtitle or "").strip(),
        home_bases=home_bases,
        secondary_home_bases=secondary_bases,
        auto_detect_home_base=req.auto_detect_home_base,
        home_base_radius_km=req.home_base_radius_km,
        start_from_home_base=req.start_from_home_base,
        skip_home_base_photos=req.skip_home_base_photos,
        cluster_distance_km=req.cluster_distance_km,
        cluster_time_hours=req.cluster_time_hours,
        min_cluster_photos=req.min_cluster_photos,
        min_trip_distance_km=req.min_trip_distance_km,
        flight_threshold_km=req.flight_threshold_km,
        gpu_photo_ranking=False,
        work_dir=job.work_dir,
    )
    job.config = cfg
    return job


def _execute_scan_job(job: JobState) -> Dict[str, Any]:
    assert job.config is not None

    def _cb(msg: str, frac: float) -> None:
        job_manager.update(job.job_id, status="scanning", stage="scan", message=msg, progress=frac)

    ctx: Dict[str, Any] = {}
    trip_data = run_stage1(job.config, dry_run=False, progress_cb=_cb, out_context=ctx)
    job.provider = ctx.get("provider")
    job.all_points = ctx.get("points") or []
    job.stop_candidates = {}
    for raw_s in (ctx.get("raw_stops") or []):
        uid = str(raw_s.get("uid") or "")
        if not uid:
            continue
        ordered: List[str] = []
        for aid in [raw_s.get("hero_photo_id"), *(raw_s.get("hero_candidates") or [])]:
            if aid and str(aid) not in ordered:
                ordered.append(str(aid))
        for sc in (raw_s.get("shortlist_candidates") or []):
            aid = str(sc.get("id") or "")
            if aid and aid not in ordered:
                ordered.append(aid)
        cluster_ids = [str(a) for a in (raw_s.get("cluster_asset_ids") or []) if a]
        if cluster_ids and len(ordered) < 24:
            step = max(1, len(cluster_ids) // 24)
            for aid in cluster_ids[::step]:
                if aid not in ordered:
                    ordered.append(aid)
                if len(ordered) >= 24:
                    break
        job.stop_candidates[uid] = ordered

    job.trip_data = trip_data
    job.original_trip_data = copy.deepcopy(trip_data)
    job_manager.update(job.job_id, status="ready", stage="ready", message="Itinerary ready", progress=1.0)
    job_manager.save_job(job)
    _record_last_job(job.job_id)
    return trip_data


@app.post("/api/scan")
def scan_photos(req: ScanRequest) -> Dict[str, Any]:
    job = _prepare_scan_job(req)
    try:
        trip_data = _execute_scan_job(job)
        return {"job_id": job.job_id, "trip_data": trip_data}
    except Exception as exc:
        job_manager.update(job.job_id, status="error", stage="error", message=str(exc), error=str(exc))
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/scan/start")
def start_scan_async(req: ScanRequest) -> Dict[str, Any]:
    """Start Stage 1 scan asynchronously so the UI can stream live SSE progress."""
    job = _prepare_scan_job(req)

    def _worker() -> None:
        try:
            _execute_scan_job(job)
        except Exception as exc:
            job_manager.update(job.job_id, status="error", stage="error", message=str(exc), error=str(exc))

    threading.Thread(target=_worker, name=f"recap-scan-{job.job_id}", daemon=True).start()
    return {"job_id": job.job_id, "job": job.to_public_dict()}


@app.get("/api/jobs/{job_id}/itinerary")
def get_itinerary(job_id: str) -> Dict[str, Any]:
    job = job_manager.get_job(job_id)
    if not job or not job.trip_data:
        raise HTTPException(status_code=404, detail="Itinerary not ready")
    _migrate_job_locations(job)
    return {"job_id": job_id, "trip_data": job.trip_data}


def _normalize_iso_date(raw: Optional[str], fallback: str) -> str:
    if not raw or not raw.strip():
        return fallback
    val = raw.strip()
    if "T" in val:
        return val
    return f"{val}T12:00:00Z"


def _match_nearby_photo_ids(
    job: JobState,
    lat: float,
    lon: float,
    start_iso: str,
    end_iso: str,
    limit: int = 24,
) -> List[str]:
    if not job.all_points:
        return []
    try:
        s_dt = parse_iso_timestamp(start_iso)
        e_dt = parse_iso_timestamp(end_iso)
    except Exception:
        return []
    for pad_days, rad_km in ((2, 95.0), (5, 140.0)):
        w0 = s_dt - timedelta(days=pad_days)
        w1 = e_dt + timedelta(days=pad_days)
        pts = [
            p for p in job.all_points
            if w0 <= p.timestamp <= w1 and haversine_km(lat, lon, p.lat, p.lon) <= rad_km
        ]
        if pts:
            imgs = [p for p in pts if getattr(p, "asset_type", "IMAGE") != "VIDEO"] or pts
            favs = [p.id for p in imgs if getattr(p, "is_favorite", False)]
            step = max(1, len(imgs) // limit)
            sampled = [p.id for p in imgs[::step]]
            merged: List[str] = []
            for aid in [*favs, *sampled]:
                if aid not in merged:
                    merged.append(aid)
                if len(merged) >= limit:
                    break
            return merged
    return []


def _export_stop_hero(job: JobState, stop: Dict[str, Any], asset_id: str) -> str:
    """Export a selected asset_id into job.config.photos_dir and return relative path."""
    assert job.config is not None
    job.config.photos_dir.mkdir(parents=True, exist_ok=True)
    safe_uid = re.sub(r"[^a-zA-Z0-9_-]", "", str(stop.get("uid") or stop.get("index") or "s"))[:12]
    safe_aid = re.sub(r"[^a-zA-Z0-9_-]", "", str(asset_id))[:24]
    filename = f"pick_{safe_uid}_{safe_aid}.jpg"
    dest = job.config.photos_dir / filename
    if not dest.exists():
        _ensure_job_provider(job)
        if job.provider is not None:
            job.provider.export_thumbnail(asset_id, dest, max_dim=1280)
        else:
            cand = job.config.candidates_dir / f"{asset_id}.jpg"
            if cand.exists():
                shutil.copy2(cand, dest)
            else:
                raise HTTPException(status_code=400, detail="Photo provider unavailable — reconnect Immich or upload a custom photo.")
    return f"assets/photos/{filename}"


def _stop_matches_home_base(
    lat: float,
    lon: float,
    label: str,
    home_bases: List[HomeBase],
    *,
    require_name_match: bool = False,
) -> bool:
    """Return True if a stop's coordinates (and optionally city name) match a configured home base."""
    if not home_bases:
        return False
    city_norm = _fold_text(label.split(",")[0])
    for hb in home_bases:
        if haversine_km(lat, lon, hb.lat, hb.lon) > hb.radius_km:
            continue
        if not require_name_match:
            return True
        hb_city_norm = _fold_text(hb.name.split(",")[0])
        if city_norm == hb_city_norm or (
            city_norm
            and hb_city_norm
            and (city_norm == f"{hb_city_norm} city" or f"{city_norm} city" == hb_city_norm)
        ):
            return True
    return False


def _migrate_job_locations(job: JobState) -> bool:
    """Gracefully migrate saved stops whose map_location holds an alias/Chinese or invalid name.

    - Known aliases (e.g. '渥太华, Canada', '布鲁日, Belgium', '巴黎, France', '伦敦, England'):
      move the non-canonical name into `nickname`, normalize `map_location` to the canonical
      offline city, and if the saved pin is in a conflicting country (>150 km away), auto-snap
      the pin to the matched city and recalculate routes/distances.
    - Unrecognized names (e.g. '圣米歇尔山, France'):
      move the custom/Chinese name into `nickname`, set `map_location` to the actual offline city
      at the saved pin, and attach `location_warning` whenever the country/region conflicts (or
      when a non-ASCII name couldn't be verified) so the user can update the pin cleanly.
    """
    if not job.trip_data or not job.config:
        return False
    stops = job.trip_data.get("stops") or []
    if not stops:
        return False

    cfg = job.config
    changed = False
    coords_changed = False
    moved_indices: set[int] = set()

    for idx, st in enumerate(stops):
        raw_map_loc = str(st.get("map_location") or st.get("label") or "").strip()
        if not raw_map_loc:
            continue
        raw_nick = str(st.get("nickname") or "").strip()
        lat = float(st.get("lat") or 0.0)
        lon = float(st.get("lon") or 0.0)

        hit = resolve_known_city_offline(raw_map_loc, cfg)
        if hit is not None:
            has_conflict, _, _ = qualifier_conflicts_with_coords(raw_map_loc, lat, lon)
            dist_to_hit = haversine_km(lat, lon, hit["lat"], hit["lon"])
            needs_canonical = (
                hit["matched_via_alias"]
                or _has_non_ascii(raw_map_loc)
                or _fold_text(raw_map_loc) != _fold_text(hit["map_location"])
            )
            if has_conflict and dist_to_hit > 150.0:
                # Saved pin was stuck in the wrong country (e.g. '布鲁日, Belgium' at North America coords)
                if not raw_nick and needs_canonical:
                    st["nickname"] = raw_map_loc
                st["map_location"] = hit["map_location"]
                st["lat"] = round(hit["lat"], 5)
                st["lon"] = round(hit["lon"], 5)
                st["region"] = hit["region"]
                st["country_code"] = hit["country_code"]
                st["route_coords"] = None
                st["corridor_waypoints"] = []
                st.pop("location_warning", None)
                display_label = st.get("nickname") or st["map_location"]
                st["label"] = display_label
                st["city"] = display_label.split(",")[0].strip()
                moved_indices.add(idx)
                coords_changed = True
                changed = True
            elif needs_canonical or str(st.get("country_code") or "").upper() != hit["country_code"]:
                if not raw_nick and needs_canonical:
                    st["nickname"] = raw_map_loc
                st["map_location"] = hit["map_location"]
                st["region"] = hit["region"]
                st["country_code"] = hit["country_code"]
                display_label = st.get("nickname") or st["map_location"]
                st["label"] = display_label
                st["city"] = display_label.split(",")[0].strip()
                changed = True
            elif st.get("location_warning") and not has_conflict:
                # Already valid canonical map_location; check whether nickname itself still conflicts
                nick_conflict, _, _ = (
                    qualifier_conflicts_with_coords(raw_nick, lat, lon) if raw_nick else (False, "", "")
                )
                if not nick_conflict:
                    st.pop("location_warning", None)
                    changed = True
        else:
            # Unrecognized map_location (e.g. '圣米歇尔山, France' or custom landmark)
            pin = reverse_geocode_known_city_offline(lat, lon)
            has_conflict, bad_qual, pin_label = qualifier_conflicts_with_coords(raw_map_loc, lat, lon)
            if not raw_nick:
                st["nickname"] = raw_map_loc
            st["map_location"] = pin["map_location"]
            st["region"] = pin["region"]
            st["country_code"] = pin["country_code"]
            display_label = st.get("nickname") or st["map_location"]
            st["label"] = display_label
            st["city"] = display_label.split(",")[0].strip()
            if has_conflict:
                st["location_warning"] = (
                    f"Pin is currently in {pin_label}, which does not match \"{bad_qual}\" "
                    f"in \"{raw_map_loc}\". Choose a nearby city in {bad_qual} from the Map Location box above."
                )
            elif _has_non_ascii(raw_map_loc):
                st["location_warning"] = (
                    f"Moved \"{raw_map_loc}\" to Display Nickname and matched current pin to {pin_label}. "
                    "Verify this pin is right, or pick a nearby city above."
                )
            changed = True

    if not changed:
        return False

    if coords_changed:
        for i, st in enumerate(stops):
            st["index"] = i
            if i == 0:
                st["distance_from_prev_km"] = 0.0
                st["route_coords"] = None
                st["corridor_waypoints"] = []
            else:
                prev = stops[i - 1]
                st["distance_from_prev_km"] = round(
                    haversine_km(prev["lat"], prev["lon"], st["lat"], st["lon"]), 1
                )
                if i in moved_indices or (i - 1) in moved_indices:
                    st["route_coords"] = None
                    st["corridor_waypoints"] = []
        updated = _finalize_trip_dict(
            title=str(job.trip_data.get("title") or cfg.title_text),
            subtitle=str(job.trip_data.get("subtitle") or cfg.subtitle_text),
            year=int(job.trip_data.get("year") or cfg.year),
            config=cfg,
            stops=stops,
            home_bases=cfg.home_bases,
        )
        enrich_road_routes(updated, cfg)
        _apply_summary_overrides(updated, job.trip_data.get("summary_overrides"))
        job.trip_data = updated

    try:
        cfg.trip_data_path.write_text(json.dumps(job.trip_data, indent=2), encoding="utf-8")
        job.updated_at = time.time()
        job_manager.save_job(job)
    except Exception:
        pass
    return True


def _apply_summary_overrides(trip_data: Dict[str, Any], raw_overrides: Optional[Dict[str, Any]]) -> None:
    """Preserve auto-calculated summary and apply any user-supplied outro credit stat overrides."""
    base_summary = copy.deepcopy(trip_data.get("summary") or {})
    trip_data["auto_summary"] = copy.deepcopy(base_summary)

    cleaned: Dict[str, Any] = {}
    if isinstance(raw_overrides, dict):
        for k in ("total_flights", "total_drives", "total_trains", "total_cruises", "unique_cities"):
            v = raw_overrides.get(k)
            if v is not None:
                cleaned[k] = max(0, int(v))
        for k in ("total_km", "furthest_distance_km"):
            v = raw_overrides.get(k)
            if v is not None:
                cleaned[k] = max(0.0, float(v))
        fc = raw_overrides.get("furthest_city")
        if isinstance(fc, str) and fc.strip():
            cleaned["furthest_city"] = fc.strip()

    trip_data["summary_overrides"] = cleaned
    if not cleaned:
        return

    summary = trip_data.setdefault("summary", {})
    if "total_km" in cleaned:
        summary["total_km"] = int(round(cleaned["total_km"]))
    for k in ("total_flights", "total_drives", "total_trains", "total_cruises", "unique_cities"):
        if k in cleaned:
            summary[k] = cleaned[k]
    furthest = dict(summary.get("furthest_stop") or {"city": "N/A", "distance_km": 0})
    if "furthest_city" in cleaned:
        furthest["city"] = cleaned["furthest_city"]
    if "furthest_distance_km" in cleaned:
        furthest["distance_km"] = int(round(cleaned["furthest_distance_km"]))
    summary["furthest_stop"] = furthest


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

    old_stops = job.trip_data.get("stops") or []
    old_by_uid = {str(s.get("uid")): s for s in old_stops if s.get("uid")}
    old_by_idx = {int(s["index"]): s for s in old_stops}
    new_stops: List[Dict[str, Any]] = []
    moved_flags: List[bool] = []

    for edit in req.stops:
        if edit.deleted:
            continue

        base: Optional[Dict[str, Any]] = None
        if edit.uid and edit.uid in old_by_uid:
            base = old_by_uid[edit.uid]
        elif edit.index is not None and edit.index in old_by_idx:
            base = old_by_idx[edit.index]

        curr_moved = False
        explicit_mode_change = False
        was_home_base = False

        if base is not None:
            st = dict(base)
            st.setdefault("uid", uuid.uuid4().hex[:10])
            was_home_base = bool(base.get("is_home_base"))
            old_map_loc = str(base.get("map_location") or base.get("label") or "").strip()
            old_nick = str(base.get("nickname") or "").strip()

            if edit.map_location is not None:
                new_map_loc = edit.map_location.strip() or old_map_loc
            else:
                new_map_loc = edit.label.strip() or old_map_loc

            if edit.nickname is not None:
                new_nick = edit.nickname.strip()
            elif edit.map_location is not None:
                new_nick = old_nick
            else:
                # Legacy API caller only sent `label` -> clear old nickname if label changed
                new_nick = old_nick if _fold_text(new_map_loc) == _fold_text(old_map_loc) else ""

            map_loc_changed = _fold_text(new_map_loc) != _fold_text(old_map_loc)
            old_lat = float(base.get("lat") or 0.0)
            old_lon = float(base.get("lon") or 0.0)

            if edit.lat is not None and edit.lon is not None:
                res_lat, res_lon, _, region, cc = _resolve_stop_coords(new_map_loc, edit.lat, edit.lon, cfg)
                st["lat"] = round(res_lat, 5)
                st["lon"] = round(res_lon, 5)
                st["region"] = region
                st["country_code"] = cc
                st.pop("location_warning", None)
                if abs(st["lat"] - old_lat) > 1e-4 or abs(st["lon"] - old_lon) > 1e-4:
                    curr_moved = True
            elif map_loc_changed:
                hit = resolve_known_city_offline(new_map_loc, cfg)
                if hit is None:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"Map location '{new_map_loc}' was not found in the offline city database. "
                            "Pick a nearby city from the Map Location dropdown, and put custom or "
                            "Chinese landmark names in Display Nickname instead."
                        ),
                    )
                typed_map_loc = new_map_loc
                if hit["matched_via_alias"] or _has_non_ascii(typed_map_loc):
                    new_map_loc = hit["map_location"]
                    if not new_nick:
                        new_nick = typed_map_loc
                st["lat"] = round(hit["lat"], 5)
                st["lon"] = round(hit["lon"], 5)
                st["region"] = hit["region"]
                st["country_code"] = hit["country_code"]
                st.pop("location_warning", None)
                if abs(st["lat"] - old_lat) > 1e-4 or abs(st["lon"] - old_lon) > 1e-4:
                    curr_moved = True

            st["map_location"] = new_map_loc
            st["nickname"] = new_nick
            display_label = new_nick if new_nick else new_map_loc
            st["label"] = display_label
            st["city"] = display_label.split(",")[0].strip()

            if curr_moved:
                st["corridor_waypoints"] = []
                st["route_coords"] = None
                job.stop_candidates.pop(str(st["uid"]), None)

            if map_loc_changed:
                st["is_home_base"] = _stop_matches_home_base(
                    st["lat"], st["lon"], new_map_loc, cfg.home_bases, require_name_match=True
                )
            elif curr_moved:
                st["is_home_base"] = _stop_matches_home_base(
                    st["lat"], st["lon"], new_map_loc, cfg.home_bases, require_name_match=False
                )

            if edit.start_date:
                st["start_date"] = _normalize_iso_date(edit.start_date, st["start_date"])
                if not edit.end_date and st["start_date"][:10] > st["end_date"][:10]:
                    st["end_date"] = st["start_date"]
            if edit.end_date:
                st["end_date"] = _normalize_iso_date(edit.end_date, st["end_date"])

            explicit_mode_change = bool(
                edit.transport_mode
                and edit.transport_mode.strip().lower() != str(base.get("transport_mode") or "").strip().lower()
            )
        else:
            # Newly inserted manual stop
            map_loc = (edit.map_location or "").strip() or edit.label.strip()
            nick = (edit.nickname or "").strip()
            if not map_loc:
                continue
            if edit.lat is not None and edit.lon is not None:
                lat, lon, _, region, cc = _resolve_stop_coords(map_loc, edit.lat, edit.lon, cfg)
            else:
                hit = resolve_known_city_offline(map_loc, cfg)
                if hit is None:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"Map location '{map_loc}' was not found in the offline city database. "
                            "Pick a nearby city from the Map Location dropdown (or enter lat/lon), "
                            "and put custom or Chinese landmark names in Display Nickname."
                        ),
                    )
                if hit["matched_via_alias"] or _has_non_ascii(map_loc):
                    if not nick:
                        nick = map_loc
                    map_loc = hit["map_location"]
                lat, lon, region, cc = hit["lat"], hit["lon"], hit["region"], hit["country_code"]
            display_label = nick if nick else map_loc
            display_city = display_label.split(",")[0].strip()
            curr_moved = True
            explicit_mode_change = bool(edit.transport_mode and edit.transport_mode.strip().lower() != "auto")
            fallback_date = (
                new_stops[-1]["start_date"]
                if new_stops
                else f"{cfg.year}-06-15T12:00:00Z"
            )
            start_iso = _normalize_iso_date(edit.start_date, fallback_date)
            end_iso = _normalize_iso_date(edit.end_date, start_iso)
            new_uid = uuid.uuid4().hex[:10]
            matched_ids = _match_nearby_photo_ids(job, lat, lon, start_iso, end_iso)
            job.stop_candidates[new_uid] = matched_ids
            is_home = _stop_matches_home_base(lat, lon, map_loc, cfg.home_bases, require_name_match=True)
            st = {
                "uid": new_uid,
                "index": len(new_stops),
                "label": display_label,
                "map_location": map_loc,
                "nickname": nick,
                "city": display_city,
                "region": region,
                "country_code": cc,
                "lat": round(lat, 5),
                "lon": round(lon, 5),
                "start_date": start_iso,
                "end_date": end_iso,
                "photo_count": len(matched_ids),
                "is_home_base": is_home,
                "skip_photo": bool(edit.skip_photo),
                "hero_photo_id": matched_ids[0] if matched_ids else None,
                "hero_photo_favorite": False,
                "hero_photo_path": "",
                "hero_photo_reason": "matched" if matched_ids else "manual stop",
                "hero_candidates": matched_ids[:6],
                "distance_from_prev_km": 0.0,
                "transport_mode": None,
                "corridor_waypoints": [],
                "route_coords": None,
            }

        st["index"] = len(new_stops)
        prev_moved = moved_flags[-1] if moved_flags else False
        if st["index"] == 0:
            st["distance_from_prev_km"] = 0.0
            st["transport_mode"] = None
            st["route_coords"] = None
            st["corridor_waypoints"] = []
        else:
            prev = new_stops[-1]
            if prev_moved or curr_moved:
                st["corridor_waypoints"] = []
                st["route_coords"] = None
            dist = round(haversine_km(prev["lat"], prev["lon"], st["lat"], st["lon"]), 1)
            st["distance_from_prev_km"] = dist
            raw_mode = (edit.transport_mode or st.get("transport_mode") or "auto").strip().lower()
            if (prev_moved or curr_moved) and not explicit_mode_change and raw_mode in {"road", "roadtrip", "drive", "flight"}:
                st["transport_mode"] = "flight" if dist > cfg.flight_threshold_km else "drive"
            elif raw_mode in {"road", "roadtrip", "drive"}:
                st["transport_mode"] = "drive"
            elif raw_mode in {"train", "rail", "hsr"}:
                st["transport_mode"] = "train"
            elif raw_mode in {"cruise", "ship", "boat", "ferry", "sea"}:
                st["transport_mode"] = "cruise"
            elif raw_mode == "flight":
                st["transport_mode"] = "flight"
            else:
                st["transport_mode"] = "flight" if dist > cfg.flight_threshold_km else "drive"

        skip_photo = bool(edit.skip_photo) or (not cfg.show_photos)
        if (
            was_home_base
            and not st.get("is_home_base")
            and cfg.show_photos
            and st.get("hero_photo_reason") == "home base (skipped)"
        ):
            skip_photo = False
            st["hero_photo_reason"] = "matched"
        st["skip_photo"] = skip_photo
        if st["skip_photo"]:
            st["hero_photo_path"] = ""
        elif not st.get("hero_photo_path"):
            cand_id = st.get("hero_photo_id")
            if not cand_id:
                cands = job.stop_candidates.get(str(st["uid"])) or _match_nearby_photo_ids(
                    job, st["lat"], st["lon"], st["start_date"], st["end_date"]
                )
                if cands:
                    job.stop_candidates[str(st["uid"])] = cands
                    cand_id = cands[0]
            if cand_id:
                try:
                    st["hero_photo_id"] = cand_id
                    st["hero_photo_path"] = _export_stop_hero(job, st, str(cand_id))
                except Exception:
                    pass
        new_stops.append(st)
        moved_flags.append(curr_moved)

    updated = _finalize_trip_dict(
        title=cfg.title_text,
        subtitle=cfg.subtitle_text,
        year=cfg.year,
        config=cfg,
        stops=new_stops,
        home_bases=cfg.home_bases,
    )
    enrich_road_routes(updated, cfg)
    overrides_payload = (
        req.summary_overrides.model_dump()
        if req.summary_overrides is not None
        else job.trip_data.get("summary_overrides")
    )
    _apply_summary_overrides(updated, overrides_payload)
    cfg.trip_data_path.write_text(json.dumps(updated, indent=2), encoding="utf-8")
    job.trip_data = updated
    job.updated_at = time.time()
    job_manager.save_job(job)
    _record_last_job(job.job_id)
    return {"job_id": job_id, "trip_data": updated}


@app.post("/api/jobs/{job_id}/reset")
def reset_itinerary(job_id: str) -> Dict[str, Any]:
    job = job_manager.get_job(job_id)
    if not job or not job.original_trip_data or not job.config:
        raise HTTPException(status_code=404, detail="Job not found")
    restored = copy.deepcopy(job.original_trip_data)
    job.config.trip_data_path.write_text(json.dumps(restored, indent=2), encoding="utf-8")
    job.trip_data = restored
    job.updated_at = time.time()
    job_manager.save_job(job)
    return {"job_id": job_id, "trip_data": restored}


@app.get("/api/jobs/{job_id}/stops/{stop_index}/candidates")
def get_stop_candidates(job_id: str, stop_index: int) -> Dict[str, Any]:
    job = job_manager.get_job(job_id)
    if not job or not job.trip_data or not job.config:
        raise HTTPException(status_code=404, detail="Job not found")
    stops = job.trip_data.get("stops") or []
    if stop_index < 0 or stop_index >= len(stops):
        raise HTTPException(status_code=404, detail="Stop index out of range")
    stop = stops[stop_index]
    uid = str(stop.get("uid") or "")

    cand_ids = list(job.stop_candidates.get(uid) or [])
    if len(cand_ids) < 6:
        extra = _match_nearby_photo_ids(job, stop["lat"], stop["lon"], stop["start_date"], stop["end_date"], limit=18)
        for aid in extra:
            if aid not in cand_ids:
                cand_ids.append(aid)
        if uid:
            job.stop_candidates[uid] = cand_ids

    cur_id = str(stop.get("hero_photo_id") or "")
    if cur_id and not cur_id.startswith("custom-") and cur_id not in cand_ids:
        cand_ids.insert(0, cur_id)

    cand_ids = cand_ids[:18]
    cands_dir = job.config.candidates_dir
    cands_dir.mkdir(parents=True, exist_ok=True)

    missing = [aid for aid in cand_ids if not (cands_dir / f"{aid}.jpg").exists()]
    if missing:
        _ensure_job_provider(job)
    if missing and job.provider is not None:
        def _dl(aid: str) -> None:
            try:
                job.provider.export_thumbnail(aid, cands_dir / f"{aid}.jpg", max_dim=640)
            except Exception:
                pass

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(_dl, missing))

    items: List[Dict[str, Any]] = []
    for aid in cand_ids:
        fpath = cands_dir / f"{aid}.jpg"
        if fpath.exists():
            items.append(
                {
                    "id": aid,
                    "url": f"/api/jobs/{job_id}/candidates/{aid}.jpg",
                    "is_current": (aid == cur_id and not stop.get("skip_photo")),
                }
            )
    return {
        "stop_index": stop_index,
        "uid": uid,
        "label": stop["label"],
        "current_photo_id": cur_id or None,
        "skip_photo": bool(stop.get("skip_photo")),
        "candidates": items,
    }


@app.get("/api/jobs/{job_id}/candidates/{filename}")
def get_job_candidate_photo(job_id: str, filename: str) -> FileResponse:
    job = job_manager.get_job(job_id)
    if not job or not job.config:
        raise HTTPException(status_code=404, detail="Job not found")
    safe_name = Path(filename).name
    p = job.config.candidates_dir / safe_name
    if not p.exists():
        raise HTTPException(status_code=404, detail="Candidate thumbnail not found")
    return FileResponse(p, media_type="image/jpeg")


@app.post("/api/jobs/{job_id}/stops/{stop_index}/photo")
def set_stop_photo(job_id: str, stop_index: int, req: StopPhotoRequest) -> Dict[str, Any]:
    job = job_manager.get_job(job_id)
    if not job or not job.trip_data or not job.config:
        raise HTTPException(status_code=404, detail="Job not found")
    stops = job.trip_data.get("stops") or []
    if stop_index < 0 or stop_index >= len(stops):
        raise HTTPException(status_code=404, detail="Stop index out of range")
    stop = stops[stop_index]

    if req.skip_photo:
        stop["skip_photo"] = True
        stop["hero_photo_path"] = ""
        stop["hero_photo_reason"] = "skipped by user"
    elif req.upload_base64:
        raw_b64 = req.upload_base64.strip()
        if "," in raw_b64 and raw_b64.startswith("data:"):
            raw_b64 = raw_b64.split(",", 1)[1]
        try:
            img_bytes = base64.b64decode(raw_b64)
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid base64 image data.") from exc
        try:
            try:
                import pillow_heif  # type: ignore[import-not-found]
                pillow_heif.register_heif_opener()
            except Exception:
                pass
            with Image.open(io.BytesIO(img_bytes)) as im:
                im = ImageOps.exif_transpose(im).convert("RGB")
                im.thumbnail((1280, 1280), Image.Resampling.LANCZOS)
                job.config.photos_dir.mkdir(parents=True, exist_ok=True)
                tag = uuid.uuid4().hex[:8]
                filename = f"custom_{stop_index:02d}_{tag}.jpg"
                dest = job.config.photos_dir / filename
                im.save(dest, format="JPEG", quality=92)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Could not decode uploaded image: {exc}") from exc
        stop["skip_photo"] = False
        stop["hero_photo_id"] = f"custom-{tag}"
        stop["hero_photo_path"] = f"assets/photos/{filename}"
        stop["hero_photo_reason"] = f"uploaded ({Path(req.upload_filename or 'photo').name})"
    elif req.asset_id:
        rel_path = _export_stop_hero(job, stop, req.asset_id)
        stop["skip_photo"] = False
        stop["hero_photo_id"] = req.asset_id
        stop["hero_photo_path"] = rel_path
        stop["hero_photo_reason"] = "chosen by user"
    else:
        raise HTTPException(status_code=400, detail="Provide asset_id, upload_base64, or skip_photo=true.")

    job.config.trip_data_path.write_text(json.dumps(job.trip_data, indent=2), encoding="utf-8")
    job.updated_at = time.time()
    job_manager.save_job(job)
    return {"ok": True, "stop": stop, "trip_data": job.trip_data}


@app.post("/api/jobs/{job_id}/render")
def start_render(job_id: str, req: RenderRequest) -> Dict[str, Any]:
    job = job_manager.get_job(job_id)
    if not job or not job.config or not job.trip_data:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.status in {"queued", "rendering", "cancelling"}:
        raise HTTPException(status_code=409, detail="Render already in progress for this job.")

    cfg = job.config
    w_str, h_str = req.resolution.split("x", 1)
    req_w, req_h = int(w_str), int(h_str)
    is_draft = bool(req.draft)
    cfg.duration_sec = req.duration_sec
    cfg.intro_sec = 2.5
    if req.outro_sec is not None:
        cfg.outro_sec = min(req.outro_sec, max(4.0, round(req.duration_sec - cfg.intro_sec - 4.0, 1)))
    else:
        cfg.outro_sec = min(18.0, max(6.0, round(req.duration_sec * 0.36, 1)))
    if is_draft:
        # Fast Draft MP4: preserves exact final duration & pacing; reduces resolution (360p) & fps (12) for speed
        cfg.output_width, cfg.output_height = (360, 640) if req_h > req_w else (640, 360)
        cfg.fps = 12
    else:
        cfg.output_width = req_w
        cfg.output_height = req_h
        cfg.fps = req.fps
    cfg.theme = req.theme
    cfg.units = req.units
    cfg.basemap = req.basemap
    cfg.show_photos = req.show_photos
    if req.use_nvenc is not None:
        cfg.use_nvenc = req.use_nvenc
    else:
        cfg.use_nvenc = _nvenc_available()
    cfg.use_gpu_webgl = req.use_gpu_webgl

    # Keep trip_data.json synchronized with latest units & show_photos toggle
    job.trip_data["units"] = cfg.units
    job.trip_data["show_photos"] = cfg.show_photos
    cfg.trip_data_path.write_text(json.dumps(job.trip_data, indent=2), encoding="utf-8")

    # Save drafts as *-draft.mp4 without overwriting the user's final export folder automatically
    draft_output_path = (
        cfg.output_dir / f"{cfg.output_video_path.stem}-draft.mp4"
        if is_draft
        else None
    )
    export_dir = (
        Path(req.output_dir).expanduser().resolve()
        if (req.output_dir and not is_draft)
        else None
    )
    mode_label = f"Fast Draft ({cfg.resolution_str} · {cfg.fps} fps)" if is_draft else f"Full Video ({cfg.resolution_str} · {cfg.fps} fps)"

    def _do_render(j: JobState) -> None:
        assert j.config is not None
        job_manager.update(j.job_id, status="rendering", stage="render", message=f"Starting {mode_label}...", progress=0.04)

        def _on_info(webgl_name: str, enc_name: str) -> None:
            short_gl = webgl_name if len(webgl_name) <= 68 else (webgl_name[:65] + "...")
            j.renderer_summary = f"{mode_label} · WebGL: {short_gl} · Encoder: {enc_name}"
            if not j.cancel_event.is_set():
                job_manager.update(j.job_id, message=f"Pre-warming map tiles ({enc_name})...")

        def _on_frame(done: int, total: int) -> None:
            if j.cancel_event.is_set():
                return
            pct = 0.05 + 0.90 * (done / max(1, total))
            job_manager.update(
                j.job_id,
                status="rendering",
                stage="render",
                message=f"Rendering {mode_label} ({done:,} / {total:,} frames)...",
                progress=pct,
            )

        # Keep single-process worker when frozen in PyInstaller desktop bundles to avoid spawning duplicate GUI processes
        render_workers = 1 if (j.config.use_nvenc or j.config.use_gpu_webgl or IS_FROZEN) else 0
        mp4 = render_video(
            config=j.config,
            output_path=draft_output_path,
            workers=render_workers,
            progress_cb=_on_frame,
            cancel_event=j.cancel_event,
            on_renderer_info=_on_info,
        )
        j.output_path = mp4
        j.exported_path = None

        if export_dir is not None:
            export_dir.mkdir(parents=True, exist_ok=True)
            dest = export_dir / mp4.name
            shutil.copy2(mp4, dest)
            j.exported_path = dest

        done_msg = (
            f"Fast Draft ready ({cfg.resolution_str} · {cfg.fps} fps) — click Generate Full HD Video when ready!"
            if is_draft
            else "Video ready!"
        )
        job_manager.update(j.job_id, status="done", stage="done", message=done_msg, progress=1.0)
        job_manager.save_job(j)
        _record_last_job(j.job_id)

    job_manager.submit_render(job_id, _do_render)
    return {"ok": True, "job": job.to_public_dict()}


@app.post("/api/jobs/{job_id}/cancel")
def cancel_render(job_id: str) -> Dict[str, Any]:
    job = job_manager.cancel_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return {"ok": True, "job": job.to_public_dict()}


@app.get("/api/jobs/{job_id}")
def get_job_status(job_id: str) -> Dict[str, Any]:
    job = job_manager.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job.to_public_dict()


@app.get("/api/jobs/{job_id}/events")
async def stream_job_events(job_id: str, mode: str = Query("render")) -> StreamingResponse:
    job = job_manager.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    terminal = {"ready", "error"} if mode == "scan" else {"done", "error", "cancelled"}

    async def _gen():
        last_sent = ""
        last_ping = time.monotonic()
        while True:
            cur = job_manager.get_job(job_id)
            if not cur:
                break
            payload = json.dumps(cur.to_public_dict())
            now_m = time.monotonic()
            if payload != last_sent:
                yield f"data: {payload}\n\n"
                last_sent = payload
                last_ping = now_m
            elif now_m - last_ping >= 8.0:
                # Keepalive comment prevents idle SSE timeouts through reverse proxies / browsers
                yield ": keepalive\n\n"
                last_ping = now_m
            if cur.status in terminal:
                break
            await asyncio.sleep(0.35)

    return StreamingResponse(_gen(), media_type="text/event-stream")


@app.get("/api/jobs/{job_id}/trip-data.json")
def get_job_trip_data_json(job_id: str) -> Dict[str, Any]:
    job = job_manager.get_job(job_id)
    if not job or not job.trip_data:
        raise HTTPException(status_code=404, detail="Job not found")
    return job.trip_data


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
    if not DESKTOP_LIFECYCLE.get("update_shutdown"):
        DESKTOP_LIFECYCLE["shutdown_requested_at"] = 0.0
    return {"ok": True}


@app.post("/api/native/shutdown")
def native_shutdown() -> Dict[str, Any]:
    DESKTOP_LIFECYCLE["shutdown_requested_at"] = time.time()
    return {"ok": True}
