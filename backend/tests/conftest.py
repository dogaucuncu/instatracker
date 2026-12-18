"""Keep every test away from the real data directory.

Signing in now opens data/instatracker-<account>.db (database.use_account), so a
test that reaches a login path with a stub account would otherwise create a
file next to the user's real records. Each test starts pointed at its own
temporary directory; fixtures that need something else still override it.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
import database as db  # noqa: E402
from services import instagram_service as ig  # noqa: E402


@pytest.fixture(autouse=True)
def isolated_data_dir(monkeypatch, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(config, "DATA_DIR", data)
    monkeypatch.setattr(config, "DB_PATH", data / "instatracker.db")
    monkeypatch.setattr(db, "DB_PATH", data / "instatracker.db")
    monkeypatch.setattr(ig, "SESSION_FILE", data / "session.json")
    return data
