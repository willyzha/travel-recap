"""API tests for the container-hosted & desktop-shared FastAPI web interface."""

from __future__ import annotations

import sys
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from web.app import app, job_manager


def test_web_capabilities_and_city_search() -> None:
    client = TestClient(app)
    resp = client.get("/api/capabilities")
    assert resp.status_code == 200
    body = resp.json()
    assert body["version"] == "0.1.4"
    assert body["default_home_base"]["name"] == "New York City, NY"

    cities = client.get("/api/cities?q=Paris").json()["cities"]
    assert any("Paris" in c["label"] for c in cities)


def test_web_scan_edit_and_download_flow(tmp_path: Path) -> None:
    # Point job manager at a temporary directory for isolated test runs
    old_root = job_manager.jobs_root
    job_manager.jobs_root = tmp_path / "jobs"
    job_manager.jobs_root.mkdir(parents=True, exist_ok=True)
    try:
        client = TestClient(app)
        scan_resp = client.post(
            "/api/scan",
            json={
                "source": "demo",
                "year": 2026,
                "title": "2026 Travel Recap",
                "subtitle": "",
                "theme": "editorial",
                "units": "mi",
                "show_photos": True,
                "auto_detect_home_base": True,
            },
        )
        assert scan_resp.status_code == 200, scan_resp.text
        payload = scan_resp.json()
        job_id = payload["job_id"]
        stops = payload["trip_data"]["stops"]
        assert len(stops) >= 4
        assert payload["trip_data"]["units"] == "mi"

        # Inline edit: rename stop #2 and switch mode to train
        edits = [
            {
                "index": s["index"],
                "label": "Boston Harbor, MA" if s["index"] == 1 else s["label"],
                "transport_mode": "train" if s["index"] == 1 else s["transport_mode"],
                "skip_photo": s["skip_photo"],
                "deleted": False,
            }
            for s in stops
        ]
        upd_resp = client.put(
            f"/api/jobs/{job_id}/itinerary",
            json={"title": "2026, Mapped", "units": "mi", "stops": edits},
        )
        assert upd_resp.status_code == 200
        updated = upd_resp.json()["trip_data"]
        assert updated["title"] == "2026, Mapped"
        assert updated["stops"][1]["label"] == "Boston Harbor, MA"
        assert updated["stops"][1]["transport_mode"] == "train"
        assert updated["summary"]["total_trains"] >= 1

        # Verify MP4 download endpoint serves a rendered video cleanly
        job = job_manager.get_job(job_id)
        assert job is not None
        fake_mp4 = job.work_dir / "output" / "travel-recap-2026-1080x1920-editorial.mp4"
        fake_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")
        job.output_path = fake_mp4
        dl_resp = client.get(f"/api/jobs/{job_id}/download")
        assert dl_resp.status_code == 200
        assert dl_resp.headers["content-type"] == "video/mp4"
        assert "attachment" in dl_resp.headers["content-disposition"]
    finally:
        job_manager.jobs_root = old_root


def test_desktop_windowed_none_stdio_and_uvicorn_config() -> None:
    import uvicorn
    from desktop.app import _ensure_stdio_streams

    orig_out, orig_err = sys.stdout, sys.stderr
    try:
        sys.stdout = None  # type: ignore[assignment]
        sys.stderr = None  # type: ignore[assignment]
        _ensure_stdio_streams()
        assert sys.stdout is not None and sys.stderr is not None
        assert hasattr(sys.stderr, "isatty")
        cfg = uvicorn.Config(app, host="127.0.0.1", port=0, log_config=None)
        cfg.configure_logging()
    finally:
        sys.stdout, sys.stderr = orig_out, orig_err


def test_desktop_heartbeat_and_shutdown_lifecycle() -> None:
    from web.app import DESKTOP_LIFECYCLE

    client = TestClient(app)
    assert client.post("/api/native/heartbeat").status_code == 200
    assert DESKTOP_LIFECYCLE["seen_client"] is True
    assert DESKTOP_LIFECYCLE["shutdown_requested_at"] == 0.0

    assert client.post("/api/native/shutdown").status_code == 200
    assert DESKTOP_LIFECYCLE["shutdown_requested_at"] > 0.0

    # Simulated page reload cancels shutdown via fresh heartbeat
    assert client.post("/api/native/heartbeat").status_code == 200
    assert DESKTOP_LIFECYCLE["shutdown_requested_at"] == 0.0
