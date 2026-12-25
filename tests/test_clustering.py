"""Unit tests for core clustering, auto home-base detection, HSR rail, units, and map-only mode."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.clustering import (
    _classify_transit_mode,
    _lookup_major_city_offline,
    build_trip_data,
    build_trip_data_from_itinerary,
    cluster_points,
    detect_primary_home_base,
    format_itinerary_table,
    search_cities_offline,
)
from core.config import Config, DEFAULT_HOME_BASES, HomeBase
from core.models import PhotoPoint, haversine_km
from core.providers.demo import generate_demo_points


def _test_config() -> Config:
    return Config(
        source="demo",
        year=2026,
        title_text="2026 Travel Recap",
        subtitle_text="Willy",
        home_bases=list(DEFAULT_HOME_BASES),
        min_cluster_photos=3,
        min_trip_distance_km=0.0,
        start_from_home_base=False,
        skip_home_base_photos=False,
    )


def test_default_home_base_is_nyc() -> None:
    assert DEFAULT_HOME_BASES[0].name == "New York City, NY"
    dist = haversine_km(40.7128, -74.0060, 42.3601, -71.0589)  # NYC -> Boston
    assert 295 < dist < 320


def test_home_base_collapsing_and_two_bases_preserved() -> None:
    t0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    bases = [
        HomeBase(name="New York City, NY", lat=40.7128, lon=-74.0060, radius_km=35.0),
        HomeBase(name="Chicago, IL", lat=41.8781, lon=-87.6298, radius_km=35.0),
    ]
    pts = [
        PhotoPoint("n1", 40.7128, -74.0060, t0),
        PhotoPoint("n2", 40.7580, -73.9855, t0 + timedelta(days=3)),
        PhotoPoint("n3", 40.6782, -73.9442, t0 + timedelta(days=7), is_favorite=True),
        # 2 stray noise photos in Pittsburgh (< 3 -> discarded)
        PhotoPoint("noise1", 40.4406, -79.9959, t0 + timedelta(days=8)),
        PhotoPoint("noise2", 40.4410, -79.9950, t0 + timedelta(days=8, hours=1)),
        # More NYC photos -> merge back into first NYC anchor
        PhotoPoint("n4", 40.7200, -74.0010, t0 + timedelta(days=12)),
        # Trip to Chicago (second home base) -> preserved!
        PhotoPoint("c1", 41.8781, -87.6298, t0 + timedelta(days=20)),
        PhotoPoint("c2", 41.8800, -87.6250, t0 + timedelta(days=21), is_favorite=True),
        # Return to NYC
        PhotoPoint("n5", 40.7128, -74.0060, t0 + timedelta(days=25)),
    ]

    clusters = cluster_points(pts, bases)
    assert len(clusters) == 3
    assert clusters[0].home_base.name == "New York City, NY"
    assert len(clusters[0].points) == 4
    assert clusters[1].home_base.name == "Chicago, IL"
    assert clusters[2].home_base.name == "New York City, NY"

    cfg = _test_config()
    cfg.home_bases = bases
    data = build_trip_data(pts, cfg)
    assert data["summary"]["total_flights"] == 2
    assert data["stops"][0]["hero_photo_id"] == "n3"
    assert data["stops"][1]["hero_photo_id"] == "c2"


def test_auto_detect_home_base_and_city_search() -> None:
    pts = generate_demo_points(2026)
    hb = detect_primary_home_base(pts)
    assert hb is not None
    assert "New York" in hb.name

    found = search_cities_offline("Tokyo")
    assert any("Tokyo" in c["label"] for c in found)


def test_demo_dataset_full_pipeline_and_miles_units() -> None:
    cfg = _test_config()
    cfg.units = "mi"
    pts = generate_demo_points(2026)
    data = build_trip_data(pts, cfg)

    labels = [s["label"] for s in data["stops"]]
    assert all("Reykjavik" not in lbl for lbl in labels)
    assert data["units"] == "mi"
    assert data["summary"]["total_flights"] >= 4
    assert "Tokyo" in data["summary"]["furthest_stop"]["city"] or "Kyoto" in data["summary"]["furthest_stop"]["city"]

    table = format_itinerary_table(data)
    assert "2026 Travel Recap" in table
    assert "Dist(mi)" in table
    assert " mi  |" in table


def test_high_speed_rail_detection_and_symmetry(tmp_path: Path) -> None:
    t0 = datetime(2025, 10, 18, 8, 0, tzinfo=timezone.utc)
    pts = [
        PhotoPoint("sh1", 31.2304, 121.4737, t0),
        PhotoPoint("sh2", 31.2350, 121.4800, t0 + timedelta(hours=4)),
        PhotoPoint("sh3", 31.2400, 121.4700, t0 + timedelta(hours=8)),
        PhotoPoint("bj1", 39.9042, 116.4074, t0 + timedelta(days=2)),
        PhotoPoint("bj2", 39.9100, 116.4100, t0 + timedelta(days=3)),
        PhotoPoint("bj3", 39.9000, 116.4000, t0 + timedelta(days=4)),
        PhotoPoint("hsr1", 36.6512, 117.1201, t0 + timedelta(days=4, hours=1, minutes=40)),
        PhotoPoint("sh4", 31.2304, 121.4737, t0 + timedelta(days=4, hours=4, minutes=28)),
        PhotoPoint("sh5", 31.2320, 121.4750, t0 + timedelta(days=4, hours=6)),
        PhotoPoint("sh6", 31.2330, 121.4760, t0 + timedelta(days=4, hours=8)),
    ]

    cfg = _test_config()
    cfg.year = 2025
    data = build_trip_data(pts, cfg)
    stops = data["stops"]
    assert len(stops) == 3
    assert stops[1]["transport_mode"] == "train"
    assert stops[2]["transport_mode"] == "train"
    assert data["summary"]["total_trains"] == 2

    itin = {
        "title": "2025 Travel Recap",
        "subtitle": "",
        "year": 2025,
        "stops": [
            {"label": "Shanghai, China", "start_date": "2025-10-18", "end_date": "2025-10-19", "mode": "start", "show_photo": True},
            {"label": "Beijing, China", "start_date": "2025-10-20", "end_date": "2025-10-22", "mode": "hsr", "show_photo": True},
        ],
    }
    itin_path = tmp_path / "itin.json"
    itin_path.write_text(json.dumps(itin), encoding="utf-8")
    manual = build_trip_data_from_itinerary(itin_path, pts, cfg)
    assert manual["stops"][1]["transport_mode"] == "train"
    assert manual["stops"][1]["country_code"] == "CN"
    assert manual["summary"]["total_trains"] == 1


def test_map_only_no_photos_mode(tmp_path: Path) -> None:
    cfg = _test_config()
    cfg.show_photos = False
    assert cfg.output_video_path.name.endswith("-map-only.mp4")

    pts = generate_demo_points(2026)
    data = build_trip_data(pts, cfg)
    assert data["show_photos"] is False
    assert all(s["skip_photo"] is True for s in data["stops"])
    assert all(s["hero_photo_id"] is None for s in data["stops"])

    itin = {
        "title": "2026 Travel Recap",
        "subtitle": "",
        "year": 2026,
        "stops": [
            {"label": "New York City, NY", "start_date": "2026-01-05", "end_date": "2026-01-20", "mode": "start", "show_photo": False},
            {"label": "Tokyo, Japan", "start_date": "2026-06-12", "end_date": "2026-06-14", "mode": "flight", "show_photo": True, "photo_id": "pinned-123"},
        ],
    }
    itin_path = tmp_path / "itin_nophoto.json"
    itin_path.write_text(json.dumps(itin), encoding="utf-8")
    manual = build_trip_data_from_itinerary(itin_path, pts, cfg)
    assert manual["show_photos"] is False
    assert manual["stops"][1]["skip_photo"] is True
    assert manual["stops"][1]["country_code"] == "JP"


def test_metro_rollup_and_consecutive_same_city_merge() -> None:
    # Metro rollup resolves immediate suburbs to major recognizable cities without swallowing distinct resorts
    assert _lookup_major_city_offline(47.6769, -122.2060)["name"] == "Seattle"
    assert _lookup_major_city_offline(36.0945, -115.1827)["name"] == "Las Vegas"
    assert _lookup_major_city_offline(46.0207, 7.7491)["name"] == "Zermatt"
    assert _lookup_major_city_offline(50.0946, -122.8897)["name"] == "Whistler"

    # Consecutive stays in the same metro across a 6-day photo gap must merge into 1 stop
    t0 = datetime(2026, 4, 1, 12, 0, tzinfo=timezone.utc)
    pts = [
        *[PhotoPoint(f"ny{i}", 40.7128, -74.0060, t0 + timedelta(hours=i)) for i in range(10)],
        # First burst in Salt Lake City suburb (Millcreek)
        *[PhotoPoint(f"slcA{i}", 40.6869, -111.8758, t0 + timedelta(days=5, hours=i)) for i in range(10)],
        # Second burst 6 days later in downtown Salt Lake City (only ~8 km away, > 72h gap)
        *[PhotoPoint(f"slcB{i}", 40.7608, -111.8910, t0 + timedelta(days=11, hours=i)) for i in range(10)],
        *[PhotoPoint(f"nyB{i}", 40.7128, -74.0060, t0 + timedelta(days=15, hours=i)) for i in range(10)],
    ]
    cfg = Config(source="demo", year=2026, home_bases=list(DEFAULT_HOME_BASES))
    data = build_trip_data(pts, cfg)
    labels = [s["label"] for s in data["stops"]]
    assert labels == ["New York City, NY", "Salt Lake City, UT", "New York City, NY"]
    assert data["stops"][1]["photo_count"] == 20
    assert data["stops"][1]["uid"]


def test_smart_transit_classification_train_vs_roadtrip_vs_flight() -> None:
    # 1. Same-day TGV Paris -> Lyon (392 km in 2.1h vs ~5.2h drive) -> train with zero mid-trip photos
    assert _classify_transit_mode(
        prev_cc="FR", curr_cc="FR", prev_region="IDF", curr_region="ARA",
        lat1=48.8566, lon1=2.3522, lat2=45.7640, lon2=4.8357,
        direct_km=392.0, dt_hours=2.1, is_hsr_kinematic=False,
        corridor_waypoints=[], flight_threshold_km=500.0, fetch_osrm=False,
    ) == "train"

    # 2. Same-day Paris -> Lyon taken leisurely over 6.5h -> drive (roadtrip)
    assert _classify_transit_mode(
        prev_cc="FR", curr_cc="FR", prev_region="IDF", curr_region="ARA",
        lat1=48.8566, lon1=2.3522, lat2=45.7640, lon2=4.8357,
        direct_km=392.0, dt_hours=6.5, is_hsr_kinematic=False,
        corridor_waypoints=[], flight_threshold_km=500.0, fetch_osrm=False,
    ) == "drive"

    # 3. Eurostar London -> Paris (344 km, overnight photo gap) -> train
    assert _classify_transit_mode(
        prev_cc="GB", curr_cc="FR", prev_region="UK", curr_region="FR",
        lat1=51.5074, lon1=-0.1278, lat2=48.8566, lon2=2.3522,
        direct_km=344.0, dt_hours=18.0, is_hsr_kinematic=False,
        corridor_waypoints=[], flight_threshold_km=500.0, fetch_osrm=False,
    ) == "train"

    # 4. Shinkansen Tokyo -> Kyoto (370 km, overnight photo gap) -> train
    assert _classify_transit_mode(
        prev_cc="JP", curr_cc="JP", prev_region="JP", curr_region="JP",
        lat1=35.6762, lon1=139.6503, lat2=35.0116, lon2=135.7681,
        direct_km=370.0, dt_hours=18.0, is_hsr_kinematic=False,
        corridor_waypoints=[], flight_threshold_km=500.0, fetch_osrm=False,
    ) == "train"

    # 5. Fast short-haul flight LA -> Las Vegas (370 km in 0.85h = 435 km/h) -> flight despite <= 500 km
    assert _classify_transit_mode(
        prev_cc="US", curr_cc="US", prev_region="CA", curr_region="NV",
        lat1=34.0522, lon1=-118.2437, lat2=36.1699, lon2=-115.1398,
        direct_km=370.0, dt_hours=0.85, is_hsr_kinematic=False,
        corridor_waypoints=[], flight_threshold_km=500.0, fetch_osrm=False,
    ) == "flight"

    # 6. Long roadtrip Seattle -> Boise (650 km with highway stops) -> drive despite > 500 km
    assert _classify_transit_mode(
        prev_cc="US", curr_cc="US", prev_region="WA", curr_region="ID",
        lat1=47.6062, lon1=-122.3321, lat2=43.6150, lon2=-116.2023,
        direct_km=650.0, dt_hours=8.5, is_hsr_kinematic=False,
        corridor_waypoints=[(-118.7886, 45.6721)], flight_threshold_km=500.0, fetch_osrm=False,
    ) == "drive"
