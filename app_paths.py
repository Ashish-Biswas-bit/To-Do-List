"""Application data and bundled-resource path helpers."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from version import APP_NAME


def user_data_dir() -> Path:
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        roaming = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
        return roaming / APP_NAME

    data_home = os.environ.get("XDG_DATA_HOME")
    root = Path(data_home) if data_home else Path.home() / ".local" / "share"
    return root / APP_NAME


def resource_path(relative_path: str | Path) -> Path:
    """Resolve a read-only app asset in source mode or a PyInstaller bundle."""
    bundle_root = Path(
        getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)
    )
    return bundle_root / relative_path
