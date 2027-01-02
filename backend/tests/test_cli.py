"""Command-line interface (cli.py) regression tests.

Run with:  bash .claude/verify.sh  (from the repository root)
Commands run through click's test runner against a temporary data directory
(tests/conftest.py) with the Instagram layer stubbed: no network.
"""
import json
import subprocess
import sys
import textwrap
import time
from datetime import timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner
from rich.console import Console

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import cli  # noqa: E402
import config  # noqa: E402
import database as db  # noqa: E402
from services import instagram_service as ig  # noqa: E402
import services.tracker_service as tracker  # noqa: E402

ACCOUNT = "7"


def run(*args, input=None):
    return CliRunner().invoke(cli.cli, list(args), input=input)


def _sign_in_on_disk():
    """A session.json signed in as ACCOUNT, as a past login leaves it."""
    ig.SESSION_FILE.write_text(json.dumps({
        "uuids": {"phone_id": "p"},
        "authorization_data": {"ds_user_id": ACCOUNT, "sessionid": "s"},
    }))


@pytest.fixture
def signed_in(monkeypatch):
    """Signed in, with a few records; asking Instagram fails the test."""
    _sign_in_on_disk()
    db.use_account(ACCOUNT)
    db.save_account(ACCOUNT, "ben", "Ben", None)
    db.complete_scan(db.create_scan(), 0, 0)
    db.save_event("5", "ayse", "Ayşe [/] Yılmaz", None, "unfollowed")
    db.save_event("6", "mert", "Mert [bold red]KIRMIZI", None, "unfollowed")
    db.record_window_starts()

    def no_instagram(*a, **k):
        raise AssertionError("a command that only reads records asked Instagram")

    monkeypatch.setattr(ig, "load_session", no_instagram)
    monkeypatch.setattr(cli, "_DISPLAY_TZ", timezone(timedelta(hours=3)))
    # Wide enough that no name is wrapped across lines in the table.
    monkeypatch.setattr(cli, "console", Console(width=200))


# ── 1. Names from Instagram are text, not markup ─────────────────────────────

def test_brackets_in_a_name_are_shown_not_parsed(signed_in):
    """Regression: one full name containing "[/]" made rich raise MarkupError
    and the whole list failed to print."""
    res = run("unfollowers")

    assert res.exit_code == 0, res.output
    assert "Ayşe [/] Yılmaz" in res.output
    assert "Mert [bold red]KIRMIZI" in res.output


# ── 2. Sign-in through the device-approval step ──────────────────────────────

def test_login_waits_for_phone_approval(monkeypatch):
    monkeypatch.setattr(ig, "load_session", lambda: False)
    monkeypatch.setattr(ig, "login", lambda u, p: {
        "status": "challenge_required",
        "message": "... ardından 'Devam Et' butonuna basın.",
    })
    answers = iter([{"status": "challenge_still_pending", "message": "Henüz onaylanmadı."},
                    {"status": "ok"}])
    monkeypatch.setattr(ig, "retry_challenge", lambda: next(answers))
    saved = []
    monkeypatch.setattr(ig, "save_signed_in_account",
                        lambda: saved.append(1) or {"username": "ben"})
    monkeypatch.setattr(cli.Prompt, "ask", lambda *a, **k: "  ben  " if not k.get("password") else "sifre")

    res = run("login", input="y\ny\n")

    assert res.exit_code == 0, res.output
    assert "Devam Et" not in res.output          # the web page's button, not ours
    assert "Giriş başarılı" in res.output
    assert saved == [1]


def test_login_reuses_a_valid_session(monkeypatch):
    _sign_in_on_disk()
    db.use_account(ACCOUNT)
    db.save_account(ACCOUNT, "ben", "Ben", None)
    monkeypatch.setattr(ig, "load_session", lambda: True)

    def password_login(*a):
        raise AssertionError("password login although the saved session is valid")

    monkeypatch.setattr(ig, "login", password_login)

    res = run("login")
    assert res.exit_code == 0, res.output
    assert "Zaten giriş yapılmış" in res.output


def test_login_failure_exits_non_zero(monkeypatch):
    monkeypatch.setattr(ig, "load_session", lambda: False)
    monkeypatch.setattr(ig, "login", lambda u, p: {"status": "error", "message": "Şifre hatalı."})
    monkeypatch.setattr(cli.Prompt, "ask", lambda *a, **k: "x")

    res = run("login")
    assert res.exit_code == 1
    assert "Şifre hatalı." in res.output


# ── A login that cannot be checked right now is not an ended one ─────────────

def _cannot_reach_instagram(monkeypatch):
    def load_session():
        raise ig.InstagramError("Instagram'a ulaşılamadı.")
    monkeypatch.setattr(ig, "load_session", load_session)


@pytest.mark.parametrize("command", [["login"], ["scan"], ["unfollow", "ayse"]])
def test_without_internet_no_password_is_asked(signed_in, monkeypatch, command):
    """Regression: without internet `login` asked for the password, and the other
    commands said that the session had ended."""
    _cannot_reach_instagram(monkeypatch)

    def ask(*args, **kwargs):
        raise AssertionError("asked for the username or the password")

    monkeypatch.setattr(cli.Prompt, "ask", ask)
    monkeypatch.setattr(tracker, "check_scan_allowed", lambda: None)
    scans = len(db.get_scan_history(10))

    res = run(*command, input="y\n")

    assert res.exit_code == 1
    assert "Instagram'a ulaşılamadı." in res.output
    assert "sona ermiş" not in res.output
    assert len(db.get_scan_history(10)) == scans       # no scan was started


def test_unfollow_says_why_it_failed(signed_in, monkeypatch):
    monkeypatch.setattr(ig, "load_session", lambda: True)

    def slow_down(pk):
        raise ig.InstagramError("Birkaç saat hiçbir işlem yapmadan bekleyin.")

    monkeypatch.setattr(ig, "unfollow_user", slow_down)
    res = run("unfollow", "ayse", input="y\n")
    assert res.exit_code == 1
    assert "Birkaç saat hiçbir işlem yapmadan bekleyin." in res.output


# ── 3. Reading records needs no network ──────────────────────────────────────

@pytest.mark.parametrize("command", ["unfollowers", "blockers", "deactivated", "new-followers", "stats", "status"])
def test_reading_commands_never_ask_instagram(signed_in, command):
    res = run(command)
    assert res.exit_code == 0, res.output


def test_lists_are_printed_to_the_end(signed_in):
    """Regression: they stopped at 100 people and called that the total."""
    with db.transaction():
        for i in range(120):
            db.save_event(str(1000 + i), f"kisi{i}", "", None, "new_follower")
    res = run("new-followers")
    assert "@kisi0 " in res.output and "@kisi119 " in res.output
    assert "Toplam: 120 kayıt" in res.output


def test_reading_without_a_login_fails(monkeypatch):
    res = run("unfollowers")
    assert res.exit_code == 1
    assert "Giriş yapılmamış" in res.output


# ── 4. A failed scan prints its message, logs the rest ───────────────────────

def test_scan_error_has_no_traceback_and_is_logged(signed_in, monkeypatch):
    monkeypatch.setattr(ig, "load_session", lambda: True)
    monkeypatch.setattr(tracker, "check_scan_allowed", lambda: None)
    monkeypatch.setattr(ig, "open_app", lambda: None)
    monkeypatch.setattr(ig, "get_own_counts", lambda: {"followers": 5, "following": 5})

    def short_list():
        raise tracker.IncompleteFetch("Instagram takipçi listesini eksik döndürdü.")

    monkeypatch.setattr(ig, "get_followers", short_list)

    res = run("scan")

    assert res.exit_code == 1
    assert "eksik döndürdü" in res.output
    assert "Traceback" not in res.output
    assert "Traceback" in (config.DATA_DIR / "cli.log").read_text(encoding="utf-8")


# ── 5. Ctrl+C closes the scan record ─────────────────────────────────────────

def test_interrupted_scan_is_not_left_running(signed_in, monkeypatch):
    monkeypatch.setattr(ig, "load_session", lambda: True)
    monkeypatch.setattr(tracker, "check_scan_allowed", lambda: None)
    monkeypatch.setattr(ig, "open_app", lambda: None)
    monkeypatch.setattr(ig, "get_own_counts", lambda: {"followers": 5, "following": 5})

    def ctrl_c():
        raise KeyboardInterrupt

    monkeypatch.setattr(ig, "get_followers", ctrl_c)

    res = run("scan")

    assert res.exit_code == 130
    last = db.get_scan_history(1)[0]
    assert last["status"] == "failed"
    assert "kesildi" in last["error_message"]


# ── 6. Local time, and the span rather than a moment ─────────────────────────

def test_times_are_local_and_events_show_their_window(monkeypatch):
    monkeypatch.setattr(cli, "_DISPLAY_TZ", timezone(timedelta(hours=3)))

    assert cli._local("2026-12-18T22:30:00") == "19.12.2026 01:30"   # next day in Turkey
    assert cli._window("2026-12-18T07:00:00", "2026-12-18T11:00:00") == "18.12.2026 10:00–14:00"
    assert cli._window("2026-12-10T07:00:00", "2026-12-18T11:00:00") == "10.12.2026 – 18.12.2026"
    assert cli._window(None, "2026-12-18T11:00:00") == "en geç 18.12.2026"


def test_status_without_scans_says_so(monkeypatch):
    _sign_in_on_disk()
    db.use_account(ACCOUNT)
    res = run("status")
    assert res.exit_code == 0, res.output
    assert "Henüz yok" in res.output and "None" not in res.output


# ── 7. The CLI and the server never use Instagram at the same time ───────────

def test_operation_lock_holds_across_processes(tmp_path):
    """A scan in the web server is another process: the lock must reach it."""
    holder = textwrap.dedent(f"""
        import sys, time
        from pathlib import Path
        sys.path.insert(0, {str(Path(cli.__file__).parent)!r})
        import config
        config.DATA_DIR = Path({str(config.DATA_DIR)!r})
        from services import instagram_service as ig
        with ig.exclusive("tarama"):
            print("held", flush=True)
            time.sleep(30)
    """)
    proc = subprocess.Popen([sys.executable, "-c", holder], stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "held"
        assert ig.busy()
        with pytest.raises(ig.Busy):
            with ig.exclusive("takipten çıkma"):
                pass
    finally:
        proc.kill()
        proc.wait()
    deadline = time.time() + 5
    while ig.busy() and time.time() < deadline:
        time.sleep(0.05)
    assert not ig.busy()        # released when its holder is gone, even killed


def test_cli_unfollow_refuses_while_busy(signed_in, monkeypatch):
    db.save_event("8", "zeynep", "Zeynep", None, "unfollowed")
    sent = []
    monkeypatch.setattr(ig, "unfollow_user", lambda pk: sent.append(pk) or True)
    with ig.exclusive("tarama"):
        res = run("unfollow", "zeynep", input="y\n")
    assert res.exit_code == 1
    assert sent == []


# ── 8. unfollow: find the person first, then ask ─────────────────────────────

def _instagram_says(monkeypatch, answer):
    """Stub the one username lookup; returns the list of names asked about."""
    asked = []
    monkeypatch.setattr(ig, "load_session", lambda: True)
    monkeypatch.setattr(ig, "find_user_by_username", lambda name: asked.append(name) or answer)
    return asked


def test_unfollow_unknown_name_asks_nothing(signed_in, monkeypatch):
    asked = _instagram_says(monkeypatch, None)
    res = run("unfollow", "olmayan")
    assert res.exit_code == 1
    assert asked == ["olmayan"]
    assert "emin misiniz" not in res.output
    assert "bulunamadı" in res.output


def test_unfollow_finds_someone_renamed_since_the_last_scan(signed_in, monkeypatch):
    """Regression: a person recorded as @eski_ad who is @yeni_ad today could
    not be found by their current name until the next scan."""
    db.save_event("12", "eski_ad", "Selin", None, "unfollowed")
    asked = _instagram_says(monkeypatch, {"pk": "12", "username": "yeni_ad", "full_name": "Selin"})
    sent = []
    monkeypatch.setattr(ig, "unfollow_user", lambda pk: sent.append(pk) or True)

    res = run("unfollow", "yeni_ad", input="y\n")

    assert res.exit_code == 0, res.output
    assert asked == ["yeni_ad"]
    assert "eski_ad" in res.output                     # "recorded as @eski_ad"
    assert sent == ["12"]


def test_unfollow_known_name_needs_no_lookup(signed_in, monkeypatch):
    db.save_event("13", "tek", "Tek Kişi", None, "unfollowed")
    asked = _instagram_says(monkeypatch, None)
    monkeypatch.setattr(ig, "unfollow_user", lambda pk: True)

    res = run("unfollow", "tek", input="y\n")

    assert res.exit_code == 0, res.output
    assert asked == []


def test_unfollow_stranger_is_flagged(signed_in, monkeypatch):
    _instagram_says(monkeypatch, {"pk": "77", "username": "yabanci", "full_name": "Yabancı"})
    sent = []
    monkeypatch.setattr(ig, "unfollow_user", lambda pk: sent.append(pk) or True)

    res = run("unfollow", "yabanci", input="n\n")

    assert "kayıtlarında hiç geçmiyor" in res.output
    assert sent == []                                   # answered no


def test_unfollow_rejects_a_malformed_name_without_asking(signed_in, monkeypatch):
    asked = _instagram_says(monkeypatch, None)
    res = run("unfollow", "../../accounts/x")
    assert res.exit_code == 1
    assert asked == []


def test_unfollow_names_the_person_and_uses_following_list(signed_in, monkeypatch):
    sid = db.create_scan()
    db.save_following_snapshot(sid, [{"pk": "9", "username": "Deniz", "full_name": "Deniz Kaya",
                                      "profile_pic_url": None}])
    db.complete_scan(sid, 0, 0)
    sent = []
    monkeypatch.setattr(ig, "load_session", lambda: True)
    monkeypatch.setattr(ig, "unfollow_user", lambda pk: sent.append(pk) or True)

    res = run("unfollow", "@deniz", input="y\n")

    assert res.exit_code == 0, res.output
    assert "Deniz Kaya" in res.output
    assert sent == ["9"]


def test_ambiguous_name_is_settled_by_instagram(signed_in, monkeypatch):
    """A username can pass from one account to another: Instagram says who has it now."""
    db.save_event("10", "ortak", "Eski Sahibi", None, "unfollowed")
    db.save_event("11", "ortak", "Yeni Sahibi", None, "new_follower")
    _instagram_says(monkeypatch, {"pk": "11", "username": "ortak", "full_name": "Yeni Sahibi"})
    sent = []
    monkeypatch.setattr(ig, "unfollow_user", lambda pk: sent.append(pk) or True)

    res = run("unfollow", "ortak", input="y\n")

    assert res.exit_code == 0, res.output
    assert "Yeni Sahibi" in res.output
    assert sent == ["11"]


# ── 10. Sign-out ends the session at Instagram ───────────────────────────────

def test_cli_logout_ends_the_saved_session(monkeypatch):
    _sign_in_on_disk()
    ended = []

    class SavedSession:
        def logout(self):
            ended.append(True)

    monkeypatch.setattr(ig, "_saved_client", lambda: SavedSession())

    res = run("logout")

    assert res.exit_code == 0, res.output
    assert ended == [True]
    assert "authorization_data" not in ig.SESSION_FILE.read_text()
