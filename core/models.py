"""Shared data models and spherical geometry helpers for Travel Recap."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Tuple

from core.config import HomeBase

EARTH_RADIUS_KM = 6371.0088
KM_TO_MILES = 0.621371192


@dataclass
class PhotoPoint:
    id: str
    lat: float
    lon: float
    timestamp: datetime
    is_favorite: bool = False
    asset_type: str = "IMAGE"
    file_name: str = ""
    width: int = 0
    height: int = 0
    people_ids: Tuple[str, ...] = ()
    people_names: Tuple[str, ...] = ()
    people_count: Optional[int] = None
    source_path: Optional[Path] = None


@dataclass
class RawCluster:
    points: list[PhotoPoint] = field(default_factory=list)
    home_base_idx: Optional[int] = None
    home_base: Optional[HomeBase] = None

    @property
    def centroid(self) -> Tuple[float, float]:
        if self.home_base is not None:
            return (self.home_base.lat, self.home_base.lon)
        n = len(self.points)
        return (
            sum(p.lat for p in self.points) / n,
            sum(p.lon for p in self.points) / n,
        )

    @property
    def start_time(self) -> datetime:
        return self.points[0].timestamp

    @property
    def end_time(self) -> datetime:
        return self.points[-1].timestamp


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two (lat, lon) points in kilometres."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    return 2.0 * EARTH_RADIUS_KM * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def parse_iso_timestamp(value: str) -> datetime:
    """Parse an ISO-8601 timestamp string into a UTC-aware datetime."""
    cleaned = value.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_distance(km: float, units: str = "km") -> Tuple[float, str]:
    """Convert a kilometre distance to the requested display unit ('km' or 'mi')."""
    if str(units).lower() == "mi":
        return km * KM_TO_MILES, "mi"
    return km, "km"
