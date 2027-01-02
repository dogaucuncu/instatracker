import sys
import logging
import socket
import threading
import time
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

# Add backend dir to path
sys.path.insert(0, str(Path(__file__).parent))

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse

import config
import database as db
from config import FRONTEND_DIR, APP_NAME, APP_VERSION, PORT

from routes.auth import router as auth_router
from routes.tracker import router as scan_router
from routes.dashboard import router as dashboard_router

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

# ── Startup ───────────────────────────────────────────────────────────────────
def _open_when_ready(page: str) -> None:
    """Open the page as soon as the server answers.

    start.bat cannot know when that is: its first run installs Python and the
    packages before anything starts.
    """
    while True:
        try:
            socket.create_connection(("127.0.0.1", urlsplit(page).port or 80), timeout=1).close()
            break
        except OSError:
            time.sleep(0.1)
    webbrowser.open(page)


# FastAPI deprecated @app.on_event("startup") in favour of a lifespan handler.
@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Initializing database...")
    db.init_db()
    logger.info("Database ready.")
    logger.info("%s v%s started!", APP_NAME, APP_VERSION)
    if config.OPEN_PAGE:
        # This runs just before the server starts to listen, so wait elsewhere.
        threading.Thread(target=_open_when_ready, args=(config.OPEN_PAGE,), daemon=True).start()
    yield


# ── App ───────────────────────────────────────────────────────────────────────
# OpenAPI docs disabled — this is a local-only personal tool,
# no need to expose interactive API documentation.
app = FastAPI(
    title=APP_NAME,
    version=APP_VERSION,
    description="Instagram Takipçi Takip Sistemi",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)


@app.exception_handler(RequestValidationError)
async def explain_invalid_input(request: Request, exc: RequestValidationError):
    """Answer with the validators' own sentences (models.py).

    FastAPI's default is a list for programmers, and it puts an English "Value
    error," before each of them.
    """
    reasons = [str(e["ctx"]["error"]) for e in exc.errors() if e["type"] == "value_error"]
    return JSONResponse(status_code=422, content={"detail": " ".join(reasons) or "Geçersiz istek."})


# ── Request origin ────────────────────────────────────────────────────────────
# The only page allowed to drive this API is the one it serves itself.
ALLOWED_HOSTS = ["localhost", "127.0.0.1"]
ALLOWED_ORIGINS = [f"http://{host}:{PORT}" for host in ALLOWED_HOSTS]

# Methods that change something. A browser sends a body-less cross-site POST
# without any CORS preflight (CORS only hides the response, it does not stop
# the request), so without this check any web page could log the account out
# or start a scan just by being open.
_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

# Content Security Policy: everything comes from this server except avatars,
# which Instagram serves from its own (rotating) CDN hosts. The page has no
# inline script or style, so none is allowed: if a render ever let markup
# through, the browser would still refuse to run it.
_CSP = "; ".join([
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self'",
    "img-src 'self' https: data:",
    "font-src 'self'",
    "connect-src 'self'",
    "object-src 'none'",
    "base-uri 'none'",
    "form-action 'self'",
    "frame-ancestors 'none'",
])


@app.middleware("http")
async def reject_cross_site_writes(request: Request, call_next):
    """Refuse state-changing requests sent from another site's page.

    Browsers attach Origin to every cross-origin POST, so a foreign Origin is a
    reliable signal. A request with no Origin at all is not from a web page
    (curl, the CLI) and is let through: it cannot be forged by a site the user
    merely visits.
    """
    if request.method in _UNSAFE_METHODS:
        origin = request.headers.get("origin")
        if origin is not None and origin not in ALLOWED_ORIGINS:
            logger.warning("Rejected %s %s from origin %r", request.method, request.url.path, origin)
            return JSONResponse(status_code=403, content={"detail": "Bu istek başka bir siteden geldi; reddedildi."})
    return await call_next(request)


# ── Security Headers Middleware ───────────────────────────────────────────────
@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    # Prevent the browser from MIME-sniffing
    response.headers["X-Content-Type-Options"] = "nosniff"
    # Block the page from being loaded in an iframe (clickjacking)
    response.headers["X-Frame-Options"] = "DENY"
    # The legacy XSS auditor this header switched on was removed from browsers
    # and could itself be abused; "0" is the current recommendation. The CSP
    # below is what actually guards against injected script.
    response.headers["X-XSS-Protection"] = "0"
    response.headers["Content-Security-Policy"] = _CSP
    # Only send referrer for same-origin requests
    response.headers["Referrer-Policy"] = "same-origin"
    # Ask before reusing a stored copy. Left to itself, a browser can keep showing
    # the previous version of the page for days after an update.
    response.headers["Cache-Control"] = "no-cache"
    return response

# ── Host and CORS ────────────────────────────────────────────────────────────
# Host check: refuses any Host header but these. Without it a DNS-rebinding
# page (a hostile domain re-pointed at 127.0.0.1) counts as same-origin to the
# browser, and could read the follower lists and post unfollows.
app.add_middleware(TrustedHostMiddleware, allowed_hosts=ALLOWED_HOSTS)

# Restricted to localhost only — this app is never meant to be
# accessed from a remote origin.
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)

# ── Routes ────────────────────────────────────────────────────────────────────
app.include_router(auth_router)
app.include_router(scan_router)
app.include_router(dashboard_router)

# ── Static files (frontend) ───────────────────────────────────────────────────
if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")

    @app.get("/")
    def serve_frontend():
        return FileResponse(str(FRONTEND_DIR / "index.html"))

    @app.get("/{path:path}")
    def serve_spa(path: str):
        """Serve frontend SPA for all non-API routes.

        Security: resolve the requested path and verify it stays inside
        FRONTEND_DIR to prevent path-traversal attacks (e.g. /../../../etc/passwd).
        """
        try:
            # Resolve to an absolute path and confirm it is inside the frontend
            # directory. is_relative_to() compares whole path components, where
            # a string prefix test would also accept a sibling directory whose
            # name merely starts with the same characters ("frontend-backup").
            root = FRONTEND_DIR.resolve()
            requested = (root / path).resolve()
            if not requested.is_relative_to(root):
                # Path traversal attempt — say nothing about what is there.
                return JSONResponse(status_code=404, content={"detail": "Not found"})
        except Exception:
            return JSONResponse(status_code=404, content={"detail": "Not found"})

        if requested.exists() and requested.is_file():
            return FileResponse(str(requested))
        return FileResponse(str(FRONTEND_DIR / "index.html"))
