"""Local folder photo provider — scans JPG/PNG/WEBP/HEIC EXIF GPS & timestamps completely offline."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from PIL import ExifTags, Image, ImageOps

from core.models import PhotoPoint

try:  # Optional HEIC/HEIF support for iPhone photo libraries
    import pillow_heif

    pillow_heif.register_heif_opener()
    HEIF_ENABLED = True
except Exception:  # pragma: no cover
    HEIF_ENABLED = False

SUPPORTED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif"}

_GPS_TAG_ID = next((k for k, v in ExifTags.TAGS.items() if v == "GPSInfo"), 34853)
_EXIF_SUB_IFD_ID = 0x8769
_DATETIME_TAG_IDS = (36867, 36868, 306)  # DateTimeOriginal, DateTimeDigitized, DateTime


def _rational_to_float(val: Any) -> float:
    if isinstance(val, tuple) and len(val) == 2:
        num, den = val
        return float(num) / float(den) if den else 0.0
    return float(val)


def _dms_to_decimal(dms: Sequence[Any], ref: str) -> Optional[float]:
    if not dms or len(dms) < 3:
        return None
    try:
        deg = _rational_to_float(dms[0])
        minutes = _rational_to_float(dms[1])
        sec = _rational_to_float(dms[2])
        dec = deg + minutes / 60.0 + sec / 3600.0
        if str(ref).strip().upper() in {"S", "W"}:
            dec = -abs(dec)
        return dec
    except Exception:
        return None


def _parse_exif_datetime(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    text = str(raw).strip().rstrip("\x00")
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y:%m:%d %H:%M:%S%z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            dt = datetime.strptime(text, fmt)
            if dt.tzinfo is None:
                return dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            continue
    return None


def extract_photo_exif(path: Path) -> Optional[Dict[str, Any]]:
    """Extract (lat, lon, timestamp_iso, width, height) from a local image file's EXIF."""
    try:
        with Image.open(path) as im:
            width, height = im.size
            exif = im.getexif()
            if not exif:
                return None

            # GPS IFD (Pillow 10+ exposes get_ifd)
            gps_ifd = None
            try:
                gps_ifd = exif.get_ifd(_GPS_TAG_ID)
            except Exception:
                gps_raw = exif.get(_GPS_TAG_ID)
                if isinstance(gps_raw, dict):
                    gps_ifd = gps_raw

            if not gps_ifd:
                return None

            lat_ref = gps_ifd.get(1) or gps_ifd.get("GPSLatitudeRef")
            lat_dms = gps_ifd.get(2) or gps_ifd.get("GPSLatitude")
            lon_ref = gps_ifd.get(3) or gps_ifd.get("GPSLongitudeRef")
            lon_dms = gps_ifd.get(4) or gps_ifd.get("GPSLongitude")
            if not (lat_ref and lat_dms and lon_ref and lon_dms):
                return None

            lat = _dms_to_decimal(lat_dms, str(lat_ref))
            lon = _dms_to_decimal(lon_dms, str(lon_ref))
            if lat is None or lon is None or (abs(lat) < 1e-6 and abs(lon) < 1e-6):
                return None
            if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
                return None

            # Capture timestamp from Exif sub-IFD or root IFD, fallback to file mtime
            dt: Optional[datetime] = None
            exif_sub = {}
            try:
                exif_sub = exif.get_ifd(_EXIF_SUB_IFD_ID) or {}
            except Exception:
                exif_sub = {}

            for tag_id in _DATETIME_TAG_IDS:
                raw_dt = exif_sub.get(tag_id) or exif.get(tag_id)
                dt = _parse_exif_datetime(raw_dt)
                if dt is not None:
                    break

            if dt is None:
                dt = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)

            return {
                "lat": round(lat, 6),
                "lon": round(lon, 6),
                "timestamp": dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "width": int(width),
                "height": int(height),
            }
    except Exception:
        return None


def _asset_id_for_file(rel_path: str, size: int, mtime_ns: int) -> str:
    digest = hashlib.sha1(f"{rel_path}:{size}:{mtime_ns}".encode("utf-8")).hexdigest()
    return f"loc-{digest[:16]}"


class LocalFolderProvider:
    """Scans a local folder of photos (JPG/PNG/WEBP/HEIC) with zero external servers."""

    name = "local"

    def __init__(self, folder: Path, cache_path: Optional[Path] = None) -> None:
        self.folder = Path(folder).expanduser().resolve()
        if not self.folder.exists() or not self.folder.is_dir():
            raise FileNotFoundError(f"Local photo folder not found: {self.folder}")
        self.cache_path = cache_path
        self._id_to_path: Dict[str, Path] = {}
        self._id_to_meta: Dict[str, Dict[str, Any]] = {}

    def _load_cache(self) -> Dict[str, Dict[str, Any]]:
        if not self.cache_path or not self.cache_path.exists():
            return {}
        try:
            return json.loads(self.cache_path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_cache(self, cache: Dict[str, Dict[str, Any]]) -> None:
        if not self.cache_path:
            return
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps(cache), encoding="utf-8")

    def fetch_points(
        self,
        year: int,
        progress_cb: Optional[Callable[[str, float], None]] = None,
    ) -> List[PhotoPoint]:
        files = sorted(
            p
            for p in self.folder.rglob("*")
            if p.is_file() and p.suffix.lower() in SUPPORTED_EXTENSIONS and not p.name.startswith(".")
        )
        total = len(files)
        print(f"[Stage 1] Scanning {total} image files in {self.folder} for {year} EXIF GPS...")
        if progress_cb:
            progress_cb(f"Scanning {total} local photos...", 0.05)

        cache = self._load_cache()
        cache_dirty = False
        points: List[PhotoPoint] = []
        self._id_to_path.clear()
        self._id_to_meta.clear()

        for idx, file_path in enumerate(files):
            try:
                st = file_path.stat()
            except OSError:
                continue
            rel = str(file_path.relative_to(self.folder))
            sig = f"{st.st_size}:{st.st_mtime_ns}"
            cached = cache.get(rel)

            if cached is not None and cached.get("sig") == sig:
                info = cached.get("info")
            else:
                info = extract_photo_exif(file_path)
                cache[rel] = {"sig": sig, "info": info}
                cache_dirty = True

            if progress_cb and (idx % 200 == 0 or idx == total - 1):
                progress_cb(f"Scanned {idx + 1}/{total} photos...", 0.05 + 0.40 * ((idx + 1) / max(1, total)))

            if not info:
                continue

            ts_str = str(info["timestamp"])
            try:
                dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00")).astimezone(timezone.utc)
            except ValueError:
                continue
            if dt.year != year:
                continue

            aid = _asset_id_for_file(rel, st.st_size, st.st_mtime_ns)
            self._id_to_path[aid] = file_path
            self._id_to_meta[aid] = {
                "timestamp": ts_str,
                "isFavorite": False,
                "assetType": "IMAGE",
                "fileName": file_path.name,
                "width": int(info.get("width") or 0),
                "height": int(info.get("height") or 0),
                "peopleIds": [],
                "peopleNames": [],
                "peopleCount": None,
            }
            points.append(
                PhotoPoint(
                    id=aid,
                    lat=float(info["lat"]),
                    lon=float(info["lon"]),
                    timestamp=dt,
                    is_favorite=False,
                    asset_type="IMAGE",
                    file_name=file_path.name,
                    width=int(info.get("width") or 0),
                    height=int(info.get("height") or 0),
                    source_path=file_path,
                )
            )

        if cache_dirty:
            self._save_cache(cache)

        print(f"[Stage 1] Found {len(points)} geotagged photos for {year} in {self.folder}.")
        return points

    def export_thumbnail(self, asset_id: str, dest_path: Path, max_dim: int = 1280) -> Path:
        src = self._id_to_path.get(asset_id)
        if src is None or not src.exists():
            raise FileNotFoundError(f"Local asset {asset_id} not found.")
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        with Image.open(src) as im:
            rgb = ImageOps.exif_transpose(im).convert("RGB")
            rgb.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
            rgb.save(dest_path, format="JPEG", quality=90, optimize=True)
        return dest_path

    def smart_search_ranks(
        self,
        query: str,
        taken_after: str,
        taken_before: str,
        size: int = 60,
    ) -> Optional[List[Dict[str, Any]]]:
        return None

    def hydrate_asset_details(self, asset_ids: List[str]) -> Dict[str, Dict[str, Any]]:
        return {aid: self._id_to_meta[aid] for aid in asset_ids if aid in self._id_to_meta}
