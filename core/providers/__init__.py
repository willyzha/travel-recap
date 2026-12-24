"""Pluggable photo source providers (Local Folder, Immich, Demo)."""

from core.providers.base import PhotoProvider
from core.providers.demo import DemoProvider, generate_demo_points
from core.providers.immich import ImmichClient, ImmichProvider
from core.providers.local_folder import LocalFolderProvider

__all__ = [
    "DemoProvider",
    "ImmichClient",
    "ImmichProvider",
    "LocalFolderProvider",
    "PhotoProvider",
    "generate_demo_points",
]
