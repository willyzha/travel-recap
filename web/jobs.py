"""Isolated per-job workspace manager and serialized single-slot GPU/CPU render queue."""

from __future__ import annotations

import copy
import json
import os
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from core.config import Config, DEFAULT_HOME_BASES, HomeBase, PROJECT_ROOT
from core.render_video import RenderCancelledError


@dataclass
class JobState:
    job_id: str
    work_dir: Path
    status: str = "created"  # created | scanning | ready | queued | rendering | done | error
    stage: str = "idle"
    message: str = ""
    progress: float = 0.0
    error: Optional[str] = None
    config: Optional[Config] = None
    trip_data: Optional[Dict[str, Any]] = None
    original_trip_data: Optional[Dict[str, Any]] = None
    provider: Any = None
    all_points: List[Any] = field(default_factory=list)
    stop_candidates: Dict[str, List[str]] = field(default_factory=dict)
    output_path: Optional[Path] = None
    exported_path: Optional[Path] = None
    renderer_summary: str = ""
    cancel_event: threading.Event = field(default_factory=threading.Event)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    session_id: Optional[str] = None

    def to_public_dict(self) -> Dict[str, Any]:
        return {
            "job_id": self.job_id,
            "status": self.status,
            "stage": self.stage,
            "message": self.message,
            "progress": round(self.progress, 4),
            "error": self.error,
            "has_video": bool(self.output_path and self.output_path.exists()),
            "video_name": self.output_path.name if self.output_path else None,
            "exported_path": str(self.exported_path) if self.exported_path else None,
            "renderer_summary": self.renderer_summary,
            "updated_at": self.updated_at,
        }


class JobManager:
    """Manages isolated per-job workspaces, disk persistence for resume, and serialized rendering."""

    def __init__(self, jobs_root: Optional[Path] = None, ttl_seconds: int = 14 * 86400) -> None:
        self.jobs_root = (jobs_root or (PROJECT_ROOT / "data" / "web_jobs")).expanduser().resolve()
        self.jobs_root.mkdir(parents=True, exist_ok=True)
        self.ttl_seconds = ttl_seconds
        self._jobs: Dict[str, JobState] = {}
        self._lock = threading.Lock()
        # Single-slot render pool prevents multiple concurrent Chromium+NVENC jobs from OOMing GPU VRAM
        self._render_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="recap-render")
        self._load_persisted_jobs()

    @staticmethod
    def _serialize_config(cfg: Optional[Config]) -> Optional[Dict[str, Any]]:
        if cfg is None:
            return None
        # Strictly exclude secrets (immich_api_key, immich_bearer_token) from disk persistence
        return {
            "source": cfg.source,
            "local_folder": str(cfg.local_folder) if cfg.local_folder else None,
            "immich_url": cfg.immich_url,
            "year": cfg.year,
            "title_text": cfg.title_text,
            "subtitle_text": cfg.subtitle_text,
            "include_partners": cfg.include_partners,
            "output_width": cfg.output_width,
            "output_height": cfg.output_height,
            "fps": cfg.fps,
            "duration_sec": cfg.duration_sec,
            "intro_sec": cfg.intro_sec,
            "outro_sec": cfg.outro_sec,
            "use_nvenc": cfg.use_nvenc,
            "use_gpu_webgl": cfg.use_gpu_webgl,
            "home_bases": [
                {"name": hb.name, "lat": hb.lat, "lon": hb.lon, "radius_km": hb.radius_km}
                for hb in cfg.home_bases
            ],
            "secondary_home_bases": [
                {"name": hb.name, "lat": hb.lat, "lon": hb.lon, "radius_km": hb.radius_km}
                for hb in cfg.secondary_home_bases
            ],
            "auto_detect_home_base": cfg.auto_detect_home_base,
            "home_base_radius_km": cfg.home_base_radius_km,
            "cluster_distance_km": cfg.cluster_distance_km,
            "cluster_time_hours": cfg.cluster_time_hours,
            "min_cluster_photos": cfg.min_cluster_photos,
            "min_trip_distance_km": cfg.min_trip_distance_km,
            "start_from_home_base": cfg.start_from_home_base,
            "flight_threshold_km": cfg.flight_threshold_km,
            "photo_people_mode": cfg.photo_people_mode,
            "person_name": cfg.person_name,
            "theme": cfg.theme,
            "units": cfg.units,
            "basemap": cfg.basemap,
            "show_photos": cfg.show_photos,
            "skip_home_base_photos": cfg.skip_home_base_photos,
            "fetch_road_routes": cfg.fetch_road_routes,
        }

    @staticmethod
    def _deserialize_config(raw: Optional[Dict[str, Any]], work_dir: Path) -> Optional[Config]:
        if not isinstance(raw, dict):
            return None
        hbs = [
            HomeBase(
                name=str(h["name"]),
                lat=float(h["lat"]),
                lon=float(h["lon"]),
                radius_km=float(h.get("radius_km", 55.0)),
            )
            for h in (raw.get("home_bases") or [])
            if isinstance(h, dict) and "name" in h and "lat" in h and "lon" in h
        ] or list(DEFAULT_HOME_BASES)
        shbs = [
            HomeBase(
                name=str(h["name"]),
                lat=float(h["lat"]),
                lon=float(h["lon"]),
                radius_km=float(h.get("radius_km", 55.0)),
            )
            for h in (raw.get("secondary_home_bases") or [])
            if isinstance(h, dict) and "name" in h and "lat" in h and "lon" in h
        ]
        lf_raw = raw.get("local_folder")
        return Config(
            source=str(raw.get("source") or "local"),
            local_folder=Path(lf_raw) if lf_raw else None,
            immich_url=str(raw.get("immich_url") or "http://localhost:2283"),
            year=int(raw.get("year") or 2026),
            title_text=str(raw.get("title_text") or "2026 Travel Recap"),
            subtitle_text=str(raw.get("subtitle_text") or ""),
            include_partners=bool(raw.get("include_partners", False)),
            output_width=int(raw.get("output_width") or 1080),
            output_height=int(raw.get("output_height") or 1920),
            fps=int(raw.get("fps") or 30),
            duration_sec=float(raw.get("duration_sec") or 45.0),
            intro_sec=float(raw.get("intro_sec") or 2.5),
            outro_sec=float(raw.get("outro_sec") or 18.0),
            use_nvenc=bool(raw.get("use_nvenc", False)),
            use_gpu_webgl=raw.get("use_gpu_webgl"),
            home_bases=hbs,
            secondary_home_bases=shbs,
            auto_detect_home_base=bool(raw.get("auto_detect_home_base", False)),
            home_base_radius_km=float(raw.get("home_base_radius_km") or 55.0),
            cluster_distance_km=float(raw.get("cluster_distance_km") or 75.0),
            cluster_time_hours=float(raw.get("cluster_time_hours") or 72.0),
            min_cluster_photos=int(raw.get("min_cluster_photos") or 8),
            min_trip_distance_km=float(raw.get("min_trip_distance_km") or 200.0),
            start_from_home_base=bool(raw.get("start_from_home_base", True)),
            flight_threshold_km=float(raw.get("flight_threshold_km") or 500.0),
            photo_people_mode=str(raw.get("photo_people_mode") or "any"),
            person_name=str(raw.get("person_name") or ""),
            theme=str(raw.get("theme") or "editorial"),
            units=str(raw.get("units") or "km"),
            basemap=str(raw.get("basemap") or "sentinel"),
            show_photos=bool(raw.get("show_photos", True)),
            skip_home_base_photos=bool(raw.get("skip_home_base_photos", True)),
            fetch_road_routes=bool(raw.get("fetch_road_routes", True)),
            work_dir=work_dir,
        )

    def save_job(self, job: JobState) -> None:
        """Atomically persist job metadata & original itinerary snapshot to disk for resume."""
        try:
            job.work_dir.mkdir(parents=True, exist_ok=True)
            data_dir = job.work_dir / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            if job.trip_data is not None:
                td_path = data_dir / "trip_data.json"
                tmp_td = data_dir / ".trip_data.json.tmp"
                tmp_td.write_text(json.dumps(job.trip_data, indent=2), encoding="utf-8")
                os.replace(tmp_td, td_path)
            if job.original_trip_data is not None:
                orig_path = data_dir / "original_trip_data.json"
                if not orig_path.exists():
                    tmp_orig = data_dir / ".original_trip_data.json.tmp"
                    tmp_orig.write_text(json.dumps(job.original_trip_data, indent=2), encoding="utf-8")
                    os.replace(tmp_orig, orig_path)

            meta = {
                "job_id": job.job_id,
                "status": job.status,
                "stage": job.stage,
                "message": job.message,
                "progress": job.progress,
                "error": job.error,
                "renderer_summary": job.renderer_summary,
                "created_at": job.created_at,
                "updated_at": job.updated_at,
                "output_path": str(job.output_path) if job.output_path else None,
                "exported_path": str(job.exported_path) if job.exported_path else None,
                "stop_candidates": job.stop_candidates,
                "config": self._serialize_config(job.config),
            }
            meta_path = job.work_dir / "job_state.json"
            tmp_meta = job.work_dir / ".job_state.json.tmp"
            tmp_meta.write_text(json.dumps(meta, indent=2), encoding="utf-8")
            os.replace(tmp_meta, meta_path)
        except Exception:
            pass

    def _load_job_from_dir(self, work_dir: Path) -> Optional[JobState]:
        meta_path = work_dir / "job_state.json"
        if not meta_path.exists():
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            jid = str(meta.get("job_id") or work_dir.name)
            cfg = self._deserialize_config(meta.get("config"), work_dir)
            td_path = work_dir / "data" / "trip_data.json"
            trip_data = json.loads(td_path.read_text(encoding="utf-8")) if td_path.exists() else None
            orig_path = work_dir / "data" / "original_trip_data.json"
            orig_data = (
                json.loads(orig_path.read_text(encoding="utf-8"))
                if orig_path.exists()
                else (copy.deepcopy(trip_data) if trip_data is not None else None)
            )
            out_raw = meta.get("output_path")
            out_path = Path(out_raw) if out_raw else None
            if out_path is not None and not out_path.exists():
                out_path = None
            exp_raw = meta.get("exported_path")
            exp_path = Path(exp_raw) if exp_raw else None
            if exp_path is not None and not exp_path.exists():
                exp_path = None

            status = str(meta.get("status") or "created")
            stage = str(meta.get("stage") or "idle")
            message = str(meta.get("message") or "")
            # Recover gracefully if the app closed mid-scan or mid-render
            if status in {"scanning", "queued", "rendering", "cancelling"}:
                if trip_data and (trip_data.get("stops") or []):
                    status = "ready"
                    stage = "ready"
                    message = "Restored saved stops from your previous session."
                else:
                    status = "error"
                    stage = "error"
                    message = "Previous scan was interrupted when the app closed."
            elif status == "done" and out_path is None:
                status = "ready" if (trip_data and (trip_data.get("stops") or [])) else "created"
                stage = "ready" if status == "ready" else "idle"

            return JobState(
                job_id=jid,
                work_dir=work_dir,
                status=status,
                stage=stage,
                message=message,
                progress=1.0 if status in {"ready", "done"} else 0.0,
                error=meta.get("error") if status == "error" else None,
                config=cfg,
                trip_data=trip_data,
                original_trip_data=orig_data,
                stop_candidates=dict(meta.get("stop_candidates") or {}),
                output_path=out_path,
                exported_path=exp_path,
                renderer_summary=str(meta.get("renderer_summary") or ""),
                created_at=float(meta.get("created_at") or time.time()),
                updated_at=float(meta.get("updated_at") or time.time()),
            )
        except Exception:
            return None

    def _load_persisted_jobs(self) -> None:
        if not self.jobs_root.exists():
            return
        now = time.time()
        for child in self.jobs_root.iterdir():
            if not child.is_dir():
                continue
            job = self._load_job_from_dir(child)
            if job is None:
                continue
            if now - job.updated_at > self.ttl_seconds:
                continue
            with self._lock:
                self._jobs[job.job_id] = job

    def get_latest_resumable_job(self, preferred_job_id: Optional[str] = None) -> Optional[JobState]:
        if preferred_job_id:
            pref = self.get_job(preferred_job_id)
            if pref and pref.trip_data and (pref.trip_data.get("stops") or []):
                return pref
        with self._lock:
            candidates = [
                j for j in self._jobs.values()
                if j.trip_data and (j.trip_data.get("stops") or [])
            ]
        if not candidates:
            return None
        candidates.sort(key=lambda j: j.updated_at, reverse=True)
        return candidates[0]

    def create_job(self, session_id: Optional[str] = None) -> JobState:
        self.cleanup_expired()
        jid = uuid.uuid4().hex[:12]
        wdir = self.jobs_root / jid
        (wdir / "data").mkdir(parents=True, exist_ok=True)
        (wdir / "assets" / "photos").mkdir(parents=True, exist_ok=True)
        (wdir / "output").mkdir(parents=True, exist_ok=True)
        job = JobState(job_id=jid, work_dir=wdir, session_id=session_id)
        with self._lock:
            self._jobs[jid] = job
        return job

    def get_job(self, job_id: str) -> Optional[JobState]:
        with self._lock:
            found = self._jobs.get(job_id)
        if found is not None:
            return found
        # Lazy-load persisted job from disk if present under jobs_root
        safe_id = Path(job_id).name
        cand_dir = self.jobs_root / safe_id
        if cand_dir.is_dir():
            loaded = self._load_job_from_dir(cand_dir)
            if loaded is not None:
                with self._lock:
                    self._jobs[loaded.job_id] = loaded
                return loaded
        return None

    def has_active_jobs(self) -> bool:
        with self._lock:
            return any(j.status in {"scanning", "queued", "rendering", "cancelling"} for j in self._jobs.values())

    def cancel_job(self, job_id: str) -> Optional[JobState]:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return None
            job.cancel_event.set()
            if job.status == "queued":
                job.status = "cancelled"
                job.stage = "cancelled"
                job.message = "Render cancelled."
                job.updated_at = time.time()
            elif job.status == "rendering":
                job.status = "cancelling"
                job.stage = "cancelling"
                job.message = "Cancelling render…"
                job.updated_at = time.time()
            return job

    def update(
        self,
        job_id: str,
        *,
        status: Optional[str] = None,
        stage: Optional[str] = None,
        message: Optional[str] = None,
        progress: Optional[float] = None,
        error: Optional[str] = None,
    ) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return
            if status is not None:
                job.status = status
            if stage is not None:
                job.stage = stage
            if message is not None:
                job.message = message
            if progress is not None:
                job.progress = max(0.0, min(1.0, float(progress)))
            if error is not None:
                job.error = error
            job.updated_at = time.time()

    def submit_render(self, job_id: str, fn: Callable[[JobState], None]) -> None:
        job = self.get_job(job_id)
        if not job:
            raise KeyError(f"Unknown job: {job_id}")
        job.cancel_event.clear()
        job.renderer_summary = ""
        self.update(job_id, status="queued", stage="queue", message="Queued for rendering...", progress=0.02, error=None)

        def _runner() -> None:
            if job.cancel_event.is_set():
                self.update(job_id, status="cancelled", stage="cancelled", message="Render cancelled.")
                return
            try:
                fn(job)
            except RenderCancelledError:
                self.update(job_id, status="cancelled", stage="cancelled", message="Render cancelled.", error=None)
            except Exception as exc:
                if job.cancel_event.is_set():
                    self.update(job_id, status="cancelled", stage="cancelled", message="Render cancelled.", error=None)
                else:
                    self.update(job_id, status="error", stage="error", message=str(exc), error=str(exc))

        self._render_pool.submit(_runner)

    def cleanup_expired(self) -> None:
        now = time.time()
        to_delete: list[tuple[str, Path]] = []
        with self._lock:
            for jid, job in list(self._jobs.items()):
                if job.status in {"scanning", "queued", "rendering"}:
                    continue
                if now - job.updated_at > self.ttl_seconds:
                    to_delete.append((jid, job.work_dir))
                    del self._jobs[jid]
        for _, wdir in to_delete:
            shutil.rmtree(wdir, ignore_errors=True)
