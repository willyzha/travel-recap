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
    assert body["version"] == "0.1.20"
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

        # Inline edit: rename stop #2, switch mode to train, AND insert a brand-new manual stop
        edits = [
            {
                "uid": s["uid"],
                "index": s["index"],
                "label": s["label"],
                "map_location": s.get("map_location") or s["label"],
                "nickname": "Boston Harbor, MA" if s["index"] == 1 else (s.get("nickname") or ""),
                "transport_mode": "train" if s["index"] == 1 else s["transport_mode"],
                "skip_photo": s["skip_photo"],
                "deleted": False,
            }
            for s in stops
        ]
        # Insert a manual stop in Zurich right after stop #3
        edits.insert(
            3,
            {
                "uid": None,
                "index": None,
                "label": "Zurich, Switzerland",
                "start_date": "2026-04-12",
                "transport_mode": "auto",
                "skip_photo": False,
                "deleted": False,
            },
        )
        upd_resp = client.put(
            f"/api/jobs/{job_id}/itinerary",
            json={"title": "2026, Mapped", "units": "mi", "stops": edits},
        )
        assert upd_resp.status_code == 200, upd_resp.text
        updated = upd_resp.json()["trip_data"]
        assert updated["title"] == "2026, Mapped"
        assert len(updated["stops"]) == len(stops) + 1
        assert updated["stops"][1]["label"] == "Boston Harbor, MA"
        assert updated["stops"][1]["transport_mode"] == "train"
        assert updated["stops"][3]["label"] == "Zurich, Switzerland"
        assert updated["summary"]["total_trains"] >= 1

        # Candidate photo picker: fetch candidates, pick another photo, upload a custom photo, and skip
        cands_resp = client.get(f"/api/jobs/{job_id}/stops/1/candidates")
        assert cands_resp.status_code == 200
        cands = cands_resp.json()["candidates"]
        assert len(cands) >= 2
        cand_img = client.get(cands[0]["url"])
        assert cand_img.status_code == 200
        assert cand_img.headers["content-type"] == "image/jpeg"

        pick_resp = client.post(
            f"/api/jobs/{job_id}/stops/1/photo",
            json={"asset_id": cands[-1]["id"]},
        )
        assert pick_resp.status_code == 200
        assert pick_resp.json()["stop"]["hero_photo_id"] == cands[-1]["id"]

        # Upload a custom image (base64 PNG -> normalized JPEG)
        import base64, io
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (64, 48), (120, 180, 220)).save(buf, format="PNG")
        b64_data = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
        up_resp = client.post(
            f"/api/jobs/{job_id}/stops/3/photo",
            json={"upload_filename": "matterhorn.png", "upload_base64": b64_data},
        )
        assert up_resp.status_code == 200, up_resp.text
        up_stop = up_resp.json()["stop"]
        assert up_stop["skip_photo"] is False
        assert up_stop["hero_photo_path"].startswith("assets/photos/custom_")
        fname = up_stop["hero_photo_path"].split("/")[-1]
        assert client.get(f"/api/jobs/{job_id}/photos/{fname}").status_code == 200

        # Skip photo on stop #3
        skip_resp = client.post(f"/api/jobs/{job_id}/stops/3/photo", json={"skip_photo": True})
        assert skip_resp.status_code == 200
        assert skip_resp.json()["stop"]["skip_photo"] is True

        # Reset restores original auto-scanned itinerary
        rst_resp = client.post(f"/api/jobs/{job_id}/reset")
        assert rst_resp.status_code == 200
        assert len(rst_resp.json()["trip_data"]["stops"]) == len(stops)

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


def test_ffmpeg_nvenc_hardware_probe_and_jpeg_pipe_encode(tmp_path: Path) -> None:
    import io
    import subprocess
    from PIL import Image
    from core.config import Config
    from core.render_video import build_ffmpeg_command, ffmpeg_supports_encoder, resolve_ffmpeg_binary

    ff = resolve_ffmpeg_binary()
    nvenc_ok = ffmpeg_supports_encoder(ff, "h264_nvenc")
    # Build command with auto-probed encoder and verify piping real JPEG frames succeeds cleanly
    out_mp4 = tmp_path / "pipe_test.mp4"
    cfg = Config(output_width=320, output_height=320, fps=30, duration_sec=1.0, use_nvenc=nvenc_ok)
    cmd, _ = build_ffmpeg_command(ff, cfg, out_mp4, frame_format="jpeg")
    buf = io.BytesIO()
    Image.new("RGB", (320, 320), (30, 70, 120)).save(buf, format="JPEG", quality=90)
    frame = buf.getvalue()
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    for _ in range(4):
        proc.stdin.write(frame)
    proc.stdin.close()
    err = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
    rc = proc.wait()
    assert rc == 0, f"FFmpeg pipe encode failed: {err}"
    assert out_mp4.exists() and out_mp4.stat().st_size > 500


def test_cancel_render_endpoint_and_cancelled_state(tmp_path: Path) -> None:
    import threading
    import time
    from core.render_video import RenderCancelledError

    old_root = job_manager.jobs_root
    job_manager.jobs_root = tmp_path / "jobs"
    job_manager.jobs_root.mkdir(parents=True, exist_ok=True)
    try:
        client = TestClient(app)
        job = job_manager.create_job()
        started = threading.Event()

        def _fake_render(j) -> None:
            job_manager.update(j.job_id, status="rendering", stage="render", message="Rendering...", progress=0.2)
            started.set()
            for _ in range(100):
                if j.cancel_event.is_set():
                    raise RenderCancelledError("cancelled")
                time.sleep(0.02)

        job_manager.submit_render(job.job_id, _fake_render)
        assert started.wait(timeout=3.0)

        resp = client.post(f"/api/jobs/{job.job_id}/cancel")
        assert resp.status_code == 200
        assert resp.json()["ok"] is True

        # Wait briefly for worker thread to catch RenderCancelledError and settle
        for _ in range(50):
            st = client.get(f"/api/jobs/{job.job_id}").json()
            if st["status"] == "cancelled":
                break
            time.sleep(0.02)
        assert st["status"] == "cancelled"
        assert st["error"] is None
    finally:
        job_manager.jobs_root = old_root


def test_async_scan_start_and_itinerary_fetch(tmp_path: Path) -> None:
    import time

    old_root = job_manager.jobs_root
    job_manager.jobs_root = tmp_path / "jobs"
    job_manager.jobs_root.mkdir(parents=True, exist_ok=True)
    try:
        client = TestClient(app)
        start = client.post(
            "/api/scan/start",
            json={"source": "demo", "year": 2026, "show_photos": True, "units": "km"},
        )
        assert start.status_code == 200, start.text
        jid = start.json()["job_id"]
        for _ in range(150):
            st = client.get(f"/api/jobs/{jid}").json()
            if st["status"] in {"ready", "error"}:
                break
            time.sleep(0.05)
        assert st["status"] == "ready", st
        itin = client.get(f"/api/jobs/{jid}/itinerary")
        assert itin.status_code == 200
        assert len(itin.json()["trip_data"]["stops"]) >= 4
    finally:
        job_manager.jobs_root = old_root


def test_basemap_config_and_render_request_validation() -> None:
    from core.config import Config
    from web.app import RenderRequest

    assert Config().basemap == "esri"
    assert RenderRequest().basemap == "esri"
    assert RenderRequest(basemap="physical").basemap == "physical"
    assert RenderRequest(basemap="sentinel").basemap == "sentinel"
    assert RenderRequest(basemap="sentinel_dark").basemap == "sentinel_dark"
    assert RenderRequest(draft=True, outro_sec=16.0).outro_sec == 16.0


def test_github_update_checker_and_url_guard(monkeypatch) -> None:
    import web.app as webapp

    assert webapp._parse_semver("v0.1.12") > webapp._parse_semver("0.1.9")
    assert webapp._parse_semver("0.2.0") > webapp._parse_semver("0.1.99")

    sample_assets = [
        {"name": "TravelRecap-windows-x86_64.zip", "browser_download_url": "https://github.com/willyzha/travel-recap/releases/download/v9.9.9/TravelRecap-windows-x86_64.zip"},
        {"name": "TravelRecap-windows-x86_64-setup.exe", "browser_download_url": "https://github.com/willyzha/travel-recap/releases/download/v9.9.9/TravelRecap-windows-x86_64-setup.exe"},
        {"name": "TravelRecap-macos-arm64.dmg", "browser_download_url": "https://github.com/willyzha/travel-recap/releases/download/v9.9.9/TravelRecap-macos-arm64.dmg"},
        {"name": "TravelRecap-linux-x86_64.tar.gz", "browser_download_url": "https://github.com/willyzha/travel-recap/releases/download/v9.9.9/TravelRecap-linux-x86_64.tar.gz"},
    ]
    assert webapp._select_platform_asset(sample_assets, "Windows")["name"] == "TravelRecap-windows-x86_64-setup.exe"
    assert webapp._select_platform_asset(sample_assets, "Darwin")["name"] == "TravelRecap-macos-arm64.dmg"
    assert webapp._select_platform_asset(sample_assets, "Linux")["name"] == "TravelRecap-linux-x86_64.tar.gz"

    class _FakeResp:
        status_code = 200

        def json(self):
            return {
                "tag_name": "v9.9.9",
                "html_url": "https://github.com/willyzha/travel-recap/releases/tag/v9.9.9",
                "body": "Test release",
                "assets": sample_assets,
            }

    monkeypatch.setattr(webapp.requests, "get", lambda *a, **k: _FakeResp())
    webapp._UPDATE_CACHE["payload"] = None
    client = TestClient(app)
    r = client.get("/api/update/check?force=1")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["update_available"] is True
    assert body["latest_version"] == "9.9.9"
    assert body["asset_name"] is not None

    # Install endpoint rejects non-GitHub URLs even in Desktop mode
    monkeypatch.setenv("DESKTOP_MODE", "1")
    bad = client.post("/api/update/install", json={"download_url": "https://evil.example.com/setup.exe"})
    assert bad.status_code == 400


def test_immich_url_normalization() -> None:
    from core.providers.immich import normalize_immich_url

    assert normalize_immich_url("immich.wzhang.dev") == "https://immich.wzhang.dev"
    assert normalize_immich_url("https://immich.wzhang.dev/photos/") == "https://immich.wzhang.dev"
    assert normalize_immich_url("https://immich.wzhang.dev/api") == "https://immich.wzhang.dev"
    assert normalize_immich_url("192.168.1.50:2283") == "http://192.168.1.50:2283"
    assert normalize_immich_url("localhost:2283/explore") == "http://localhost:2283"


def test_save_and_resume_app_state_across_restart(tmp_path: Path) -> None:
    import json

    old_root = job_manager.jobs_root
    old_jobs = dict(job_manager._jobs)
    job_manager.jobs_root = tmp_path / "jobs"
    job_manager.jobs_root.mkdir(parents=True, exist_ok=True)
    job_manager._jobs.clear()
    try:
        client = TestClient(app)
        # Save Step 1 preferences (confirming secrets are stripped before hitting disk)
        put_resp = client.put(
            "/api/state",
            json={
                "form": {
                    "source": "demo",
                    "year": "2026",
                    "theme": "apple",
                    "units": "mi",
                    "immich_password": "should-never-be-saved",
                    "api_key": "secret-should-be-stripped",
                }
            },
        )
        assert put_resp.status_code == 200
        ui_file = job_manager.jobs_root.parent / "ui_state.json"
        saved_raw = json.loads(ui_file.read_text(encoding="utf-8"))
        assert "immich_password" not in saved_raw["form"]
        assert "api_key" not in saved_raw["form"]
        assert saved_raw["form"]["theme"] == "apple"

        # Run a scan & apply an edit
        scan_resp = client.post(
            "/api/scan",
            json={"source": "demo", "year": 2026, "show_photos": True, "units": "mi"},
        )
        assert scan_resp.status_code == 200
        job_id = scan_resp.json()["job_id"]
        stops = scan_resp.json()["trip_data"]["stops"]
        edits = [
            {
                "uid": s["uid"],
                "index": s["index"],
                "label": s["label"],
                "map_location": s.get("map_location") or s["label"],
                "nickname": "Boston Custom Edit, MA" if s["index"] == 1 else (s.get("nickname") or ""),
                "transport_mode": s["transport_mode"],
                "skip_photo": s["skip_photo"],
                "deleted": False,
            }
            for s in stops
        ]
        assert client.put(f"/api/jobs/{job_id}/itinerary", json={"stops": edits}).status_code == 200

        # Simulate app closing completely (wipe in-memory jobs & reload from disk)
        job_manager._jobs.clear()
        job_manager._load_persisted_jobs()

        st_resp = client.get("/api/state")
        assert st_resp.status_code == 200
        st_body = st_resp.json()
        assert st_body["form"]["theme"] == "apple"
        assert st_body["resumable_job"] is not None
        assert st_body["resumable_job"]["job_id"] == job_id

        # Resume session and verify edited stop & Reset Auto-Scan both survive restart!
        res_resp = client.get(f"/api/jobs/{job_id}/resume")
        assert res_resp.status_code == 200
        resumed = res_resp.json()
        assert resumed["trip_data"]["stops"][1]["label"] == "Boston Custom Edit, MA"

        rst_resp = client.post(f"/api/jobs/{job_id}/reset")
        assert rst_resp.status_code == 200
        assert rst_resp.json()["trip_data"]["stops"][1]["label"] != "Boston Custom Edit, MA"

        # Start Fresh dismisses the resume banner cleanly
        assert client.post("/api/state/clear-resume").status_code == 200
        assert client.get("/api/state").json()["resumable_job"] is None
    finally:
        job_manager._jobs.clear()
        job_manager._jobs.update(old_jobs)
        job_manager.jobs_root = old_root


def test_cruise_mode_sea_routing_and_update_auto_resume(tmp_path: Path) -> None:
    import web.app as webapp
    from core.sea_route import compute_sea_route

    # 1. Verify offline maritime routing curves around Florida/Cuba (strictly over water)
    coords, sea_km = compute_sea_route((-80.19, 25.76), (-86.95, 20.51))  # Miami -> Cozumel
    assert coords is not None and len(coords) >= 10
    assert sea_km is not None and sea_km > 850.0  # Straight line is ~900 km; sea route goes around Key West (~1015 km)

    # 2. Verify switching a leg to "cruise" via Step 2 API attaches water route + updates total_cruises
    old_root = job_manager.jobs_root
    old_jobs = dict(job_manager._jobs)
    job_manager.jobs_root = tmp_path / "jobs"
    job_manager.jobs_root.mkdir(parents=True, exist_ok=True)
    job_manager._jobs.clear()
    try:
        client = TestClient(app)
        scan_resp = client.post(
            "/api/scan",
            json={"source": "demo", "year": 2026, "show_photos": True, "units": "km"},
        )
        assert scan_resp.status_code == 200
        job_id = scan_resp.json()["job_id"]
        stops = scan_resp.json()["trip_data"]["stops"]

        edits = [
            {
                "uid": s["uid"],
                "index": s["index"],
                "label": s["label"],
                "transport_mode": "cruise" if s["index"] == 3 else s["transport_mode"],  # NYC -> London transatlantic cruise
                "skip_photo": s["skip_photo"],
                "deleted": False,
            }
            for s in stops
        ]
        upd = client.put(f"/api/jobs/{job_id}/itinerary", json={"stops": edits})
        assert upd.status_code == 200, upd.text
        td = upd.json()["trip_data"]
        assert td["summary"]["total_cruises"] == 1
        assert td["stops"][3]["transport_mode"] == "cruise"
        assert isinstance(td["stops"][3]["route_coords"], list)
        assert len(td["stops"][3]["route_coords"]) >= 10

        # 3. Verify auto_resume_after_update survives full restart and clears cleanly once resumed
        st_u = webapp._read_ui_state()
        st_u["auto_resume_after_update"] = True
        webapp._write_ui_state(st_u)

        job_manager._jobs.clear()
        job_manager._load_persisted_jobs()
        after_upd = client.get("/api/state").json()
        assert after_upd["auto_resume_after_update"] is True
        assert after_upd["resumable_job"]["job_id"] == job_id

        resumed = client.get(f"/api/jobs/{job_id}/resume").json()
        assert resumed["trip_data"]["summary"]["total_cruises"] == 1
        # Flag clears after auto-resuming so subsequent normal launches show the banner instead
        assert client.get("/api/state").json()["auto_resume_after_update"] is False
    finally:
        job_manager._jobs.clear()
        job_manager._jobs.update(old_jobs)
        job_manager.jobs_root = old_root


def test_live_preview_endpoints(tmp_path: Path) -> None:
    old_root = job_manager.jobs_root
    job_manager.jobs_root = tmp_path / "jobs"
    job_manager.jobs_root.mkdir(parents=True, exist_ok=True)
    try:
        client = TestClient(app)
        # Renderer HTML & JS are served directly for live interactive preview modal
        r_html = client.get("/renderer/index.html")
        assert r_html.status_code == 200
        assert "maplibre-gl.js" in r_html.text

        scan_resp = client.post(
            "/api/scan",
            json={"source": "demo", "year": 2026, "show_photos": True, "units": "km"},
        )
        assert scan_resp.status_code == 200
        job_id = scan_resp.json()["job_id"]

        td_resp = client.get(f"/api/jobs/{job_id}/trip-data.json")
        assert td_resp.status_code == 200
        assert len(td_resp.json()["stops"]) >= 4
    finally:
        job_manager.jobs_root = old_root


def test_edit_stop_location_updates_coords_and_home_base_tag(tmp_path: Path) -> None:
    from core.clustering import _resolve_stop_coords
    from core.config import Config

    cfg = Config()
    # Verify enhanced offline city geocoding handles aliases, full state names & Canadian provinces
    ny_lat, ny_lon, _, _, ny_cc = _resolve_stop_coords("New York, NY", None, None, cfg)
    assert abs(ny_lat - 40.7128) < 0.1 and abs(ny_lon - (-74.006)) < 0.1 and ny_cc == "US"
    mia_lat, mia_lon, _, _, mia_cc = _resolve_stop_coords("Miami, Florida", None, None, cfg)
    assert abs(mia_lat - 25.77) < 0.2 and abs(mia_lon - (-80.19)) < 0.2 and mia_cc == "US"
    yvr_lat, yvr_lon, _, _, yvr_cc = _resolve_stop_coords("Vancouver, BC, Canada", None, None, cfg)
    assert abs(yvr_lat - 49.25) < 0.2 and abs(yvr_lon - (-123.12)) < 0.2 and yvr_cc == "CA"
    vwa_lat, _, _, _, vwa_cc = _resolve_stop_coords("Vancouver, WA", None, None, cfg)
    assert abs(vwa_lat - 45.64) < 0.2 and vwa_cc == "US"

    old_root = job_manager.jobs_root
    old_jobs = dict(job_manager._jobs)
    job_manager.jobs_root = tmp_path / "jobs"
    job_manager.jobs_root.mkdir(parents=True, exist_ok=True)
    job_manager._jobs.clear()
    try:
        client = TestClient(app)
        scan_resp = client.post(
            "/api/scan",
            json={"source": "demo", "year": 2026, "show_photos": True, "units": "km"},
        )
        assert scan_resp.status_code == 200
        job_id = scan_resp.json()["job_id"]
        stops = scan_resp.json()["trip_data"]["stops"]
        assert stops[0]["is_home_base"] is True
        orig_boston_lat = stops[1]["lat"]
        orig_boston_lon = stops[1]["lon"]
        orig_leg1_km = stops[1]["distance_from_prev_km"]

        def _edits_from(cur_stops, overrides):
            out = []
            for s in cur_stops:
                item = {
                    "uid": s["uid"],
                    "index": s["index"],
                    "label": s["label"],
                    "map_location": s.get("map_location") or s["label"],
                    "nickname": s.get("nickname") or "",
                    "transport_mode": s["transport_mode"],
                    "skip_photo": s["skip_photo"],
                    "deleted": False,
                }
                if s["index"] in overrides:
                    item.update(overrides[s["index"]])
                out.append(item)
            return out

        # 1. Move Home Base stop #0 ("New York City, NY") -> "Miami, FL" AND give stop #1 a custom nickname "Boston Harbor, MA"
        r1 = client.put(
            f"/api/jobs/{job_id}/itinerary",
            json={
                "stops": _edits_from(
                    stops,
                    {
                        0: {"label": "Miami, FL", "map_location": "Miami, FL"},
                        1: {"map_location": stops[1]["label"], "nickname": "Boston Harbor, MA"},
                    },
                )
            },
        )
        assert r1.status_code == 200, r1.text
        s1 = r1.json()["trip_data"]["stops"]
        # Stop #0 moved to Miami and lost Home Base tag
        assert s1[0]["label"] == "Miami, FL"
        assert abs(s1[0]["lat"] - 25.77) < 0.2 and abs(s1[0]["lon"] - (-80.19)) < 0.2
        assert s1[0]["is_home_base"] is False
        # Stop #1 kept Boston coordinates (custom nickname) AND leg #1 distance/mode updated for Miami -> Boston (~2025 km flight)
        assert s1[1]["label"] == "Boston Harbor, MA"
        assert abs(s1[1]["lat"] - orig_boston_lat) < 1e-4 and abs(s1[1]["lon"] - orig_boston_lon) < 1e-4
        assert s1[1]["distance_from_prev_km"] > orig_leg1_km + 1200
        assert s1[1]["transport_mode"] == "flight"

        # 2. Move stop #0 back to "New York City, NY" -> moves back to NYC and restores Home Base tag
        r2 = client.put(
            f"/api/jobs/{job_id}/itinerary",
            json={"stops": _edits_from(s1, {0: {"label": "New York City, NY", "map_location": "New York City, NY"}})},
        )
        assert r2.status_code == 200, r2.text
        s2 = r2.json()["trip_data"]["stops"]
        assert abs(s2[0]["lat"] - 40.7128) < 0.1
        assert s2[0]["is_home_base"] is True

        # 3. Trying to put an unknown non-city ("My Cabin") into map_location is strictly rejected (HTTP 400)
        r3_bad = client.put(
            f"/api/jobs/{job_id}/itinerary",
            json={"stops": _edits_from(s2, {0: {"label": "My Cabin", "map_location": "My Cabin"}})},
        )
        assert r3_bad.status_code == 400

        # 3b. Putting "My Cabin" into nickname while keeping valid map_location succeeds cleanly
        r3 = client.put(
            f"/api/jobs/{job_id}/itinerary",
            json={"stops": _edits_from(s2, {0: {"map_location": "New York City, NY", "nickname": "My Cabin"}})},
        )
        assert r3.status_code == 200, r3.text
        s3 = r3.json()["trip_data"]["stops"]
        assert s3[0]["label"] == "My Cabin"
        assert s3[0]["map_location"] == "New York City, NY"

        # 4. Insert a manual stop at "New York City, NY" -> gets Home Base tag automatically
        edits_ins = _edits_from(s3, {})
        edits_ins.append(
            {
                "uid": None,
                "index": None,
                "label": "New York City, NY",
                "start_date": "2026-12-20",
                "transport_mode": "auto",
                "skip_photo": False,
                "deleted": False,
            }
        )
        r4 = client.put(f"/api/jobs/{job_id}/itinerary", json={"stops": edits_ins})
        assert r4.status_code == 200, r4.text
        s4 = r4.json()["trip_data"]["stops"]
        assert s4[-1]["label"] == "New York City, NY"
        assert s4[-1]["is_home_base"] is True
    finally:
        job_manager._jobs.clear()
        job_manager._jobs.update(old_jobs)
        job_manager.jobs_root = old_root


def test_city_alias_search_and_separate_display_nickname(tmp_path: Path) -> None:
    from core.clustering import search_cities_offline

    # 1. English/local aliases (Bruges -> Brugge, Ghent -> Gent, Cologne -> Köln) and comma qualifiers
    bruges_hits = search_cities_offline("Bruges", limit=4)
    assert len(bruges_hits) >= 1
    assert bruges_hits[0]["map_location"] == "Brugge, Belgium"
    assert bruges_hits[0]["nickname"] == "Bruges, Belgium"
    assert abs(bruges_hits[0]["lat"] - 51.2089) < 0.05

    bruges_be = search_cities_offline("Bruges, Belgium", limit=4)
    assert len(bruges_be) == 1 and bruges_be[0]["map_location"] == "Brugge, Belgium"

    ghent_hits = search_cities_offline("Ghent", limit=3)
    assert ghent_hits[0]["map_location"] == "Gent, Belgium"

    cologne_hits = search_cities_offline("Cologne", limit=3)
    assert cologne_hits[0]["map_location"] == "Köln, Germany"

    nyc_hits = search_cities_offline("New York", limit=3)
    assert nyc_hits[0]["map_location"] == "New York City, NY"

    # 2. Separate Display Nickname vs Map Pin Location via Step 2 API
    old_root = job_manager.jobs_root
    old_jobs = dict(job_manager._jobs)
    job_manager.jobs_root = tmp_path / "jobs"
    job_manager.jobs_root.mkdir(parents=True, exist_ok=True)
    job_manager._jobs.clear()
    try:
        client = TestClient(app)
        scan_resp = client.post(
            "/api/scan",
            json={"source": "demo", "year": 2026, "show_photos": True, "units": "km"},
        )
        assert scan_resp.status_code == 200
        job_id = scan_resp.json()["job_id"]
        stops = scan_resp.json()["trip_data"]["stops"]

        # Add a custom nickname to Boston without moving its map marker
        orig_lat, orig_lon = stops[1]["lat"], stops[1]["lon"]
        edits = [
            {
                "uid": s["uid"],
                "index": s["index"],
                "label": "Bean Town" if s["index"] == 1 else s["label"],
                "map_location": s.get("map_location") or s["label"],
                "nickname": "Bean Town" if s["index"] == 1 else "",
                "transport_mode": s["transport_mode"],
                "skip_photo": s["skip_photo"],
                "deleted": False,
            }
            for s in stops
        ]
        # Also insert Bruges using canonical map_location + friendly nickname
        edits.append(
            {
                "uid": None,
                "index": None,
                "label": "Bruges, Belgium",
                "map_location": "Brugge, Belgium",
                "nickname": "Bruges, Belgium",
                "start_date": "2026-09-10",
                "transport_mode": "auto",
                "skip_photo": False,
                "deleted": False,
            }
        )
        r1 = client.put(f"/api/jobs/{job_id}/itinerary", json={"stops": edits})
        assert r1.status_code == 200, r1.text
        s1 = r1.json()["trip_data"]["stops"]
        # Stop #1 kept Boston coordinates & map_location while showing nickname "Bean Town"
        assert s1[1]["label"] == "Bean Town"
        assert s1[1]["city"] == "Bean Town"
        assert s1[1]["map_location"] == "Boston, MA"
        assert s1[1]["nickname"] == "Bean Town"
        assert abs(s1[1]["lat"] - orig_lat) < 1e-4 and abs(s1[1]["lon"] - orig_lon) < 1e-4
        # Newly inserted Bruges stop pinned at Brugge, Belgium with display label "Bruges, Belgium"
        assert s1[-1]["map_location"] == "Brugge, Belgium"
        assert s1[-1]["nickname"] == "Bruges, Belgium"
        assert s1[-1]["label"] == "Bruges, Belgium"
        assert abs(s1[-1]["lat"] - 51.2089) < 0.05

        # Clear nickname on stop #1 -> display label reverts cleanly back to map_location ("Boston, MA")
        edits2 = [
            {
                "uid": s["uid"],
                "index": s["index"],
                "label": s["label"],
                "map_location": s.get("map_location") or s["label"],
                "nickname": "" if s["index"] == 1 else (s.get("nickname") or ""),
                "transport_mode": s["transport_mode"],
                "skip_photo": s["skip_photo"],
                "deleted": False,
            }
            for s in s1
        ]
        r2 = client.put(f"/api/jobs/{job_id}/itinerary", json={"stops": edits2})
        assert r2.status_code == 200, r2.text
        s2 = r2.json()["trip_data"]["stops"]
        assert s2[1]["label"] == "Boston, MA"
        assert s2[1]["nickname"] == ""
    finally:
        job_manager._jobs.clear()
        job_manager._jobs.update(old_jobs)
        job_manager.jobs_root = old_root


def test_outro_summary_overrides_and_demo_portrait_landscape_photos(tmp_path: Path) -> None:
    from PIL import Image

    old_root = job_manager.jobs_root
    old_jobs = dict(job_manager._jobs)
    job_manager.jobs_root = tmp_path / "jobs"
    job_manager.jobs_root.mkdir(parents=True, exist_ok=True)
    job_manager._jobs.clear()
    try:
        client = TestClient(app)
        scan_resp = client.post(
            "/api/scan",
            json={"source": "demo", "year": 2026, "show_photos": True, "units": "km"},
        )
        assert scan_resp.status_code == 200
        job_id = scan_resp.json()["job_id"]
        td = scan_resp.json()["trip_data"]
        stops = td["stops"]
        auto_km = td["summary"]["total_km"]
        auto_flights = td["summary"]["total_flights"]

        # 1. Verify demo photos include both landscape (w > h) and portrait (h > w) photos
        job = job_manager.get_job(job_id)
        assert job is not None and job.config is not None
        orientations = set()
        for s in stops:
            rel = s.get("hero_photo_path") or ""
            if not rel:
                continue
            p = job.config.photos_dir / rel.split("/")[-1]
            with Image.open(p) as im:
                w, h = im.size
                orientations.add("landscape" if w > h else "portrait")
        assert orientations == {"landscape", "portrait"}

        # 2. Overwrite outro end-credit stats and verify summary updates while auto_summary is preserved
        edits = [
            {
                "uid": s["uid"],
                "index": s["index"],
                "label": s["label"],
                "map_location": s.get("map_location") or s["label"],
                "nickname": s.get("nickname") or "",
                "transport_mode": s["transport_mode"],
                "skip_photo": s["skip_photo"],
                "deleted": False,
            }
            for s in stops
        ]
        r1 = client.put(
            f"/api/jobs/{job_id}/itinerary",
            json={
                "stops": edits,
                "summary_overrides": {
                    "total_km": 42000,
                    "total_flights": 12,
                    "total_cruises": 2,
                    "unique_cities": 15,
                    "furthest_city": "Bora Bora",
                    "furthest_distance_km": 11500,
                },
            },
        )
        assert r1.status_code == 200, r1.text
        td1 = r1.json()["trip_data"]
        assert td1["summary"]["total_km"] == 42000
        assert td1["summary"]["total_flights"] == 12
        assert td1["summary"]["total_cruises"] == 2
        assert td1["summary"]["unique_cities"] == 15
        assert td1["summary"]["furthest_stop"] == {"city": "Bora Bora", "distance_km": 11500}
        assert td1["auto_summary"]["total_km"] == auto_km
        assert td1["auto_summary"]["total_flights"] == auto_flights

        # 3. Verify overrides persist across restart & clear cleanly when reset to {}
        job_manager._jobs.clear()
        job_manager._load_persisted_jobs()
        resumed = client.get(f"/api/jobs/{job_id}/resume").json()["trip_data"]
        assert resumed["summary"]["total_km"] == 42000
        assert resumed["summary_overrides"]["furthest_city"] == "Bora Bora"

        r2 = client.put(
            f"/api/jobs/{job_id}/itinerary",
            json={"stops": edits, "summary_overrides": {}},
        )
        assert r2.status_code == 200
        td2 = r2.json()["trip_data"]
        assert td2["summary"]["total_km"] == auto_km
        assert td2["summary"]["total_flights"] == auto_flights
        assert td2["summary_overrides"] == {}
    finally:
        job_manager._jobs.clear()
        job_manager._jobs.update(old_jobs)
        job_manager.jobs_root = old_root


def test_strict_map_location_and_graceful_chinese_migration(tmp_path: Path) -> None:
    """Strict offline map-pin validation + graceful migration of legacy Chinese/invalid saved stops."""
    import json
    from web.app import job_manager

    old_root = job_manager.jobs_root
    old_jobs = dict(job_manager._jobs)
    job_manager.jobs_root = tmp_path
    job_manager._jobs.clear()
    try:
        client = TestClient(app)
        scan = client.post("/api/scan", json={"source": "demo", "year": 2026})
        assert scan.status_code == 200
        job_id = scan.json()["job_id"]
        job = job_manager.get_job(job_id)
        assert job is not None and job.trip_data is not None and job.config is not None

        # 1. Strict validation: typing an unknown landmark into map_location returns HTTP 400
        stops = job.trip_data["stops"]
        bad_edits = [
            {
                "uid": s["uid"],
                "index": s["index"],
                "label": s["label"],
                "map_location": "圣米歇尔山, France" if s["index"] == 1 else (s.get("map_location") or s["label"]),
                "nickname": s.get("nickname") or "",
                "transport_mode": s["transport_mode"],
                "skip_photo": s["skip_photo"],
                "deleted": False,
            }
            for s in stops
        ]
        bad_resp = client.put(f"/api/jobs/{job_id}/itinerary", json={"stops": bad_edits})
        assert bad_resp.status_code == 400
        assert "offline city database" in bad_resp.json()["detail"].lower()

        # 2. Simulate a pre-update saved job on disk with Chinese & mismatched names in map_location
        legacy_stops = [
            {
                "uid": "s0", "index": 0, "label": "渥太华, Canada", "map_location": "渥太华, Canada",
                "nickname": "", "city": "渥太华", "region": "Canada", "country_code": "CA",
                "lat": 45.4112, "lon": -75.6981, "start_date": "2026-01-01T12:00:00Z", "end_date": "2026-01-01T12:00:00Z",
                "photo_count": 5, "is_home_base": True, "skip_photo": True, "distance_from_prev_km": 0.0,
                "transport_mode": None, "route_coords": None, "corridor_waypoints": [],
            },
            {
                "uid": "s1", "index": 1, "label": "巴黎, France", "map_location": "巴黎, France",
                "nickname": "", "city": "巴黎", "region": "France", "country_code": "FR",
                "lat": 48.8534, "lon": 2.3488, "start_date": "2026-04-25T12:00:00Z", "end_date": "2026-04-25T12:00:00Z",
                "photo_count": 5, "is_home_base": False, "skip_photo": True, "distance_from_prev_km": 5649.4,
                "transport_mode": "flight", "route_coords": None, "corridor_waypoints": [],
            },
            {
                # Invalid landmark name stuck at North American coordinates (Saint-Michel, QC)
                "uid": "s2", "index": 2, "label": "圣米歇尔山, France", "map_location": "圣米歇尔山, France",
                "nickname": "", "city": "圣米歇尔山", "region": "France", "country_code": "FR",
                "lat": 45.5676, "lon": -73.6217, "start_date": "2026-05-01T12:00:00Z", "end_date": "2026-05-01T12:00:00Z",
                "photo_count": 5, "is_home_base": False, "skip_photo": True, "distance_from_prev_km": 5504.4,
                "transport_mode": "train", "route_coords": None, "corridor_waypoints": [],
            },
            {
                # Chinese alias stuck at North American coordinates — offline resolver matches Brugge, Belgium!
                "uid": "s3", "index": 3, "label": "布鲁日, Belgium", "map_location": "布鲁日, Belgium",
                "nickname": "", "city": "布鲁日", "region": "Belgium", "country_code": "BE",
                "lat": 43.7064, "lon": -79.3986, "start_date": "2026-05-04T12:00:00Z", "end_date": "2026-05-04T12:00:00Z",
                "photo_count": 5, "is_home_base": False, "skip_photo": True, "distance_from_prev_km": 500.0,
                "transport_mode": "cruise", "route_coords": None, "corridor_waypoints": [],
            },
            {
                "uid": "s4", "index": 4, "label": "伦敦, England", "map_location": "伦敦, England",
                "nickname": "", "city": "伦敦", "region": "England", "country_code": "US",
                "lat": 51.5085, "lon": -0.1257, "start_date": "2026-05-05T12:00:00Z", "end_date": "2026-05-05T12:00:00Z",
                "photo_count": 5, "is_home_base": False, "skip_photo": True, "distance_from_prev_km": 5955.0,
                "transport_mode": "cruise", "route_coords": None, "corridor_waypoints": [],
            },
        ]
        job.trip_data["stops"] = legacy_stops
        job.config.trip_data_path.write_text(json.dumps(job.trip_data, indent=2), encoding="utf-8")
        job_manager.save_job(job)

        # Simulate restart + resume
        job_manager._jobs.clear()
        job_manager._load_persisted_jobs()
        resumed = client.get(f"/api/jobs/{job_id}/resume")
        assert resumed.status_code == 200, resumed.text
        ms = resumed.json()["trip_data"]["stops"]

        # s0: Ottawa Chinese moved to nickname, canonical English in map_location, no warning
        assert ms[0]["map_location"] == "Ottawa, Canada"
        assert ms[0]["nickname"] == "渥太华, Canada"
        assert ms[0]["label"] == "渥太华, Canada"
        assert not ms[0].get("location_warning")

        # s1: Paris Chinese moved to nickname, canonical English in map_location, no warning
        assert ms[1]["map_location"] == "Paris, France"
        assert ms[1]["nickname"] == "巴黎, France"
        assert not ms[1].get("location_warning")

        # s2: Unrecognized landmark stuck in Canada -> nickname preserved + clear location_warning!
        assert ms[2]["nickname"] == "圣米歇尔山, France"
        assert ms[2]["label"] == "圣米歇尔山, France"
        assert "Canada" in ms[2]["map_location"]
        assert ms[2].get("location_warning") and "France" in ms[2]["location_warning"]

        # s3: Bruges Chinese alias auto-snapped from North America -> Brugge, Belgium!
        assert ms[3]["map_location"] == "Brugge, Belgium"
        assert ms[3]["nickname"] == "布鲁日, Belgium"
        assert abs(ms[3]["lat"] - 51.2089) < 0.05 and abs(ms[3]["lon"] - 3.2242) < 0.05
        assert not ms[3].get("location_warning")

        # s4: London UK fixed cc="GB" + distance from Bruges is now ~240 km (not 5,955 km!)
        assert ms[4]["map_location"] == "London, UK"
        assert ms[4]["nickname"] == "伦敦, England"
        assert ms[4]["country_code"] == "GB"
        assert ms[4]["distance_from_prev_km"] < 350.0

        # 3. User fixes s2 by picking a valid nearby French city ("Avranches, France") -> warning clears & distances fix!
        fix_edits = [
            {
                "uid": s["uid"],
                "index": s["index"],
                "label": s["label"],
                "map_location": "Avranches, France" if s["uid"] == "s2" else s["map_location"],
                "nickname": s.get("nickname") or "",
                "transport_mode": s["transport_mode"],
                "skip_photo": s["skip_photo"],
                "deleted": False,
            }
            for s in ms
        ]
        fixed_resp = client.put(f"/api/jobs/{job_id}/itinerary", json={"stops": fix_edits})
        assert fixed_resp.status_code == 200, fixed_resp.text
        fs = fixed_resp.json()["trip_data"]["stops"]
        assert fs[2]["map_location"] == "Avranches, France"
        assert fs[2]["nickname"] == "圣米歇尔山, France"
        assert fs[2]["label"] == "圣米歇尔山, France"
        assert not fs[2].get("location_warning")
        assert fs[2]["distance_from_prev_km"] < 350.0  # Paris -> Mont-Saint-Michel (~275 km)
        assert fs[3]["distance_from_prev_km"] < 700.0  # Mont-Saint-Michel -> Bruges (~600 km)
    finally:
        job_manager._jobs.clear()
        job_manager._jobs.update(old_jobs)
        job_manager.jobs_root = old_root
