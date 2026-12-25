"""Isolated per-job workspace manager and serialized single-slot GPU/CPU render queue."""

from __future__ import annotations

import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from core.config import Config, PROJECT_ROOT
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
    """Manages isolated per-job workspaces and serializes heavy render jobs (1 at a time)."""

    def __init__(self, jobs_root: Optional[Path] = None, ttl_seconds: int = 86400) -> None:
        self.jobs_root = (jobs_root or (PROJECT_ROOT / "data" / "web_jobs")).expanduser().resolve()
        self.jobs_root.mkdir(parents=True, exist_ok=True)
        self.ttl_seconds = ttl_seconds
        self._jobs: Dict[str, JobState] = {}
        self._lock = threading.Lock()
        # Single-slot render pool prevents multiple concurrent Chromium+NVENC jobs from OOMing GPU VRAM
        self._render_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="recap-render")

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
            return self._jobs.get(job_id)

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
