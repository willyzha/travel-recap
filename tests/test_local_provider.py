"""Unit tests for Immich-agnostic LocalFolderProvider (EXIF GPS/timestamp parsing & thumbnail export)."""

from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.clustering import run_stage1
from core.config import Config
from core.providers.local_folder import LocalFolderProvider


def _deg_to_dms(val: float) -> tuple[float, float, float]:
    av = abs(val)
    d = int(av)
    m_float = (av - d) * 60.0
    m = int(m_float)
    s = round((m_float - m) * 60.0, 4)
    return (float(d), float(m), float(s))


def _write_geotagged_jpeg(path: Path, lat: float, lon: float, dt_str: str, color: tuple[int, int, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", (640, 480), color=color)
    exif = im.getexif()
    exif[306] = dt_str  # DateTime
    exif[34853] = {
        1: "N" if lat >= 0 else "S",
        2: _deg_to_dms(lat),
        3: "E" if lon >= 0 else "W",
        4: _deg_to_dms(lon),
    }
    im.save(path, format="JPEG", exif=exif.tobytes(), quality=90)


def test_local_folder_provider_scans_exif_and_clusters(tmp_path: Path) -> None:
    photos_root = tmp_path / "my_photos"
    work_dir = tmp_path / "work"

    # 4 NYC photos across Jan-Feb 2026 (home base)
    _write_geotagged_jpeg(photos_root / "jan" / "nyc1.jpg", 40.7128, -74.0060, "2026:01:10 10:00:00", (30, 80, 140))
    _write_geotagged_jpeg(photos_root / "jan" / "nyc2.jpg", 40.7200, -74.0020, "2026:01:25 14:00:00", (40, 90, 150))
    _write_geotagged_jpeg(photos_root / "feb" / "nyc3.jpg", 40.7150, -74.0080, "2026:02:05 12:00:00", (50, 100, 160))
    # 4 Paris photos in May 2026
    _write_geotagged_jpeg(photos_root / "paris" / "p1.jpg", 48.8566, 2.3522, "2026:05:10 09:00:00", (180, 110, 70))
    _write_geotagged_jpeg(photos_root / "paris" / "p2.jpg", 48.8584, 2.2945, "2026:05:10 14:00:00", (190, 120, 80))
    _write_geotagged_jpeg(photos_root / "paris" / "p3.jpg", 48.8606, 2.3376, "2026:05:11 11:00:00", (200, 130, 90))
    _write_geotagged_jpeg(photos_root / "paris" / "p4.jpg", 48.8530, 2.3499, "2026:05:12 16:00:00", (210, 140, 100))
    # Photo from 2025 -> should be ignored when scanning year=2026
    _write_geotagged_jpeg(photos_root / "old" / "old.jpg", 35.6762, 139.6503, "2025:05:10 09:00:00", (90, 90, 90))
    # Photo with NO EXIF -> safely skipped
    Image.new("RGB", (200, 200), (10, 10, 10)).save(photos_root / "no_gps.jpg", format="JPEG")

    provider = LocalFolderProvider(photos_root, cache_path=work_dir / "data" / ".local_exif_cache.json")
    pts = provider.fetch_points(2026)
    assert len(pts) == 7

    # Second scan hits EXIF cache cleanly
    pts_cached = provider.fetch_points(2026)
    assert len(pts_cached) == 7

    cfg = Config(
        source="local",
        local_folder=photos_root,
        year=2026,
        auto_detect_home_base=True,
        min_cluster_photos=3,
        fetch_road_routes=False,
        gpu_photo_ranking=False,
        work_dir=work_dir,
    )
    trip_data = run_stage1(cfg, dry_run=False, provider=provider)
    stops = trip_data["stops"]
    assert len(stops) == 2
    assert "New York" in stops[0]["label"]
    assert stops[1]["city"] == "Paris"
    assert stops[1]["transport_mode"] == "flight"
    assert stops[1]["hero_photo_path"].startswith("assets/photos/")
    assert (work_dir / stops[1]["hero_photo_path"]).exists()
