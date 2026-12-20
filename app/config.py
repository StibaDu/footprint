from __future__ import annotations

import os
from pathlib import Path

APP_NAME = "Footprint"
APP_TAGLINE = "Your data. Your call."
BASE_DIR = Path(__file__).resolve().parent.parent
CATALOG_DIR = BASE_DIR / "data" / "catalog" / "brokers"
TEMPLATES_DIR = BASE_DIR / "app" / "templates"
STATIC_DIR = BASE_DIR / "app" / "static"


def data_dir() -> Path:
    override = os.environ.get("FOOTPRINT_DATA_DIR")
    if override:
        path = Path(override).expanduser()
    else:
        path = Path.home() / "Library" / "Application Support" / "Footprint"
    path.mkdir(parents=True, exist_ok=True)
    return path


def db_path() -> Path:
    return data_dir() / "footprint.db"


def exports_dir() -> Path:
    path = data_dir() / "exports"
    path.mkdir(parents=True, exist_ok=True)
    return path
