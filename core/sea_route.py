"""Offline water-only maritime routing for Cruise legs (powered by Eurostat Marnet via `searoute`)."""

from __future__ import annotations

import math
from typing import Dict, List, Optional, Tuple

from core.models import haversine_km


def _wrap_lon(lon: float) -> float:
    return ((lon + 180.0) % 360.0) - 180.0


def _unwrap_sequence(coords: List[List[float]]) -> List[List[float]]:
    """Unwrap consecutive longitudes across ±180° so smoothing/densifying stays antimeridian-safe."""
    if not coords:
        return []
    out: List[List[float]] = [[float(coords[0][0]), float(coords[0][1])]]
    for lon, lat in coords[1:]:
        prev_lon = out[-1][0]
        cur_lon = float(lon)
        while cur_lon - prev_lon > 180.0:
            cur_lon -= 360.0
        while cur_lon - prev_lon < -180.0:
            cur_lon += 360.0
        out.append([cur_lon, float(lat)])
    return out


def _chaikin_smooth_open(coords: List[List[float]], passes: int = 1) -> List[List[float]]:
    """Gently round sharp maritime-graph corners while pinning exact start/end port coordinates."""
    pts = list(coords)
    for _ in range(passes):
        if len(pts) < 3:
            break
        nxt: List[List[float]] = [pts[0]]
        for i in range(len(pts) - 1):
            p0, p1 = pts[i], pts[i + 1]
            # Keep port approach segments tighter so routes don't clip coastlines near ports
            if i == 0:
                nxt.append([0.30 * p0[0] + 0.70 * p1[0], 0.30 * p0[1] + 0.70 * p1[1]])
            elif i == len(pts) - 2:
                nxt.append([0.70 * p0[0] + 0.30 * p1[0], 0.70 * p0[1] + 0.30 * p1[1]])
            else:
                nxt.append([0.75 * p0[0] + 0.25 * p1[0], 0.75 * p0[1] + 0.25 * p1[1]])
                nxt.append([0.25 * p0[0] + 0.75 * p1[0], 0.25 * p0[1] + 0.75 * p1[1]])
        nxt.append(pts[-1])
        pts = nxt
    return pts


def _densify_ocean_segments(coords: List[List[float]], max_step_deg: float = 1.6) -> List[List[float]]:
    """Subdivide long open-ocean legs so the line hugs the 3D globe curvature seamlessly."""
    if len(coords) < 2:
        return coords
    out: List[List[float]] = [coords[0]]
    for i in range(1, len(coords)):
        p0, p1 = coords[i - 1], coords[i]
        span = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
        steps = max(1, int(math.ceil(span / max_step_deg)))
        for s in range(1, steps + 1):
            t = s / steps
            out.append([p0[0] + (p1[0] - p0[0]) * t, p0[1] + (p1[1] - p0[1]) * t])
    return out


def compute_sea_route(
    start_lon_lat: Tuple[float, float],
    end_lon_lat: Tuple[float, float],
    cache: Optional[Dict[str, List[List[float]]]] = None,
) -> Tuple[Optional[List[List[float]]], Optional[float]]:
    """Compute a water-only sea route `[lon, lat]` polyline between two ports offline.

    Uses `searoute` (Eurostat Marnet global maritime shipping graph) with gentle corner rounding
    and open-ocean densification so cruise paths never cut across land and curve smoothly on the 3D globe.
    """
    cache_key = f"sea:{start_lon_lat[0]:.3f},{start_lon_lat[1]:.3f}->{end_lon_lat[0]:.3f},{end_lon_lat[1]:.3f}"
    if cache is not None and cache_key in cache:
        cached = cache[cache_key]
        if cached and len(cached) >= 2:
            dist = sum(
                haversine_km(cached[i - 1][1], cached[i - 1][0], cached[i][1], cached[i][0])
                for i in range(1, len(cached))
            )
            return cached, round(dist, 1)

    try:
        import searoute as sr  # type: ignore[import-not-found]

        feature = sr.searoute(
            [float(start_lon_lat[0]), float(start_lon_lat[1])],
            [float(end_lon_lat[0]), float(end_lon_lat[1])],
            units="km",
            append_orig_dest=True,
        )
        raw_coords = (feature.get("geometry") or {}).get("coordinates") or []
        if len(raw_coords) < 2:
            return None, None

        # Deduplicate consecutive identical points before smoothing
        deduped: List[List[float]] = []
        for pt in raw_coords:
            lon, lat = float(pt[0]), float(pt[1])
            if not deduped or math.hypot(lon - deduped[-1][0], lat - deduped[-1][1]) > 1e-4:
                deduped.append([lon, lat])

        unwrapped = _unwrap_sequence(deduped)
        smoothed = _chaikin_smooth_open(unwrapped, passes=1)
        dense = _densify_ocean_segments(smoothed, max_step_deg=1.6)
        final_coords = [[round(_wrap_lon(lon), 5), round(lat, 5)] for lon, lat in dense]
        # Pin exact start & end stop coordinates
        final_coords[0] = [round(float(start_lon_lat[0]), 5), round(float(start_lon_lat[1]), 5)]
        final_coords[-1] = [round(float(end_lon_lat[0]), 5), round(float(end_lon_lat[1]), 5)]

        sea_km = float((feature.get("properties") or {}).get("length") or 0.0)
        if sea_km <= 0.0:
            sea_km = sum(
                haversine_km(final_coords[i - 1][1], final_coords[i - 1][0], final_coords[i][1], final_coords[i][0])
                for i in range(1, len(final_coords))
            )

        if cache is not None:
            cache[cache_key] = final_coords
        return final_coords, round(sea_km, 1)
    except Exception:
        return None, None
