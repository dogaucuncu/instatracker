"""Keep every test away from the real data directory and the network.

Signing in now opens data/instatracker-<account>.db (database.use_account), so a
test that reaches a login path with a stub account would otherwise create a
file next to the user's real records. Each test starts pointed at its own
temporary directory; fixtures that need something else still override it.
"""
import sys
from pathlib import Path

import pytest
import requests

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
    # No signed-in client carried over from another test.
    monkeypatch.setattr(ig, "_client", None)
    return data


class NetworkUsed(AssertionError):
    """A test reached for Instagram instead of a stub."""


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Fail any test whose code path sends a real request (instagrapi uses requests)."""
    def refuse(self, request, **kwargs):
        raise NetworkUsed(f"test tried to reach the network: {request.method} {request.url}")
    monkeypatch.setattr(requests.Session, "send", refuse)
