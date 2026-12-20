from __future__ import annotations

import sys
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
    monkeypatch.setenv("FOOTPRINT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FOOTPRINT_VAULT_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("FOOTPRINT_DISABLE_SCHEDULER", "1")
    from app.db import init_db

    init_db()
    return tmp_path / "data"


@pytest.fixture()
def client(app_env):
    from app.main import app

    with TestClient(app) as test_client:
        yield test_client
