"""The saved login, and what the user is told when Instagram says no.

Run with:  bash .claude/verify.sh  (from the repository root)
Instagram is a stub client, or a real one whose requests are answered here.
"""
import json
import sys
from pathlib import Path

import pytest
import requests
from fastapi.testclient import TestClient
from instagrapi.exceptions import (
    ChallengeRequired,
    ClientConnectionError,
    ClientJSONDecodeError,
    ClientThrottledError,
    FeedbackRequired,
    LoginRequired,
    PleaseWaitFewMinutes,
    RateLimitError,
    SentryBlock,
)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
import database as db  # noqa: E402
import main  # noqa: E402
from services import instagram_service as ig  # noqa: E402

OFFLINE = ClientConnectionError("ConnectionError HTTPSConnectionPool(host='i.instagram.com', port=443)")
THROTTLED = PleaseWaitFewMinutes("Please wait a few minutes before you try again.")
EXPIRED = LoginRequired("login_required")
CHECKPOINT = ChallengeRequired("challenge_required")


class Client:
    """A signed-in client to which Instagram gives one answer, whatever is asked."""
    user_id = 7
    username = None            # as instagrapi leaves it when a saved login is loaded
    delay_range = [0, 0]

    def __init__(self, answer=None):
        self.answer = answer
        self.requests = 0

    def _ask(self, *args, **kwargs):
        self.requests += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    account_info = get_timeline_feed = user_unfollow = _ask

    def reset_navigation(self):
        pass

    def navigate(self, module):
        pass


@pytest.fixture
def web(monkeypatch):
    """The page after a server restart: account 7 has records and a saved login."""
    db.use_account("7")
    db.save_account("7", "ayse", "Ayşe Yılmaz", "https://cdn/ayse.jpg")
    db.use_account(None)
    db.init_db()

    def start(answer):
        client = Client(answer)
        monkeypatch.setattr(ig, "_saved_client", lambda: client)
        return client, TestClient(main.app, base_url=f"http://127.0.0.1:{main.PORT}")

    return start


# ── What an error means ──────────────────────────────────────────────────────

@pytest.mark.parametrize("error, says", [
    (THROTTLED, "sınırlıyor"),
    (ClientThrottledError("429"), "sınırlıyor"),
    (RateLimitError("rate_limit_error"), "sınırlıyor"),
    (FeedbackRequired("feedback_required"), "sınırlıyor"),
    (SentryBlock("sentry_block"), "sınırlıyor"),
    (EXPIRED, "yeniden giriş yapın"),
    (CHECKPOINT, "güvenlik doğrulaması"),
    (ClientJSONDecodeError("JSONDecodeError Expecting value: line 1 column 1 (char 0)"), "güvenlik doğrulaması"),
    (OFFLINE, "ulaşılamadı"),
    (requests.ReadTimeout("Read timed out."), "ulaşılamadı"),
])
def test_usual_errors_are_explained(error, says):
    assert says in (ig.describe(error) or "")


def test_an_unknown_error_is_not_explained_away():
    assert ig.describe(ValueError("something odd")) is None


# ── The saved login ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("error, says", [
    (OFFLINE, "ulaşılamadı"), (THROTTLED, "sınırlıyor"), (CHECKPOINT, "güvenlik doğrulaması"),
])
def test_a_login_that_cannot_be_checked_is_kept(web, error, says):
    """Regression: without internet the page asked for the password, as if the
    login had ended. A needless password login is a strong bot signal."""
    client, page = web(error)

    res = page.get("/api/auth/status").json()

    assert res["logged_in"] is True
    assert res["account"] == {"pk": "7", "username": "ayse", "full_name": "Ayşe Yılmaz",
                              "profile_pic_url": "https://cdn/ayse.jpg"}
    assert says in res["notice"]
    assert client.requests == 1                       # asked once, not hammered
    assert page.get("/api/dashboard/stats").status_code == 200     # the records can be read


def test_an_ended_login_asks_for_the_password(web):
    _, page = web(EXPIRED)
    assert page.get("/api/auth/status").json() == {"logged_in": False, "account": None}
    assert page.get("/api/dashboard/stats").status_code == 401


def test_opening_the_page_during_a_cli_scan_sends_nothing(web):
    """The scan uses the same login: two requests at once are not what one phone does."""
    client, page = web(AssertionError("the page asked Instagram during a scan"))
    with ig.exclusive("tarama"):
        res = page.get("/api/auth/status").json()
    assert res["logged_in"] is True
    assert res["account"]["username"] == "ayse"
    assert client.requests == 0


def test_a_refused_profile_request_keeps_the_recorded_name(web, monkeypatch):
    """Regression: one refusal right after a login overwrote the recorded name
    with "unknown"."""
    db.use_account("7")
    monkeypatch.setattr(ig, "_client", Client(CHECKPOINT))

    ig.save_signed_in_account()

    account = db.get_account()
    assert account and (account["username"], account["full_name"]) == ("ayse", "Ayşe Yılmaz")


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no such permissions")
def test_session_file_is_for_this_user_only():
    """Regression: session.json was readable by every user of the computer, and
    whoever has it is signed in to the account."""
    ig.SESSION_FILE.write_text("{}")
    ig.SESSION_FILE.chmod(0o644)                      # as older versions left it
    ig._write_session_file({"authorization_data": {"ds_user_id": "7"}})
    assert ig.SESSION_FILE.stat().st_mode & 0o777 == 0o600
    assert json.loads(ig.SESSION_FILE.read_text()) == {"authorization_data": {"ds_user_id": "7"}}
    assert (config.BASE_DIR / "data").stat().st_mode & 0o777 == 0o700


# ── Security checks are confirmed on the phone ───────────────────────────────

def test_a_security_check_is_never_answered_by_the_library(monkeypatch):
    """Regression: instagrapi asked for the emailed code on the server's console,
    so the page and the scan hung, and sent a random birthday for the account."""
    sent = []

    def checkpoint(self, request, **kwargs):
        sent.append(request.url)
        res = requests.Response()
        res.status_code, res.request, res.url = 400, request, request.url
        res._content = json.dumps({
            "message": "challenge_required", "status": "fail",
            "challenge": {"api_path": "/challenge/7/abc/"},
        }).encode()
        return res

    def console(prompt=""):
        raise AssertionError(f"asked on the console: {prompt}")

    monkeypatch.setattr(requests.Session, "send", checkpoint)
    monkeypatch.setattr("builtins.input", console)
    client = ig._new_client()
    client.delay_range = []
    client.request_timeout = 0

    with pytest.raises(ChallengeRequired) as caught:
        client.private_request("friendships/7/followers/")

    assert len(sent) == 1                             # nothing sent to /challenge/
    assert "telefondan" in (ig.describe(caught.value) or "")


# ── Unfollowing ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("error, status, says", [
    (THROTTLED, 503, "sınırlıyor"),
    (OFFLINE, 503, "ulaşılamadı"),
    (CHECKPOINT, 503, "güvenlik doğrulaması"),
    (EXPIRED, 401, "yeniden giriş yapın"),
    (ValueError("something odd"), 500, "hata oluştu"),
])
def test_unfollow_says_why_it_failed(web, monkeypatch, error, status, says):
    """Regression: "slow down" and an ended session both read "an error occurred",
    which invites trying again: the surest way to get the account restricted."""
    _, page = web(None)
    db.use_account("7")
    monkeypatch.setattr(ig, "_client", Client(error))

    res = page.post("/api/actions/unfollow", json={"user_pk": "5", "username": "mert"})

    assert res.status_code == status
    assert says in res.json()["detail"]
    assert ig.is_logged_in() is (status != 401)       # an ended session signs out


# ── The two-factor code ──────────────────────────────────────────────────────

def test_the_code_may_be_typed_the_way_it_is_shown(web, monkeypatch):
    _, page = web(None)
    tried = []
    monkeypatch.setattr(ig, "verify_2fa", lambda code: tried.append(code) or {"status": "error", "message": "-"})
    for code in ("123 456", " 123-456 ", "1234 5678"):
        page.post("/api/auth/2fa", json={"code": code})
    assert tried == ["123456", "123456", "12345678"]


def test_a_malformed_code_is_refused_in_one_turkish_sentence(web):
    _, page = web(None)
    res = page.post("/api/auth/2fa", json={"code": "12ab"})
    assert res.status_code == 422
    assert res.json() == {"detail": "Doğrulama kodu sadece 4-8 haneli rakam olmalıdır."}
