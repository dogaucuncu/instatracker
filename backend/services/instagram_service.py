import re
import sys
import time
import random
import logging
import threading
from contextlib import contextmanager, suppress
from functools import wraps
from typing import Optional
from pathlib import Path

from instagrapi.exceptions import (
    AccountSuspended,
    ClientConnectionError,
    ClientIncompleteReadError,
    ClientNeedsUpgradeError,
    ClientRequestTimeout,
    SentryBlock,
    LoginRequired,
    ChallengeError,
    ChallengeRequired,
    TwoFactorRequired,
    UserNotFound,
    ClientError,
    ClientLoginRequired,
    ClientThrottledError,
    FeedbackRequired,
    PleaseWaitFewMinutes,
    PrivateError,
    RateLimitError,
)
from requests import RequestException

import config
import database as db
from services.ig_client import HardenedClient
from config import (
    SESSION_FILE,
    MIN_DELAY,
    MAX_DELAY,
    SCAN_MIN_DELAY,
    SCAN_MAX_DELAY,
    SCAN_PAUSE_EVERY_PAGES,
    SCAN_PAUSE_MIN_DELAY,
    SCAN_PAUSE_MAX_DELAY,
    FRIENDSHIP_PAGE_SIZE,
    MAX_FRIENDSHIP_PAGES,
    LOGIN_MIN_DELAY,
    LOGIN_MAX_DELAY,
    IG_DEVICE,
    IG_LOCALE,
    IG_COUNTRY,
    IG_COUNTRY_CODE,
    IG_TIMEZONE_OFFSET,
)

logger = logging.getLogger(__name__)

# Instagram telling this account to slow down.
THROTTLE_ERRORS = (
    PleaseWaitFewMinutes,
    ClientThrottledError,
    RateLimitError,
    FeedbackRequired,
    SentryBlock,
)

# Instagram telling us to stop, or that the session is no longer valid. Never
# swallow these: continuing past one is how a soft throttle becomes a multi-day
# restriction.
FATAL_SCAN_ERRORS = (*THROTTLE_ERRORS, ChallengeRequired, AccountSuspended, LoginRequired)


class InstagramError(RuntimeError):
    """Instagram did not do it, for a reason the user can act on: str() says which."""


def describe(error: Exception) -> Optional[str]:
    """What an error means for the user; None if it is not one of the usual ones."""
    text = str(error).lower()
    if isinstance(error, THROTTLE_ERRORS):
        # Said plainly, instead of letting the user try again at once: that is
        # what turns a short throttle into a multi-day restriction.
        return (
            "Instagram şu an bu hesaptan çok sık işlem yapıldığını düşünüyor ve "
            "istekleri geçici olarak sınırlıyor. Birkaç saat (gerekirse 24 saat) bu "
            "uygulamayla hiçbir işlem yapmadan bekleyin; bu sürede telefondan normal "
            "şekilde Instagram kullanmanız kısıtlamanın daha hızlı kalkmasına yardımcı olur."
        )
    if isinstance(error, LoginRequired):
        return (
            "Instagram oturumu sona erdi; lütfen yeniden giriş yapın. "
            "Kayıtlarınız yerinde duruyor."
        )
    if isinstance(error, (ClientConnectionError, ClientIncompleteReadError, ClientRequestTimeout, RequestException)):
        return (
            "Instagram'a ulaşılamadı. İnternet bağlantınızı kontrol edin; bağlantı "
            "varsa biraz sonra tekrar deneyin."
        )
    # "Expecting value": a web page came back instead of data, as it does when
    # Instagram wants the account checked.
    if isinstance(error, (ChallengeError, AccountSuspended)) or "challenge" in text or "expecting value" in text:
        return (
            "Instagram güvenlik doğrulaması istiyor. Lütfen telefondan Instagram'a "
            "girip 'Bendim' diyerek onaylayın ve tekrar deneyin."
        )
    return None


# Global client instance
_client: Optional[HardenedClient] = None

# One Instagram operation at a time. The client is a single shared object (one
# HTTP session, one navigation chain, one "last response"), and the web routes
# run in parallel threads: an unfollow sent while a scan was paging through the
# follower list put two requests on the wire at once — not something one phone
# does — and the two operations overwrote each other's request pacing.
#
# The thread lock covers this process. The CLI is another process on the same
# account, device and session file, so the lock is also taken on a file in
# data/, which the operating system releases even if the holder is killed.
_operation_lock = threading.Lock()


class Busy(Exception):
    """Another Instagram operation (usually a scan) is in progress."""


def _lock_file_path() -> Path:
    return config.DATA_DIR / "instagram.lock"


def _try_lock_file(handle) -> bool:
    """Take the OS lock on handle without waiting; False if another process has it."""
    try:
        if sys.platform == "win32":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock_file(handle) -> None:
    if sys.platform == "win32":
        import msvcrt
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def busy_message(what: str) -> str:
    return (
        f"Şu an başka bir Instagram işlemi (büyük ihtimalle tarama; web arayüzünde "
        f"ya da CLI'de) sürüyor; {what} için o bitince tekrar deneyin."
    )


@contextmanager
def exclusive(what: str):
    """Hold the Instagram client for one operation, or raise Busy at once.

    Never waits: a scan takes minutes, and a request that queued behind it
    would surprise the user long after they gave up on it.
    """
    if not _operation_lock.acquire(blocking=False):
        raise Busy(busy_message(what))
    handle = None
    try:
        handle = open(_lock_file_path(), "a+")
        if not _try_lock_file(handle):
            raise Busy(busy_message(what))
        try:
            yield
        finally:
            _unlock_file(handle)
    finally:
        if handle is not None:
            handle.close()
        _operation_lock.release()


def busy() -> bool:
    """True while an Instagram operation holds the client, here or in another process."""
    try:
        with exclusive("kontrol"):
            return False
    except Busy:
        return True
# Store pending 2FA state
_pending_2fa: dict = {}
# Store pending challenge (device approval) state
_pending_challenge: dict = {}


import json

# device codenames known to be instagrapi's flagged default fingerprint
_LEGACY_DEFAULT_DEVICES = {None, "", "devitron"}

# The parts of session.json that identify the phone rather than the login.
# They outlive a sign-out: the next password login must come from the same,
# already-known device, or Instagram sees a brand-new phone and challenges it.
# "mid" belongs here too: it is Instagram's machine id for this install, so
# dropping it would make the phone look new no matter how stable the rest of
# the fingerprint is.
_DEVICE_KEYS = frozenset({
    "uuids", "device_settings", "country", "country_code",
    "locale", "timezone_offset", "user_agent", "mid",
    "ig_www_claim",
})


def _apply_ig_profile(cl: HardenedClient) -> None:
    """Apply the stable Turkish-region Android fingerprint to a fresh client.

    Order matters: locale must be set before the user agent is (re)generated,
    otherwise the UA is stamped with instagrapi's default en_US locale.
    """
    cl.set_locale(IG_LOCALE)
    cl.set_country(IG_COUNTRY)
    cl.set_country_code(IG_COUNTRY_CODE)
    cl.set_timezone_offset(IG_TIMEZONE_OFFSET)
    cl.set_device(IG_DEVICE)
    cl.set_user_agent()  # regenerate UA from IG_DEVICE + tr_TR locale


# The three fields that identify one Instagram build. They are persisted inside
# data/session.json, so bumping IG_DEVICE in config.py alone changes nothing for
# an install that already has a session file: the old values would be loaded back
# and Instagram would keep answering "update required".
_APP_KEYS = ("app_version", "version_code", "bloks_versioning_id")


def _sync_app_version(cl: HardenedClient) -> bool:
    """Move a loaded device profile onto the app build configured in IG_DEVICE.

    Only the app build changes. The uuids / device_id / phone_id / mid that make
    this "the same phone" are left alone. Returns True when anything changed.
    """
    device = dict(cl.device_settings or {})
    wanted = {k: IG_DEVICE[k] for k in _APP_KEYS if IG_DEVICE.get(k)}
    if all(device.get(k) == v for k, v in wanted.items()):
        return False
    device.update(wanted)
    cl.device_settings = device
    cl.bloks_versioning_id = device.get("bloks_versioning_id")
    cl.settings["device_settings"] = device
    cl.set_user_agent()  # rebuilds the UA from device_settings + locale
    logger.info("Updated persisted device profile to Instagram %s", device.get("app_version"))
    return True


# Instagram answers HTTP 400 with error_type "needs_upgrade" and a
# plain-language Turkish message when it refuses the login request itself. The
# wording talks about updating Instagram, which reads as if the user's phone
# were out of date — it never is. Matching the reply lets the UI say what
# actually has to change.
_VERSION_REJECTED_HINTS = (
    "güncel değil",
    "yeni sürüme",
    "update the app",
    "update your app",
    "not up to date",
    "out of date",
)

# Two different things produce this reply, and from the outside they look the
# same, so the message has to name both:
#
#  * Wrong username or password. instagrapi logs in through Instagram's Bloks
#    CAA flow; when those credentials are refused it retries the old
#    accounts/login/ endpoint, which Instagram has retired and answers with
#    needs_upgrade — so a simple typo surfaces as a version complaint.
#  * instagrapi really is too old. The app build it claims to be
#    (config.py IG_DEVICE, read from the library itself) comes from the
#    installed version, and Instagram stops accepting old builds.
VERSION_REJECTED_MESSAGE = (
    "Instagram giriş isteğini reddetti. Mesajı uygulama sürümünden şikâyet "
    "ediyor ama telefonundaki Instagram'la ilgisi yok. İki olasılık var: "
    "(1) kullanıcı adı veya şifre hatalı — önce bunu kontrol et; "
    "(2) instagrapi sürümü eskidi, bu durumda "
    "backend/requirements.txt içindeki instagrapi sürümünü PyPI'daki en "
    "yenisine yükseltip start.bat ile yeniden başlat."
)


def _is_version_rejection(message: str, error_type: str = "") -> bool:
    """True when Instagram refused the login request as an outdated client."""
    lowered = (error_type or "").lower()
    # "needs_upgrade" is what Instagram actually sends; "update" covers the
    # older wording.
    if "upgrade" in lowered or "update" in lowered:
        return True
    text = (message or "").lower()
    return any(hint in text for hint in _VERSION_REJECTED_HINTS)


def _write_session_file(settings: dict) -> None:
    """Write session.json for this user's eyes only: it is a login to the account."""
    SESSION_FILE.touch(mode=0o600)
    with suppress(OSError):   # a disk without permissions (exFAT)
        SESSION_FILE.chmod(0o600)   # a file an older version left readable
    SESSION_FILE.write_text(json.dumps(settings, indent=4))


def _new_client() -> HardenedClient:
    """Create a new instagrapi Client with a persistent, realistic device.

    Reusing the same device_id/phone_id/uuid + a real Turkish Android
    fingerprint across sessions makes Instagram treat the client as one
    ordinary, already-known phone instead of a fresh bot on every login.
    """
    # An explicit dict matters: instagrapi's Client(settings={}) default is a
    # mutable class-level default, so without this every client would share
    # (and pollute) the same settings dict.
    cl = HardenedClient(settings={})
    # Interactive auth uses the short delays; scan/per-user functions
    # temporarily switch to their own ranges via _with_delays.
    cl.delay_range = [LOGIN_MIN_DELAY, LOGIN_MAX_DELAY]

    if SESSION_FILE.exists():
        try:
            settings = json.loads(SESSION_FILE.read_text())
            device = settings.get("device_settings") or {}
            is_legacy_default = device.get("device") in _LEGACY_DEFAULT_DEVICES
            # Only load device fingerprint fields, NOT auth/session tokens.
            device_settings = {k: v for k, v in settings.items() if k in _DEVICE_KEYS}
            if device_settings and not is_legacy_default:
                cl.set_settings(device_settings)
                if _sync_app_version(cl):
                    # Write the new build back, keeping every other key in the
                    # file (auth token, cookies) exactly as it was.
                    settings["device_settings"] = cl.device_settings
                    settings["user_agent"] = cl.user_agent
                    _write_session_file(settings)
                logger.info("Loaded persisted device (device_id=%s)", cl.android_device_id)
                return cl
            if is_legacy_default:
                logger.info("Legacy default fingerprint detected — upgrading to Turkish Android profile.")
        except Exception as e:
            logger.warning("Failed to load device settings: %s", e)

    # First run (or legacy upgrade): seed the realistic profile and persist it.
    _apply_ig_profile(cl)
    try:
        _write_session_file(cl.get_settings())
        logger.info("Seeded Turkish Android fingerprint (device_id=%s)", cl.android_device_id)
    except Exception as e:
        logger.warning("Failed to save initial device settings: %s", e)

    return cl


def get_client() -> Optional[HardenedClient]:
    return _client


def _activate(cl: HardenedClient) -> None:
    """Make cl the signed-in client and open that account's own database."""
    global _client
    _client = cl
    if cl.user_id:
        db.use_account(str(cl.user_id))
    else:  # pragma: no cover - instagrapi sets user_id on every successful login
        logger.warning("Signed in without a user id; keeping the unassigned database.")


def is_logged_in() -> bool:
    """Is a login in use? Whether Instagram still accepts it shows when it is asked."""
    return _client is not None


def _saved_client() -> Optional[HardenedClient]:
    """A client carrying the saved login, not yet checked with Instagram.

    None when there is no saved login to use: no file, only a device
    fingerprint, or a session tied to instagrapi's flagged default device.
    """
    if not SESSION_FILE.exists():
        return None
    cl = HardenedClient(settings={})
    cl.delay_range = [LOGIN_MIN_DELAY, LOGIN_MAX_DELAY]
    cl.load_settings(str(SESSION_FILE))
    _sync_app_version(cl)  # a saved session may predate the current build
    if (cl.device_settings or {}).get("device") in _LEGACY_DEFAULT_DEVICES:
        # Old session tied to instagrapi's flagged default device — force a
        # fresh login so it is reseeded on the realistic Turkish fingerprint.
        logger.info("Saved session uses legacy default device; forcing re-login to upgrade fingerprint.")
        return None
    if not cl.user_id:
        # Only a device fingerprint was saved, no auth token yet.
        logger.info("Saved session has no auth token; password login required.")
        return None
    return cl


def load_session(check: bool = True) -> bool:
    """Reuse a saved session WITHOUT re-entering the password.

    Repeated password logins are one of Instagram's strongest bot signals, so
    on startup we load the saved auth token and merely validate it with a single
    lightweight timeline request (exactly what the real app does when opened).
    We never delete the session file here: even when the auth token has expired,
    the persisted device fingerprint must survive so the next password login
    comes from the same, already-known device.

    False means that only a password helps: there is no saved login, or Instagram
    has ended it. If Instagram could not say (no connection, a throttle, a check
    to confirm on the phone), the saved login is in use and InstagramError tells
    what is wrong. check=False uses the saved login without asking.
    """
    try:
        cl = _saved_client()
    except Exception as e:
        logger.warning("Saved session unreadable: %s", e)
        return False
    if cl is None:
        return False
    if not check:
        _activate(cl)
        return True
    # Validate the token without touching username/password. This is a warm
    # start of the app, not a cold one — the feed is the first screen.
    cl.reset_navigation()
    cl.navigate("feed_timeline")
    try:
        cl.get_timeline_feed("warm_start_fetch")
    except LoginRequired:
        logger.info("Saved session expired; password login required (device kept).")
        return False
    except Exception as e:
        logger.warning("Saved session could not be checked: %s", e)
        _activate(cl)
        raise InstagramError(describe(e) or f"Instagram oturumu denetlenemedi: {e}") from e
    _activate(cl)
    logger.info("Session reused for user_id=%s (no re-login).", cl.user_id)
    return True


def use_saved_account() -> bool:
    """Open the database of the account session.json is signed in as, offline.

    For the CLI's read-only commands, which show stored records and need not
    talk to Instagram. True if a signed-in account was found.
    """
    try:
        settings = json.loads(SESSION_FILE.read_text())
        account_pk = (settings.get("authorization_data") or {}).get("ds_user_id")
    except Exception:
        return False
    if not account_pk:
        return False
    db.use_account(str(account_pk))
    return True


def login(username: str, password: str) -> dict:
    """
    Login to Instagram.
    Returns:
        {"status": "ok"} on success
        {"status": "2fa_required"} on code-based 2FA (SMS/TOTP)
        {"status": "challenge_required", "challenge_type": "device"} on device approval
        {"status": "error", "message": ...} on failure
    """
    global _client, _pending_2fa, _pending_challenge
    cl = _new_client()
    logger.info("Login attempt using: %s", cl.user_agent)
    try:
        cl.login(username, password)
        _activate(cl)
        _save_session()
        return {"status": "ok"}
    except TwoFactorRequired as e:
        # Check 2FA method — device approval or code-based?
        two_factor_info = {}
        # instagrapi sets two_factor_info on the exception dynamically (from the
        # response JSON), so it is not a declared attribute of the class.
        if hasattr(e, "two_factor_info"):
            two_factor_info = getattr(e, "two_factor_info") or {}
        elif hasattr(cl, "last_json") and cl.last_json:
            two_factor_info = cl.last_json.get("two_factor_info", {})

        # Only which methods are on: the rest of two_factor_info carries the
        # (partly masked) phone number and one-time identifiers.
        logger.info(
            "TwoFactorRequired for @%s — sms=%s totp=%s whatsapp=%s push=%s", username,
            bool(two_factor_info.get("sms_two_factor_on")),
            bool(two_factor_info.get("totp_two_factor_on")),
            bool(two_factor_info.get("whatsapp_two_factor_on")),
            bool(two_factor_info.get("pending_trusted_notification")),
        )

        # Check if any code-based method is available
        has_sms   = bool(two_factor_info.get("sms_two_factor_on"))
        has_totp  = bool(two_factor_info.get("totp_two_factor_on"))
        has_wp    = bool(two_factor_info.get("whatsapp_two_factor_on"))
        has_code  = has_sms or has_totp or has_wp

        _pending_2fa = {
            "client": cl,
            "username": username,
            "password": password,
            "two_factor_info": two_factor_info,
            "has_code": has_code,
        }
        # Also store in pending_challenge so retry_challenge works too
        _pending_challenge = {
            "client": cl,
            "username": username,
            "password": password,
        }

        if has_code:
            # Trigger SMS if available, so user gets the code automatically
            if has_sms:
                try:
                    identifier = two_factor_info.get("two_factor_identifier")
                    if identifier:
                        cl.private_request("accounts/send_two_factor_login_sms/", {
                            "two_factor_identifier": identifier,
                            "username": username,
                            "device_id": cl.android_device_id,
                            "_csrftoken": cl.token,
                        })
                        logger.info("SMS automatically triggered for @%s", username)
                except Exception as ex:
                    logger.warning("Failed to auto-trigger SMS: %s", ex)
                    
            return {
                "status": "2fa_required",
                "has_sms": has_sms,
                "has_totp": has_totp,
            }
        else:
            # No code method — likely device push approval only
            return {
                "status": "challenge_required",
                "challenge_type": "device",
                "message": "Instagram başka bir cihazdan onay istiyor. Telefonunuzdaki Instagram bildirimini onaylayın, ardından 'Devam Et' butonuna basın.",
            }

    except ChallengeRequired as e:
        _pending_challenge = {
            "client": cl,
            "username": username,
            "password": password,
        }
        logger.info("ChallengeRequired for @%s", username)
        return {
            "status": "challenge_required",
            "challenge_type": "device",
            "message": "Instagram başka bir cihazdan onay istiyor. Telefonunuzdaki Instagram bildirimini onaylayın, ardından 'Devam Et' butonuna basın.",
        }
    except ClientNeedsUpgradeError as e:
        # instagrapi 3.x raises this for error_type=needs_upgrade; no need to
        # dig through last_json to recognise it.
        logger.error("Instagram refused the login request as outdated: %s", e)
        return {"status": "error", "message": f"{VERSION_REJECTED_MESSAGE} Instagram'ın cevabı: {e}"}
    except Exception as e:
        logger.error("Login error: %s", e)
        # What Instagram actually answered (message / error_type). Contains no
        # credentials, and tells apart "app version rejected" from other causes.
        last = getattr(cl, "last_json", None)
        error_type = ""
        if isinstance(last, dict) and last:
            keep = ("message", "error_type", "error_title", "error_body", "status")
            status_code = getattr(getattr(cl, "last_response", None), "status_code", None)
            logger.error(
                "Instagram answered HTTP %s: %s",
                status_code,
                {k: last.get(k) for k in keep if k in last},
            )
            error_type = str(last.get("error_type") or "")
        if _is_version_rejection(str(e), error_type):
            return {"status": "error", "message": f"{VERSION_REJECTED_MESSAGE} Instagram'ın cevabı: {e}"}
        return {"status": "error", "message": describe(e) or str(e)}


def verify_2fa(code: str) -> dict:
    """Complete code-based 2FA verification (SMS/TOTP code)."""
    global _client, _pending_2fa, _pending_challenge
    if not _pending_2fa:
        return {"status": "error", "message": "Bekleyen 2FA işlemi yok."}
    cl = _pending_2fa["client"]
    username = _pending_2fa["username"]
    try:
        two_factor_info = _pending_2fa.get("two_factor_info", {})
        identifier = two_factor_info.get("two_factor_identifier")
        
        # If user has TOTP, method is 3. If SMS, method is 1.
        method = "3" if two_factor_info.get("totp_two_factor_on") else "1"
        
        import uuid
        data = {
            "verification_code": code.strip(),
            "phone_id": cl.phone_id,
            "_csrftoken": cl.token,
            "two_factor_identifier": identifier,
            "username": username,
            "trust_this_device": "1",
            "guid": cl.uuid,
            "device_id": cl.android_device_id,
            "waterfall_id": str(uuid.uuid4()),
            "verification_method": method,
        }
        
        cl.private_request("accounts/two_factor_login/", data, login=True)
        auth_header = cl.last_response.headers.get("ig-set-authorization")
        if auth_header:
            cl.authorization_data = cl.parse_authorization(auth_header)
        
        cl.last_login = time.time()
        
        # Save session BEFORE login_flow — the auth token is already valid
        _activate(cl)
        _pending_2fa = {}
        _pending_challenge = {}
        _save_session()
        logger.info("2FA login successful for @%s", username)
        
        # login_flow() is optional housekeeping (fetches feed, syncs features).
        # On new devices Instagram often triggers a Checkpoint here, which
        # causes JSONDecodeError. The session is already valid, so we can
        # safely ignore that error.
        try:
            cl.login_flow()
        except Exception as flow_err:
            logger.warning("login_flow() failed (session is still valid): %s", flow_err)
        
        return {"status": "ok"}
    except Exception as e:
        # Status and Instagram's own error fields only: the full body of a
        # login response can carry session data.
        last = getattr(cl, "last_json", None)
        keep = ("message", "error_type", "status")
        logger.error(
            "2FA code error for @%s: %s | HTTP %s %s", username, e,
            getattr(getattr(cl, "last_response", None), "status_code", None),
            {k: last.get(k) for k in keep if k in last} if isinstance(last, dict) else {},
        )
        return {
            "status": "error",
            "message": describe(e) or "Doğrulama kodu hatalı veya süresi dolmuş. Lütfen tekrar deneyin.",
        }


def retry_challenge() -> dict:
    """
    Retry login after user has approved the device challenge/notification.
    Works for BOTH ChallengeRequired AND TwoFactorRequired with device approval.
    """
    global _client, _pending_challenge, _pending_2fa

    if _pending_2fa and _pending_2fa.get("two_factor_info", {}).get("pending_trusted_notification"):
        # This was a 2FA push notification approval
        cl = _pending_2fa["client"]
        username = _pending_2fa["username"]
        info = _pending_2fa["two_factor_info"]
        
        logger.info("Checking trusted notification status for @%s", username)
        try:
            # Poll the trusted notification status
            nonce = info.get("trusted_notification_polling_nonce")
            identifier = info.get("two_factor_identifier")
            
            if nonce and identifier:
                data = {
                    "two_factor_identifier": identifier,
                    "username": username,
                    "device_id": cl.android_device_id,
                    "trusted_notification_polling_nonces": f'["{nonce}"]',
                }
                res = cl.private_request("two_factor/check_trusted_notification_status/", data)
                logger.info("check_trusted_notification_status: review_status=%s", res.get("review_status"))
                
                if res.get("review_status") == 1:
                    logger.info("Trusted notification approved — finalizing session.")
                    
                    auth_header = cl.last_response.headers.get("ig-set-authorization")
                    # Never log the header itself, not even a prefix of it.
                    logger.info("Auth header after approval: %s", "present" if auth_header else "absent")
                    
                    if auth_header:
                        cl.authorization_data = cl.parse_authorization(auth_header)
                    
                    # Check if client already has auth set (instagrapi may have set it)
                    if cl.authorization or auth_header or res.get("logged_in_user"):
                        cl.last_login = time.time()
                        _activate(cl)
                        _pending_2fa = {}
                        _pending_challenge = {}
                        _save_session()
                        logger.info("Session saved directly from push approval.")
                        try:
                            cl.login_flow()
                        except Exception as flow_err:
                            logger.warning("login_flow() after push approval failed (session still valid): %s", flow_err)
                        return {"status": "ok"}
                    
                    # No auth token yet — finalize via two_factor_login with verification_method=4
                    # This is the "device notification approval" method
                    import uuid
                    for attempt_method in ["4", None]:
                        try:
                            login_data = {
                                "phone_id": cl.phone_id,
                                "_csrftoken": cl.token,
                                "two_factor_identifier": identifier,
                                "username": username,
                                "trust_this_device": "1",
                                "guid": cl.uuid,
                                "device_id": cl.android_device_id,
                                "waterfall_id": str(uuid.uuid4()),
                                "trusted_notification_polling_nonces": f'["{nonce}"]',
                            }
                            if attempt_method:
                                login_data["verification_method"] = attempt_method
                                login_data["verification_code"] = ""
                            
                            logger.info("Trying two_factor_login with method=%s", attempt_method)
                            cl.private_request("accounts/two_factor_login/", login_data, login=True)
                            auth_header = cl.last_response.headers.get("ig-set-authorization")
                            if auth_header:
                                cl.authorization_data = cl.parse_authorization(auth_header)
                            cl.last_login = time.time()
                            _activate(cl)
                            _pending_2fa = {}
                            _pending_challenge = {}
                            _save_session()
                            logger.info("two_factor_login (method=%s) succeeded!", attempt_method)
                            try:
                                cl.login_flow()
                            except Exception as flow_err:
                                logger.warning("login_flow() failed (session valid): %s", flow_err)
                            return {"status": "ok"}
                        except Exception as e:
                            logger.warning("two_factor_login method=%s failed: %s", attempt_method, e)
                    
                    # Both attempts failed — fall back to SMS
                    logger.info("Push login failed, falling back to SMS.")
                    try:
                        cl.private_request("accounts/send_two_factor_login_sms/", {
                            "two_factor_identifier": identifier,
                            "username": username,
                            "device_id": cl.android_device_id,
                            "_csrftoken": cl.token,
                        })
                        logger.info("SMS triggered as fallback for @%s", username)
                    except Exception as sms_err:
                        logger.warning("Could not trigger SMS: %s", sms_err)
                    return {
                        "status": "2fa_required",
                        "has_sms": bool(info.get("sms_two_factor_on")),
                        "has_totp": bool(info.get("totp_two_factor_on")),
                        "message": "Bildirim onaylandı ama son adım için SMS koduna ihtiyaç var. Lütfen telefonunuza gelen SMS kodunu girin.",
                    }
                else:
                    return {
                        "status": "challenge_still_pending",
                        "message": "Instagram henüz onaylamadı. Lütfen Instagram uygulamanızdan bildirimi onaylayıp tekrar deneyin.",
                    }
        except Exception as e:
            logger.error("Error checking trusted notification: %s", e)
            return {
                "status": "error",
                "message": "Bağlantı hatası veya oturum zaman aşımına uğradı. Lütfen SMS kodu girerek veya baştan deneyin."
            }

    # If it's a simple ChallengeRequired without 2FA info, we can retry the login
    if not _pending_challenge:
        return {"status": "error", "message": "Bekleyen onay işlemi yok. Lütfen tekrar giriş yapmayı deneyin."}

    cl       = _pending_challenge["client"]
    username = _pending_challenge["username"]
    password = _pending_challenge["password"]

    logger.info("Retrying login after device approval for @%s", username)

    try:
        cl.login(username, password)
        _activate(cl)
        _pending_challenge = {}
        _pending_2fa = {}
        _save_session()
        logger.info("Device approval login successful for @%s", username)
        return {"status": "ok"}
    except TwoFactorRequired as e:
        _pending_2fa = {
            "client": cl,
            "username": username,
            "password": password,
            "two_factor_info": getattr(e, "two_factor_info", None) or {},
        }
        _pending_challenge = {}
        return {"status": "2fa_required"}
    except ChallengeRequired:
        # Do NOT create a new client or retry login — that sends duplicate notifications
        return {
            "status": "challenge_still_pending",
            "message": "Instagram henüz onaylamadı. Telefonunuzdan bildirimi onayladıktan sonra birkaç saniye bekleyip tekrar deneyin.",
        }
    except Exception as e:
        logger.error("Challenge retry error: %s", e)
        return {"status": "error", "message": describe(e) or str(e)}


def logout():
    """Sign out: end the session at Instagram and forget it here.

    The device fingerprint stays in session.json (see _DEVICE_KEYS). Deleting
    the whole file, as this used to, made the next login come from a phone
    Instagram had never seen.
    """
    cl = _client
    if cl is None:
        # A process that never used the session (the CLI starts fresh each
        # time) still ends it at Instagram, rather than leaving a valid token
        # behind that this app no longer knows about. One request, no check.
        try:
            cl = _saved_client()
        except Exception as e:
            logger.warning("Saved session unreadable at sign-out: %s", e)
    if cl is not None:
        try:
            cl.logout()
        except Exception as e:
            logger.warning("Instagram logout request failed (signed out locally): %s", e)
    _forget_login()


def invalidate_session() -> None:
    """Instagram says this session is no longer valid (LoginRequired).

    Drop it, keeping the device, so the app stops presenting itself as signed in
    and the next request sends the user back to the sign-in screen, instead of
    every later scan failing on the same dead token.
    """
    logger.warning("Instagram session is no longer valid; signing out locally (device kept).")
    _forget_login()


def _forget_login() -> None:
    """Drop the signed-in client and every login secret, keeping the device."""
    global _client
    _client = None
    db.use_account(None)
    if not SESSION_FILE.exists():
        return
    try:
        settings = json.loads(SESSION_FILE.read_text())
        device = {k: v for k, v in settings.items() if k in _DEVICE_KEYS}
    except Exception as e:
        logger.warning("Session file unreadable (%s); removing it.", e)
        SESSION_FILE.unlink(missing_ok=True)
        return
    if device:
        _write_session_file(device)
    else:
        SESSION_FILE.unlink(missing_ok=True)


def _save_session():
    if _client:
        _write_session_file(_client.get_settings())
        logger.info("Session saved to %s", SESSION_FILE)


def save_signed_in_account() -> dict:
    """Record the signed-in account in its database and return it.

    Asks Instagram for the profile; if that fails (a Checkpoint right after a
    login is common), falls back to what is known without asking.
    """
    try:
        info = get_account_info()
    except Exception as e:
        logger.warning("get_account_info() failed (likely Checkpoint): %s", e)
        info = known_account()
    db.save_account(**info)
    return info


def known_account() -> dict:
    """The signed-in account as recorded earlier, without asking Instagram."""
    if not (_client and _client.user_id):
        raise RuntimeError("Not logged in")
    recorded = db.get_account() or {}
    return {
        "pk": str(_client.user_id),
        "username": recorded.get("username") or _client.username or "unknown",
        "full_name": recorded.get("full_name") or "",
        "profile_pic_url": recorded.get("profile_pic_url"),
    }


def get_account_info() -> dict:
    if not _client:
        raise RuntimeError("Not logged in")
    info = _client.account_info()
    return {
        "pk": str(info.pk),
        "username": info.username,
        "full_name": info.full_name,
        "profile_pic_url": str(info.profile_pic_url) if info.profile_pic_url else None,
    }


def _with_delays(min_delay: float, max_delay: float):
    """Run an Instagram operation with the given anti-bot delay_range.

    The client's default delay_range is the short login one (interactive auth
    must feel responsive). List pagination uses the moderate scan pacing, and
    the sensitive per-user requests (status checks, unfollows) use the long
    one. instagrapi sleeps this range before EVERY request, so no extra
    explicit sleeps are needed on top.
    """
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            cl = _client  # kept: func may sign out
            if cl is None:
                return func(*args, **kwargs)  # let the function raise "Not logged in"
            previous = cl.delay_range
            cl.delay_range = [min_delay, max_delay]
            try:
                return func(*args, **kwargs)
            finally:
                cl.delay_range = previous
        return wrapper
    return decorator


def open_app() -> None:
    """Load the timeline the way the app does when it is brought to the front.

    A scan that opens with `friendships/<id>/followers/` as its very first
    request looks nothing like a person using Instagram; a real session always
    starts on the feed.

    This doubles as a canary: if Instagram is already throttling or challenging
    the account, it says so here, on one cheap request, and the caller must not
    go on to enumerate the entire follower list. The same goes for having no
    connection (ClientConnectionError).
    """
    if not _client:
        raise RuntimeError("Not logged in")
    _client.reset_navigation()
    _client.navigate("feed_timeline")
    try:
        _client.get_timeline_feed("warm_start_fetch")
    except (*FATAL_SCAN_ERRORS, ClientConnectionError):
        raise
    except Exception as e:
        # Anything else here is cosmetic — a slow or empty feed is no reason to
        # abandon a scan.
        logger.warning("Timeline warm-up failed (continuing): %s", e)


@_with_delays(SCAN_MIN_DELAY, SCAN_MAX_DELAY)
def get_own_counts() -> dict[str, int]:
    """The "followers" and "following" counts on this account's own profile.

    One request, made only when a listing looks short: it is how a scan tells
    "the list came back incomplete" from "these people are really gone". Empty
    when it cannot be read; Instagram telling us to stop is raised.
    """
    if not _client:
        raise RuntimeError("Not logged in")
    _client.navigate("self_profile")
    try:
        info = _client.user_info_v1(str(_client.user_id))
    except FATAL_SCAN_ERRORS:
        raise
    except Exception as e:
        logger.warning("Could not read own profile counts: %s", e)
        return {}
    return {"followers": info.follower_count, "following": info.following_count}


def _page_pause(page_index: int) -> None:
    """Idle the way a person scrolling a long list does."""
    if SCAN_PAUSE_EVERY_PAGES and page_index % SCAN_PAUSE_EVERY_PAGES == 0:
        pause = random.uniform(SCAN_PAUSE_MIN_DELAY, SCAN_PAUSE_MAX_DELAY)
        logger.info("Pausing %.1fs after %d pages", pause, page_index)
        time.sleep(pause)


def _extract_user(raw: dict) -> Optional[dict]:
    """Pull the four fields we store out of a raw v1 user object.

    Read straight from the JSON rather than through instagrapi's pydantic
    models: a single unusual account in the list would otherwise raise a
    validation error and lose the entire page.
    """
    pk = next(
        (raw[key] for key in ("pk", "pk_id", "id") if raw.get(key) is not None),
        None,
    )
    username = raw.get("username")
    if pk is None or pk == "" or not username:
        return None
    return {
        "pk": str(pk),
        "username": username,
        "full_name": raw.get("full_name") or "",
        "profile_pic_url": raw.get("profile_pic_url"),
    }


def _fetch_friendship_list(kind: str) -> list[dict]:
    """Page through followers/following on the private mobile API.

    This deliberately does not use instagrapi's `user_followers_v1` helper and
    has no web-API fallback. The helper returns a *list*, but the old code here
    treated it as a dict of pk -> user; the resulting AttributeError was
    swallowed by a broad `except`, so every scan silently paginated the whole
    list twice — once over the mobile API, then again over the logged-out web
    GraphQL endpoint with the mobile session cookie injected into a 2018
    desktop-Safari user agent, retrying each dead query hash up to nine times.
    That mismatched double enumeration is what earned the account its
    "Daha Sonra Tekrar Dene" restrictions.
    """
    if not _client:
        raise RuntimeError("Not logged in")

    _client.navigate(f"self_{kind}")

    users: list[dict] = []
    seen: set[str] = set()
    seen_cursors: set[str] = set()
    max_id = ""
    page = 0

    while page < MAX_FRIENDSHIP_PAGES:
        result = _client.private_request(
            f"friendships/{_client.user_id}/{kind}/",
            params={
                "max_id": max_id,
                "count": FRIENDSHIP_PAGE_SIZE,
                "rank_token": _client.rank_token,
                "search_surface": "follow_list_page",
                "query": "",
                "enable_groups": "true",
            },
        )
        page += 1
        # private_request returns the raw Response only when asked to with
        # return_response=True, which this call does not do; anything other
        # than the decoded JSON object means the page cannot be read.
        if not isinstance(result, dict):
            raise ClientError(f"Unreadable {kind} page from Instagram")

        for raw in result.get("users") or []:
            user = _extract_user(raw)
            if user and user["pk"] not in seen:
                seen.add(user["pk"])
                users.append(user)

        max_id = result.get("next_max_id")
        if not max_id:
            break
        # A cursor we have already followed means the server is looping us.
        # Without this the dedup above hides it: `users` stops growing while we
        # keep re-requesting the same page forever.
        max_id = str(max_id)
        if max_id in seen_cursors:
            logger.warning(
                "Repeated %s cursor after %d page(s) — stopping pagination.", kind, page
            )
            break
        seen_cursors.add(max_id)
        _page_pause(page)
    else:
        logger.warning(
            "Hit the %d-page cap while fetching %s; list may be incomplete.",
            MAX_FRIENDSHIP_PAGES, kind,
        )

    logger.info("Fetched %d %s across %d page(s)", len(users), kind, page)
    return users


@_with_delays(SCAN_MIN_DELAY, SCAN_MAX_DELAY)
def get_followers() -> list[dict]:
    """Fetch the full follower list from the private mobile API."""
    return _fetch_friendship_list("followers")


@_with_delays(SCAN_MIN_DELAY, SCAN_MAX_DELAY)
def get_following() -> list[dict]:
    """Fetch the full following list from the private mobile API."""
    return _fetch_friendship_list("following")


@_with_delays(MIN_DELAY, MAX_DELAY)
def check_user_status(user_pk: str, username: str) -> str:
    """
    Check whether a user exists and is accessible.
    Returns: 'active' | 'blocked' | 'deactivated'

    Uses `user_info_v1` rather than `user_info`, because the latter tries the
    logged-out web GraphQL API first and, when that fails, injects the mobile
    session id into the web session to retry — two extra requests per checked
    user, on a surface this account has no business touching.

    Known limitation: over the mobile API alone, a user who blocked us and a
    user whose account no longer exists are indistinguishable — both answer 404
    on `users/<pk>/info/`. Telling them apart needs a logged-out profile fetch,
    which is exactly the web-API mixing that gets this account restricted, so
    both are reported as 'deactivated'. 'blocked' is still reached for accounts
    that went private on us, which the API does report distinctly.
    """
    if not _client:
        raise RuntimeError("Not logged in")
    _client.navigate("profile")
    try:
        # int() rejects anything that is not a numeric pk before it reaches
        # the URL; instagrapi takes the id as a string.
        info = _client.user_info_v1(str(int(user_pk)))
        if info:
            return "active"
        return "active"
    except FATAL_SCAN_ERRORS:
        # These say nothing about this person; they say Instagram wants the
        # whole session to stop. Every one of them is a PrivateError subclass,
        # so without this clause the branch below caught them and reported
        # "blocked": a throttle or an expired session mid-scan turned everyone
        # still to be checked into a false "Engelleyen" record, and the scan
        # carried on sending requests to an account that had just been told
        # to slow down.
        raise
    except UserNotFound:
        return "deactivated"
    except PrivateError:
        # Private account that blocked us or we can't see
        return "blocked"
    except ClientLoginRequired:
        return "blocked"
    except ClientError as e:
        msg = str(e).lower()
        if "not found" in msg or "doesn't exist" in msg:
            return "deactivated"
        if "private" in msg or "forbidden" in msg or "login" in msg:
            return "blocked"
        logger.warning("Unknown status for %s (%s): %s", username, user_pk, e)
        return "active"
    except Exception as e:
        logger.warning("Error checking user %s: %s", username, e)
        return "active"


@_with_delays(MIN_DELAY, MAX_DELAY)
def confirms_unfollow(user_pk: str, username: str) -> Optional[bool]:
    """Ask Instagram directly whether this person still follows us.

    Absence from one follower enumeration is not proof that someone left: the
    paged listing occasionally omits an account that is still there, and that
    single miss used to become a permanent "unfollowed" record. friendships/show
    answers the question outright instead of inferring it from a list.

    Returns True when Instagram says they no longer follow us, False when they
    still do, and None when the question could not be answered — the caller
    must treat None as "do not record anything", because a failed check is not
    evidence of a departure.
    """
    if not _client:
        raise RuntimeError("Not logged in")
    _client.navigate("profile")
    # The endpoint is called directly rather than through instagrapi's
    # user_friendship_v1(), which catches every ClientError and returns None.
    # Throttles, challenges and expired sessions are all ClientError
    # subclasses, so through that wrapper "Instagram told us to stop" became
    # "could not verify" — and the scan carried on firing requests at an
    # account that had just been told to slow down.
    try:
        result = _client.private_request(
            f"friendships/show/{int(user_pk)}/",
            params={"is_external_deeplink_profile_view": "false"},
        )
    except FATAL_SCAN_ERRORS:
        raise
    except Exception as e:
        logger.warning("Friendship check failed for @%s: %s", username, e)
        return None

    followed_by = result.get("followed_by") if isinstance(result, dict) else None
    if not isinstance(followed_by, bool):
        logger.warning("Friendship check for @%s carried no usable followed_by", username)
        return None
    return not followed_by


# Instagram usernames: letters, digits, "." and "_", at most 30 characters.
# Checked before a name goes into a request path.
_USERNAME = re.compile(r"[A-Za-z0-9._]{1,30}")


def is_valid_username(username: str) -> bool:
    return bool(_USERNAME.fullmatch(username))


@_with_delays(MIN_DELAY, MAX_DELAY)
def find_user_by_username(username: str) -> Optional[dict]:
    """Who holds this username on Instagram right now, or None if nobody.

    One profile lookup, the same kind of request as opening a profile from
    search in the app, so it takes the long per-person pacing. For a name the
    local records do not know (the person renamed since the last scan) or know
    more than once (a name can pass from one account to another): the pk it
    returns is the identity that never changes.
    """
    if not _client:
        raise RuntimeError("Not logged in")
    if not is_valid_username(username):
        raise ValueError(f"Geçersiz kullanıcı adı: {username!r}")
    _client.navigate("profile")
    try:
        user = _client.user_info_by_username_v1(username)
    except UserNotFound:
        return None
    return {"pk": str(user.pk), "username": user.username, "full_name": user.full_name or ""}


@_with_delays(MIN_DELAY, MAX_DELAY)
def unfollow_user(user_pk: str) -> bool:
    """Unfollow a user by pk. Returns True on success.

    Raises InstagramError when trying again at once is no use or makes things
    worse: a throttle, a security check, an ended session (which is signed out
    here), no connection.
    """
    if not _client:
        raise RuntimeError("Not logged in")
    try:
        return _client.user_unfollow(str(int(user_pk)))
    except Exception as e:
        logger.error("Error unfollowing %s: %s", user_pk, e)
        if isinstance(e, LoginRequired):
            invalidate_session()
        reason = describe(e)
        if reason:
            raise InstagramError(reason) from e
        return False
