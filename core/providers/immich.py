"""Optional Immich photo provider (supports API keys, user login + scoped temp key mint, and opt-in upload)."""

from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from core.models import PhotoPoint, parse_iso_timestamp


def normalize_immich_url(raw_url: str) -> str:
    """Normalize user-entered Immich URLs (auto-add scheme, strip pasted browser paths like /photos or /api)."""
    cleaned = (raw_url or "").strip()
    if not cleaned:
        raise ValueError("Please enter your Immich server URL (e.g. https://immich.example.com).")

    if not re.match(r"^https?://", cleaned, flags=re.IGNORECASE):
        host_part = cleaned.split("/", 1)[0].split(":", 1)[0].lower()
        is_local = (
            host_part in {"localhost", "127.0.0.1", "0.0.0.0"}
            or host_part.startswith(("127.", "192.168.", "10."))
            or re.match(r"^172\.(1[6-9]|2\d|3[01])\.", host_part) is not None
            or host_part.endswith(".local")
            or host_part.endswith(".lan")
        )
        cleaned = ("http://" if is_local else "https://") + cleaned

    parsed = urlparse(cleaned)
    if not parsed.netloc:
        raise ValueError(f"Invalid Immich URL '{raw_url}'. Example: https://immich.example.com")

    path = parsed.path.rstrip("/")
    for suffix in (
        "/auth/login",
        "/photos",
        "/explore",
        "/map",
        "/albums",
        "/sharing",
        "/library",
        "/search",
        "/api",
    ):
        if path.lower().endswith(suffix):
            path = path[: -len(suffix)].rstrip("/")
            break

    return f"{parsed.scheme.lower()}://{parsed.netloc}{path}".rstrip("/")


def _format_network_error(exc: Exception, base_url: str) -> str:
    msg = str(exc)
    if isinstance(exc, requests.exceptions.SSLError):
        return f"SSL certificate error connecting to {base_url} ({msg[:180]}). Check that HTTPS is valid on your server."
    if isinstance(exc, requests.exceptions.Timeout):
        return f"Timed out waiting for Immich at {base_url}. The server may be slow, sleeping, or unreachable."
    if isinstance(exc, requests.exceptions.ConnectionError):
        return f"Could not reach Immich server at {base_url}. Double-check the URL, internet/VPN connection, and that Immich is running."
    return f"Failed to contact Immich server at {base_url}: {msg[:220]}"


class ImmichClient:
    """Client for self-hosted Immich API using either an API key or a Bearer JWT."""

    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        bearer_token: str = "",
        timeout: int = 60,
    ) -> None:
        if not api_key and not bearer_token:
            raise ValueError(
                "Immich authentication missing. Provide IMMICH_API_KEY or sign in with Immich credentials."
            )
        if api_key == "your_immich_api_key_here" and not bearer_token:
            raise ValueError(
                "IMMICH_API_KEY is still the placeholder value. Configure your real Immich API key or use --source local."
            )
        self.base_url = normalize_immich_url(base_url)
        self.timeout = timeout
        self.session = requests.Session()
        retry = Retry(
            total=3,
            backoff_factor=0.6,
            status_forcelist=(429, 502, 503, 504),
            allowed_methods=frozenset({"GET", "HEAD", "OPTIONS"}),
        )
        adapter = HTTPAdapter(max_retries=retry, pool_connections=10, pool_maxsize=10)
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)
        headers = {"Accept": "application/json"}
        if bearer_token:
            headers["Authorization"] = f"Bearer {bearer_token}"
        else:
            headers["x-api-key"] = api_key
        self.session.headers.update(headers)

    def _raise_for_status(self, resp: requests.Response) -> None:
        if resp.status_code < 400:
            return
        detail = ""
        try:
            payload = resp.json()
            if isinstance(payload, dict) and payload.get("message"):
                detail = f" — Immich says: {payload['message']}"
        except Exception:
            if resp.text:
                detail = f" — {resp.text[:200]}"
        raise RuntimeError(f"Immich API error HTTP {resp.status_code} for {resp.url}{detail}")

    @classmethod
    def login_and_mint_scoped_key(
        cls,
        base_url: str,
        email: str,
        password: str,
        allow_upload: bool = True,
        timeout: int = 20,
    ) -> Dict[str, str]:
        """Log in via Immich email/password, mint a least-privilege API key, and immediately log out the JWT.

        Returns {"secret": ..., "key_id": ..., "user_name": ..., "user_email": ...}.
        Falls back to returning the session JWT only if the Immich server version does not support
        scoped API key creation.
        """
        base = normalize_immich_url(base_url)
        try:
            resp = requests.post(
                f"{base}/api/auth/login",
                json={"email": email, "password": password},
                headers={"Accept": "application/json"},
                timeout=timeout,
            )
        except requests.exceptions.RequestException as exc:
            raise RuntimeError(_format_network_error(exc, base)) from exc
        if resp.status_code >= 400:
            detail = ""
            try:
                p = resp.json()
                if isinstance(p, dict) and p.get("message"):
                    detail = f" ({p['message']})"
            except Exception:
                pass
            if resp.status_code in {401, 403}:
                raise RuntimeError(f"Immich login failed (HTTP {resp.status_code}): check email and password{detail}.")
            raise RuntimeError(f"Immich login failed (HTTP {resp.status_code}) at {base}/api/auth/login{detail}.")
        try:
            login_data = resp.json()
        except Exception as exc:
            raise RuntimeError(
                f"Immich server at {base} returned non-JSON response. Make sure the URL points directly to Immich (no login proxy)."
            ) from exc
        access_token = str(login_data.get("accessToken") or "")
        if not access_token:
            raise RuntimeError("Immich login did not return an accessToken.")
        user_name = str(login_data.get("name") or email.split("@")[0])

        # Try to mint a narrow least-privilege API key, verify it can actually read map markers,
        # and only then revoke the broad login JWT (otherwise safely keep the working JWT).
        perms = ["map.read", "asset.read", "asset.view"]
        if allow_upload:
            perms.append("asset.upload")
        try:
            kresp = requests.post(
                f"{base}/api/api-keys",
                json={"name": "Travel Recap (Temporary Session)", "permissions": perms},
                headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
                timeout=timeout,
            )
            if kresp.status_code < 400:
                kdata = kresp.json()
                secret = str(kdata.get("secret") or "")
                key_id = str((kdata.get("apiKey") or {}).get("id") or "")
                if secret:
                    # Verify the minted key works on /api/map/markers before revoking the JWT
                    probe = requests.get(
                        f"{base}/api/map/markers",
                        params={
                            "fileCreatedAfter": "2099-01-01T00:00:00Z",
                            "fileCreatedBefore": "2099-01-02T00:00:00Z",
                            "withPartners": "false",
                        },
                        headers={"x-api-key": secret, "Accept": "application/json"},
                        timeout=15,
                    )
                    if probe.status_code < 400:
                        try:
                            requests.post(
                                f"{base}/api/auth/logout",
                                headers={"Authorization": f"Bearer {access_token}"},
                                timeout=10,
                            )
                        except Exception:
                            pass
                        return {
                            "api_key": secret,
                            "bearer_token": "",
                            "key_id": key_id,
                            "user_name": user_name,
                            "user_email": email,
                        }
                    # Minted key lacked map access on this Immich version — clean it up and fall back to JWT
                    if key_id:
                        try:
                            requests.delete(
                                f"{base}/api/api-keys/{key_id}",
                                headers={"Authorization": f"Bearer {access_token}"},
                                timeout=10,
                            )
                        except Exception:
                            pass
        except Exception:
            pass

        return {
            "api_key": "",
            "bearer_token": access_token,
            "key_id": "",
            "user_name": user_name,
            "user_email": email,
        }

    def revoke_temp_key(self, key_id: str) -> None:
        if not key_id:
            return
        try:
            self.session.delete(f"{self.base_url}/api/api-keys/{key_id}", timeout=10)
        except Exception:
            pass

    def verify_credentials(self) -> Dict[str, Any]:
        try:
            resp = self.session.get(f"{self.base_url}/api/users/me", timeout=self.timeout)
        except requests.exceptions.RequestException as exc:
            raise RuntimeError(_format_network_error(exc, self.base_url)) from exc
        if resp.status_code == 403:
            # Scoped API keys (map.read + asset.read + asset.view) may not include user.read — probe /api/map/markers instead
            probe = self.session.get(
                f"{self.base_url}/api/map/markers",
                params={
                    "fileCreatedAfter": "2099-01-01T00:00:00Z",
                    "fileCreatedBefore": "2099-01-02T00:00:00Z",
                    "withPartners": "false",
                },
                timeout=self.timeout,
            )
            self._raise_for_status(probe)
            return {"name": "Immich API Key"}
        self._raise_for_status(resp)
        try:
            return resp.json()
        except Exception as exc:
            raise RuntimeError(
                f"Immich server at {self.base_url} returned non-JSON response. Check that the URL points directly to Immich."
            ) from exc

    def fetch_map_markers(
        self,
        year: int,
        include_partners: bool = False,
        only_favorites: bool = False,
    ) -> List[Dict[str, Any]]:
        url = f"{self.base_url}/api/map/markers"
        params: Dict[str, str] = {
            "fileCreatedAfter": f"{year}-01-01T00:00:00Z",
            "fileCreatedBefore": f"{year}-12-31T23:59:59Z",
            "withPartners": "true" if include_partners else "false",
        }
        if only_favorites:
            params["isFavorite"] = "true"
        try:
            resp = self.session.get(url, params=params, timeout=self.timeout)
        except requests.exceptions.RequestException as exc:
            raise RuntimeError(_format_network_error(exc, self.base_url)) from exc
        self._raise_for_status(resp)
        data = resp.json()
        if not isinstance(data, list):
            raise RuntimeError(f"Unexpected response from {url}: expected JSON list.")
        return data

    def fetch_asset_metadata(self, asset_id: str) -> Dict[str, Any]:
        resp = self.session.get(f"{self.base_url}/api/assets/{asset_id}", timeout=self.timeout)
        self._raise_for_status(resp)
        return resp.json()

    def search_metadata_for_year(
        self,
        year: int,
        target_ids: Optional[set[str]] = None,
        progress_cb: Optional[Callable[[str, float], None]] = None,
    ) -> Dict[str, Dict[str, Any]]:
        """Bulk-hydrate asset metadata (timestamps, favorites, dimensions, people) in pages of 1000.

        Reduces thousands of per-asset GET calls down to a handful of fast POST requests (~50-100x faster
        and much gentler on reverse proxies / Cloudflare). Returns {asset_id: summary_dict}.
        """
        url = f"{self.base_url}/api/search/metadata"
        summaries: Dict[str, Dict[str, Any]] = {}
        page = 1
        max_pages = 80  # Up to 80,000 assets/year safety cap
        while page <= max_pages:
            body: Dict[str, Any] = {
                "takenAfter": f"{year - 1}-12-30T00:00:00Z",
                "takenBefore": f"{year + 1}-01-02T23:59:59Z",
                "withExif": True,
                "withPeople": True,
                "size": 1000,
                "page": page,
            }
            resp = self.session.post(url, json=body, timeout=self.timeout)
            if resp.status_code >= 400:
                # Older Immich versions or restricted keys fall back cleanly to per-asset GET
                return summaries
            payload = resp.json()
            assets_obj = payload.get("assets") or {}
            items = assets_obj.get("items") or []
            if not items:
                break
            for it in items:
                aid = str(it.get("id") or "")
                if not aid:
                    continue
                if target_ids is None or aid in target_ids:
                    summary = _extract_asset_summary(it)
                    if summary.get("timestamp"):
                        summaries[aid] = summary
            if progress_cb and target_ids:
                frac = min(1.0, len(summaries) / max(1, len(target_ids)))
                progress_cb(
                    f"Loading photo timestamps ({len(summaries):,}/{len(target_ids):,})...",
                    0.12 + 0.32 * frac,
                )
            if target_ids is not None and len(summaries) >= len(target_ids):
                break
            nxt = assets_obj.get("nextPage")
            if not nxt:
                break
            try:
                page = int(nxt)
            except (TypeError, ValueError):
                break
        return summaries

    def smart_search(
        self,
        query: str,
        taken_after: str,
        taken_before: str,
        size: int = 40,
        asset_type: str = "IMAGE",
    ) -> List[Dict[str, Any]]:
        url = f"{self.base_url}/api/search/smart"
        body = {
            "query": query,
            "type": asset_type,
            "takenAfter": taken_after,
            "takenBefore": taken_before,
            "size": size,
            "withPeople": True,
        }
        resp = self.session.post(url, json=body, timeout=self.timeout)
        if resp.status_code >= 400:
            return []
        payload = resp.json()
        return list((payload.get("assets") or {}).get("items") or [])

    def download_thumbnail(self, asset_id: str, dest_path: Path, size: str = "preview") -> Path:
        url = f"{self.base_url}/api/assets/{asset_id}/thumbnail"
        resp = self.session.get(
            url,
            params={"size": size},
            headers={"Accept": "image/*"},
            timeout=self.timeout,
        )
        if resp.status_code >= 400:
            resp = self.session.get(url, headers={"Accept": "image/*"}, timeout=self.timeout)
        self._raise_for_status(resp)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(resp.content)
        return dest_path

    def upload_asset(self, file_path: Path, year: int) -> Dict[str, Any]:
        """Opt-in upload of a finalized MP4 video back to Immich (requires asset.upload)."""
        url = f"{self.base_url}/api/assets"
        stat = file_path.stat()
        mtime_iso = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        now_utc = datetime.now(timezone.utc)
        created_iso = (
            now_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z")
            if now_utc.year == year
            else f"{year}-12-31T23:59:00.000Z"
        )
        device_asset_id = f"travel-recap-{file_path.name}-{stat.st_size}-{int(stat.st_mtime)}"
        data = {
            "deviceAssetId": device_asset_id,
            "deviceId": "travel-recap-generator",
            "fileCreatedAt": created_iso,
            "fileModifiedAt": mtime_iso,
            "isFavorite": "true",
        }
        with file_path.open("rb") as fh:
            files = {"assetData": (file_path.name, fh, "video/mp4")}
            resp = self.session.post(url, data=data, files=files, timeout=300)
        self._raise_for_status(resp)
        return resp.json()


def _extract_timestamp_from_asset(asset: Dict[str, Any]) -> Optional[str]:
    exif = asset.get("exifInfo") or {}
    for candidate in (
        exif.get("dateTimeOriginal"),
        asset.get("localDateTime"),
        asset.get("fileCreatedAt"),
        asset.get("createdAt"),
    ):
        if candidate:
            return str(candidate)
    return None


def _extract_asset_summary(asset: Dict[str, Any]) -> Dict[str, Any]:
    exif = asset.get("exifInfo") or {}
    people = asset.get("people") or []
    width = int(asset.get("width") or exif.get("exifImageWidth") or 0)
    height = int(asset.get("height") or exif.get("exifImageHeight") or 0)
    return {
        "timestamp": _extract_timestamp_from_asset(asset),
        "isFavorite": bool(asset.get("isFavorite", False)),
        "assetType": str(asset.get("type") or "IMAGE").upper(),
        "fileName": str(asset.get("originalFileName") or ""),
        "width": width,
        "height": height,
        "peopleIds": [str(p.get("id")) for p in people if p.get("id")],
        "peopleNames": [str(p.get("name")).strip() for p in people if str(p.get("name") or "").strip()],
        "peopleCount": len(people),
    }


class ImmichProvider:
    """PhotoProvider implementation backed by a self-hosted Immich server."""

    name = "immich"

    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        bearer_token: str = "",
        include_partners: bool = False,
        cache_path: Optional[Path] = None,
    ) -> None:
        self.client = ImmichClient(base_url=base_url, api_key=api_key, bearer_token=bearer_token)
        self.include_partners = include_partners
        self.cache_path = cache_path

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
        print(f"[Stage 1] Querying {self.client.base_url}/api/map/markers for {year}...")
        if progress_cb:
            progress_cb(f"Fetching {year} photo locations from Immich...", 0.08)
        markers = self.client.fetch_map_markers(
            year=year,
            include_partners=self.include_partners,
            only_favorites=False,
        )
        print(f"[Stage 1] Retrieved {len(markers)} map markers.")
        if not markers:
            return []

        favorite_ids: set[str] = set()
        try:
            fav_markers = self.client.fetch_map_markers(
                year=year,
                include_partners=self.include_partners,
                only_favorites=True,
            )
            favorite_ids = {str(m["id"]) for m in fav_markers if m.get("id")}
        except Exception as exc:
            print(f"[Stage 1] Warning: could not pre-fetch favorite filter ({exc}).")

        meta_cache = self._load_cache()
        cache_dirty = False
        missing_ids: List[str] = []
        valid_markers: List[Dict[str, Any]] = []

        for m in markers:
            lat, lon, aid = m.get("lat"), m.get("lon"), m.get("id")
            if aid is None or lat is None or lon is None:
                continue
            if abs(float(lat)) < 1e-6 and abs(float(lon)) < 1e-6:
                continue
            valid_markers.append(m)
            if not (m.get("fileCreatedAt") or m.get("localDateTime")):
                if str(aid) not in meta_cache:
                    missing_ids.append(str(aid))

        if missing_ids:
            # Fast path: bulk paginate /api/search/metadata (1,000 assets/request instead of 1 request/photo)
            missing_set = set(missing_ids)
            try:
                if progress_cb:
                    progress_cb(f"Loading metadata for {len(missing_ids):,} photos...", 0.12)
                bulk_meta = self.client.search_metadata_for_year(
                    year=year,
                    target_ids=missing_set,
                    progress_cb=progress_cb,
                )
                for aid, meta in bulk_meta.items():
                    meta_cache[aid] = meta
                    cache_dirty = True
                remaining_ids = [aid for aid in missing_ids if aid not in meta_cache]
                print(
                    f"[Stage 1] Bulk-hydrated {len(bulk_meta)}/{len(missing_ids)} assets via /api/search/metadata "
                    f"({len(remaining_ids)} remaining)."
                )
            except Exception as exc:
                print(f"[Stage 1] Bulk metadata search unavailable ({exc}); falling back to per-asset lookup.")
                remaining_ids = list(missing_ids)

            if remaining_ids:
                print(f"[Stage 1] Hydrating timestamps for {len(remaining_ids)} remaining assets via GET /api/assets/{{id}}...")

                def _fetch_one(asset_id: str) -> Tuple[str, Optional[Dict[str, Any]]]:
                    try:
                        return asset_id, _extract_asset_summary(self.client.fetch_asset_metadata(asset_id))
                    except Exception:
                        return asset_id, None

                with ThreadPoolExecutor(max_workers=6) as pool:
                    futures = [pool.submit(_fetch_one, aid) for aid in remaining_ids]
                    for done, fut in enumerate(as_completed(futures), 1):
                        aid, meta = fut.result()
                        if meta and meta.get("timestamp"):
                            meta_cache[aid] = meta
                            cache_dirty = True
                        if progress_cb and (done % 100 == 0 or done == len(remaining_ids)):
                            progress_cb(
                                f"Loading remaining photo timestamps ({done}/{len(remaining_ids)})...",
                                0.38 + 0.10 * (done / len(remaining_ids)),
                            )
            if cache_dirty:
                self._save_cache(meta_cache)

        points: List[PhotoPoint] = []
        for m in valid_markers:
            aid = str(m["id"])
            raw_ts = m.get("fileCreatedAt") or m.get("localDateTime")
            is_fav = bool(m.get("isFavorite", False)) or (aid in favorite_ids)
            if not raw_ts and aid in meta_cache:
                raw_ts = meta_cache[aid].get("timestamp")
                is_fav = is_fav or bool(meta_cache[aid].get("isFavorite", False))
            if not raw_ts:
                continue
            try:
                dt = parse_iso_timestamp(str(raw_ts))
            except ValueError:
                continue
            points.append(
                PhotoPoint(
                    id=aid,
                    lat=float(m["lat"]),
                    lon=float(m["lon"]),
                    timestamp=dt,
                    is_favorite=is_fav,
                )
            )

        print(f"[Stage 1] Prepared {len(points)} timestamped GPS points.")
        return points

    def export_thumbnail(self, asset_id: str, dest_path: Path, max_dim: int = 1280) -> Path:
        # Use lightweight ~250px `thumbnail` for candidate picker grids (10x less bandwidth),
        # and full crisp `preview` for final hero photos rendered in the video.
        immich_size = "thumbnail" if max_dim <= 640 else "preview"
        return self.client.download_thumbnail(asset_id, dest_path, size=immich_size)

    def smart_search_ranks(
        self,
        query: str,
        taken_after: str,
        taken_before: str,
        size: int = 60,
    ) -> Optional[List[Dict[str, Any]]]:
        return self.client.smart_search(query, taken_after, taken_before, size=size)

    def hydrate_asset_details(self, asset_ids: List[str]) -> Dict[str, Dict[str, Any]]:
        meta_cache = self._load_cache()
        missing = [aid for aid in asset_ids if "peopleCount" not in (meta_cache.get(aid) or {})]
        if missing:
            def _one(aid: str) -> Tuple[str, Optional[Dict[str, Any]]]:
                try:
                    return aid, _extract_asset_summary(self.client.fetch_asset_metadata(aid))
                except Exception:
                    return aid, None

            dirty = False
            with ThreadPoolExecutor(max_workers=6) as pool:
                for fut in as_completed([pool.submit(_one, aid) for aid in missing]):
                    aid, meta = fut.result()
                    if meta:
                        meta_cache[aid] = meta
                        dirty = True
            if dirty:
                self._save_cache(meta_cache)
        return {aid: meta_cache[aid] for aid in asset_ids if aid in meta_cache}
