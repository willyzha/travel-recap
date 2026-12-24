"""Synthetic demo photo provider for zero-config testing & CI."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont

from core.models import PhotoPoint

PALETTES = [
    ((18, 42, 74), (42, 105, 145), (20, 52, 56)),
    ((25, 36, 70), (76, 122, 168), (28, 52, 72)),
    ((46, 32, 72), (186, 102, 78), (64, 44, 58)),
    ((78, 34, 24), (204, 106, 52), (92, 42, 26)),
    ((22, 18, 54), (168, 62, 114), (28, 22, 46)),
    ((58, 28, 42), (212, 128, 116), (52, 34, 42)),
    ((16, 48, 72), (54, 148, 168), (24, 62, 68)),
]

ACCENTS = [
    (255, 214, 138),
    (184, 232, 255),
    (255, 178, 112),
    (255, 198, 120),
    (255, 110, 178),
    (255, 210, 192),
    (168, 245, 255),
]


def generate_scenic_card(
    dest_path: Path,
    city_name: str,
    palette: Tuple[Tuple[int, int, int], Tuple[int, int, int], Tuple[int, int, int]],
    accent: Tuple[int, int, int],
) -> Path:
    """Create a rich gradient landscape placeholder thumbnail (800x600 JPEG)."""
    w, h = 800, 600
    img = Image.new("RGB", (w, h))
    draw = ImageDraw.Draw(img)

    top, mid, bot = palette
    for y in range(h):
        t = y / (h - 1)
        if t < 0.55:
            u = t / 0.55
            r = int(top[0] * (1 - u) + mid[0] * u)
            g = int(top[1] * (1 - u) + mid[1] * u)
            b = int(top[2] * (1 - u) + mid[2] * u)
        else:
            u = (t - 0.55) / 0.45
            r = int(mid[0] * (1 - u) + bot[0] * u)
            g = int(mid[1] * (1 - u) + bot[1] * u)
            b = int(mid[2] * (1 - u) + bot[2] * u)
        draw.line([(0, y), (w, y)], fill=(r, g, b))

    cx, cy = int(w * 0.72), int(h * 0.28)
    for radius in range(110, 15, -8):
        alpha = 1.0 - (radius / 115.0)
        col = tuple(int(mid[i] * (1 - alpha * 0.65) + accent[i] * (alpha * 0.65)) for i in range(3))
        draw.ellipse([cx - radius, cy - radius, cx + radius, cy + radius], fill=col)

    layer1 = [(0, h)]
    for x in range(0, w + 40, 40):
        y = int(h * 0.62 - 65 * math.sin(x * 0.0085 + 0.7) - 25 * math.cos(x * 0.02))
        layer1.append((x, y))
    layer1.append((w, h))
    draw.polygon(layer1, fill=tuple(max(0, int(bot[i] * 0.72)) for i in range(3)))

    layer2 = [(0, h)]
    for x in range(0, w + 30, 30):
        y = int(h * 0.74 - 45 * math.sin(x * 0.011 + 2.3) - 18 * math.sin(x * 0.025))
        layer2.append((x, y))
    layer2.append((w, h))
    draw.polygon(layer2, fill=tuple(max(0, int(bot[i] * 0.45)) for i in range(3)))

    font = ImageFont.load_default()
    draw.text((28, h - 42), f"DEMO • {city_name.upper()}", fill=(240, 244, 248), font=font)

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(dest_path, format="JPEG", quality=92)
    return dest_path


def generate_demo_points(year: int = 2026) -> List[PhotoPoint]:
    """Generate a realistic travel timeline (NYC home base, roadtrips, flights, HSR, and noise)."""
    points: List[PhotoPoint] = []
    pid = 1

    def add_burst(
        lat: float,
        lon: float,
        start: datetime,
        count: int,
        spread_hours: float,
        jitter_deg: float = 0.02,
        fav_index: Optional[int] = None,
    ) -> None:
        nonlocal pid
        for i in range(count):
            frac = i / max(1, count - 1)
            ts = start + timedelta(hours=spread_hours * frac)
            dlat = jitter_deg * math.sin(i * 1.7)
            dlon = jitter_deg * math.cos(i * 2.1)
            points.append(
                PhotoPoint(
                    id=f"demo-asset-{pid:04d}",
                    lat=lat + dlat,
                    lon=lon + dlon,
                    timestamp=ts,
                    is_favorite=(fav_index is not None and i == fav_index),
                )
            )
            pid += 1

    # 1. New York City home base
    add_burst(40.7128, -74.0060, datetime(year, 1, 5, 18, 0, tzinfo=timezone.utc), 14, 24 * 20, 0.03, fav_index=6)
    # 2. Roadtrip to Boston, MA (~305 km)
    add_burst(42.3601, -71.0589, datetime(year, 2, 14, 19, 0, tzinfo=timezone.utc), 8, 40, 0.02, fav_index=3)
    # 3. Return to NYC
    add_burst(40.7200, -74.0000, datetime(year, 2, 20, 16, 0, tzinfo=timezone.utc), 10, 24 * 14, 0.02, fav_index=4)
    # 4. Flight to London, UK (~5,570 km)
    add_burst(51.5074, -0.1278, datetime(year, 4, 10, 12, 0, tzinfo=timezone.utc), 12, 72, 0.02, fav_index=5)
    # 5. Eurostar / regional hop to Paris, France (~345 km)
    add_burst(48.8566, 2.3522, datetime(year, 4, 15, 10, 0, tzinfo=timezone.utc), 10, 48, 0.02, fav_index=4)
    # 6. Return to NYC
    add_burst(40.7128, -74.0060, datetime(year, 4, 22, 20, 0, tzinfo=timezone.utc), 12, 24 * 25, 0.02, fav_index=6)
    # Noise: 2 stray layover photos in Reykjavik (< 3 photos -> discarded)
    add_burst(64.1466, -21.9426, datetime(year, 6, 10, 12, 0, tzinfo=timezone.utc), 2, 1.5, 0.005)
    # 7. Flight to Tokyo, Japan (~10,850 km)
    add_burst(35.6762, 139.6503, datetime(year, 6, 12, 8, 0, tzinfo=timezone.utc), 18, 72, 0.03, fav_index=10)
    # 8. Shinkansen to Kyoto, Japan (~370 km)
    add_burst(35.0116, 135.7681, datetime(year, 6, 16, 10, 0, tzinfo=timezone.utc), 11, 48, 0.02, fav_index=5)
    # 9. Flight home to NYC
    add_burst(40.7128, -74.0060, datetime(year, 6, 22, 22, 0, tzinfo=timezone.utc), 12, 24 * 40, 0.02, fav_index=2)
    return points


class DemoProvider:
    """Synthetic PhotoProvider for --demo mode and automated testing."""

    name = "demo"

    def __init__(self) -> None:
        self._index_counter = 0

    def fetch_points(
        self,
        year: int,
        progress_cb: Optional[Callable[[str, float], None]] = None,
    ) -> List[PhotoPoint]:
        if progress_cb:
            progress_cb("Generating synthetic demo itinerary...", 0.2)
        return generate_demo_points(year)

    def export_thumbnail(self, asset_id: str, dest_path: Path, max_dim: int = 1280) -> Path:
        idx = self._index_counter
        self._index_counter += 1
        return generate_scenic_card(
            dest_path,
            asset_id,
            PALETTES[idx % len(PALETTES)],
            ACCENTS[idx % len(ACCENTS)],
        )

    def smart_search_ranks(
        self,
        query: str,
        taken_after: str,
        taken_before: str,
        size: int = 60,
    ) -> Optional[List[Dict[str, Any]]]:
        return None

    def hydrate_asset_details(self, asset_ids: List[str]) -> Dict[str, Dict[str, Any]]:
        return {}
