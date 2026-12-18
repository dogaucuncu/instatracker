import logging
import threading
from fastapi import APIRouter, HTTPException, BackgroundTasks
from services import instagram_service as ig
from services import tracker_service
import database as db

router = APIRouter(prefix="/api/scan", tags=["scan"])
logger = logging.getLogger(__name__)

# Global scan state
_scan_state: dict = {"running": False, "result": None, "error": None}
# Guards the check-and-set of _scan_state["running"]: two clicks arriving
# together must not both see "not running" and both queue a scan.
_start_lock = threading.Lock()


def _do_scan():
    global _scan_state
    try:
        result = tracker_service.run_scan()
        _scan_state["result"] = result
        _scan_state["error"] = None
    except Exception as e:
        _scan_state["error"] = str(e)
        _scan_state["result"] = None
    finally:
        _scan_state["running"] = False


@router.post("/start")
def start_scan(background_tasks: BackgroundTasks):
    """Start a new follower scan in the background."""
    global _scan_state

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

        _scan_state = {"running": True, "result": None, "error": None}
    background_tasks.add_task(_do_scan)

    return {"status": "started", "message": "Tarama başlatıldı. Bu işlem birkaç dakika sürebilir..."}


@router.get("/status")
def scan_status():
    """Get current scan status."""
    global _scan_state

    if _scan_state["running"]:
        return {"status": "running", "message": "Tarama devam ediyor..."}

    if _scan_state["error"]:
        return {"status": "error", "message": _scan_state["error"]}

    if _scan_state["result"]:
        return {"status": "completed", "result": _scan_state["result"]}

    return {"status": "idle", "message": "Tarama bekleniyor."}


@router.get("/history")
def scan_history(limit: int = 20):
    """Get scan history."""
    return db.get_scan_history(limit)
