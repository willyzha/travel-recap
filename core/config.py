"""Centralized configuration loader for Travel Recap (Immich-agnostic)."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

from dotenv import load_dotenv

IS_FROZEN = bool(getattr(sys, "frozen", False))
if IS_FROZEN and hasattr(sys, "_MEIPASS"):
    PROJECT_ROOT = Path(sys._MEIPASS)  # type: ignore[attr-defined]
    CORE_DIR = PROJECT_ROOT / "core"
    _WRITABLE_ROOT = Path.home() / ".cache" / "travel-recap"
else:
    CORE_DIR = Path(__file__).resolve().parent
    PROJECT_ROOT = CORE_DIR.parent
    _WRITABLE_ROOT = PROJECT_ROOT

DATA_DIR = _WRITABLE_ROOT / "data"
PHOTOS_DIR = _WRITABLE_ROOT / "assets" / "photos"
RENDERER_DIR = CORE_DIR / "renderer"
OUTPUT_DIR = _WRITABLE_ROOT / "output"


@dataclass(frozen=True)
class HomeBase:
    name: str
    lat: float
    lon: float
    radius_km: float = 55.0


DEFAULT_HOME_BASES: List[HomeBase] = [
    HomeBase(name="New York City, NY", lat=40.7128, lon=-74.0060, radius_km=55.0),
]


def _parse_bool(value: Optional[str], default: bool = False) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def _parse_resolution(value: str) -> Tuple[int, int]:
    cleaned = value.strip().lower()
    if "x" not in cleaned:
        raise ValueError(
            f"Invalid OUTPUT_RESOLUTION '{value}'. Expected WIDTHxHEIGHT (e.g. 1080x1920 or 1920x1080)."
        )
    w_str, h_str = cleaned.split("x", 1)
    width, height = int(w_str), int(h_str)
    if width < 320 or height < 320:
        raise ValueError(f"Resolution {width}x{height} is too small.")
    if width % 2 != 0 or height % 2 != 0:
        raise ValueError(f"Resolution {width}x{height} must have even width and height for H.264.")
    return width, height


def _parse_home_bases(raw: Optional[str]) -> List[HomeBase]:
    if not raw or not raw.strip():
        return list(DEFAULT_HOME_BASES)
    parsed = json.loads(raw)
    if not isinstance(parsed, list):
        raise ValueError("HOME_BASES_JSON must be a JSON array of home-base objects.")
    bases: List[HomeBase] = []
    for item in parsed:
        bases.append(
            HomeBase(
                name=str(item["name"]),
                lat=float(item["lat"]),
                lon=float(item["lon"]),
                radius_km=float(item.get("radius_km", 55.0)),
            )
        )
    return bases


@dataclass
class Config:
    source: str = "local"  # "local" | "immich" | "demo"
    local_folder: Optional[Path] = None
    immich_url: str = "http://localhost:2283"
    immich_api_key: str = ""
    immich_bearer_token: str = ""
    year: int = 2026
    title_text: str = "2026 Travel Recap"
    subtitle_text: str = "Willy"
    include_partners: bool = False
    output_width: int = 1080
    output_height: int = 1920
    fps: int = 30
    duration_sec: float = 50.0
    intro_sec: float = 2.5
    outro_sec: float = 18.0
    use_nvenc: bool = False
    use_gpu_webgl: Optional[bool] = None  # None = auto (D3D11 on Windows, Metal on macOS, EGL when use_nvenc on Linux)
    audio_path: Optional[Path] = None
    home_bases: List[HomeBase] = field(default_factory=lambda: list(DEFAULT_HOME_BASES))
    secondary_home_bases: List[HomeBase] = field(default_factory=list)
    auto_detect_home_base: bool = False
    home_base_radius_km: float = 55.0
    cluster_distance_km: float = 75.0
    cluster_time_hours: float = 72.0
    min_cluster_photos: int = 8
    min_trip_distance_km: float = 200.0
    start_from_home_base: bool = True
    flight_threshold_km: float = 500.0
    photo_people_mode: str = "any"  # "any" | "me" | "no_people"
    person_name: str = ""
    person_id: str = ""
    theme: str = "editorial"  # "editorial" | "apple"
    units: str = "km"  # "km" | "mi"
    basemap: str = "esri"  # "esri" (Bright Sunlit) | "physical" (Light-Green Physical) | "sentinel" (Bright Sentinel-2) | "sentinel_dark" (Classic Dark)
    show_photos: bool = True
    skip_home_base_photos: bool = True
    fetch_road_routes: bool = True
    gpu_photo_ranking: bool = False
    gpu_worker_host: str = "gpu-worker"
    work_dir: Optional[Path] = None
    trip_data_path: Path = DATA_DIR / "trip_data.json"
    photos_dir: Path = PHOTOS_DIR
    output_dir: Path = OUTPUT_DIR

    def __post_init__(self) -> None:
        if self.work_dir is not None:
            wd = Path(self.work_dir).expanduser().resolve()
            self.work_dir = wd
            if self.trip_data_path == DATA_DIR / "trip_data.json":
                self.trip_data_path = wd / "data" / "trip_data.json"
            if self.photos_dir == PHOTOS_DIR:
                self.photos_dir = wd / "assets" / "photos"
            if self.output_dir == OUTPUT_DIR:
                self.output_dir = wd / "output"

    @property
    def data_dir(self) -> Path:
        return self.trip_data_path.parent

    @property
    def candidates_dir(self) -> Path:
        return self.photos_dir.parent / "candidates"

    @property
    def resolution_str(self) -> str:
        return f"{self.output_width}x{self.output_height}"

    @property
    def is_portrait(self) -> bool:
        return self.output_height > self.output_width

    @property
    def output_video_path(self) -> Path:
        suffix = "" if self.show_photos else "-map-only"
        return self.output_dir / f"travel-recap-{self.year}-{self.resolution_str}-{self.theme}{suffix}.mp4"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.photos_dir.mkdir(parents=True, exist_ok=True)
        self.output_dir.mkdir(parents=True, exist_ok=True)


def load_config(env_path: Optional[Path] = None) -> Config:
    """Load configuration from .env file and environment variables."""
    target_env = env_path or (PROJECT_ROOT / ".env")
    if target_env.exists():
        load_dotenv(target_env, override=False)

    width, height = _parse_resolution(os.getenv("OUTPUT_RESOLUTION", "1080x1920"))
    year = int(os.getenv("YEAR", "2026"))
    fps = int(os.getenv("FPS", "30"))
    duration_sec = float(os.getenv("DURATION_SEC", "50"))
    intro_sec = float(os.getenv("INTRO_SEC", "2.5"))
    outro_sec = float(os.getenv("OUTRO_SEC", "18.0"))

    if intro_sec + outro_sec >= duration_sec:
        raise ValueError(
            f"INTRO_SEC ({intro_sec}) + OUTRO_SEC ({outro_sec}) must be less than DURATION_SEC ({duration_sec})."
        )

    audio_raw = os.getenv("AUDIO_PATH", "").strip()
    audio_path = Path(audio_raw).expanduser().resolve() if audio_raw else None

    local_folder_raw = os.getenv("LOCAL_PHOTO_FOLDER", "").strip()
    local_folder = Path(local_folder_raw).expanduser().resolve() if local_folder_raw else None

    immich_api_key = os.getenv("IMMICH_API_KEY", "").strip()
    default_source = "immich" if (immich_api_key and immich_api_key != "your_immich_api_key_here") else "local"
    source = os.getenv("PHOTO_SOURCE", default_source).strip().lower() or default_source
    if source not in {"local", "immich", "demo"}:
        raise ValueError(f"Invalid PHOTO_SOURCE '{source}'. Expected one of: local, immich, demo.")

    subtitle_text = os.getenv("SUBTITLE_TEXT", "Willy").strip()
    people_mode = os.getenv("PHOTO_PEOPLE_MODE", "any").strip().lower()
    if people_mode not in {"any", "me", "no_people"}:
        raise ValueError(
            f"Invalid PHOTO_PEOPLE_MODE '{people_mode}'. Expected one of: any, me, no_people."
        )
    person_name = os.getenv("PERSON_NAME", "").strip() or subtitle_text
    person_id = os.getenv("PERSON_ID", "").strip()

    theme = os.getenv("THEME", "editorial").strip().lower() or "editorial"
    if theme not in {"editorial", "apple"}:
        raise ValueError(f"Invalid THEME '{theme}'. Expected one of: editorial, apple.")

    units = os.getenv("UNITS", "km").strip().lower() or "km"
    if units not in {"km", "mi"}:
        raise ValueError(f"Invalid UNITS '{units}'. Expected one of: km, mi.")

    basemap = os.getenv("BASEMAP", "esri").strip().lower() or "esri"
    if basemap not in {"esri", "physical", "sentinel", "sentinel_dark"}:
        raise ValueError(f"Invalid BASEMAP '{basemap}'. Expected one of: esri, physical, sentinel, sentinel_dark.")

    return Config(
        source=source,
        local_folder=local_folder,
        immich_url=os.getenv("IMMICH_URL", "http://localhost:2283").rstrip("/"),
        immich_api_key=immich_api_key,
        year=year,
        title_text=os.getenv("TITLE_TEXT", f"{year} Travel Recap").strip(),
        subtitle_text=subtitle_text,
        include_partners=_parse_bool(os.getenv("INCLUDE_PARTNERS"), default=False),
        output_width=width,
        output_height=height,
        fps=fps,
        duration_sec=duration_sec,
        intro_sec=intro_sec,
        outro_sec=outro_sec,
        use_nvenc=_parse_bool(os.getenv("USE_NVENC"), default=False),
        use_gpu_webgl=(
            _parse_bool(os.getenv("USE_GPU_WEBGL"))
            if os.getenv("USE_GPU_WEBGL", "").strip() != ""
            else None
        ),
        audio_path=audio_path,
        home_bases=_parse_home_bases(os.getenv("HOME_BASES_JSON")),
        auto_detect_home_base=_parse_bool(os.getenv("AUTO_DETECT_HOME_BASE"), default=False),
        home_base_radius_km=float(os.getenv("HOME_BASE_RADIUS_KM", "55")),
        cluster_distance_km=float(os.getenv("CLUSTER_DISTANCE_KM", "75")),
        cluster_time_hours=float(os.getenv("CLUSTER_TIME_HOURS", "72")),
        min_cluster_photos=int(os.getenv("MIN_CLUSTER_PHOTOS", "8")),
        min_trip_distance_km=float(os.getenv("MIN_TRIP_DISTANCE_KM", "200")),
        start_from_home_base=_parse_bool(os.getenv("START_FROM_HOME_BASE"), default=True),
        flight_threshold_km=float(os.getenv("FLIGHT_THRESHOLD_KM", "500")),
        photo_people_mode=people_mode,
        person_name=person_name,
        person_id=person_id,
        theme=theme,
        units=units,
        basemap=basemap,
        show_photos=_parse_bool(os.getenv("SHOW_PHOTOS"), default=True),
        skip_home_base_photos=_parse_bool(os.getenv("SKIP_HOME_BASE_PHOTOS"), default=True),
        fetch_road_routes=_parse_bool(os.getenv("FETCH_ROAD_ROUTES"), default=True),
        gpu_photo_ranking=_parse_bool(os.getenv("GPU_PHOTO_RANKING"), default=False),
        gpu_worker_host=os.getenv("GPU_WORKER_HOST", "gpu-worker").strip() or "gpu-worker",
    )
