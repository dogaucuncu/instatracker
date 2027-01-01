import logging
import threading
from typing import Optional
from fastapi import APIRouter, HTTPException, BackgroundTasks
from services import instagram_service as ig
from services import tracker_service
import database as db

router = APIRouter(prefix="/api/scan", tags=["scan"])
logger = logging.getLogger(__name__)

# The last scan started from this page: is it still going, and if not, how did it
# end (the answer /status gives) and when.
_scan_state: dict = {"running": False, "outcome": None, "ended_at": ""}
# Guards the check-and-set of _scan_state["running"]: two clicks arriving
# together must not both see "not running" and both queue a scan.
_start_lock = threading.Lock()


def _do_scan():
    try:
        _scan_state["outcome"] = {"status": "completed", "result": tracker_service.run_scan()}
    except Exception as e:
        _scan_state["outcome"] = {"status": "error", "message": str(e)}
    finally:
        _scan_state["ended_at"] = db.utcnow().isoformat()
        _scan_state["running"] = False


@router.post("/start")
def start_scan(background_tasks: BackgroundTasks):
    """Start a new follower scan in the background."""
    if not ig.is_logged_in():
        raise HTTPException(401, "Önce giriş yapmalısınız.")

    with _start_lock:
        if _scan_state["running"]:
            raise HTTPException(409, "Zaten bir tarama çalışıyor. Lütfen bekleyin.")
        if ig.busy():
            raise HTTPException(409, "Şu an başka bir Instagram işlemi sürüyor; o bitince tekrar deneyin.")

        try:
            tracker_service.check_scan_allowed()
        except tracker_service.ScanTooSoon as e:
            raise HTTPException(429, str(e))

        _scan_state["running"] = True
    background_tasks.add_task(_do_scan)

    return {"status": "started", "message": "Tarama başlatıldı. Bu işlem birkaç dakika sürebilir..."}


@router.get("/status")
def scan_status():
    """Is a scan running, here or in the CLI? If not, how did the last one end?"""
    last = next(iter(tracker_service.scan_history(1)), None)
    if _scan_state["running"] or (last and last["status"] == "running"):
        return {"status": "running", "message": "Tarama devam ediyor..."}

    if last and last["started_at"] > _scan_state["ended_at"]:
        # Not started from here: the history is all there is to know about it.
        if last["status"] == "completed":
            message = tracker_service.summary(last["lost_followers"], last["new_followers"])
            return {"status": "completed", "result": {"message": message}}
        return {"status": "error", "message": last["error_message"]}

    return _scan_state["outcome"] or {"status": "idle", "message": "Tarama bekleniyor."}


@router.get("/history")
def scan_history(limit: int = 20, before: Optional[int] = None):
    """Get scan history, newest first; before=<id> continues after that scan."""
    return tracker_service.scan_history(limit, before)
