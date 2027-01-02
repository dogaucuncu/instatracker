"""Regression tests for the backend review fixes.

Run with:  bash .claude/verify.sh  (from the repository root)
Throwaway SQLite files and a stubbed Instagram layer: no network, no real data.
"""
import json
import re
import socket
import sys
import tempfile
import threading
import urllib.request
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
import database as db  # noqa: E402
from services import instagram_service as ig  # noqa: E402
import services.tracker_service as tracker  # noqa: E402


def _user(pk: str) -> dict:
    return {"pk": pk, "username": f"kisi{pk}", "full_name": "", "profile_pic_url": None}


@pytest.fixture
def data_dir(monkeypatch):
    """An empty data directory, with database.py pointed at its unassigned file."""
    directory = Path(tempfile.mkdtemp())
    monkeypatch.setattr(config, "DATA_DIR", directory)
    monkeypatch.setattr(config, "DB_PATH", directory / "instatracker.db")
    monkeypatch.setattr(db, "DB_PATH", directory / "instatracker.db")
    db.init_db()
    return directory


@pytest.fixture
def big_account(data_dir, monkeypatch):
    """An account with 200 followers, already scanned once, and a stub Instagram."""
    state = {"followers": [str(i) for i in range(200)], "profile_count": 200, "checked": []}

    monkeypatch.setattr(ig, "open_app", lambda: None)
    monkeypatch.setattr(ig, "get_followers", lambda: [_user(p) for p in state["followers"]])
    monkeypatch.setattr(ig, "get_following", lambda: [_user("x")])
    monkeypatch.setattr(ig, "check_user_status", lambda pk, username: "active")

    def confirms(pk, username):
        state["checked"].append(pk)
        return True

    def profile_counts():
        state["profile_fetches"] = state.get("profile_fetches", 0) + 1
        if state["profile_count"] is None:
            return {}
        return {"followers": state["profile_count"], "following": 1}

    monkeypatch.setattr(ig, "confirms_unfollow", confirms)
    monkeypatch.setattr(ig, "get_own_counts", profile_counts)
    monkeypatch.setattr(tracker, "check_scan_allowed", lambda: None)
    monkeypatch.setattr(tracker, "INTER_FETCH_MIN_DELAY", 0.0)
    monkeypatch.setattr(tracker, "INTER_FETCH_MAX_DELAY", 0.0)

    tracker.run_scan()  # baseline
    state["checked"].clear()
    del state["profile_fetches"]
    return state


def _events(event_type="unfollowed"):
    return db.get_events(event_type=event_type, limit=1000)


# ── 1. A short listing is not a mass departure ───────────────────────────────

def test_truncated_listing_aborts_without_checking_anyone(big_account):
    """Regression: a listing cut from 200 to 40 queued 160 people for two
    individual lookups each — hours of scraping-shaped traffic over people who
    never left. The profile still says 200, so the list is short, not the
    following."""
    big_account["followers"] = [str(i) for i in range(40)]

    with pytest.raises(tracker.IncompleteFetch):
        tracker.run_scan()

    assert big_account["checked"] == []
    assert _events() == []
    assert db.get_snapshot_count() == 1           # the failed scan saved nothing
    assert db.get_scan_history(1)[0]["status"] == "failed"


def test_unreadable_profile_count_also_aborts(big_account):
    big_account["followers"] = [str(i) for i in range(40)]
    big_account["profile_count"] = None

    with pytest.raises(tracker.IncompleteFetch):
        tracker.run_scan()
    assert big_account["checked"] == []


def test_real_mass_departure_is_checked_in_capped_batches(big_account):
    """The profile agrees that 160 left: check only the cap this scan, keep the
    rest in the snapshot unverified, and pick them up in later scans."""
    big_account["followers"] = [str(i) for i in range(40)]
    big_account["profile_count"] = 40
    cap = config.MAX_PERSON_CHECKS_PER_SCAN

    result = tracker.run_scan()

    assert len(big_account["checked"]) == cap
    assert result["lost_followers"] == cap
    assert result["deferred"] == 160 - cap
    assert len(_events()) == cap
    # Deferred people are kept so the next scan meets them again, not dropped.
    assert len(db.get_latest_follower_snapshot_users()) == 200 - cap

    big_account["checked"].clear()
    tracker.run_scan()
    assert len(big_account["checked"]) == cap
    assert len(_events()) == 2 * cap
    assert not set(big_account["checked"]) & {e["user_pk"] for e in _events()[cap:]}


def test_ordinary_departures_do_not_fetch_the_profile(big_account):
    big_account["followers"] = [str(i) for i in range(195)]

    result = tracker.run_scan()

    assert "profile_fetches" not in big_account
    assert result["lost_followers"] == 5
    assert result["deferred"] == 0


# ── 2. Each account has its own database ─────────────────────────────────────

def _scan_with(db_file: Path, owner: str | None, scans: int = 1) -> None:
    """Fill db_file the way a version before per-account files did."""
    previous = db.DB_PATH
    db.DB_PATH = db_file
    try:
        db.init_db()
        for _ in range(scans):
            db.complete_scan(db.create_scan(), 0, 0)
        if owner:
            db.save_account(owner, "eski", "", "")
    finally:
        db.DB_PATH = previous


def test_unowned_legacy_database_is_adopted(data_dir):
    legacy = data_dir / "instatracker.db"
    _scan_with(legacy, owner=None, scans=3)

    path = db.use_account("111")

    assert path == data_dir / "instatracker-111.db"
    assert len(db.get_scan_history(10)) == 3
    assert not legacy.exists()                    # moved, not copied


def test_legacy_database_of_another_account_is_left_alone(data_dir):
    legacy = data_dir / "instatracker.db"
    _scan_with(legacy, owner="999", scans=2)

    db.use_account("111")
    assert db.get_scan_history(10) == []          # 111 starts clean

    db.use_account("999")
    assert len(db.get_scan_history(10)) == 2      # 999 gets its own history back


def test_switching_accounts_never_mixes_their_records(data_dir):
    db.use_account("111")
    db.complete_scan(db.create_scan(), 0, 0)
    db.use_account("222")
    assert db.get_scan_history(10) == []
    db.use_account(None)
    assert db.DB_PATH == config.DB_PATH
    db.use_account("111")
    assert len(db.get_scan_history(10)) == 1


# ── 3. One Instagram operation at a time ─────────────────────────────────────

def test_exclusive_refuses_a_second_operation():
    with ig.exclusive("tarama"):
        assert ig.busy()
        with pytest.raises(ig.Busy):
            with ig.exclusive("takipten çıkma"):
                pass
    assert not ig.busy()


@pytest.fixture
def web(monkeypatch, data_dir):
    import main
    from routes import tracker as scan_routes
    monkeypatch.setattr(scan_routes, "_scan_state", {"running": False, "outcome": None, "ended_at": ""})
    monkeypatch.setattr(ig, "is_logged_in", lambda: True)
    sent = []
    monkeypatch.setattr(ig, "unfollow_user", lambda pk: sent.append(pk) or True)
    monkeypatch.setattr(ig, "logout", lambda: sent.append("logout"))
    client = TestClient(main.app, base_url=f"http://127.0.0.1:{main.PORT}",
                        headers={"Origin": main.ALLOWED_ORIGINS[0]})
    return client, sent


def test_unfollow_during_a_scan_answers_409_and_sends_nothing(web):
    client, sent = web
    with ig.exclusive("tarama"):
        res = client.post("/api/actions/unfollow", json={"user_pk": "5", "username": "kisi5"})
    assert res.status_code == 409
    assert sent == []

    res = client.post("/api/actions/unfollow", json={"user_pk": "5", "username": "kisi5"})
    assert res.status_code == 200
    assert sent == ["5"]


def test_logout_during_a_scan_answers_409(web):
    client, sent = web
    with ig.exclusive("tarama"):
        assert client.post("/api/auth/logout").status_code == 409
    assert sent == []
    assert client.post("/api/auth/logout").status_code == 200


def test_start_during_another_operation_answers_409(web):
    client, _ = web
    with ig.exclusive("takipten çıkma"):
        assert client.post("/api/scan/start").status_code == 409


def test_run_scan_refuses_to_overlap(big_account):
    started, release = threading.Event(), threading.Event()

    def slow_open_app():
        started.set()
        release.wait(5)

    ig_open_app = ig.open_app
    try:
        ig.open_app = slow_open_app
        worker = threading.Thread(target=tracker.run_scan)
        worker.start()
        assert started.wait(5)
        with pytest.raises(ig.Busy):
            tracker.run_scan()
        release.set()
        worker.join(5)
    finally:
        ig.open_app = ig_open_app


# ── 4. Signing out keeps the device ──────────────────────────────────────────

def test_logout_keeps_the_device_and_drops_the_login(data_dir, monkeypatch):
    session = data_dir / "session.json"
    session.write_text(json.dumps({
        "uuids": {"phone_id": "p"}, "device_settings": {"device": "a52"},
        "user_agent": "Instagram 1", "mid": "m",
        "authorization_data": {"ds_user_id": "111", "sessionid": "gizli"},
        "cookies": {"sessionid": "gizli"},
    }))
    monkeypatch.setattr(ig, "SESSION_FILE", session)
    monkeypatch.setattr(ig, "_client", None)
    ended = []

    class SavedSession:
        def logout(self):
            ended.append(True)

    monkeypatch.setattr(ig, "_saved_client", lambda: SavedSession())

    ig.logout()

    # A fresh process (the CLI) has no client in memory: the saved session is
    # still ended at Instagram, with one request.
    assert ended == [True]

    kept = json.loads(session.read_text())
    assert set(kept) == {"uuids", "device_settings", "user_agent", "mid"}
    assert "gizli" not in session.read_text()
    assert db.DB_PATH == config.DB_PATH


# ── 5. An expired session ends the scan and the sign-in ──────────────────────

def test_expired_session_during_scan_signs_out(big_account, monkeypatch):
    from instagrapi.exceptions import LoginRequired

    def expired():
        raise LoginRequired("login_required")

    signed_out = []
    monkeypatch.setattr(ig, "get_followers", expired)
    monkeypatch.setattr(ig, "invalidate_session", lambda: signed_out.append(True))

    with pytest.raises(RuntimeError, match="oturumu sona erdi"):
        tracker.run_scan()
    assert signed_out == [True]
    assert db.get_scan_history(1)[0]["status"] == "failed"


# ── 6. A scan killed with its process does not stay "running" ────────────────

def test_interrupted_scan_is_closed_when_the_history_is_opened(web):
    """Regression: only a scan started three hours ago was closed, so one cut off
    by closing the window was still shown as running after a restart."""
    client, _ = web
    db.create_scan()                               # its process was killed

    with ig.exclusive("tarama"):                   # a scan really is running
        assert client.get("/api/scan/history").json()[0]["status"] == "running"

    last = client.get("/api/scan/history").json()[0]
    assert last["status"] == "failed"
    assert "yarıda kaldı" in last["error_message"]


def test_next_scan_closes_an_interrupted_one(big_account):
    killed = db.create_scan()
    tracker.run_scan()
    assert {s["id"]: s["status"] for s in db.get_scan_history(10)}[killed] == "failed"


# ── The page follows a scan started from the command line ────────────────────

def test_status_follows_a_scan_in_the_cli(web, monkeypatch):
    """Regression: the page knew only its own scans. With one running in the CLI
    it answered with its own previous result, as if that were news."""
    client, _ = web
    monkeypatch.setattr(tracker, "run_scan", lambda: {"message": "sayfanın kendi taraması"})
    monkeypatch.setattr(tracker, "check_scan_allowed", lambda: None)
    assert client.post("/api/scan/start").status_code == 200
    own = {"status": "completed", "result": {"message": "sayfanın kendi taraması"}}
    assert client.get("/api/scan/status").json() == own

    with ig.exclusive("tarama"):                   # the CLI scans
        scan_id = db.create_scan()
        assert client.get("/api/scan/status").json()["status"] == "running"
        assert client.post("/api/scan/start").status_code == 409
        db.complete_scan(scan_id, new_followers=2, lost_followers=1)
    assert client.get("/api/scan/status").json() == {
        "status": "completed",
        "result": {"message": "Tarama tamamlandı. 1 kişi takibi bıraktı, 2 yeni takipçi var."},
    }

    with ig.exclusive("tarama"):
        db.fail_scan(db.create_scan(), "Instagram'a ulaşılamadı.")
    assert client.get("/api/scan/status").json() == {"status": "error", "message": "Instagram'a ulaşılamadı."}


def test_status_reports_why_a_scan_could_not_start(web, monkeypatch):
    client, _ = web
    db.complete_scan(db.create_scan(), 0, 0)

    def too_soon():
        raise tracker.ScanTooSoon("Yaklaşık 5 dakika sonra tekrar deneyin.")

    monkeypatch.setattr(tracker, "run_scan", too_soon)
    monkeypatch.setattr(tracker, "check_scan_allowed", lambda: None)
    client.post("/api/scan/start")
    assert client.get("/api/scan/status").json() == {
        "status": "error", "message": "Yaklaşık 5 dakika sonra tekrar deneyin."}


# ── Long lists are paged, not cut ────────────────────────────────────────────

def test_lists_can_be_read_to_the_end(web):
    """Regression: the page showed 200 of 230 people, and 20 of 25 scans, and
    nothing could be done to see the rest."""
    client, _ = web
    with db.transaction():
        for i in range(230):
            db.save_event(str(i), f"kisi{i}", "", None, "unfollowed")
        for _ in range(25):
            db.complete_scan(db.create_scan(), 0, 0)

    first = client.get("/api/events/unfollowers?limit=200").json()
    db.save_event("999", "yeni", "", None, "unfollowed")      # found while the page is open
    rest = client.get(f"/api/events/unfollowers?limit=200&before={first[-1]['id']}").json()
    assert (len(first), len(rest)) == (200, 30)
    assert [int(e["user_pk"]) for e in first + rest] == list(range(229, -1, -1))   # newest first

    scans = client.get("/api/scan/history?limit=20").json()
    scans += client.get(f"/api/scan/history?limit=20&before={scans[-1]['id']}").json()
    assert [s["id"] for s in scans] == list(range(25, 0, -1))


# ── 7. Old snapshots are pruned, event windows survive ───────────────────────

def test_snapshots_are_pruned_and_windows_kept(big_account, monkeypatch):
    monkeypatch.setattr(tracker, "SNAPSHOTS_TO_KEEP", 3)
    big_account["followers"] = [str(i) for i in range(199)]   # #199 leaves
    tracker.run_scan()
    window = _events()[0]["window_start"]
    assert window

    for _ in range(5):
        tracker.run_scan()

    assert db.get_snapshot_count() == 3
    assert _events()[0]["window_start"] == window


# ── A scan's result is stored all at once ────────────────────────────────────

def _crash_while_saving_events(monkeypatch, exc):
    def crash(*a, **k):
        raise exc
    monkeypatch.setattr(db, "save_event", crash)


@pytest.mark.parametrize("exc", [RuntimeError("disk dolu"), KeyboardInterrupt()])
def test_scan_interrupted_while_saving_stores_nothing(big_account, monkeypatch, exc):
    """Regression: the snapshot was committed before the events. A crash or
    Ctrl+C in between kept the new snapshot (without the people who left), so
    the next scan saw no change and those departures were lost for good."""
    snapshots_before = db.get_snapshot_count()
    big_account["followers"] = [str(i) for i in range(195)]   # five leave
    real_save_event = db.save_event
    _crash_while_saving_events(monkeypatch, exc)

    with pytest.raises(type(exc)):
        tracker.run_scan()

    assert db.get_snapshot_count() == snapshots_before   # the snapshot rolled back too
    assert len(db.get_latest_follower_snapshot_users()) == 200
    assert db.get_scan_history(1)[0]["status"] == "failed"

    # The next scan meets the same five departures and records them.
    monkeypatch.setattr(db, "save_event", real_save_event)
    result = tracker.run_scan()
    assert result["lost_followers"] == 5
    assert len(_events()) == 5


def test_first_scan_interrupted_leaves_no_half_baseline(data_dir, monkeypatch):
    monkeypatch.setattr(ig, "open_app", lambda: None)
    monkeypatch.setattr(ig, "get_own_counts", lambda: {"followers": 1, "following": 1})
    monkeypatch.setattr(ig, "get_followers", lambda: [_user("1")])
    monkeypatch.setattr(ig, "get_following", lambda: [_user("2")])
    monkeypatch.setattr(tracker, "check_scan_allowed", lambda: None)
    monkeypatch.setattr(tracker, "INTER_FETCH_MIN_DELAY", 0.0)
    monkeypatch.setattr(tracker, "INTER_FETCH_MAX_DELAY", 0.0)

    def crash(*a, **k):
        raise RuntimeError("kesildi")

    monkeypatch.setattr(db, "save_following_snapshot", crash)

    with pytest.raises(RuntimeError, match="kesildi"):
        tracker.run_scan()
    assert db.get_snapshot_count() == 0           # no follower list without its following list


def test_readers_see_the_previous_state_until_commit(data_dir):
    """The web page reads from other threads while a scan writes."""
    seen = {}
    with db.transaction():
        db.complete_scan(db.create_scan(), 0, 0)
        reader = threading.Thread(target=lambda: seen.update(n=len(db.get_scan_history(10))))
        reader.start()
        reader.join(5)
    assert seen["n"] == 0
    assert len(db.get_scan_history(10)) == 1


# ── Renamed people show under their current name ─────────────────────────────

def test_scan_updates_names_on_past_events(big_account, monkeypatch, caplog):
    caplog.set_level("INFO")
    big_account["followers"] = [str(i) for i in range(199)]   # #199 leaves
    tracker.run_scan()
    assert _events()[0]["username"] == "kisi199"

    renamed = {"pk": "199", "username": "yeni_ad", "full_name": "Yeni Ad", "profile_pic_url": None}
    monkeypatch.setattr(ig, "get_following", lambda: [_user("x"), renamed])   # still followed by us
    tracker.run_scan()

    event = _events()[0]
    assert (event["username"], event["full_name"]) == ("yeni_ad", "Yeni Ad")
    assert db.find_people_by_username("yeni_ad")[0]["user_pk"] == "199"
    # Every scan used to log "Updated names on -1 event(s)".
    assert [r.message for r in caplog.records if "Updated names" in r.message] == [
        "[Scan 3] Updated names on 1 event(s)"]


def test_username_lookup_rejects_path_characters(monkeypatch):
    class Client:
        delay_range = [1.0, 2.0]

        def navigate(self, module):
            raise AssertionError("a malformed name reached Instagram")

    monkeypatch.setattr(ig, "_client", Client())
    with pytest.raises(ValueError):
        ig.find_user_by_username("../../x")


# ── start.bat ────────────────────────────────────────────────────────────────

def test_the_page_is_opened_once_the_server_answers(data_dir, monkeypatch):
    """Regression: start.bat opened it after four seconds, while the first run was
    still installing the packages, so the browser showed an error page."""
    import main

    start_bat = (Path(__file__).resolve().parents[2] / "start.bat").read_text(encoding="ascii")
    assert re.findall(r"^set OPEN_PAGE=(\S+)$", start_bat, flags=re.M) == ["http://localhost:8000"]

    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        page = f"http://localhost:{free.getsockname()[1]}"
    opened, done = [], threading.Event()

    def browser(url):
        opened.append((url, urllib.request.urlopen(url, timeout=5).status))
        done.set()

    monkeypatch.setattr(config, "OPEN_PAGE", page)
    monkeypatch.setattr(main.webbrowser, "open", browser)
    server = uvicorn.Server(uvicorn.Config(main.app, port=int(page.rsplit(":", 1)[1]), log_level="warning"))
    running = threading.Thread(target=server.run)
    running.start()
    done.wait(10)
    server.should_exit = True
    running.join(10)
    assert opened == [(page, 200)]
