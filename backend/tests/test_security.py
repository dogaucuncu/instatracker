"""Request-origin guards and security headers in main.py.

Run with:  bash .claude/verify.sh  (from the repository root)
No request here gets as far as Instagram: most are refused outright or turned
away by the not-logged-in check.
"""
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import database as db  # noqa: E402
import main  # noqa: E402
from services import instagram_service as svc  # noqa: E402

ALLOWED = main.ALLOWED_ORIGINS[0]


@pytest.fixture
def client(monkeypatch):
    # Not logged in, so a request that gets past the guards stops at the
    # route's own 401 instead of reaching Instagram.
    monkeypatch.setattr(svc, "_client", None)
    # The served page's own host; TestClient's default "testserver" is exactly
    # the kind of foreign Host the app must refuse.
    return TestClient(main.app, base_url=f"http://127.0.0.1:{main.PORT}")


@pytest.mark.parametrize("path", ["/api/scan/start", "/api/auth/logout", "/api/actions/unfollow"])
def test_cross_site_post_is_refused(client, path):
    res = client.post(path, headers={"Origin": "https://kotu-site.example", "Content-Type": "text/plain"})
    assert res.status_code == 403


def test_null_origin_is_refused(client):
    # Sandboxed iframes and file:// pages send Origin: null.
    res = client.post("/api/auth/logout", headers={"Origin": "null"})
    assert res.status_code == 403


def test_own_page_post_reaches_the_route(client):
    res = client.post("/api/scan/start", headers={"Origin": ALLOWED})
    assert res.status_code == 401  # the route's own "log in first"


def test_post_without_origin_reaches_the_route(client):
    # curl, the CLI: not a web page, so nothing a visited site could forge.
    res = client.post("/api/scan/start")
    assert res.status_code == 401


def test_cross_site_get_is_not_blocked_by_origin_guard(client):
    # Reads stay readable to the page itself; CORS keeps other sites from
    # seeing the response.
    db.init_db()
    res = client.get("/api/scan/status", headers={"Origin": "https://kotu-site.example"})
    assert res.status_code == 200


def test_foreign_host_header_is_refused(client):
    # DNS rebinding: a hostile domain pointed at 127.0.0.1.
    res = client.get("/api/scan/status", headers={"Host": f"kotu-site.example:{main.PORT}"})
    assert res.status_code == 400


def test_page_carries_strict_csp(client):
    res = client.get("/")
    assert res.status_code == 200
    csp = res.headers["content-security-policy"]
    assert "script-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert "unsafe-inline" not in csp
    assert res.headers["x-frame-options"] == "DENY"


def test_served_html_has_no_inline_script_or_style():
    # The CSP forbids both, so either one would silently stop working.
    html = (main.FRONTEND_DIR / "index.html").read_text(encoding="utf-8")
    assert "style=" not in html
    assert "<script>" not in html
    assert " on" + "click=" not in html
