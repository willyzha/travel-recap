"""Synthetic demo photo provider for zero-config testing & CI."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw

from core.models import PhotoPoint

PALETTES = [
    ((18, 42, 74), (42, 105, 145), (20, 52, 56)),     # Harbor blue-gold
    ((22, 30, 62), (72, 110, 158), (24, 38, 60)),     # Twilight slate
    ((52, 30, 68), (192, 104, 82), (48, 30, 44)),     # Rose dusk
    ((20, 22, 56), (168, 68, 122), (24, 20, 46)),     # Neon indigo-magenta
    ((64, 30, 38), (214, 124, 96), (44, 24, 32)),     # Vermilion sunset
    ((16, 48, 72), (54, 148, 168), (24, 62, 68)),     # Coastal teal
    ((78, 34, 24), (204, 106, 52), (92, 42, 26)),     # Canyon amber
]

ACCENTS = [
    (255, 214, 138),
    (188, 228, 255),
    (255, 186, 126),
    (255, 134, 192),
    (255, 208, 168),
    (168, 245, 255),
    (255, 198, 120),
]

# Mix of real-world landscape (3:2, 16:9) & portrait (3:4, 2:3) ratios so demo renders
# verify zero-crop aspect-ratio framing across both orientations.
SCENE_SPECS: Dict[str, Tuple[Tuple[int, int], int, str]] = {
    "boston": ((900, 600), 0, "harbor"),      # 3:2 Landscape
    "london": ((600, 800), 1, "clocktower"),  # 3:4 Portrait
    "paris": ((600, 900), 2, "spire"),        # 2:3 Tall Portrait
    "tokyo": ((960, 540), 3, "fuji"),         # 16:9 Wide Landscape
    "kyoto": ((600, 800), 4, "pagoda"),       # 3:4 Portrait
    "nyc": ((900, 600), 5, "harbor"),         # 3:2 Landscape
}


def generate_scenic_card(
    dest_path: Path,
    city_name: str,
    palette: Tuple[Tuple[int, int, int], Tuple[int, int, int], Tuple[int, int, int]],
    accent: Tuple[int, int, int],
    size: Tuple[int, int] = (900, 600),
    scene: str = "harbor",
) -> Path:
    """Create a rich, uncropped scenic placeholder photo in landscape or portrait orientation."""
    w, h = size
    img = Image.new("RGB", (w, h))
    draw = ImageDraw.Draw(img)

    top, mid, bot = palette
    horizon_frac = 0.62 if h <= w else 0.66
    for y in range(h):
        t = y / max(1, h - 1)
        if t < horizon_frac:
            u = t / horizon_frac
            r = int(top[0] * (1 - u) + mid[0] * u)
            g = int(top[1] * (1 - u) + mid[1] * u)
            b = int(top[2] * (1 - u) + mid[2] * u)
        else:
            u = (t - horizon_frac) / max(0.01, 1.0 - horizon_frac)
            r = int(mid[0] * (1 - u) + bot[0] * u)
            g = int(mid[1] * (1 - u) + bot[1] * u)
            b = int(mid[2] * (1 - u) + bot[2] * u)
        draw.line([(0, y), (w, y)], fill=(r, g, b))

    # Subtle twilight stars in upper sky
    for i in range(28):
        sx = int(((i * 97 + 41) % 100) / 100.0 * w)
        sy = int(((i * 53 + 13) % 100) / 100.0 * (h * 0.38))
        sr = 1 if i % 3 else 2
        draw.ellipse([sx - sr, sy - sr, sx + sr, sy + sr], fill=(242, 245, 255))

    # Sun / moon glow
    cx = int(w * (0.68 if scene in {"harbor", "clocktower"} else 0.50 if scene in {"spire", "fuji"} else 0.34))
    cy = int(h * (0.34 if h > w else 0.36))
    max_r = int(min(w, h) * 0.24)
    min_r = max(10, int(min(w, h) * 0.045))
    for radius in range(max_r, min_r, -max(3, max_r // 16)):
        alpha = 1.0 - (radius / max(1.0, float(max_r + 6)))
        col = tuple(int(mid[i] * (1 - alpha * 0.72) + accent[i] * (alpha * 0.72)) for i in range(3))
        draw.ellipse([cx - radius, cy - radius, cx + radius, cy + radius], fill=col)
    draw.ellipse([cx - min_r, cy - min_r, cx + min_r, cy + min_r], fill=accent)

    dark1 = tuple(max(0, int(bot[i] * 0.72)) for i in range(3))
    dark2 = tuple(max(0, int(bot[i] * 0.44)) for i in range(3))
    dark3 = tuple(max(0, int(bot[i] * 0.26)) for i in range(3))

    # Distant rolling ridge
    hy = int(h * horizon_frac)
    if scene == "fuji":
        # Iconic Mount Fuji snow-capped volcanic cone silhouette
        peak_x, peak_y = int(w * 0.50), int(h * 0.27)
        cone = [
            (0, h),
            (0, hy + 18),
            (int(w * 0.16), hy - 8),
            (int(w * 0.36), int(h * 0.44)),
            (peak_x - int(w * 0.045), peak_y),
            (peak_x + int(w * 0.045), peak_y),
            (int(w * 0.64), int(h * 0.44)),
            (int(w * 0.84), hy - 6),
            (w, hy + 14),
            (w, h),
        ]
        draw.polygon(cone, fill=dark2)
        snow = [
            (peak_x - int(w * 0.045), peak_y),
            (peak_x + int(w * 0.045), peak_y),
            (peak_x + int(w * 0.095), int(h * 0.37)),
            (peak_x + int(w * 0.04), int(h * 0.345)),
            (peak_x, int(h * 0.375)),
            (peak_x - int(w * 0.045), int(h * 0.345)),
            (peak_x - int(w * 0.095), int(h * 0.37)),
        ]
        draw.polygon(snow, fill=(242, 236, 248))
    else:
        ridge1 = [(0, h)]
        step = max(20, w // 22)
        for x in range(0, w + step, step):
            y = int(hy - h * 0.07 * math.sin(x * 0.009 + 0.7) - h * 0.03 * math.cos(x * 0.021))
            ridge1.append((x, y))
        ridge1.append((w, h))
        draw.polygon(ridge1, fill=dark1)

    # Scene-specific architectural landmark silhouette (scaled cleanly for portrait or landscape)
    if scene == "spire":
        # Tapered Parisian tower centered in tall 2:3 portrait
        tx = int(w * 0.50)
        base_y = int(h * 0.77)
        top_y = int(h * 0.14)
        tower = [
            (tx - int(w * 0.24), base_y),
            (tx - int(w * 0.07), int(h * 0.46)),
            (tx - int(w * 0.022), top_y + 24),
            (tx, top_y),
            (tx + int(w * 0.022), top_y + 24),
            (tx + int(w * 0.07), int(h * 0.46)),
            (tx + int(w * 0.24), base_y),
        ]
        draw.polygon(tower, fill=dark3)
        # Base arch cutout
        arch_r = int(w * 0.11)
        draw.pieslice([tx - arch_r, base_y - arch_r, tx + arch_r, base_y + arch_r], 180, 360, fill=mid)
        # Observation decks
        for frac, half_w in ((0.61, 0.14), (0.47, 0.085)):
            dy = int(h * frac)
            hw = int(w * half_w)
            draw.rectangle([tx - hw, dy - 5, tx + hw, dy + 6], fill=dark3)
    elif scene == "clocktower":
        # London twilight skyline + clock tower in 3:4 portrait
        base_y = int(h * 0.75)
        tx = int(w * 0.42)
        tw = int(w * 0.12)
        draw.rectangle([tx - tw // 2, int(h * 0.26), tx + tw // 2, base_y], fill=dark3)
        draw.polygon([(tx - tw // 2 - 4, int(h * 0.26)), (tx, int(h * 0.13)), (tx + tw // 2 + 4, int(h * 0.26))], fill=dark3)
        # Glowing clock dial
        cr = int(tw * 0.34)
        ccy = int(h * 0.32)
        draw.ellipse([tx - cr, ccy - cr, tx + cr, ccy + cr], fill=accent)
        # Palace & bridge wing
        draw.rectangle([int(w * 0.08), int(h * 0.60), int(w * 0.88), base_y], fill=dark2)
    elif scene == "pagoda":
        # Kyoto five-tier pagoda silhouette in 3:4 portrait
        px = int(w * 0.56)
        base_y = int(h * 0.78)
        for tier in range(5):
            ty = base_y - int((tier + 1) * h * 0.105)
            body_w = int(w * (0.14 - tier * 0.014))
            eave_w = int(w * (0.24 - tier * 0.022))
            draw.rectangle([px - body_w, ty, px + body_w, ty + int(h * 0.085)], fill=dark3)
            eave = [
                (px - eave_w, ty + 6),
                (px - body_w, ty - 14),
                (px + body_w, ty - 14),
                (px + eave_w, ty + 6),
            ]
            draw.polygon(eave, fill=dark3)
        draw.rectangle([px - 3, int(h * 0.15), px + 3, base_y - int(5 * h * 0.105)], fill=dark3)
    elif scene == "harbor":
        # Waterfront skyline silhouette in 3:2 landscape
        base_y = int(h * 0.72)
        buildings = [
            (0.08, 0.15, 0.56), (0.16, 0.23, 0.44), (0.24, 0.31, 0.50),
            (0.32, 0.40, 0.38), (0.41, 0.47, 0.48), (0.49, 0.57, 0.41),
            (0.59, 0.66, 0.52), (0.68, 0.76, 0.46), (0.78, 0.86, 0.55),
        ]
        for x0, x1, y0 in buildings:
            draw.rectangle([int(w * x0), int(h * y0), int(w * x1), base_y], fill=dark2)

    # Foreground water / hill band with subtle accent reflections
    fg_y = int(h * (0.74 if h <= w else 0.76))
    draw.rectangle([0, fg_y, w, h], fill=dark3)
    for k in range(14):
        ry = fg_y + int((k + 1) * (h - fg_y) / 16.0)
        half_len = int(w * (0.16 - k * 0.008))
        if half_len > 8:
            shimmer = tuple(int(dark3[i] * 0.55 + accent[i] * 0.45) for i in range(3))
            draw.line([(cx - half_len, ry), (cx + half_len, ry)], fill=shimmer, width=2)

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

    # 1. New York City home base (1..14)
    add_burst(40.7128, -74.0060, datetime(year, 1, 5, 18, 0, tzinfo=timezone.utc), 14, 24 * 20, 0.03, fav_index=6)
    # 2. Roadtrip to Boston, MA (~305 km) (15..22)
    add_burst(42.3601, -71.0589, datetime(year, 2, 14, 19, 0, tzinfo=timezone.utc), 8, 40, 0.02, fav_index=3)
    # 3. Return to NYC (23..32)
    add_burst(40.7200, -74.0000, datetime(year, 2, 20, 16, 0, tzinfo=timezone.utc), 10, 24 * 14, 0.02, fav_index=4)
    # 4. Flight to London, UK (~5,570 km) (33..44)
    add_burst(51.5074, -0.1278, datetime(year, 4, 10, 12, 0, tzinfo=timezone.utc), 12, 72, 0.02, fav_index=5)
    # 5. Eurostar / regional hop to Paris, France (~345 km) (45..54)
    add_burst(48.8566, 2.3522, datetime(year, 4, 15, 10, 0, tzinfo=timezone.utc), 10, 48, 0.02, fav_index=4)
    # 6. Return to NYC (55..66)
    add_burst(40.7128, -74.0060, datetime(year, 4, 22, 20, 0, tzinfo=timezone.utc), 12, 24 * 25, 0.02, fav_index=6)
    # Noise: 2 stray layover photos in Reykjavik (< 3 photos -> discarded) (67..68)
    add_burst(64.1466, -21.9426, datetime(year, 6, 10, 12, 0, tzinfo=timezone.utc), 2, 1.5, 0.005)
    # 7. Flight to Tokyo, Japan (~10,850 km) (69..86)
    add_burst(35.6762, 139.6503, datetime(year, 6, 12, 8, 0, tzinfo=timezone.utc), 18, 72, 0.03, fav_index=10)
    # 8. Shinkansen to Kyoto, Japan (~370 km) (87..97)
    add_burst(35.0116, 135.7681, datetime(year, 6, 16, 10, 0, tzinfo=timezone.utc), 11, 48, 0.02, fav_index=5)
    # 9. Flight home to NYC (98..109)
    add_burst(40.7128, -74.0060, datetime(year, 6, 22, 22, 0, tzinfo=timezone.utc), 12, 24 * 40, 0.02, fav_index=2)
    return points


def _scene_key_for_asset(asset_id: str) -> str:
    try:
        num = int(asset_id.rsplit("-", 1)[-1])
    except Exception:
        return "harbor"
    if 15 <= num <= 22:
        return "boston"
    if 33 <= num <= 44:
        return "london"
    if 45 <= num <= 54:
        return "paris"
    if 69 <= num <= 86:
        return "tokyo"
    if 87 <= num <= 97:
        return "kyoto"
    return "nyc"


class DemoProvider:
    """Synthetic PhotoProvider for --demo mode and automated testing."""

    name = "demo"

    def __init__(self, year: int = 2026) -> None:
        self.year = year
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
        key = _scene_key_for_asset(asset_id)
        size, pal_idx, scene = SCENE_SPECS.get(key, ((900, 600), self._index_counter % len(PALETTES), "harbor"))
        self._index_counter += 1
        return generate_scenic_card(
            dest_path,
            asset_id,
            PALETTES[pal_idx % len(PALETTES)],
            ACCENTS[pal_idx % len(ACCENTS)],
            size=size,
            scene=scene,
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
