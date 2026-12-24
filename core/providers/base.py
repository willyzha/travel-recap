"""Abstract provider interface so Travel Recap stays 100% photo-source agnostic."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol

from core.models import PhotoPoint


class PhotoProvider(Protocol):
    """Protocol implemented by LocalFolderProvider, ImmichProvider, and DemoProvider."""

    name: str

    def fetch_points(
        self,
        year: int,
        progress_cb: Optional[Callable[[str, float], None]] = None,
    ) -> List[PhotoPoint]:
        """Return timestamped, geotagged PhotoPoint records for the target year."""
        ...

    def export_thumbnail(self, asset_id: str, dest_path: Path, max_dim: int = 1280) -> Path:
        """Write an RGB JPEG preview thumbnail for `asset_id` to `dest_path`."""
        ...

    def smart_search_ranks(
        self,
        query: str,
        taken_after: str,
        taken_before: str,
        size: int = 60,
    ) -> Optional[List[Dict[str, Any]]]:
        """Optional provider-side semantic search (e.g. Immich CLIP); returns None if unsupported."""
        ...

    def hydrate_asset_details(self, asset_ids: List[str]) -> Dict[str, Dict[str, Any]]:
        """Optional extra metadata (people, resolution, filename) keyed by asset_id."""
        ...
