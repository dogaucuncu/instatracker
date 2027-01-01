import logging
from contextlib import contextmanager
from fastapi import APIRouter, HTTPException
from models import LoginRequest, TwoFARequest
from services import instagram_service as ig
import database as db

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/auth", tags=["auth"])


@contextmanager
def _holding(what: str):
    """Hold the Instagram client (ig.exclusive), answering 409 while a scan has it.

    A login replaces the shared client and switches the database, and a logout
    drops both: neither may happen under a running scan.
    """
    try:
        with ig.exclusive(what):
            yield
    except ig.Busy as e:
        raise HTTPException(409, str(e))


@router.get("/status")
def auth_status():
    """Is an account signed in? After a restart, its saved login is taken up again."""
    account = db.get_account()
    if account and ig.is_logged_in():
        return {
            "logged_in": True,
            "account": account,
        }
    try:
        with ig.exclusive("oturum denetimi"):
            if ig.load_session():
                return {"logged_in": True, "account": ig.save_signed_in_account()}
    except ig.Busy:
        # A scan in the CLI is using this login: no request of ours in between.
        if ig.load_session(check=False):
            return {"logged_in": True, "account": ig.known_account()}
    except ig.InstagramError as e:
        # That says nothing about the login, and the records are on this computer.
        return {"logged_in": True, "account": ig.known_account(), "notice": str(e)}
    return {"logged_in": False, "account": None}


@router.post("/login")
def login(req: LoginRequest):
    """Login with username and password."""
    if not req.username or not req.password:
        raise HTTPException(400, "Kullanıcı adı ve şifre gerekli.")

    with _holding("giriş"):
        result = ig.login(req.username.strip(), req.password)
        if result["status"] == "ok":
            try:
                info = ig.save_signed_in_account()
                return {"status": "ok", "account": info}
            except Exception as e:
                raise HTTPException(500, f"Hesap bilgileri alınamadı: {e}")

    if result["status"] == "2fa_required":
        return {"status": "2fa_required", "message": "2FA kodu gerekli. Lütfen doğrulama kodunuzu girin."}

    elif result["status"] == "challenge_required":
        # Return 200 so the frontend can show the device-approval UI
        return {
            "status": "challenge_required",
            "challenge_type": result.get("challenge_type", "device"),
            "message": result.get("message", "Instagram güvenlik doğrulaması gerekiyor."),
        }

    else:
        raise HTTPException(401, result.get("message", "Giriş başarısız. Kullanıcı adı veya şifre hatalı."))



@router.post("/challenge-retry")
def challenge_retry():
    """
    Called after user approves the device notification on their phone.
    Retries the login to check if challenge was resolved.
    """
    with _holding("giriş"):
        result = ig.retry_challenge()
        if result["status"] == "ok":
            try:
                info = ig.save_signed_in_account()
                return {"status": "ok", "account": info}
            except Exception as e:
                raise HTTPException(500, f"Hesap bilgileri alınamadı: {e}")

    if result["status"] == "challenge_still_pending":
        return {"status": "challenge_still_pending", "message": result.get("message")}

    elif result["status"] == "2fa_required":
        return {"status": "2fa_required", "message": "Şimdi 2FA kodu gerekiyor."}

    else:
        raise HTTPException(400, result.get("message", "Challenge doğrulaması başarısız."))


@router.post("/2fa")
def verify_2fa(req: TwoFARequest):
    """Complete 2FA verification."""
    if not req.code:
        raise HTTPException(400, "Doğrulama kodu gerekli.")

    with _holding("giriş"):
        result = ig.verify_2fa(req.code.strip())
        if result["status"] == "ok":
            try:
                info = ig.save_signed_in_account()
                return {"status": "ok", "account": info}
            except Exception as e:
                raise HTTPException(500, f"Hesap bilgileri alınamadı: {e}")
    raise HTTPException(401, result.get("message", "2FA doğrulama başarısız."))


@router.post("/logout")
def logout():
    """Sign out. The account's own database, owner row included, stays as it is."""
    with _holding("çıkış"):
        ig.logout()
    return {"status": "ok", "message": "Çıkış yapıldı."}
