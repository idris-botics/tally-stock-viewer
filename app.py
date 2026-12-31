'''idris' special project'''
# Machine-role guard: a feeder-only machine (MACHINE_ROLE=feeder) must never
# import the web app. feeder.py is the one legitimate importer -- it sets
# FEEDER_MODE=1 first (no database, nothing served). Runs before anything
# below can create folders, open mappings.db or bind a port.
import os as _os
import machine_role as _machine_role
if _os.environ.get("FEEDER_MODE") != "1":
    _machine_role.refuse_if_not_full("app.py")

from flask import Flask, jsonify, request, render_template, send_file, Response, session, redirect, url_for, g
import hashlib
import hmac
import math
import sqlite3
import json
import os
import requests
import sys
import xml.etree.ElementTree as ET
import re
import shutil
import subprocess
import threading
import time
import glob
import logging
import psutil
from collections import defaultdict
from io import BytesIO
from datetime import datetime, timedelta, timezone
from functools import wraps
from logging.handlers import RotatingFileHandler
import zipfile
from urllib.parse import quote
from contextlib import contextmanager

from flask.sessions import SecureCookieSessionInterface
from itsdangerous import TimestampSigner, BadSignature, SignatureExpired
from PIL import Image, ImageOps

import activity_insights
import activity_tiers
import cloud_backup
import database as db
import image_scanner
import shop_status
import stock_learning
import stock_policy
import feeder_schedule
from api.search import search_bp, set_search_dependencies
from config import Config
from tally.sync import fetch_from_tally_with_retry
# load_excel_column/load_excel_rows (utils/excel_helpers.py) are imported
# lazily at each call site instead -- see the memory-diet investigation
# this was added for. That module's own top-level `import pandas as pd` /
# `import openpyxl` pull in real memory at process start (pandas
# especially); cloud mode never actually needs either function (every
# reader tries the JSON cache -- kept up to date by the feeder push --
# first, and only falls back to reading the local .xls/.xlsx Tally export
# if that's missing/empty, which it never is in cloud mode), so importing
# them eagerly here meant cloud mode paid that cost on every single
# startup for functionality it structurally never uses.
from utils.normalize import extract_car_base_name, normalize_text, normalize_lookup_key
from utils.product_normalize import extract_type_and_color

app = Flask(__name__)
app.config.from_object(Config)
app.secret_key = app.config["SECRET_KEY"]
app.register_blueprint(search_bp)

CUSTOMER_SESSION_LIFETIME = timedelta(days=90)


class _RoleAwareSessionInterface(SecureCookieSessionInterface):
    """Customer sessions (PWA installs, shared access codes used on a
    personal phone) get a long-lived cookie so logging in isn't a recurring
    chore; admin sessions are untouched -- same PERMANENT_SESSION_LIFETIME
    (SESSION_TIMEOUT_HOURS) as before this existed.

    A per-role app.config["PERMANENT_SESSION_LIFETIME"] mutation was
    considered and rejected: waitress serves requests from a thread pool,
    so temporarily overwriting that shared app-config value for the
    duration of one request would race against any other request being
    handled concurrently on a different thread. Overriding
    get_expiration_time() instead reads the role already present in this
    one session being saved -- no shared mutable state, no race."""

    def get_expiration_time(self, app, session):
        # "remember" is set at login from the Remember-me checkbox. A session
        # without the key (issued before the checkbox existed) keeps the
        # long lifetime it was already given.
        if session.get("role") == "customer" and session.get("remember", True):
            if not session.permanent:
                return None
            return datetime.now(timezone.utc) + CUSTOMER_SESSION_LIFETIME
        return super().get_expiration_time(app, session)


app.session_interface = _RoleAwareSessionInterface()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _configure_logging():
    log_dir = app.config["LOG_DIR"]
    if not os.path.isabs(log_dir):
        log_dir = os.path.join(BASE_DIR, log_dir)
    os.makedirs(log_dir, exist_ok=True)
    formatter = logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")

    root = logging.getLogger()
    root.setLevel(getattr(logging, app.config["LOG_LEVEL"], logging.INFO))
    if not any(isinstance(h, RotatingFileHandler) for h in root.handlers):
        log_file = app.config["LOG_FILE"]
        if not os.path.isabs(log_file):
            log_file = os.path.join(BASE_DIR, log_file)
        file_handler = RotatingFileHandler(log_file, maxBytes=2 * 1024 * 1024, backupCount=5)
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)

    # Also mirror everything to stdout. Previously ALL logging-module output
    # (including waitress's own "Serving on http://..." startup line and any
    # logger.exception() from a background thread) went only to the file --
    # invisible on a host like Render whose deploy log only shows stdout/
    # stderr, which made cloud startup failures undiagnosable from the log
    # viewer alone.
    if not any(isinstance(h, logging.StreamHandler) and not isinstance(h, RotatingFileHandler) for h in root.handlers):
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(formatter)
        root.addHandler(console_handler)


_configure_logging()
logger = logging.getLogger(__name__)

TALLY_HTTP_SESSION = requests.Session()
EXPORT_LOCK = threading.Lock()
FULL_REFRESH_LOCK = threading.Lock()
full_refresh_status = {
    "running": False,
    "stage": None,
    "error": None,
    "timestamp": None,
}
LOGIN_ATTEMPTS = {}
START_TIME = time.time()

PROJECT_ROOT = BASE_DIR
PROJECT_IMAGE_ROOT = os.path.join(BASE_DIR, "data", "S.S IMAGE")
IMAGE_SCAN_ROOT = os.path.abspath(
    os.environ.get("IMAGE_SCAN_ROOT", PROJECT_IMAGE_ROOT)
)

# Share-optimized image variant (see get_share_image()/_build_share_image()
# below) -- only ever used for the bulk "Share Images" flow, never for the
# main design grid, the full-screen modal, or Copy Image (all of which keep
# serving full-resolution originals). 1280px long edge / JPEG quality 80
# roughly matches what WhatsApp itself re-compresses images down to anyway,
# and measured ~64% average size reduction across a real sample of this
# catalog's images (dramatically more for the large-tail raw phone photos
# that dominate total transfer time in a bulk share).
SHARE_IMAGE_MAX_DIMENSION = 1280
SHARE_IMAGE_JPEG_QUALITY = 80
SHARE_IMAGE_CACHE_DIR = os.path.join(BASE_DIR, "data", "share_cache")

# Caps how many share-image builds (decode + resize + re-encode, the
# memory-heavy part of _build_share_image()/_build_badged_share_image())
# run at once. Measured: a burst of just 10 concurrent share requests
# against full-size (~3000x4000) source photos peaked at ~900MB RSS with no
# cap at all (waitress's 8 worker threads can all be decoding a full photo
# simultaneously) on a deployment with a 512MB container limit -- a real,
# reproducible way to get OOM-killed outright, independent of any leak. 2
# is deliberately small: this is CPU/memory-bound work competing with every
# other request on the same small instance, not something to parallelize
# for throughput.
_SHARE_IMAGE_BUILD_SEMAPHORE = threading.Semaphore(2)

# An unbounded semaphore wait here would let enough concurrent share
# requests eventually occupy EVERY waitress worker thread at once (some
# actively decoding under the semaphore, the rest simply blocked waiting
# for it) -- at that point the whole app stops responding to anything,
# including completely unrelated requests like a static CSS file, since
# there's no free thread left to run them on. Bounding the wait means a
# thread that can't get a build slot within this window gives up and
# returns 503/Retry-After instead of blocking forever, so it's freed back
# to waitress's pool for other work. See serve.py's thread count comment --
# threads is kept comfortably above this semaphore's permit count so a
# realistic burst still leaves threads free for everything else even while
# some share requests are genuinely waiting.
SHARE_IMAGE_BUILD_TIMEOUT_SECONDS = 12


class ShareImageBusyError(Exception):
    """Raised by _share_image_build_slot() when SHARE_IMAGE_BUILD_TIMEOUT_
    SECONDS elapses without acquiring a build slot. Caught by the share-
    image routes to return 503/Retry-After instead of either blocking the
    request thread indefinitely or (worse) falling back to serving the
    full-size original, which would bypass the very memory protection this
    is guarding."""


@contextmanager
def _share_image_build_slot():
    if not _SHARE_IMAGE_BUILD_SEMAPHORE.acquire(timeout=SHARE_IMAGE_BUILD_TIMEOUT_SECONDS):
        raise ShareImageBusyError()
    try:
        yield
    finally:
        _SHARE_IMAGE_BUILD_SEMAPHORE.release()


def _share_image_busy_response():
    response = jsonify({
        "error": "Server is busy processing other image shares right now -- please try again in a few seconds.",
    })
    response.status_code = 503
    response.headers["Retry-After"] = str(SHARE_IMAGE_BUILD_TIMEOUT_SECONDS)
    return response
PLACEHOLDER_SVG = b"""<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 320 320' role='img' aria-label='No image available'>
<rect width='320' height='320' rx='24' fill='#eef2f7'/>
<rect x='54' y='54' width='212' height='212' rx='18' fill='#d9e2ec'/>
<path d='M84 210l46-46 36 36 26-26 44 44H84z' fill='#8da2b8'/>
<circle cx='121' cy='122' r='20' fill='#8da2b8'/>
<text x='160' y='286' text-anchor='middle' font-family='Arial, sans-serif' font-size='20' fill='#52616b'>No image mapped</text>
</svg>"""

# file locations and polling configuration

CAR_FILE = os.path.join(BASE_DIR, "data", "car master list.xls")  # dropdown list
CAR_MASTER_CACHE_JSON = "data/car_master.json"
MAIN_FILE_CANDIDATES = [
    os.path.join(BASE_DIR, "data", "main.xlsx"),
    os.path.join(BASE_DIR, "data", "main.xls"),
    os.path.join(BASE_DIR, "main.xlsx"),
    os.path.join(BASE_DIR, "main.xls"),
]  # parent-child hierarchy (never overwritten)
MAIN_HIERARCHY_CACHE_JSON = "data/main_hierarchy.json"
ITEM_STOCK_FILE = os.path.join(BASE_DIR, "data", "item stock list.xls")  # flat stock item export (quantities only)
ITEM_STOCK_FILE_XLSX = os.path.join(BASE_DIR, "data", "item stock list.xlsx")  # preferred auto-export target
ITEM_STOCK_FILE_AUTO = os.path.join(BASE_DIR, "data", "item stock list.auto.xlsx")  # runtime auto-export target
ITEM_STOCK_CACHE_JSON = os.path.join(BASE_DIR, "data", "item stock list.auto.json")
ITEM_EXPORT_INTERVAL = app.config["TALLY_EXPORT_INTERVAL"]
item_export_timer = None
item_export_enabled = os.environ.get("AUTO_EXPORT_ITEM", "1").strip().lower() not in ("0", "false")
MAX_IMAGE_RESPONSE_LIMIT = max(1, int(app.config["MAX_IMAGE_RESPONSE_LIMIT"]))

# Configuration for automatic polling of Tally
TALLY_URL = app.config["TALLY_URL"]
TALLY_TIMEOUT = max(120, int(app.config["TALLY_TIMEOUT"]))
TALLY_RETRY_ATTEMPTS = app.config["TALLY_RETRY_ATTEMPTS"]
MAX_RETRY_ATTEMPTS = 3
VALID_ROLES = {"admin", "customer"}
PUBLIC_ENDPOINTS = {
    "login", "logout", "static", "full_refresh_status_route", "robots_txt",
    # Called by a background job on another machine (the office PC's push),
    # not a paired browser -- has its own independent INTAKE_SYNC_TOKEN
    # check inside the view itself (see intake_sync_data()), same "missing
    # = 403" discipline as every other optional secret in this codebase.
    "intake_sync_data",
    # The same shop-side push, for sales lines: its own INTAKE_SYNC_TOKEN check inside the view (see intake_sales()).
    "intake_sales",
    "intake_purchases",       # likewise: the bought lines
    # Called by scripts/push_new_images.py from another machine after it
    # SCPs new images onto Render's disk -- has its own independent
    # RESCAN_TRIGGER_TOKEN check inside the view itself (see
    # trigger_rescan()), same "missing = 403" discipline.
    "trigger_rescan",
    # Called by an automated, unauthenticated prober (a PaaS host's HTTP
    # health check), not a browser -- was previously gated behind the login
    # wall like every other route, so an anonymous health-check request got
    # a 401 instead of the intended 200/503 JSON, which made Render's edge
    # treat the whole instance as unhealthy and refuse to route any real
    # traffic to it (502, with zero request logs since the edge never
    # proxied the request through). health() itself returns no secrets.
    "health",
}

# feeder.py (Tally-to-cloud feeder, no site/database) imports this module for
# its Tally fetch + cloud push functions only and sets FEEDER_MODE=1 first, so
# it never creates or opens mappings.db.
if os.environ.get("FEEDER_MODE") != "1":
    db.init_database()


def _current_role():
    role = session.get("role")
    return role if role in VALID_ROLES else None


def _current_user_id():
    user_id = session.get("user_id")
    try:
        return int(user_id)
    except (TypeError, ValueError):
        return None


def _safe_next_url(raw_next):
    from urllib.parse import urlparse

    if not raw_next or not isinstance(raw_next, str):
        return url_for("home")

    parsed = urlparse(raw_next)
    if parsed.netloc or parsed.scheme:
        return url_for("home")
    if not parsed.path.startswith("/") or parsed.path.startswith("//"):
        return url_for("home")

    return raw_next


def _admin_denied():
    return jsonify({"error": "admin access required"}), 403


def admin_required(view_func):
    @wraps(view_func)
    def wrapper(*args, **kwargs):
        if _current_role() != "admin":
            return _admin_denied()
        return view_func(*args, **kwargs)

    return wrapper


# ============================================================
# SYSTEM PANEL — device-locked remote admin/deployment panel
# ============================================================
# One-time setup:
#   1. Add a line to .env:
#        SYSTEM_ACCESS_TOKEN=<a long random secret you choose>
#      Nothing is auto-generated here — you must set this deliberately.
#      If it's missing, every /admin/system* route returns 403 and the
#      panel is effectively disabled.
#   2. Restart the app so the new .env value is picked up
#      (config.py now calls load_dotenv() at import time).
#   3. From each browser/device you want to pair, while logged in as
#      admin, visit ONCE:
#        /admin/system/authorize-device?token=<that same SYSTEM_ACCESS_TOKEN>
#      This sets a signed, httponly, 400-day cookie on that browser only.
#      Every /admin/system* route requires BOTH a valid admin session AND
#      this cookie — a stolen admin password alone is not enough to reach
#      this panel from an unpaired device.
# ============================================================
SYSTEM_DEVICE_COOKIE_NAME = "system_device_key"
SYSTEM_DEVICE_COOKIE_VALUE = "system-device-authorized"
SYSTEM_DEVICE_COOKIE_MAX_AGE = 400 * 24 * 3600  # 400 days


def _system_panel_configured():
    return bool(str(Config.SYSTEM_ACCESS_TOKEN or "").strip())


def _system_device_signer():
    return TimestampSigner(app.secret_key)


def _is_system_device_authorized():
    cookie_value = request.cookies.get(SYSTEM_DEVICE_COOKIE_NAME)
    if not cookie_value:
        return False
    try:
        unsigned = _system_device_signer().unsign(cookie_value, max_age=SYSTEM_DEVICE_COOKIE_MAX_AGE)
    except (BadSignature, SignatureExpired):
        return False
    return unsigned.decode("utf-8") == SYSTEM_DEVICE_COOKIE_VALUE


def system_device_required(view_func):
    """Stack alongside @admin_required on every /admin/system* route.

    The bare page route (/admin/system) gets a styled HTML "not paired yet"
    page instead of raw JSON when blocked -- that's the one path a human
    ever actually sees this response in a browser tab. Every other
    /admin/system/* route (the page's own AJAX calls once it has loaded --
    /admin/system/status, /admin/system/logs, etc.) keeps returning JSON
    completely unchanged: those can only ever be called by this page's own
    already-authorized JS in practice, but branching on request.path here
    (rather than changing the decorator's behavior globally) means nothing
    that might call one of those sub-routes directly -- a script, a health
    check, anyone's future tooling -- ever sees anything but the JSON it
    already expected. Checked repo-wide for such a caller of the bare page
    route itself: only a real browser navigation (index.html's More menu,
    `window.location.href = '/admin/system'`) and documentation reference
    it; nothing programmatic does."""
    @wraps(view_func)
    def wrapper(*args, **kwargs):
        is_page_route = request.path == "/admin/system"
        if not _system_panel_configured():
            if is_page_route:
                return render_template("system.html", not_authorized=True, not_configured=True), 403
            return jsonify({
                "error": "System panel is not configured. Set SYSTEM_ACCESS_TOKEN in .env to enable it."
            }), 403
        if not _is_system_device_authorized():
            if is_page_route:
                return render_template("system.html", not_authorized=True, not_configured=False), 403
            return jsonify({
                "error": "This device is not authorized for System Panel access. "
                         "Visit /admin/system/authorize-device?token=YOUR_TOKEN once from this browser to pair it."
            }), 403
        return view_func(*args, **kwargs)

    return wrapper


# ============================================================
# ACCOUNTS PASSWORD GATE — secondary auth layer on Manage Accounts
# ============================================================
# Even a valid admin session cannot view or modify customer accounts
# without also entering a separate password, so a compromised admin
# session alone isn't enough to reach the most sensitive part of the
# admin panel.
#   1. Set ACCOUNTS_ACCESS_PASSWORD in .env. If unset, every accounts
#      route below returns 403 (same "not configured" pattern as the
#      System panel's SYSTEM_ACCESS_TOKEN above) instead of silently
#      allowing access.
#   2. Unlike the System panel's device pairing (a long-lived cookie),
#      this is purely session-based: session["accounts_unlocked"] only
#      lives as long as the login session does (session.clear() on both
#      /login and /logout already wipes it), so it must be re-entered
#      on every new login.
# ============================================================

def _accounts_password_configured():
    # DB-backed (app_settings.accounts_password), seeded once from
    # Config.ACCOUNTS_ACCESS_PASSWORD the first time this table is
    # created -- see database.py's ensure_schema(). Config is ALSO still
    # checked here and in _accounts_password_matches() below, permanently,
    # not just for that one-time seed: ACCOUNTS_ACCESS_PASSWORD in .env
    # (or the platform's env vars, e.g. Render) is the one credential for
    # this gate that only whoever controls the deployment can see or
    # change, so it doubles as a standing recovery key if the in-app
    # password (changed via /admin/accounts/change_password) is ever lost
    # or -- as happened once -- the two are set to different values and
    # it's unclear which one is "real".
    return bool(db.get_accounts_password().strip()) or bool(str(Config.ACCOUNTS_ACCESS_PASSWORD or "").strip())


def _accounts_password_matches(submitted):
    submitted_value = str(submitted or "").strip()
    if not submitted_value:
        return False
    if submitted_value == db.get_accounts_password():
        return True
    env_password = str(Config.ACCOUNTS_ACCESS_PASSWORD or "").strip()
    return bool(env_password) and submitted_value == env_password


def _accounts_unlocked():
    # Also compares the DB password's version (its updated_at, stamped
    # into the session at unlock time in admin_accounts_unlock() below)
    # against the CURRENT version -- so changing the accounts password
    # re-locks every session that had already unlocked it, not just future
    # ones. Without this, session["accounts_unlocked"] alone would stay
    # valid forever once set, regardless of the password changing later.
    if not session.get("accounts_unlocked"):
        return False
    return session.get("accounts_unlocked_version") == db.get_accounts_password_version()


def accounts_access_required(view_func=None, *, is_page=False):
    """Stack alongside (after) @admin_required on every accounts route.

    is_page=True is for the /admin/accounts page itself: when locked it
    renders a password interstitial instead of the real page. Every other
    (JSON) accounts route just returns a 403 when locked.
    """
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            if not _accounts_password_configured():
                return jsonify({
                    "error": "Accounts panel is not configured. Set ACCOUNTS_ACCESS_PASSWORD in .env once to set the initial password -- it can be changed from Manage Accounts after that."
                }), 403
            if not _accounts_unlocked():
                if is_page:
                    return render_template(
                        "accounts_unlock.html",
                        error=None,
                        next_url=request.path,
                    ), 200
                return jsonify({
                    "error": "Accounts access is locked. Enter the accounts password first."
                }), 403
            return func(*args, **kwargs)

        return wrapper

    if view_func is not None:
        return decorator(view_func)
    return decorator


@app.before_request
def _start_request_timer():
    g.request_start_time = time.perf_counter()


# ============================================================
# DEALER SESSION REVOCATION
# ============================================================
# A dealer's cookie lasts 90 days, so the account behind it is checked on each
# request: deleted, paused, or its session_epoch moved on (pause, code reset,
# password change) means "not logged in". The answer is cached per user for
# SESSION_STATE_TTL_SECONDS, and every route that changes an account clears the
# cache after its write, so the next request sees the change. That relies on the
# site being ONE process (serve.py: waitress with threads).
SESSION_STATE_TTL_SECONDS = 30
SESSION_STATE_MAX_ENTRIES = 5000
_session_state_lock = threading.Lock()
_session_state_cache = {}  # user_id -> (expires, as time.monotonic(); (is_active, session_epoch) or None)


def _session_state_cached(user_id):
    # The lock stays held during the one small query: a user's parallel requests
    # then share a single lookup, and a cache clear cannot slip in between the
    # read and the store (which would keep the old state for another 30 seconds).
    with _session_state_lock:
        now = time.monotonic()
        entry = _session_state_cache.get(user_id)
        if entry is not None and now < entry[0]:
            return entry[1]
        state = db.get_session_state(user_id)
        if user_id not in _session_state_cache and len(_session_state_cache) >= SESSION_STATE_MAX_ENTRIES:
            _session_state_cache.clear()
        _session_state_cache[user_id] = (now + SESSION_STATE_TTL_SECONDS, state)
        return state


def _session_state_cache_clear():
    """Call AFTER every write that pauses, resumes, deletes or re-codes an account."""
    with _session_state_lock:
        _session_state_cache.clear()


@app.before_request
def require_login():
    session.permanent = True
    if request.endpoint in PUBLIC_ENDPOINTS or request.endpoint is None:
        return None
    role = _current_role()
    if role == "customer":
        user_id = _current_user_id()
        state = None if user_id is None else _session_state_cached(user_id)
        # A cookie issued before this check has no "epoch" and counts as 0, the value every existing account starts at.
        if state is None or not state[0] or session.get("epoch", 0) != state[1]:
            session.clear()
            role = None          # from here on this is an ordinary logged-out request
    if role is None:
        if request.method == "GET":
            return render_template(
                "login.html",
                error=None,
                next_url=request.path or url_for("home"),
            ), 401
        return jsonify({"error": "login required"}), 401


@app.route("/robots.txt")
def robots_txt():
    # This is a private customer/admin catalog, not a public marketing site --
    # keep it out of search engines regardless of what domain fronts it.
    return "User-agent: *\nDisallow: /\n", 200, {"Content-Type": "text/plain"}


_REVALIDATE_STATIC_PATHS = frozenset({
    "/static/sw.js", "/static/shared.js", "/static/shared.css",
    "/static/data_sync.js", "/static/manifest.json",
})


@app.after_request
def add_security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    if Config.SESSION_COOKIE_SECURE:
        # Only sent once the deployment has told us it's actually served over
        # HTTPS (SESSION_COOKIE_SECURE=1) -- forcing it earlier would break a
        # plain-http local/office setup.
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

    # Every jsonify() response in this app reflects live, mutable state
    # (account lists, image queues, design/category lists, System panel
    # status, ...) -- only two routes (/api/popup, /api/banner) previously
    # set Cache-Control themselves, so every other one was left to the
    # browser's/any CDN's default caching heuristics. That's the likely
    # cause of "the action happened but the page doesn't show it until I
    # refresh": a POST that changes something server-side, immediately
    # followed by a GET re-fetch to show the new state, can get served a
    # cached copy of the OLD response instead of hitting the server again
    # -- this app already has one confirmed case of a CDN doing exactly
    # this to badge images (see BADGE_FORMAT_VERSION's cache-busting
    # comment). Blanket-applied here instead of editing every route
    # individually, and only to JSON responses -- HTML pages and image
    # routes (which have their own deliberate, already-correct caching)
    # are untouched. setdefault so a route that ever wants something
    # different (none currently do) can still override it.
    if response.mimetype == "application/json":
        response.headers.setdefault("Cache-Control", "no-store")

    # The service worker script and the app's own code must always be
    # revalidated (ETag/304, so unchanged files cost almost nothing), set
    # explicitly rather than relying on Flask's default or whatever a CDN in
    # front decides -- a stale sw.js is how a bad worker stays stuck, and
    # stale shared.js/data_sync.js would drift from the HTML that uses them.
    if request.path in _REVALIDATE_STATIC_PATHS:
        response.headers["Cache-Control"] = "no-cache"
    return response


# Light app-level access log for exactly the requests Render's Hobby-tier
# workspace gives no visibility into otherwise (no request logs there at
# all) -- added after a production incident where a burst of 279 HTTP 404s
# in one hour was visible only as a count in Render's metrics, with no way
# to tell which paths were being hit. Deliberately narrow: only 404/500s and
# slow (>2s) requests are worth a log line here, not every request -- this
# is meant to stay readable in app.log, not become a full request log.
_SLOW_REQUEST_LOG_THRESHOLD_SECONDS = 2.0

# Matches a run of 20+ hex-only characters -- long enough, and narrow
# enough in alphabet, to catch a real secret (SYSTEM_ACCESS_TOKEN,
# INTAKE_SYNC_TOKEN, and RESCAN_TRIGGER_TOKEN are all real 64-character hex
# strings) if one ever ends up embedded in a path segment on some future
# route, WITHOUT having to trust that every future route author remembers
# this log exists. Hex-only (not the broader [A-Za-z0-9_-]) is deliberate:
# a wider class also matches ordinary route names like
# "get_share_image_badged" (22 characters, well past 16) and would redact
# them right along with the path they're supposed to identify -- confirmed
# for real, an earlier [A-Za-z0-9_-]{16,} version of this pattern mangled
# "/get_share_image_badged/2" into "/<redacted>/2" in testing. Applied only
# to request.path below, never request.full_path/request.url -- those
# include the query string, which is exactly where the real device-pairing/
# intake/rescan tokens actually travel today (e.g. /admin/system/authorize-
# device?token=...), so simply never logging the query string at all is the
# primary protection; this redaction is a second, independent layer on top
# of that, not a substitute for it.
_TOKEN_LIKE_PATH_SEGMENT = re.compile(r"[A-Fa-f0-9]{20,}")


def _redact_path_for_log(path):
    return _TOKEN_LIKE_PATH_SEGMENT.sub("<redacted>", path)


@app.after_request
def _log_notable_requests(response):
    start = g.get("request_start_time")
    if start is None:
        return response
    duration = time.perf_counter() - start
    status = response.status_code
    if status == 404 or status >= 500 or duration > _SLOW_REQUEST_LOG_THRESHOLD_SECONDS:
        logger.warning(
            "access: %s %s -> %d in %.2fs",
            request.method, _redact_path_for_log(request.path), status, duration,
        )
    return response



# ============================================================
# USER ACTIVITY TRACKING (admin-visible "who used the app, when")
# ============================================================
# Remember Me only stretches the signed session cookie's lifetime, so
# users.last_login says nothing about real usage. This records
#   * users.last_active_at -- bumped by any person-initiated authenticated
#     request, at most once per ACTIVITY_TOUCH_INTERVAL_SECONDS per user
#   * user_activity rows   -- only for the meaningful actions in
#     _ACTIVITY_ROW_BUILDERS / the /api/activity beacon below
# Background traffic (pollers, health checks, image/static fetches, the
# System panel's auto-refresh) never touches either. Nothing here may ever
# fail a request, and nothing here writes car names or query strings to
# app.log (they only go into the DB).
ACTIVITY_TOUCH_INTERVAL_SECONDS = 60
ACTIVITY_SEARCH_COLLAPSE_SECONDS = 10     # type-ahead keystrokes -> one row
ACTIVITY_VIEW_CAR_COLLAPSE_SECONDS = 600  # same car reopened within 10 min -> refresh the row
ACTIVITY_BEACON_MAX_PER_MINUTE = 30       # per user, /api/activity only
# Raw user_activity rows stay for this many days (env ACTIVITY_RETENTION_DAYS, default 90).
# Older whole months are summarised, archived to the separate Drive folder, then removed --
# see activity_tiers.py / activity_archive.py.
ACTIVITY_RETENTION_DAYS = activity_tiers.retention_days()
ACTIVITY_PRUNE_INTERVAL_SECONDS = 24 * 3600
ACTIVITY_MAX_TRACKED_USERS = 5000         # hard cap on each in-memory dict
ACTIVITY_VISIT_GAP_MINUTES = db.ACTIVITY_VISIT_GAP_MINUTES   # the one shared visit rule

# Endpoints whose GETs count as a person using the app. Any GET not listed
# here is treated as background/asset traffic and ignored (default-deny, so
# a future poller can't silently inflate "last active"). Non-GET requests
# (a click that POSTs) always count, except _ACTIVITY_EXCLUDED_ENDPOINTS.
_ACTIVITY_COUNTED_GET_ENDPOINTS = {
    # Pages / loads a person navigates to
    "home", "cars", "designs", "change_password", "admin_accounts", "train",
    "bulk_match", "system_panel",
    # Searches and lookups a person triggers
    "search.search_cars", "search.search_car_folders", "search.get_stock_items_for_car",
    "get_all_items_for_car", "needs_category_queue", "needs_image_matching_queue",
    "search_all_stock_items", "list_product_categories", "get_unmapped_images_route",
    "train_images", "resolve_car_from_folder", "suggest_match_route", "category_usage",
}
# Never counted for any method (public/machine endpoints and pollers).
_ACTIVITY_EXCLUDED_ENDPOINTS = {
    "static", "health", "robots_txt", "logout",
    "intake_sync_data", "intake_sales", "intake_purchases", "trigger_rescan", "system_authorize_device",
}

_activity_lock = threading.Lock()
_activity_last_touch = {}    # user_id -> time.monotonic() of last last_active write
_activity_last_collapsed = {}  # (user_id, action, key) -> (time.monotonic(), user_activity row id)
_activity_beacon_window = {}  # user_id -> (window_start_monotonic, count)
_activity_last_prune = 0.0


def _bounded_put(store, key, value):
    if len(store) >= ACTIVITY_MAX_TRACKED_USERS and key not in store:
        store.clear()
    store[key] = value


def _activity_counts_for_request():
    """True if this request is a person acting (vs background traffic)."""
    endpoint = request.endpoint
    if endpoint is None or endpoint in _ACTIVITY_EXCLUDED_ENDPOINTS:
        return False
    if request.method in ("GET", "HEAD"):
        return endpoint in _ACTIVITY_COUNTED_GET_ENDPOINTS
    return True


def _activity_touch(user_id):
    """Bump users.last_active_at at most once per interval per user. The slot
    is claimed under the lock BEFORE the write, so concurrent requests can't
    double-write, and a failing DB isn't hammered on every request."""
    now = time.monotonic()
    with _activity_lock:
        last = _activity_last_touch.get(user_id)
        if last is not None and now - last < ACTIVITY_TOUCH_INTERVAL_SECONDS:
            return
        _bounded_put(_activity_last_touch, user_id, now)
    db.touch_last_active(user_id)


def _activity_record(user_id, action, detail=None):
    """Writes one user_activity row. For collapsible actions (a search typed
    keystroke by keystroke, the same car reopened), a repeat inside the
    window refreshes the existing row's timestamp/detail instead of adding
    another. Per user a search collapses on its own; view_car collapses per
    (user, car)."""
    if action == "search":
        window, key = ACTIVITY_SEARCH_COLLAPSE_SECONDS, None
    elif action == "view_car":
        window, key = ACTIVITY_VIEW_CAR_COLLAPSE_SECONDS, detail
    else:
        db.add_user_activity(user_id, action, detail)
        return
    slot = (user_id, action, key)
    now = time.monotonic()
    with _activity_lock:
        prev = _activity_last_collapsed.get(slot)
    if prev and now - prev[0] < window and db.replace_user_activity(prev[1], user_id, detail):
        with _activity_lock:
            _bounded_put(_activity_last_collapsed, slot, (now, prev[1]))
        return
    row_id = db.add_user_activity(user_id, action, detail)
    with _activity_lock:
        _bounded_put(_activity_last_collapsed, slot, (now, row_id))


def _activity_row_for_request(response):
    """(action, detail) for the meaningful-action routes, else None.
    Only called for successful (<400) responses."""
    endpoint = request.endpoint
    if endpoint == "login" and request.method == "POST":
        return ("login", None)
    if endpoint == "designs":
        car = (request.args.get("car") or "").strip()
        return ("view_car", car) if car else None
    if endpoint == "search.search_cars":
        query = (request.args.get("q") or "").strip()
        page = request.args.get("page", 1, type=int)
        return ("search", query) if query and page == 1 else None
    if endpoint == "api_report_item" and request.method == "POST":
        body = request.get_json(silent=True) or {}
        return ("report", str(body.get("car") or "").strip())
    if request.method != "POST" or _current_role() != "admin":
        return None
    body = request.get_json(silent=True) or {}
    if endpoint == "assign_category":
        names = body.get("stock_item_names")
        count = len(names) if isinstance(names, list) else 0
        first = str(names[0]).strip() if count == 1 else ""
        return ("assign_category", f"{body.get('category', '')} × {count}" + (f" · {first}" if first else ""))
    if endpoint == "add_category_route":
        return ("category_add", str(body.get("name") or ""))
    if endpoint == "rename_category_route":
        return ("category_rename", f"{body.get('old_name', '')} → {body.get('new_name', '')}")
    if endpoint == "merge_categories_route":
        return ("category_merge", f"{body.get('source_name', '')} → {body.get('target_name', '')}")
    if endpoint == "delete_category_route":
        return ("category_delete", str(body.get("name") or ""))
    return None


@app.after_request
def _track_user_activity(response):
    try:
        user_id = _current_user_id()
        if user_id is None or _current_role() is None or response.status_code >= 400:
            return response
        if not _activity_counts_for_request():
            return response
        _activity_touch(user_id)
        row = _activity_row_for_request(response)
        if row:
            _activity_record(user_id, row[0], row[1])
    except Exception as exc:
        # Class name only: never the message/params, which could carry a car
        # name or search text.
        logger.warning("activity tracking failed (%s)", type(exc).__name__)
    return response


_ACTIVITY_BEACON_ACTIONS = {"share_image", "share_longpress", "copy_image"}


@app.route("/api/activity", methods=["POST"])
def api_activity():
    """Client-reported actions the server can't see on its own (shares and
    clipboard copies happen entirely in the browser, and the image routes
    they fetch are the same ones the grid uses for thumbnails). Writes only
    the caller's OWN row, whitelisted actions only, hard rate limit. Always
    answers 204 so a tracking hiccup is invisible to the user."""
    try:
        user_id = _current_user_id()
        body = request.get_json(silent=True) or {}
        action = str(body.get("action") or "")
        if user_id is not None and action in _ACTIVITY_BEACON_ACTIONS:
            now = time.monotonic()
            with _activity_lock:
                start, count = _activity_beacon_window.get(user_id, (now, 0))
                if now - start >= 60:
                    start, count = now, 0
                allowed = count < ACTIVITY_BEACON_MAX_PER_MINUTE
                if allowed:
                    _bounded_put(_activity_beacon_window, user_id, (start, count + 1))
            if allowed:
                try:
                    n = max(1, min(int(body.get("count") or 1), 999))
                except (TypeError, ValueError):
                    n = 1
                car = str(body.get("car") or "").strip()[:100]
                _activity_record(user_id, action, f"{n} img · {car}" if car else f"{n} img")
    except Exception as exc:
        logger.warning("activity beacon failed (%s)", type(exc).__name__)
    return "", 204


def _maybe_update_activity_summaries():
    """Called from the existing resource-monitor timer tick (no new thread); does real work
    at most once per ACTIVITY_PRUNE_INTERVAL_SECONDS. It only WRITES SUMMARIES (finished IST
    days, monthly tops) -- raw rows are never deleted here; that happens only in
    activity_archive.run_archive() after a verified Drive upload."""
    global _activity_last_prune
    now = time.monotonic()
    if _activity_last_prune and now - _activity_last_prune < ACTIVITY_PRUNE_INTERVAL_SECONDS:
        return
    _activity_last_prune = now
    done = activity_tiers.ensure_summaries()
    if done["days"] or done["months"]:
        logger.info("Activity summaries: %d day(s), %d month(s) updated", done["days"], done["months"])


_ACTIVITY_LABELS = {
    "login": "Logged in",
    "view_car": "Viewed car",
    "search": "Searched",
    "share_image": "Shared images",
    "share_longpress": "Shared images (long-press)",
    "copy_image": "Copied image",
    "report": "Reported missing items",
    "assign_category": "Assigned category",
    "category_add": "Added category",
    "category_rename": "Renamed category",
    "category_merge": "Merged categories",
    "category_delete": "Deleted category",
}


def _plural(n, word):
    return f"{n} {word}{'' if n == 1 else 's'}"


def _summarize_visit(entries):
    counts = {}
    images_shared = images_copied = items_tagged = 0
    for e in entries:
        counts[e["action"]] = counts.get(e["action"], 0) + 1
        detail = e.get("detail") or ""
        m = re.match(r"(\d+) img", detail)
        if e["action"] in ("share_image", "share_longpress"):
            images_shared += int(m.group(1)) if m else 1
        elif e["action"] == "copy_image":
            images_copied += int(m.group(1)) if m else 1
        elif e["action"] == "assign_category":
            m = re.search(r"× (\d+)", detail)
            items_tagged += int(m.group(1)) if m else 1
    parts = []
    if counts.get("view_car"):
        parts.append(f"viewed {_plural(counts['view_car'], 'car')}")
    if counts.get("search"):
        parts.append(f"searched {_plural(counts['search'], 'time')}")
    if images_shared:
        parts.append(f"shared {_plural(images_shared, 'image')}")
    if images_copied:
        parts.append(f"copied {_plural(images_copied, 'image')}")
    if counts.get("report"):
        parts.append(f"sent {_plural(counts['report'], 'report')}")
    if items_tagged:
        parts.append(f"tagged {_plural(items_tagged, 'item')}")
    category_edits = sum(counts.get(k, 0) for k in ("category_add", "category_rename", "category_merge", "category_delete"))
    if category_edits:
        parts.append(f"edited categories {_plural(category_edits, 'time')}")
    if not parts:
        return "logged in" if counts.get("login") else "browsed"
    return ", ".join(parts)


def split_into_visit_groups(rows, time_of, gap_minutes=ACTIVITY_VISIT_GAP_MINUTES):
    """The one place the visit rule lives. rows: newest-first; time_of(row)
    returns its naive-UTC ISO timestamp. Returns newest-first groups of rows
    (each group chronological); a gap of >= gap_minutes between consecutive
    actions starts a new group."""
    if not rows:
        return []
    gap = timedelta(minutes=gap_minutes)
    chronological = list(reversed(rows))
    groups = [[chronological[0]]]
    prev_time = datetime.fromisoformat(time_of(chronological[0]))
    for row in chronological[1:]:
        t = datetime.fromisoformat(time_of(row))
        if t - prev_time >= gap:
            groups.append([])
        groups[-1].append(row)
        prev_time = t
    groups.reverse()
    return groups


def group_activity_into_visits(rows, gap_minutes=ACTIVITY_VISIT_GAP_MINUTES):
    """rows: newest-first [{at_utc, action, detail}]. Returns newest-first
    visits; a gap of >= gap_minutes between consecutive actions starts a new
    visit. Entries inside a visit are chronological."""
    groups = split_into_visit_groups(rows, lambda r: r["at_utc"], gap_minutes)
    visits = []
    for group in groups:
        entries = [{
            "at_utc": r["at_utc"],
            "action": r["action"],
            "label": _ACTIVITY_LABELS.get(r["action"], r["action"]),
            "detail": r.get("detail"),
        } for r in group]
        visits.append({
            "start_utc": group[0]["at_utc"],
            "end_utc": group[-1]["at_utc"],
            "summary": _summarize_visit(entries),
            "entries": entries,
        })
    return visits


@app.context_processor
def inject_session_context():
    role = _current_role()
    # Queried fresh on every render (not cached) -- the categories table is
    # tiny, and this is what lets the Category Settings panel's changes show
    # up the moment any page next renders, with zero extra cache-invalidation
    # wiring. design_categories_json feeds the on-thumbnail ribbon and the
    # "Assign Category" picker on the client (see index.html); design_category_choices
    # keeps the same shape existing templates already iterate over.
    live_categories = db.get_all_categories()
    try:
        versions = get_data_versions()
    except Exception:
        versions = {}
    return {
        "app_build_id": APP_BUILD_ID,
        "page_data_version": versions.get("data_version", ""),
        "page_admin_version": versions.get("admin_version", "") if role == "admin" else "",
        "current_role": role,
        "current_user_id": _current_user_id(),
        "current_username": session.get("username", ""),
        "is_admin": role == "admin",
        "is_customer": role == "customer",
        "is_viewer": role == "customer",
        "design_category_choices": [c["name"] for c in live_categories],
        "design_categories_json": live_categories,
        # Two-tier architecture flag: True on the Render instance (which can
        # never reach Tally directly and instead receives pushed data from
        # the feeder machine), False on a local/office instance that talks
        # to Tally itself. Used by system.html to show the right mode label
        # and hide/relabel the panels that only make sense in one of the two.
        "cloud_mode": Config.DISABLE_TALLY_SCHEDULING,
    }


def _normalize_text(text):
    if text is None:
        return ""
    return normalize_text(str(text)).strip()


def _normalize_lookup_key(text):
    return normalize_lookup_key(text)


def _sanitize_tally_xml(text):
    import re
    text = re.sub(u"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)

    def _strip_invalid_ref(match):
        try:
            code = int(match.group(1))
        except ValueError:
            return ""
        if code in (0x9, 0xA, 0xD) or (0x20 <= code <= 0xD7FF) or (0xE000 <= code <= 0xFFFD):
            return match.group(0)
        return ""

    text = re.sub(r"&#(\d+);", _strip_invalid_ref, text)
    return text


def _file_fingerprint(file_path):
    if not file_path or not os.path.exists(file_path):
        return None
    stats = os.stat(file_path)
    return (os.path.abspath(file_path), stats.st_mtime_ns, stats.st_size)


MULTIPLE_TALLY_MESSAGE = "Multiple Tally windows are open. Close the extra Tally and keep only one."


def _check_multiple_tally_instances():
    count = 0
    for process in psutil.process_iter(["name", "exe"]):
        try:
            names = []
            process_name = str(process.info.get("name") or "").strip().lower()
            if process_name:
                names.append(process_name)
                if process_name.endswith(".exe"):
                    names.append(process_name[:-4])

            process_exe = str(process.info.get("exe") or "").strip().lower()
            if process_exe:
                exe_name = os.path.basename(process_exe)
                if exe_name:
                    names.append(exe_name)
                    if exe_name.endswith(".exe"):
                        names.append(exe_name[:-4])

            if "tally.exe" in names or "tally" in names:
                count += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return count


# Runtime caches used by hot endpoints.
STOCK_ITEMS_CACHE = []
MAIN_ROWS_CACHE = {"fingerprint": None, "rows": [], "exact_index": {}}
STOCK_QTY_CACHE = {"fingerprint": None, "qty_map": {}}
PRODUCT_CATEGORY_CACHE = {"fingerprint": None, "categories": []}
HIERARCHY_JSON_CACHE = {"fingerprint": None, "payload": []}
PARENT_NAME_SET = set()
DATA_CACHE_LOCK = threading.Lock()

# Per-car completion stats behind the Needs Category / Needs Image Matching
# dashboard queues (see _compute_car_completion_stats() below). Keyed on
# (hierarchy file fingerprint, _QUEUE_STATS_VERSION) rather than the file
# fingerprint alone: total_items comes from the hierarchy file (which already
# invalidates the usual way), but image_linked_count/category_set_count come
# from the mappings/design_categories tables, which have no file of their own
# to fingerprint -- _QUEUE_STATS_VERSION is bumped by hand at every write
# path that can change those counts (see _invalidate_queue_stats_cache()).
QUEUE_STATS_CACHE = {"cache_key": None, "by_car": {}}
_QUEUE_STATS_VERSION = 0

# Cap on how many specific item names the hybrid queue display (Part 3 of
# the queue restructure) shows per car before falling back to "+N more" --
# keeps each car's queue row scannable instead of dumping its whole item
# list inline.
QUEUE_ITEM_NAME_DISPLAY_CAP = 5


def _invalidate_runtime_caches():
    global STOCK_ITEMS_CACHE, MAIN_ROWS_CACHE, STOCK_QTY_CACHE, PRODUCT_CATEGORY_CACHE, HIERARCHY_JSON_CACHE
    STOCK_ITEMS_CACHE = []
    MAIN_ROWS_CACHE = {"fingerprint": None, "rows": [], "exact_index": {}}
    STOCK_QTY_CACHE = {"fingerprint": None, "qty_map": {}}
    PRODUCT_CATEGORY_CACHE = {"fingerprint": None, "categories": []}
    HIERARCHY_JSON_CACHE = {"fingerprint": None, "payload": []}
    _invalidate_queue_stats_cache()


def _invalidate_queue_stats_cache():
    """Call at every write path that can change a stock item's image-mapped
    or category-assigned status (confirm/remove mapping, remove-missing-images,
    assign_category) plus on Full Refresh, so /api/needs_category_queue and
    /api/needs_image_matching_queue never serve stale completion counts."""
    global _QUEUE_STATS_VERSION
    with DATA_CACHE_LOCK:
        _QUEUE_STATS_VERSION += 1


def _load_main_hierarchy_payload():
    """Cached parse of main_hierarchy.json, invalidated by the file's
    fingerprint (mtime + size). Only the JSON parse of the ~15,000-item
    hierarchy is cached here -- quantities are intentionally NOT part of
    this cache and must still be attached fresh by callers via
    _load_training_stock_qty_map(), since stock quantities update far more
    often (roughly every export cycle) than the hierarchy file itself
    (only on Full Refresh); caching quantities here would show stale
    numbers in Training Mode / Bulk Match between refreshes."""
    fingerprint = _file_fingerprint(MAIN_HIERARCHY_CACHE_JSON)
    if fingerprint is not None:
        with DATA_CACHE_LOCK:
            if HIERARCHY_JSON_CACHE["fingerprint"] == fingerprint:
                return HIERARCHY_JSON_CACHE["payload"]

    try:
        with open(MAIN_HIERARCHY_CACHE_JSON, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, list):
            payload = []
    except Exception:
        payload = []

    if payload and fingerprint is not None:
        with DATA_CACHE_LOCK:
            HIERARCHY_JSON_CACHE["fingerprint"] = fingerprint
            HIERARCHY_JSON_CACHE["payload"] = payload

    return payload


def _get_product_categories():
    """Group every stock item across all cars by (type, color), cached until
    main_hierarchy.json changes (mirrors MAIN_ROWS_CACHE's invalidation)."""
    fingerprint = _file_fingerprint(MAIN_HIERARCHY_CACHE_JSON)
    with DATA_CACHE_LOCK:
        if fingerprint is not None and PRODUCT_CATEGORY_CACHE["fingerprint"] == fingerprint:
            return PRODUCT_CATEGORY_CACHE["categories"]

    items = _load_training_hierarchy_items()
    counts = defaultdict(int)
    for item in items:
        type_label, colors = extract_type_and_color(item.get("stock_item_name", ""))
        if not type_label:
            continue
        color_key = "-".join(colors)
        counts[(type_label, color_key)] += 1

    categories = [
        {"type": type_label, "color": color_key, "count": count}
        for (type_label, color_key), count in counts.items()
    ]
    categories.sort(key=lambda entry: entry["count"], reverse=True)

    with DATA_CACHE_LOCK:
        PRODUCT_CATEGORY_CACHE["fingerprint"] = fingerprint
        PRODUCT_CATEGORY_CACHE["categories"] = categories
    return categories


def _all_stock_items():
    global STOCK_ITEMS_CACHE
    if STOCK_ITEMS_CACHE:
        return STOCK_ITEMS_CACHE

    items = []
    seen = set()
    for car_model, designs in CAR_DESIGN_MAP.items():
        for design in designs:
            stock_item = design.get("raw") or design.get("design")
            if not stock_item:
                continue
            normalized = _normalize_text(stock_item)
            if normalized in seen:
                continue
            seen.add(normalized)
            items.append({
                "car_model": car_model,
                "stock_item_name": stock_item,
                "qty": design.get("qty", 0),
            })
    STOCK_ITEMS_CACHE = items
    return STOCK_ITEMS_CACHE



# Display-order rank for each category (Part 5 of the design-list grouping
# spec). Categories are now admin-editable (System panel reordering, Part 6),
# so this is built fresh from the live `categories` table on every call
# rather than once at import time from a fixed tuple -- it's a small table,
# and _build_design_payload() below only calls this once per payload (not
# once per item), so there's no hot-path cost to staying live. Uncategorized
# items sort after every real category.
def _category_sort_rank_map():
    categories = db.get_all_categories()
    rank_map = {c["name"]: rank for rank, c in enumerate(categories)}
    return rank_map, len(categories)


def _build_design_payload(designs):
    stock_item_names = []
    seen = set()
    for item in designs or []:
        stock_item_name = item.get("design") or item.get("raw") or "Unknown"
        lookup_key = _normalize_lookup_key(stock_item_name)
        if lookup_key and lookup_key not in seen:
            seen.add(lookup_key)
            stock_item_names.append(stock_item_name)

    mapping_lookup = db.get_mappings_for_stock_items(stock_item_names)
    category_lookup = db.get_categories_for_stock_items(stock_item_names)
    payload = []
    for item in designs or []:
        stock_item_name = item.get("design") or item.get("raw") or "Unknown"
        lookup_key = _normalize_lookup_key(stock_item_name)
        mapping = mapping_lookup.get(lookup_key)
        enriched_item = dict(item)
        if mapping and mapping.get("image_id"):
            enriched_item.update({
                "mapped": True,
                "image_id": mapping["image_id"],
                "thumbnail_url": f"/get_image/{mapping['image_id']}",
                "confidence": mapping.get("confidence", 1.0),
            })
        else:
            enriched_item.update({
                "mapped": False,
                "image_id": None,
                "thumbnail_url": f"/get_stock_image?stock_item={quote(stock_item_name)}",
                "confidence": 0.0,
            })
        enriched_item["fix_url"] = f"/train?stock_item={quote(stock_item_name)}"
        # Assigned via /admin/assign_category (design_categories table) --
        # visible to both admin and customer views, only ever set server-side
        # through the admin-only route.
        enriched_item["category"] = category_lookup.get(lookup_key)
        payload.append(enriched_item)

    # Group by category in the admin-defined display order (Part 5/6), for
    # both admin and customer views alike since both go through this one
    # function. Sort key = (category rank, position in `designs`): within a
    # category group items keep the order `designs` already handed in (the
    # qty-scan/hierarchy order), now an explicit key instead of leaning on
    # sort stability. Designs with no category -- or a category name that is
    # no longer in the table -- share the last rank and keep that same order.
    # Sharing (see copySelectedImages()/the SHARE-ORDER block in index.html,
    # which reads cards in DOM/render order, not click order) names its files
    # by position in this order, so display, share and filenames all agree.
    rank_map, uncategorized_rank = _category_sort_rank_map()
    ranked = sorted(
        enumerate(payload),
        key=lambda pair: (rank_map.get(pair[1].get("category"), uncategorized_rank), pair[0]),
    )
    return [item for _position, item in ranked]


def _compute_car_completion_stats():
    """Per-car completion stats behind the Needs Category / Needs Image
    Matching dashboard queues -- one pass across the whole catalog rather
    than one hierarchy scan + one DB round-trip per car.

    total_items is qty-agnostic (every hierarchy child under the car, same
    scope as /api/get_all_items_for_car / get_stock_items_for_training_from_
    hierarchy()) and counts raw hierarchy entries, not deduplicated by name --
    matching how _build_design_payload() doesn't dedupe its output either, so
    a car's total_items here always equals the length of what that car's
    /api/get_all_items_for_car response would return.

    Cached under (hierarchy file fingerprint, _QUEUE_STATS_VERSION) -- see
    _invalidate_queue_stats_cache().
    """
    hierarchy_fingerprint = _file_fingerprint(MAIN_HIERARCHY_CACHE_JSON)
    cache_key = (hierarchy_fingerprint, _QUEUE_STATS_VERSION)

    with DATA_CACHE_LOCK:
        if QUEUE_STATS_CACHE["cache_key"] == cache_key:
            return QUEUE_STATS_CACHE["by_car"]

    items = _load_training_hierarchy_items()

    stock_names_by_car = {}
    unique_names_by_key = {}
    for item in items:
        car_model = str(item.get("car_model") or "").strip()
        stock_item_name = str(item.get("stock_item_name") or "").strip()
        if not car_model or not stock_item_name:
            continue
        stock_names_by_car.setdefault(car_model, []).append(stock_item_name)
        key = _normalize_lookup_key(stock_item_name)
        if key and key not in unique_names_by_key:
            unique_names_by_key[key] = stock_item_name

    # get_mappings_for_stock_items() scans the whole mappings table once and
    # filters in Python (no SQL IN-clause), so it's safe to call with every
    # distinct stock item name in the catalog in one shot.
    mapping_lookup = db.get_mappings_for_stock_items(list(unique_names_by_key.values()))

    # get_categories_for_stock_items() DOES use a SQL "IN (...)" clause, and
    # a full catalog's worth of distinct item names can run past SQLite's
    # bound-parameter limit in one call -- chunk it the same way
    # /api/search_all_stock_items caps its own result set, well under any
    # realistic SQLITE_MAX_VARIABLE_NUMBER.
    category_lookup = {}
    unique_names = list(unique_names_by_key.values())
    chunk_size = 500
    for start in range(0, len(unique_names), chunk_size):
        category_lookup.update(db.get_categories_for_stock_items(unique_names[start:start + chunk_size]))

    by_car = {}
    for car_model, stock_names in stock_names_by_car.items():
        total_items = len(stock_names)
        image_linked_count = 0
        category_set_count = 0
        fully_done_count = 0
        # Capped, in-scan-order lists of the actual item names still missing
        # a category / image -- the hybrid queue display's "specific item
        # names" (Part 3 of the queue restructure) reads straight off these
        # instead of a second pass or a separate endpoint. Capped at
        # collection time (QUEUE_ITEM_NAME_DISPLAY_CAP) since the queue only
        # ever shows a handful per car; the *count* of remaining items is
        # still the exact image_linked_count/category_set_count math below,
        # not len() of these lists.
        missing_category_items = []
        missing_image_items = []
        for stock_item_name in stock_names:
            key = _normalize_lookup_key(stock_item_name)
            has_image = bool(mapping_lookup.get(key, {}).get("image_id")) if key else False
            has_category = key in category_lookup if key else False
            if has_image:
                image_linked_count += 1
            elif len(missing_image_items) < QUEUE_ITEM_NAME_DISPLAY_CAP:
                missing_image_items.append(stock_item_name)
            if has_category:
                category_set_count += 1
            elif len(missing_category_items) < QUEUE_ITEM_NAME_DISPLAY_CAP:
                missing_category_items.append(stock_item_name)
            if has_image and has_category:
                fully_done_count += 1
        by_car[car_model] = {
            "car": car_model,
            "total_items": total_items,
            "image_linked_count": image_linked_count,
            "category_set_count": category_set_count,
            "fully_done_count": fully_done_count,
            "missing_category_items": missing_category_items,
            "missing_image_items": missing_image_items,
        }

    with DATA_CACHE_LOCK:
        QUEUE_STATS_CACHE["cache_key"] = cache_key
        QUEUE_STATS_CACHE["by_car"] = by_car

    return by_car


def _compute_category_completion_stats():
    """Category-completion stat for the Train Matches dashboard (Part 4 of
    the queue restructure) -- same Linked/Total/Remaining/Complete shape as
    db.get_mapping_stats(), but for categories instead of images. Sums
    _compute_car_completion_stats()'s per-car totals (the exact numbers
    already driving the queue tiers) rather than a separate query, so this
    can never disagree with what the queues show."""
    stats_by_car = _compute_car_completion_stats()
    total_items = sum(stats["total_items"] for stats in stats_by_car.values())
    categorized_items = sum(stats["category_set_count"] for stats in stats_by_car.values())
    percent = round((categorized_items / total_items) * 100, 2) if total_items else 0.0
    return {
        "total_items": total_items,
        "categorized_items": categorized_items,
        "remaining_items": max(total_items - categorized_items, 0),
        "percent_complete": percent,
    }


def _placeholder_response():
    return Response(PLACEHOLDER_SVG, mimetype="image/svg+xml")


def _resolve_car_model_hint(image_record):
    if not image_record:
        return None

    folder_name = image_record.get("car_folder") or ""
    folder_mapping = db.get_folder_car_model(folder_name)
    if folder_mapping:
        return folder_mapping.get("car_model_name")

    folder_norm = _normalize_text(folder_name)
    for car_model in CAR_GROUPS:
        car_norm = _normalize_text(car_model)
        if car_norm and (car_norm in folder_norm or folder_norm in car_norm):
            return car_model

    return None


def _load_training_stock_qty_map():
    json_file = ITEM_STOCK_CACHE_JSON
    if os.path.exists(json_file):
        try:
            with open(json_file, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
            qty_map = {}
            for row in payload if isinstance(payload, list) else []:
                item_name = str(row.get("item_name") or "").strip()
                try:
                    qty = int(row.get("qty") or 0)
                except (TypeError, ValueError):
                    continue
                if item_name and qty > 0:
                    qty_map[_normalize_text(item_name)] = qty
            if qty_map:
                with DATA_CACHE_LOCK:
                    STOCK_QTY_CACHE["fingerprint"] = _file_fingerprint(json_file)
                    STOCK_QTY_CACHE["qty_map"] = qty_map
                return qty_map
        except Exception:
            pass

    stock_file = get_latest_stock_file_path()
    fingerprint = _file_fingerprint(stock_file)
    if fingerprint is None:
        return {}

    with DATA_CACHE_LOCK:
        if STOCK_QTY_CACHE["fingerprint"] == fingerprint:
            return STOCK_QTY_CACHE["qty_map"]

    qty_map = {}
    try:
        from utils.excel_helpers import load_excel_rows  # lazy -- see the import site's comment
        rows = load_excel_rows(stock_file, usecols=[0, 1], min_row=2)
        for row in rows:
            item_name = str(row[0]).strip() if row and row[0] not in (None, "") else ""
            qty_val = row[1] if len(row) > 1 else None
            if not item_name or qty_val in (None, ""):
                continue
            try:
                qty = int(float(qty_val))
            except (ValueError, TypeError):
                continue
            if qty <= 0:
                continue
            qty_map[_normalize_text(item_name)] = qty
    except Exception:
        qty_map = {}

    with DATA_CACHE_LOCK:
        STOCK_QTY_CACHE["fingerprint"] = fingerprint
        STOCK_QTY_CACHE["qty_map"] = qty_map
    return qty_map


def _load_training_hierarchy_items():
    qty_map = _load_training_stock_qty_map()
    items = []

    if os.path.exists(MAIN_HIERARCHY_CACHE_JSON):
        try:
            payload = _load_main_hierarchy_payload()
            for entry in payload:
                parent_name = str(entry.get("parent") or "").strip()
                children = entry.get("children", [])
                if not parent_name or not isinstance(children, list):
                    continue
                for child in children:
                    item_name = str(child.get("item_name") or "").strip()
                    if not item_name:
                        continue
                    items.append({
                        "car_model": parent_name,
                        "stock_item_name": item_name,
                        "qty": qty_map.get(_normalize_text(item_name), 0),
                    })
            if items:
                return items
        except Exception:
            pass

    main_file = get_main_file_path()
    if not os.path.exists(main_file):
        return []

    parent_names = {
        _normalize_text(name)
        for name in _load_car_groups_from_cache_or_excel()
        if str(name).strip()
    }
    ignored_labels = {"PARTICULARS", "STOCK SUMMARY", "CLOSING BALANCE", "QUANTITY", ""}
    current_parent = None

    try:
        from utils.excel_helpers import load_excel_rows  # lazy -- see the import site's comment
        rows = load_excel_rows(main_file, usecols=[0, 1], min_row=1)
    except Exception:
        return []

    for row in rows:
        item_name = str(row[0]).strip() if row and row[0] not in (None, "") else ""
        if not item_name:
            continue

        item_upper = _normalize_text(item_name)
        if item_upper in ignored_labels:
            continue

        if item_upper in parent_names:
            current_parent = item_name
            continue

        if current_parent is not None:
            items.append({
                "car_model": current_parent,
                "stock_item_name": item_name,
                "qty": qty_map.get(item_upper, 0),
            })

    return items


def get_stock_items_for_training_from_hierarchy(car_full_name):
    if not os.path.exists(MAIN_HIERARCHY_CACHE_JSON):
        return None

    try:
        payload = _load_main_hierarchy_payload()
    except Exception:
        return None

    car_upper = _normalize_text(car_full_name)
    qty_map = _load_training_stock_qty_map()
    for entry in payload:
        parent_name = str(entry.get("parent") or "").strip()
        if _normalize_text(parent_name) != car_upper:
            continue

        children = entry.get("children", [])
        if not isinstance(children, list):
            children = []

        return [
            {
                "car_model": parent_name,
                "stock_item_name": item_name,
                "qty": qty_map.get(_normalize_text(item_name), 0),
            }
            for child in children
            for item_name in [str(child.get("item_name") or "").strip()]
            if item_name
        ]

    return None


def get_stock_items_for_training(car_full_name):
    base_name = extract_car_base_name(car_full_name)
    base_norm = _normalize_text(base_name)
    full_norm = _normalize_text(car_full_name)
    exact_car_norm = _normalize_text(car_full_name)

    items = _load_training_hierarchy_items()
    if not base_norm:
        return items

    exact_items = [
        item for item in items
        if _normalize_text(item.get("car_model")) == exact_car_norm
    ]
    if exact_items:
        return sorted(exact_items, key=lambda item: _normalize_text(item.get("stock_item_name")))

    year_tokens = set(re.findall(r"\b(19\d{2}|20\d{2})\b", full_norm))
    short_year_tokens = {token[-2:] for token in year_tokens}
    variant_tokens = set(re.findall(r"\(([^)]+)\)", full_norm))

    variant_identifiers = set()
    for token in variant_tokens:
        for piece in re.split(r"[^A-Z0-9]+", token):
            piece = piece.strip()
            if not piece or len(piece) < 2:
                continue
            variant_identifiers.add(piece)

    specific_identifiers = set(year_tokens) | short_year_tokens | variant_identifiers

    scored = []
    seen = set()
    for item in items:
        car_model_norm = _normalize_text(item.get("car_model"))
        stock_item_norm = _normalize_text(item.get("stock_item_name"))

        if base_norm not in car_model_norm and base_norm not in stock_item_norm:
            continue

        key = (car_model_norm, stock_item_norm)
        if key in seen:
            continue
        seen.add(key)

        if specific_identifiers:
            matched_identifiers = [token for token in specific_identifiers if token in stock_item_norm]
            if not matched_identifiers:
                continue
            score = len(matched_identifiers)
        else:
            score = 1

        scored.append((score, item))

    if scored:
        scored.sort(key=lambda pair: (-pair[0], _normalize_text(pair[1].get("stock_item_name"))))
        return [pair[1] for pair in scored]

    fallback = []
    fallback_token = next((token for token in base_norm.split() if len(token) > 2), "")
    if not fallback_token:
        return fallback

    for item in items:
        car_model_norm = _normalize_text(item.get("car_model"))
        stock_item_norm = _normalize_text(item.get("stock_item_name"))
        if fallback_token in car_model_norm or fallback_token in stock_item_norm:
            fallback.append(item)

    return fallback


def _check_login_rate_limit(username):
    now = time.time()
    key = str(username or "").strip().lower()
    window_seconds = 300
    max_attempts = 10
    if len(LOGIN_ATTEMPTS) > 500:
        for existing_key in list(LOGIN_ATTEMPTS.keys()):
            existing_attempts = [ts for ts in LOGIN_ATTEMPTS.get(existing_key, []) if now - ts < window_seconds]
            LOGIN_ATTEMPTS[existing_key] = existing_attempts
            if not existing_attempts:
                del LOGIN_ATTEMPTS[existing_key]

    attempts = LOGIN_ATTEMPTS.get(key, [])
    attempts = [ts for ts in attempts if now - ts < window_seconds]
    LOGIN_ATTEMPTS[key] = attempts
    if not attempts:
        del LOGIN_ATTEMPTS[key]
    if len(attempts) >= max_attempts:
        return False
    attempts.append(now)
    LOGIN_ATTEMPTS[key] = attempts
    return True


def _post_tally_with_retry(xml_req):
    response = fetch_from_tally_with_retry(
        TALLY_HTTP_SESSION,
        TALLY_URL,
        xml_req,
        timeout=TALLY_TIMEOUT,
        max_retries=TALLY_RETRY_ATTEMPTS,
        logger=logger,
    )
    return response.text


def _classify_tally_exception(exc):
    message = str(exc or "").lower()
    if isinstance(exc, requests.Timeout) or "timed out" in message:
        return "TALLY_TIMEOUT"
    if isinstance(exc, requests.ConnectionError) or "connection refused" in message or "failed to establish a new connection" in message or "max retries exceeded" in message:
        return "TALLY_UNREACHABLE"
    return "TALLY_ERROR"


def _tally_connection_error_note(exc):
    """Short note to append to a Tally request failure if it looks like a
    connection/timeout error AND multiple Tally windows are currently open;
    "" otherwise.

    Investigated on a real machine (two live tally.exe processes, one
    genuinely listening on port 9000 per netstat, one an inert duplicate
    window): 10/10 real requests succeeded identically with both open, so a
    second Tally.exe isn't actually interfering with anything -- it's only
    worth mentioning as a *possible* explanation once a request has already
    failed for a connection-shaped reason, not treated as a guaranteed cause
    to pre-emptively block on. Non-connection errors (bad XML, no rows
    parsed, etc.) get nothing appended -- a second Tally window had nothing
    to do with those.
    """
    if _classify_tally_exception(exc) not in ("TALLY_TIMEOUT", "TALLY_UNREACHABLE"):
        return ""
    instance_count = _check_multiple_tally_instances()
    if instance_count <= 1:
        return ""
    # Deliberately contains "multiple tally" -- templates/index.html's
    # classifyRefreshIssueBucket() keys its own (unchanged) stale-data
    # banner/hint off that exact substring in status.message/raw_error.
    return f" (Note: multiple Tally windows are open — {instance_count} running; closing the extra one may help.)"


def _raise_with_tally_instance_note(exc):
    """Re-raise exc, appending _tally_connection_error_note()'s context to
    its message when applicable, while preserving its original type so
    downstream isinstance-based classification (_classify_tally_exception)
    still works exactly as before."""
    note = _tally_connection_error_note(exc)
    if not note:
        raise exc
    try:
        raise type(exc)(f"{exc}{note}") from exc
    except TypeError:
        raise Exception(f"{exc}{note}") from exc


def get_main_file_path():
    for path in MAIN_FILE_CANDIDATES:
        if os.path.exists(path):
            return path
    return MAIN_FILE_CANDIDATES[0]


def get_latest_stock_file_path():
    candidates = [
        ITEM_STOCK_FILE_AUTO,
        ITEM_STOCK_FILE_XLSX,
        ITEM_STOCK_FILE,
    ]
    candidates.extend(glob.glob(os.path.join(BASE_DIR, "data", "item stock list.auto.*.xlsx")))
    existing = [
        path for path in candidates
        if os.path.exists(path)
        and not str(path).lower().endswith(".tmp.xlsx")
    ]
    if not existing:
        return None
    return max(existing, key=lambda path: os.path.getmtime(path))


def _scan_images_on_startup():
    try:
        if not app.config["INITIAL_IMAGE_SCAN"]:
            logger.info("Initial image scan disabled by INITIAL_IMAGE_SCAN")
            return
        if not os.path.exists(IMAGE_SCAN_ROOT):
            return
        result = image_scanner.scan_ss_image_folder(IMAGE_SCAN_ROOT)
        print(f"scanned image folder: {result['total_images']} images from {result['total_folders']} folders")
    except Exception as exc:
        print("warning: initial image scan skipped:", exc)


_RESOURCE_PROCESS = psutil.Process(os.getpid())


def get_resource_usage():
    """RSS + open-file-descriptor count for THIS process, added after a
    production OOM/fd-exhaustion investigation (10 OOM kills + a waitress
    "filedescriptor out of range in select()" crash on a 512Mi Render
    instance, ~38 minutes apart, with the leak reproducing even with zero
    external HTTP traffic). Every candidate cause tested during that
    investigation came back flat on the available (Windows) test rig, so
    this is deliberately left running permanently in production rather than
    only during a one-off test -- the next occurrence gets an actual
    RSS/open-file trend in app.log leading up to the crash, not just the
    crash itself.

    num_fds() is POSIX-only (what Render's Linux containers actually run,
    and what the reported crash's "select()" fd ceiling is about);
    num_handles() is the Windows equivalent used only for local dev, and
    counts a broader set of OS handles, not just files/sockets, so the two
    numbers are not directly comparable -- only the trend on a given
    platform matters."""
    try:
        rss_mb = _RESOURCE_PROCESS.memory_info().rss / 1024 / 1024
    except Exception:
        rss_mb = None
    open_fds = None
    fd_label = "open files"
    try:
        if hasattr(_RESOURCE_PROCESS, "num_fds"):
            open_fds = _RESOURCE_PROCESS.num_fds()
            fd_label = "open file descriptors"
        else:
            open_fds = _RESOURCE_PROCESS.num_handles()
            fd_label = "open handles (Windows)"
    except Exception:
        pass
    return {
        "rss_mb": round(rss_mb, 1) if rss_mb is not None else None,
        "memory_limit_mb": Config.MEMORY_LIMIT_MB,
        "open_fds": open_fds,
        "fd_label": fd_label,
    }


def _classify_fd_target(target):
    """Category for one /proc/self/fd readlink target -- by TYPE and file
    extension only, so no path or filename can ever reach the log."""
    if target.startswith("socket:"):
        return "sockets"
    if target.endswith(" (deleted)"):
        target = target[:-len(" (deleted)")]
    lowered = target.lower()
    if lowered.endswith((".db", ".db-wal", ".db-shm", ".db-journal", ".sqlite", ".sqlite3")):
        return "database"
    if lowered.endswith(".json") or lowered.endswith(".json.tmp"):
        return "json"
    if lowered.endswith(".log") or ".log." in lowered.rsplit("/", 1)[-1]:
        return "log"
    return "other"  # other regular files, pipes, anon inodes (epoll etc.)


def _fd_breakdown(fd_dir="/proc/self/fd"):
    """{"sockets", "database", "json", "log", "other"} counts of this
    process's open descriptors, or None where /proc isn't available (Windows)
    or anything goes wrong. Diagnostic only. os.scandir is used as a context
    manager so the directory descriptor it opens is always closed, and the
    scan's own descriptor (it shows up in its own listing) is not counted."""
    try:
        if not os.path.isdir(fd_dir):
            return None
        counts = {"sockets": 0, "database": 0, "json": 0, "log": 0, "other": 0}
        own = f"/proc/{os.getpid()}/fd"
        with os.scandir(fd_dir) as entries:
            for entry in entries:
                try:
                    target = os.readlink(entry.path)
                except OSError:
                    continue  # closed between listing and readlink
                if target in (own, "/proc/self/fd"):
                    continue
                counts[_classify_fd_target(target)] += 1
        return counts
    except Exception:
        return None


_resource_log_timer = None


def start_resource_monitor():
    """Self-rescheduling threading.Timer (same pattern as
    schedule_item_export()/cloud_backup.schedule()) that logs RSS and open-
    fd count to app.log every RESOURCE_LOG_INTERVAL_SECONDS, unconditionally
    -- unlike the Tally export timer, this has nothing to do with
    DISABLE_TALLY_SCHEDULING and should run the same way in cloud mode and
    on the office PC."""
    global _resource_log_timer

    def _job():
        global _resource_log_timer
        try:
            usage = get_resource_usage()
            breakdown = _fd_breakdown()
            logger.info(
                "Resource usage: RSS=%s MB (limit %s MB), %s=%s%s",
                usage["rss_mb"], usage["memory_limit_mb"], usage["fd_label"], usage["open_fds"],
                (" [" + ", ".join(f"{k}={v}" for k, v in breakdown.items()) + "]") if breakdown else "",
            )
        except Exception:
            logger.exception("Resource monitor logging failed")
        # Piggybacks on this existing timer (no extra thread); self-limits to
        # once a day. Defined later in the module, resolved at call time.
        try:
            _maybe_update_activity_summaries()
        except Exception:
            logger.exception("activity summaries failed")
        _resource_log_timer = threading.Timer(Config.RESOURCE_LOG_INTERVAL_SECONDS, _job)
        _resource_log_timer.daemon = True
        _resource_log_timer.start()

    _resource_log_timer = threading.Timer(Config.RESOURCE_LOG_INTERVAL_SECONDS, _job)
    _resource_log_timer.daemon = True
    _resource_log_timer.start()


STARTUP_TASKS_STARTED = False

def start_background_startup_tasks():
    global STARTUP_TASKS_STARTED
    if STARTUP_TASKS_STARTED:
        return
    STARTUP_TASKS_STARTED = True

    def _startup_routine():
        try:
            main_file = get_main_file_path()
            if os.path.exists(main_file):
                print("Starting background data load...")
                load_data(refresh_first=False)
            else:
                logger.warning("Skipping background data load because main hierarchy file is missing")
        except Exception:
            logger.exception("Background data load failed")

        try:
            _scan_images_on_startup()
        except Exception:
            logger.exception("Background image scan failed")

        if item_export_enabled and not Config.DISABLE_TALLY_SCHEDULING:
            schedule_item_export(initial_delay=10)

        # initial_delay=120 only matters for the legacy CLOUD_BACKUP_INTERVAL
        # fallback path (used if CLOUD_BACKUP_DAILY_TIME is unset/invalid) --
        # the normal fixed-daily-IST-slot path (see cloud_backup.schedule())
        # ignores it entirely and never runs at startup, only ever schedules
        # the next slot (or, rarely, a one-time catch-up run). No-ops
        # cleanly if GDRIVE_* env vars aren't set (see
        # cloud_backup.is_configured()). Unaffected by
        # DISABLE_TALLY_SCHEDULING -- this backs up local files to Drive, it
        # never touches Tally.
        cloud_backup.schedule(initial_delay=120)

        # Unconditional, same as cloud_backup.schedule() above -- RSS/fd
        # trend logging is equally relevant on the office PC and in cloud
        # mode, and has nothing to do with Tally.
        start_resource_monitor()

    thread = threading.Thread(target=_startup_routine, daemon=True)
    thread.start()

    def _startup_full_refresh():
        time.sleep(45)  # give Tally and the app time to be ready
        if FULL_REFRESH_LOCK.acquire(blocking=False):
            try:
                logger.info("Running automatic full refresh on startup")
                run_full_refresh_job()
            finally:
                FULL_REFRESH_LOCK.release()
        else:
            logger.info("Skipping startup full refresh — already running")

    if Config.DISABLE_TALLY_SCHEDULING:
        logger.info(
            "DISABLE_TALLY_SCHEDULING is set -- skipping startup full refresh and all "
            "Tally scheduling (this instance receives data pushed from the office PC instead)"
        )
    else:
        threading.Thread(target=_startup_full_refresh, daemon=True).start()


CLOUD_MODE_REFRESH_MESSAGE = (
    "This instance receives data from the office system automatically — "
    "manual Tally refresh isn't available here."
)

# Every "formatted" timestamp string below is built from datetime.now(),
# which is naive (no tzinfo) and simply reads whatever clock the OS the
# process is running on is set to. That used to be the office Windows PC,
# whose clock was set to IST, so the displayed dd/mm/yyyy HH:MM:SS text
# happened to already be IST. Since moving to Render, this same call reads
# the container's clock instead, which runs in UTC -- so the exact same
# code started silently displaying UTC time to users who all expect IST.
# _format_ist() converts only for display; every "timestamp"/isoformat()
# value used for storage or for freshness comparisons is left untouched,
# and is still the naive UTC-in-production value it always was.
IST_OFFSET = timedelta(hours=5, minutes=30)


def _format_ist(dt):
    """Render a naive, UTC-valued datetime as an explicit IST display string."""
    if dt is None:
        return None
    return (dt + IST_OFFSET).strftime("%d/%m/%Y %H:%M:%S") + " IST"


def _refresh_stock_data():
    global last_refresh_status
    if Config.DISABLE_TALLY_SCHEDULING:
        now = datetime.now()
        return {
            "ok": False,
            "cloud_mode": True,
            "tally_online": None,
            "status": "cloud_mode_disabled",
            "message": CLOUD_MODE_REFRESH_MESSAGE,
            "timestamp": now.isoformat(),
            "formatted": _format_ist(now),
        }
    if FULL_REFRESH_LOCK.locked():
        now = datetime.now()
        return {
            "ok": False,
            "busy": True,
            "tally_online": None,
            "status": "full_refresh_in_progress",
            "message": "Full refresh is in progress. Please wait.",
            "timestamp": now.isoformat(),
            "formatted": _format_ist(now),
        }
    try:
        export_result = fetch_item_stock_flat()
        load_data()
        msg = "Stock updated successfully"
        if export_result and export_result.get("warning"):
            msg = f"{msg} ({export_result.get('warning')})"
        now = datetime.now()
        last_refresh_status = {
            "success": True,
            "message": msg,
            "timestamp": now.isoformat(),
        }
        timestamp_iso = now.isoformat()
        return {
            "ok": True,
            "tally_online": True,
            "status": "stock updated",
            "message": msg,
            "file": export_result.get("file") if export_result else None,
            "warning": export_result.get("warning") if export_result else None,
            "timestamp": timestamp_iso,
            "formatted": _format_ist(now),
        }
    except Exception as exc:
        raw_error = str(exc)
        error_code = _classify_tally_exception(exc)
        if raw_error == MULTIPLE_TALLY_MESSAGE:
            fallback_message = raw_error
        elif error_code == "TALLY_UNREACHABLE":
            fallback_message = f"Tally unreachable at {TALLY_URL}; using the last saved upload. ({raw_error})"
        elif error_code == "TALLY_TIMEOUT":
            fallback_message = f"Tally request timed out; using the last saved upload. ({raw_error})"
        else:
            fallback_message = f"Tally error; using the last saved upload. ({raw_error})"

        now = datetime.now()
        last_refresh_status = {
            "success": False,
            "message": fallback_message,
            "timestamp": now.isoformat(),
            "error_code": error_code,
            "raw_error": raw_error,
        }
        timestamp_iso = now.isoformat()
        return {
            "ok": True,
            "tally_online": False,
            "status": "using_last_saved_upload",
            "message": fallback_message,
            "error_code": error_code,
            "raw_error": raw_error,
            "file": get_latest_stock_file_path(),
            "warning": fallback_message,
            "timestamp": timestamp_iso,
            "formatted": _format_ist(now),
                }

# ---------- Tally export logic ----------

def _save_item_stock_data(deduped):
    """Writes item stock rows to the same JSON cache + background xlsx
    export fetch_item_stock_flat() already produces from a live Tally
    fetch. Extracted so the cloud intake endpoint (Part 2) can write
    pushed data through the identical path instead of duplicating it."""
    try:
        # This file is rewritten every ITEM_EXPORT_INTERVAL (3 min by
        # default) and is also what cloud_backup.py streams to Drive in the
        # background -- _atomic_json_write() keeps a concurrent read from
        # ever seeing a torn/empty file.
        _atomic_json_write(ITEM_STOCK_CACHE_JSON, deduped)
    except Exception:
        logger.exception("Could not save the item stock list")
        raise

    # Cloud mode is JSON-only (see the module docstring / the memory-diet
    # investigation this was added for): nothing on a cloud instance ever
    # reads this .xlsx back (get_stock_items_for_training_from_hierarchy()
    # and friends all try the JSON cache first and only fall back to
    # load_excel_rows() if that's missing/empty -- which it never is once
    # the feeder has pushed data), so writing it is pure waste, and this is
    # also what makes it safe to lazy-import openpyxl (see its import
    # site) -- if this thread never starts, that import never fires.
    if not Config.DISABLE_TALLY_SCHEDULING:
        threading.Thread(target=_write_stock_excel, args=(deduped,), daemon=True).start()


last_item_export_unmatched = frozenset()


def fetch_item_stock_flat():
    """Export item stock from Tally and save as clean Excel.

    Uses a single TDL collection walk over StockItem masters (NAME +
    CLOSINGBALANCE). This replaced a three-request approach whose
    detailed+exploded Stock Summary made Tally render its entire stock
    tree on every cycle (~15-20s of engine work on production data,
    measured via the System panel's Tally Performance Test), visibly
    stalling Tally Prime. A collection returns only items -- never
    group rows -- so the old group-name filtering requests are
    unnecessary. Output format is unchanged.
    """
    def _norm(text: str) -> str:
        return re.sub(r"\s+", " ", str(text or "").strip()).upper()

    def _fetch_item_rows():
        xml_req = '''<ENVELOPE>
    <HEADER>
        <VERSION>1</VERSION>
        <TALLYREQUEST>Export Data</TALLYREQUEST>
        <TYPE>Collection</TYPE>
        <ID>Item Names With Closing</ID>
    </HEADER>
    <BODY>
        <DESC>
            <STATICVARIABLES>
                <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
            </STATICVARIABLES>
            <TDL>
                <TDLMESSAGE>
                    <COLLECTION NAME="Item Names With Closing" ISMODIFY="No">
                        <TYPE>StockItem</TYPE>
                        <FETCH>NAME, CLOSINGBALANCE</FETCH>
                    </COLLECTION>
                </TDLMESSAGE>
            </TDL>
        </DESC>
    </BODY>
</ENVELOPE>'''.strip()

        text = _post_tally_with_retry(xml_req)
        if "<LINEERROR>" in text or "<RESPONSE>Error" in text or "Unknown Request" in text:
            raise Exception(f"Tally returned error for item stock collection: {text[:300]}")

        text = _sanitize_tally_xml(text)
        root = ET.fromstring(text)
        parsed_rows = []
        for item_node in root.findall('.//COLLECTION/STOCKITEM'):
            raw_name = item_node.attrib.get('NAME', '').strip()
            if not raw_name:
                name_node = item_node.find('.//NAME')
                raw_name = name_node.text.strip() if (name_node is not None and name_node.text) else ''
            bal_node = item_node.find('.//CLOSINGBALANCE')
            qty_text = bal_node.text if (bal_node is not None and bal_node.text) else "0"
            match = re.search(r"-?\d+", qty_text)
            qty = int(match.group()) if match else 0
            if raw_name and qty > 0:
                parsed_rows.append({"item_name": raw_name, "qty": qty})
        return parsed_rows

    def _load_main_name_set():
        main_file = get_main_file_path()
        if not os.path.exists(main_file):
            return set()

        try:
            from utils.excel_helpers import load_excel_column  # lazy -- see the import site's comment
            values = load_excel_column(main_file, col_index=0, min_row=1)
        except Exception:
            logger.warning("Could not read the item names in %s; this stock export is not filtered by them",
                           os.path.relpath(main_file, BASE_DIR), exc_info=True)
            return set()

        names = set()
        for raw in values:
            normalized = _norm(raw)
            if normalized and normalized not in {"PARTICULARS", "STOCK SUMMARY", "CLOSING BALANCE", "QUANTITY"}:
                names.add(normalized)
        return names

    print("requesting flat item stock list from Tally...")
    try:
        export_started = time.perf_counter()
        rows = _fetch_item_rows()
        main_name_set = _load_main_name_set()

        # Optional strict alignment with main hierarchy names, when available.
        unmatched = set()
        if main_name_set:
            aligned_rows = [r for r in rows if _norm(r["item_name"]) in main_name_set]
            if aligned_rows:
                unmatched = {_norm(r["item_name"]) for r in rows} - main_name_set
                rows = aligned_rows
        # Read-only note for feeder.py: in-stock items Tally has that the hierarchy
        # does not (they are dropped just above, so they never reach the cloud).
        global last_item_export_unmatched
        last_item_export_unmatched = frozenset(unmatched)

        if not rows:
            raise Exception("No stock rows parsed from Tally item collection")

        seen = {}
        for r in rows:
            seen[r["item_name"]] = r
        deduped = list(seen.values())

        _save_item_stock_data(deduped)
        logger.info(
            "Item stock export completed in %.1fs across 1 Tally request (%d items)",
            time.perf_counter() - export_started, len(deduped),
        )
        return {"rows": len(deduped), "file": ITEM_STOCK_FILE_AUTO, "warning": None}
    except Exception as exc:
        print(f"item stock export failed: {str(exc)}")
        _raise_with_tally_instance_note(exc)


def fetch_car_master_from_tally():
    def _norm(text: str) -> str:
        return re.sub(r"\s+", " ", str(text or "").strip()).upper()

    xml_req = '''<ENVELOPE>
  <HEADER>
    <VERSION>1</VERSION>
    <TALLYREQUEST>Export Data</TALLYREQUEST>
    <TYPE>Collection</TYPE>
    <ID>List of Stock Groups</ID>
  </HEADER>
  <BODY>
    <DESC>
      <STATICVARIABLES>
        <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
      </STATICVARIABLES>
    </DESC>
  </BODY>
</ENVELOPE>'''.strip()

    try:
        text = _post_tally_with_retry(xml_req)
    except Exception as exc:
        _raise_with_tally_instance_note(exc)

    if "<LINEERROR>" in text or "Unknown Request" in text:
        raise Exception(f"Tally returned error for stock group collection: {text[:300]}")

    text = _sanitize_tally_xml(text)
    root = ET.fromstring(text)
    car_names = set()
    for item_node in root.findall('.//COLLECTION/STOCKGROUP'):
        raw_name = item_node.attrib.get('NAME', '')
        if not raw_name:
            name_node = item_node.find('.//NAME')
            raw_name = name_node.text if (name_node is not None and name_node.text) else ''
        norm_name = _norm(raw_name)
        if norm_name:
            car_names.add(norm_name)

    return sorted(car_names)


def _car_names_with_real_children():
    """Return the set of normalized car/parent names that have at least one
    real child entry in main_hierarchy.json, or None if that file is
    missing/unreadable/empty (in which case callers should skip filtering
    rather than risk emptying the whole dropdown).

    A car can appear in car_master.json's raw Tally Stock Group list (e.g.
    fetched before a car was deleted from Tally, or simply outside the
    hierarchy fetch for some other reason) while having no corresponding
    entry here at all -- that car has zero real designs and must not show
    in the dropdown. This is distinct from a car that DOES have real
    children here but where every child currently has zero stock (e.g.
    "ALCAZAR 8 ARMS 2024**** N1") -- that case must still show, so the
    check below only requires a non-empty children list, not any qty > 0.
    """
    if not os.path.exists(MAIN_HIERARCHY_CACHE_JSON):
        return None
    try:
        with open(MAIN_HIERARCHY_CACHE_JSON, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except Exception:
        return None
    if not isinstance(payload, list):
        return None

    names = set()
    for entry in payload:
        parent_name = str(entry.get("parent") or "").strip()
        children = entry.get("children")
        if parent_name and isinstance(children, list) and children:
            names.add(normalize_text(parent_name))
    return names or None


def _load_car_groups_from_cache_or_excel():
    car_groups = []

    if os.path.exists(CAR_MASTER_CACHE_JSON):
        try:
            with open(CAR_MASTER_CACHE_JSON, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
            if isinstance(payload, list):
                car_groups = [str(value).strip() for value in payload if str(value).strip()]
        except Exception:
            car_groups = []

    if not car_groups:
        try:
            from utils.excel_helpers import load_excel_column  # lazy -- see the import site's comment
            values = load_excel_column(CAR_FILE, col_index=0, min_row=1)
            car_groups = [str(value).strip() for value in values if str(value).strip()]
        except Exception as exc:
            raise Exception(f"Failed to load car master list: {exc}")

    # ============================================================
    # !! CRITICAL - CAR MODEL RANGE FILTER - READ THIS FIRST !!
    # ============================================================
    # The list of car models loaded from Tally is trimmed to only
    # the range between start_marker and end_marker below.
    #
    # start_marker = "ACCESSORIES"
    # end_marker   = "ZS - EV FOOT MAT"
    #
    # IF THE CAR DROPDOWN IS MISSING MODELS OR SHOWING WRONG CARS:
    #   1. Open Tally Prime
    #   2. Check the Stock Groups list
    #   3. Confirm these two group names still exist exactly as written
    #   4. If either name changed, update start_marker and end_marker here
    #   5. Then run a Full Refresh from the admin UI
    #
    # IF THIS FILTER IS REMOVED, ALL TALLY STOCK GROUPS WILL APPEAR
    # IN THE DROPDOWN INCLUDING INTERNAL/ACCOUNTING GROUPS.
    # ============================================================
    start_marker = "ACCESSORIES"
    end_marker = "ZS - EV FOOT MAT"
    if start_marker in car_groups and end_marker in car_groups:
        start_idx = car_groups.index(start_marker)
        end_idx = car_groups.index(end_marker)
        if start_idx <= end_idx:
            car_groups = car_groups[start_idx : end_idx + 1]
        else:
            car_groups = car_groups[end_idx : start_idx + 1]

    return car_groups


# ---------------------------------------------------------------------------
# Data version -- lets an open page notice that what it shows has changed.
#
# data_version = hash(content of the three feeder cache files, database
# dealer-signature). Both halves are derived from STORED CONTENT, so the
# value is identical after a restart and an identical feeder re-push (same
# bytes written again) leaves it unchanged. It deliberately does not look at
# FEEDER_LAST_SEEN_AT, file mtimes, or the user/activity tables.
# admin_version is separate: the accounts signature alone (id, username,
# role, active flag -- never last_login/last_active), for the admin-only
# Manage Accounts page. Recomputed lazily, only after one of the inputs
# was written -- polling itself does no file or DB work.
# ---------------------------------------------------------------------------
_VERSION_LOCK = threading.Lock()
_INTAKE_APPLY_LOCK = threading.Lock()
_INTAKE_LOCK_TIMEOUT_SECONDS = 30
_FEEDER_CONTENT_PATHS = None  # set on first use (constants above are final by then)
_feeder_dirty = True
_feeder_hold = False  # True while an intake push is mid-write (3 files)
_feeder_fingerprint = ""


def _feeder_content_paths():
    global _FEEDER_CONTENT_PATHS
    if _FEEDER_CONTENT_PATHS is None:
        _FEEDER_CONTENT_PATHS = tuple(
            os.path.abspath(p)
            for p in (CAR_MASTER_CACHE_JSON, MAIN_HIERARCHY_CACHE_JSON, ITEM_STOCK_CACHE_JSON)
        )
    return _FEEDER_CONTENT_PATHS


def _note_json_written(path):
    global _feeder_dirty
    if os.path.abspath(path) in _feeder_content_paths():
        _feeder_dirty = True


def _normalize_feeder_payload(path, payload):
    """In place (the parsed copy is ours alone, so no second copy is made):
    whole-number floats become ints, and the order of item_stock rows / of
    children within a parent is made canonical -- Tally's collection order
    isn't a stock change, so the same Tally data must always hash the same.
    Parent (car) order is kept: car_master is already sorted by the feeder
    and a changed car list is a real change."""
    def fix_floats(rows):
        stack = [rows]
        while stack:
            node = stack.pop()
            items = node.items() if isinstance(node, dict) else enumerate(node)
            for key, value in list(items):
                if isinstance(value, float) and value.is_integer():
                    node[key] = int(value)
                elif isinstance(value, (dict, list)):
                    stack.append(value)

    def row_key(row):
        if isinstance(row, dict):
            return (str(row.get("item_name", "")), str(row.get("qty", "")), str(sorted(row)))
        return (str(row), "", "")

    if isinstance(payload, (dict, list)):
        fix_floats(payload)
    resolved = os.path.abspath(path)
    if resolved == os.path.abspath(ITEM_STOCK_CACHE_JSON) and isinstance(payload, list):
        payload.sort(key=row_key)
    elif resolved == os.path.abspath(MAIN_HIERARCHY_CACHE_JSON) and isinstance(payload, list):
        for entry in payload:
            if isinstance(entry, dict) and isinstance(entry.get("children"), list):
                entry["children"].sort(key=row_key)
    return payload


# path -> (sha256 of the raw file bytes, digest of its canonical content)
_feeder_file_state = {}


def _raw_file_hash(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _canonical_file_digest(path):
    """Hex digest of a file's canonical content. Streams the raw bytes first;
    if they match what was hashed last time the cached canonical digest is
    reused and NOTHING is parsed. Only changed bytes are parsed, and the
    canonical text is fed to the hash in chunks (never built as one string)."""
    try:
        raw = _raw_file_hash(path)
        cached = _feeder_file_state.get(path)
        if cached and cached[0] == raw:
            return cached[1]
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        payload = _normalize_feeder_payload(path, payload)
        digest = hashlib.sha256()
        encoder = json.JSONEncoder(sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        for piece in encoder.iterencode(payload):
            digest.update(piece.encode("utf-8"))
        del payload
        _feeder_file_state[path] = (raw, digest.hexdigest())
        return _feeder_file_state[path][1]
    except (OSError, ValueError):
        _feeder_file_state.pop(path, None)
        return "-"


def _compute_feeder_fingerprint():
    digest = hashlib.sha1()
    for path in _feeder_content_paths():
        digest.update(_canonical_file_digest(path).encode("ascii"))
        digest.update(b"|")
    return digest.hexdigest()


def compute_app_build_id(environ=None, root=None):
    """ONE stable id per deployed CODE (never per restart, never per data).

    Open pages compare it with the id embedded when they were served (see static/data_sync.js) to notice
    that the app was updated while the tab stayed open. On Render it is the deployed git commit
    (RENDER_GIT_COMMIT). Anywhere else it is a hash of the templates/ and static/ files (path + content,
    line endings normalised), so the same checkout always gives the same id. Neither reads data/."""
    environ = os.environ if environ is None else environ
    commit = (environ.get("RENDER_GIT_COMMIT") or "").strip()
    if commit:
        return commit[:12]
    root = root or os.path.dirname(os.path.abspath(__file__))
    digest = hashlib.sha1()
    for folder in ("templates", "static"):
        base = os.path.join(root, folder)
        for current, dirs, files in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d != "__pycache__")
            for name in sorted(files):
                path = os.path.join(current, name)
                rel = os.path.relpath(path, root).replace(os.sep, "/")
                with open(path, "rb") as handle:
                    content = handle.read().replace(b"\r\n", b"\n")
                digest.update(rel.encode("utf-8") + b"\0" + content + b"\0")
    return "local-" + digest.hexdigest()[:12]


try:
    APP_BUILD_ID = compute_app_build_id()
except Exception:
    APP_BUILD_ID = ""     # empty = "unknown": pages ignore it, so a failure here can never trigger a reload


def get_data_versions():
    """{'data_version': str, 'admin_version': str}. Cheap after the first call."""
    global _feeder_dirty, _feeder_fingerprint
    with _VERSION_LOCK:
        if _feeder_dirty and not _feeder_hold:
            _feeder_dirty = False
            _feeder_fingerprint = _compute_feeder_fingerprint()
        fingerprint = _feeder_fingerprint
    dealer_sig, accounts_sig = db.get_content_signatures()
    data_version = hashlib.sha1(f"{fingerprint}|{dealer_sig}".encode()).hexdigest()[:12]
    admin_version = hashlib.sha1(accounts_sig.encode()).hexdigest()[:12]
    return {"data_version": data_version, "admin_version": admin_version}


def _atomic_json_write(path, data, retries=10, retry_delay=0.05):
    """Writes JSON atomically: temp file + os.replace, so a concurrent
    reader (cloud_backup.py streaming this same file to Drive in the
    background) never sees a truncated/partial file.

    On Windows specifically, os.replace() itself can fail with
    PermissionError if another thread/process has the destination file open
    for reading at that exact instant -- confirmed for real: with a
    concurrent reader, a bare os.replace() failed ~87% of the time in
    testing. That hold is normally just the duration of a single read()
    call, not a sustained lock, so a short retry loop resolves it reliably
    (in the same testing, never more than 7 of these 10 attempts) instead
    of either corrupting the file (an in-place write) or silently losing
    the update (swallowing the PermissionError outright)."""
    temp_path = _write_json_temp(path, data)
    _commit_json(temp_path, path, retries=retries, retry_delay=retry_delay)


def _write_json_temp(path, data):
    """First half of _atomic_json_write(): writes `data` to <path>.tmp and returns that temp path.
    Nothing at `path` changes yet."""
    temp_path = f"{path}.tmp"
    with open(temp_path, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False)
    return temp_path


def _commit_json(temp_path, path, retries=10, retry_delay=0.05):
    """Second half of _atomic_json_write(): moves the finished temp file over `path` (with the Windows
    retry loop described above) and tells the data-version fingerprint that the file changed."""
    for attempt in range(retries):
        try:
            os.replace(temp_path, path)
            _note_json_written(path)
            return
        except PermissionError:
            if attempt == retries - 1:
                raise
            time.sleep(retry_delay)


# The feeder asks these two questions after it reads a list from Tally: is it believable next to the last good one on disk?
# A guard that keeps the old list puts a sentence here; the feeder empties it before a refresh and reads it after (see feeder.py).
master_guard_events = []


def _note_master_guard(message):
    master_guard_events.append(message)
    logger.warning("%s", message)


def _saved_car_count():
    """How many cars the last good car master (data/car_master.json) holds; 0 when there is none."""
    try:
        with open(CAR_MASTER_CACHE_JSON, "r", encoding="utf-8") as handle:
            saved = json.load(handle)
        return len([name for name in saved if str(name).strip()]) if isinstance(saved, list) else 0
    except Exception:
        return 0


def saved_master_counts():
    """(cars, stock items) in the data the feeder just saved, for the report to the website's System page."""
    try:
        with open(ITEM_STOCK_CACHE_JSON, "r", encoding="utf-8") as handle:
            items = json.load(handle)
        item_count = len(items) if isinstance(items, list) else 0
    except Exception:
        item_count = 0
    return _saved_car_count(), item_count


def feeder_refresh_header():
    """Replaced by feeder.py: the text for the X-Feeder-Refresh header, "" when there is nothing to report."""
    return ""


def _saved_hierarchy_size():
    """Parents plus items in the last good hierarchy (data/main_hierarchy.json); 0 when there is none."""
    try:
        with open(MAIN_HIERARCHY_CACHE_JSON, "r", encoding="utf-8") as handle:
            saved = json.load(handle)
        if not isinstance(saved, list):
            return 0
        return sum(1 + len(entry.get("children") or []) for entry in saved if isinstance(entry, dict))
    except Exception:
        return 0


def guard_car_master(car_names):
    """The car list to save: Tally's answer, or None when it must NOT replace the saved one (it is empty, or under half of the last
    good list: Tally was most likely still opening the company). With no saved list yet (a first install) the answer is always used."""
    new, last = len(car_names), _saved_car_count()
    if feeder_schedule.master_is_sane(new, last):
        return car_names
    _note_master_guard(f"Tally returned {new} cars (last good: {last}); keeping the last good car list")
    return None


def save_car_master_to_file(car_names):
    # Cloud mode is JSON-only -- see save_main_hierarchy_to_file()'s comment
    # for why skipping this write is safe (_load_car_groups_from_cache_or_
    # excel() is JSON-first, so nothing in cloud mode ever needs CAR_FILE).
    if not Config.DISABLE_TALLY_SCHEDULING:
        import openpyxl  # lazy -- this branch never runs in cloud mode, so cloud mode never pays openpyxl's import cost
        temp_file = CAR_FILE + ".tmp.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        for car_name in car_names:
            ws.append([car_name])
        wb.save(temp_file)
        os.replace(temp_file, CAR_FILE)
        print(f"wrote {len(car_names)} car names to {CAR_FILE}")
    else:
        print(f"wrote {len(car_names)} car names to {CAR_MASTER_CACHE_JSON} (cloud mode: JSON only)")
    _atomic_json_write(CAR_MASTER_CACHE_JSON, car_names)


def _read_main_hierarchy_flat_rows():
    """Reads main.xlsx back into the same flat {item_name, qty} row shape
    save_main_hierarchy_to_file() writes it in. Used both by
    fetch_main_hierarchy_from_tally()'s existing "keep what we have" Tally-
    unreachable fallback, and by _push_data_to_cloud() (Part 3) to get the
    current hierarchy in push-ready form without re-deriving it."""
    main_file = get_main_file_path()
    if not os.path.exists(main_file):
        return None

    try:
        from utils.excel_helpers import load_excel_rows  # lazy -- see the import site's comment
        rows_data = load_excel_rows(main_file, usecols=[0, 1], min_row=1)
    except Exception:
        logger.exception("Failed to read existing main hierarchy")
        return None

    flat_rows = []
    for row in rows_data:
        item_name = str(row[0]).strip() if row and row[0] not in (None, "") else ""
        qty = row[1] if len(row) > 1 else ""
        qty_text = str(qty or "").strip().upper()
        if item_name.upper() == "PARTICULARS" and qty_text == "QUANTITY":
            continue
        flat_rows.append({"item_name": item_name, "qty": "" if qty is None else qty})
    return flat_rows or None


def fetch_main_hierarchy_from_tally():
    def _norm(text: str) -> str:
        return re.sub(r"\s+", " ", str(text or "").strip()).upper()

    def _node_text(node, tag_name: str) -> str:
        child = node.find(f".//{tag_name}")
        return child.text.strip() if (child is not None and child.text) else ""

    def _fallback_existing(reason: str):
        existing_rows = _read_main_hierarchy_flat_rows()
        if existing_rows:
            master_guard_events.append(f"{reason} Keeping existing main hierarchy unchanged.")
            logger.warning("%s Keeping existing main hierarchy unchanged.", reason)
            return existing_rows
        raise Exception(reason)

    def _fetch_stock_items_with_parent():
        xml_req = '''<ENVELOPE>
    <HEADER>
        <VERSION>1</VERSION>
        <TALLYREQUEST>Export Data</TALLYREQUEST>
        <TYPE>Collection</TYPE>
        <ID>List of Stock Items with Parent</ID>
    </HEADER>
    <BODY>
        <DESC>
            <STATICVARIABLES>
                <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
            </STATICVARIABLES>
            <TDL>
                <TDLMESSAGE>
                    <COLLECTION NAME="List of Stock Items with Parent" ISMODIFY="No">
                        <TYPE>StockItem</TYPE>
                        <FETCH>NAME, PARENT</FETCH>
                    </COLLECTION>
                </TDLMESSAGE>
            </TDL>
        </DESC>
    </BODY>
</ENVELOPE>'''.strip()

        text = _post_tally_with_retry(xml_req)
        if "<LINEERROR>" in text or "<RESPONSE>Error" in text or "Unknown Request" in text:
            raise Exception(f"TDL collection request failed for stock items with parent: {text[:300]}")

        text = _sanitize_tally_xml(text)
        root = ET.fromstring(text)
        items = []
        for item_node in root.findall(".//COLLECTION/STOCKITEM"):
            item_name = item_node.attrib.get("NAME", "").strip() or _node_text(item_node, "NAME")
            parent_name = item_node.attrib.get("PARENT", "").strip() or _node_text(item_node, "PARENT")
            if item_name and parent_name:
                items.append((item_name, parent_name))
        return items

    def _fetch_current_qty_map():
        xml_req = '''<ENVELOPE>
    <HEADER>
        <VERSION>1</VERSION>
        <TALLYREQUEST>Export</TALLYREQUEST>
        <TYPE>Data</TYPE>
        <ID>Stock Summary</ID>
    </HEADER>
    <BODY>
        <DESC>
            <STATICVARIABLES>
                <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
                <SVSTOCKGROUP>Primary</SVSTOCKGROUP>
                <ISDETAILED>Yes</ISDETAILED>
                <EXPLODEFLAG>Yes</EXPLODEFLAG>
                <SVSHOWALLITEMS>Yes</SVSHOWALLITEMS>
                <SVSHOWZEROBALANCES>Yes</SVSHOWZEROBALANCES>
            </STATICVARIABLES>
        </DESC>
    </BODY>
</ENVELOPE>'''.strip()

        text = _post_tally_with_retry(xml_req)
        if "<LINEERROR>" in text or "<RESPONSE>Error" in text or "Unknown Request" in text:
            raise Exception(f"Tally returned error while fetching detailed stock quantities: {text[:300]}")

        text = _sanitize_tally_xml(text)
        root = ET.fromstring(text)
        names = root.findall(".//DSPACCNAME")
        stocks = root.findall(".//DSPSTKINFO")

        qty_map = {}
        for name_node, stock_node in zip(names, stocks):
            display_node = name_node.find("DSPDISPNAME")
            qty_node = stock_node.find(".//DSPCLQTY")
            item_name = display_node.text.strip() if (display_node is not None and display_node.text) else ""
            qty_text = qty_node.text if (qty_node is not None and qty_node.text) else "0"
            match = re.search(r"-?\d+", qty_text)
            qty = int(match.group()) if match else 0
            if item_name and qty > 0:
                qty_map[_norm(item_name)] = qty
        return qty_map

    stock_items = []
    try:
        stock_items = _fetch_stock_items_with_parent()
    except ET.ParseError:
        raise
    except Exception as exc:
        return _fallback_existing(f"{exc}{_tally_connection_error_note(exc)}")

    if not stock_items:
        return _fallback_existing("Stock item master collection returned no items for main hierarchy refresh.")

    try:
        qty_map = _fetch_current_qty_map()
    except Exception as exc:
        _raise_with_tally_instance_note(exc)
    allowed_parents = _load_car_groups_from_cache_or_excel()
    allowed_parent_lookup = {_norm(parent_name): parent_name for parent_name in allowed_parents}

    grouped_items = defaultdict(list)
    for item_name, parent_name in stock_items:
        parent_upper = _norm(parent_name)
        canonical_parent = allowed_parent_lookup.get(parent_upper)
        if canonical_parent:
            grouped_items[canonical_parent].append(item_name)

    if not grouped_items:
        return _fallback_existing("Stock item master collection returned no items in the configured car range.")

    flat_rows = []
    for parent_name in allowed_parents:
        child_names = grouped_items.get(parent_name, [])
        if not child_names:
            continue

        child_rows = []
        parent_qty = 0
        for item_name in child_names:
            qty = qty_map.get(_norm(item_name), 0)
            parent_qty += qty
            child_rows.append({"item_name": item_name, "qty": qty})

        flat_rows.append({"item_name": parent_name, "qty": parent_qty})
        flat_rows.extend(child_rows)
        flat_rows.append({"item_name": "", "qty": ""})

    if not flat_rows:
        return _fallback_existing("No parent-child hierarchy rows were built from the stock item master collection.")

    new_size = sum(1 for row in flat_rows if str(row.get("item_name") or "").strip())
    last_size = _saved_hierarchy_size()
    if not feeder_schedule.master_is_sane(new_size, last_size):
        return _fallback_existing(f"Tally returned {new_size} hierarchy rows (last good: {last_size}).")

    return flat_rows


def _build_main_hierarchy_structure(flat_rows):
    parent_names = {
        normalize_text(name)
        for name in _load_car_groups_from_cache_or_excel()
        if str(name).strip()
    }
    structured_rows = []
    current_parent = None

    for row in flat_rows or []:
        item_name = str(row.get("item_name") or "").strip()
        qty = row.get("qty") or 0
        try:
            qty = int(qty)
        except (TypeError, ValueError):
            qty = 0

        if not item_name:
            continue

        item_name_upper = normalize_text(item_name)
        if item_name_upper in parent_names:
            current_parent = {
                "parent": item_name,
                "parent_qty": qty,
                "children": [],
            }
            structured_rows.append(current_parent)
            continue

        if current_parent is not None:
            current_parent["children"].append({
                "item_name": item_name,
                "qty": qty,
            })

    return structured_rows


def save_main_hierarchy_to_file(flat_rows):
    # Cloud mode is JSON-only (see the memory-diet investigation this was
    # added for): _build_main_hierarchy_structure() below only ever reads
    # from _load_car_groups_from_cache_or_excel(), which is itself
    # JSON-first -- so the structured JSON cache below is fully derivable
    # without main.xlsx ever existing, and nothing in cloud mode reads it
    # back (every reader tries the JSON cache first and only falls back to
    # load_excel_rows() if that's missing/empty, which it never is once the
    # feeder has pushed data). Skipping this write is also what makes it
    # safe to lazy-import openpyxl -- if this branch never runs, that
    # import never fires.
    if not Config.DISABLE_TALLY_SCHEDULING:
        import openpyxl  # lazy -- this branch never runs in cloud mode, so cloud mode never pays openpyxl's import cost
        main_file = get_main_file_path()
        temp_file = main_file + ".tmp.xlsx"

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["PARTICULARS", "QUANTITY"])
        for row in flat_rows:
            ws.append([row.get("item_name", ""), row.get("qty", 0)])
        wb.save(temp_file)
        os.replace(temp_file, main_file)
        print(f"wrote {len(flat_rows)} hierarchy rows to {main_file}")
    else:
        print(f"wrote {len(flat_rows)} hierarchy rows to {MAIN_HIERARCHY_CACHE_JSON} (cloud mode: JSON only)")

    structured_rows = _build_main_hierarchy_structure(flat_rows)
    _atomic_json_write(MAIN_HIERARCHY_CACHE_JSON, structured_rows)


_empty_car_list_logged = None       # time.monotonic() of the last "Not pushing: the car list is empty" line (once an hour)


def _push_data_to_cloud():
    """Part 3 of cloud-deployment support: if CLOUD_SYNC_URL/CLOUD_SYNC_TOKEN
    are both configured, POSTs the current car master, main hierarchy, and
    item stock data to a cloud-hosted instance's intake endpoint (see
    /admin/intake/sync_data) -- the same shape Full Refresh already
    produces, read back from the local files that were just written
    rather than re-derived, so this is always exactly what this office PC
    itself believes is current.

    Clean no-op if either value is unset -- the existing local scheduled
    jobs that call this are completely unaffected either way. Meant to be
    run on a background thread (see call sites): never raises, and a
    failed push (network issue, cloud instance down) only logs a warning
    -- it must never break or delay the local job that triggered it.

    Returns what the feeder needs to know: {"sent": False, ...} when nothing was sent, else {"sent": True, "status": the HTTP
    status, "body": the answer as a dict or None}. Other callers ignore it."""
    cloud_url = Config.CLOUD_SYNC_URL
    cloud_token = Config.CLOUD_SYNC_TOKEN
    if not cloud_url or not cloud_token:
        return {"sent": False, "why": "not configured"}

    try:
        car_names = []
        if os.path.isfile(CAR_MASTER_CACHE_JSON):
            with open(CAR_MASTER_CACHE_JSON, "r", encoding="utf-8") as handle:
                car_names = json.load(handle)
        if not car_names:
            # The website refuses an empty car list anyway; do not even ask. The last good data stays on the site.
            global _empty_car_list_logged
            now = time.monotonic()
            if _empty_car_list_logged is None or now - _empty_car_list_logged >= 3600:
                _empty_car_list_logged = now
                logger.warning("Not pushing: the car list is empty; waiting for a good refresh from Tally")
            return {"sent": False, "why": "car list is empty"}

        main_hierarchy_rows = _read_main_hierarchy_flat_rows() or []

        item_stock_rows = []
        if os.path.isfile(ITEM_STOCK_CACHE_JSON):
            with open(ITEM_STOCK_CACHE_JSON, "r", encoding="utf-8") as handle:
                item_stock_rows = json.load(handle)

        payload = {
            "car_master": car_names,
            "main_hierarchy": main_hierarchy_rows,
            "item_stock": item_stock_rows,
        }
        headers = {"X-Intake-Token": cloud_token}
        report = shop_status.header_value(BASE_DIR) if os.environ.get("FEEDER_MODE") == "1" else ""
        if report:
            headers[shop_status.HEADER] = report
        try:
            refresh_result = feeder_refresh_header()      # the result of a reload asked for on the System page; "" for anything but the feeder
        except Exception:
            refresh_result = ""
        if refresh_result:
            headers[FEEDER_REFRESH_HEADER] = refresh_result
        response = requests.post(
            cloud_url,
            json=payload,
            headers=headers,
            timeout=30,
        )
        if response.status_code == 200:
            logger.info(
                "Cloud sync push succeeded (%d cars, %d hierarchy rows, %d stock rows)",
                len(car_names), len(main_hierarchy_rows), len(item_stock_rows),
            )
        else:
            logger.warning(
                "Cloud sync push failed: HTTP %s -- %s",
                response.status_code, response.text[:300],
            )
        try:
            body = response.json()
        except ValueError:
            body = None
        return {"sent": True, "status": response.status_code, "body": body if isinstance(body, dict) else None}
    except Exception:
        logger.exception("Cloud sync push failed")
        return {"sent": False, "why": "push failed"}


def _write_stock_excel(deduped):
    # Lazy -- this function's only call site (_save_item_stock_data) is
    # already gated behind `if not Config.DISABLE_TALLY_SCHEDULING`, so this
    # import never fires in cloud mode; covers all three openpyxl.Workbook()
    # uses below (primary path + the two fallback-on-locked-file paths).
    import openpyxl
    EXPORT_LOCK.acquire()
    try:
        temp_file = ITEM_STOCK_FILE_AUTO + ".tmp.xlsx"
        out_file = ITEM_STOCK_FILE_AUTO
        warning = None

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["item_name", "qty"])
        for r in deduped:
            ws.append([r["item_name"], r["qty"]])
        wb.save(temp_file)

        replaced = False
        for attempt in range(MAX_RETRY_ATTEMPTS):
            try:
                os.replace(temp_file, ITEM_STOCK_FILE_AUTO)
                replaced = True
                out_file = ITEM_STOCK_FILE_AUTO
                break
            except PermissionError:
                time.sleep(0.1 * (2 ** attempt))
            except OSError as exc:
                if getattr(exc, "winerror", None) == 5:
                    time.sleep(0.1 * (2 ** attempt))
                else:
                    raise

        if not replaced:
            warning = "auto file locked; wrote to alternate file"
            try:
                wb = openpyxl.Workbook()
                ws = wb.active
                ws.append(["item_name", "qty"])
                for r in deduped:
                    ws.append([r["item_name"], r["qty"]])
                wb.save(ITEM_STOCK_FILE_XLSX)
                out_file = ITEM_STOCK_FILE_XLSX
            except Exception:
                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                out_file = os.path.join(BASE_DIR, "data", f"item stock list.auto.{timestamp}.xlsx")
                wb = openpyxl.Workbook()
                ws = wb.active
                ws.append(["item_name", "qty"])
                for r in deduped:
                    ws.append([r["item_name"], r["qty"]])
                wb.save(out_file)

        try:
            if os.path.exists(temp_file):
                os.remove(temp_file)
        except Exception:
            pass

        print(f"exported item stock list to {out_file} ({len(deduped)} rows)")
        if warning:
            print(warning)
        return {"rows": len(deduped), "file": out_file, "warning": warning}
    except Exception:
        logger.exception("background item stock excel write failed")
    finally:
        EXPORT_LOCK.release()


def schedule_item_export(initial_delay: int = 0):
    global item_export_timer, last_refresh_status

    def _export_job():
        global item_export_timer

        if FULL_REFRESH_LOCK.locked():
            logger.info("Skipping scheduled export because full refresh is in progress")
            item_export_timer = threading.Timer(ITEM_EXPORT_INTERVAL, schedule_item_export)
            item_export_timer.daemon = True
            item_export_timer.start()
            return

        if not EXPORT_LOCK.acquire(blocking=False):
            logger.warning("Skipping scheduled export because previous export is still running")
            item_export_timer = threading.Timer(ITEM_EXPORT_INTERVAL, schedule_item_export)
            item_export_timer.daemon = True
            item_export_timer.start()
            return

        try:
            export_result = fetch_item_stock_flat()
            try:
                load_data()
            except Exception:
                pass
            msg = "Stock updated successfully"
            if export_result and export_result.get("warning"):
                msg = f"{msg} ({export_result.get('warning')})"
            last_refresh_status = {
                "success": True,
                "message": msg,
                "timestamp": datetime.now().isoformat()
            }

            # Part 3: push the freshly-refreshed data to a cloud instance,
            # if configured (clean no-op otherwise). Backgrounded so a
            # slow/unreachable cloud endpoint can never delay this
            # scheduled job or its own reschedule below.
            threading.Thread(target=_push_data_to_cloud, daemon=True).start()
        except Exception as exc:
            logger.exception("scheduled item stock export failed")
            last_refresh_status = {
                "success": False,
                "message": str(exc),
                "timestamp": datetime.now().isoformat()
            }
        finally:
            EXPORT_LOCK.release()

        item_export_timer = threading.Timer(ITEM_EXPORT_INTERVAL, schedule_item_export)
        item_export_timer.daemon = True
        item_export_timer.start()

    if initial_delay and initial_delay > 0:
        item_export_timer = threading.Timer(initial_delay, _export_job)
        item_export_timer.daemon = True
        item_export_timer.start()
        return

    _export_job()


# refresh status (auto + manual item stock export)
last_refresh_status = {"success": False, "message": "Not yet run", "timestamp": None}

# the actual start of the timer happens later, once all helper functions
# (especially load_data) are defined.  see bottom of this file.

# ----------------------------
# Hierarchical parser for Tally export
# ----------------------------
def parse_flat_tally(file_path):
    """Load all designs from Tally export as a flat list (no hierarchy parsing).
    
    Simply reads all valid rows and returns them as a list for matching to cars.
    
    Returns:
        list: [{"design": str, "raw": str, "qty": int}, ...]
    """
    designs = []
    ignored_labels = {"PARTICULARS", "STOCK SUMMARY", "CLOSING BALANCE", "QUANTITY", ""}

    print(f"Reading Tally rows from {file_path}")
    from utils.excel_helpers import load_excel_rows  # lazy -- see the import site's comment
    rows = load_excel_rows(file_path, usecols=[0, 1], min_row=2)
    for raw0, col1_val in rows:
        col0 = str(raw0).strip() if raw0 not in (None, "") else ""
        if not col0 or _normalize_text(col0) in ignored_labels:
            continue

        qty = None
        if col1_val not in (None, ""):
            try:
                qty = int(float(col1_val))
            except (ValueError, TypeError):
                pass

        if qty is not None and qty > 0:
            designs.append({
                "raw": col0,
                "design": col0,
                "qty": qty,
            })

    print(f"Loaded {len(designs)} valid designs")
    return designs



# In-memory cache (module-level globals)
CAR_GROUPS = []
CAR_DESIGN_MAP = {}
TALLY_HIERARCHY = {}  # Store raw Tally hierarchy: {parent_name: [child_items]}


def load_data(refresh_first: bool = False):
    """Populate in-memory caches for dual-file workflow.

    - car master list.xls provides dropdown car models
    - main.xlsx/main.xls provides parent-child hierarchy only
    - item stock list.xls provides live quantities
    """
    global CAR_GROUPS, CAR_DESIGN_MAP, TALLY_HIERARCHY, PARENT_NAME_SET

    CAR_DESIGN_MAP = {}
    CAR_GROUPS = []
    TALLY_HIERARCHY = {}
    PARENT_NAME_SET = set()
    _invalidate_runtime_caches()

    # optionally pull a fresh export from Tally
    if refresh_first:
        try:
            fetch_item_stock_flat()
        except Exception as exc:
            print("warning: could not refresh stock from Tally:", exc)

    # ---- Load car groups from car master list ----
    try:
        raw_car_groups = _load_car_groups_from_cache_or_excel()
        # PARENT_NAME_SET stays built from the full, unfiltered list -- it's
        # also used as a row-boundary marker when scanning main.xlsx (see
        # _find_children_by_qty), which is unrelated to what shows in the
        # dropdown and must not change here.
        PARENT_NAME_SET = {normalize_text(name) for name in raw_car_groups if str(name).strip()}

        real_children_names = _car_names_with_real_children()
        if real_children_names is not None:
            CAR_GROUPS = [
                car for car in raw_car_groups
                if normalize_text(car) in real_children_names
            ]
        else:
            CAR_GROUPS = raw_car_groups

        print(f"[OK] Loaded {len(CAR_GROUPS)} car models from dropdown")
    except Exception as exc:
        print(f"[ERROR] Error loading car master list: {exc}")
        return

    # ---- Load designs from Tally export as flat list ----
    try:
        main_file = get_main_file_path()
        if not os.path.exists(main_file):
            print(f"[ERROR] Main file not found. Tried: {', '.join(MAIN_FILE_CANDIDATES)}")
            print(f"  Designs will be empty until you export from Tally")
            return
        
        # Load all designs from Tally as a flat list
        all_designs = parse_flat_tally(main_file)
        design_index = defaultdict(list)
        for index, design_item in enumerate(all_designs):
            for token in normalize_text(design_item["raw"]).split():
                if len(token) > 2:
                    design_index[token].append(index)

        for car in CAR_GROUPS:
            base = normalize_text(extract_car_base_name(car) or car)
            candidate_indices = set()
            for token in base.split():
                if len(token) > 2:
                    for index in design_index.get(token, []):
                        candidate_indices.add(index)
            CAR_DESIGN_MAP[car] = [all_designs[index] for index in sorted(candidate_indices)]

        total_designs = sum(len(v) for v in CAR_DESIGN_MAP.values())
        print(f"Matched {len(CAR_DESIGN_MAP)} cars to {total_designs} designs")
    
    except Exception as exc:
        print(f"[ERROR] Error loading Tally designs: {exc}")
        import traceback
        traceback.print_exc()


def ensure_data_loaded():
    """Load cached data on demand if startup initialization did not run."""
    if CAR_GROUPS:
        return None

    try:
        load_data(refresh_first=False)
    except Exception as exc:
        return str(exc)

    if not CAR_GROUPS:
        return "No car models loaded from car master list"

    return None



# ----------------------------
# API routes
# ----------------------------
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        if _current_role() is not None:
            return redirect(url_for("home"))
        return render_template(
            "login.html",
            error=None,
            next_url=_safe_next_url(request.args.get("next")),
        )

    username = (request.form.get("username") or "").strip()
    access_code = (request.form.get("access_code") or "").strip()
    next_url = _safe_next_url(request.form.get("next") or request.args.get("next"))

    if not _check_login_rate_limit(username):
        return render_template(
            "login.html",
            error="Too many login attempts. Please try again later.",
            next_url=next_url,
        ), 429

    user_record = db.authenticate_user(username, access_code)
    if not user_record:
        return render_template(
            "login.html",
            error="Invalid username or access code.",
            next_url=next_url,
        ), 401

    if user_record.get("role") == "customer" and not user_record.get("is_active", 1):
        return render_template(
            "login.html",
            error="This account has been paused. Contact the administrator.",
            next_url=next_url,
        ), 403

    db.update_last_login(user_record["id"])

    session.clear()
    session["user_id"] = user_record["id"]
    session["username"] = user_record["username"]
    session["role"] = user_record["role"]
    if user_record["role"] == "customer":
        session["epoch"] = user_record["session_epoch"]
    # Only customers can be "remembered"; the session interface ignores this
    # flag for admin, and an unchecked box gives the normal short lifetime.
    session["remember"] = bool(request.form.get("remember_me"))
    return redirect(next_url)


@app.route("/change_password", methods=["GET", "POST"])
def change_password():
    """Self-service password change for whoever is currently logged in --
    admin or dealer, same route and template either way since both log in
    with the same username + access code shape. Requires knowing the
    CURRENT password (this is "change my password while logged in", not
    "I forgot it and can't get in" -- there is no email/SMS in this app to
    send a real reset link to; a forgotten dealer code is instead reset by
    an admin from Manage Accounts, see admin_reset_customer_access_code())."""
    username = session.get("username", "")
    if request.method == "GET":
        return render_template("change_password.html", error=None)

    if not _check_login_rate_limit(f"change_password:{username}"):
        return render_template("change_password.html", error="Too many attempts. Please try again later."), 429

    current_password = (request.form.get("current_password") or "").strip()
    new_password = (request.form.get("new_password") or "").strip()
    confirm_password = (request.form.get("confirm_password") or "").strip()

    user_record = db.authenticate_user(username, current_password)
    if not user_record:
        return render_template("change_password.html", error="Current password is incorrect."), 401
    if not new_password:
        return render_template("change_password.html", error="New password is required."), 400
    if new_password != confirm_password:
        return render_template("change_password.html", error="New password and confirmation don't match."), 400
    if new_password == current_password:
        return render_template("change_password.html", error="New password must be different from the current one."), 400

    try:
        updated = db.update_access_code(user_record["id"], new_password)
    except ValueError as exc:
        return render_template("change_password.html", error=str(exc)), 400
    _session_state_cache_clear()
    # The change cut off every session of this account; this device takes the new number and stays logged in.
    if _current_role() == "customer" and user_record["id"] == _current_user_id():
        session["epoch"] = updated["session_epoch"]

    db.log_account_action(user_record["id"], "self_password_change", user_record["id"])
    logger.info("Password self-changed by user_id=%s", user_record["id"])
    return render_template("change_password.html", error=None, success=True)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/", methods=["GET"])
def home():
    # serve the frontend page
    # pass a couple of flags so the UI can indicate whether auto-export is running
    return render_template(
        "index.html",
        auto_export_enabled=item_export_enabled,
        refresh_interval=ITEM_EXPORT_INTERVAL,
        last_refresh_status=last_refresh_status,
    )
@app.route("/health")
def health():
    db_ok = True
    db_error = None
    try:
        stats = db.get_mapping_stats()
    except Exception as exc:
        db_ok = False
        stats = None
        db_error = str(exc)
        logger.exception("Health check database failure")

    return jsonify({
        "status": "ok" if db_ok else "degraded",
        "database": {"ok": db_ok, "error": db_error},
        "tally_url": TALLY_URL,
        "auto_export_enabled": item_export_enabled,
        "mapping_stats": stats,
    }), (200 if db_ok else 503)



@app.route("/cars")
def cars():
    # return list of car models (column A of car master Excel)
    load_error = ensure_data_loaded()
    if load_error:
        return jsonify({"error": load_error}), 500
    print("/cars endpoint called; returning", len(CAR_GROUPS), "models")
    return jsonify(CAR_GROUPS)


def _find_children_by_qty(car_name: str):
    """Search MAIN_FILE for the row matching `car_name` and return all
    subsequent rows until the summed quantity equals the parent's quantity.

    This implements the new strategy proposed by the user:
    > let the option selected from the dropdown be the key/parent,
    > search it in the main excel sheet, beside the total quantity is known,
    > print the lines below it while add the quantities of each of those lines,
    > print until the total quantity matches the quantity of the key.
    """

    def _norm(text: str) -> str:
        return re.sub(r"\s+", " ", str(text or "").strip()).upper()

    if not PARENT_NAME_SET:
        logger.warning("Skipping child lookup because parent data has not loaded yet")
        return False, []

    def _to_int(value):
        if value is None:
            return 0
        match = re.search(r"-?\d+", str(value))
        return int(match.group()) if match else 0

    def _load_stock_qty_map_cached():
        json_file = ITEM_STOCK_CACHE_JSON
        if os.path.exists(json_file):
            try:
                # Taken BEFORE the parse: if the file is replaced while it is being read, the stored
                # fingerprint is already out of date and the next request parses again.
                fingerprint = _file_fingerprint(json_file)
                with DATA_CACHE_LOCK:
                    cache = STOCK_QTY_CACHE
                    # "json_map" is set only here. _load_training_stock_qty_map() writes the same two other
                    # keys but takes its fingerprint AFTER parsing, so its entry can hold old quantities
                    # under a new file's fingerprint: never reuse an entry this branch did not store.
                    if (cache["fingerprint"] == fingerprint and cache["qty_map"]
                            and cache.get("json_map") is cache["qty_map"]):
                        return cache["qty_map"]
                with open(json_file, "r", encoding="utf-8") as handle:
                    payload = json.load(handle)
                qty_map = {}
                for row in payload if isinstance(payload, list) else []:
                    item_name = str(row.get("item_name") or "").strip()
                    try:
                        qty = int(row.get("qty") or 0)
                    except (TypeError, ValueError):
                        continue
                    if item_name and qty > 0:
                        qty_map[_norm(item_name)] = qty
                if qty_map:
                    with DATA_CACHE_LOCK:
                        STOCK_QTY_CACHE.update(fingerprint=fingerprint, qty_map=qty_map, json_map=qty_map)
                    return qty_map
            except Exception:
                logger.warning("Could not read the stock quantities in %s; trying the Excel export instead",
                               os.path.relpath(json_file, BASE_DIR), exc_info=True)

        stock_file = get_latest_stock_file_path()
        fingerprint = _file_fingerprint(stock_file)
        if fingerprint is None:
            return {}

        with DATA_CACHE_LOCK:
            if STOCK_QTY_CACHE["fingerprint"] == fingerprint:
                return STOCK_QTY_CACHE["qty_map"]

        qty_map = {}
        try:
            from utils.excel_helpers import load_excel_rows  # lazy -- see the import site's comment
            rows = load_excel_rows(stock_file, usecols=[0, 1], min_row=2)
            for row in rows:
                item_name = str(row[0]).strip() if row and row[0] not in (None, "") else ""
                qty_val = row[1] if len(row) > 1 else None
                if not item_name or qty_val in (None, ""):
                    continue
                try:
                    qty = int(float(qty_val))
                except (ValueError, TypeError):
                    continue
                if qty <= 0:
                    continue
                qty_map[_norm(item_name)] = qty
        except Exception:
            logger.warning("Could not read the stock quantities in %s; using no quantities",
                           os.path.relpath(stock_file, BASE_DIR), exc_info=True)
            qty_map = {}

        with DATA_CACHE_LOCK:
            STOCK_QTY_CACHE["fingerprint"] = fingerprint
            STOCK_QTY_CACHE["qty_map"] = qty_map
        return qty_map

    def _lookup_from_hierarchy_json(car_name: str):
        if not os.path.exists(MAIN_HIERARCHY_CACHE_JSON):
            return False, None

        try:
            with open(MAIN_HIERARCHY_CACHE_JSON, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except Exception:
            return False, None

        car_upper = _norm(car_name)
        for entry in payload if isinstance(payload, list) else []:
            parent_name = str(entry.get("parent") or "").strip()
            if _norm(parent_name) != car_upper:
                continue

            children = entry.get("children", [])
            if not isinstance(children, list):
                children = []

            stock_qty_map = _load_stock_qty_map_cached()
            live_children = []
            for child in children:
                item_name = str(child.get("item_name") or "").strip()
                if not item_name:
                    continue
                live_qty = stock_qty_map.get(_norm(item_name), 0)
                if live_qty > 0:
                    live_children.append({"raw": item_name, "design": item_name, "qty": live_qty})
            return True, live_children

        return False, None

    found_in_json, json_children = _lookup_from_hierarchy_json(car_name)
    if found_in_json:
        return True, json_children

    def _load_main_rows_cached():
        main_file = get_main_file_path()
        fingerprint = _file_fingerprint(main_file)
        if fingerprint is None:
            return [], {}

        with DATA_CACHE_LOCK:
            if MAIN_ROWS_CACHE["fingerprint"] == fingerprint:
                return MAIN_ROWS_CACHE["rows"], MAIN_ROWS_CACHE["exact_index"]

        rows = []
        exact_index = {}
        ignore = {"PARTICULARS", "STOCK SUMMARY", "CLOSING BALANCE", "QUANTITY", ""}
        
        try:
            from utils.excel_helpers import load_excel_rows  # lazy -- see the import site's comment
            rows_data = load_excel_rows(main_file, usecols=[0, 1], min_row=1)
            for row in rows_data:
                name = str(row[0]).strip() if row and row[0] not in (None, "") else ""
                if not name:
                    continue
                name_upper = _norm(name)
                if name_upper in ignore:
                    continue
                qty = _to_int(row[1] if len(row) > 1 else None)
                rows.append((name, name_upper, qty))
                exact_index.setdefault(name_upper, len(rows) - 1)
        except Exception:
            return [], {}

        with DATA_CACHE_LOCK:
            MAIN_ROWS_CACHE["fingerprint"] = fingerprint
            MAIN_ROWS_CACHE["rows"] = rows
            MAIN_ROWS_CACHE["exact_index"] = exact_index
        return rows, exact_index

    rows, exact_index = _load_main_rows_cached()
    if not rows:
        return False, []

    parent_idx = None
    car_upper = _norm(car_name)
    matched_parent_upper = ""
    parent_qty_total = 0

    exact_match_idx = exact_index.get(car_upper)
    if exact_match_idx is not None:
        parent_idx = exact_match_idx
        _, matched_parent_upper, parent_qty_total = rows[parent_idx]
    else:
        for idx, (_, name_upper, qty_total) in enumerate(rows):
            if car_upper in name_upper:
                parent_idx = idx
                matched_parent_upper = name_upper
                parent_qty_total = qty_total
                break

    if parent_idx is None:
        return False, []

    stock_qty_map = _load_stock_qty_map_cached()

    children = []
    running_qty = 0
    for name, upper_name, _ in rows[parent_idx + 1 :]:

        if parent_qty_total > 0 and running_qty >= parent_qty_total:
            break

        # stop at next parent group to keep only this section's child items
        if upper_name in PARENT_NAME_SET:
            break

        # never return parent labels as designs
        if upper_name == matched_parent_upper:
            continue

        # Lookup quantity from item stock list
        qty = stock_qty_map.get(upper_name, 0)
        if qty > 0:
            children.append({"raw": name, "design": name, "qty": qty})
            running_qty += qty

            if parent_qty_total > 0 and running_qty >= parent_qty_total:
                break
    # Car was found as a real parent row (matched exactly or by substring
    # above), just its own listed children summed to zero currently-in-stock
    # items -- this is the same honest "found, but empty" state as a car
    # with real hierarchy children that all happen to be zero-stock right
    # now (e.g. "ALCAZAR 8 ARMS 2024**** N1"), not a "car doesn't exist"
    # state, so found stays True.
    return True, children


def _coerce_limit(value, default=None, default_value=None):
    # Accept both `default` and legacy `default_value` keyword to remain
    # compatible with older call sites.
    if default_value is not None and default is None:
        default = default_value
    try:
        v = int(value) if value is not None else default
        return max(1, min(v, MAX_IMAGE_RESPONSE_LIMIT)) if v is not None else None
    except (TypeError, ValueError):
        return max(1, min(default, MAX_IMAGE_RESPONSE_LIMIT)) if default is not None else None


def _parse_bool(value):
    text = str(value or "").strip().lower()
    return text in {"1", "true", "yes", "on"}


@app.route("/designs")
def designs():
    car = request.args.get("car")
    if not car:
        return jsonify([])

    load_error = ensure_data_loaded()
    if load_error:
        return jsonify({"error": load_error}), 500

    # quantity-sum scanning of the export. A car with no real hierarchy
    # entry at all (deleted from Tally, never in the range fetch, etc.)
    # and a car found with zero currently-in-stock children both return an
    # honest empty list here -- CAR_DESIGN_MAP's loose token matching is no
    # longer used as a fallback, since it silently matched unrelated cars
    # sharing a generic word (e.g. "MAT") and returned hundreds of wrong
    # designs for a genuinely empty car.
    _found, children = _find_children_by_qty(car)
    if children:
        return jsonify(_build_design_payload(children))

    return jsonify([])


@app.route("/api/get_all_items_for_car")
@admin_required
def get_all_items_for_car():
    """Admin-only, qty-agnostic sibling of /designs -- backs the "Assign
    Category" selection flow, which must be able to tag zero-stock and
    not-yet-image-mapped items too, not just what /designs shows customers.
    Reuses get_stock_items_for_training_from_hierarchy() (the same "every
    child under this car regardless of stock" lookup Training Mode's fixed
    item list is built from) rather than re-deriving that list."""
    car = request.args.get("car")
    if not car:
        return jsonify([])

    load_error = ensure_data_loaded()
    if load_error:
        return jsonify({"error": load_error}), 500

    if not os.path.exists(MAIN_HIERARCHY_CACHE_JSON):
        # get_stock_items_for_training_from_hierarchy() below has no Excel
        # fallback of its own -- on a fresh cloud deploy, before the
        # feeder's first successful push, this returns None for every car
        # (see the cloud-mode row-1/JSON-parity verification this note
        # comes from). Distinguishable from "this car genuinely has zero
        # items" (still a bare []) so the client can show an honest
        # "still loading" message instead of a silent empty list.
        return jsonify({
            "not_loaded_yet": True,
            "message": (
                "No car data loaded yet -- waiting for the next feeder push, "
                f"expected within {max(1, ITEM_EXPORT_INTERVAL // 60)} minutes."
            ),
        })

    items = get_stock_items_for_training_from_hierarchy(car)
    if not items:
        return jsonify([])

    designs_input = [
        {"raw": item["stock_item_name"], "design": item["stock_item_name"], "qty": item.get("qty", 0)}
        for item in items
    ]
    return jsonify(_build_design_payload(designs_input))


def _sort_queue_bucket(bucket, remaining_key):
    bucket.sort(key=lambda entry: (-entry[remaining_key], entry["car"]))


def _queue_item_name_fields(stats, missing_items_key, remaining):
    """Builds the hybrid display's per-car {"items": [...], "items_more": n}
    fields (Part 3 of the queue restructure) from the already-capped list
    _compute_car_completion_stats() collected, plus the exact `remaining`
    count the caller already computed -- items_more is the gap between the
    two, never a second count of its own, so it can't drift out of sync."""
    items = stats.get(missing_items_key) or []
    return {
        "items": items,
        "items_more": max(0, remaining - len(items)),
    }


@app.route("/api/report_item", methods=["POST"])
def api_report_item():
    """One-tap report from the button below a car's design list. Customer
    sessions only (admin can edit directly). The server works out which of
    the car's designs are missing an image or category, refuses if none are,
    and never creates a second unresolved report for the same car."""
    if _current_role() != "customer":
        return jsonify({"success": False, "error": "Customers only"}), 403
    body = request.get_json(silent=True) or {}
    car = str(body.get("car") or "").strip()
    if not car or len(car) > 300:
        return jsonify({"success": False, "error": "car is required"}), 400

    load_error = ensure_data_loaded()
    if load_error:
        return jsonify({"success": False, "error": load_error}), 500
    _found, children = _find_children_by_qty(car)
    payload = _build_design_payload(children or [])
    if not payload:
        return jsonify({"success": False, "error": "Unknown car"}), 404
    no_image = [i for i in payload if not i.get("mapped")]
    no_category = [i for i in payload if not i.get("category")]
    if not no_image and not no_category:
        return jsonify({"success": False, "error": "Nothing to report for this car"}), 400

    names = []
    for item in no_image + no_category:
        name = item.get("design") or item.get("raw") or "Unknown"
        if name not in names:
            names.append(name)
    shown = ", ".join(names[:5]) + (f", +{len(names) - 5} more" if len(names) > 5 else "")
    details = f"{len(no_image)} without image, {len(no_category)} without category: {shown}"
    created = db.add_customer_report(car, _normalize_lookup_key(car), details, session.get("username", ""))
    return jsonify({"success": True, "created": created})


@app.route("/api/customer_reports")
@admin_required
def api_customer_reports():
    reports = db.list_open_customer_reports()
    return jsonify({"reports": reports, "count": len(reports)})


@app.route("/admin/customer_reports/<int:report_id>/resolve", methods=["POST"])
@admin_required
def admin_resolve_customer_report(report_id):
    if not db.resolve_customer_report(report_id):
        return jsonify({"success": False, "error": "Report not found or already resolved"}), 404
    return jsonify({"success": True})


@app.route("/api/needs_category_queue")
@admin_required
def needs_category_queue():
    """Prioritized "Needs Category" work queue for the Train Matches
    dashboard. Tiers, in priority order:

      Tier 1 "Finish the gaps" -- fully_done_count > 0 AND < total_items:
        the car already has real progress on BOTH fronts, just isn't 100%
        done yet. Same underlying signal as needs_image_matching_queue()'s
        Tier 1.
      Tier 2 "Ready to tag" -- every item already has an image
        (image_linked_count == total_items) but zero categorization has
        started (category_set_count == 0): a clean, uninterrupted batch.
      Tier 3 -- everything else still missing at least one category (not
        started on images either, or some other partial state).

    Secondary sort within each tier: remaining (uncategorized) item count,
    descending, then car name ascending -- surfaces the biggest tagging
    opportunities first within a tier.

    Each car entry also carries "items" (up to QUEUE_ITEM_NAME_DISPLAY_CAP
    real stock item names still missing a category) and "items_more" (how
    many beyond that cap), so the dashboard can show specifics without a
    click-through (Part 3 of the queue restructure).
    """
    load_error = ensure_data_loaded()
    if load_error:
        return jsonify({"error": load_error}), 500

    stats_by_car = _compute_car_completion_stats()
    tier1, tier2, tier3 = [], [], []
    for car_model, stats in stats_by_car.items():
        total_items = stats["total_items"]
        category_set_count = stats["category_set_count"]
        if total_items <= 0 or category_set_count >= total_items:
            continue  # fully categorized (or empty car) -- not in this queue

        image_linked_count = stats["image_linked_count"]
        fully_done_count = stats["fully_done_count"]
        remaining = total_items - category_set_count
        entry = {
            "car": car_model,
            "total_items": total_items,
            "image_linked_count": image_linked_count,
            "category_set_count": category_set_count,
            "fully_done_count": fully_done_count,
            "remaining": remaining,
            **_queue_item_name_fields(stats, "missing_category_items", remaining),
        }

        if fully_done_count > 0 and fully_done_count < total_items:
            entry["tier"] = 1
            entry["tier_label"] = "Finish the gaps"
            tier1.append(entry)
        elif image_linked_count == total_items and category_set_count == 0:
            entry["tier"] = 2
            entry["tier_label"] = "Ready to tag"
            tier2.append(entry)
        else:
            entry["tier"] = 3
            entry["tier_label"] = "Needs category"
            tier3.append(entry)

    for bucket in (tier1, tier2, tier3):
        _sort_queue_bucket(bucket, "remaining")
    if _training_sort_by_interest():     # most-opened cars first inside each tier; the tiers themselves stay as they were
        interest_scores = _training_interest_scores()
        tier1, tier2, tier3 = (_order_cars_by_interest(bucket, interest_scores) for bucket in (tier1, tier2, tier3))

    return jsonify({
        "cars": tier1 + tier2 + tier3,
        "secondary_sort": "remaining (uncategorized) item count, descending, then car name ascending",
    })


@app.route("/api/needs_image_matching_queue")
@admin_required
def needs_image_matching_queue():
    """Prioritized "Needs Image Matching" work queue. Tiers, in priority
    order:

      Tier 1 "Finish the gaps" -- the same fully_done_count > 0 AND <
        total_items signal as needs_category_queue()'s Tier 1 (shared across
        both queues).
      Tier 2 "Has category, needs image" (restored) -- every item already
        has a category (category_set_count == total_items) but the car
        still has zero fully-done items, i.e. zero images linked either.
        Previously deprioritized as rare; brought back as its own bucket
        between "finish the gaps" and the general remaining-items tier.
      Tier 3 -- everything else still missing at least one image (no
        category progress either, or some other partial state).

    Secondary sort within each tier: remaining (unmatched) item count,
    descending, then car name ascending.

    Each car entry also carries "items" (up to QUEUE_ITEM_NAME_DISPLAY_CAP
    real stock item names still missing an image) and "items_more" (how
    many beyond that cap), so the dashboard can show specifics without a
    click-through (Part 3 of the queue restructure).
    """
    load_error = ensure_data_loaded()
    if load_error:
        return jsonify({"error": load_error}), 500

    stats_by_car = _compute_car_completion_stats()
    tier1, tier2, tier3 = [], [], []
    for car_model, stats in stats_by_car.items():
        total_items = stats["total_items"]
        image_linked_count = stats["image_linked_count"]
        if total_items <= 0 or image_linked_count >= total_items:
            continue  # every item already has an image (or empty car)

        category_set_count = stats["category_set_count"]
        fully_done_count = stats["fully_done_count"]
        remaining = total_items - image_linked_count
        entry = {
            "car": car_model,
            "total_items": total_items,
            "image_linked_count": image_linked_count,
            "category_set_count": category_set_count,
            "fully_done_count": fully_done_count,
            "remaining": remaining,
            **_queue_item_name_fields(stats, "missing_image_items", remaining),
        }

        if fully_done_count > 0 and fully_done_count < total_items:
            entry["tier"] = 1
            entry["tier_label"] = "Finish the gaps"
            tier1.append(entry)
        elif category_set_count >= total_items:
            entry["tier"] = 2
            entry["tier_label"] = "Has category, needs image"
            tier2.append(entry)
        else:
            entry["tier"] = 3
            entry["tier_label"] = "Needs image matching"
            tier3.append(entry)

    for bucket in (tier1, tier2, tier3):
        _sort_queue_bucket(bucket, "remaining")
    if _training_sort_by_interest():     # most-opened cars first inside each tier; the tiers themselves stay as they were
        interest_scores = _training_interest_scores()
        tier1, tier2, tier3 = (_order_cars_by_interest(bucket, interest_scores) for bucket in (tier1, tier2, tier3))

    return jsonify({
        "cars": tier1 + tier2 + tier3,
        "secondary_sort": "remaining (unmatched) item count, descending, then car name ascending",
    })


@app.route("/api/resolve_car_from_folder")
@admin_required
def resolve_car_from_folder():
    folder = (request.args.get("folder") or "").strip()
    if not folder:
        return jsonify({"car": None})
    # reuse internal hinting logic to map folder names to car models
    hint = _resolve_car_model_hint({"car_folder": folder})
    return jsonify({"car": hint})


@app.route("/admin/accounts")
@admin_required
@accounts_access_required(is_page=True)
def admin_accounts():
    status_message = (request.args.get("status") or "").strip()
    error_message = (request.args.get("error") or "").strip()
    return render_template(
        "accounts.html",
        status_message=status_message,
        error_message=error_message,
    )


@app.route("/admin/accounts/unlock", methods=["POST"])
@admin_required
def admin_accounts_unlock():
    if not _accounts_password_configured():
        return jsonify({
            "error": "Accounts panel is not configured. Set ACCOUNTS_ACCESS_PASSWORD in .env once to set the initial password -- it can be changed from Manage Accounts after that."
        }), 403

    next_url = _safe_next_url(request.form.get("next"))
    submitted_password = (request.form.get("password") or "").strip()

    rate_limit_key = f"accounts:{session.get('username', '')}"
    if not _check_login_rate_limit(rate_limit_key):
        return render_template(
            "accounts_unlock.html",
            error="Too many attempts. Please try again later.",
            next_url=next_url,
        ), 429

    if not _accounts_password_matches(submitted_password):
        return render_template(
            "accounts_unlock.html",
            error="Incorrect password.",
            next_url=next_url,
        ), 401

    session["accounts_unlocked"] = True
    session["accounts_unlocked_version"] = db.get_accounts_password_version()
    return redirect(next_url)


@app.route("/admin/accounts/change_password", methods=["POST"])
@admin_required
@accounts_access_required
def admin_accounts_change_password():
    """Changes the Manage Accounts gate password itself (app_settings.
    accounts_password) -- requires the CURRENT password even though this
    route already sits behind accounts_access_required (an unlocked
    session could otherwise be left open on a shared machine and used to
    silently change the password without whoever set it noticing)."""
    payload = request.get_json(silent=True) or request.form or {}
    current_password = (payload.get("current_password") or "").strip()
    new_password = (payload.get("new_password") or "").strip()

    if not _accounts_password_matches(current_password):
        return jsonify({"success": False, "error": "Current password is incorrect."}), 401
    if not new_password:
        return jsonify({"success": False, "error": "New password is required."}), 400
    if new_password == db.get_accounts_password():
        return jsonify({"success": False, "error": "New password must be different from the current one."}), 400

    try:
        db.set_accounts_password(new_password)
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400

    logger.info("Accounts panel password changed by user_id=%s", _current_user_id())
    return jsonify({"success": True, "message": "Accounts password updated."})


@app.route("/admin/reset_customer_access_code/<int:user_id>", methods=["POST"])
@admin_required
@accounts_access_required
def admin_reset_customer_access_code(user_id):
    """Admin sets a new access code for a dealer who's forgotten theirs --
    the practical "forgot password" path for dealers, who have no
    self-service recovery of their own (this app has no email/SMS to send
    a reset link to). The dealer is then told the new code out of band
    (phone/WhatsApp), same as how their account was created in the first
    place."""
    payload = request.get_json(silent=True) or request.form or {}
    new_access_code = (payload.get("access_code") or "").strip()
    if not new_access_code:
        return jsonify({"success": False, "error": "New access code is required."}), 400

    row = db.get_user_by_id(user_id)
    if not row:
        return jsonify({"success": False, "error": "Account not found."}), 404
    if row.get("role") != "customer":
        return jsonify({"success": False, "error": "Only dealer accounts can be reset here."}), 400

    try:
        db.update_access_code(user_id, new_access_code)
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    _session_state_cache_clear()

    db.log_account_action(user_id, "access_code_reset", _current_user_id())
    return jsonify({"success": True, "message": f"Access code for '{row['username']}' updated."})


@app.route("/admin/create_user", methods=["POST"])
@admin_required
@accounts_access_required
def admin_create_user():
    payload = request.get_json(silent=True) or request.form or {}
    username = (payload.get("username") or "").strip()
    access_code = (payload.get("access_code") or "").strip()

    if not username:
        return jsonify({"success": False, "error": "username is required"}), 400
    if not access_code:
        return jsonify({"success": False, "error": "access code is required"}), 400

    try:
        created_user = db.create_customer_user(username, access_code)
    except ValueError as exc:
        message = str(exc)
        status = 409 if "exists" in message.lower() else 400
        return jsonify({"success": False, "error": message}), status

    db.log_account_action(created_user["id"], "created", _current_user_id())

    return jsonify({
        "success": True,
        "message": f"Account '{created_user['username']}' created successfully",
        "user": {
            "id": created_user["id"],
            "username": created_user["username"],
            "role": created_user.get("role", "customer"),
            "status": "active",
            "created_at": created_user.get("created_at"),
        },
    }), 200


@app.route("/admin/get_all_customers")
@admin_required
@accounts_access_required
def admin_get_all_customers():
    customers = db.get_all_customers_with_details()
    return jsonify([
        {
            "id": customer["id"],
            "username": customer["username"],
            "access_code": customer.get("access_code"),
            "status": "active" if customer.get("is_active", 1) else "paused",
            "is_active": bool(customer.get("is_active", 1)),
            "created_at": customer.get("created_at"),
            "last_login": customer.get("last_login"),
            "last_active_at": customer.get("last_active_at"),
        }
        for customer in customers
    ])


IST_OFFSET = timedelta(hours=5, minutes=30)
ACTIVITY_STATS_DEFAULT_DAYS = 30
ACTIVITY_STATS_MAX_DAYS = ACTIVITY_RETENTION_DAYS          # raw ranges: 1 .. raw window
# Ranges beyond the raw window come from the permanent summaries (key -> days back, None = all time).
ACTIVITY_LONG_RANGES = {"6m": 183, "1y": 365, "all": None}
ACTIVITY_WEEKLY_ABOVE_DAYS = 120    # long ranges are shown one bar per week above this


# Measured with ~100,000 synthetic rows, a 60-day query takes about 1.4 s, so a repeated click (or a few admins
# opening the panel) must not repeat it: one short-lived entry per (range, dealer, IST date), bounded.
USAGE_CACHE_TTL_SECONDS = 60
USAGE_CACHE_MAX_ENTRIES = 64
_usage_cache = {}
_usage_cache_lock = threading.Lock()


def _usage_cache_clear():
    with _usage_cache_lock:
        _usage_cache.clear()


def _usage_cached(key, build):
    now = time.monotonic()
    with _usage_cache_lock:
        hit = _usage_cache.get(key)
        if hit and now - hit[0] < USAGE_CACHE_TTL_SECONDS:
            return hit[1]
    payload = build()
    with _usage_cache_lock:
        for k in [k for k, (t, _p) in _usage_cache.items() if now - t >= USAGE_CACHE_TTL_SECONDS]:
            del _usage_cache[k]
        while len(_usage_cache) >= USAGE_CACHE_MAX_ENTRIES:
            del _usage_cache[min(_usage_cache, key=lambda k: _usage_cache[k][0])]
        _usage_cache[key] = (now, payload)
    return payload


def _usage_assemble(days, user_id, first_day, agg, visits_by_day, source, granularity, reduced, note, range_key):
    """Shared by the raw and the summary path: turns aggregates into the panel's JSON."""
    try:
        started = activity_insights.first_tracked_day()
    except Exception:
        started = None
    if started and started > first_day:
        first_day = min(started, agg["last_day"])
    if granularity == "week":
        day_labels, d = [], first_day - timedelta(days=first_day.weekday())
        while d <= agg["last_day"]:
            day_labels.append(d.isoformat())
            d += timedelta(days=7)
    else:
        day_labels = [(first_day + timedelta(days=i)).isoformat() for i in range((agg["last_day"] - first_day).days + 1)]
    by_day = {d: (actions, users) for d, actions, users in agg["daily"]}

    hours = None
    if agg["hours"] is not None:
        hours = [0] * 24
        for h, n in agg["hours"]:
            hours[int(h)] = int(n)

    users = {}
    for uid_, username, action, n in agg["per_user"]:
        u = users.setdefault(uid_, {"user_id": uid_, "username": username, "total": 0, "by_action": {}})
        if action:
            u["by_action"][action] = int(n)
            u["total"] += int(n)
    per_user = sorted(users.values(), key=lambda u: (-u["total"], u["username"].lower()))

    total_actions = sum(a for a, _ in by_day.values())
    peak_hour = max(range(24), key=lambda h: (hours[h], -h)) if (total_actions and hours is not None) else None
    return {
        "days": days,
        "range": range_key,
        "source": source,
        "granularity": granularity,
        "reduced": reduced,
        "note": note,
        "user_id": user_id,
        "summary": {
            "total_actions": total_actions,
            "active_users": sum(1 for u in per_user if u["total"] > 0),
            "total_users": len(per_user),
            "visits": sum(visits_by_day.values()),
            "peak_hour_ist": peak_hour,
        },
        "daily": [{
            "date": d,
            "active_users": by_day.get(d, (0, 0))[1],
            "actions": by_day.get(d, (0, 0))[0],
            "visits": visits_by_day.get(d, 0),
        } for d in day_labels],
        "hourly": hours,
        "per_user": per_user,
        "top_cars": None if agg["cars"] is None else [{"name": n, "count": c} for n, c in agg["cars"]],
        "top_searches": None if agg["searches"] is None else [{"query": q, "count": c} for q, c in agg["searches"]],
    }


def _usage_insights(first_day, last_day, user_id, range_key):
    """Weekday heatmap, Sunday comparison, new vs returning, dormant dealers, previous period
    (activity_insights.py). Finished days only. A failure here hides those panels, never the charts."""
    try:
        activity_tiers.ensure_summaries(quick=True)
        return activity_insights.build(first_day, last_day, user_id, compare=(range_key != "all"))
    except Exception as exc:
        logger.warning("usage insights failed (%s)", type(exc).__name__)
        return {}


def _usage_from_raw(days, user_id):
    now_ist = datetime.now(timezone.utc).replace(tzinfo=None) + IST_OFFSET
    first_day = now_ist.date() - timedelta(days=days - 1)
    start_utc = (datetime.combine(first_day, datetime.min.time()) - IST_OFFSET).isoformat(timespec="seconds")
    agg = db.get_activity_stats(start_utc, user_id)
    agg["last_day"] = now_ist.date()
    result = _usage_assemble(days, user_id, first_day, agg, dict(agg["visits"]), "raw", "day", [], "", None)
    result["insights"] = _usage_insights(first_day, now_ist.date(), user_id, None)
    return result


def _usage_from_summaries(range_key, user_id):
    today = activity_tiers.ist_today()
    yesterday = today - timedelta(days=1)
    try:   # only does work when a finished day has not been summarised yet
        activity_tiers.ensure_summaries(quick=True)
    except Exception as exc:
        logger.warning("activity summaries catch-up failed (%s)", type(exc).__name__)
    back = ACTIVITY_LONG_RANGES[range_key]
    if back is None:
        earliest = activity_tiers.first_summarised_day()
        first_day = datetime.strptime(earliest, "%Y-%m-%d").date() if earliest else yesterday
    else:
        first_day = today - timedelta(days=back - 1)
    try:   # a year range on a young system is only as long as the tracking, so it is judged (daily/weekly) by that
        started = activity_insights.first_tracked_day()
    except Exception:
        started = None
    if started and started > first_day:
        first_day = started
    first_day = min(first_day, yesterday)
    days = (yesterday - first_day).days + 1
    weekly = days > ACTIVITY_WEEKLY_ABOVE_DAYS
    agg = activity_tiers.get_summary_stats(first_day.isoformat(), yesterday.isoformat(), user_id, weekly=weekly)
    agg["last_day"] = yesterday
    visits_by_day = {d: int(v or 0) for d, _a, _u, v in agg["daily"]}
    agg["daily"] = [(d, int(a or 0), int(u or 0)) for d, a, u, _v in agg["daily"]]
    reduced = ["visit_detail"]
    if agg["hours"] is None:
        reduced.append("busiest_hours")
    if agg["cars"] is None:
        reduced += ["top_cars", "top_searches"]
    note = (f"Long range: built from the permanent daily summaries (up to yesterday, not today). "
            f"Reduced: no per-visit or per-search detail older than {ACTIVITY_RETENTION_DAYS} days"
            + ("; busiest hours and top cars/searches are not available for a single dealer" if user_id is not None else
               "; top cars and searches are each month's top 50 added together, so approximate")
            + ("; one bar per week" if weekly else "") + ".")
    result = _usage_assemble(days, user_id, first_day, agg, visits_by_day, "summary", "week" if weekly else "day", reduced, note, range_key)
    result["insights"] = _usage_insights(first_day, yesterday, user_id, range_key)
    return result


@app.route("/admin/user_activity_stats")
@admin_required
@accounts_access_required
def admin_user_activity_stats():
    """Read-only aggregates for the Usage Charts panel (compact JSON only,
    never raw rows). Days are IST calendar days ending today. ?days=N (1..raw window)
    reads the raw rows; ?range=6m|1y|all reads the permanent summaries."""
    range_key = request.args.get("range", "").strip().lower()
    if range_key and range_key not in ACTIVITY_LONG_RANGES:
        return jsonify({"error": "invalid range"}), 400
    try:
        days = int(request.args.get("days", ""))
    except (TypeError, ValueError):
        days = ACTIVITY_STATS_DEFAULT_DAYS
    days = max(1, min(days, ACTIVITY_STATS_MAX_DAYS))

    user_id = None
    raw_user = request.args.get("user_id")
    if raw_user not in (None, ""):
        try:
            user_id = int(raw_user)
        except ValueError:
            return jsonify({"error": "invalid user_id"}), 400
        try:
            exists = db.user_exists(user_id)
        except Exception as exc:
            logger.warning("usage stats failed (%s)", type(exc).__name__)
            return jsonify({"error": "Could not load usage stats"}), 500
        if not exists:
            return jsonify({"error": "invalid user_id"}), 400

    try:
        today_key = activity_tiers.ist_today().isoformat()
        if range_key:
            payload = _usage_cached(("summary", range_key, user_id, today_key), lambda: _usage_from_summaries(range_key, user_id))
        else:
            payload = _usage_cached(("raw", days, user_id, today_key), lambda: _usage_from_raw(days, user_id))
        return jsonify(payload)
    except Exception as exc:
        logger.warning("usage stats failed (%s)", type(exc).__name__)
        return jsonify({"error": "Could not load usage stats"}), 500


@app.route("/admin/user_activity/<int:user_id>")
@admin_required
@accounts_access_required
def admin_user_activity(user_id):
    """Admin-only: a user's last ~50 actions grouped into visits."""
    data = db.get_recent_user_activity(user_id, limit=50)
    if data is None:
        return jsonify({"error": "user not found"}), 404
    return jsonify({
        "username": data["user"]["username"],
        "last_active_at": data["user"].get("last_active_at"),
        "visits": group_activity_into_visits(data["rows"]),
    })


@app.route("/admin/toggle_user_status/<int:user_id>", methods=["POST"])
@admin_required
@accounts_access_required
def admin_toggle_user_status(user_id):
    try:
        updated_user = db.toggle_customer_active_status(user_id)
    except ValueError as exc:
        message = str(exc)
        status = 404 if "not found" in message.lower() else 400
        return jsonify({"success": False, "error": message}), status
    _session_state_cache_clear()

    is_active = bool(updated_user.get("is_active"))
    action = "resumed" if is_active else "paused"
    db.log_account_action(user_id, action, _current_user_id())
    return jsonify({
        "success": True,
        "message": f"Account '{updated_user['username']}' {action}",
        "user_id": user_id,
        "is_active": is_active,
    })


@app.route("/admin/set_all_customer_status", methods=["POST"])
@admin_required
@accounts_access_required
def admin_set_all_customer_status():
    payload = request.get_json(silent=True) or request.form or {}
    is_active = bool(payload.get("is_active", True))
    updated_count = db.set_all_customer_active_status(is_active)
    _session_state_cache_clear()
    action = "resumed" if is_active else "paused"
    db.log_account_action(None, f"bulk_{action}", _current_user_id())
    return jsonify({
        "success": True,
        "message": f"{updated_count} account{'s' if updated_count != 1 else ''} {action}",
        "is_active": is_active,
        "updated_count": updated_count,
    })


@app.route("/admin/delete_user/<int:user_id>", methods=["POST"])
@admin_required
@accounts_access_required
def admin_delete_user(user_id):
    try:
        deleted_user = db.delete_customer_user(user_id)
    except ValueError as exc:
        message = str(exc)
        status = 404 if "not found" in message.lower() else 400
        return jsonify({"success": False, "error": message}), status
    _session_state_cache_clear()

    # account_logs.user_id is a real foreign key into users(id); the row
    # this would reference is the one just deleted above (ON DELETE SET
    # NULL only rewrites EXISTING log rows when their user is deleted --
    # it doesn't let a brand-new INSERT reference an id that's already
    # gone). That made this always raise an unhandled IntegrityError after
    # a successful delete: the delete had already committed, so the
    # account really was gone, but the request then 500'd with Flask's
    # default HTML error page instead of the JSON response the frontend
    # expected -- which is what its response.json() call choked on.
    # Reproduced and confirmed directly against a real (throwaway) row
    # before this fix. Logging is best-effort here on purpose: the delete
    # already succeeded and must be reported as such regardless of
    # whether the audit-log entry for it can be written.
    try:
        db.log_account_action(None, "deleted", _current_user_id())
    except Exception:
        logger.exception("Failed to log account deletion for former user_id=%s", user_id)

    return jsonify({
        "success": True,
        "message": f"Account '{deleted_user['username']}' deleted successfully",
        "user_id": user_id,
    })


# ---------- Training Mode: cars that people open most come first ----------
# Only the ORDER of Training Mode's lists changes (the unmapped-image queue and the work-queue cars inside each
# tier); no field is added, and matching, saving and suggestions are untouched. A car's score is how often it was
# opened in the last 30 IST days (dealers, plus admins unless the Stock Management "include admin" setting is off).
# With no interest recorded at all, or with ?sort=original, the order is exactly the one it always was.
_train_folder_cars = {"ref": None, "size": -1, "norm": [], "by_folder": {}}


def _training_sort_by_interest():
    return request.args.get("sort", "") != "original"


def _training_interest_scores():
    """{car_key: opens in the last 30 days} from the Usage Charts' activity log (ONE aggregated query); {} when
    there is none."""
    try:
        with db.get_connection() as conn:
            return {key: count for key, count in _stock_car_interest(conn, bool(_stock_mgmt_settings(conn)["include_admin"])).items() if count > 0}
    except Exception as exc:
        logger.warning("training order by interest unavailable (%s)", type(exc).__name__)
        return {}


def _order_cars_by_interest(entries, scores):
    """Stable: cars with interest first (most opened first), everything else after, each group in its old order."""
    if not scores:
        return entries
    return sorted(entries, key=lambda entry: -scores.get(_stock_item_key(entry.get("car")), 0))


def _training_folder_to_car_keys(folders):
    """{folder: car_key} the same way Training Mode already finds the car for an image's folder (an explicit folder
    mapping first, else the first car whose name contains or is contained in the folder name), looked up once per
    distinct folder instead of once per image."""
    cache = _train_folder_cars
    if cache["ref"] is not CAR_GROUPS or cache["size"] != len(CAR_GROUPS):
        cache.update(ref=CAR_GROUPS, size=len(CAR_GROUPS), by_folder={},
                     norm=[(car, _normalize_text(car)) for car in CAR_GROUPS if _normalize_text(car)])
    with db.get_connection() as conn:
        explicit = {row[0]: row[1] for row in conn.execute("SELECT folder_name, car_model_name FROM folder_car_mapping")}
    found = {}
    for folder in folders:
        car = explicit.get(folder)
        if not car:
            if len(cache["by_folder"]) >= 5000:
                cache["by_folder"].clear()
            if folder not in cache["by_folder"]:
                folder_norm = _normalize_text(folder)
                cache["by_folder"][folder] = next(
                    (car_name for car_name, car_norm in cache["norm"] if car_norm in folder_norm or folder_norm in car_norm), None)
            car = cache["by_folder"][folder]
        found[folder] = _stock_item_key(car) if car else None
    return found


def _order_images_by_interest(images, scores):
    if not scores or not images:
        return images
    car_of = _training_folder_to_car_keys({image.get("car_folder") or "" for image in images})
    return sorted(images, key=lambda image: -scores.get(car_of.get(image.get("car_folder") or ""), 0))


def _unmapped_images_for_queue(limit):
    """The unmapped-image queue: the old query, or -- when there is interest data -- all unmapped images in the
    new order cut to the same limit."""
    scores = _training_interest_scores() if _training_sort_by_interest() else {}
    if not scores:
        return db.get_unmapped_images(limit=limit)
    ordered = _order_images_by_interest(db.get_unmapped_images(limit=None), scores)
    return ordered[:limit] if limit is not None else ordered


@app.route("/train")
@admin_required
def train():
    load_error = ensure_data_loaded()
    if load_error:
        return jsonify({"error": load_error}), 500

    initial_image = None
    image_id = request.args.get("image_id", type=int)
    stock_item = request.args.get("stock_item", default="")
    car = request.args.get("car", default="")

    if image_id:
        initial_image = db.get_image_by_id(image_id)
    if initial_image is None:
        queue_head = _unmapped_images_for_queue(1)      # the first image of the queue in the chosen order
        initial_image = queue_head[0] if queue_head else db.get_next_unmapped_image()

    return render_template(
        "train.html",
        queue_sort="interest" if _training_sort_by_interest() else "original",
        initial_image=initial_image,
        target_stock_item=stock_item,
        target_car=car,
        ss_image_folders=db.get_image_folders(),
        mapping_stats=db.get_mapping_stats(),
        category_stats=_compute_category_completion_stats(),
        selected_role=_current_role(),
        max_image_size=Config.MAX_IMAGE_SIZE,
        allowed_image_extensions=sorted(Config.ALLOWED_IMAGE_EXTENSIONS),
    )


@app.route("/bulk_match")
@admin_required
def bulk_match():
    return render_template("bulk_match.html")


@app.route("/api/search_all_stock_items")
@admin_required
def search_all_stock_items():
    load_error = ensure_data_loaded()
    if load_error:
        return jsonify({"error": load_error}), 500

    query = (request.args.get("q") or "").strip()
    type_filter = (request.args.get("type") or "").strip()
    color_filter = (request.args.get("color") or "").strip()

    items = _load_training_hierarchy_items()

    if type_filter or color_filter:
        type_norm = normalize_text(type_filter)
        color_norm = normalize_text(color_filter)
        matched = []
        for item in items:
            item_type, item_colors = extract_type_and_color(item.get("stock_item_name", ""))
            if type_norm and normalize_text(item_type or "") != type_norm:
                continue
            if color_norm and normalize_text("-".join(item_colors)) != color_norm:
                continue
            matched.append(item)
    else:
        normalized_query = normalize_text(query)
        matched = [
            item for item in items
            if normalized_query and normalized_query in normalize_text(item.get("stock_item_name", ""))
        ]

    seen = set()
    deduped = []
    for item in matched:
        key = (normalize_text(item.get("car_model", "")), normalize_text(item.get("stock_item_name", "")))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)

    result_limit = 500
    truncated = len(deduped) > result_limit
    limited = deduped[:result_limit]

    # Reuses the same mapping lookup db.get_mappings_for_stock_items() that
    # _build_design_payload() uses, batched instead of one query per item —
    # same underlying query as db.get_mapping_for_stock_item() (used by
    # /get_current_mapping_image), just the many-items form of it.
    mapping_lookup = db.get_mappings_for_stock_items([item.get("stock_item_name", "") for item in limited])

    results = []
    for item in limited:
        stock_item_name = item.get("stock_item_name", "")
        mapping = mapping_lookup.get(_normalize_lookup_key(stock_item_name))
        results.append({
            "stock_item_name": stock_item_name,
            "car_model": item.get("car_model", ""),
            "is_mapped": bool(mapping and mapping.get("image_id")),
            "mapped_image_id": mapping.get("image_id") if mapping else None,
        })

    return jsonify({
        "results": results,
        "count": len(results),
        "total_matches": len(deduped),
        "truncated": truncated,
    })


@app.route("/api/list_product_categories")
@admin_required
def list_product_categories():
    load_error = ensure_data_loaded()
    if load_error:
        return jsonify({"error": load_error}), 500
    return jsonify(_get_product_categories())


@app.route("/admin/bulk_confirm_mapping", methods=["POST"])
@admin_required
def bulk_confirm_mapping():
    payload = request.get_json(silent=True) or {}
    try:
        image_id = int(payload.get("image_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "image_id is required"}), 400

    stock_items = payload.get("stock_items")
    if not isinstance(stock_items, list) or not stock_items:
        return jsonify({"error": "stock_items must be a non-empty list"}), 400

    confirmed_count = 0
    failed = []
    stats = db.get_mapping_stats()

    for raw_stock_item in stock_items:
        stock_item_name = str(raw_stock_item or "").strip()
        if not stock_item_name:
            failed.append({"stock_item": raw_stock_item, "reason": "empty stock item name"})
            continue
        try:
            result = _confirm_mapping_core(image_id, stock_item_name, confirmed_by="human")
            confirmed_count += 1
            stats = result["stats"]
        except ValueError as exc:
            failed.append({"stock_item": stock_item_name, "reason": str(exc)})
        except Exception as exc:
            logger.exception("bulk_confirm_mapping failed for stock_item=%s", stock_item_name)
            failed.append({"stock_item": stock_item_name, "reason": str(exc)})

    return jsonify({
        "confirmed_count": confirmed_count,
        "failed": failed,
        "stats": stats,
    })


@app.route("/admin/assign_category", methods=["POST"])
@admin_required
def assign_category():
    """Bulk-assigns (last-write-wins, see design_categories table/Part 1) a
    material-tier category to every stock item name in the request. Unlike
    image-to-stock-item mapping, this isn't scoped to a single image_id --
    it's driven by the car-scoped "Assign Category" selection mode in
    index.html (see Part 2's /api/get_all_items_for_car), so many stock
    items are tagged in one call."""
    payload = request.get_json(silent=True) or {}
    category = str(payload.get("category") or "").strip()
    stock_item_names = payload.get("stock_item_names")

    if not db.category_exists(category):
        return jsonify({"error": f"category '{category}' does not exist"}), 400
    if not isinstance(stock_item_names, list) or not stock_item_names:
        return jsonify({"error": "stock_item_names must be a non-empty list"}), 400

    admin_user_id = _current_user_id()
    assigned_names = []
    failed = []
    for raw_name in stock_item_names:
        stock_item_name = str(raw_name or "").strip()
        if not stock_item_name:
            continue
        try:
            db.upsert_design_category(stock_item_name, category, admin_user_id)
            assigned_names.append(stock_item_name)
        except ValueError as exc:
            failed.append({"stock_item": stock_item_name, "reason": str(exc)})

    if assigned_names:
        _invalidate_queue_stats_cache()

    # There's no dedicated admin-action audit table for anything other than
    # user-account lifecycle events (account_logs is FK'd to a target
    # users.id row, which a stock item category assignment has no
    # equivalent of) -- logger.info() is the established pattern this
    # codebase already uses for other auditable admin/operational actions
    # (full refresh, stock updates; see logger.info calls elsewhere in this
    # file), so this follows that precedent instead of forcing a fit into
    # account_logs.
    logger.info(
        "Category '%s' assigned to %d item(s) by user_id=%s: %s",
        category, len(assigned_names), admin_user_id, assigned_names,
    )

    # Fire-and-forget pre-generation of the badged share variant (Part 7B)
    # for every just-tagged item that already has a mapped image, so the
    # cache is warm before anyone shares it -- runs on a background daemon
    # thread precisely so this response doesn't wait on however many images
    # need badging. Items with no mapped image yet have nothing to
    # pre-generate; get_share_image_badged() still builds on first request
    # either way (this is a pure optimization, not a correctness dependency).
    if assigned_names:
        mapping_lookup = db.get_mappings_for_stock_items(assigned_names)
        image_ids = [m["image_id"] for m in mapping_lookup.values() if m.get("image_id")]
        if image_ids:
            threading.Thread(target=_pregenerate_badged_images, args=(image_ids,), daemon=True).start()

    return jsonify({
        "assigned_count": len(assigned_names),
        "category": category,
        "failed": failed,
    })


@app.route("/api/categories")
def list_categories():
    """Live category list -- {name, abbreviation, sort_order} in display
    order. Read-only and not admin-gated (unlike every mutation route below):
    the on-thumbnail ribbon and category badge are visible to customers too
    (see _build_design_payload()'s comment), so this needs to be reachable by
    any logged-in role, not just admin. Used by index.html to rebuild the
    ribbon abbreviation map and the "Assign Category" picker immediately
    after a Category Settings change, without a full page reload (Part 5.7)."""
    return jsonify({"categories": db.get_all_categories()})


@app.route("/admin/categories/add", methods=["POST"])
@admin_required
def add_category_route():
    payload = request.get_json(silent=True) or {}
    name = str(payload.get("name") or "").strip()
    try:
        category = db.add_category(name)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    _invalidate_queue_stats_cache()
    logger.info("Category '%s' added by user_id=%s", category["name"], _current_user_id())
    return jsonify({"category": category})


@app.route("/admin/categories/<string:name>/usage")
@admin_required
def category_usage(name):
    """Preview step (Part 3.3) -- how many items currently carry this
    category, so the frontend can show the real affected-item count in the
    delete warning before the admin confirms anything."""
    if not db.category_exists(name):
        return jsonify({"error": f"category '{name}' does not exist"}), 404
    return jsonify({"name": name, "affected_count": db.count_items_for_category(name)})


@app.route("/admin/categories/rename", methods=["POST"])
@admin_required
def rename_category_route():
    payload = request.get_json(silent=True) or {}
    old_name = str(payload.get("old_name") or "").strip()
    new_name = str(payload.get("new_name") or "").strip()

    if not db.category_exists(old_name):
        return jsonify({"error": f"category '{old_name}' does not exist"}), 404
    if not new_name:
        return jsonify({"error": "new_name is required"}), 400

    # A DIFFERENT existing category (case-insensitive) blocks a direct
    # rename -- the frontend needs to offer a merge instead (Part 3.2).
    # Renaming to the exact same name only with different casing (e.g. "Saka"
    # -> "SAKA") is not a conflict with a different category, so that still
    # goes through the normal rename path below.
    conflict = db.find_category_by_name_ci(new_name, exclude_name=old_name)
    if conflict:
        return jsonify({
            "conflict": True,
            "existing_name": conflict["name"],
            "affected_count": db.count_items_for_category(old_name),
        })

    try:
        affected = db.rename_category(old_name, new_name)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    _invalidate_queue_stats_cache()
    logger.info(
        "Category '%s' renamed to '%s' by user_id=%s (%d item(s) affected)",
        old_name, new_name, _current_user_id(), affected,
    )
    if affected:
        _regenerate_badges_for_stock_items(_stock_item_names_for_category(new_name), category_name=new_name)

    return jsonify({"category": new_name, "affected_count": affected})


@app.route("/admin/categories/merge", methods=["POST"])
@admin_required
def merge_categories_route():
    payload = request.get_json(silent=True) or {}
    source_name = str(payload.get("source_name") or "").strip()
    target_name = str(payload.get("target_name") or "").strip()

    if not db.category_exists(source_name):
        return jsonify({"error": f"category '{source_name}' does not exist"}), 404
    if not db.category_exists(target_name):
        return jsonify({"error": f"category '{target_name}' does not exist"}), 404

    try:
        affected = db.merge_categories(source_name, target_name)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    _invalidate_queue_stats_cache()
    logger.info(
        "Category '%s' merged into '%s' by user_id=%s (%d item(s) affected)",
        source_name, target_name, _current_user_id(), affected,
    )
    if affected:
        _regenerate_badges_for_stock_items(_stock_item_names_for_category(target_name), category_name=target_name)

    return jsonify({"category": target_name, "affected_count": affected})


@app.route("/admin/categories/delete", methods=["POST"])
@admin_required
def delete_category_route():
    payload = request.get_json(silent=True) or {}
    name = str(payload.get("name") or "").strip()

    if not db.category_exists(name):
        return jsonify({"error": f"category '{name}' does not exist"}), 404

    try:
        affected_names = db.delete_category(name)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    _invalidate_queue_stats_cache()
    logger.info(
        "Category '%s' deleted by user_id=%s (%d item(s) reverted to uncategorized)",
        name, _current_user_id(), len(affected_names),
    )

    # The now-uncategorized items have nothing left to badge -- clean up
    # (not regenerate) their stale cached badge files synchronously (plain
    # filesystem deletes, fast enough not to need a background thread).
    if affected_names:
        mapping_lookup = db.get_mappings_for_stock_items(affected_names)
        for mapping in mapping_lookup.values():
            image_id = mapping.get("image_id")
            if image_id:
                _remove_badge_cache_for_image(image_id)

    return jsonify({"category": name, "affected_count": len(affected_names)})


def _stock_item_names_for_category(category_name):
    """All stock_item_name values currently tagged with category_name --
    used to scope badge regeneration to exactly the items a rename/merge/
    abbreviation-override just affected."""
    with db.get_connection() as conn:
        rows = conn.execute(
            "SELECT stock_item_name FROM design_categories WHERE category = ?", (category_name,)
        ).fetchall()
    return [row["stock_item_name"] for row in rows]


@app.route("/admin/categories/regen_status")
@admin_required
def category_badge_regen_status():
    """Polling endpoint for the "Updating N of M images..." indicator
    (see _BADGE_REGEN_STATUS above) -- purely informational. Badges are
    already guaranteed correct on every request regardless of this job's
    progress (see _get_category_info_for_image()/_ensure_badged_share_cached()),
    so `show` only gates whether a UI is worth displaying, never anything
    that blocks Share Images or any other action."""
    status = _badge_regen_status_snapshot()
    status["show"] = bool(status["running"] and status["total"] > _BADGE_REGEN_PROGRESS_THRESHOLD)
    return jsonify(status)


@app.route("/get_unmapped_images")
@admin_required
def get_unmapped_images_route():
    limit = _coerce_limit(request.args.get("limit", default=1, type=int), default_value=1)
    after = request.args.get("after", type=int)

    if after is not None:
        next_image = db.get_next_unmapped_image(after_image_id=after)
        images = [next_image] if next_image else []
    else:
        images = db.get_unmapped_images(limit=limit)

    return jsonify({
        "count": len(images),
        "first_image": images[0] if images else None,
        "images": images,
        "stats": db.get_mapping_stats(),
    })


@app.route("/train_images")
@admin_required
def train_images():
    # When a car folder is selected, return all images for that folder.
    # Without a folder filter, return only unmapped images (legacy behavior).
    folder = request.args.get("folder") or request.args.get("car")
    limit = _coerce_limit(request.args.get("limit", type=int), default_value=MAX_IMAGE_RESPONSE_LIMIT)

    try:
        if folder:
            images = db.get_images_by_folder(folder, limit=limit)
        else:
            images = _unmapped_images_for_queue(limit if limit is not None else None)
    except Exception:
        # fallback to safe behavior
        images = db.get_unmapped_images(limit=limit if limit is not None else MAX_IMAGE_RESPONSE_LIMIT)

    return jsonify({
        "count": len(images),
        "images": images,
        "stats": db.get_mapping_stats(),
    })


@app.route("/export_images", methods=["POST"])
@admin_required
def export_images():
    payload = request.get_json(silent=True) or request.form or {}
    raw_image_ids = payload.get("image_ids") or []

    if isinstance(raw_image_ids, str):
        raw_image_ids = [item for item in re.split(r"[\s,]+", raw_image_ids) if item]

    image_ids = []
    for value in raw_image_ids:
        try:
            image_ids.append(int(value))
        except (TypeError, ValueError):
            continue

    if not image_ids:
        return jsonify({"error": "image_ids is required"}), 400

    archive_buffer = BytesIO()
    exported_count = 0

    with zipfile.ZipFile(archive_buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for image_id in image_ids:
            image_record = db.get_image_by_id(image_id)
            if not image_record:
                continue

            file_path = _resolve_stored_image_path(image_record.get("filepath"))
            if not file_path:
                continue

            car_folder = re.sub(r"[^A-Za-z0-9._ -]+", "_", str(image_record.get("car_folder") or "images")).strip() or "images"
            image_name = re.sub(r"[^A-Za-z0-9._ -]+", "_", str(image_record.get("filename") or f"image_{image_id}")).strip() or f"image_{image_id}"
            extension = os.path.splitext(file_path)[1] or ".jpg"
            archive_name = f"{car_folder}/{image_id}_{image_name}{extension}"
            archive.write(file_path, arcname=archive_name)
            exported_count += 1

    if exported_count == 0:
        return jsonify({"error": "No image files were available for export"}), 404

    archive_buffer.seek(0)
    return send_file(
        archive_buffer,
        mimetype="application/zip",
        as_attachment=True,
        download_name="ss-images.zip",
    )


@app.route("/remove_mapping", methods=["POST"])
@admin_required
def remove_mapping():
    payload = request.get_json(silent=True) or request.form or {}
    image_id = None
    try:
        image_id = int(payload.get("image_id"))
    except (TypeError, ValueError):
        image_id = None

    if not image_id:
        return jsonify({"error": "image_id is required"}), 400

    image_record = db.get_image_by_id(image_id)
    if not image_record:
        return jsonify({"error": "image not found"}), 404

    removed = db.remove_mapping_by_image_id(image_id)
    if removed:
        _invalidate_queue_stats_cache()
    return jsonify({
        "status": "removed" if removed else "no_mapping",
        "removed": bool(removed),
        "image_id": image_id,
        "stats": db.get_mapping_stats(),
    })


def _confirm_mapping_core(image_id, stock_item_name, car_model="", confidence=1.0, confirmed_by="human"):
    """Save image_id -> stock_item_name and return {image_id, next_image, stats}.

    Shared by the manual /confirm_mapping route and the image upload route so
    both go through the exact same save/overwrite behavior.
    """
    image_record = db.get_image_by_id(image_id)
    if not image_record:
        raise ValueError("image not found")

    resolved_car_model = car_model or _resolve_car_model_hint(image_record) or image_record.get("car_folder")
    if stock_item_name not in ("", "__UNMATCHABLE__"):
        db.remove_mappings_for_stock_item(stock_item_name, exclude_image_id=image_id)
    db.add_mapping(image_id, stock_item_name, resolved_car_model, confidence, confirmed_by=confirmed_by)
    if resolved_car_model and confidence >= 1.0 and stock_item_name not in ("", "__UNMATCHABLE__"):
        db.add_folder_mapping(image_record.get("car_folder", ""), resolved_car_model)
    _invalidate_queue_stats_cache()

    return {
        "image_id": image_id,
        "next_image": db.get_next_unmapped_image(after_image_id=image_id),
        "stats": db.get_mapping_stats(),
    }


def _apply_confirm_category_update(stock_item_name, category_raw):
    """Optional category set/clear alongside a confirm-match/upload-image
    save (Training Mode's category picker, additive to the standalone
    Assign Category flow). Reuses upsert_design_category()/
    db.remove_design_category() for all validation and writes -- this only
    decides whether a write is even needed and reuses the same badge-
    regen/queue-cache-invalidation triggers assign_category() already uses.

    Returns None if nothing needed doing: category_raw is None (field
    omitted from the request -- keeps old callers like bulk_confirm_mapping
    byte-for-byte unchanged) or it already matches the item's current
    category (skips the write entirely so assigned_at/assigned_by aren't
    bumped for a no-op, which upsert_design_category would otherwise do).
    Otherwise returns {"changed": bool, "category": str|None, "error": str|None}
    describing the outcome, so the caller can report partial success if the
    mapping saved but this failed.
    """
    if category_raw is None:
        return None

    category = str(category_raw).strip()
    current_category = db.get_category_for_stock_item(stock_item_name)
    if category == (current_category or ""):
        return None

    admin_user_id = _current_user_id()
    try:
        if category:
            db.upsert_design_category(stock_item_name, category, admin_user_id)
        else:
            db.remove_design_category(stock_item_name)
    except ValueError as exc:
        return {"changed": False, "category": current_category, "error": str(exc)}
    except Exception:
        logger.exception("Category update failed for stock_item_name=%s", stock_item_name)
        return {"changed": False, "category": current_category, "error": "failed to save category"}

    _invalidate_queue_stats_cache()
    _regenerate_badges_for_stock_items([stock_item_name], category_name=category or None)
    return {"changed": True, "category": category or None, "error": None}


@app.route("/confirm_mapping", methods=["POST"])
@admin_required
def confirm_mapping():
    payload = request.get_json(silent=True) or request.form or {}
    image_id = None
    try:
        image_id = int(payload.get("image_id"))
    except Exception:
        image_id = None
    if not image_id:
        return jsonify({"error": "image_id is required"}), 400

    stock_item_name = payload.get("stock_item_name", "")
    confidence = payload.get("confidence", 1.0)
    confirmed_by = payload.get("confirmed_by", "human")
    car_model = payload.get("car_model", "")

    try:
        confidence = float(confidence)
    except (TypeError, ValueError):
        confidence = 1.0

    try:
        result = _confirm_mapping_core(image_id, stock_item_name, car_model=car_model, confidence=confidence, confirmed_by=confirmed_by)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 404

    response = {
        "status": "saved",
        "image_id": result["image_id"],
        "next_image": result["next_image"],
        "stats": result["stats"],
    }

    # Optional category set/clear in the same request (Training Mode's
    # category picker) -- "category" only appears in the payload at all when
    # the picker sent one, so a caller that never mentions it (e.g.
    # bulk_confirm_mapping's own JSON body) leaves categories untouched,
    # identical to before this existed.
    if "category" in payload and stock_item_name not in ("", "__UNMATCHABLE__"):
        category_update = _apply_confirm_category_update(stock_item_name, payload.get("category"))
        if category_update is not None:
            response["category_update"] = category_update
            if category_update.get("error"):
                response["status"] = "saved_category_failed"
            if category_update.get("changed"):
                # Lets the dashboard's category-completion stat card (Part 4
                # of the queue restructure) refresh itself in place, the
                # same way updateProgress() already does for mapping_stats.
                response["category_stats"] = _compute_category_completion_stats()

    return jsonify(response)


def _sanitize_upload_car_folder(raw_name):
    value = str(raw_name or "").strip()
    if not value:
        raise ValueError("Car folder name is required")
    if "\x00" in value:
        raise ValueError("Car folder name contains invalid characters")
    if "/" in value or "\\" in value or ".." in value:
        raise ValueError("Car folder name cannot contain path separators")
    return value


def _sanitize_upload_filename(original_name):
    base = os.path.basename(str(original_name or "").replace("\\", "/")).strip()
    return base or "upload"


def _unique_filename_in_dir(target_dir, base_name):
    name_part, ext_part = os.path.splitext(base_name)
    candidate = base_name
    counter = 1
    while os.path.exists(os.path.join(target_dir, candidate)):
        counter += 1
        candidate = f"{name_part} ({counter}){ext_part}"
    return candidate


# ----------------------------
# Customer popup and important banner (two independent features, managed from the More menu)
# ----------------------------
NOTICE_IMAGE_DIR = os.path.join(BASE_DIR, "data", "notice_images")
NOTICE_TEXT_MAX_LENGTH = 1000


def _popup_public_payload(popup):
    """The image is exposed as a URL, never a filesystem path."""
    if not popup:
        return None
    return {
        "version": popup["version"],
        "text": popup["text"],
        "image_url": url_for("popup_image", version=popup["version"]) if popup["image"] else None,
    }


def _remove_popup_image_files(keep=None):
    if not os.path.isdir(NOTICE_IMAGE_DIR):
        return
    for name in os.listdir(NOTICE_IMAGE_DIR):
        if name == keep:
            continue
        try:
            os.remove(os.path.join(NOTICE_IMAGE_DIR, name))
        except OSError:
            logger.warning("Could not remove old popup image %s", name)


# ---- Popup (customer-visible text and/or image, dismissed per version) ----
@app.route("/api/popup")
def api_popup():
    # Customers only: an admin session never receives popup content.
    popup = db.get_popup() if _current_role() == "customer" else None
    response = jsonify({"popup": _popup_public_payload(popup)})
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/popup_image/<int:version>")
def popup_image(version):
    popup = db.get_popup()
    if not popup or not popup["image"] or popup["version"] != version:
        return "", 404
    path = os.path.join(NOTICE_IMAGE_DIR, os.path.basename(popup["image"]))
    if not os.path.isfile(path):
        return "", 404
    return send_file(path, conditional=True)


@app.route("/admin/popup", methods=["GET"])
@admin_required
def admin_get_popup():
    return jsonify({"popup": _popup_public_payload(db.get_popup())})


@app.route("/admin/popup", methods=["POST"])
@admin_required
def admin_publish_popup():
    """A publish replaces the whole popup: whatever text/image is submitted
    now is what customers see (at least one is required)."""
    text = (request.form.get("text") or "").strip()
    uploaded_file = request.files.get("file")
    has_file = bool(uploaded_file and uploaded_file.filename)
    if not text and not has_file:
        return jsonify({"success": False, "error": "Add text, an image, or both"}), 400
    if len(text) > NOTICE_TEXT_MAX_LENGTH:
        return jsonify({"success": False, "error": f"Text exceeds {NOTICE_TEXT_MAX_LENGTH} characters"}), 400

    if not has_file:
        db.publish_popup(text)
        _remove_popup_image_files()
        return jsonify({"success": True, "popup": _popup_public_payload(db.get_popup())})

    extension = os.path.splitext(uploaded_file.filename)[1].lower()
    if extension not in Config.ALLOWED_IMAGE_EXTENSIONS:
        allowed = ", ".join(sorted(Config.ALLOWED_IMAGE_EXTENSIONS))
        return jsonify({"success": False, "error": f"Unsupported file type '{extension or 'unknown'}'. Allowed types: {allowed}"}), 400
    data = uploaded_file.read(Config.MAX_IMAGE_SIZE + 1)
    if not data:
        return jsonify({"success": False, "error": "Uploaded file is empty"}), 400
    if len(data) > Config.MAX_IMAGE_SIZE:
        max_mb = Config.MAX_IMAGE_SIZE / (1024 * 1024)
        return jsonify({"success": False, "error": f"File is too large. Maximum size is {max_mb:.0f} MB"}), 400
    try:
        with Image.open(BytesIO(data)) as probe:
            probe.verify()
    except Exception:
        return jsonify({"success": False, "error": "That file is not a valid image"}), 400

    os.makedirs(NOTICE_IMAGE_DIR, exist_ok=True)
    # Version is unknown until the DB row is bumped, so write under a temp
    # name, publish, then rename to the versioned name.
    temp_name = f"pending_{os.getpid()}_{int(time.time() * 1000)}{extension}"
    temp_path = os.path.join(NOTICE_IMAGE_DIR, temp_name)
    try:
        with open(temp_path, "wb") as handle:
            handle.write(data)
        version = db.publish_popup(text, temp_name)
        final_name = f"popup_v{version}{extension}"
        os.replace(temp_path, os.path.join(NOTICE_IMAGE_DIR, final_name))
        db.set_popup_image(final_name)
    except Exception:
        logger.exception("Failed to publish popup")
        try:
            os.remove(temp_path)
        except OSError:
            pass
        return jsonify({"success": False, "error": "Failed to save the popup image"}), 500
    _remove_popup_image_files(keep=final_name)
    return jsonify({"success": True, "popup": _popup_public_payload(db.get_popup())})


@app.route("/admin/popup/clear", methods=["POST"])
@admin_required
def admin_clear_popup():
    db.clear_popup()
    _remove_popup_image_files()
    return jsonify({"success": True, "popup": None})


# ---- Important banner (required text, non-dismissible scrolling marquee) ----
@app.route("/api/banner")
def api_banner():
    banner = db.get_banner() if _current_role() == "customer" else None
    response = jsonify({"banner": banner})
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/admin/banner", methods=["GET"])
@admin_required
def admin_get_banner():
    return jsonify({"banner": db.get_banner()})


@app.route("/admin/banner", methods=["POST"])
@admin_required
def admin_publish_banner():
    text = (request.form.get("text") or "").strip()
    if not text:
        return jsonify({"success": False, "error": "Banner text is required"}), 400
    if len(text) > NOTICE_TEXT_MAX_LENGTH:
        return jsonify({"success": False, "error": f"Text exceeds {NOTICE_TEXT_MAX_LENGTH} characters"}), 400
    db.publish_banner(text)
    return jsonify({"success": True, "banner": db.get_banner()})


@app.route("/admin/banner/clear", methods=["POST"])
@admin_required
def admin_clear_banner():
    db.clear_banner()
    return jsonify({"success": True, "banner": None})


@app.route("/admin/upload_image", methods=["POST"])
@admin_required
def admin_upload_image():
    uploaded_file = request.files.get("file")
    stock_item_name = (request.form.get("stock_item") or "").strip()

    if not uploaded_file or not uploaded_file.filename:
        return jsonify({"success": False, "error": "No file was uploaded"}), 400
    if not stock_item_name:
        return jsonify({"success": False, "error": "stock_item is required"}), 400

    try:
        car_folder = _sanitize_upload_car_folder(request.form.get("car_folder", ""))
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400

    original_name = uploaded_file.filename
    extension = os.path.splitext(original_name)[1].lower()
    if extension not in Config.ALLOWED_IMAGE_EXTENSIONS:
        allowed = ", ".join(sorted(Config.ALLOWED_IMAGE_EXTENSIONS))
        return jsonify({"success": False, "error": f"Unsupported file type '{extension or 'unknown'}'. Allowed types: {allowed}"}), 400

    uploaded_file.seek(0, os.SEEK_END)
    file_size = uploaded_file.tell()
    uploaded_file.seek(0)
    if file_size <= 0:
        return jsonify({"success": False, "error": "Uploaded file is empty"}), 400
    if file_size > Config.MAX_IMAGE_SIZE:
        max_mb = Config.MAX_IMAGE_SIZE / (1024 * 1024)
        return jsonify({"success": False, "error": f"File is too large. Maximum size is {max_mb:.0f} MB"}), 400

    target_dir = os.path.join(IMAGE_SCAN_ROOT, car_folder)
    try:
        os.makedirs(target_dir, exist_ok=True)
    except OSError as exc:
        return jsonify({"success": False, "error": f"Could not create folder: {exc}"}), 500

    safe_base_name = _sanitize_upload_filename(original_name)
    final_filename = _unique_filename_in_dir(target_dir, safe_base_name)
    destination_path = os.path.join(target_dir, final_filename)

    try:
        uploaded_file.save(destination_path)
    except OSError as exc:
        return jsonify({"success": False, "error": f"Failed to save file: {exc}"}), 500

    relative_path = os.path.relpath(destination_path, IMAGE_SCAN_ROOT).replace("\\", "/")

    try:
        image_id = db.add_image(car_folder, final_filename, relative_path)
    except Exception as exc:
        try:
            os.remove(destination_path)
        except OSError:
            pass
        logger.exception("Failed to add uploaded image to database")
        return jsonify({"success": False, "error": f"Failed to save image record: {exc}"}), 500

    try:
        confirm_result = _confirm_mapping_core(image_id, stock_item_name, car_model=car_folder, confidence=1.0, confirmed_by="human")
    except ValueError as exc:
        logger.exception("Failed to confirm mapping for uploaded image")
        return jsonify({"success": False, "error": f"Image saved but failed to confirm match: {exc}"}), 500

    response_payload = {
        "success": True,
        "image_id": image_id,
        "image_url": f"/get_image/{image_id}",
        "car_folder": car_folder,
        "stock_item": stock_item_name,
        "mapped": True,
        "stats": confirm_result.get("stats"),
    }

    # Same optional category set/clear as /confirm_mapping (Training Mode's
    # Upload Image modal gets the identical picker) -- "category" is a
    # regular multipart form field here rather than JSON.
    if "category" in request.form:
        category_update = _apply_confirm_category_update(stock_item_name, request.form.get("category"))
        if category_update is not None:
            response_payload["category_update"] = category_update
            if category_update.get("error"):
                response_payload["success_partial"] = "category_failed"
            if category_update.get("changed"):
                response_payload["category_stats"] = _compute_category_completion_stats()

    return jsonify(response_payload), 200


def _resolve_stored_image_path(stored_path):
    if not stored_path:
        return None

    value = str(stored_path).strip().replace("\\", "/")
    if not value:
        return None

    # Preferred portable root: always resolve from app root.
    portable_root = os.path.join(app.root_path, "data", "S.S IMAGE")
    fallback_root = IMAGE_SCAN_ROOT

    def _safe_join(root_dir, relative_path):
        candidate = os.path.normpath(os.path.join(root_dir, relative_path))
        root_norm = os.path.normcase(os.path.normpath(root_dir)) if os.name == "nt" else os.path.normpath(root_dir)
        candidate_norm = os.path.normcase(candidate) if os.name == "nt" else candidate
        if candidate_norm == root_norm or candidate_norm.startswith(root_norm + os.sep):
            return candidate
        return None

    # Handle legacy absolute rows from older scans.
    if os.path.isabs(value):
        if os.path.exists(value):
            return value
        # Salvage by using just the relative suffix from ".../S.S IMAGE/" onward.
        marker = "s.s image/"
        lowered = value.lower().replace("\\", "/")
        marker_index = lowered.find(marker)
        if marker_index != -1:
            value = value[marker_index + len(marker):].replace("\\", "/")
        else:
            value = os.path.basename(value)

    # Strip optional root prefix if present in stored relative value.
    normalized = value.replace("\\", "/").lstrip("/")
    if normalized.lower().startswith("s.s image/"):
        normalized = normalized.split("/", 1)[1] if "/" in normalized else ""
    if not normalized:
        return None

    for root_dir in (portable_root, fallback_root):
        candidate = _safe_join(root_dir, normalized)
        if candidate and os.path.exists(candidate):
            return candidate
    return None


@app.route("/get_image/<int:image_id>")
def get_image(image_id):
    image_record = db.get_image_by_id(image_id)
    if not image_record:
        return _placeholder_response()

    file_path = _resolve_stored_image_path(image_record.get("filepath"))
    if file_path:
        return send_file(file_path, conditional=True)

    return _placeholder_response()


@app.route("/get_stock_image")
def get_stock_image():
    stock_item_name = request.args.get("stock_item", "")
    if not stock_item_name:
        return _placeholder_response()

    mapping = db.get_mapping_for_stock_item(stock_item_name)
    if mapping:
        file_path = _resolve_stored_image_path(mapping.get("filepath"))
        if file_path:
            return send_file(file_path, conditional=True)

    return _placeholder_response()


def _prepare_share_image(source_path):
    """Open, EXIF-transpose, flatten-to-RGB, and downscale source_path to
    SHARE_IMAGE_MAX_DIMENSION -- the resize/compress baseline shared by both
    the plain share image (_build_share_image) and the badged variant
    (_build_badged_share_image), so there's exactly one place that logic
    lives. Returns a standalone PIL Image (detached from the source file
    handle)."""
    with Image.open(source_path) as original:
        # draft() asks libjpeg to DCT-scale-decode straight to roughly this
        # size instead of decoding the full original resolution into memory
        # before resize() throws most of it away -- JPEG only supports
        # 1/1, 1/2, 1/4, 1/8 decode ratios, and Pillow picks the SMALLEST
        # of those whose result is still >= the requested size in both
        # dimensions (verified directly: requesting a size close to the
        # source's own resolution, e.g. 2x SHARE_IMAGE_MAX_DIMENSION, was
        # too big a request and made draft() fall back to full-resolution
        # decode every time -- passing the actual final target size here is
        # what's needed for it to ever pick a reduced ratio). For a typical
        # ~3000x4000 phone photo this lands on the 1/2 ratio (~1500x2000),
        # a ~4x cut in decoded pixel count -- and the peak memory that
        # scales with it -- while still leaving comfortable headroom above
        # SHARE_IMAGE_MAX_DIMENSION (1280) for a clean LANCZOS downscale
        # to the final size. A no-op for non-JPEG sources and for images
        # already smaller than the draft target.
        original.draft("RGB", (SHARE_IMAGE_MAX_DIMENSION, SHARE_IMAGE_MAX_DIMENSION))
        image = ImageOps.exif_transpose(original)  # bake in phone-camera rotation

        if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
            flattened = Image.new("RGB", image.size, (255, 255, 255))
            flattened.paste(image, mask=image.convert("RGBA").split()[-1])
            image = flattened
        elif image.mode != "RGB":
            image = image.convert("RGB")

        width, height = image.size
        scale = min(1.0, SHARE_IMAGE_MAX_DIMENSION / max(width, height))
        if scale < 1.0:
            image = image.resize(
                (max(1, round(width * scale)), max(1, round(height * scale))),
                Image.LANCZOS,
            )
        return image.copy()  # detach from the `with Image.open(...)` block


def _build_share_image(source_path, cache_path):
    """Write a resized, compressed JPEG copy of source_path to cache_path
    for the bulk share flow. If re-encoding doesn't actually save space (a
    handful of already-small, already-compressed originals re-encode
    slightly larger), the original bytes are cached under the same name
    unchanged instead -- callers never need to know which happened."""
    with _share_image_build_slot():
        image = _prepare_share_image(source_path)
        buffer = BytesIO()
        image.save(buffer, format="JPEG", quality=SHARE_IMAGE_JPEG_QUALITY, optimize=True)
        compressed_bytes = buffer.getvalue()

    if len(compressed_bytes) >= os.path.getsize(source_path):
        shutil.copyfile(source_path, cache_path)
    else:
        with open(cache_path, "wb") as handle:
            handle.write(compressed_bytes)


_BADGE_FONT_CACHE = {}
# Common bold-ish TrueType font locations, tried in order. Windows ships
# arialbd.ttf/arial.ttf on essentially every install (this app targets
# Windows deployment -- see launcher.pyw/first_time_setup.bat); the Linux
# paths are a best-effort fallback for dev/CI environments. If none exist,
# Pillow's own bundled scalable default font (load_default(size=...), added
# in Pillow 10.1) is used instead -- there is always a usable fallback.
_BADGE_FONT_CANDIDATES = (
    "C:/Windows/Fonts/arialbd.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
)


def _load_badge_font(size):
    if size in _BADGE_FONT_CACHE:
        return _BADGE_FONT_CACHE[size]

    from PIL import ImageFont

    font = None
    for candidate in _BADGE_FONT_CANDIDATES:
        if os.path.exists(candidate):
            try:
                font = ImageFont.truetype(candidate, size)
                break
            except Exception:
                continue
    if font is None:
        try:
            font = ImageFont.load_default(size=size)
        except TypeError:
            # Pillow < 10.1 doesn't accept a size kwarg here.
            font = ImageFont.load_default()

    _BADGE_FONT_CACHE[size] = font
    return font


_BADGE_MAX_BANNER_WIDTH_FRACTION = 0.35
_BADGE_PAD_X_RATIO = 0.6
_BADGE_PAD_Y_RATIO = 0.4

# Baked into the cache filename (see _badged_share_cache_path()) so the
# badge-DRAWING code has its own version, independent of the source photo's
# mtime -- _ensure_badged_share_cached()'s staleness check only ever knew
# how to notice the photo changing, never the drawing logic itself, which
# is exactly how a fully-correct code fix (the categories.abbreviation ->
# .name fix, commit 6cb872e) still kept serving old-format cached badges
# indefinitely: same cache key, so the "fixed" code never got a chance to
# run for any image that already had a cached file. Bumping this constant
# changes every cache key at once, which makes _ensure_badged_share_cached()
# treat every existing file as missing (not "stale" -- an outright cache
# miss) and rebuild fresh the next time each one is requested, with zero
# manual sweep required. Starts at 2, not 1: every badge cached before this
# constant existed has no version segment in its filename at all, so it can
# never collide with a real version number -- that gap makes "1" already
# implicitly spoken for, and 2 the first value that's actually new.
#
# BUMP THIS whenever _draw_category_badge()'s visual output changes in any
# way an existing cached file wouldn't reflect: the text burned in, font,
# sizing/shrink behavior, padding, banner color/opacity, or position.
BADGE_FORMAT_VERSION = 2


def _draw_category_badge(image, category_text):
    """Draws a small semi-transparent banner in the bottom-left corner of
    `image` with `category_text`, legible over varying image content
    underneath (a flat alpha-blended rectangle behind solid white text,
    rather than text alone, keeps it readable on both light and dark
    photos) -- including at the small (~200-300px wide) thumbnail size
    WhatsApp actually displays a shared image at before it's tapped to
    expand, which is a much harsher legibility test than viewing the
    full-resolution share image. Returns a new RGB image; `image` itself is
    not mutated."""
    from PIL import ImageDraw

    base = image.convert("RGBA")
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    text = str(category_text or "").strip().upper()
    font_size = max(16, round(min(base.size) * 0.06))
    font = _load_badge_font(font_size)
    bbox = draw.textbbox((0, 0), text, font=font)
    text_w = bbox[2] - bbox[0]

    # The font size above scales off the image's shorter dimension so the
    # badge reads consistently across portrait/landscape photos -- but the
    # longer category names ("Pearl Designer", "Napa Designer") at that same
    # size can produce a banner wide enough to swallow most of a narrow
    # product photo, and on a few real catalog images that already carry
    # their own baked-in caption text near the bottom, wide enough to
    # visually collide with it. If the initial size would exceed
    # _BADGE_MAX_BANNER_WIDTH_FRACTION of the image width, the font shrinks
    # just enough to fit (one re-measure at the smaller size -- font metrics
    # aren't perfectly linear, but one pass is close enough for a visual
    # sizing fix and avoids unbounded looping) rather than always using the
    # same size regardless of text length.
    max_banner_w = base.size[0] * _BADGE_MAX_BANNER_WIDTH_FRACTION
    initial_banner_w = text_w + 2 * round(font_size * _BADGE_PAD_X_RATIO)
    if text_w > 0 and initial_banner_w > max_banner_w:
        font_size = max(12, round(font_size * (max_banner_w / initial_banner_w)))
        font = _load_badge_font(font_size)
        bbox = draw.textbbox((0, 0), text, font=font)
        text_w = bbox[2] - bbox[0]

    text_h = bbox[3] - bbox[1]
    pad_x, pad_y = round(font_size * _BADGE_PAD_X_RATIO), round(font_size * _BADGE_PAD_Y_RATIO)
    margin = max(10, round(min(base.size) * 0.025))

    banner_w = text_w + pad_x * 2
    banner_h = text_h + pad_y * 2
    x0 = margin
    y0 = base.size[1] - margin - banner_h
    x1 = x0 + banner_w
    y1 = y0 + banner_h

    # Alpha bumped from an earlier, lighter fill to 190/255 (~75% opaque) --
    # legible at full resolution either way, but a lighter fill visibly
    # washed out and lost contrast against busy/light image content once
    # JPEG-compressed and scaled down to a small chat thumbnail.
    draw.rectangle([x0, y0, x1, y1], fill=(0, 0, 0, 190))
    draw.text((x0 + pad_x - bbox[0], y0 + pad_y - bbox[1]), text, font=font, fill=(255, 255, 255, 255))

    return Image.alpha_composite(base, overlay).convert("RGB")


def _build_badged_share_image(source_path, cache_path, category):
    """Same resize/compress baseline as _build_share_image(), plus the
    category banner burned onto the resized image before final JPEG
    encoding. Unlike _build_share_image(), there's no "keep the original
    bytes if smaller" fallback -- the pixels are always modified, so the
    original file is never a valid substitute."""
    with _share_image_build_slot():
        image = _prepare_share_image(source_path)
        badged = _draw_category_badge(image, category)
        buffer = BytesIO()
        badged.save(buffer, format="JPEG", quality=SHARE_IMAGE_JPEG_QUALITY, optimize=True)
    with open(cache_path, "wb") as handle:
        handle.write(buffer.getvalue())


def _category_slug(category):
    return re.sub(r"[^a-z0-9]+", "-", str(category or "").lower()).strip("-") or "category"


def _badged_share_cache_path(image_id, category):
    return os.path.join(SHARE_IMAGE_CACHE_DIR, f"{image_id}_badge_v{BADGE_FORMAT_VERSION}_{_category_slug(category)}.jpg")


def _cleanup_stale_badge_variants(image_id, current_category):
    """Removes any previously-cached badge variant(s) for image_id whose
    filename doesn't match the current category AND/OR the current
    BADGE_FORMAT_VERSION -- both are part of the cache filename (see
    _badged_share_cache_path()), so a re-tag alone, or a future bump of
    BADGE_FORMAT_VERSION, would otherwise leave the old file behind as
    permanent, never-served disk clutter. The glob below matches on
    image_id alone (not category or version), so it catches both cases."""
    current_path = _badged_share_cache_path(image_id, current_category)
    pattern = os.path.join(SHARE_IMAGE_CACHE_DIR, f"{image_id}_badge_*.jpg")
    for stale_path in glob.glob(pattern):
        if os.path.normcase(stale_path) != os.path.normcase(current_path):
            try:
                os.remove(stale_path)
            except OSError:
                pass


def _get_category_info_for_image(image_id):
    """Returns {"name": ..., "abbreviation": ...} for image_id's assigned
    category, or None if it has no mapped stock item or no category. The
    full name is what gets burned onto the badged share image (see
    _ensure_badged_share_cached() below) -- the width-cap/font-shrink
    legibility logic in _draw_category_badge() handles long full names
    (it was originally built and tested against them, before the
    abbreviation field existed). The abbreviation is only for the
    on-thumbnail .category-ribbon (client-side, see index.html) and is not
    used here."""
    mapping = db.get_mapping_by_image_id(image_id)
    if not mapping or not mapping.get("stock_item_name"):
        return None
    category_name = db.get_category_for_stock_item(mapping["stock_item_name"])
    if not category_name:
        return None
    category_row = db.get_category_by_name(category_name)
    abbreviation = category_row["abbreviation"] if category_row else category_name
    return {"name": category_name, "abbreviation": abbreviation}


def _ensure_badged_share_cached(image_id, force=False):
    """Builds (if missing/stale/forced) and returns the cache path for
    image_id's badged share variant, or None if there's nothing to badge (no
    mapped image, unresolvable source file, or no category assigned). This is
    the ONE code path that builds this cache -- get_share_image_badged()
    (on-demand, from the share flow) and every fire-and-forget pre-generation/
    regeneration trigger (assign_category(), and Part 4/6's rename/merge/
    abbreviation-override paths via _regenerate_badges_for_stock_items())
    call this exact function, so there is no duplicate image-generation logic
    to drift out of sync.

    force=True bypasses the mtime staleness check and always rebuilds --
    needed when the category's NAME or its abbreviation text changed but the
    source photo itself didn't, which the passive mtime comparison alone
    would never notice (Part 4/6's regeneration is otherwise always
    forced=True)."""
    image_record = db.get_image_by_id(image_id)
    if not image_record:
        return None
    source_path = _resolve_stored_image_path(image_record.get("filepath"))
    if not source_path:
        return None
    category_info = _get_category_info_for_image(image_id)
    if not category_info:
        return None

    os.makedirs(SHARE_IMAGE_CACHE_DIR, exist_ok=True)
    cache_path = _badged_share_cache_path(image_id, category_info["name"])
    stale = force or not os.path.exists(cache_path) or os.path.getmtime(cache_path) < os.path.getmtime(source_path)
    if stale:
        tmp_path = f"{cache_path}.tmp{os.getpid()}_{image_id}"
        try:
            _build_badged_share_image(source_path, tmp_path, category_info["name"])
            os.replace(tmp_path, cache_path)
        except Exception:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            raise
        _cleanup_stale_badge_variants(image_id, category_info["name"])
    return cache_path


def _remove_badge_cache_for_image(image_id):
    """Deletes every cached badge variant for image_id outright (Part 3.3) --
    used when an item is deleted back to uncategorized, where there is no
    longer any category to regenerate a badge FOR, so the stale cached file
    must simply be cleaned up rather than rebuilt."""
    pattern = os.path.join(SHARE_IMAGE_CACHE_DIR, f"{image_id}_badge_*.jpg")
    for stale_path in glob.glob(pattern):
        try:
            os.remove(stale_path)
        except OSError:
            pass


# Progress visibility for bulk badge regeneration (rename/merge/abbreviation-
# override) -- NOT a correctness mechanism (see _get_category_info_for_image()/
# _ensure_badged_share_cached(): every request already derives its cache key
# and burned text from a live DB lookup, so a request during an in-flight
# regeneration job is always served fresh/correct, never stale -- confirmed
# by a real concurrent-request test, not just this comment). This is purely
# so an admin isn't left wondering whether a bulk change has "taken" yet.
# Same lightweight global-status-dict + polling-endpoint shape as
# full_refresh_status/_run_full_refresh_job() above -- counters accumulate
# additively across overlapping jobs (e.g. a rename immediately followed by
# an abbreviation override) rather than one job's start clobbering another's
# in-flight progress.
_BADGE_REGEN_PROGRESS_THRESHOLD = 3  # only worth surfacing a UI for real bulk jobs
_BADGE_REGEN_LOCK = threading.Lock()
_BADGE_REGEN_STATUS = {"running": False, "total": 0, "completed": 0, "category": None}


def _badge_regen_status_snapshot():
    with _BADGE_REGEN_LOCK:
        return dict(_BADGE_REGEN_STATUS)


def _start_badge_regen_job(count, category_name=None):
    if count <= 0:
        return
    with _BADGE_REGEN_LOCK:
        if not _BADGE_REGEN_STATUS["running"]:
            _BADGE_REGEN_STATUS["total"] = 0
            _BADGE_REGEN_STATUS["completed"] = 0
        _BADGE_REGEN_STATUS["total"] += count
        _BADGE_REGEN_STATUS["running"] = True
        _BADGE_REGEN_STATUS["category"] = category_name


def _mark_badge_regen_progress():
    with _BADGE_REGEN_LOCK:
        _BADGE_REGEN_STATUS["completed"] += 1
        if _BADGE_REGEN_STATUS["completed"] >= _BADGE_REGEN_STATUS["total"]:
            _BADGE_REGEN_STATUS["running"] = False


def _regenerate_badges_for_stock_items(stock_item_names, category_name=None):
    """Reusable trigger (Part 4) for forcing the badged share cache to
    rebuild for every mapped image behind the given stock item names --
    extracted from the single-item pre-generation assign_category() already
    used, so a rename/merge (Part 3.2) or an abbreviation override (Part 6.3)
    affecting many items at once shares the exact same generation logic.
    Fire-and-forget on a background daemon thread, same as the existing
    per-item trigger, so the admin's request never waits on however many
    images need re-badging. `category_name` is display-only context for the
    progress status (see _BADGE_REGEN_STATUS above)."""
    if not stock_item_names:
        return
    mapping_lookup = db.get_mappings_for_stock_items(stock_item_names)
    image_ids = [m["image_id"] for m in mapping_lookup.values() if m.get("image_id")]
    if image_ids:
        _start_badge_regen_job(len(image_ids), category_name)
        threading.Thread(target=_force_regenerate_badged_images, args=(image_ids,), daemon=True).start()


def _force_regenerate_badged_images(image_ids):
    for image_id in image_ids:
        try:
            _ensure_badged_share_cached(image_id, force=True)
        except Exception:
            logger.exception("Background badge regeneration failed for image_id=%s", image_id)
        finally:
            _mark_badge_regen_progress()


def _pregenerate_badged_images(image_ids):
    """Fire-and-forget background pre-warm of the badged share cache (see
    Part 3's assign_category() route, which starts this on a daemon thread
    so the admin's request never waits on it). Best-effort: a single
    image's failure is logged and skipped, never raised, since nothing is
    awaiting this thread's result -- get_share_image_badged() still
    regenerates on demand as a correctness fallback either way."""
    for image_id in image_ids:
        try:
            _ensure_badged_share_cached(image_id)
        except Exception:
            logger.exception("Background badge pre-generation failed for image_id=%s", image_id)


@app.route("/get_share_image/<int:image_id>")
def get_share_image(image_id):
    image_record = db.get_image_by_id(image_id)
    if not image_record:
        return _placeholder_response()

    source_path = _resolve_stored_image_path(image_record.get("filepath"))
    if not source_path:
        return _placeholder_response()

    os.makedirs(SHARE_IMAGE_CACHE_DIR, exist_ok=True)
    cache_path = os.path.join(SHARE_IMAGE_CACHE_DIR, f"{image_id}.jpg")

    # Regenerated only the first time (or if the source image was replaced
    # since -- re-scanning/re-mapping can swap in a different file under the
    # same image_id), not on every request.
    stale = not os.path.exists(cache_path) or os.path.getmtime(cache_path) < os.path.getmtime(source_path)
    if stale:
        tmp_path = f"{cache_path}.tmp{os.getpid()}"
        try:
            _build_share_image(source_path, tmp_path)
            os.replace(tmp_path, cache_path)
        except ShareImageBusyError:
            # Deliberately NOT falling back to send_file(source_path, ...)
            # here -- that would serve the full-size original under exactly
            # the high-concurrency conditions that made the build slot
            # unavailable in the first place, bypassing the memory
            # protection this is guarding instead of respecting it.
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            return _share_image_busy_response()
        except Exception:
            logger.exception("Failed to build share-optimized image for id %s; serving original", image_id)
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            return send_file(source_path, conditional=True)

    return send_file(cache_path, conditional=True, mimetype="image/jpeg")


@app.route("/get_share_image_badged/<int:image_id>")
def get_share_image_badged(image_id):
    """Share-optimized image with the item's category burned onto it (see
    _draw_category_badge()). This is the single endpoint the frontend's
    "Share Images" flow now uses for every share, categorized or not --
    falls back to the exact same plain output as /get_share_image/<id>
    when the item has no category assigned, so it's always a safe drop-in
    regardless of whether the selected images are categorized.

    /get_share_image/<id> itself (get_share_image() below) is no longer
    called directly by any frontend flow as of the caption-sharing removal,
    but is NOT dead code -- it's still the fallback this function calls
    for uncategorized items, and its own route is left in place."""
    try:
        cache_path = _ensure_badged_share_cached(image_id)
    except ShareImageBusyError:
        # Deliberately NOT falling back to get_share_image(image_id) here --
        # that would immediately try to acquire the same build slot again
        # for the plain variant, under the exact same contention that just
        # failed, wasting another SHARE_IMAGE_BUILD_TIMEOUT_SECONDS wait.
        return _share_image_busy_response()
    except Exception:
        logger.exception("Failed to build badged share image for id %s; falling back to plain share image", image_id)
        cache_path = None

    if cache_path:
        response = send_file(cache_path, conditional=True, mimetype="image/jpeg")
    else:
        response = get_share_image(image_id)

    # Cloudflare's edge is a second, independent place stale badge content
    # can be served from, entirely apart from BADGE_FORMAT_VERSION's on-disk
    # cache-key invalidation above -- this URL is fixed by image_id alone,
    # with nothing in the path/query that changes when the category or
    # BADGE_FORMAT_VERSION does, so absent an explicit Cache-Control the
    # edge (and any client) is free to cache this response and keep
    # replaying it long after the origin would now generate something
    # different. no-cache (not no-store) still lets the bytes be cached,
    # but forces a conditional revalidation against ETag/Last-Modified
    # (already set by conditional=True above) before ever reusing them --
    # since _ensure_badged_share_cached() always writes a fresh file (new
    # mtime) whenever it regenerates, a genuinely stale cached response can
    # never survive a real revalidation.
    response.headers["Cache-Control"] = "no-cache, must-revalidate"
    return response


@app.route("/get_current_mapping_image")
@admin_required
def get_current_mapping_image():
    stock_item_name = request.args.get("stock_item", "")
    if not stock_item_name:
        return jsonify({"has_mapping": False, "image_id": None, "image_url": None, "confidence": None, "category": None})

    # category is looked up regardless of has_mapping -- Training Mode's
    # category picker (and the current-match preview's category label) need
    # to know the item's category even when it has no image yet.
    category = db.get_category_for_stock_item(stock_item_name)

    mapping = db.get_mapping_for_stock_item(stock_item_name)
    if not mapping:
        return jsonify({"has_mapping": False, "image_id": None, "image_url": None, "confidence": None, "category": category})

    image_id = mapping.get("image_id")
    return jsonify({
        "has_mapping": True,
        "image_id": image_id,
        "image_url": f"/get_image/{image_id}",
        "confidence": mapping.get("confidence"),
        "category": category,
    })


@app.route("/suggest_match/<int:image_id>")
@admin_required
def suggest_match_route(image_id):
    return jsonify({"error": "AI suggestion is disabled for now"}), 410


@app.route("/scan_images", methods=["POST"])
@admin_required
def scan_images():
    result = image_scanner.scan_ss_image_folder(IMAGE_SCAN_ROOT)
    missing = image_scanner.find_missing_image_rows(IMAGE_SCAN_ROOT)
    return jsonify({
        "status": "scanned",
        **result,
        "missing_count": missing["missing_count"],
        "missing_mapped_count": missing["missing_mapped_count"],
        "over_threshold_warning": missing["over_threshold_warning"],
        "missing_image_ids": [row["id"] for row in missing["rows"]],
        "missing_images": [
            {
                "id": row["id"],
                "car_folder": row.get("car_folder"),
                "filename": row.get("filename"),
                "filepath": row.get("filepath"),
                "mapped": bool(row.get("mapped")),
                "stock_item_names": row.get("stock_item_names") or [],
            }
            for row in missing["rows"]
        ],
        "stats": db.get_mapping_stats(),
    })



# ============================================================
# REMOTE RESCAN TRIGGER -- lets a machine that just SCP'd new images
# straight onto Render's disk (scripts/push_new_images.py, run from the
# office PC's double-click batch file) kick off the exact same rescan the
# Training Mode "Rescan Images" button runs, without a session cookie or
# admin login -- the caller is a background script on another machine, not
# a paired browser. Authenticated by RESCAN_TRIGGER_TOKEN rather than
# admin_required/system_device_required, same "missing secret = 403,
# feature cleanly disabled" discipline as INTAKE_SYNC_TOKEN above, and
# listed in PUBLIC_ENDPOINTS for the same reason.
# ============================================================
@app.route("/admin/system/trigger_rescan", methods=["POST"])
def trigger_rescan():
    expected_token = Config.RESCAN_TRIGGER_TOKEN
    if not expected_token:
        return jsonify({"error": "Rescan trigger is not configured. Set RESCAN_TRIGGER_TOKEN in .env to enable it."}), 403

    provided_token = request.headers.get("X-Rescan-Token", "")
    if not provided_token or not hmac.compare_digest(provided_token, expected_token):
        return jsonify({"error": "Invalid or missing rescan token."}), 403

    result = image_scanner.scan_ss_image_folder(IMAGE_SCAN_ROOT)
    missing = image_scanner.find_missing_image_rows(IMAGE_SCAN_ROOT)
    return jsonify({
        "status": "scanned",
        **result,
        "missing_count": missing["missing_count"],
        "missing_mapped_count": missing["missing_mapped_count"],
        "over_threshold_warning": missing["over_threshold_warning"],
        "stats": db.get_mapping_stats(),
    })


@app.route("/admin/remove_missing_images", methods=["POST"])
@admin_required
def remove_missing_images():
    payload = request.get_json(silent=True) or {}
    raw_ids = payload.get("image_ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        return jsonify({"error": "image_ids is required"}), 400

    try:
        requested_ids = {int(image_id) for image_id in raw_ids}
    except (TypeError, ValueError):
        return jsonify({"error": "image_ids must be a list of integers"}), 400

    # Re-verify from scratch rather than trusting the earlier scan result --
    # a file may have reappeared (drive reconnected, folder restored)
    # between the scan and this confirm click.
    missing = image_scanner.find_missing_image_rows(IMAGE_SCAN_ROOT)
    still_missing_ids = {row["id"] for row in missing["rows"]} & requested_ids

    images_removed, mappings_removed = db.remove_missing_image_rows(still_missing_ids)
    if mappings_removed:
        _invalidate_queue_stats_cache()

    return jsonify({
        "status": "removed",
        "images_removed": images_removed,
        "mappings_removed": mappings_removed,
        "requested_count": len(requested_ids),
        "skipped_count": len(requested_ids) - len(still_missing_ids),
        "stats": db.get_mapping_stats(),
    })


@app.route("/mapping_stats")
@admin_required
def mapping_stats():
    stats = db.get_mapping_stats()
    if _current_role() == "admin":
        # The Train Matches page refreshes its dashboard counts in place
        # from this one call (see refreshTrainDataInPlace() in train.html).
        stats = {**stats, "category_stats": _compute_category_completion_stats()}
    return jsonify(stats)


def run_full_refresh_job():
    """Fetch car master, main hierarchy, and item stock from Tally, then reload.

    Shared by the manual /full_refresh route and the automatic startup refresh.
    Caller is responsible for holding FULL_REFRESH_LOCK for the duration of this call.
    """
    global full_refresh_status
    try:
        full_refresh_status = {
            "running": True,
            "stage": "car_master",
            "error": None,
            "timestamp": datetime.now().isoformat()
        }

        car_names = fetch_car_master_from_tally()
        save_car_master_to_file(car_names)
        full_refresh_status["stage"] = "main_hierarchy"

        flat_rows = fetch_main_hierarchy_from_tally()
        save_main_hierarchy_to_file(flat_rows)
        full_refresh_status["stage"] = "item_stock"

        fetch_item_stock_flat()
        full_refresh_status["stage"] = "reloading"

        load_data(refresh_first=False)
        full_refresh_status = {
            "running": False,
            "stage": "done",
            "error": None,
            "timestamp": datetime.now().isoformat()
        }
        logger.info("Full refresh completed successfully")

        # Part 3: push the same freshly-written data to a cloud instance,
        # if configured (clean no-op otherwise). Backgrounded so a slow/
        # unreachable cloud endpoint can never delay this job finishing.
        threading.Thread(target=_push_data_to_cloud, daemon=True).start()

    except Exception as exc:
        error_code = _classify_tally_exception(exc)
        full_refresh_status = {
            "running": False,
            "stage": "error",
            "error": str(exc),
            "error_code": error_code,
            "timestamp": datetime.now().isoformat()
        }
        logger.exception("Full refresh failed: %s", exc)


@app.route("/full_refresh", methods=["POST"])
@admin_required
def full_refresh():
    if Config.DISABLE_TALLY_SCHEDULING:
        return jsonify({
            "ok": False,
            "cloud_mode": True,
            "message": CLOUD_MODE_REFRESH_MESSAGE,
        }), 403
    if not FULL_REFRESH_LOCK.acquire(blocking=False):
        return jsonify({
            "ok": False,
            "busy": True,
            "message": "Full refresh already in progress"
        }), 409

    def _run_full_refresh():
        try:
            run_full_refresh_job()
        finally:
            FULL_REFRESH_LOCK.release()

    thread = threading.Thread(target=_run_full_refresh, daemon=True)
    thread.start()

    return jsonify({
        "ok": True,
        "busy": False,
        "message": "Full refresh started"
    }), 202


@app.route("/full_refresh_status")
def full_refresh_status_route():
    return jsonify(full_refresh_status)


# ============================================================
# CLOUD INTAKE — receives data PUSHED from the office PC (Part 2 of
# cloud-deployment support). This is the mirror image of _push_data_to_cloud()
# above: same payload shape (car_master / main_hierarchy / item_stock),
# authenticated by INTAKE_SYNC_TOKEN rather than a session -- the caller is
# a background job on another machine, not a paired browser, so this is
# deliberately outside admin_required/system_device_required and listed in
# PUBLIC_ENDPOINTS. Same "missing secret = 403, feature cleanly disabled"
# discipline as every other optional secret in this codebase.
# ============================================================

# The feeder machine is now the one link in the whole system with no
# monitoring of its own -- if it silently dies, this cloud instance just
# keeps serving whatever stock data it last received, with no visible
# sign anything is wrong. Held in memory and mirrored to a small file
# (data/feeder_last_seen.json, one write per accepted push) that is loaded at
# startup, so a restart/redeploy keeps the real last-push time (and thus the
# real staleness). "Minimal tracking", not an audit log. See
# /admin/system/feeder_status and _load_feeder_last_seen().
FEEDER_LAST_SEEN_FILE = os.path.join(BASE_DIR, "data", "feeder_last_seen.json")


def _load_feeder_last_seen():
    """Time of the last accepted feeder push, from the small file written on
    each push -- so a deploy/restart doesn't reset the Feeder heartbeat to
    "Waiting for first feeder push". None (-> that message) only on a fresh
    install: no file, unreadable/corrupt, or a time in the future (a bad
    value must never make a dead feeder look fresh). The real age is kept,
    so a restart after an outage still shows stale."""
    if os.environ.get("FEEDER_MODE") == "1":
        return None
    try:
        with open(FEEDER_LAST_SEEN_FILE, "r", encoding="utf-8") as handle:
            epoch = float(json.load(handle)["last_push_epoch"])
        if not (0 < epoch <= time.time() + 60):
            return None
        return datetime.fromtimestamp(epoch)  # naive local, same as datetime.now()
    except Exception:
        return None


def _persist_feeder_last_seen(moment):
    """Once per accepted push; atomic; never raises (a failed write only means
    the heartbeat resets on the next restart, as before)."""
    try:
        _atomic_json_write(FEEDER_LAST_SEEN_FILE, {"last_push_epoch": moment.timestamp()})
    except Exception:
        logger.warning("Could not persist feeder last-seen time")


FEEDER_LAST_SEEN_AT = _load_feeder_last_seen()

# The shop PC's own report (version, remote update result, latest warning) -- see shop_status.py.
SHOP_STATUS_FILE = os.path.join(BASE_DIR, "data", "shop_status.json")


def _remember_shop_status(header_text):
    """After an accepted push. Never raises and never changes the answer to the feeder."""
    try:
        report = shop_status.parse_header(header_text)
        if report:
            _atomic_json_write(SHOP_STATUS_FILE, {"received_epoch": time.time(), "report": report})
    except Exception:
        logger.warning("Could not store the shop PC status report")


def _shop_status_lines():
    try:
        with open(SHOP_STATUS_FILE, "r", encoding="utf-8") as handle:
            stored = json.load(handle)
        report = shop_status.clean(stored["report"])
        return shop_status.lines_for_page(report, float(stored["received_epoch"])) if report else []
    except Exception:
        return []


# What the admin pages say about the shop's STOCK pushes (small texts in capture_meta, never a payload or an item name):
#   stock_last_push_utc      when the last push arrived after a valid token, accepted or not
#   stock_last_accepted_utc  when the last push was accepted
#   stock_last_refused       {"utc", "since", "status", "reason"}: the last refused push; "since" is the first refusal of this run. Cleared by the next accepted push.
STOCK_PUSH_REFUSED_AFTER_MINUTES = 15       # a refusal is shown once nothing has been accepted for longer than this
STOCK_PUSH_SILENT_MINUTES = 30              # no push at all for longer than this, during shop hours, is shown
STOCK_SHOP_OPENS_MINUTE, STOCK_SHOP_CLOSES_MINUTE = 10 * 60, 19 * 60 + 30     # Monday to Saturday, India time (Sunday is closed)
STOCK_PUSH_META_KEYS = ("stock_last_push_utc", "stock_last_accepted_utc", "stock_last_refused")


def _stock_push_note(outcome, status=None, reason=None):
    """Remembers a stock push for the admin pages. outcome: "accepted", "refused" (with its HTTP status and a reason, kept to 120
    characters) or "arrived" (it came but was neither, e.g. the site was busy). Called only once the intake token was accepted.
    Never raises and never changes the answer to the feeder."""
    try:
        now_text = _stock_now_utc().strftime("%Y-%m-%dT%H:%M:%S")
        with _short_db_connection(SALES_DB_TIMEOUT_SECONDS) as conn:
            _capture_meta_set(conn, "stock_last_push_utc", now_text)
            if outcome == "accepted":
                _capture_meta_set(conn, "stock_last_accepted_utc", now_text)
                conn.execute("DELETE FROM capture_meta WHERE key = 'stock_last_refused'")
            elif outcome == "refused":
                previous = _json_dict(_capture_meta_get(conn, "stock_last_refused"))
                _capture_meta_set(conn, "stock_last_refused", json.dumps({
                    "utc": now_text, "since": (previous or {}).get("since") or now_text,
                    "status": status, "reason": str(reason)[:120]}))
    except Exception:
        logger.warning("Could not record the shop's stock push")


def _stock_push_warning_lines():
    """The red lines for the admin pages: [] when all is well. (1) the shop's stock pushes are being refused and nothing has been
    accepted for more than 15 minutes; (2) no push at all (not even a refused one) for more than 30 minutes during shop hours
    (Monday to Saturday 10:00-19:30 India time; the silence counts from opening time in the morning). Never raises."""
    try:
        with db.get_connection() as conn:
            meta = {row[0]: row[1] for row in conn.execute(
                "SELECT key, value FROM capture_meta WHERE key IN (?, ?, ?)", STOCK_PUSH_META_KEYS)}
        now = _stock_now_utc()
        refused = _json_dict(meta.get("stock_last_refused"))
        last_push = _parse_utc(meta.get("stock_last_push_utc"))
        accepted = _parse_utc(meta.get("stock_last_accepted_utc"))
        heartbeat = FEEDER_LAST_SEEN_AT.replace(tzinfo=timezone.utc) if FEEDER_LAST_SEEN_AT else None      # the older record of an accepted push (naive, UTC-valued)
        accepted = accepted or heartbeat
        last_push = max([moment for moment in (last_push, accepted) if moment], default=None)

        def ist_text(moment):
            return (moment + IST_OFFSET).strftime("%Y-%m-%d %H:%M")
        lines = []
        if refused and (accepted is None or (now - accepted).total_seconds() > STOCK_PUSH_REFUSED_AFTER_MINUTES * 60):
            since = _parse_utc(refused.get("since")) or _parse_utc(refused.get("utc"))
            showing = f"The site is showing stock from {ist_text(accepted)}." if accepted else "The site is showing the last stock it accepted earlier."
            lines.append(f"The shop's stock updates are being refused since {ist_text(since) if since else 'an unknown time'}: "
                         f"{refused.get('reason') or 'no reason given'}. {showing}")
        local = now + IST_OFFSET
        minute_of_day = local.hour * 60 + local.minute
        if last_push and local.weekday() != 6 and STOCK_SHOP_OPENS_MINUTE <= minute_of_day < STOCK_SHOP_CLOSES_MINUTE:
            opened = (datetime.combine(local.date(), datetime.min.time()) + timedelta(minutes=STOCK_SHOP_OPENS_MINUTE) - IST_OFFSET).replace(tzinfo=timezone.utc)
            silent = (now - max(last_push, opened)).total_seconds() / 60
            if silent > STOCK_PUSH_SILENT_MINUTES:
                lines.append(f"No stock update has arrived from the shop for {int(silent)} minutes (the last one came at {ist_text(last_push)}). "
                             "Check that the shop PC and Tally are on.")
        return lines
    except Exception:
        return []


# The System page's "ask the shop to reload from Tally" button. The site cannot reach Tally (it runs on Render), so the button only
# leaves a note here; the shop's feeder finds it in the answer to its next stock push ("refresh_requested": id), reloads, and sends the
# result back in the X-Feeder-Refresh header of a later push. One small JSON text in capture_meta, never a payload or an item name:
#   feeder_refresh {"id", "state": requested|picked_up|done|failed, "requested_utc", "by", "picked_up_utc", "offered_utc", "finished_utc",
#                   "cars", "items", "reason"}
# An old feeder never reads the field and never sends the header: the note just stays "requested" and the page says nobody answered.
FEEDER_REFRESH_KEY = "feeder_refresh"
FEEDER_REFRESH_HEADER = "X-Feeder-Refresh"
FEEDER_REFRESH_NO_ANSWER_MINUTES = 10       # nobody picked it up for longer than this: the page asks if the shop PC is on
FEEDER_REFRESH_REOFFER_MINUTES = 30         # picked up but no result for this long: the answer was probably lost, offer it again
FEEDER_REFRESH_EXPIRES_HOURS = 12           # a request nobody finished stops blocking a new one after this
FEEDER_REFRESH_REPORT_MAX = 1000            # characters of the header we are willing to read
FEEDER_REFRESH_REASON_MAX = 120


def _feeder_refresh_record(conn):
    record = _json_dict(_capture_meta_get(conn, FEEDER_REFRESH_KEY))
    if record and isinstance(record.get("id"), int) and not isinstance(record.get("id"), bool) and record.get("state") in (
            "requested", "picked_up", "done", "failed"):
        return record
    return None


def _feeder_refresh_open(record, now):
    """True while a request is still waiting for the shop (so a second press must not queue another)."""
    requested = _parse_utc(record.get("requested_utc")) if record else None
    return bool(record and record["state"] in ("requested", "picked_up") and requested
                and (now - requested).total_seconds() < FEEDER_REFRESH_EXPIRES_HOURS * 3600)


def _feeder_refresh_status(record, now):
    """What the System page says: {"state", "text", "can_request"}. States: none, requested, no_answer, picked_up, done, failed, expired."""
    if not record:
        return {"state": "none", "text": "", "can_request": True}

    def ist_text(text):
        moment = _parse_utc(text)
        return (moment + IST_OFFSET).strftime("%Y-%m-%d %H:%M") if moment else "an unknown time"
    asked = f"Requested at {ist_text(record.get('requested_utc'))}."
    state = record["state"]
    if state == "done":
        return {"state": "done", "can_request": True, "text": "Done at {}: {:,} cars, {:,} items".format(
            ist_text(record.get("finished_utc")), record.get("cars") or 0, record.get("items") or 0)}
    if state == "failed":
        return {"state": "failed", "can_request": True, "text": "Failed at {}: {}".format(
            ist_text(record.get("finished_utc")), record.get("reason") or "no reason given")}
    if not _feeder_refresh_open(record, now):
        return {"state": "expired", "can_request": True, "text": f"{asked} No answer came back; you can ask again."}
    if state == "requested":
        requested = _parse_utc(record.get("requested_utc"))
        if (now - requested).total_seconds() > FEEDER_REFRESH_NO_ANSWER_MINUTES * 60:
            return {"state": "no_answer", "can_request": False,
                    "text": f"{asked} The shop PC has not answered (is it on and is the feeder running?)"}
        return {"state": "requested", "can_request": False, "text": asked}
    picked = _parse_utc(record.get("picked_up_utc"))
    if picked and (now - picked).total_seconds() > FEEDER_REFRESH_REOFFER_MINUTES * 60:
        return {"state": "picked_up", "can_request": False,
                "text": f"{asked} The shop picked it up at {ist_text(record.get('picked_up_utc'))}, but has not reported back yet."}
    return {"state": "picked_up", "can_request": False, "text": f"{asked} The shop picked it up at {ist_text(record.get('picked_up_utc'))}."}


def _feeder_refresh_ask(by):
    """The button. Returns (queued, status). A second press while one is waiting does not queue another."""
    now = _stock_now_utc()
    with _short_db_connection(SALES_DB_TIMEOUT_SECONDS) as conn:
        conn.execute("BEGIN IMMEDIATE")
        record = _feeder_refresh_record(conn)
        if _feeder_refresh_open(record, now):
            return False, _feeder_refresh_status(record, now)
        record = {"id": (record["id"] + 1) if record else 1, "state": "requested",
                  "requested_utc": now.strftime("%Y-%m-%dT%H:%M:%S"), "by": str(by or "admin")[:60]}
        _capture_meta_set(conn, FEEDER_REFRESH_KEY, json.dumps(record))
    return True, _feeder_refresh_status(record, now)


def _feeder_refresh_take_report(header_text):
    """The shop's result for the request it picked up (header X-Feeder-Refresh, JSON). Only a well-formed report for the request that is
    waiting changes anything. Called after a valid token on every push, accepted or refused. Never raises."""
    try:
        if not header_text or len(header_text) > FEEDER_REFRESH_REPORT_MAX:
            return
        try:
            report = json.loads(header_text)
        except ValueError:
            return
        if not isinstance(report, dict):
            return

        def count(value):
            return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 10 ** 9 else None
        now_text = _stock_now_utc().strftime("%Y-%m-%dT%H:%M:%S")
        with _short_db_connection(SALES_DB_TIMEOUT_SECONDS) as conn:
            conn.execute("BEGIN IMMEDIATE")
            record = _feeder_refresh_record(conn)
            report_id = report.get("id")
            if (not record or record["state"] not in ("requested", "picked_up") or isinstance(report_id, bool)
                    or report_id != record["id"]):
                return
            if report.get("state") == "done":
                cars, items = count(report.get("cars")), count(report.get("items"))
                if cars is None or items is None:
                    return
                record.update(state="done", cars=cars, items=items)
            elif report.get("state") == "failed" and isinstance(report.get("reason"), str):
                reason = "".join(ch for ch in report["reason"] if ch.isprintable()).strip()[:FEEDER_REFRESH_REASON_MAX]
                record.update(state="failed", reason=reason or "no reason given")
            else:
                return
            record.setdefault("picked_up_utc", now_text)
            record["finished_utc"] = now_text
            _capture_meta_set(conn, FEEDER_REFRESH_KEY, json.dumps(record))
    except Exception:
        logger.warning("Could not store the shop's refresh result")


def _feeder_refresh_offer():
    """The request id to put in the answer to the shop's push, or None. A new request is offered once (and marked picked up); one the
    shop took but never reported on is offered again after 30 minutes. Never raises."""
    try:
        now = _stock_now_utc()
        with _short_db_connection(SALES_DB_TIMEOUT_SECONDS) as conn:
            conn.execute("BEGIN IMMEDIATE")
            record = _feeder_refresh_record(conn)
            if not _feeder_refresh_open(record, now):
                return None
            offered = _parse_utc(record.get("offered_utc"))
            if record["state"] == "picked_up" and offered and (now - offered).total_seconds() <= FEEDER_REFRESH_REOFFER_MINUTES * 60:
                return None
            now_text = now.strftime("%Y-%m-%dT%H:%M:%S")
            record["state"] = "picked_up"
            record.setdefault("picked_up_utc", now_text)
            record["offered_utc"] = now_text
            _capture_meta_set(conn, FEEDER_REFRESH_KEY, json.dumps(record))
            return record["id"]
    except Exception:
        logger.warning("Could not look at the refresh request for the shop")
        return None


def _validate_intake_payload(payload):
    """Checks a pushed payload and returns (clean, error). `clean` holds the three lists with every quantity a
    plain int (Tally data passes through JSON, so 3.0 is accepted as 3); `error` is a short sentence that names
    the list and row and never contains a path or exception text. Exactly one of the two is None."""
    def whole_number(value):
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value
        if isinstance(value, float) and value.is_integer():
            return int(value)
        return None

    car_master = payload.get("car_master")
    if not isinstance(car_master, list) or not car_master:
        return None, "car_master is empty or not a list"
    seen = set()
    for index, name in enumerate(car_master):
        if not isinstance(name, str) or not name.strip():
            return None, f"car_master row {index}: car name must be a non-empty string"
        key = re.sub(r"\s+", " ", name).strip().upper()
        if key in seen:
            return None, f"car_master row {index}: duplicate car name"
        seen.add(key)

    main_hierarchy = payload.get("main_hierarchy")
    if not isinstance(main_hierarchy, list) or not main_hierarchy:
        return None, "main_hierarchy is empty or not a list"
    clean_hierarchy = []
    for index, row in enumerate(main_hierarchy):
        if not isinstance(row, dict) or not isinstance(row.get("item_name"), str):
            return None, f"main_hierarchy row {index}: item_name must be a string"
        clean_row = dict(row)
        if "qty" in row and row["qty"] != "":
            qty = whole_number(row["qty"])
            if qty is None:
                return None, f"main_hierarchy row {index}: qty must be a whole number"
            clean_row["qty"] = qty
        clean_hierarchy.append(clean_row)

    item_stock = payload.get("item_stock")
    if not isinstance(item_stock, list) or not item_stock:
        return None, "item_stock is empty or not a list"
    clean_stock = []
    for index, row in enumerate(item_stock):
        if not isinstance(row, dict) or not isinstance(row.get("item_name"), str) or not row["item_name"].strip():
            return None, f"item_stock row {index}: item_name must be a non-empty string"
        qty = whole_number(row.get("qty"))
        if qty is None:
            return None, f"item_stock row {index}: qty must be a whole number"
        clean_row = dict(row)
        clean_row["qty"] = qty
        clean_stock.append(clean_row)

    return {"car_master": list(car_master), "main_hierarchy": clean_hierarchy, "item_stock": clean_stock}, None


def _intake_plausibility_error(clean, force=False):
    """A message when `clean` would cut the cars or the stock rows served now by more than
    Config.INTAKE_MAX_DROP_PERCENT, else None. Skipped for X-Intake-Force, for the first ever push (no cache
    files yet) and for a count below 20 (too small for a percentage to mean anything)."""
    if force or not (os.path.isfile(CAR_MASTER_CACHE_JSON) or os.path.isfile(ITEM_STOCK_CACHE_JSON)):
        return None
    try:
        with open(ITEM_STOCK_CACHE_JSON, "r", encoding="utf-8") as handle:
            current_stock = len(json.load(handle))
    except Exception:
        current_stock = 0
    limit = Config.INTAKE_MAX_DROP_PERCENT
    for label, current, new in (("cars", len(CAR_GROUPS), len(clean["car_master"])),
                                ("stock rows", current_stock, len(clean["item_stock"]))):
        if current >= 20 and (current - new) * 100 > current * limit:
            return f"{label} would fall from {current} to {new} (more than {limit}% fewer); push refused"
    return None


def _apply_intake_files_as_one_unit(car_master, main_hierarchy, item_stock):
    """Cloud-mode apply of a validated push: afterwards the three JSON caches are all new and loaded, or all as
    they were before and the error is re-raised (the caller answers 500).

    Order: write the car and stock temp files; copy the three current files to <name>.prev; replace the car file;
    build the hierarchy from the car list now on disk (that is what the normal write path does, and the car range
    filter lives in _load_car_groups_from_cache_or_excel) and write and replace it; replace the stock file; reload.
    A failure anywhere puts every replaced file back from its .prev copy (or removes a file that did not exist
    before) and reloads the previous data. Called with _INTAKE_APPLY_LOCK held."""
    paths = (CAR_MASTER_CACHE_JSON, MAIN_HIERARCHY_CACHE_JSON, ITEM_STOCK_CACHE_JSON)
    existed = {path: os.path.isfile(path) for path in paths}
    temps, prevs, replaced = [], {}, []

    def commit(temp_path, path):
        replaced.append(path)               # recorded first: a failed replace is restored from its .prev copy, which is identical
        _commit_json(temp_path, path)
        temps.remove(temp_path)

    try:
        for path, data in ((CAR_MASTER_CACHE_JSON, car_master), (ITEM_STOCK_CACHE_JSON, item_stock)):
            temps.append(_write_json_temp(path, data))
        car_temp, stock_temp = temps
        for path in paths:
            if existed[path]:
                shutil.copy2(path, path + ".prev")
                prevs[path] = path + ".prev"
        commit(car_temp, CAR_MASTER_CACHE_JSON)
        hierarchy_temp = _write_json_temp(MAIN_HIERARCHY_CACHE_JSON, _build_main_hierarchy_structure(main_hierarchy))
        temps.append(hierarchy_temp)
        commit(hierarchy_temp, MAIN_HIERARCHY_CACHE_JSON)
        commit(stock_temp, ITEM_STOCK_CACHE_JSON)
        load_data(refresh_first=False)
    except Exception:
        for path in replaced:
            try:
                if path in prevs:
                    for attempt in range(10):      # same Windows retry as _commit_json
                        try:
                            os.replace(prevs[path], path)
                            del prevs[path]
                            break
                        except PermissionError:
                            if attempt == 9:
                                raise              # the .prev copy stays on disk so the data can still be recovered by hand
                            time.sleep(0.05)
                elif not existed[path] and os.path.isfile(path):
                    os.remove(path)
                _note_json_written(path)
            except Exception:
                logger.exception("Cloud intake: could not put %s back", os.path.basename(path))
        if replaced:
            try:
                load_data(refresh_first=False)
            except Exception:
                logger.exception("Cloud intake: reload after restoring the previous files failed")
        raise
    finally:
        for leftover in temps + list(prevs.values()):
            try:
                os.remove(leftover)
            except OSError:
                pass


# ============================================================
# STOCK MANAGEMENT, PART A -- silent capture (no pages)
# ============================================================
# Stock changes are remembered in the main database (so the nightly backup carries them):
#   * stock history: every accepted feeder push is compared with the last accepted one and the differences are
#     written as stock_events. item_stock only lists items with qty > 0, so an item missing from a push is 0.
# Nothing here may ever fail a push or a page: every caller wraps these in try/except and only logs.
STOCK_PRUNE_EVENT_DAYS = 400
STOCK_SUSPICIOUS_MIN_VANISHED = 50
STOCK_SUSPICIOUS_PERCENT = 15
STOCK_SUSPICIOUS_ACCEPT_AFTER = 3          # consecutive suspicious pushes (about 9 minutes) before the new level is trusted

_STOCK_CAPTURE_LOCK = threading.Lock()


def _stock_now_utc():
    """The one clock of this feature (a test replaces it). Always timezone-aware UTC."""
    return datetime.now(timezone.utc)


def _today_ist():
    """The calendar day in India (UTC+5:30) as YYYY-MM-DD, whatever time zone this machine is set to."""
    return (_stock_now_utc() + timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d")


def _ist_day_minus(days):
    return (_stock_now_utc() + timedelta(hours=5, minutes=30) - timedelta(days=days)).strftime("%Y-%m-%d")


def _stock_item_key(name):
    return " ".join(str(name or "").split()).upper()            # the same as collapsing whitespace, stripping and upper-casing, but faster


def _stock_in_stock_map(item_stock_clean):
    """{item_key: (display_name, qty)} for the items that count as in stock. Mirrors how the site itself reads the
    stock file (_load_training_stock_qty_map and friends): keyed by the cleaned upper-case name, a later row replaces
    an earlier one, and a row whose quantity is 0 or less is ignored (so it never replaces a positive one)."""
    current = {}
    for row in item_stock_clean or []:
        name = str(row.get("item_name") or "").strip()
        try:
            qty = int(row.get("qty") or 0)
        except (TypeError, ValueError):
            continue
        if name and qty > 0:
            current[_stock_item_key(name)] = (name, qty)
    return current


def _capture_meta_get(conn, key):
    row = conn.execute("SELECT value FROM capture_meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def _capture_meta_set(conn, key, value):
    conn.execute(
        "INSERT INTO capture_meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )


def _auto_receive_orders(events, conn=None):
    """Order tracker: when the stock of an item that has an open order goes UP, the oldest open order for it is marked
    received (quantity = the actual rise). The tracker is a reminder, not accounting: a smaller rise than ordered still
    counts. `events` are (item_key, item_name, qty_before, qty_after); runs inside the capture transaction."""
    if conn is None:
        return None
    rises = {key: after - before for key, _name, before, after in events if after > before}
    if not rises:
        return None
    received_at = _stock_now_utc().strftime("%Y-%m-%dT%H:%M:%S")
    claimed = set()
    for order_id, item_key in conn.execute("SELECT id, item_key FROM restock_orders WHERE status = 'ordered' ORDER BY ordered_at_utc, id").fetchall():
        if item_key in rises and item_key not in claimed:
            claimed.add(item_key)
            conn.execute("UPDATE restock_orders SET status = 'received', received_at_utc = ?, qty_received = ? WHERE id = ?",
                         (received_at, rises[item_key], order_id))
    return None


def _prune_stock_history(conn, day):
    """Once per IST day: stock events older than 400 days. (The old car_interest_daily and search_miss_daily tables are no
    longer written, read or pruned; they stay in the database, unused.)"""
    if _capture_meta_get(conn, "last_prune_day_ist") == day:
        return
    conn.execute("DELETE FROM stock_events WHERE day_ist < ?", (_ist_day_minus(STOCK_PRUNE_EVENT_DAYS),))
    _capture_meta_set(conn, "last_prune_day_ist", day)


def _capture_stock_changes(item_stock_clean):
    """Compares a validated push with the last accepted quantities and records the differences, all in one
    transaction. The first ever call only fills the baseline. A push in which a large share of the items vanish is
    treated as suspicious (a feeder or Tally glitch must never become fake 'everything sold' history): nothing is
    written until the same picture arrives three times in a row, and then it becomes the new baseline WITHOUT events."""
    current = _stock_in_stock_map(item_stock_clean)
    now_utc = _stock_now_utc()
    now_text = now_utc.strftime("%Y-%m-%dT%H:%M:%S")
    day = _today_ist()
    with _STOCK_CAPTURE_LOCK, db.get_connection() as conn:
        state = {row[0]: (row[1], row[2]) for row in conn.execute("SELECT item_key, item_name, qty FROM stock_state")}
        started = _capture_meta_get(conn, "stock_tracking_started_at_utc")
        if not state and not started:
            if current:
                conn.executemany(
                    "INSERT INTO stock_state (item_key, item_name, qty, updated_at_utc) VALUES (?, ?, ?, ?)",
                    [(key, name, qty, now_text) for key, (name, qty) in current.items()],
                )
                _capture_meta_set(conn, "stock_tracking_started_at_utc", now_text)
            return

        vanished = [key for key in state if key not in current]
        streak = int(_capture_meta_get(conn, "suspicious_push_streak") or 0)
        if (len(vanished) >= STOCK_SUSPICIOUS_MIN_VANISHED
                and len(vanished) * 100 > STOCK_SUSPICIOUS_PERCENT * len(state)):
            streak += 1
            if streak >= STOCK_SUSPICIOUS_ACCEPT_AFTER:
                logger.warning(
                    "Stock capture: %d of %d items missing for %d pushes in a row; accepting the new stock list as the "
                    "baseline without recording sales", len(vanished), len(state), streak)
                conn.execute("DELETE FROM stock_state")
                conn.executemany(
                    "INSERT INTO stock_state (item_key, item_name, qty, updated_at_utc) VALUES (?, ?, ?, ?)",
                    [(key, name, qty, now_text) for key, (name, qty) in current.items()],
                )
                _capture_meta_set(conn, "suspicious_push_streak", 0)
            else:
                logger.warning(
                    "Stock capture: %d of %d items missing from this push (suspicious, %d in a row); nothing recorded",
                    len(vanished), len(state), streak)
                _capture_meta_set(conn, "suspicious_push_streak", streak)
            return

        events, upserts = [], []
        for key, (name, qty) in current.items():
            old = state.get(key)
            if old is None:
                events.append((day, key, name, 0, qty, now_text))
                upserts.append((key, name, qty, now_text))
            elif old[1] != qty:
                events.append((day, key, name, old[1], qty, now_text))
                upserts.append((key, name, qty, now_text))
        for key in vanished:
            events.append((day, key, state[key][0], state[key][1], 0, now_text))
        if vanished:
            conn.executemany("DELETE FROM stock_state WHERE item_key = ?", [(key,) for key in vanished])
        if upserts:
            conn.executemany(
                "INSERT INTO stock_state (item_key, item_name, qty, updated_at_utc) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(item_key) DO UPDATE SET item_name = excluded.item_name, qty = excluded.qty, "
                "updated_at_utc = excluded.updated_at_utc",
                upserts,
            )
        if events:
            conn.executemany(
                "INSERT INTO stock_events (day_ist, item_key, item_name, qty_before, qty_after, at_utc) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                events,
            )
            try:
                _auto_receive_orders([(e[1], e[2], e[3], e[4]) for e in events], conn)
            except Exception:
                logger.exception("Stock capture: marking orders received failed")   # the history itself is still saved
        if streak:
            _capture_meta_set(conn, "suspicious_push_streak", 0)
        _prune_stock_history(conn, day)


# ============================================================
# STOCK MANAGEMENT, PART B -- the admin pages
# ============================================================
# One admin-only page (/admin/stock_mgmt) with five tabs, fed by ONE admin-only JSON route that returns at most 100
# rows per answer, plus two POST routes for the order list / orders and one for the settings. Everything is computed
# from the capture tables (stock_state, stock_events) and the sales lines with SQL aggregates and
# from the hierarchy the app already keeps in memory -- the stock files are never re-read here.
STOCK_MGMT_PAGE_SIZE = 100
STOCK_MGMT_CACHE_SECONDS = 60
STOCK_MGMT_CACHE_MAX = 50
STOCK_MGMT_MIN_HISTORY_DAYS = 7
STOCK_MGMT_MAX_QTY = 100000
STOCK_MGMT_MAX_NOTE = 200
STOCK_MGMT_MAX_SEARCH = 80
STOCK_MGMT_MAX_LINES = 2000
STOCK_MGMT_TABS = ("needs", "order", "ordered", "slow")
STOCK_MGMT_SETTING_LIMITS = {          # key -> (lowest, highest, default)
    "keep_max": (1, 10, 3),                # the most pieces the shop keeps of one design
    "first_min_sold": (2, 50, 3),          # units sold in the last 90 days for a design to be on "Order first"
    "min_sold": (1, 50, 1),                # units a sold-out design must have sold in the window to be listed
    "window_days": (30, 365, 90),          # only 30, 90 or 365 (STOCK_MGMT_WINDOW_CHOICES)
    "last_piece_min_sold": (1, 50, 2),     # units a last piece must have sold in the last 180 days
    "thin_ratio_percent": (10, 90, 50),    # a car is thin at or under this share of its active designs in stock
    "thin_min_designs": (2, 50, 4),        # a car needs at least this many active designs to be called thin
    "show_last_piece": (0, 1, 0),          # off: "To replace" already has every last piece that sold and was not replaced
    "include_admin": (0, 1, 1),            # admin opens count towards a car's interest
}
STOCK_MGMT_WINDOW_CHOICES = (30, 90, 365)
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

_STOCK_MGMT_LOCK = threading.Lock()          # guards the small result cache
_STOCK_MGMT_WRITE_LOCK = threading.Lock()    # one order-list / order change at a time
_stock_mgmt_cache = {}                       # key -> (monotonic time, payload); at most STOCK_MGMT_CACHE_MAX entries
_stock_catalogue_cache = {"fingerprint": None, "index": None}


class _StockMgmtError(Exception):
    def __init__(self, message, status=400, **extra):
        super().__init__(message)
        self.status = status
        self.extra = extra


def _stock_mgmt_cache_clear():
    with _STOCK_MGMT_LOCK:
        _stock_mgmt_cache.clear()


def _stock_mgmt_cached(key, compute):
    now = time.monotonic()
    with _STOCK_MGMT_LOCK:
        hit = _stock_mgmt_cache.get(key)
        if hit is not None and now - hit[0] < STOCK_MGMT_CACHE_SECONDS:
            return hit[1]
    payload = compute()
    with _STOCK_MGMT_LOCK:
        if len(_stock_mgmt_cache) >= STOCK_MGMT_CACHE_MAX and key not in _stock_mgmt_cache:
            del _stock_mgmt_cache[min(_stock_mgmt_cache, key=lambda k: _stock_mgmt_cache[k][0])]
        _stock_mgmt_cache[key] = (now, payload)
    return payload


def _parse_utc(text):
    """'YYYY-MM-DDTHH:MM:SS' (naive, stored as UTC) -> aware UTC datetime, or None."""
    try:
        return datetime.strptime(str(text)[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _ist_date(moment):
    return (moment + timedelta(hours=5, minutes=30)).date()


def _today_ist_date():
    return _ist_date(_stock_now_utc())


def _stock_tracking_info(conn):
    today = _today_ist_date()
    info = {"stock_since": None, "stock_days": 0, "interest_since": None, "interest_days": 0}
    for prefix, key in (("stock", "stock_tracking_started_at_utc"), ("interest", "interest_tracking_started_at_utc")):
        started = _parse_utc(_capture_meta_get(conn, key))
        if started is not None:
            since = _ist_date(started)
            info[f"{prefix}_since"] = since.isoformat()
            info[f"{prefix}_days"] = max(0, (today - since).days)
    days = info["stock_days"]
    if info["stock_since"] is None:
        info["banner"] = "Stock history has not started yet. It starts with the next stock update."
    else:
        info["banner"] = f"Stock history since {info['stock_since']} ({_plural(days, 'day')})."
        if days < STOCK_MGMT_MIN_HISTORY_DAYS:
            info["banner"] += " Still collecting data. Estimates get better each day."
    if info["interest_since"] is None:
        info["interest_banner"] = "Car interest tracking has not started yet."
    else:
        info["interest_banner"] = f"Tracking started on {info['interest_since']} ({_plural(info['interest_days'], 'day')} ago)."
    return info


def _stock_mgmt_settings(conn):
    values = {key: spec[2] for key, spec in STOCK_MGMT_SETTING_LIMITS.items()}
    for key, value in conn.execute("SELECT key, value FROM stock_mgmt_settings"):
        spec = STOCK_MGMT_SETTING_LIMITS.get(key)
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if spec is not None and spec[0] <= number <= spec[1] and (key != "window_days" or number in STOCK_MGMT_WINDOW_CHOICES):
            values[key] = number
    return values


def _stock_whole(value, lowest, highest):
    """A whole number in range, else None. True/False, 1.5 and text are refused."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if lowest <= value <= highest else None


def _stock_date_text(value, allow_empty=False):
    if value in (None, "") and allow_empty:
        return None
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise _StockMgmtError("The date must look like 2026-04-30")
    try:
        parsed = datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        raise _StockMgmtError("The date must look like 2026-04-30")
    if parsed.year < 2020:
        raise _StockMgmtError("The date must be 2020 or later")
    return value


_STOCK_HAS_LETTER = re.compile(r"[A-Z]")
_STOCK_TOTAL_LINE = re.compile(r"(GRAND )?TOTAL\b")


def _stock_is_real_item(key):
    """Hierarchy children that are real items: has a letter, and is not a total line."""
    return bool(_STOCK_HAS_LETTER.search(key)) and not _STOCK_TOTAL_LINE.match(key)


def _stock_catalogue():
    """{'cars': {car_key: (car_name, [item_key, ...])}, 'items': {item_key: [item_name, [car_key, ...]]}} built from
    the hierarchy the app already holds in memory; rebuilt only when the hierarchy file changes."""
    fingerprint = _file_fingerprint(MAIN_HIERARCHY_CACHE_JSON)
    with _STOCK_MGMT_LOCK:
        cached = _stock_catalogue_cache
        if fingerprint is not None and cached["fingerprint"] == fingerprint and cached["index"] is not None:
            return cached["index"]
    cars, items = {}, {}
    for entry in _load_main_hierarchy_payload():
        parent = str(entry.get("parent") or "").strip()
        car_key = _stock_item_key(parent)
        if not car_key:
            continue
        seen = set()
        for child in entry.get("children") or []:
            name = str(child.get("item_name") or "").strip()
            item_key = _stock_item_key(name)
            if not item_key or item_key in seen or not _stock_is_real_item(item_key):
                continue
            seen.add(item_key)
            items.setdefault(item_key, [name, []])[1].append(car_key)
        cars[car_key] = (parent, sorted(seen))
    index = {"cars": cars, "items": items}
    with _STOCK_MGMT_LOCK:
        _stock_catalogue_cache.update(fingerprint=fingerprint, index=index)
    return index


def _stock_state_map(conn):
    return {row[0]: (row[1], row[2]) for row in conn.execute("SELECT item_key, item_name, qty FROM stock_state")}


def _stock_open_orders(conn):
    """{item_key: {'id', 'ordered_on'}} for the OLDEST open order of each item."""
    found = {}
    for order_id, item_key, ordered_at in conn.execute(
            "SELECT id, item_key, ordered_at_utc FROM restock_orders WHERE status = 'ordered' ORDER BY ordered_at_utc, id"):
        if item_key not in found:
            moment = _parse_utc(ordered_at)
            found[item_key] = {"id": order_id, "ordered_on": _ist_date(moment).isoformat() if moment else None}
    return found


# What kind of product a design is, from its name and its group in Tally (the "car" above it). Tally's own stock categories are
# mostly the seat-cover range (Pearl, Ruby, Napa ...) and are filed inconsistently (many body covers sit under Accessories), so the
# name and group are used instead. Checked on 10 Dec 2026 against the laptop Tally's 13,988 categorised items: agrees about 93% of
# the time, and most of the rest are items Tally files oddly (car flooring under a seat-cover range, body covers under Accessories).
STOCK_KINDS = (
    ("Curtains", re.compile(r"CURTAIN")),
    ("Body covers", re.compile(r"BODY ?COVER|B/COVER")),
    ("Steering covers", re.compile(r"STEERING|STG COVER|\bSTC\b|LEATHER WRAP")),
    ("Mats", re.compile(r"\bMATS?\b|MATTING|GRASS|7 ?'? ?D\b|\b[57] ?X\b|FLOOR|FOOT ?MAT|TRAY")),
    ("Accessories", re.compile(r"TOWEL|PERFUME|FRESH|\bLED\b|SPEAKER|ORGANI[SZ]ER|NECK ?REST|CUSHION|PILLOW|CAR DUSTER|MUD ?FLAP|CABLE|"
                               r"BRUSH|MICRO ?FIB|POLISH|WAX|COMPOUND|DAMPENING|ROLLER|WIPE|SEAT ?BELT|JOPASU|ACCESSOR")),
)
STOCK_KIND_DEFAULT = "Seat covers"
STOCK_KIND_ORDER = (STOCK_KIND_DEFAULT,) + tuple(name for name, _ in STOCK_KINDS)


def _stock_kind(name, car):
    text = f"{name or ''} | {car or ''}".upper()
    for kind, pattern in STOCK_KINDS:
        if pattern.search(text):
            return kind
    return STOCK_KIND_DEFAULT


def _stock_car_of(item_key, catalogue):
    """The car an item is listed under on the Needs restocking tab: the first car in the hierarchy that has it."""
    entry = catalogue["items"].get(item_key)
    if entry and entry[1]:
        return catalogue["cars"][entry[1][0]][0]
    return "Other (not under a car)"


def _stock_page(rows, page):
    start = (page - 1) * STOCK_MGMT_PAGE_SIZE
    return {"rows": rows[start:start + STOCK_MGMT_PAGE_SIZE], "total": len(rows), "page": page,
            "more": start + STOCK_MGMT_PAGE_SIZE < len(rows)}


def _stock_car_interest(conn, include_admin):
    """{car_key: times the car was opened in the last 30 days}, read from the activity log the Usage Charts already
    keep (user_activity, action 'view_car'), so it has history from day one. A reload within 10 minutes is already
    one row there. Dealers always count; admins only when `include_admin`."""
    roles = ("customer", "admin") if include_admin else ("customer",)
    marks = ",".join("?" for _ in roles)
    cutoff = (_stock_now_utc() - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S")
    counts = {}
    for detail, total in conn.execute(
            f"SELECT a.detail, COUNT(*) FROM user_activity a JOIN users u ON u.id = a.user_id "
            f"WHERE a.action = 'view_car' AND a.at_utc >= ? AND u.role IN ({marks}) GROUP BY a.detail", (cutoff, *roles)):
        key = _stock_item_key(detail)
        if key:
            counts[key] = counts.get(key, 0) + total
    return counts


STOCK_NEEDS_SECTIONS = ("first", "sold", "last", "thin")
STOCK_SLOW_SORTS = ("waiting", "pieces")
_SALES_NET = "CASE WHEN kind = 'sale' THEN qty ELSE -qty END"

# "How often did designs like this sell again?" -- learned from the shop's own sales (_stock_sell_again).
STOCK_AGAIN_PAST_DAYS = 90            # designs are grouped by what they sold in this many days before a past date
STOCK_AGAIN_DAYS = 30                 # ... and checked for a sale in this many days from that date
STOCK_AGAIN_STEP_DAYS = 7             # one past date a week
STOCK_AGAIN_MIN_DATES = 4             # fewer past dates than this: say nothing yet
STOCK_AGAIN_MAX_DATES = 53
STOCK_AGAIN_MIN_SEEN = 100            # a group needs this many cases before its share is shown
STOCK_AGAIN_MAX_GAPS = 0.03           # more past dates than this share rebuilding to negative stock: the purchases are not to be trusted
STOCK_AGAIN_GROUPS = ((1, "1"), (2, "2"), (3, "3 or 4"), (5, "5 to 9"), (10, "10 or more"))     # (lowest units, label)


def _stock_again_group(units):
    """The index in STOCK_AGAIN_GROUPS for a design that sold `units` (1 or more)."""
    return sum(1 for lowest, _label in STOCK_AGAIN_GROUPS if units >= lowest) - 1


def _stock_never_falling(shares):
    """[(share, weight)] -> shares that never go down as sales go up: neighbours in the wrong order are averaged together
    (pool adjacent violators), so a small group's noise cannot say that selling more makes a design less likely to sell."""
    blocks = []                                                    # [share, weight, how many groups]
    for share, weight in shares:
        blocks.append([share, weight, 1])
        while len(blocks) > 1 and blocks[-2][0] > blocks[-1][0]:
            high, low = blocks.pop(-2), blocks.pop()
            total = high[1] + low[1]
            blocks.append([(high[0] * high[1] + low[0] * low[1]) / total, total, high[2] + low[2]])
    return [block[0] for block in blocks for _ in range(block[2])]


_stock_again_cache = {"signature": None, "value": None}      # these figures change only when the sales do


def _stock_sell_again(conn, covered_from):
    """_stock_sell_again_compute(), kept until the stored sales or how far back they reach change. The signature is cheap on
    purpose (every calculation asks for it): the number of rows, the newest row, the first and last day, and the time of
    the last push the site accepted, which changes even when a push replaces rows by the same number of rows."""
    signature = tuple(conn.execute("SELECT (SELECT COUNT(*) FROM sales_lines), (SELECT MAX(rowid) FROM sales_lines), "
                                   "(SELECT MIN(day) FROM sales_lines), (SELECT MAX(day) FROM sales_lines)").fetchone())
    signature += tuple(conn.execute("SELECT (SELECT COUNT(*) FROM purchase_lines), (SELECT MAX(rowid) FROM purchase_lines)").fetchone())
    signature += (_capture_meta_get(conn, "sales_last_accepted"), _capture_meta_get(conn, "purchases_last_accepted"), covered_from)
    with _STOCK_MGMT_LOCK:
        if _stock_again_cache["signature"] == signature:
            return _stock_again_cache["value"]
    value = _stock_sell_again_compute(conn, covered_from)
    with _STOCK_MGMT_LOCK:
        _stock_again_cache.update(signature=signature, value=value)
    return value


def _stock_purchases_complete(conn, since, last_sale_day):
    """True when the purchases reach back to (about) `since` and are as recent as the sales, so past stock can be rebuilt."""
    first, last = conn.execute("SELECT (SELECT MIN(day) FROM purchase_lines), (SELECT MAX(day) FROM purchase_lines)").fetchone()
    return bool(first) and _ordinal(first) <= _ordinal(since) + 45 and _ordinal(last) >= _ordinal(last_sale_day) - 21


def _stock_out_days(conn, keys):
    """{item_key: day} the day each design in `keys` (all out of stock now) last ran out, rebuilt from the sales and the
    purchases (walking back from an empty shelf today). Only while the purchases are complete (see above); a design whose
    records never show it in stock is left out."""
    first_day, last_day = conn.execute("SELECT (SELECT MIN(day) FROM sales_lines), (SELECT MAX(day) FROM sales_lines)").fetchone()
    if not keys or not first_day or not _stock_purchases_complete(conn, first_day, last_day):
        return {}
    found = {}
    keys = list(keys)
    for start in range(0, len(keys), 400):
        chunk = keys[start:start + 400]
        marks = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"SELECT item_key, day, SUM(net) FROM (SELECT item_key, day, -({_SALES_NET}) AS net FROM sales_lines WHERE item_key IN ({marks}) "
            "UNION ALL SELECT item_key, day, CASE WHEN kind = 'purchase' THEN qty ELSE -qty END FROM purchase_lines "
            f"WHERE item_key IN ({marks})) GROUP BY item_key, day ORDER BY item_key, day DESC", chunk + chunk)
        level, current = 0, None
        for key, day, net in rows:
            if key != current:
                level, current = 0, key                  # an empty shelf today
            if key in found:
                continue
            before = level - net                          # the shelf at the start of that day
            if before > 0 and level <= 0:
                found[key] = day
            level = before
    return found


def _stock_bought_since(conn, since, last_sale_day):
    """{item_key: (days, running net bought)} from `since`, when the purchases are complete enough to rebuild past stock:
    they reach back to (about) `since` and are as recent as the sales. Else None."""
    if not _stock_purchases_complete(conn, since, last_sale_day):
        return None
    found = {}
    for key, day, net in conn.execute("SELECT item_key, day, SUM(CASE WHEN kind = 'purchase' THEN qty ELSE -qty END) FROM purchase_lines "
                                      "WHERE day >= ? GROUP BY item_key, day ORDER BY item_key, day", (since,)):
        days, running = found.setdefault(key, ([], [0]))
        days.append(_ordinal(day))
        running.append(running[-1] + net)
    return found


def _stock_sell_again_compute(conn, covered_from):
    """Of the designs that had sold N units in the 90 days before a past date, what share sold again in the 30 days from
    it. Looked at once a week, and only where both stretches lie inside the sales history. None while that history is too
    short.

    With complete purchases the stock on a past date can be rebuilt (today's stock, less what was bought since, plus what
    was sold since), and only dates on which the design WAS in stock are counted: "if you have it, how often does it
    sell". Without them a design that had nothing to sell counts as "not sold again", which makes the shares too low
    ("in_stock_only" says which of the two was done). Checked on the shop's April to November 2026: 0.4% of designs
    rebuilt to a negative stock. On April 2025 to November 2026 (71 weekly dates, in stock only) the shares were 32/45/55/74/87%
    and the same within 3 points on the 2025 dates and on the 2026 dates: they hold from year to year."""
    from bisect import bisect_left
    from itertools import groupby

    last_day = conn.execute("SELECT MAX(day) FROM sales_lines").fetchone()[0]
    if not covered_from or not last_day:
        return None
    # months the shop sent empty (before its company's first entry) are "covered" but are not evidence of anything
    covered_from = max(covered_from, conn.execute("SELECT MIN(day) FROM sales_lines").fetchone()[0])
    earliest = _ordinal(covered_from) + STOCK_AGAIN_PAST_DAYS
    newest = _ordinal(last_day) - STOCK_AGAIN_DAYS + 1
    cutoffs = list(range(newest, earliest - 1, -STOCK_AGAIN_STEP_DAYS))[:STOCK_AGAIN_MAX_DATES]
    if len(cutoffs) < STOCK_AGAIN_MIN_DATES:
        return None
    since = datetime.fromordinal(cutoffs[-1] - STOCK_AGAIN_PAST_DAYS).date().isoformat()
    # two tallies: every case, and only the cases where the design was in stock on that date
    seen, again = [0] * len(STOCK_AGAIN_GROUPS), [0] * len(STOCK_AGAIN_GROUPS)
    held, held_again = [0] * len(STOCK_AGAIN_GROUPS), [0] * len(STOCK_AGAIN_GROUPS)
    cases = gaps = 0
    bought = _stock_bought_since(conn, since, last_day)
    stock_now = {key: qty for key, qty in conn.execute("SELECT item_key, qty FROM stock_state")} if bought is not None else {}
    rows = conn.execute(f"SELECT item_key, day, SUM({_SALES_NET}) FROM sales_lines WHERE day >= ? GROUP BY item_key, day ORDER BY item_key, day", (since,))
    for item, lines in groupby(rows, key=lambda row: row[0]):      # one design at a time: only its own days are held
        days, running = [], [0]
        for _item, day_text, net in lines:
            days.append(_ordinal(day_text))
            running.append(running[-1] + net)
        for cutoff in cutoffs:
            start, middle = bisect_left(days, cutoff - STOCK_AGAIN_PAST_DAYS), bisect_left(days, cutoff)
            units = running[middle] - running[start]
            if units <= 0:
                continue
            group = _stock_again_group(units)
            sold_again = running[bisect_left(days, cutoff + STOCK_AGAIN_DAYS)] - running[middle] > 0
            seen[group] += 1
            again[group] += sold_again
            if bought is not None:
                bought_days, bought_running = bought.get(item, ([], [0]))
                level = stock_now.get(item, 0) - (bought_running[-1] - bought_running[bisect_left(bought_days, cutoff)]) + (running[-1] - running[middle])
                cases += 1
                gaps += level < 0
                if level > 0:
                    held[group] += 1
                    held_again[group] += sold_again
    in_stock_only = bought is not None and cases > 0 and gaps <= STOCK_AGAIN_MAX_GAPS * cases and any(n >= STOCK_AGAIN_MIN_SEEN for n in held)
    if in_stock_only:
        seen, again = held, held_again
    enough = [i for i in range(len(seen)) if seen[i] >= STOCK_AGAIN_MIN_SEEN]
    if not enough:
        return None
    shares = dict(zip(enough, _stock_never_falling([(again[i] / seen[i], seen[i]) for i in enough])))
    return {"dates": len(cutoffs), "days": STOCK_AGAIN_DAYS, "past_days": STOCK_AGAIN_PAST_DAYS, "in_stock_only": in_stock_only,
            "groups": [{"label": label, "percent": int(shares[i] * 100 + 0.5) if i in shares else None, "seen": seen[i]}
                       for i, (_lowest, label) in enumerate(STOCK_AGAIN_GROUPS)]}


def _stock_day_words(day_text):
    """2026-12-03 -> 3 Dec 2026 (for a sentence), None for no day."""
    if not day_text:
        return None
    return "%d %s %s" % (int(day_text[8:10]), _MONTHS[int(day_text[5:7]) - 1], day_text[:4])


def _ordinal(day_text):
    try:
        return datetime.fromisoformat(day_text).toordinal() if day_text else 0
    except ValueError:
        return 0


STOCK_USUAL_BUY_MAX = 24             # a design's own habit is followed, but never beyond this many


def _stock_last_bought(conn):
    """{item_key: (last day bought, how many came that day, usual quantity, on how many days it was bought, and on how many of the
    last 365 days)} from the purchase lines; the usual quantity is the median of its last three purchases. Empty until the shop sends them."""
    found, history, year = {}, {}, _ist_day_minus(364)
    for key, day, qty in conn.execute("SELECT item_key, day, SUM(CASE WHEN kind = 'purchase' THEN qty ELSE -qty END) FROM purchase_lines "
                                      "GROUP BY item_key, day ORDER BY item_key, day"):
        if qty > 0:
            history.setdefault(key, []).append((day, qty))
    for key, days in history.items():
        recent = sorted(qty for _day, qty in days[-3:])
        middle = recent[len(recent) // 2] if len(recent) % 2 else (recent[len(recent) // 2 - 1] + recent[len(recent) // 2] + 1) // 2
        found[key] = (days[-1][0], days[-1][1], min(STOCK_USUAL_BUY_MAX, middle), len(days), sum(1 for day, _qty in days if day >= year))
    return found


STOCK_FIRST_BUY_BOOST = 0.4           # "Order first" ranking: extra weight for each earlier purchase of the design ...
STOCK_FIRST_BUY_BOOST_MAX = 8         # ... counting at most this many purchases


def _stock_recency_weight(conn, today):
    """{item_key: [weight, capped weight]}: units sold in the last 90 days, each counted half as much for every 30 days since it was
    sold. A design that sold last week says more about what will sell next than one that sold the same number two months ago. On the
    shop's own purchases (cut-off weeks from July to November 2026) this ordered the designs the shop went on to buy again better than
    plain units. The capped one (stock_policy.recent_weight) lets no single day pass for steady selling."""
    days = {(today - timedelta(days=age)).isoformat(): stock_policy.recent_weight(1, age) for age in range(90)}
    rows, found, last = conn.cursor(), {}, None
    rows.row_factory = None                               # plain tuples: this reads every design's every selling day
    for key, day, net in rows.execute(f"SELECT item_key, day, SUM({_SALES_NET}) FROM sales_lines WHERE day >= ? GROUP BY item_key, day",
                                      ((today - timedelta(days=89)).isoformat(),)):
        if net > 0:
            weight = days.get(day, 1.0)                   # a day after today (a bill dated ahead) counts in full
            if key != last:
                kept, last = found.setdefault(key, [0.0, 0.0]), key
            kept[0] += net * weight
            kept[1] += min(net, stock_policy.DAY_CAP) * weight
    return found


def _stock_to_replace(conn, since):
    """The shop's own rule, out goes one, in comes one: {item_key: pieces that went out from `since` on and are neither back nor on order}.

    Followed day by day, so buying more than went out raises the level that is kept, and never hides a later sale. An order answers
    everything that went out before it (also when fewer were ordered on purpose); its goods then only fill that order when they come.
    What is sold after the order counts again. On the shop's books (22 past dates, designs with 1 or none left) ordering just this ran out
    within three weeks as rarely as its usual purchase quantity did, and left less unsold of the slow designs."""
    days, orders = {}, {}
    for key, day, out, came in conn.execute(
            f"SELECT item_key, day, SUM(out), SUM(came) FROM (SELECT item_key, day, {_SALES_NET} AS out, 0 AS came FROM sales_lines WHERE day >= ? "
            "UNION ALL SELECT item_key, day, 0, CASE WHEN kind = 'purchase' THEN qty ELSE -qty END FROM purchase_lines WHERE day >= ?) "
            "GROUP BY item_key, day", (since, since)):
        days.setdefault(key, {})[day] = (out, came)
    for key, status, ordered, received, ordered_at in conn.execute(
            "SELECT item_key, status, qty_ordered, qty_received, ordered_at_utc FROM restock_orders WHERE status IN ('ordered', 'received')"):
        day = _stock_order_day(ordered_at)
        if day < since:
            if status == "received":
                continue
            day = ""                                       # still open from before the period: it only waits for its goods
        entry = orders.setdefault(key, {}).setdefault(day, [0, 0])
        entry[0] += ordered
        entry[1] += ordered if status == "ordered" else (received or 0)      # a short delivery leaves the rest to replace
    found = {}
    for key, moves in days.items():
        placed = orders.get(key, {})
        need = waiting = 0
        for day in sorted(set(moves) | set(placed)):
            out, came = moves.get(day, (0, 0))
            if day in placed:
                ordered, counted = placed[day]
                need = max(0, min(need, ordered) + out - counted)
                waiting += counted
            else:
                need = max(0, need + out)
            filled = min(waiting, max(0, came))
            waiting -= filled
            need = max(0, need - (came - filled))
        if need:
            found[key] = need
    return found


def _stock_judge_ready(conn, covered_from, today):
    """True when the records are long and fresh enough for stock_policy's chance: about a year of sales and of purchases."""
    first, last = conn.execute("SELECT (SELECT MIN(day) FROM purchase_lines), (SELECT MAX(day) FROM purchase_lines)").fetchone()
    longest = _ist_day_minus(stock_policy.MIN_HISTORY_DAYS)
    return bool(covered_from and first) and covered_from <= longest and first <= longest and _ordinal(last) >= today.toordinal() - 45


STOCK_ASKED_DAYS = 30                 # a customer's request counts as demand for this long
STOCK_ASIDE_DAYS = {"enough": 14, "later": 30, "stop": 365}      # "Not now": why, and for how long the design is left off the lists


def _stock_asked(conn):
    """{item_key: how often customers asked for it in the last STOCK_ASKED_DAYS days while it was not there}, from the learning log."""
    since = (_stock_now_utc() - timedelta(days=STOCK_ASKED_DAYS)).strftime("%Y-%m-%dT%H:%M:%S")
    return {key: n for key, n in conn.execute("SELECT item_key, COUNT(*) FROM stock_action_log WHERE action = 'asked' AND at_utc >= ? "
                                              "GROUP BY item_key", (since,)) if key}


def _stock_aside(conn):
    """{item_key: {...}}: the designs the owner has set aside with "Not now", until their day comes."""
    return {row[0]: {"item_key": row[0], "item_name": row[1], "reason": row[2], "until": row[3]} for row in conn.execute(
        "SELECT item_key, item_name, reason, until_day FROM stock_aside WHERE until_day > ? ORDER BY item_name", (_today_ist(),))}


def _stock_first_tier(units):
    """The group the page puts a design in (10 or more / 5 to 9 / 3 or 4 / fewer), as a number: higher is the bigger seller."""
    return 3 if units >= 10 else 2 if units >= 5 else 1 if units >= 3 else 0


def _stock_needs_compute(conn, settings):
    """Everything the Needs-restocking lists are made of, from the sales lines the shop pushes, the stock now, the
    stock changes the site has seen and the car interest in the Usage Charts activity log. Net sold = units sold minus
    units returned, never below 0. Computed once per (data, settings) and cached by the caller."""
    state = _stock_state_map(conn)
    catalogue = _stock_catalogue()
    orders = _stock_open_orders(conn)
    on_list = {row[0] for row in conn.execute("SELECT item_key FROM restock_draft")}
    today = _today_ist_date()
    window = settings["window_days"]
    d_window, d90, d180, d365 = (_ist_day_minus(n - 1) for n in (window, 90, 180, 365))
    sales = {}
    for key, net_w, net_90, net_180, net_365, last, first_90 in conn.execute(
            f"SELECT item_key, SUM(CASE WHEN day >= ? THEN {_SALES_NET} ELSE 0 END), "
            f"SUM(CASE WHEN day >= ? THEN {_SALES_NET} ELSE 0 END), SUM(CASE WHEN day >= ? THEN {_SALES_NET} ELSE 0 END), "
            f"SUM({_SALES_NET}), MAX(CASE WHEN kind = 'sale' THEN day END), MIN(CASE WHEN kind = 'sale' AND day >= ? THEN day END) "
            "FROM sales_lines WHERE day >= ? GROUP BY item_key",
            (d_window, d90, d180, d90, d365)):
        sales[key] = {"name": None, "w": max(0, net_w), "n90": max(0, net_90), "n180": max(0, net_180), "n365": net_365, "last": last,
                      "days_year": 0,
                      "repeat": first_90 is not None and first_90 != last}     # sold on at least two different days in the last 90
    unknown = [key for key in sales if key not in catalogue["items"]]       # names are only needed for designs the catalogue does not know
    for start in range(0, len(unknown), 500):
        chunk = unknown[start:start + 500]
        for key, name in conn.execute(f"SELECT item_key, MAX(item_name) FROM sales_lines WHERE item_key IN ({','.join('?' for _ in chunk)}) GROUP BY item_key", chunk):
            sales[key]["name"] = name
    first_day = conn.execute("SELECT MIN(day) FROM sales_lines").fetchone()[0]
    covered_from = _sales_coverage_start(conn, first_day)         # how far back the pushes really reached (the first stored day for older data)
    covers = first_day is not None and covered_from <= d_window    # the sales history reaches back over the whole window
    zero_events = {row[0]: (row[1], row[2]) for row in conn.execute(
        "SELECT item_key, MAX(item_name), MAX(day_ist) FROM stock_events WHERE qty_after = 0 AND qty_before > 0 GROUP BY item_key")}
    usual = {}
    for key, after in conn.execute("SELECT item_key, qty_after FROM stock_events WHERE qty_after > qty_before AND day_ist >= ? ORDER BY day_ist, id", (d365,)):
        usual[key] = after                                         # the last one wins: the most recent restock
    keep_max = settings["keep_max"]
    sell_again = _stock_sell_again(conn, covered_from)
    last_year = {}                    # {item_key: net units in the 30 days that start a year before today}
    year_ago = _ist_day_minus(365)
    if covered_from is not None and covered_from <= year_ago:
        last_year = {key: net for key, net in conn.execute(
            f"SELECT item_key, SUM({_SALES_NET}) FROM sales_lines WHERE day >= ? AND day <= ? GROUP BY item_key",
            (year_ago, _ist_day_minus(336))) if net > 0}

    def on_hand(key):
        return state[key][1] if key in state else 0

    bought = _stock_last_bought(conn)
    recency = _stock_recency_weight(conn, today)
    asked, aside = _stock_asked(conn), _stock_aside(conn)
    # one out, one in: only with purchase records over the whole window, else everything sold would look not replaced
    one_for_one = covers and _stock_purchases_complete(conn, d_window, conn.execute("SELECT MAX(day) FROM sales_lines").fetchone()[0])
    replace = _stock_to_replace(conn, d_window) if one_for_one else {}
    judged = _stock_judge_ready(conn, covered_from, today)
    if judged:                        # on how many different days each design sold in the last year
        for key, days in conn.execute("SELECT item_key, COUNT(DISTINCT day) FROM sales_lines WHERE kind = 'sale' AND day >= ? GROUP BY item_key", (d365,)):
            if key in sales:          # a push may add a design between the two queries
                sales[key]["days_year"] = days

    def chance(key):
        """0..1, how likely it is to sell within 30 days if it is on the shelf (stock_policy), or None while the records are too short.
        A customer who asked for it counts like a piece sold: demand the sales cannot show."""
        if not judged:
            return None
        return stock_policy.chance(recency.get(key, (0, 0))[1] + asked.get(key, 0), (sales.get(key) or {}).get("days_year", 0),
                                   bought[key][4] if key in bought else 0)

    def suggested(key):
        """How many to ORDER, and why in one sentence. One out, one in (_stock_to_replace) is the least. A design to order now (very
        likely to sell, 1 or none left) is topped up to what the shop usually buys of it. On 18 past dates of the shop's books that ran
        short as rarely as always buying the usual quantity (30 pieces in three weeks; one out, one in alone 35) and left far less
        unsold after 60 days (1,309 pieces against 1,716). A design on a list for another reason gets 1.
        Without complete purchase records: what the shop usually buys at a time (the median of its last three purchases), else
        up to the usual stock level (the last restock, else about a month of sales), never above the most the shop keeps, less what
        is in stock now. At least 1."""
        if one_for_one and key in sales:
            need = replace.get(key, 0)
            sure = judged and key in bought and key not in orders and on_hand(key) <= 1 and stock_policy.verdict(chance(key)) == "now"
            qty = max(1, min(STOCK_USUAL_BUY_MAX, need), bought[key][2] if sure else 0)
            if need or sales[key]["w"]:
                return qty, stock_policy.replace_why(need, qty, key in orders)
            return qty, stock_policy.qty_why("usual" if qty > 1 else "one", qty)      # listed for another reason: nothing went out lately
        qty, rule = (1, "one") if one_for_one else suggested_by_level(key)
        return qty, stock_policy.qty_why(rule, qty)

    def suggested_by_level(key):
        rec = sales.get(key) or {}
        if key in bought:
            return max(1, bought[key][2]), "usual"
        target = usual[key] if key in usual else int(math.ceil(rec.get("n90", 0) / 3.0))
        wanted = min(keep_max, max(1, target)) - on_hand(key)
        return (wanted, ("level" if key in usual else "month") if wanted == target - on_hand(key) else "one") if wanted > 1 else (1, "one")

    def again_percent(units, repeat):
        if not sell_again or units <= 0 or (units >= 3 and not repeat):      # one bulk bill says little about repeat sales
            return None
        return sell_again["groups"][_stock_again_group(units)]["percent"]

    def make_row(key, name, sold, window_days, last, since, car=None):
        entry = catalogue["items"].get(key)
        recent, repeat = (sales.get(key) or {}).get("n90", 0), (sales.get(key) or {}).get("repeat", False)
        car = car or _stock_car_of(key, catalogue)
        item_name = entry[0] if entry else name or key
        rec, likelihood = sales.get(key) or {}, chance(key)
        qty, qty_why = suggested(key)
        told = ""
        if likelihood is not None:
            told = stock_policy.why(rec.get("days_year", 0), bought[key][4] if key in bought else 0, asked.get(key, 0), _stock_day_words(rec.get("last")),
                                    today.toordinal() - _ordinal(rec["last"]) if rec.get("last") else None)
        elif asked.get(key):
            told = "Customers asked %s lately." % stock_policy._times(asked[key])
        return {"chance": None if likelihood is None else int(likelihood * 100 + 0.5), "asked": asked.get(key, 0), "why": told,
                "verdict": None if likelihood is None else stock_policy.verdict(likelihood), "qty_why": qty_why,
                "item_key": key, "item_name": item_name, "car": car, "kind": _stock_kind(item_name, car), "sold": sold,
                "window_days": window_days, "last_sold": last, "sold_out_since": since, "open_order": orders.get(key),
                "to_replace": replace.get(key, 0), "sold_after_order": key in orders and key in replace,
                "on_order_list": key in on_list, "suggested_qty": qty, "in_stock": on_hand(key), "sold_90": recent,
                "repeat_90": repeat, "again_percent": again_percent(recent, repeat), "last_year": last_year.get(key),
                "usual_buy": bought.get(key, (None, None, None))[2],
                "last_bought": bought.get(key, (None, None, None))[0], "bought_qty": bought.get(key, (None, None, None))[1]}

    wanted_out = [key for key, rec in sales.items() if key not in state and (rec["w"] >= settings["min_sold"] or rec["n90"] >= settings["first_min_sold"])]
    out_days = _stock_out_days(conn, wanted_out)

    def out_day(key):
        """The day it ran out: seen by this site, else rebuilt from the records."""
        return zero_events.get(key, (None, None))[1] or out_days.get(key)

    # 0. order first: sells repeatedly (on different days) and has one piece or none. Best sellers first; an ordered one is left out
    # (it is followed on the Ordered tab). One that is only on the order list stays, greyed by the page.
    hidden, set_aside = set(), {}                      # left out of the lists only because already ordered / set aside with "Not now"

    def not_ordered(key):
        if key in orders:
            hidden.add(key)
            return False
        if key in aside:
            set_aside[key] = aside[key]
            return False
        return True

    # Also here: a design that sells all year though too few lately for the setting (its chance says so), and one that customers asked for
    # and is not there. One big bill is not steady selling, so selling on different days is required.
    def belongs(key, rec):
        if on_hand(key) > 1:
            return False
        if rec["n90"] >= settings["first_min_sold"] and rec["repeat"]:
            return True
        return judged and rec["days_year"] >= 2 and chance(key) >= stock_policy.ADD_FROM

    first_keys = [key for key, rec in sales.items() if (belongs(key, rec) or (key in asked and on_hand(key) == 0)) and not_ordered(key)]
    first_keys += [key for key in asked if key not in sales and on_hand(key) == 0 and key in catalogue["items"] and not_ordered(key)]

    def likely(key):
        """Inside a group, the designs the shop is most likely to buy again come first: units that sold recently count more, and so does
        a design the shop has bought on many days (a regular reorder). Checked on 20 months of the shop's books (April 2025 to November
        2026, 6,394 weekly cases): after 5 or more earlier buys the shop bought the design again within 30 days 67% of the time, after
        1 or 2 buys 41%. 0.4 per buy, up to 8 buys, ranked better than 0.2 up to 5 on both years' dates separately."""
        return recency.get(key, (0.0, 0.0))[0] * (1 + STOCK_FIRST_BUY_BOOST * min(bought.get(key, (None, None, None, 0))[3], STOCK_FIRST_BUY_BOOST_MAX))

    def rank(key, rec):
        """With enough records: the likeliest to sell first. Until then: the bigger sellers first, inside a group by likely()."""
        return (0, -chance(key)) if judged else (-_stock_first_tier(rec["n90"]), -likely(key))

    first_rows = []
    verdicts = {name: 0 for name in stock_policy.VERDICTS} if judged else None        # still to decide: not on the order list yet
    for key in first_keys:
        rec = sales.get(key) or {"n90": 0, "last": None, "name": None}
        if judged and key not in on_list:
            verdicts[stock_policy.verdict(chance(key))] += 1
        first_rows.append((rank(key, rec) + (-rec["n90"], on_hand(key), -_ordinal(rec["last"]), key),
                           (key, rec["name"] or (state[key][0] if key in state else None), rec["n90"], 90, rec["last"],
                            None if key in state else out_day(key), _stock_car_of(key, catalogue))))
    first_rows.sort(key=lambda pair: pair[0])
    first_rows = [entry for _sort, entry in first_rows]

    # 1. to replace: went out in the window and is neither back nor on order, whatever is left on the shelf. While the purchase records
    # do not cover the window: sold out, i.e. not in stock and sold enough (or, with no sales over the window, dropped to zero in it)
    candidates = {}
    for key, rec in sales.items():
        if rec["w"] >= settings["min_sold"] and (key in replace if one_for_one else key not in state):
            candidates[key] = rec["name"]
        elif one_for_one and key in orders and rec["w"] >= settings["min_sold"]:
            hidden.add(key)                               # its order answers what went out
    if not covers:
        for key, (name, zero_day) in zero_events.items():
            if key not in state and key not in candidates and zero_day >= d_window:
                candidates[key] = (sales.get(key) or {}).get("name") or name
    # Only light tuples are kept for the long lists (there can be thousands); the row dictionaries are built for the 100 that are sent.
    sold_rows = []
    for key, name in candidates.items():
        if key in aside or key not in replace:            # one that is ordered is back here only for what went out after the order
            if not not_ordered(key):
                continue
        rec = sales.get(key) or {}
        net = rec.get("w", 0)
        likeliest = -chance(key) if judged and one_for_one else 0       # the likeliest to sell first, else the most sold
        sold_rows.append(((likeliest, -net, -_ordinal(rec.get("last")), key), (key, name, net, window, rec.get("last"), None if key in state else out_day(key), _stock_car_of(key, catalogue))))
    sold_rows = _stock_group_light(sold_rows)
    pieces = sum(replace[entry[0]] for entry in sold_rows) if one_for_one else None
    hidden -= {entry[0] for entry in sold_rows}

    # 2. last piece: one left, and it sells
    last_rows = []
    if settings["show_last_piece"]:
        for key, (name, qty) in state.items():
            rec = sales.get(key)
            if qty == 1 and rec and rec["n180"] >= settings["last_piece_min_sold"] and not_ordered(key):
                last_rows.append(((-rec["n180"], -_ordinal(rec["last"]), key), (key, name, rec["n180"], 180, rec["last"], None, _stock_car_of(key, catalogue))))
    last_rows = _stock_group_light(last_rows)

    # 3. cars running thin: few of the designs that are alive (in stock, or sold in the last year) are in stock
    interest = _stock_car_interest(conn, bool(settings["include_admin"]))
    thin = []
    for car_key, (car_name, item_keys) in catalogue["cars"].items():
        active = [k for k in item_keys if k in state or (k in sales and sales[k]["n365"] > 0)]
        if len(active) < settings["thin_min_designs"]:
            continue
        in_stock = sum(1 for k in active if k in state)
        if in_stock * 100 <= settings["thin_ratio_percent"] * len(active):
            opens = interest.get(car_key, 0)
            missing = sum(sales[k]["n90"] for k in active if k not in state and k in sales)     # what the missing designs sold lately
            thin.append(((-opens, -missing, in_stock / len(active), car_name), {
                "car_key": car_key, "car_name": car_name, "in_stock": in_stock, "active": len(active), "sold_out": len(active) - in_stock,
                "opens": opens, "missing_sold_90": missing}))
    thin.sort(key=lambda pair: pair[0])

    def car_items(car_key):
        entry = catalogue["cars"].get(car_key)
        rows = []
        for key in (entry[1] if entry else []):
            if key not in state and key in sales and sales[key]["n365"] > 0 and key not in orders:
                rec = sales[key]
                rows.append(((-rec["w"], -_ordinal(rec["last"]), key), make_row(key, rec["name"], rec["w"], window, rec["last"], out_day(key))))
        rows.sort(key=lambda pair: pair[0])
        return [row for _key, row in rows]

    tracking = _stock_tracking_info(conn)
    if first_day:
        days = max(0, (today - datetime.strptime(first_day, "%Y-%m-%d").date()).days)
        banner = {"text": f"Sales history from {first_day} ({_plural(days, 'day')}).", "calm": days >= 90}
    elif tracking["stock_since"]:
        banner = {"text": f"No sales history yet. This list uses stock changes seen since {tracking['stock_since']}.", "calm": False}
    else:
        banner = {"text": "No sales history yet. Stock changes have not been recorded yet.", "calm": False}
    history_note = None                                            # sales exist but do not reach back over the window yet
    if first_day is not None and not covers:
        history_note = f"Based on sales since {covered_from}. Older history is still loading."
    return {"first": first_rows, "sold": sold_rows, "last": last_rows, "thin": [row for _key, row in thin], "car_items": car_items,
            "banner": banner, "tracking": tracking, "settings": settings, "make_row": make_row, "history_note": history_note,
            "sell_again": sell_again, "verdicts": verdicts, "judged": judged, "one_for_one": one_for_one, "pieces": pieces, "aside": sorted(set_aside.values(), key=lambda row: row["item_name"]),
            "ordered_hidden": [(key, _stock_car_of(key, catalogue)) for key in sorted(hidden)]}


def _stock_group_light(pairs):
    """[(sort_key, entry)] where entry[6] is the car -> the entries car by car: the car with the best design first, and inside a
    car the best design first."""
    best = {}
    for sort_key, entry in pairs:
        if entry[6] not in best or sort_key < best[entry[6]]:
            best[entry[6]] = sort_key
    pairs.sort(key=lambda pair: (best[pair[1][6]], pair[1][6], pair[0]))
    return [entry for _key, entry in pairs]


def _stock_squeezed(text):
    return re.sub(r"[^A-Z0-9]+", "", text)


def _stock_search(q):
    """found(*keys) for a typed search: every word has to be there, in any order and whatever stands between them, so
    "carens black" finds CARENS (2022) BLACK. Punctuation inside a word is ignored too: 7d finds 7'D."""
    words = [(word, _stock_squeezed(word)) for word in _stock_item_key(q).split()]

    def found(*keys):
        text = " | ".join(keys)
        squeezed = " ".join(_stock_squeezed(key) for key in keys)
        return all(word in text or (len(bare) > 1 and bare in squeezed) for word, bare in words)
    return found


def _stock_tab_needs(conn, section, q, page, block, car):
    settings = _stock_mgmt_settings(conn)
    data = _stock_mgmt_cached(("needs_all", get_data_versions()["data_version"]), lambda: _stock_needs_compute(conn, settings))
    query, found = _stock_item_key(q), _stock_search(q)

    def keep_items(entries):
        if not query:
            return entries
        return [e for e in entries if found(e[0], _stock_item_key(e[6]))]

    lists = {"first": keep_items(data["first"]), "sold": keep_items(data["sold"]), "last": keep_items(data["last"]),
             "thin": [r for r in data["thin"] if not query or found(r["car_key"])]}
    if block == "car_items":
        rows = data["car_items"](_stock_item_key(car))
    else:
        rows = lists[section]
    payload = _stock_page(rows, page)
    if block != "car_items" and section in ("first", "sold", "last"):
        make_row = data["make_row"]
        payload["rows"] = [make_row(*entry) for entry in payload["rows"]]       # the page's rows only
    payload.update(tab="needs", section=section, block=block, totals={name: len(rows_) for name, rows_ in lists.items()},
                   settings=data["settings"], tracking=data["tracking"], banner=data["banner"], history_note=data["history_note"],
                   sell_again=data["sell_again"], ordered_hidden=sum(1 for key, car_name in data["ordered_hidden"]
                                      if not query or found(key, _stock_item_key(car_name))),
                   purchases_behind=_stock_purchases_behind(conn), verdicts=data["verdicts"] if not query else None, judged=data["judged"],
                   one_for_one=data["one_for_one"], pieces=data["pieces"] if not query else None,
                   aside=[row for row in data["aside"] if not query or found(row["item_key"])])
    return payload


def _stock_group_name(key, name, catalogue, categories):
    if key not in catalogue["items"]:
        return "Other"
    return categories.get(normalize_lookup_key(name)) or "No category yet"


def _stock_order_text(groups):
    today = _today_ist_date()
    lines = [f"Order list - {today.day} {_MONTHS[today.month - 1]} {today.year}"]
    for group in groups:
        lines += ["", group["name"]]
        for item in group["items"]:
            lines.append(f"{item['item_name']} - {item['qty']}" + (f" ({item['note']})" if item["note"] else ""))
    return "\n".join(lines)


def _stock_tab_order(conn):
    draft = conn.execute("SELECT item_key, item_name, qty, note FROM restock_draft ORDER BY item_name, item_key").fetchall()
    catalogue = _stock_catalogue()
    categories = db.get_categories_for_stock_items([row[1] for row in draft]) if draft else {}
    orders = _stock_open_orders(conn)
    grouped = {}
    for key, name, qty, note in draft:
        grouped.setdefault(_stock_group_name(key, name, catalogue, categories), []).append({
            "item_key": key, "item_name": name, "qty": qty, "note": note or "", "has_open_order": key in orders})
    state = _stock_state_map(conn)
    recent = {key: max(0, net) for key, net in conn.execute(
        f"SELECT item_key, SUM({_SALES_NET}) FROM sales_lines WHERE day >= ? GROUP BY item_key", (_ist_day_minus(89),))} if draft else {}
    has_sales = conn.execute("SELECT 1 FROM sales_lines LIMIT 1").fetchone() is not None
    came = _stock_came_since_listed(conn)
    for items in grouped.values():
        for item in items:
            item["came_in"] = came.get(item["item_key"], 0)
            item["in_stock"] = state[item["item_key"]][1] if item["item_key"] in state else 0
            item["sold_90"] = recent.get(item["item_key"], 0) if has_sales else None
    special = ("No category yet", "Other")
    order = sorted((g for g in grouped if g not in special), key=str.casefold) + [g for g in special if g in grouped]
    groups = [{"name": g, "items": grouped[g]} for g in order]
    return {"tab": "order", "groups": groups, "total_items": len(draft), "text": _stock_order_text(groups) if draft else "",
            "tracking": _stock_tracking_info(conn), "can_undo": _stock_last_action(conn) is not None}


def _stock_purchases_to(conn):
    """The newest day the shop's purchase records reach, or None."""
    return conn.execute("SELECT MAX(day) FROM purchase_lines").fetchone()[0]


STOCK_PURCHASES_BEHIND_DAYS = 5              # bills are often entered days late; a gap this long is worth saying


def _stock_purchases_behind(conn):
    """The newest day of the purchase records when that is a while ago, else None. Goods whose bill is not in Tally yet are not in
    its stock either, so a design may be listed as needed while it is on the shelf."""
    newest = _stock_purchases_to(conn)
    return newest if newest and newest <= _ist_day_minus(STOCK_PURCHASES_BEHIND_DAYS) else None


def _stock_bought(conn, keys):
    """{item_key: [(day, qty)]}: what came in (purchases less returns), day by day, oldest first."""
    found, keys = {}, list(keys)
    for start in range(0, len(keys), 500):
        chunk = keys[start:start + 500]
        for key, day, qty in conn.execute(
                "SELECT item_key, day, SUM(CASE WHEN kind = 'purchase' THEN qty ELSE -qty END) FROM purchase_lines WHERE item_key IN (%s) "
                "GROUP BY item_key, day ORDER BY item_key, day" % ",".join("?" * len(chunk)), chunk):
            if qty > 0:
                found.setdefault(key, []).append((day, qty))
    return found


def _stock_order_day(ordered_at):
    moment = _parse_utc(ordered_at)
    return _ist_date(moment).isoformat() if moment else _today_ist()


def _stock_arrivals(conn):
    """{order_id: (qty, last day)} for the open orders that the purchase records show as (partly) come in: bought on or
    after the day of the order. A piece is counted once: what an earlier received order already took is left out, and
    open orders of one design are filled oldest first (anything over goes to the newest of them)."""
    orders = {}
    for order_id, key, qty, ordered_at in conn.execute(
            "SELECT id, item_key, qty_ordered, ordered_at_utc FROM restock_orders WHERE status = 'ordered' ORDER BY ordered_at_utc, id"):
        orders.setdefault(key, []).append((order_id, qty, _stock_order_day(ordered_at)))
    bought = _stock_bought(conn, orders)
    found = {}
    for key, days in bought.items():
        left = dict(days)
        taken = [(_stock_order_day(received_at), qty or 0) for received_at, qty in conn.execute(
            "SELECT received_at_utc, qty_received FROM restock_orders WHERE item_key = ? AND status = 'received' ORDER BY received_at_utc", (key,))]
        for received_day, qty in taken:                              # the latest purchases up to that day were this order's
            for day in sorted((d for d in left if d <= received_day), reverse=True):
                used = min(qty, left[day])
                left[day] -= used
                qty -= used
        for position, (order_id, wanted, ordered_on) in enumerate(orders[key]):
            newest = position == len(orders[key]) - 1
            got, last_day = 0, None
            for day in sorted(left):
                if day < ordered_on or not left[day] or (got >= wanted and not newest):
                    continue
                used = left[day] if newest else min(wanted - got, left[day])
                left[day] -= used
                got += used
                last_day = day
            if got:
                found[order_id] = (got, last_day)
    return found


def _stock_take_purchases(conn, order_id):
    """Records what the purchase records show for one open order as received. All of it came: the order is received.
    Only part: that part becomes a received order and the rest stays open. Returns (changes for Undo, pieces) or None."""
    came = _stock_arrivals(conn).get(order_id)
    if came is None:
        return None
    qty, day = came
    key, name, wanted, ordered_at, expected, note = tuple(conn.execute(
        "SELECT item_key, item_name, qty_ordered, ordered_at_utc, expected_date, note FROM restock_orders WHERE id = ?", (order_id,)).fetchone())
    received_at = day + "T06:30:00"
    if qty >= wanted:
        conn.execute("UPDATE restock_orders SET status = 'received', received_at_utc = ?, qty_received = ? WHERE id = ?", (received_at, qty, order_id))
        return {"id": order_id, "new_id": None, "qty_ordered": wanted}, qty
    new_id = conn.execute(
        "INSERT INTO restock_orders (item_key, item_name, qty_ordered, ordered_at_utc, expected_date, status, note, received_at_utc, qty_received) "
        "VALUES (?, ?, ?, ?, ?, 'received', ?, ?, ?)", (key, name, qty, ordered_at, expected, note, received_at, qty)).lastrowid
    conn.execute("UPDATE restock_orders SET qty_ordered = ? WHERE id = ?", (wanted - qty, order_id))
    return {"id": order_id, "new_id": new_id, "qty_ordered": wanted}, qty


def _stock_ordered_on_list(conn):
    """Designs that are ordered and also still on the order list, not yet answered "keep it there"."""
    return [{"item_key": key, "item_name": name, "list_qty": qty, "ordered_qty": ordered} for key, name, qty, ordered in conn.execute(
        "SELECT d.item_key, d.item_name, d.qty, SUM(o.qty_ordered) FROM restock_draft d JOIN restock_orders o ON o.item_key = d.item_key "
        "AND (o.status = 'ordered' OR (o.status = 'received' AND o.ordered_at_utc >= d.added_at_utc)) "
        "GROUP BY d.item_key HAVING MAX(o.id) > COALESCE(d.kept_order_id, 0) ORDER BY d.item_name")]


def _stock_came_since_listed(conn):
    """{item_key: pieces} for the designs on the order list whose stock went up after they were put there: they may not be needed any more."""
    return {key: pieces for key, pieces in conn.execute(
        "SELECT d.item_key, SUM(e.qty_after - e.qty_before) FROM restock_draft d JOIN stock_events e ON e.item_key = d.item_key "
        "AND e.qty_after > e.qty_before AND e.at_utc > d.added_at_utc GROUP BY d.item_key")}


def _stock_answer_listed(conn, body, keep):
    keys = body.get("item_keys")
    if not isinstance(keys, list) or not keys or len(keys) > STOCK_MGMT_MAX_LINES or not all(isinstance(k, str) for k in keys):
        raise _StockMgmtError("Choose the designs")
    asked = {row["item_key"] for row in _stock_ordered_on_list(conn)}
    if not keep:
        asked.update(_stock_came_since_listed(conn))
    wanted = [key for key in dict.fromkeys(_stock_item_key(k) for k in keys) if key in asked]
    if not wanted:
        raise _StockMgmtError("Those designs are no longer waiting for an answer", 409)
    if keep:
        conn.executemany("UPDATE restock_draft SET kept_order_id = (SELECT MAX(id) FROM restock_orders WHERE item_key = ?) WHERE item_key = ?",
                         [(key, key) for key in wanted])
        return {"kept": len(wanted)}
    lines = [list(conn.execute("SELECT item_key, item_name, qty, note, added_at_utc FROM restock_draft WHERE item_key = ?", (key,)).fetchone())
             for key in wanted]
    conn.executemany("DELETE FROM restock_draft WHERE item_key = ?", [(key,) for key in wanted])
    _stock_set_last_action(conn, {"type": "unlist", "lines": lines})
    return {"removed": len(wanted)}


def _stock_order_date(value):
    """The day an order was placed, as YYYY-MM-DD: required, from 2020 to today."""
    day = _stock_date_text(value, allow_empty=True)
    if not day:
        raise _StockMgmtError("Enter the date the order was placed")
    if day > _today_ist():
        raise _StockMgmtError("An order date cannot be in the future")
    return day


def _stock_ordered_at(day):
    """How the day of an order is stored: today keeps the real time, an earlier day is its noon in India."""
    return _stock_now_utc().strftime("%Y-%m-%dT%H:%M:%S") if day == _today_ist() else day + "T06:30:00"


def _stock_change_order_date(conn, body):
    """{"ordered_on", and "id" (one open order) or "from" (every open order placed that day)}."""
    day = _stock_order_date(body.get("ordered_on"))
    rows = conn.execute("SELECT id, ordered_at_utc FROM restock_orders WHERE status = 'ordered'").fetchall()
    if body.get("id") is not None:
        order_id = _stock_whole(body.get("id"), 1, 2 ** 31)
        chosen = [tuple(r) for r in rows if r[0] == order_id]
    else:
        old = _stock_date_text(body.get("from"), allow_empty=True)
        chosen = [tuple(r) for r in rows if _stock_order_day(r[1]) == old]
    if not chosen:
        raise _StockMgmtError("That order was not found among the open orders", 404)
    conn.executemany("UPDATE restock_orders SET ordered_at_utc = ? WHERE id = ?", [(_stock_ordered_at(day), r[0]) for r in chosen])
    _stock_set_last_action(conn, {"type": "ordered_on", "prev": [list(r) for r in chosen]})
    return {"changed": len(chosen)}


STOCK_RECEIVED_LIST_LIMIT = 300      # received orders listed: the last 30 days, and any older ones still flagged


def _stock_tab_ordered(conn, page):
    today = _today_ist_date()
    rows = []
    for order_id, key, name, qty, ordered_at, expected, note in conn.execute(
            "SELECT id, item_key, item_name, qty_ordered, ordered_at_utc, expected_date, note FROM restock_orders "
            "WHERE status = 'ordered' ORDER BY ordered_at_utc, id"):
        moment = _parse_utc(ordered_at)
        ordered_on = _ist_date(moment) if moment else today
        overdue = bool(expected) and expected < today.isoformat()
        rows.append(((0 if overdue else 1, (name or "").casefold(), order_id), {
            "id": order_id, "item_key": key, "item_name": name, "qty_ordered": qty, "ordered_on": ordered_on.isoformat(),
            "age_days": max(0, (today - ordered_on).days), "expected_date": expected, "overdue": overdue, "note": note or ""}))
    rows.sort(key=lambda r: r[0])                                  # inside a day: late ones first, then by name
    rows.sort(key=lambda r: r[1]["ordered_on"], reverse=True)      # the days themselves: newest first (the sort is stable)
    cutoff = (_stock_now_utc() - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S")
    # Received in the last 30 days, plus any older order that came different (short or more) and has not been checked yet.
    recent = []
    for r in conn.execute(
            "SELECT id, item_name, qty_ordered, qty_received, received_at_utc, ordered_at_utc, diff_ok_at_utc, item_key FROM restock_orders "
            "WHERE status = 'received' AND (received_at_utc >= ? OR (diff_ok_at_utc IS NULL AND qty_received <> qty_ordered)) "
            "ORDER BY received_at_utc DESC, id DESC LIMIT ?", (cutoff, STOCK_RECEIVED_LIST_LIMIT)):
        received_moment, ordered_moment = _parse_utc(r[4]), _parse_utc(r[5])
        differs = r[3] is not None and r[3] != r[2]
        recent.append({"id": r[0], "item_name": r[1], "qty_ordered": r[2], "qty_received": r[3],
                       "received_on": _ist_date(received_moment).isoformat() if received_moment else None,
                       "ordered_on": _ist_date(ordered_moment).isoformat() if ordered_moment else None,
                       "differs": differs, "checked": differs and r[6] is not None, "item_key": r[7]})
    # Marked received although no purchase bill is dated on or after the order: the stock may have gone up for an earlier delivery whose
    # bill was entered late, or for a return. Said only when the records reach past the day it was marked.
    reach = _stock_purchases_to(conn)
    bills = _stock_bought(conn, {o["item_key"] for o in recent})
    for order in recent:
        days = [day for day, _qty in bills.get(order.pop("item_key"), [])]
        order["no_bill"] = bool(reach and order["ordered_on"] and order["received_on"] and reach >= order["received_on"]
                                and not any(day >= order["ordered_on"] for day in days))
    unchecked = conn.execute(
        "SELECT COUNT(*) FROM restock_orders WHERE status = 'received' AND diff_ok_at_utc IS NULL AND qty_received <> qty_ordered").fetchone()[0]
    payload = _stock_page([r[1] for r in rows], page)
    came = _stock_arrivals(conn)
    for order in payload["rows"]:                                  # an unknown name is never marked received by itself
        order["linked"] = _stock_item_is_known(conn, order["item_key"])
        order["bought_qty"], order["bought_on"] = came.get(order["id"], (0, None))
    payload.update(tab="ordered", open=payload.pop("rows"), recent=recent, unchecked=unchecked, today=today.isoformat(),
                   purchases_to=_stock_purchases_to(conn), also_on_list=_stock_ordered_on_list(conn),
                   tracking=_stock_tracking_info(conn), can_undo=_stock_last_action(conn) is not None)
    return payload


STOCK_SLOW_AGES = ((60, "2 to 3 months"), (90, "3 to 6 months"), (180, "over 6 months"))     # (from days, label)


def _stock_slow_ages(rows):
    """How long the slow designs have been waiting, for the summary above the list: each design in exactly one group."""
    groups = [{"from_days": start, "label": label, "designs": 0, "pieces": 0} for start, label in STOCK_SLOW_AGES]
    for _key, row in rows:
        for group in reversed(groups):
            if row["days_sitting"] >= group["from_days"]:
                group["designs"] += 1
                group["pieces"] += row["qty"]
                break
    return groups


def _stock_slow_page(rows, page, order):
    """`rows` is [(longest-waiting sort key, row)]. Sorts them (longest waiting, or most pieces first) and returns one
    page, with the totals for the whole list."""
    if order == "pieces":
        rows.sort(key=lambda pair: (-pair[1]["qty"], pair[0]))
    else:
        rows.sort(key=lambda pair: pair[0])
    payload = _stock_page([row for _key, row in rows], page)
    payload["summary"] = {"designs": len(rows), "pieces": sum(row["qty"] for _key, row in rows), "ages": _stock_slow_ages(rows)}
    return payload


def _stock_tab_slow(conn, days, q, page, order="waiting", min_qty=1):
    """Items in stock that have not sold for at least `days` days. From the sales history when it reaches back at least
    that far (last day with a 'sale' line; an item never sold in that history counts from the history's first day);
    otherwise from the stock changes the site has seen, with the 'tracking only since' message."""
    tracking = _stock_tracking_info(conn)
    today = _today_ist_date()
    first_day = conn.execute("SELECT MIN(day) FROM sales_lines").fetchone()[0]
    query, found = _stock_item_key(q), _stock_search(q)
    if first_day and (today - datetime.strptime(first_day, "%Y-%m-%d").date()).days >= days:
        last_sale = {row[0]: row[1] for row in conn.execute("SELECT item_key, MAX(day) FROM sales_lines WHERE kind = 'sale' GROUP BY item_key")}
        arrived = {row[0]: row[1] for row in conn.execute("SELECT item_key, MAX(day_ist) FROM stock_events WHERE qty_before = 0 AND qty_after > 0 GROUP BY item_key")}
        bought = _stock_last_bought(conn)
        rows = []
        for key, (name, qty) in _stock_state_map(conn).items():
            if (query and not found(key)) or qty < min_qty:
                continue
            since = last_sale.get(key) or first_day
            came = max(arrived.get(key) or "", bought.get(key, ("",))[0])
            if came > since:                                              # it came into stock after its last sale: it has only just started waiting
                since = came
            sitting = (today - datetime.strptime(since, "%Y-%m-%d").date()).days
            if sitting >= days:
                rows.append(((-sitting, -qty, key), {"item_key": key, "item_name": name, "qty": qty, "last_sold": last_sale.get(key),
                                                     "last_decrease": last_sale.get(key), "days_sitting": sitting,
                                                     "last_bought": bought.get(key, (None, None, None))[0], "bought_qty": bought.get(key, (None, None, None))[1]}))
        payload = _stock_slow_page(rows, page, order)
        payload["summary"]["never_sold"] = sum(1 for _key, row in rows if not row["last_sold"])
        payload.update(tab="slow", days=days, tracking=tracking, source="sales", sales_since=first_day)
        return payload
    payload = {"tab": "slow", "days": days, "tracking": tracking, "source": "stock_changes"}
    if tracking["stock_since"] is None or tracking["stock_days"] < days:
        since = tracking["stock_since"]
        if since is None:
            payload["message"] = "Stock tracking has not started yet. This list will appear after it has run for %d days." % days
        else:
            ready = datetime.strptime(since, "%Y-%m-%d").date() + timedelta(days=days)
            payload["message"] = f"Tracking only since {since} ({_plural(tracking['stock_days'], 'day')}). This list will appear after {ready.isoformat()}."
        payload["insufficient_history"] = True
        return payload
    started = datetime.strptime(tracking["stock_since"], "%Y-%m-%d").date()
    last_decrease = {row[0]: row[1] for row in conn.execute(
        "SELECT item_key, MAX(day_ist) FROM stock_events WHERE qty_before > qty_after GROUP BY item_key")}
    last_arrival = {row[0]: row[1] for row in conn.execute(
        "SELECT item_key, MAX(day_ist) FROM stock_events WHERE qty_before = 0 AND qty_after > 0 GROUP BY item_key")}
    rows = []
    for key, (name, qty) in _stock_state_map(conn).items():
        if (query and not found(key)) or qty < min_qty:
            continue
        sitting_since = max(datetime.strptime(d, "%Y-%m-%d").date() for d in
                            (last_decrease.get(key) or tracking["stock_since"], last_arrival.get(key) or tracking["stock_since"]))
        sitting = (today - max(sitting_since, started)).days
        if sitting >= days:
            rows.append(((-sitting, -qty, key), {"item_key": key, "item_name": name, "qty": qty,
                                                 "last_decrease": last_decrease.get(key), "days_sitting": sitting}))
    payload.update(_stock_slow_page(rows, page, order))
    return payload


def _stock_mgmt_args():
    """Validated query parameters of the data route."""
    args = request.args
    tab = args.get("tab", "")
    if tab not in STOCK_MGMT_TABS:
        raise _StockMgmtError("Unknown tab")
    q = (args.get("q") or "").strip()
    if len(q) > STOCK_MGMT_MAX_SEARCH:
        raise _StockMgmtError(f"Search text can be {STOCK_MGMT_MAX_SEARCH} characters at most")
    page = args.get("page", 1, type=int)
    if page is None or page < 1 or page > 10000:
        raise _StockMgmtError("Invalid page")
    section = args.get("section", "sold")
    if section not in STOCK_NEEDS_SECTIONS:
        raise _StockMgmtError("Unknown section")
    days = args.get("days", 60, type=int)
    if days not in (60, 90, 180):
        raise _StockMgmtError("Days must be 60, 90 or 180")
    block = args.get("block", "")
    if block not in ("", "car_items"):
        raise _StockMgmtError("Unknown block")
    car = (args.get("car") or "").strip()
    if len(car) > 200:
        raise _StockMgmtError("Car name is too long")
    sort = args.get("sort", "waiting")
    if sort not in STOCK_SLOW_SORTS:
        raise _StockMgmtError("Unknown sort order")
    min_qty = args.get("min_qty", 1, type=int)
    if min_qty not in (1, 2):
        raise _StockMgmtError("min_qty must be 1 or 2")
    return dict(tab=tab, q=q, page=page, section=section, days=days, block=block, car=car, sort=sort, min_qty=min_qty)


def _stock_mgmt_json_body():
    body = request.get_json(silent=True) if request.is_json else None
    if not isinstance(body, dict):
        raise _StockMgmtError("Send the request as JSON")
    return body


def _stock_mgmt_failure(exc):
    if isinstance(exc, _StockMgmtError):
        return jsonify(dict({"error": str(exc)}, **exc.extra)), exc.status
    logger.warning("stock management failed (%s)", type(exc).__name__)     # class name only: never item names or SQL
    return jsonify({"error": "Something went wrong. Please try again."}), 500


def _stock_log(action, item_key=None, qty=None, detail=None):
    """One row in the stock page's learning log (stock_learning.py). It may never break the page: any error is swallowed."""
    try:
        with db.get_connection() as conn:
            stock_learning.log_action(conn, action, item_key, qty, detail, now=_stock_now_utc())
    except Exception as exc:
        logger.warning("stock learning log failed (%s)", type(exc).__name__)


def _stock_log_adds(action, pairs):
    """Designs put on the order list: the quantity chosen next to what the page was advising for that design at the time."""
    try:
        with db.get_connection() as conn:
            for key, qty in pairs:
                context = stock_learning.advice_context(conn, key)
                detail = {"list": context["list"], "since": context["since"][:10], "suggested": context["suggested"],
                          "in_stock": context["in_stock"], "sold": context["sold"]} if context else {"list": None}
                stock_learning.log_action(conn, action, key, qty, detail, now=_stock_now_utc())
    except Exception as exc:
        logger.warning("stock learning log failed (%s)", type(exc).__name__)


def _stock_learning_after_data(params):
    """After a data request: note which tab / search was used, and now and then what the Needs lists advise."""
    try:
        now = _stock_now_utc()
        with db.get_connection() as conn:
            if params["page"] == 1:
                tab = params["tab"]
                detail = {"section": params["section"]} if tab == "needs" else (
                    {"days": params["days"], "sort": params["sort"], "min_qty": params["min_qty"]} if tab == "slow" else {})
                if params["block"] == "car_items":
                    detail = {"car": params["car"][:80]}
                stock_learning.log_view(conn, tab, detail, now=now)
            if params["q"]:
                stock_learning.log_search(conn, params["q"], params["tab"], now=now)
        if params["tab"] == "needs" and stock_learning.snapshot_due():
            with db.get_connection() as conn:
                settings = _stock_mgmt_settings(conn)
                data = _stock_mgmt_cached(("needs_all", get_data_versions()["data_version"]), lambda: _stock_needs_compute(conn, settings))
                rows = stock_learning.advice_rows(data)
            with _STOCK_MGMT_WRITE_LOCK, db.get_connection() as conn:
                stock_learning.note_advice(conn, rows, now=now)
    except Exception as exc:
        logger.warning("stock learning log failed (%s)", type(exc).__name__)


@app.route("/admin/stock_mgmt")
@admin_required
def stock_mgmt_page():
    return render_template("stock_management.html")


@app.route("/admin/stock_mgmt/data")
@admin_required
def stock_mgmt_data():
    try:
        params = _stock_mgmt_args()
        key = (tuple(sorted(params.items(), key=lambda kv: kv[0])), get_data_versions()["data_version"])

        def compute():
            with db.get_connection() as conn:
                tab = params["tab"]
                if tab == "needs":
                    return _stock_tab_needs(conn, params["section"], params["q"], params["page"], params["block"], params["car"])
                if tab == "order":
                    return _stock_tab_order(conn)
                if tab == "ordered":
                    return _stock_tab_ordered(conn, params["page"])
                return _stock_tab_slow(conn, params["days"], params["q"], params["page"], params["sort"], params["min_qty"])
        payload = _stock_mgmt_cached(key, compute)
        _stock_learning_after_data(params)
        warnings = _stock_push_warning_lines()          # not cached: it depends on the time
        return jsonify(dict(payload, push_warnings=warnings) if warnings else payload)
    except Exception as exc:
        return _stock_mgmt_failure(exc)


def _xl_set(ws, row, column, value, bold=False, number=False):
    """One cell. Text is always stored as text (an item name that starts with '=' must never become a formula)."""
    from openpyxl.styles import Alignment, Font
    cell = ws.cell(row=row, column=column, value=value)
    if isinstance(value, str):
        cell.data_type = "s"
    if bold:
        cell.font = Font(bold=True)
    if number:
        cell.alignment = Alignment(horizontal="right")
    return cell


def _xl_header(ws, row, titles, widths):
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    for column, (title, width) in enumerate(zip(titles, widths), start=1):
        cell = ws.cell(row=row, column=column, value=title)
        cell.font = Font(bold=True, color="132238")
        cell.fill = PatternFill("solid", fgColor="E8EEF7")
        cell.alignment = Alignment(vertical="center")
        ws.column_dimensions[get_column_letter(column)].width = width
    ws.freeze_panes = ws.cell(row=row + 1, column=1)


def _stock_export_workbook(conn, what):
    """The order list (what='order') or the placed orders (what='ordered') as an Excel workbook, with the same
    quantities the page shows. Returns (workbook, file stem)."""
    import openpyxl
    today = _today_ist_date()
    stamp = f"{today.day} {_MONTHS[today.month - 1]} {today.year}"
    wb = openpyxl.Workbook()
    ws = wb.active
    if what == "order":
        data = _stock_tab_order(conn)
        ws.title = "Order list"
        _xl_set(ws, 1, 1, f"Order list - {stamp}", bold=True)
        _xl_header(ws, 3, ("Category", "Item", "Quantity", "Note"), (24, 56, 12, 40))
        row = 4
        for group in data["groups"]:
            for item in group["items"]:
                _xl_set(ws, row, 1, group["name"])
                _xl_set(ws, row, 2, item["item_name"])
                _xl_set(ws, row, 3, item["qty"], number=True)
                _xl_set(ws, row, 4, item["note"] or "")
                row += 1
        _xl_set(ws, row + 1, 2, f"{data['total_items']} items", bold=True)
        return wb, "order-list-" + today.isoformat()
    ws.title = "Open orders"
    _xl_set(ws, 1, 1, f"Open orders - {stamp}", bold=True)
    _xl_header(ws, 3, ("Item", "Quantity ordered", "Ordered on", "Expected", "Days since ordering", "Overdue", "Note"), (56, 17, 14, 14, 20, 10, 40))
    row, page = 4, 1
    while True:
        data = _stock_tab_ordered(conn, page)
        for order in data["open"]:
            _xl_set(ws, row, 1, order["item_name"])
            _xl_set(ws, row, 2, order["qty_ordered"], number=True)
            _xl_set(ws, row, 3, order["ordered_on"])
            _xl_set(ws, row, 4, order["expected_date"] or "")
            _xl_set(ws, row, 5, order["age_days"], number=True)
            _xl_set(ws, row, 6, "Yes" if order["overdue"] else "")
            _xl_set(ws, row, 7, order["note"] or "")
            row += 1
        if not data["more"] or page >= 100:
            break
        page += 1
    received = wb.create_sheet("Received (30 days)")
    _xl_header(received, 1, ("Item", "Quantity ordered", "Quantity received", "Received on", "Ordered on", "Differs from the order"), (56, 17, 18, 14, 14, 30))
    for index, order in enumerate(data["recent"], start=2):
        _xl_set(received, index, 1, order["item_name"])
        _xl_set(received, index, 2, order["qty_ordered"], number=True)
        _xl_set(received, index, 3, order["qty_received"], number=True)
        _xl_set(received, index, 4, order["received_on"] or "")
        _xl_set(received, index, 5, order["ordered_on"] or "")
        _xl_set(received, index, 6, (("Short" if order["qty_received"] < order["qty_ordered"] else "More") + (", checked: not a problem" if order["checked"] else "")) if order["differs"] else "")
    return wb, "orders-" + today.isoformat()


def _stock_import_template():
    """A blank sheet for Import from Excel. Only the headings are on the first sheet, so nothing in it is imported."""
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Orders"
    _xl_header(ws, 1, ("Item", "Quantity", "Ordered on", "Expected", "Note"), (56, 12, 16, 16, 40))
    help_sheet = wb.create_sheet("How to fill in")
    help_sheet.column_dimensions["A"].width = 100
    for row, line in enumerate((
            "Type one order per row on the Orders sheet. Item and Quantity are needed; the other columns can be left empty.",
            "Item: the design's name as it is in Tally. A name the website does not know is kept, but is not marked received by itself.",
            "Ordered on and Expected: a date such as 31/12/2026 (day first). An empty Ordered on means today.",
            "Then on the website: Stock Management, Ordered, Import from Excel. You can check everything before it is saved."), start=1):
        _xl_set(help_sheet, row, 1, line)
    return wb


def _stock_sales_csv(conn):
    """Every stored sales line as CSV: day, sale or return, item, quantity and an anonymous bill number. This is all the
    site has about sales; no accounts, passwords, customers or prices are in it."""
    import csv
    import io
    text = io.StringIO()
    writer = csv.writer(text, lineterminator="\r\n")
    writer.writerow(("day", "kind", "item", "quantity", "bill"))
    safe = lambda value: "'" + value if value[:1] in ("=", "+", "-", "@", "\t", "\r") else value   # never a spreadsheet formula
    for day, kind, name, qty, voucher in conn.execute(
            "SELECT day, kind, item_name, qty, voucher_key FROM sales_lines ORDER BY day, voucher_key, kind, item_key"):
        writer.writerow((day, kind, safe(name or ""), qty, voucher[:16]))
    return BytesIO(text.getvalue().encode("utf-8-sig"))


@app.route("/admin/stock_mgmt/learning_report")
@admin_required
def stock_mgmt_learning_report():
    """Plain-text report of what the page advised and what was done with it (stock_learning.py). Read-only."""
    try:
        with db.get_connection() as conn:
            text = stock_learning.format_report(stock_learning.build_report(conn, _stock_now_utc()))
        return Response(text + "\n", mimetype="text/plain; charset=utf-8")
    except Exception as exc:
        return _stock_mgmt_failure(exc)


@app.route("/admin/stock_mgmt/export")
@admin_required
def stock_mgmt_export():
    """Excel download of the order list (?what=order, the default), of the placed orders (?what=ordered) or of a blank
    order sheet to fill in and import (?what=template); ?what=sales is the stored sales lines as CSV."""
    try:
        what = request.args.get("what", "order")
        if what not in ("order", "ordered", "template", "sales"):
            raise _StockMgmtError("Unknown export")
        _stock_log("export", detail={"what": what})
        if what == "sales":
            with db.get_connection() as conn:
                content = _stock_sales_csv(conn)
            return send_file(content, mimetype="text/csv", as_attachment=True,
                             download_name="sales-history-" + _today_ist_date().isoformat() + ".csv")
        if what == "template":
            workbook, stem = _stock_import_template(), "order-sheet-to-fill-in"
        else:
            with db.get_connection() as conn:
                workbook, stem = _stock_export_workbook(conn, what)
        buffer = BytesIO()
        workbook.save(buffer)
        buffer.seek(0)
        return send_file(buffer, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                         as_attachment=True, download_name=stem + ".xlsx")
    except Exception as exc:
        return _stock_mgmt_failure(exc)


@app.route("/admin/stock_mgmt/settings", methods=["POST"])
@admin_required
def stock_mgmt_settings_save():
    try:
        body = _stock_mgmt_json_body()
        clean = {}
        for key, value in body.items():
            spec = STOCK_MGMT_SETTING_LIMITS.get(key)
            if spec is None:
                raise _StockMgmtError("Unknown setting")
            number = _stock_whole(value, spec[0], spec[1])
            if key == "window_days" and number not in STOCK_MGMT_WINDOW_CHOICES:
                raise _StockMgmtError("window_days must be 30, 90 or 365")
            if number is None:
                raise _StockMgmtError(f"{key} must be a whole number from {spec[0]} to {spec[1]}")
            clean[key] = number
        if not clean:
            raise _StockMgmtError("Nothing to save")
        with _STOCK_MGMT_WRITE_LOCK, db.get_connection() as conn:
            conn.executemany(
                "INSERT INTO stock_mgmt_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                [(key, str(value)) for key, value in clean.items()])
            settings = _stock_mgmt_settings(conn)
        _stock_mgmt_cache_clear()
        _stock_log("settings", detail=clean)
        return jsonify({"ok": True, "settings": settings})
    except Exception as exc:
        return _stock_mgmt_failure(exc)


def _stock_last_action(conn):
    raw = conn.execute("SELECT value FROM stock_mgmt_settings WHERE key = 'last_action'").fetchone()
    try:
        return json.loads(raw[0]) if raw else None
    except ValueError:
        return None


def _stock_set_last_action(conn, action):
    if action is None:
        conn.execute("DELETE FROM stock_mgmt_settings WHERE key = 'last_action'")
    else:
        conn.execute("INSERT INTO stock_mgmt_settings (key, value) VALUES ('last_action', ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (json.dumps(action),))


def _stock_item_is_known(conn, key):
    if key in _stock_catalogue()["items"]:
        return True
    return conn.execute("SELECT 1 FROM stock_state WHERE item_key = ? UNION SELECT 1 FROM stock_events WHERE item_key = ? "
                        "UNION SELECT 1 FROM sales_lines WHERE item_key = ? LIMIT 1", (key, key, key)).fetchone() is not None


def _stock_note(value):
    if value is None:
        return None
    if not isinstance(value, str) or len(value.strip()) > STOCK_MGMT_MAX_NOTE:
        raise _StockMgmtError(f"A note can be {STOCK_MGMT_MAX_NOTE} characters at most")
    return value.strip()


STOCK_ADD_MANY_MAX = STOCK_MGMT_MAX_LINES       # a whole group, however many pages of it are shown


def _stock_draft_add_many(body):
    """{"items": [{"item_name", "qty"}]}: puts several designs on the order list at once. One that is already there keeps
    the quantity and note the admin gave it. Every item is checked first; one bad item adds none."""
    items = body.get("items")
    if not isinstance(items, list) or not items or len(items) > STOCK_ADD_MANY_MAX:
        raise _StockMgmtError(f"Choose from 1 to {STOCK_ADD_MANY_MAX} designs")
    wanted = {}
    for item in items:
        name = item.get("item_name") if isinstance(item, dict) else None
        if not isinstance(name, str) or not name.strip() or len(name) > 300:
            raise _StockMgmtError("Item name is missing")
        qty = _stock_whole(item.get("qty"), 1, STOCK_MGMT_MAX_QTY)
        if qty is None:
            raise _StockMgmtError(f"Quantity must be a whole number from 1 to {STOCK_MGMT_MAX_QTY}")
        wanted[_stock_item_key(name)] = (name.strip(), qty)
    now_text = _stock_now_utc().strftime("%Y-%m-%dT%H:%M:%S")
    added = 0
    fresh = []
    with _STOCK_MGMT_WRITE_LOCK, db.get_connection() as conn:
        if not all(_stock_item_is_known(conn, key) for key in wanted):
            raise _StockMgmtError("That item is not in the catalogue")
        catalogue = _stock_catalogue()["items"]
        for key, (name, qty) in wanted.items():
            state = conn.execute("SELECT item_name FROM stock_state WHERE item_key = ?", (key,)).fetchone()
            canonical = catalogue[key][0] if key in catalogue else (state[0] if state else name)
            inserted = conn.execute("INSERT OR IGNORE INTO restock_draft (item_key, item_name, qty, note, added_at_utc, kept_order_id) "
                                    f"VALUES (?, ?, ?, NULL, ?, {_STOCK_NEWEST_ORDER})", (key, canonical, qty, now_text, key)).rowcount
            added += inserted
            if inserted:
                fresh.append((key, qty))
        if fresh:
            _stock_set_last_action(conn, {"type": "listed", "item_keys": [key for key, _qty in fresh]})
    _stock_mgmt_cache_clear()
    _stock_log_adds("add_many", fresh)
    return {"added": added, "already": len(wanted) - added}


# Putting a design on the list while an order for it is open is deliberate, so that order is not asked about ("keep it on the list?").
_STOCK_NEWEST_ORDER = "(SELECT MAX(id) FROM restock_orders WHERE item_key = ?)"


def _stock_answer_design(action, body):
    """{"action": "aside", "item_name", "reason"}     "Not now": leave the design off the lists for a while (STOCK_ASIDE_DAYS)
    {"action": "aside_undo", "item_key"}           put it back
    {"action": "asked", "item_name"}               a customer wanted it and it was not there; any name is taken, known or not
    {"action": "asked_undo", "item_name"}          take back the last of those from today"""
    name = body.get("item_key") if action == "aside_undo" else body.get("item_name")
    if not isinstance(name, str) or not name.strip() or len(name) > 300:
        raise _StockMgmtError("Item name is missing")
    name, key = re.sub(r"\s+", " ", name).strip(), _stock_item_key(name)
    now = _stock_now_utc()
    with _STOCK_MGMT_WRITE_LOCK, db.get_connection() as conn:
        known = _stock_item_is_known(conn, key)
        answer = {}
        if action == "aside":
            days = STOCK_ASIDE_DAYS.get(body.get("reason")) if isinstance(body.get("reason"), str) else None
            if days is None:
                raise _StockMgmtError("Choose a reason")
            if not known:
                raise _StockMgmtError("That item is not in the catalogue")
            until = _ist_day_minus(-days)
            context = stock_learning.advice_context(conn, key) or {}
            conn.execute("INSERT OR REPLACE INTO stock_aside (item_key, item_name, reason, until_day, at_utc) VALUES (?, ?, ?, ?, ?)",
                         (key, name, body["reason"], until, now.strftime("%Y-%m-%dT%H:%M:%S")))
            stock_learning.log_action(conn, "aside", key, None, {"reason": body["reason"], "list": context.get("list"), "sold": context.get("sold")}, now=now)
            answer = {"until": until}
        elif action == "aside_undo":
            if not conn.execute("DELETE FROM stock_aside WHERE item_key = ?", (key,)).rowcount:
                raise _StockMgmtError("That design is not set aside", 404)
            stock_learning.log_action(conn, "aside_undo", key, now=now)
        elif action == "asked":
            if len(name) > STOCK_MGMT_MAX_SEARCH and not known:
                raise _StockMgmtError(f"The name can be {STOCK_MGMT_MAX_SEARCH} characters at most")
            row = conn.execute("SELECT qty FROM stock_state WHERE item_key = ?", (key,)).fetchone()
            stock_learning.log_action(conn, "asked", key, None, {"name": name, "known": known, "in_stock": row[0] if row else 0}, now=now)
            answer = {"known": known}
        else:
            row = conn.execute("SELECT MAX(id) FROM stock_action_log WHERE action = 'asked' AND item_key = ? AND at_utc >= ?",
                               (key, (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S"))).fetchone()
            if row[0] is None:
                raise _StockMgmtError("There is nothing to take back", 404)
            conn.execute("DELETE FROM stock_action_log WHERE id = ?", (row[0],))
    _stock_mgmt_cache_clear()
    return answer


@app.route("/admin/stock_mgmt/draft", methods=["POST"])
@admin_required
def stock_mgmt_draft():
    """Order list edits. {"action": "add"|"update"|"remove", ...}"""
    try:
        body = _stock_mgmt_json_body()
        action = body.get("action")
        if action == "add_many":
            return jsonify(dict({"ok": True}, **_stock_draft_add_many(body)))
        if action in ("aside", "aside_undo", "asked", "asked_undo"):
            return jsonify(dict({"ok": True}, **_stock_answer_design(action, body)))
        if action not in ("add", "update", "remove"):
            raise _StockMgmtError("Unknown action")
        name = body.get("item_name") if action == "add" else body.get("item_key")
        if not isinstance(name, str) or not name.strip() or len(name) > 300:
            raise _StockMgmtError("Item name is missing")
        key = _stock_item_key(name)
        qty = None
        if action == "add" or "qty" in body:
            qty = _stock_whole(body.get("qty"), 1, STOCK_MGMT_MAX_QTY)
            if qty is None:
                raise _StockMgmtError(f"Quantity must be a whole number from 1 to {STOCK_MGMT_MAX_QTY}")
        note = _stock_note(body.get("note"))
        now_text = _stock_now_utc().strftime("%Y-%m-%dT%H:%M:%S")
        learned = None
        with _STOCK_MGMT_WRITE_LOCK, db.get_connection() as conn:
            if action == "add":
                if not _stock_item_is_known(conn, key):
                    raise _StockMgmtError("That item is not in the catalogue")
                entry = _stock_catalogue()["items"].get(key)
                state = conn.execute("SELECT item_name FROM stock_state WHERE item_key = ?", (key,)).fetchone()
                canonical = entry[0] if entry else (state[0] if state else name.strip())
                conn.execute(
                    f"INSERT INTO restock_draft (item_key, item_name, qty, note, added_at_utc, kept_order_id) VALUES (?, ?, ?, ?, ?, {_STOCK_NEWEST_ORDER}) "
                    "ON CONFLICT(item_key) DO UPDATE SET item_name = excluded.item_name, qty = excluded.qty, note = excluded.note, "
                    "kept_order_id = excluded.kept_order_id", (key, canonical, qty, note, now_text, key))
            elif action == "update":
                if qty is None and note is None:
                    raise _StockMgmtError("Nothing to change")
                before = conn.execute("SELECT qty FROM restock_draft WHERE item_key = ?", (key,)).fetchone()
                if before is None:
                    raise _StockMgmtError("That item is not on the order list", 404)
                if qty is not None:
                    learned = ("update_qty", qty, {"was": before[0]})
                    conn.execute("UPDATE restock_draft SET qty = ? WHERE item_key = ?", (qty, key))
                if note is not None:
                    conn.execute("UPDATE restock_draft SET note = ? WHERE item_key = ?", (note, key))
            else:
                before = conn.execute("SELECT qty FROM restock_draft WHERE item_key = ?", (key,)).fetchone()
                learned = ("remove", before[0] if before else None, None)
                conn.execute("DELETE FROM restock_draft WHERE item_key = ?", (key,))
        _stock_mgmt_cache_clear()
        if action == "add":
            _stock_log_adds("add", [(key, qty)])
        elif learned:
            _stock_log(learned[0], key, learned[1], learned[2])
        return jsonify({"ok": True})
    except Exception as exc:
        return _stock_mgmt_failure(exc)


def _stock_order_row(conn, order_id):
    row = conn.execute("SELECT id, status, qty_ordered, expected_date FROM restock_orders WHERE id = ?", (order_id,)).fetchone()
    if row is None:
        raise _StockMgmtError("That order was not found", 404)
    return row


def _stock_place_orders(conn, body):
    expected = _stock_date_text(body.get("expected_date"), allow_empty=True)
    if body.get("all") is True:
        lines = conn.execute("SELECT item_key, item_name, qty, note, added_at_utc FROM restock_draft ORDER BY item_name").fetchall()
    else:
        keys = body.get("item_keys")
        if not isinstance(keys, list) or not keys or len(keys) > STOCK_MGMT_MAX_LINES or not all(isinstance(k, str) for k in keys):
            raise _StockMgmtError("Choose the items to order")
        wanted = {_stock_item_key(k) for k in keys}
        lines = [row for row in conn.execute("SELECT item_key, item_name, qty, note, added_at_utc FROM restock_draft ORDER BY item_name")
                 if row[0] in wanted]
    if not lines:
        raise _StockMgmtError("Nothing to order")
    open_orders = _stock_open_orders(conn)
    duplicates = [row[1] for row in lines if row[0] in open_orders]
    if duplicates and body.get("confirm_duplicates") is not True:
        raise _StockMgmtError("Some of these items already have an open order", 409, needs_confirm=True, duplicates=duplicates[:50])
    now_text = _stock_now_utc().strftime("%Y-%m-%dT%H:%M:%S")
    order_ids = []
    for key, name, qty, note, _added in lines:
        cursor = conn.execute(
            "INSERT INTO restock_orders (item_key, item_name, qty_ordered, ordered_at_utc, expected_date, status, note) "
            "VALUES (?, ?, ?, ?, ?, 'ordered', ?)", (key, name, qty, now_text, expected, note))
        order_ids.append(cursor.lastrowid)
    conn.executemany("DELETE FROM restock_draft WHERE item_key = ?", [(row[0],) for row in lines])
    _stock_set_last_action(conn, {"type": "place", "order_ids": order_ids, "lines": [list(row) for row in lines]})
    return {"ordered": len(order_ids)}


def _stock_undo(conn):
    action = _stock_last_action(conn)
    if action is None:
        raise _StockMgmtError("There is nothing to undo", 409)
    kind = action.get("type")
    if kind == "place":
        lines = {row[0]: row for row in action.get("lines", [])}
        for order_id in action.get("order_ids", []):
            row = conn.execute("SELECT item_key, status FROM restock_orders WHERE id = ?", (order_id,)).fetchone()
            if row is None or row[1] != "ordered":
                continue                                   # already received or changed since: leave it alone
            conn.execute("DELETE FROM restock_orders WHERE id = ?", (order_id,))
            line = lines.get(row[0])
            if line:
                conn.execute("INSERT OR REPLACE INTO restock_draft (item_key, item_name, qty, note, added_at_utc) VALUES (?, ?, ?, ?, ?)",
                             (line[0], line[1], line[2], line[3], line[4]))
    elif kind == "import":
        conn.executemany("DELETE FROM restock_orders WHERE id = ? AND status = 'ordered'",     # received since: left alone
                         [(order_id,) for order_id in action.get("order_ids", [])])
        conn.executemany("DELETE FROM restock_orders WHERE id = ? AND status = 'received'",    # recorded as received by the import itself
                         [(order_id,) for order_id in action.get("received_ids", [])])
    elif kind == "ordered_on":
        conn.executemany("UPDATE restock_orders SET ordered_at_utc = ? WHERE id = ? AND status = 'ordered'",
                         [(at, order_id) for order_id, at in action.get("prev", [])])
    elif kind == "purchased":
        if action.get("new_id") is None:
            conn.execute("UPDATE restock_orders SET status = 'ordered', received_at_utc = NULL, qty_received = NULL, diff_ok_at_utc = NULL WHERE id = ?", (action["id"],))
        elif conn.execute("DELETE FROM restock_orders WHERE id = ? AND status = 'received'", (action["new_id"],)).rowcount:
            conn.execute("UPDATE restock_orders SET qty_ordered = ? WHERE id = ?", (action["qty_ordered"], action["id"]))
    elif kind == "listed":
        conn.executemany("DELETE FROM restock_draft WHERE item_key = ?", [(key,) for key in action.get("item_keys", [])])
    elif kind == "unlist":
        conn.executemany("INSERT OR IGNORE INTO restock_draft (item_key, item_name, qty, note, added_at_utc) VALUES (?, ?, ?, ?, ?)",
                         [tuple(line) for line in action.get("lines", [])])
    elif kind == "reopen":
        conn.execute("UPDATE restock_orders SET status = 'received', received_at_utc = ?, qty_received = ?, diff_ok_at_utc = ? WHERE id = ? AND status = 'ordered'",
                     (action.get("received_at"), action.get("qty_received"), action.get("checked"), action["id"]))
    elif kind == "diff_ok":
        conn.execute("UPDATE restock_orders SET diff_ok_at_utc = ? WHERE id = ? AND status = 'received'", (action.get("prev"), action["id"]))
    elif kind == "rest":
        if conn.execute("DELETE FROM restock_orders WHERE id = ? AND status = 'ordered'", (action["new_id"],)).rowcount:
            conn.execute("UPDATE restock_orders SET qty_ordered = ? WHERE id = ?", (action["qty_ordered"], action["id"]))
    elif kind in ("receive", "cancel"):
        conn.execute("UPDATE restock_orders SET status = 'ordered', received_at_utc = NULL, qty_received = NULL WHERE id = ?", (action["id"],))
    elif kind == "expected":
        conn.execute("UPDATE restock_orders SET expected_date = ? WHERE id = ?", (action.get("prev"), action["id"]))
    _stock_set_last_action(conn, None)
    return {"undone": kind}


def _stock_diff_check(conn, order_id, fine):
    """For an order shown as received whose quantity differs from the order (fewer or more came). The number on the site is
    often changed on the spot while ordering, so a difference is flagged until the owner says it is not a problem.
    fine=False flags it again."""
    row = conn.execute("SELECT status, qty_ordered, qty_received, diff_ok_at_utc FROM restock_orders WHERE id = ?", (order_id,)).fetchone()
    if row is None:
        raise _StockMgmtError("That order was not found", 404)
    status, qty_ordered, qty_received, previous = tuple(row)
    if status != "received":
        raise _StockMgmtError("Only an order shown as received can be checked", 409)
    if qty_received is None or qty_received == qty_ordered:
        raise _StockMgmtError("That order came exactly as ordered", 409)
    conn.execute("UPDATE restock_orders SET diff_ok_at_utc = ? WHERE id = ?",
                 (_stock_now_utc().strftime("%Y-%m-%dT%H:%M:%S") if fine else None, order_id))
    _stock_set_last_action(conn, {"type": "diff_ok", "id": order_id, "prev": previous})
    return {"checked": bool(fine)}


def _stock_reopen_order(conn, order_id, only_rest):
    """For an order shown as received. The site marks an order received whenever that design's stock goes up, which can be
    only part of it, or no delivery at all (a customer's return). only_rest keeps waiting for the pieces still missing;
    otherwise the whole order is open again."""
    row = conn.execute("SELECT item_key, item_name, qty_ordered, ordered_at_utc, expected_date, status, received_at_utc, qty_received, note "
                       "FROM restock_orders WHERE id = ?", (order_id,)).fetchone()
    if row is None:
        raise _StockMgmtError("That order was not found", 404)
    key, name, qty_ordered, ordered_at, expected, status, received_at, qty_received, note = tuple(row)
    if status != "received":
        raise _StockMgmtError("Only an order shown as received can be put back", 409)
    if only_rest:
        missing = qty_ordered - (qty_received or 0)
        if missing <= 0:
            raise _StockMgmtError("Nothing of that order is still missing", 409)
        new_id = conn.execute(
            "INSERT INTO restock_orders (item_key, item_name, qty_ordered, ordered_at_utc, expected_date, status, note) "
            "VALUES (?, ?, ?, ?, ?, 'ordered', ?)", (key, name, missing, ordered_at, expected, note)).lastrowid
        conn.execute("UPDATE restock_orders SET qty_ordered = ? WHERE id = ?", (qty_received, order_id))
        _stock_set_last_action(conn, {"type": "rest", "id": order_id, "new_id": new_id, "qty_ordered": qty_ordered})
        return {"waiting_for": missing}
    checked = conn.execute("SELECT diff_ok_at_utc FROM restock_orders WHERE id = ?", (order_id,)).fetchone()[0]
    conn.execute("UPDATE restock_orders SET status = 'ordered', received_at_utc = NULL, qty_received = NULL, diff_ok_at_utc = NULL WHERE id = ?", (order_id,))
    _stock_set_last_action(conn, {"type": "reopen", "id": order_id, "received_at": received_at, "qty_received": qty_received, "checked": checked})
    return {"waiting_for": qty_ordered}


@app.route("/admin/stock_mgmt/orders", methods=["POST"])
@admin_required
def stock_mgmt_orders():
    """Orders. {"action": "place"|"receive"|"cancel"|"expected"|"ordered_on"|"purchased"|"keep_listed"|"unlist"|"reopen"|"rest"|
    "diff_ok"|"undo", ...}"""
    try:
        body = _stock_mgmt_json_body()
        action = body.get("action")
        if action not in ("place", "receive", "cancel", "expected", "ordered_on", "purchased", "keep_listed", "unlist",
                          "reopen", "rest", "diff_ok", "undo"):
            raise _StockMgmtError("Unknown action")
        order_id = qty_received = expected = None
        if action in ("receive", "cancel", "expected", "purchased", "reopen", "rest", "diff_ok"):
            order_id = _stock_whole(body.get("id"), 1, 2 ** 31)
            if order_id is None:
                raise _StockMgmtError("Order number is missing")
        if action == "receive" and body.get("qty_received") is not None:
            qty_received = _stock_whole(body.get("qty_received"), 1, STOCK_MGMT_MAX_QTY)
            if qty_received is None:
                raise _StockMgmtError(f"Quantity must be a whole number from 1 to {STOCK_MGMT_MAX_QTY}")
        if action == "expected":
            expected = _stock_date_text(body.get("expected_date"), allow_empty=True)
        with _STOCK_MGMT_WRITE_LOCK, db.get_connection() as conn:
            if action == "place":
                result = _stock_place_orders(conn, body)
            elif action == "undo":
                result = _stock_undo(conn)
            elif action == "ordered_on":
                result = _stock_change_order_date(conn, body)
            elif action in ("keep_listed", "unlist"):
                result = _stock_answer_listed(conn, body, action == "keep_listed")
            elif action == "purchased":
                taken = _stock_take_purchases(conn, order_id)
                if taken is None:
                    raise _StockMgmtError("The purchase records do not show this order as arrived", 409)
                _stock_set_last_action(conn, dict(taken[0], type="purchased"))
                result = {"received": taken[1]}
            elif action in ("reopen", "rest"):
                result = _stock_reopen_order(conn, order_id, action == "rest")
            elif action == "diff_ok":
                result = _stock_diff_check(conn, order_id, body.get("fine") is not False)
            else:
                _id, status, qty_ordered, previous_expected = _stock_order_row(conn, order_id)
                if status != "ordered":
                    raise _StockMgmtError(f"That order is already {status}", 409)
                if action == "receive":
                    conn.execute("UPDATE restock_orders SET status = 'received', received_at_utc = ?, qty_received = ? WHERE id = ?",
                                 (_stock_now_utc().strftime("%Y-%m-%dT%H:%M:%S"), qty_received or qty_ordered, order_id))
                    _stock_set_last_action(conn, {"type": "receive", "id": order_id})
                elif action == "cancel":
                    conn.execute("UPDATE restock_orders SET status = 'cancelled' WHERE id = ?", (order_id,))
                    _stock_set_last_action(conn, {"type": "cancel", "id": order_id})
                else:
                    conn.execute("UPDATE restock_orders SET expected_date = ? WHERE id = ?", (expected, order_id))
                    _stock_set_last_action(conn, {"type": "expected", "id": order_id, "prev": previous_expected})
                result = {}
        _stock_mgmt_cache_clear()
        _stock_log("order_" + action, detail=dict(result, **({"id": order_id} if order_id else {}), **({"all": True} if body.get("all") is True else {})))
        return jsonify(dict({"ok": True}, **result))
    except Exception as exc:
        return _stock_mgmt_failure(exc)


# ---- importing orders made outside the website, from an Excel file (order_import.py reads it)
STOCK_IMPORT_MAX_BODY_BYTES = 2500000
STOCK_IMPORT_MAX_SUGGESTED = 200             # names given suggestions per file; the search is the slow part


def _stock_design_names(conn):
    """{item_key: display name} of every design the site knows: the catalogue, then the stock, then the sales."""
    names = {key: entry[0] for key, entry in _stock_catalogue()["items"].items()}
    for query in ("SELECT item_key, item_name FROM stock_state",
                  "SELECT item_key, MAX(item_name) FROM sales_lines GROUP BY item_key"):
        for key, name in conn.execute(query):
            names.setdefault(key, name or key)
    return names


STOCK_IMPORT_OLD_DAYS = 90                   # an order date older than this is pointed out


def _stock_import_preview(conn, parsed, ordered_on=None):
    """Adds to every line of the file the design it is linked to, suggestions when there is none, and the open orders
    that design already has (so the same file is not imported twice by accident). Changes nothing."""
    import order_import
    names = _stock_design_names(conn)
    finder = order_import.NameFinder(names)
    open_orders = {}
    for key, qty, ordered_at in conn.execute(
            "SELECT item_key, qty_ordered, ordered_at_utc FROM restock_orders WHERE status = 'ordered' ORDER BY ordered_at_utc, id"):
        moment = _parse_utc(ordered_at)
        open_orders.setdefault(key, []).append({"qty": qty, "ordered_on": _ist_date(moment).isoformat() if moment else None})
    found = [(line, _stock_item_key(line["name"])) for line in parsed["lines"]]
    found = [(line, typed, finder.find(typed)) for line, typed in found]
    bought = _stock_bought(conn, {key or typed for _line, typed, (key, _match) in found})       # what came in, from the purchase records
    usual = _stock_last_bought(conn)
    on_list = dict(conn.execute("SELECT item_key, qty FROM restock_draft"))
    old = _ist_day_minus(STOCK_IMPORT_OLD_DAYS)
    came_before = {(key, qty, _stock_order_day(at)) for key, qty, at in conn.execute(
        "SELECT item_key, qty_ordered, ordered_at_utc FROM restock_orders WHERE status = 'received'")}
    lines, suggested = [], 0
    for line, typed, (key, match) in found:
        day_ordered = ordered_on or line["ordered_on"]
        came = [(day, qty) for day, qty in bought.get(key or typed, []) if day >= day_ordered]
        warnings = list(line["warnings"])
        buys = usual[key][2] if key in usual else None
        if buys and line["qty"] >= max(10, 4 * buys):
            warnings.append(f"{line['qty']} is far more than the {buys} usually bought at a time: check the quantity")
        if day_ordered < old:
            warnings.append(f"the order date is more than {STOCK_IMPORT_OLD_DAYS} days old: check the date")
        suggestions = []
        if key is None and suggested < STOCK_IMPORT_MAX_SUGGESTED:
            suggested += 1
            suggestions = [{"item_key": other, "item_name": names[other]} for other in finder.suggest(typed)]
        existing = open_orders.get(key or typed, [])
        lines.append({"row": line["row"], "file_name": line["name"], "item_name": names[key] if key else line["name"], "match": match,
                      "qty": line["qty"], "ordered_on": day_ordered, "expected_date": line["expected_date"], "note": line["note"],
                      "warnings": warnings, "suggestions": suggestions, "open_orders": existing[:5], "list_qty": on_list.get(key or typed),
                      "already_there": any(o["qty"] == line["qty"] and o["ordered_on"] == day_ordered for o in existing),
                      "already_received": (key or typed, line["qty"], day_ordered) in came_before,
                      "arrived_qty": sum(qty for _day, qty in came), "arrived_on": came[0][0] if came else None})
    return {"sheet": parsed["sheet"], "columns": parsed["columns"], "lines": lines, "skipped": parsed["skipped"],
            "skipped_count": parsed["skipped_count"], "today": _today_ist(), "purchases_to": _stock_purchases_to(conn)}


def _stock_import_lines(body):
    """The lines the admin confirmed, validated. Raises _StockMgmtError; nothing is saved unless every line is good."""
    import order_import
    lines = body.get("lines")
    if not isinstance(lines, list) or not lines or len(lines) > order_import.MAX_ORDERS:
        raise _StockMgmtError("Choose the orders to import")
    today = _today_ist_date().isoformat()
    clean = []
    for line in lines:
        name = line.get("item_name") if isinstance(line, dict) else None
        if not isinstance(name, str) or not name.strip() or len(name) > order_import.MAX_NAME:
            raise _StockMgmtError("An item name is missing or too long")
        qty = _stock_whole(line.get("qty"), 1, STOCK_MGMT_MAX_QTY)
        if qty is None:
            raise _StockMgmtError(f"Quantity must be a whole number from 1 to {STOCK_MGMT_MAX_QTY}")
        ordered_on = _stock_date_text(line.get("ordered_on"), allow_empty=True) or today
        if ordered_on > today:
            raise _StockMgmtError("An order date cannot be in the future")
        clean.append((" ".join(name.split()), qty, ordered_on, _stock_date_text(line.get("expected_date"), allow_empty=True),
                      _stock_note(line.get("note")) or None, line.get("record_arrived") is True))
    return clean


def _stock_import_save(conn, lines):
    names = _stock_design_names(conn)
    order_ids, arrived_ids, received_ids, received = [], [], [], 0
    for name, qty, ordered_on, expected, note, record_arrived in lines:
        key = _stock_item_key(name)
        ordered_at = _stock_ordered_at(ordered_on)
        cursor = conn.execute(
            "INSERT INTO restock_orders (item_key, item_name, qty_ordered, ordered_at_utc, expected_date, status, note) "
            "VALUES (?, ?, ?, ?, ?, 'ordered', ?)", (key, names.get(key, name), qty, ordered_at, expected, note))
        order_ids.append(cursor.lastrowid)
        if record_arrived:
            arrived_ids.append(cursor.lastrowid)
    for order_id in arrived_ids:                         # after all are in, so that each purchased piece is counted once
        taken = _stock_take_purchases(conn, order_id)
        if taken:
            received += 1
            received_ids.append(taken[0]["new_id"] or order_id)
    _stock_set_last_action(conn, {"type": "import", "order_ids": order_ids, "received_ids": received_ids})
    return {"imported": len(order_ids), "received": received}


@app.route("/admin/stock_mgmt/import", methods=["POST"])
@admin_required
def stock_mgmt_import():
    """Orders made outside the website. {"action": "preview", "file": <the .xlsx as base64>} reads the file and changes
    nothing; {"action": "save", "lines": [...]} stores the lines the admin confirmed. JSON only, like every other change."""
    try:
        if (request.content_length or 0) > STOCK_IMPORT_MAX_BODY_BYTES:
            raise _StockMgmtError("The file is too big. An order sheet should be under 1.5 MB.", 413)
        body = _stock_mgmt_json_body()
        action = body.get("action")
        if action == "preview":
            import base64
            import order_import
            content = body.get("file")
            try:
                data = base64.b64decode(content, validate=True) if isinstance(content, str) else b""
            except ValueError:
                data = b""
            if not data:
                raise _StockMgmtError("Choose an Excel file")
            ordered_on = _stock_order_date(body["ordered_on"]) if body.get("ordered_on") else None     # one date for the whole file
            try:
                parsed = order_import.read_orders(data, _today_ist_date())
            except order_import.ImportProblem as problem:
                raise _StockMgmtError(str(problem))
            with db.get_connection() as conn:
                return jsonify(_stock_import_preview(conn, parsed, ordered_on))
        if action == "save":
            lines = _stock_import_lines(body)
            with _STOCK_MGMT_WRITE_LOCK, db.get_connection() as conn:
                result = _stock_import_save(conn, lines)
            _stock_mgmt_cache_clear()
            _stock_log("order_import", detail=result)
            return jsonify(dict({"ok": True}, **result))
        raise _StockMgmtError("Unknown action")
    except Exception as exc:
        return _stock_mgmt_failure(exc)


# ============================================================
# SALES INTAKE (Stock Management v2)
# ============================================================
# POST /admin/intake/sales: the shop-side feeder pushes the sales lines it read from Tally for a date range, and the
# site REPLACES every stored line of that range in one short transaction. Same token as the stock intake, its own lock
# (it never waits for, or holds up, the stock intake), and no customer, amount or price is ever sent or stored.
SALES_MAX_BODY_BYTES = 3 * 1024 * 1024
SALES_MAX_LINES = 30000
SALES_MAX_RANGE_DAYS = 400
SALES_MAX_QTY = 1000000
SALES_RETENTION_DAYS = 1900           # about five years, so that previous years can be compared once they are loaded
SALES_DB_TIMEOUT_SECONDS = 5
SALES_LOCK_TIMEOUT_SECONDS = 5
SALES_GUARD_EMPTY_MIN_STORED = 50          # an empty push over this many stored lines in its range is refused
SALES_GUARD_SHRINK_MIN_STORED = 100        # a push under SALES_GUARD_SHRINK_PERCENT of this many or more is refused
SALES_GUARD_SHRINK_PERCENT = 30
_SALES_INTAKE_LOCK = threading.Lock()
_SALES_VOUCHER_RE = re.compile(r"[0-9a-f]{8,64}")
_SALES_COMPANY_RE = re.compile(r"[0-9a-f]{64}")
_SALES_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _sales_day(value):
    """A 'YYYY-MM-DD' text as a date, else None."""
    if not isinstance(value, str) or not _SALES_DAY_RE.fullmatch(value):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return None


def _validate_sales_payload(payload, kinds=("sale", "return")):
    """Checks a pushed sales body and returns (clean, error). `clean` = {company, from, to, rows}; rows are
    (voucher_key, day, kind, item_key, item_name, qty) with duplicates inside the request (same voucher, kind and
    cleaned item name) summed. `error` is a short fixed sentence naming the field and the line number; it never holds
    an item name, a path or exception text. Exactly one of the two is None."""
    if not isinstance(payload, dict):
        return None, "body must be a JSON object"
    company = payload.get("company")
    if not isinstance(company, str) or not _SALES_COMPANY_RE.fullmatch(company):
        return None, "company must be 64 lower-case hex characters"
    first, last = _sales_day(payload.get("from")), _sales_day(payload.get("to"))
    if first is None:
        return None, "from must be a date like 2026-01-31"
    if last is None:
        return None, "to must be a date like 2026-01-31"
    if first > last:
        return None, "from must not be after to"
    if not isinstance(payload.get("older", False), bool):
        return None, "older must be true or false"
    if (last - first).days > SALES_MAX_RANGE_DAYS:
        return None, f"the range must be at most {SALES_MAX_RANGE_DAYS} days"
    lines = payload.get("lines")
    if not isinstance(lines, list):
        return None, "lines must be a list"
    if len(lines) > SALES_MAX_LINES:
        return None, f"lines must hold at most {SALES_MAX_LINES} entries"
    merged = {}
    for index, row in enumerate(lines):
        if not isinstance(row, dict):
            return None, f"line {index}: must be an object"
        voucher = row.get("v")
        if not isinstance(voucher, str) or not _SALES_VOUCHER_RE.fullmatch(voucher):
            return None, f"line {index}: v must be 8 to 64 characters of 0-9 and a-f"
        day = _sales_day(row.get("d"))
        if day is None:
            return None, f"line {index}: d must be a date like 2026-01-31"
        if not first <= day <= last:
            return None, f"line {index}: d must lie inside from and to"
        kind = row.get("k")
        if kind not in kinds:
            return None, f"line {index}: k must be {kinds[0]} or {kinds[1]}"
        name = row.get("i")
        if not isinstance(name, str) or not name.strip() or len(name) > 200:
            return None, f"line {index}: i must be 1 to 200 characters"
        qty = row.get("q")
        if isinstance(qty, bool):
            qty = None
        elif isinstance(qty, float) and qty.is_integer():
            qty = int(qty)
        if not isinstance(qty, int) or not 1 <= qty <= SALES_MAX_QTY:
            return None, f"line {index}: q must be a whole number from 1 to {SALES_MAX_QTY}"
        item_key = _stock_item_key(name)
        slot = (voucher, kind, item_key)
        if slot in merged:
            merged[slot][5] += qty
        else:
            merged[slot] = [voucher, day.isoformat(), kind, item_key, re.sub(r"\s+", " ", name).strip(), qty]
    rows = [tuple(entry) for entry in merged.values()]
    return {"company": company, "from": first.isoformat(), "to": last.isoformat(), "rows": rows, "older": payload.get("older", False)}, None


@contextmanager
def _short_db_connection(timeout):
    """A database connection that gives up waiting for a lock after `timeout` seconds (the normal one waits 30)."""
    _machine_role.refuse_db_access_if_feeder()
    conn = sqlite3.connect(db.DB_PATH, timeout=timeout)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA synchronous = NORMAL")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _sales_refusal(message, status):
    return jsonify({"error": message, "refused": True}), status


# What the Sales data box shows about the shop's pushes. Small JSON texts in capture_meta, never a payload or an item name:
#   sales_last_accepted {"utc", "from", "to", "lines"}          the last push that was stored
#   sales_last_refused  {"utc", "status", "reason", "from", "to", "lines"}   the last 409 / 413 / 422 answered AFTER the token was accepted
#   sales_covered_from  "YYYY-MM-DD"                            how far back the pushes have reached without a gap
SALES_NO_NEWS_HOURS = 30                   # the shop re-sends at least every 24 hours while it works
SALES_META_RESET_KEYS = ("sales_company_hash", "sales_covered_from", "sales_last_accepted", "sales_last_refused")


def _json_dict(text):
    try:
        value = json.loads(text) if text else None
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _sales_record_refusal(conn, status, message, payload=None, clean=None, stream="sales"):
    """Remembers the shop's last refused push. Called only once the intake token was accepted. `clean` (a validated push) or
    `payload` (whatever the body was, possibly broken) give the range and the number of lines when they can be told."""
    first = last = count = None
    if clean is not None:
        first, last, count = clean["from"], clean["to"], len(clean["rows"])
    elif isinstance(payload, dict):
        first = payload.get("from") if _sales_day(payload.get("from")) else None
        last = payload.get("to") if _sales_day(payload.get("to")) else None
        count = len(payload["lines"]) if isinstance(payload.get("lines"), list) else None
    _capture_meta_set(conn, stream + "_last_refused", json.dumps({
        "utc": _stock_now_utc().strftime("%Y-%m-%dT%H:%M:%S"), "status": status, "reason": str(message)[:120],
        "from": first, "to": last, "lines": count}))


def _sales_refused_after_token(message, status, payload=None, stream="sales"):
    """A refusal that happens before the push is applied (too large, invalid): record it, then answer. Recording never changes the answer."""
    try:
        with _short_db_connection(SALES_DB_TIMEOUT_SECONDS) as conn:
            _sales_record_refusal(conn, status, message, payload, stream=stream)
        _stock_mgmt_cache_clear()
    except Exception:
        pass
    return _sales_refusal(message, status)


def _sales_extend_coverage(conn, first, last, stream="sales"):
    """sales_covered_from = the earliest day the pushes have reached WITHOUT A GAP. The first push sets it; a push that touches or
    overlaps the covered stretch (it ends no earlier than the day before it starts) moves it back; a push after a gap leaves it."""
    covered = _capture_meta_get(conn, stream + "_covered_from")
    covered_day = _sales_day(covered)
    if covered_day is None:
        _capture_meta_set(conn, stream + "_covered_from", first)
    elif first < covered and _sales_day(last) >= covered_day - timedelta(days=1):
        _capture_meta_set(conn, stream + "_covered_from", first)


def _sales_coverage_start(conn, first_stored_day):
    """The day the sales history really reaches back to: what the pushes covered, else (data from before this was recorded) the first
    stored day."""
    covered = _capture_meta_get(conn, "sales_covered_from")
    return covered if _sales_day(covered) is not None else first_stored_day


# The two streams the shop sends. Their lines live in separate tables; everything else about taking them in is the same.
INTAKE_STREAMS = {"sales": {"table": "sales_lines", "kinds": ("sale", "return"), "word": "sales"},
                  "purchases": {"table": "purchase_lines", "kinds": ("purchase", "purchase_return"), "word": "purchase"}}


def _first_current_day(conn, table, stream):
    """The first day of the CURRENT company's lines: everything up to <stream>_older_until came from older years."""
    older_until = _capture_meta_get(conn, stream + "_older_until") or ""
    return conn.execute(f"SELECT MIN(day) FROM {table} WHERE day > ?", (older_until,)).fetchone()[0]


def _older_year_refusal(conn, pinned, clean, stream="sales"):
    """Why a push for an older year cannot be taken, or None. An older year is another Tally company (the shop starts a
    new one each year). It may only add days BEFORE the current company's own lines, so it can never change them."""
    if not pinned:
        return "an older year can only be added after the current company's sales have arrived", 409
    if pinned == clean["company"]:
        return "this is the current company, not an older year", 409
    if not clean["rows"]:
        return "an older year push must have lines", 422
    # before the current company's own first line of THIS stream (the two can begin on different days); a stream with none
    # yet is held to the other one's start
    order = (("sales_lines", "sales"), ("purchase_lines", "purchases")) if stream == "sales" else (("purchase_lines", "purchases"), ("sales_lines", "sales"))
    start = next((day for day in (_first_current_day(conn, table, name) for table, name in order) if day), None)
    if start is None or clean["to"] >= start:
        return "an older year may only add days before the current company's sales begin", 409
    return None


def _stock_new_bills(conn, rows, first, last):
    """What a purchase push brings that was not here before: {"bills", "days_late" (the middle one), "most"}: how many days after its
    date each bill reached the site. Goods whose bill is entered late look sold out until then. Bills over 60 days old are a
    history being loaded, not late ones. None when nothing is new."""
    known = {row[0] for row in conn.execute("SELECT DISTINCT voucher_key FROM purchase_lines WHERE day BETWEEN ? AND ?", (first, last))}
    today = _today_ist_date().toordinal()
    ages = sorted(max(0, today - _ordinal(day)) for day in {row[0]: row[1] for row in rows if row[2] == "purchase" and row[0] not in known}.values())
    ages = [age for age in ages if age <= 60]
    return {"bills": len(ages), "days_late": ages[len(ages) // 2], "most": ages[-1]} if ages else None


def _store_intake(conn, stream, clean, force):
    """Replaces the stored lines of the pushed range inside one transaction. Returns (refusal or None, lines replaced)."""
    table = INTAKE_STREAMS[stream]["table"]
    rows, first, last = clean["rows"], clean["from"], clean["to"]
    pinned = _capture_meta_get(conn, "sales_company_hash")
    older_until = _capture_meta_get(conn, stream + "_older_until")
    delete_from = first
    if clean["older"]:
        refused = _older_year_refusal(conn, pinned, clean, stream)
        if refused:
            return refused, 0
    elif pinned and pinned != clean["company"]:
        return ("company mismatch", 409), 0
    elif older_until and first <= older_until:
        # The current company sends empty months from before its first entry. They must not wipe an older year: its days
        # are only replaced when this push really has lines on them.
        overlapping = [row[1] for row in rows if row[1] <= older_until]
        if not overlapping:
            delete_from = (_sales_day(older_until) + timedelta(days=1)).isoformat()
        else:
            before = (_sales_day(min(overlapping)) - timedelta(days=1)).isoformat()
            delete_from = min(overlapping)
            older_until = min(older_until, before)
            _capture_meta_set(conn, stream + "_older_until", older_until)
    stored = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE day BETWEEN ? AND ?", (delete_from, last)).fetchone()[0]
    if not force and ((not rows and stored >= SALES_GUARD_EMPTY_MIN_STORED)
                      or (stored >= SALES_GUARD_SHRINK_MIN_STORED and len(rows) * 100 < SALES_GUARD_SHRINK_PERCENT * stored)):
        logger.warning("Cloud %s intake: push refused (%d lines pushed, %d stored in %s..%s)", INTAKE_STREAMS[stream]["word"],
                       len(rows), stored, first, last)
        return (f"this push would remove most of the stored {INTAKE_STREAMS[stream]['word']} lines", 422), 0
    if not pinned:
        _capture_meta_set(conn, "sales_company_hash", clean["company"])
    late = _stock_new_bills(conn, rows, delete_from, last) if stream == "purchases" and not clean["older"] and stored else None
    deleted = conn.execute(f"DELETE FROM {table} WHERE day BETWEEN ? AND ?", (delete_from, last)).rowcount
    conn.executemany(f"INSERT OR REPLACE INTO {table} (voucher_key, day, kind, item_key, item_name, qty) VALUES (?, ?, ?, ?, ?, ?)", rows)
    now_text = _stock_now_utc().strftime("%Y-%m-%dT%H:%M:%S")
    summary = json.dumps({"utc": now_text, "from": first, "to": last, "lines": len(rows)})
    if clean["older"]:                      # "last received" stays about the current company: it is the shop's health sign
        _capture_meta_set(conn, stream + "_older_until", max(older_until or "", last))
        _capture_meta_set(conn, stream + "_older_last", summary)
    else:
        _capture_meta_set(conn, stream + "_last_sync_utc", now_text)
        _capture_meta_set(conn, stream + "_last_from", first)
        _capture_meta_set(conn, stream + "_last_to", last)
        _capture_meta_set(conn, stream + "_last_accepted", summary)
    if late:
        try:                                # only for the learning report: it may never cost the shop's push
            stock_learning.log_action(conn, "bills", qty=late["bills"], detail=late, now=_stock_now_utc())
        except sqlite3.Error as exc:
            logger.warning("stock learning log failed (%s)", type(exc).__name__)
    _sales_extend_coverage(conn, first, last, stream)
    today = _today_ist()
    if _capture_meta_get(conn, f"last_{stream}_prune_day_ist") != today:      # once per IST day, never per push
        conn.execute(f"DELETE FROM {table} WHERE day < ?", (_ist_day_minus(SALES_RETENTION_DAYS),))
        _capture_meta_set(conn, f"last_{stream}_prune_day_ist", today)
    return None, deleted


def _line_intake(stream):
    expected_token = Config.INTAKE_SYNC_TOKEN
    if not expected_token:
        return jsonify({"error": "Intake sync is not configured. Set INTAKE_SYNC_TOKEN in .env to enable it."}), 403
    provided_token = request.headers.get("X-Intake-Token", "")
    if not provided_token or not hmac.compare_digest(provided_token, expected_token):
        return jsonify({"error": "Invalid or missing intake token."}), 403

    if request.content_length is not None and request.content_length > SALES_MAX_BODY_BYTES:
        return _sales_refused_after_token("body too large", 413, stream=stream)
    raw = request.stream.read(SALES_MAX_BODY_BYTES + 1)
    if len(raw) > SALES_MAX_BODY_BYTES:
        return _sales_refused_after_token("body too large", 413, stream=stream)
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        payload = None
    clean, error = _validate_sales_payload(payload, INTAKE_STREAMS[stream]["kinds"])
    if error is not None:
        return _sales_refused_after_token(error, 422, payload, stream=stream)

    force = request.headers.get("X-Intake-Force") == "1"
    rows = clean["rows"]
    word = INTAKE_STREAMS[stream]["word"]
    if not _SALES_INTAKE_LOCK.acquire(timeout=SALES_LOCK_TIMEOUT_SECONDS):
        return jsonify({"error": "busy"}), 503
    try:
        with _short_db_connection(SALES_DB_TIMEOUT_SECONDS) as conn:
            refused, deleted = _store_intake(conn, stream, clean, force)
            if refused:
                _sales_record_refusal(conn, refused[1], refused[0], clean=clean, stream=stream)
        _stock_mgmt_cache_clear()
        if refused:
            return _sales_refusal(*refused)
        logger.info(f"Cloud {word} intake: %s..%s, %d lines (%d replaced)%s", clean["from"], clean["to"], len(rows), deleted,
                    " from an older year" if clean["older"] else "")
        return jsonify({"ok": True, "from": clean["from"], "to": clean["to"], "deleted": deleted, "inserted": len(rows)})
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            return jsonify({"error": "busy"}), 503
        logger.warning("Cloud %s intake failed (%s)", word, type(exc).__name__)
        return jsonify({"error": f"Could not store the {word} data."}), 500
    except Exception as exc:
        logger.warning("Cloud %s intake failed (%s)", word, type(exc).__name__)      # class name only: never item names or paths
        return jsonify({"error": f"Could not store the {word} data."}), 500
    finally:
        _SALES_INTAKE_LOCK.release()


@app.route("/admin/intake/sales", methods=["POST"])
def intake_sales():
    return _line_intake("sales")


@app.route("/admin/intake/purchases", methods=["POST"])
def intake_purchases():
    """Bought lines, in the same shape as the sales push with k = "purchase" or "purchase_return"."""
    return _line_intake("purchases")


def _sales_status_payload():
    with db.get_connection() as conn:
        meta = {row[0]: row[1] for row in conn.execute("SELECT key, value FROM capture_meta WHERE key LIKE 'sales_%'")}
        total, vouchers, items, first_day, last_day = conn.execute(
            "SELECT COUNT(*), COUNT(DISTINCT voucher_key), COUNT(DISTINCT item_key), MIN(day), MAX(day) FROM sales_lines").fetchone()
        months = [{"month": row[0], "vouchers": row[1], "sold": row[2], "returned": row[3], "net": row[2] - row[3]} for row in conn.execute(
            "SELECT substr(day, 1, 7), COUNT(DISTINCT voucher_key), "
            "COALESCE(SUM(CASE WHEN kind = 'sale' THEN qty END), 0), COALESCE(SUM(CASE WHEN kind = 'return' THEN qty END), 0) "
            "FROM sales_lines GROUP BY substr(day, 1, 7) ORDER BY 1")]
        bought_lines, bought_first, bought_last = conn.execute("SELECT COUNT(*), MIN(day), MAX(day) FROM purchase_lines").fetchone()
        older_until = _capture_meta_get(conn, "sales_older_until")
        sold = [row[0] for row in conn.execute("SELECT DISTINCT item_key FROM sales_lines")]
        known = set(_stock_catalogue()["items"]) | set(_stock_state_map(conn))
    unmatched = sorted(key for key in sold if key not in known)
    synced = _parse_utc(meta.get("sales_last_sync_utc"))
    pin = meta.get("sales_company_hash")
    accepted, refused = _json_dict(meta.get("sales_last_accepted")), _json_dict(meta.get("sales_last_refused"))
    accepted_at, refused_at = _parse_utc((accepted or {}).get("utc")), _parse_utc((refused or {}).get("utc"))

    def ist_text(moment):
        return (moment + timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d %H:%M")
    received_line = f"Last sales received: {ist_text(accepted_at)}" if accepted_at else None
    refused_line = None
    if refused_at and (accepted_at is None or refused_at > accepted_at):          # a later accepted push hides the refusal
        refused_line = f"The shop's last push was refused ({refused.get('status')}) on {ist_text(refused_at)}: {refused.get('reason') or 'no reason given'}"
    no_news_hours = no_news_line = None
    if accepted_at:
        age_seconds = (_stock_now_utc() - accepted_at).total_seconds()
        if age_seconds > SALES_NO_NEWS_HOURS * 3600:                              # exactly 30 h 00 min is not yet a warning
            no_news_hours = int(age_seconds // 3600)
            no_news_line = f"No sales received from the shop for {no_news_hours} hours. Check the shop PC and Tally."
    return {
        "last_accepted": accepted if accepted_at else None, "last_refused": refused if refused_at else None,
        "last_received_line": received_line, "refused_line": refused_line, "no_news_line": no_news_line, "no_news_hours": no_news_hours,
        "sales_covered_from": meta.get("sales_covered_from") if _sales_day(meta.get("sales_covered_from")) else None,
        "has_data": total > 0, "last_sync_utc": meta.get("sales_last_sync_utc"),
        "last_sync_ist": (synced + timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d %H:%M") if synced else None,
        "last_from": meta.get("sales_last_from"), "last_to": meta.get("sales_last_to"),
        "first_day": first_day, "last_day": last_day, "total_lines": total, "vouchers": vouchers, "items": items,
        "months": months, "unmatched_count": len(unmatched), "unmatched_samples": unmatched[:20],
        "company_pin": pin[:6] if pin else None,
        "purchases": {"lines": bought_lines, "first_day": bought_first, "last_day": bought_last},
        "older_until": older_until,
    }


@app.route("/admin/stock_mgmt/sales_status")
@admin_required
def stock_mgmt_sales_status():
    try:
        payload = _stock_mgmt_cached(("sales_status", get_data_versions()["data_version"]), _sales_status_payload)
        shop_lines = _shop_status_lines()          # not cached: it changes with every push
        return jsonify(dict(payload, shop_lines=shop_lines) if shop_lines else payload)
    except Exception as exc:
        return _stock_mgmt_failure(exc)


@app.route("/admin/stock_mgmt/sales_reset_company", methods=["POST"])
@admin_required
def stock_mgmt_sales_reset_company():
    """Forgets which Tally company the sales data belongs to (the stored lines stay); the next sales push pins its own. What the shop
    last sent, what was last refused and how far back the pushes reached are forgotten with it: they described the old pushes."""
    body = request.get_json(silent=True) if request.is_json else None
    if not isinstance(body, dict) or body.get("confirm") != "RESET":
        return jsonify({"error": 'Send {"confirm": "RESET"} to reset the company pin.'}), 422
    try:
        with _STOCK_MGMT_WRITE_LOCK, db.get_connection() as conn:
            conn.execute(f"DELETE FROM capture_meta WHERE key IN ({','.join('?' for _ in SALES_META_RESET_KEYS)})", SALES_META_RESET_KEYS)
        _stock_mgmt_cache_clear()
        return jsonify({"ok": True})
    except Exception as exc:
        return _stock_mgmt_failure(exc)


@app.route("/admin/intake/sync_data", methods=["POST"])
def intake_sync_data():
    expected_token = Config.INTAKE_SYNC_TOKEN
    if not expected_token:
        return jsonify({"error": "Intake sync is not configured. Set INTAKE_SYNC_TOKEN in .env to enable it."}), 403

    provided_token = request.headers.get("X-Intake-Token", "")
    if not provided_token or not hmac.compare_digest(provided_token, expected_token):
        return jsonify({"error": "Invalid or missing intake token."}), 403

    _feeder_refresh_take_report(request.headers.get(FEEDER_REFRESH_HEADER))      # the shop's result for a refresh asked from the System page

    def refused_400(message):
        _stock_push_note("refused", 400, message)
        return jsonify({"error": message}), 400

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return refused_400("Request body must be a JSON object.")

    car_master = payload.get("car_master")
    main_hierarchy = payload.get("main_hierarchy")
    item_stock = payload.get("item_stock")

    if not isinstance(car_master, list) or not all(isinstance(name, str) for name in car_master):
        return refused_400("car_master must be a list of strings.")
    if not isinstance(main_hierarchy, list) or not all(
        isinstance(row, dict) and "item_name" in row for row in main_hierarchy
    ):
        return refused_400("main_hierarchy must be a list of objects each containing at least 'item_name'.")
    if not isinstance(item_stock, list) or not all(
        isinstance(row, dict) and "item_name" in row and "qty" in row for row in item_stock
    ):
        return refused_400("item_stock must be a list of objects each containing 'item_name' and 'qty'.")

    clean, error = _validate_intake_payload(payload)
    if error is None:
        error = _intake_plausibility_error(clean, force=request.headers.get("X-Intake-Force") == "1")
    if error is not None:
        logger.warning("Cloud intake: push refused (%s); pushed %d cars, %d hierarchy rows, %d stock rows; serving %d cars",
                       error, len(car_master), len(main_hierarchy), len(item_stock), len(CAR_GROUPS))
        _stock_push_note("refused", 422, error)
        answer = {"error": error, "refused": True}
        asked = _feeder_refresh_offer()
        if asked is not None:
            answer["refresh_requested"] = asked
        return jsonify(answer), 422
    car_master, main_hierarchy, item_stock = clean["car_master"], clean["main_hierarchy"], clean["item_stock"]

    global _feeder_hold, _feeder_dirty
    # One push applies at a time: two overlapping pushes would otherwise
    # interleave their three file writes (car list from one, stock from the
    # other). _feeder_hold keeps get_data_versions() from fingerprinting a
    # half-applied push; taking _VERSION_LOCK to raise it also waits out any
    # fingerprint already running, so a compute can never overlap the writes.
    # Taken only now, after the body has been received and parsed (waitress
    # hands the view a complete request). A push stuck behind another gives up
    # after the timeout with a 503 -- the feeder retries on its next cycle --
    # rather than holding a server thread indefinitely.
    if not _INTAKE_APPLY_LOCK.acquire(timeout=_INTAKE_LOCK_TIMEOUT_SECONDS):
        logger.warning("Cloud intake: another push is still being applied; rejecting this one with 503")
        _stock_push_note("arrived")
        return jsonify({"error": "Another push is still being applied. Retry shortly."}), 503
    try:
        with _VERSION_LOCK:
            _feeder_hold = True
        try:
            # Reuses the exact same write paths a local Tally-sourced refresh
            # uses -- this data just came from a POST body instead of a fetch.
            if Config.DISABLE_TALLY_SCHEDULING:
                _apply_intake_files_as_one_unit(car_master, main_hierarchy, item_stock)
            else:
                save_car_master_to_file(car_master)
                save_main_hierarchy_to_file(main_hierarchy)
                _save_item_stock_data(item_stock)
                load_data(refresh_first=False)
        except Exception:
            logger.exception("Cloud intake sync_data failed to apply pushed data")
            _stock_push_note("arrived")
            return jsonify({"error": "Failed to apply pushed data. See the server log."}), 500
        finally:
            with _VERSION_LOCK:
                _feeder_hold = False
                _feeder_dirty = True
        # Only a push that was applied reaches this line (a failure above has already answered 500). The history is
        # written after the files are safely in place and outside the block that rolls them back, so whatever happens
        # in here can only be logged: it never changes the answer to the feeder and never undoes the push.
        if Config.DISABLE_TALLY_SCHEDULING:
            try:
                _capture_stock_changes(item_stock)
                _stock_mgmt_cache_clear()
            except Exception:
                logger.exception("Stock capture failed")
    finally:
        _INTAKE_APPLY_LOCK.release()

    global FEEDER_LAST_SEEN_AT
    FEEDER_LAST_SEEN_AT = datetime.now()
    _persist_feeder_last_seen(FEEDER_LAST_SEEN_AT)
    _remember_shop_status(request.headers.get(shop_status.HEADER))
    _stock_push_note("accepted")

    logger.info(
        "Cloud intake: received and applied pushed data (%d cars, %d hierarchy rows, %d stock rows)",
        len(car_master), len(main_hierarchy), len(item_stock),
    )
    answer = {
        "ok": True,
        "car_count": len(car_master),
        "hierarchy_rows": len(main_hierarchy),
        "stock_rows": len(item_stock),
    }
    asked = _feeder_refresh_offer()
    if asked is not None:
        answer["refresh_requested"] = asked          # a refresh asked for on the System page; only present while one is waiting
    return jsonify(answer)


@app.route("/reload", methods=["POST"])
@admin_required
def reload_data():
    """Reload cached data (without reaching out to Tally)."""
    try:
        load_data(refresh_first=False)
    except Exception as exc:
        load_error = str(exc)
        return jsonify({"status": "error", "error": load_error}), 500
    return jsonify({"status": "reloaded"})


@app.route("/update_stock", methods=["POST"])
@admin_required
def update_stock():
    return refresh_stock()

@app.route("/refresh_item_stock", methods=["POST"])
@admin_required
def refresh_item_stock():
    result = _refresh_stock_data()
    status_code = 200
    if not result.get("tally_online"):
        result["status"] = "using_last_saved_upload"
    return jsonify(result), status_code

@app.route("/last_update")
def last_update():
    """Return the last modification time of the item stock export file
    (local mode) -- or, in cloud mode, the feeder's last successful push
    (FEEDER_LAST_SEEN_AT, the same value the System panel's own Feeder
    heartbeat already tracks -- see system_feeder_status()).

    Cloud mode never writes any of get_latest_stock_file_path()'s .xlsx
    candidates (that write path is gated behind `if not Config.
    DISABLE_TALLY_SCHEDULING`), so the local-mode branch below always fell
    through to its "file not found" case there -- which itself returns
    "formatted": _format_ist(now) (the CURRENT time, not a real update
    time), silently showing a live-updating "just refreshed" timestamp on
    every poll regardless of whether the feeder was still alive. Checking
    FEEDER_LAST_SEEN_AT directly (not calling /admin/system/feeder_status)
    since this route -- unlike that one -- isn't behind the System panel's
    separate device-pairing gate."""
    try:
        # data_version / admin_version ride on this existing poll so open
        # pages can notice changed stock/categories/mappings with no extra
        # request (see get_data_versions()). admin_version is admin-only.
        versions = get_data_versions()
        if _current_role() != "admin":
            versions.pop("admin_version", None)
        # Which deployed code is answering; rides on this same poll so a tab left open for days can notice
        # it is running old page code (build_id is not data: it only changes when new code is deployed).
        versions["build_id"] = APP_BUILD_ID

        if Config.DISABLE_TALLY_SCHEDULING:
            if FEEDER_LAST_SEEN_AT is None:
                return jsonify({
                    "last_update": "Waiting for first feeder push",
                    "timestamp": None,
                    "formatted": None,
                    **versions,
                })
            return jsonify({
                "last_update": _format_ist(FEEDER_LAST_SEEN_AT),
                "timestamp": FEEDER_LAST_SEEN_AT.isoformat(),
                "formatted": _format_ist(FEEDER_LAST_SEEN_AT),
                **versions,
            })

        update_file = get_latest_stock_file_path() or ITEM_STOCK_FILE_AUTO
        if os.path.exists(update_file):
            mtime = os.path.getmtime(update_file)
            dt = datetime.fromtimestamp(mtime)
            iso_ts = dt.isoformat()
            return jsonify({
                "last_update": _format_ist(dt),
                "timestamp": iso_ts,
                "formatted": _format_ist(dt),
                "file": update_file,
                **versions,
            })
        else:
            now = datetime.now()
            now_iso = now.isoformat()
            return jsonify({
                "last_update": "File not found",
                "timestamp": now_iso,
                "formatted": _format_ist(now),
                **versions,
            })
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/refresh_status")
def refresh_status():
    """Return the status of the last automatic or manual refresh."""
    return jsonify(last_refresh_status)


@app.route("/refresh_stock", methods=["POST"])
@admin_required
def refresh_stock():
    """Legacy alias for manual item stock refresh."""
    result = _refresh_stock_data()
    return jsonify(result), 200


# ----------------------------
# System panel routes (see the SYSTEM PANEL block above admin_required
# for the SYSTEM_ACCESS_TOKEN / device-pairing setup this all depends on)
# ----------------------------

@app.route("/admin/system/authorize-device")
@admin_required
def system_authorize_device():
    if not _system_panel_configured():
        return jsonify({
            "error": "System panel is not configured. Set SYSTEM_ACCESS_TOKEN in .env to enable it."
        }), 403

    token = request.args.get("token", "")
    if not token or token != Config.SYSTEM_ACCESS_TOKEN:
        return jsonify({"error": "Invalid access token."}), 403

    signed_value = _system_device_signer().sign(SYSTEM_DEVICE_COOKIE_VALUE).decode("utf-8")
    response = redirect(url_for("system_panel"))
    response.set_cookie(
        SYSTEM_DEVICE_COOKIE_NAME,
        signed_value,
        max_age=SYSTEM_DEVICE_COOKIE_MAX_AGE,
        httponly=True,
        secure=Config.SESSION_COOKIE_SECURE,
        samesite="Strict",
    )
    return response


@app.route("/admin/system")
@admin_required
@system_device_required
def system_panel():
    return render_template("system.html")


def _run_git_command(args, timeout=10):
    try:
        result = subprocess.run(
            ["git"] + list(args),
            cwd=BASE_DIR,
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return result.returncode, result.stdout.strip(), result.stderr.strip()
    except Exception as exc:
        return -1, "", str(exc)


@app.route("/admin/system/status")
@admin_required
@system_device_required
def system_status():
    _, local_commit, _ = _run_git_command(["log", "-1", "--format=%h %s"])
    _, local_commit_time, _ = _run_git_command(["log", "-1", "--format=%ci"])

    recent_code, recent_out, _ = _run_git_command(["log", "-10", "--format=%h|%s|%ci"])
    recent_commits = []
    if recent_code == 0:
        for line in recent_out.splitlines():
            parts = line.split("|", 2)
            if len(parts) == 3:
                recent_commits.append({"hash": parts[0], "message": parts[1], "time": parts[2]})

    remote_commit = None
    up_to_date = None
    offline = False
    try:
        fetch_code, _, fetch_err = _run_git_command(["fetch", "origin", "main"], timeout=15)
        if fetch_code != 0:
            raise RuntimeError(fetch_err or "git fetch failed")
        rev_code, rev_out, _ = _run_git_command(["rev-parse", "origin/main"])
        if rev_code == 0:
            remote_commit = rev_out
    except Exception:
        offline = True

    if remote_commit:
        head_code, head_out, _ = _run_git_command(["rev-parse", "HEAD"])
        if head_code == 0:
            up_to_date = (head_out == remote_commit)

    return jsonify({
        "local_commit": local_commit or None,
        "local_commit_time": local_commit_time or None,
        "recent_commits": recent_commits,
        "remote_commit": remote_commit,
        "up_to_date": up_to_date,
        "offline": offline,
    })


@app.route("/admin/system/logs")
@admin_required
@system_device_required
def system_logs():
    lines = request.args.get("lines", default=200, type=int) or 200
    lines = max(1, min(lines, 1000))

    log_path = Config.LOG_FILE
    if not os.path.isabs(log_path):
        log_path = os.path.join(BASE_DIR, log_path)

    if not os.path.exists(log_path):
        return Response("(log file not found)", mimetype="text/plain")

    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as handle:
            all_lines = handle.readlines()
    except OSError as exc:
        return Response(f"(log file could not be read right now: {exc})", mimetype="text/plain")

    return Response("".join(all_lines[-lines:]), mimetype="text/plain")


def _spawn_relaunch_helper():
    """Spawn relaunch_helper.py detached so the restart works even if
    launcher.pyw's watchdog isn't running (see relaunch_helper.py's
    docstring for why this can't just rely on that watchdog alone).

    Windows-only mechanism: relaunch_helper.py itself hardcodes
    ".venv/Scripts/pythonw.exe" and waits for the app's own PORT (5000) to
    free up before relaunching serve.py directly -- there is no watchdog to
    stand in for on Render, whose platform-level process supervisor already
    restarts a crashed/exited web service on its own. Audited 2026-09:
    subprocess.CREATE_NO_WINDOW referenced unconditionally below is a
    Windows-only constant (see CPython's subprocess.py -- it's only defined
    "if _mswindows:"); on Linux, evaluating it raises AttributeError before
    Popen is even reached. That was previously swallowed by the bare
    except below (spawned=False, a logged error, then os._exit(0) anyway),
    so on Render this always silently no-op'd. Made explicit here instead:
    skip spawning this Windows-specific helper entirely off Windows and let
    Render's own supervisor do the restart, which is what was actually
    happening already, just without an honest log line explaining it."""
    if os.name != "nt":
        logger.info(
            "Skipping relaunch_helper.py (Windows-only relaunch mechanism); "
            "the platform's own process supervisor will restart this service."
        )
        return False

    python_w = os.path.join(BASE_DIR, ".venv", "Scripts", "pythonw.exe")
    python_exe = python_w if os.path.exists(python_w) else sys.executable
    helper_script = os.path.join(BASE_DIR, "relaunch_helper.py")
    try:
        subprocess.Popen(
            [python_exe, helper_script],
            cwd=BASE_DIR,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return True
    except Exception:
        logger.exception("Failed to spawn relaunch_helper.py")
        return False


def _trigger_self_restart(reason):
    def _do_restart():
        time.sleep(1.5)
        logger.info(reason)
        spawned = _spawn_relaunch_helper()
        if not spawned and os.name == "nt":
            logger.error("relaunch_helper.py failed to spawn; server will NOT come back automatically.")
        os._exit(0)

    threading.Thread(target=_do_restart, daemon=True).start()


def _cloud_backup_sync_running():
    """True if a cloud backup sync is currently in progress. The restart
    routes below check this first: _trigger_self_restart ultimately calls
    os._exit(0), an immediate kill with no graceful shutdown, no chance for
    a background thread to reach a safe checkpoint. If that lands in the
    narrow window inside cloud_backup._upload_or_update_file() between a
    file's Drive upload genuinely succeeding and that file's manifest entry
    being saved to disk, Drive ends up holding a file the manifest never
    learns about -- the next sync then re-uploads it as "new" (no manifest
    entry to match against), leaving a real duplicate on Drive that
    verification reports as a manifest/Drive mismatch. Refusing to restart
    while a sync is running closes that window instead of chasing
    individual orphaned files after the fact."""
    try:
        return bool(cloud_backup.get_status().get("running"))
    except Exception:
        return False


_CLOUD_BACKUP_RESTART_BLOCKED_MESSAGE = (
    "A cloud backup sync is currently running. Wait for it to finish, or "
    "click Stop Sync on the System panel, before restarting -- restarting "
    "mid-sync can leave a successfully uploaded file unrecorded in the "
    "manifest."
)


@app.route("/admin/system/pull_and_restart", methods=["POST"])
@admin_required
@system_device_required
def system_pull_and_restart():
    if _cloud_backup_sync_running():
        return jsonify({"error": _CLOUD_BACKUP_RESTART_BLOCKED_MESSAGE}), 409

    code, out, err = _run_git_command(["pull", "origin", "main"], timeout=30)
    output = (out + ("\n" + err if err else "")).strip()

    if code != 0:
        return jsonify({"success": False, "restarted": False, "output": output or "git pull failed"})

    if "Already up to date" in out or "Already up-to-date" in out:
        return jsonify({"success": True, "restarted": False, "output": output or "Already up to date."})

    _trigger_self_restart("Restarting after code update via admin panel")
    return jsonify({"success": True, "restarted": True, "output": output})


@app.route("/admin/system/restart_app_only", methods=["POST"])
@admin_required
@system_device_required
def system_restart_app_only():
    if _cloud_backup_sync_running():
        return jsonify({"error": _CLOUD_BACKUP_RESTART_BLOCKED_MESSAGE}), 409

    _trigger_self_restart("Restarting via admin panel (no code pull)")
    return jsonify({"success": True, "restarted": True})


@app.route("/admin/system/resource_usage")
@admin_required
@system_device_required
def system_resource_usage():
    return jsonify(get_resource_usage())


@app.route("/admin/system/download_backup")
@admin_required
@system_device_required
def system_download_backup():
    main_file_path = get_main_file_path()
    backup_targets = [
        (db.DB_PATH, "mappings.db"),
        (main_file_path, os.path.basename(main_file_path) if main_file_path else None),
        (CAR_FILE, os.path.basename(CAR_FILE)),
        (os.path.join(BASE_DIR, MAIN_HIERARCHY_CACHE_JSON), "main_hierarchy.json"),
        (os.path.join(BASE_DIR, CAR_MASTER_CACHE_JSON), "car_master.json"),
        (ITEM_STOCK_CACHE_JSON, "item stock list.auto.json"),
    ]

    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for source_path, archive_name in backup_targets:
            if source_path and archive_name and os.path.exists(source_path):
                archive.write(source_path, arcname=archive_name)
    buffer.seek(0)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return send_file(
        buffer,
        mimetype="application/zip",
        as_attachment=True,
        download_name=f"backup_{timestamp}.zip",
    )


@app.route("/admin/system/cloud_backup/status")
@admin_required
@system_device_required
def system_cloud_backup_status():
    return jsonify(cloud_backup.get_status())


@app.route("/admin/system/cloud_backup/sync_now", methods=["POST"])
@admin_required
@system_device_required
def system_cloud_backup_sync_now():
    if not cloud_backup.is_configured():
        return jsonify({"error": "Cloud backup is not configured. Set GDRIVE_OAUTH_CLIENT_SECRETS_PATH, GDRIVE_OAUTH_TOKEN_PATH, and GDRIVE_BACKUP_FOLDER_ID in .env."}), 400

    # Fails fast and synchronously here -- run_sync()/build_drive_service()
    # never open a browser themselves any more (see authorize() in
    # cloud_backup.py), specifically so a background sync thread can never
    # freeze waiting on an abandoned OAuth tab. Checking here too (on top
    # of run_sync()'s own NotAuthorizedError handling) means the admin
    # sees this immediately instead of via a poll a moment later.
    if not cloud_backup.is_authorized():
        return jsonify({"error": "Not yet authorized — click Authorize Google Drive first."}), 400

    # Atomic acquire-in-caller / release-in-finally, same pattern as
    # full_refresh()/FULL_REFRESH_LOCK -- a plain "is one running?" check
    # here would race a second tab or a page-refresh retrigger (both could
    # pass the check before either sets running=True). Acquiring the real
    # lock synchronously means only one request can ever win it.
    if not cloud_backup.SYNC_LOCK.acquire(blocking=False):
        return jsonify({"started": False, "already_running": True}), 409

    def _run():
        try:
            cloud_backup.run_sync(triggered_by="manual")
        finally:
            cloud_backup.SYNC_LOCK.release()

    threading.Thread(target=_run, daemon=True).start()
    return jsonify({"started": True})


@app.route("/admin/system/cloud_backup/stop", methods=["POST"])
@admin_required
@system_device_required
def system_cloud_backup_stop():
    return jsonify(cloud_backup.request_stop())


@app.route("/admin/system/cloud_backup/reset_manifest", methods=["POST"])
@admin_required
@system_device_required
def system_cloud_backup_reset_manifest():
    """Clears local backup tracking (cloud_backup.reset_manifest()) so the
    next sync reconciles fresh against whatever Drive actually has --
    adopting real existing files instead of blindly re-uploading the whole
    catalog. The manual escape hatch for when an admin already suspects
    local tracking has drifted from Drive's real state and doesn't want to
    wait for a scheduled run to discover and fix it on its own."""
    result = cloud_backup.reset_manifest()
    if not result.get("ok"):
        return jsonify(result), 409
    return jsonify(result)


@app.route("/admin/system/cloud_backup/auth_status")
@admin_required
@system_device_required
def system_cloud_backup_auth_status():
    return jsonify(cloud_backup.get_auth_status())


@app.route("/admin/system/cloud_backup/authorize", methods=["POST"])
@admin_required
@system_device_required
def system_cloud_backup_authorize():
    if not Config.GDRIVE_OAUTH_CLIENT_SECRETS_PATH:
        return jsonify({"error": "GDRIVE_OAUTH_CLIENT_SECRETS_PATH is not set in .env."}), 400

    # Same acquire-in-caller / release-in-finally pattern as SYNC_LOCK,
    # but a completely separate lock -- this action never touches
    # SYNC_LOCK/run_sync() at all, so an abandoned browser tab here can
    # never block (or be blocked by) a sync.
    if not cloud_backup.AUTH_LOCK.acquire(blocking=False):
        return jsonify({"started": False, "already_running": True}), 409

    def _run():
        try:
            cloud_backup.authorize()
        finally:
            cloud_backup.AUTH_LOCK.release()

    threading.Thread(target=_run, daemon=True).start()
    return jsonify({"started": True})


@app.route("/admin/system/find_duplicate_images")
@admin_required
@system_device_required
def system_find_duplicate_images():
    groups = db.find_duplicate_image_rows()
    total_extra_rows = sum(group["count"] - 1 for group in groups)
    return jsonify({
        "groups": groups,
        "group_count": len(groups),
        "total_extra_rows": total_extra_rows,
    })


def _list_share_cache_files():
    """Every file currently in the real share_cache/ directory, newest
    first -- both plain and badged variants (is_badge distinguishes them),
    so an admin can see exactly what the production machine actually has
    on disk (Step 1 of the stale-badge-cache investigation) without shell/
    RDP access, since the System panel is the only real access path in."""
    if not os.path.isdir(SHARE_IMAGE_CACHE_DIR):
        return []
    files = []
    for filename in os.listdir(SHARE_IMAGE_CACHE_DIR):
        full_path = os.path.join(SHARE_IMAGE_CACHE_DIR, filename)
        if not os.path.isfile(full_path):
            continue
        stat_result = os.stat(full_path)
        files.append({
            "filename": filename,
            "is_badge": "_badge_" in filename,
            "size_bytes": stat_result.st_size,
            "modified_at": datetime.fromtimestamp(stat_result.st_mtime).isoformat(timespec="seconds"),
        })
    files.sort(key=lambda entry: entry["modified_at"], reverse=True)
    return files


@app.route("/admin/system/share_cache_files")
@admin_required
@system_device_required
def system_share_cache_files():
    """Read-only diagnostic listing (Step 1 of the stale-badge-cache
    investigation) -- filename, size, and real mtime for every file in the
    production share_cache/ directory, so mtimes can be compared against a
    known fix's deploy time to confirm whether a cached badge predates it."""
    files = _list_share_cache_files()
    badge_files = [entry for entry in files if entry["is_badge"]]
    return jsonify({
        "cache_dir": SHARE_IMAGE_CACHE_DIR,
        "files": files,
        "file_count": len(files),
        "badge_file_count": len(badge_files),
    })


@app.route("/admin/system/clear_badge_cache", methods=["POST"])
@admin_required
@system_device_required
def system_clear_badge_cache():
    """Deletes every cached badge file (*_badge_*.jpg) from the real
    share_cache/ directory -- the on-demand manual escape hatch (Step 3 of
    the stale-badge-cache investigation) alongside BADGE_FORMAT_VERSION's
    automatic invalidation, for whenever a full sweep needs doing without a
    developer involved. Leaves the plain (non-badged) share cache alone --
    those aren't affected by a badge-drawing change."""
    pattern = os.path.join(SHARE_IMAGE_CACHE_DIR, "*_badge_*.jpg")
    cleared_files = []
    for path in glob.glob(pattern):
        try:
            os.remove(path)
            cleared_files.append(os.path.basename(path))
        except OSError:
            logger.exception("Failed to remove badge cache file %s", path)

    logger.info(
        "Badge cache cleared by user_id=%s: %d file(s) removed",
        _current_user_id(), len(cleared_files),
    )
    return jsonify({
        "cleared_count": len(cleared_files),
        "cleared_files": cleared_files,
    })


def _tally_is_reachable(timeout=3):
    try:
        requests.get(TALLY_URL, timeout=timeout)
        return True
    except requests.RequestException:
        return False


@app.route("/admin/system/tally_status")
@admin_required
@system_device_required
def system_tally_status():
    # In cloud mode (DISABLE_TALLY_SCHEDULING), this instance never talks to
    # Tally at all -- TALLY_URL almost certainly points at a localhost the
    # feeder machine owns, not this one, so a real reachability check would
    # just burn a few seconds timing out every single panel load and report
    # a "problem" that's actually the expected, correct architecture. Skip
    # the network call entirely and say so plainly instead.
    if Config.DISABLE_TALLY_SCHEDULING:
        return jsonify({
            "cloud_mode": True,
            "reachable": None,
            "instance_count": None,
            "warning": None,
            "message": "Tally access: N/A — this instance receives data from the feeder machine.",
        })

    reachable = _tally_is_reachable()
    instance_count = _check_multiple_tally_instances()

    warning = None
    if not reachable:
        warning = f"Tally is not reachable at {TALLY_URL}."
    elif instance_count > 1:
        warning = f"Multiple Tally instances detected ({instance_count} running). Close the duplicates and keep only one open."

    return jsonify({
        "cloud_mode": False,
        "reachable": reachable,
        "instance_count": instance_count,
        "warning": warning,
    })


# How long a feeder push can go quiet before the System panel flags it.
# The feeder pushes every TALLY_EXPORT_INTERVAL seconds (3 min by default);
# this is a fixed, generous multiple of that rather than scaling directly
# with it, matching the ~10-15 minute early-warning window asked for
# regardless of the configured export interval.
FEEDER_STALE_WARNING_SECONDS = 900  # 15 minutes


@app.route("/admin/system/feeder_status")
@admin_required
@system_device_required
def system_feeder_status():
    """Cloud-mode-only: when this instance last received a successful push
    from the feeder machine at /admin/intake/sync_data. See FEEDER_LAST_SEEN_AT."""
    stock_warnings = _stock_push_warning_lines()
    refresh = _feeder_refresh_page_status()
    if FEEDER_LAST_SEEN_AT is None:
        return jsonify({
            "configured": bool(Config.INTAKE_SYNC_TOKEN),
            "last_seen": None,
            "last_seen_formatted": None,
            "seconds_ago": None,
            "stale": None,
            "stock_warnings": stock_warnings,
            "refresh": refresh,
        })

    seconds_ago = (datetime.now() - FEEDER_LAST_SEEN_AT).total_seconds()
    return jsonify({
        "configured": bool(Config.INTAKE_SYNC_TOKEN),
        "last_seen": FEEDER_LAST_SEEN_AT.isoformat(),
        "last_seen_formatted": _format_ist(FEEDER_LAST_SEEN_AT),
        "seconds_ago": round(seconds_ago, 1),
        "stale": seconds_ago > FEEDER_STALE_WARNING_SECONDS,
        "stock_warnings": stock_warnings,
        "refresh": refresh,
    })


def _feeder_refresh_page_status():
    try:
        with db.get_connection() as conn:
            return _feeder_refresh_status(_feeder_refresh_record(conn), _stock_now_utc())
    except Exception:
        return {"state": "none", "text": "", "can_request": True}


@app.route("/admin/system/request_feeder_refresh", methods=["POST"])
@admin_required
@system_device_required
def system_request_feeder_refresh():
    """The System page button: ask the shop's feeder to reload everything from Tally. Only leaves a note; see FEEDER_REFRESH_KEY."""
    if not Config.DISABLE_TALLY_SCHEDULING:
        return jsonify({"error": "This copy of the site reads Tally itself; use Full Refresh in the More menu."}), 400
    try:
        queued, status = _feeder_refresh_ask(session.get("username"))
    except Exception:
        logger.exception("Could not record the refresh request")
        return jsonify({"error": "Could not record the request. See the server log."}), 500
    if queued:
        logger.info("System page: a reload from Tally was asked of the shop's feeder by %s", session.get("username") or "an admin")
    return jsonify({"ok": True, "queued": queued, "refresh": status})


AUTOSTART_REGISTRY_KEY = r"HKCU\Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_VALUE_NAME = "TallyStockViewer"


def _expected_autostart_command():
    pythonw_exe = os.path.join(BASE_DIR, ".venv", "Scripts", "pythonw.exe")
    launcher_pyw = os.path.join(BASE_DIR, "launcher.pyw")
    return f'"{pythonw_exe}" "{launcher_pyw}"'


@app.route("/admin/system/autostart_status")
@admin_required
@system_device_required
def system_autostart_status():
    # Windows-only concept (a registry Run key) -- meaningless on Render's
    # Linux container, which Render's own platform starts/keeps running
    # instead. The System panel hides this row entirely in cloud mode; this
    # early return is just defense-in-depth for anyone hitting the route
    # directly. Without it, the "reg" call below would still fail safely
    # (caught by the except below) but with a confusing raw exception
    # message instead of this clear one.
    if Config.DISABLE_TALLY_SCHEDULING:
        return jsonify({"cloud_mode": True, "exists": None, "matches": None})

    expected = _expected_autostart_command()
    try:
        result = subprocess.run(
            ["reg", "query", AUTOSTART_REGISTRY_KEY, "/v", AUTOSTART_VALUE_NAME],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except Exception as exc:
        return jsonify({"exists": False, "matches": False, "error": str(exc)})

    if result.returncode != 0:
        return jsonify({"exists": False, "matches": False, "current": None, "expected": expected})

    current = None
    for line in result.stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith(AUTOSTART_VALUE_NAME):
            parts = stripped.split(None, 2)
            if len(parts) == 3:
                current = parts[2]
            break

    return jsonify({
        "exists": True,
        "matches": current == expected,
        "current": current,
        "expected": expected,
    })


# The same requests fetch_item_stock_flat() sends on every export cycle
# (A, B, C), plus the proposed lighter single-request replacement (D).
# Mirrors scripts/measure_tally.ps1 so browser and PowerShell runs are
# directly comparable. Read-only: export/collection requests only.
_TALLY_PERF_REQUESTS = [
    ("A. Item master collection (current)", "collection", '''<ENVELOPE>
    <HEADER>
        <VERSION>1</VERSION>
        <TALLYREQUEST>Export Data</TALLYREQUEST>
        <TYPE>Collection</TYPE>
        <ID>List of Stock Items</ID>
    </HEADER>
    <BODY>
        <DESC>
            <STATICVARIABLES>
                <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
            </STATICVARIABLES>
        </DESC>
    </BODY>
</ENVELOPE>'''),
    ("B. Stock Summary non-detailed (current)", "summary", '''<ENVELOPE>
    <HEADER>
        <VERSION>1</VERSION>
        <TALLYREQUEST>Export</TALLYREQUEST>
        <TYPE>Data</TYPE>
        <ID>Stock Summary</ID>
    </HEADER>
    <BODY>
        <DESC>
            <STATICVARIABLES>
                <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
            </STATICVARIABLES>
        </DESC>
    </BODY>
</ENVELOPE>'''),
    ("C. Stock Summary detailed+exploded (current)", "summary", '''<ENVELOPE>
    <HEADER>
        <VERSION>1</VERSION>
        <TALLYREQUEST>Export</TALLYREQUEST>
        <TYPE>Data</TYPE>
        <ID>Stock Summary</ID>
    </HEADER>
    <BODY>
        <DESC>
            <STATICVARIABLES>
                <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
                <SVSTOCKGROUP>Primary</SVSTOCKGROUP>
                <ISDETAILED>Yes</ISDETAILED>
                <EXPLODEFLAG>Yes</EXPLODEFLAG>
                <SVSHOWALLITEMS>Yes</SVSHOWALLITEMS>
                <SVSHOWZEROBALANCES>Yes</SVSHOWZEROBALANCES>
            </STATICVARIABLES>
        </DESC>
    </BODY>
</ENVELOPE>'''),
    ("D. Item collection with closing balance (candidate)", "collection", '''<ENVELOPE>
    <HEADER>
        <VERSION>1</VERSION>
        <TALLYREQUEST>Export Data</TALLYREQUEST>
        <TYPE>Collection</TYPE>
        <ID>Item Names With Closing</ID>
    </HEADER>
    <BODY>
        <DESC>
            <STATICVARIABLES>
                <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
            </STATICVARIABLES>
            <TDL>
                <TDLMESSAGE>
                    <COLLECTION NAME="Item Names With Closing" ISMODIFY="No">
                        <TYPE>StockItem</TYPE>
                        <FETCH>NAME, CLOSINGBALANCE</FETCH>
                    </COLLECTION>
                </TDLMESSAGE>
            </TDL>
        </DESC>
    </BODY>
</ENVELOPE>'''),
]


@app.route("/admin/system/tally_perf_test")
@admin_required
@system_device_required
def system_tally_perf_test():
    if not _tally_is_reachable():
        return jsonify({"ok": False, "error": f"Tally is not reachable at {TALLY_URL}."})
    if _check_multiple_tally_instances() > 1:
        return jsonify({"ok": False, "error": MULTIPLE_TALLY_MESSAGE})

    def _parse_collection(text):
        root = ET.fromstring(_sanitize_tally_xml(text))
        nodes = root.findall(".//COLLECTION/STOCKITEM")
        samples = []
        for node in nodes[:3]:
            name = node.attrib.get("NAME", "").strip()
            if not name:
                name_node = node.find(".//NAME")
                name = name_node.text.strip() if (name_node is not None and name_node.text) else ""
            bal_node = node.find(".//CLOSINGBALANCE")
            qty = bal_node.text.strip() if (bal_node is not None and bal_node.text) else ""
            samples.append({"name": name, "qty": qty})
        return len(nodes), samples

    def _parse_summary(text):
        root = ET.fromstring(_sanitize_tally_xml(text))
        names = root.findall(".//DSPACCNAME")
        stocks = root.findall(".//DSPSTKINFO")
        samples = []
        for name_node, stock_node in list(zip(names, stocks))[:3]:
            display_node = name_node.find("DSPDISPNAME")
            qty_node = stock_node.find(".//DSPCLQTY")
            name = display_node.text.strip() if (display_node is not None and display_node.text) else ""
            qty = qty_node.text.strip() if (qty_node is not None and qty_node.text) else ""
            samples.append({"name": name, "qty": qty})
        return len(names), samples

    parsers = {"collection": _parse_collection, "summary": _parse_summary}

    results = []
    for label, kind, xml_req in _TALLY_PERF_REQUESTS:
        start = time.perf_counter()
        try:
            text = _post_tally_with_retry(xml_req)
            elapsed = time.perf_counter() - start
            if "<LINEERROR>" in text or "<RESPONSE>Error" in text or "Unknown Request" in text:
                results.append({"label": label, "time_seconds": round(elapsed, 2),
                                "status": f"Tally error: {text[:200]}", "row_count": None, "samples": []})
                continue
            try:
                row_count, samples = parsers[kind](text)
                results.append({"label": label, "time_seconds": round(elapsed, 2),
                                "status": "ok", "row_count": row_count, "samples": samples})
            except Exception as parse_exc:
                results.append({"label": label, "time_seconds": round(elapsed, 2),
                                "status": f"parse error: {parse_exc}", "row_count": None, "samples": []})
        except Exception as exc:
            elapsed = time.perf_counter() - start
            results.append({"label": label, "time_seconds": round(elapsed, 2),
                            "status": str(exc), "row_count": None, "samples": []})

    return jsonify({"ok": True, "results": results})


@app.route("/admin/system/env_summary")
@admin_required
@system_device_required
def system_env_summary():
    # Deliberately excluded from this summary and never sent to the
    # browser: FLASK_SECRET_KEY, SYSTEM_ACCESS_TOKEN.
    return jsonify({
        "TALLY_URL": Config.TALLY_URL,
        "DB_PATH": db.DB_PATH,
        "LOG_FILE": Config.LOG_FILE,
        "IMAGE_SCAN_ROOT": IMAGE_SCAN_ROOT,
        "SESSION_COOKIE_SECURE": Config.SESSION_COOKIE_SECURE,
        "FLASK_DEBUG": Config.DEBUG,
    })


DISK_USAGE_CACHE = {"timestamp": 0.0, "image_folder_size_mb": None}


def _get_image_folder_size_mb():
    now = time.time()
    if DISK_USAGE_CACHE["image_folder_size_mb"] is not None and now - DISK_USAGE_CACHE["timestamp"] < 60:
        return DISK_USAGE_CACHE["image_folder_size_mb"]

    total_bytes = 0
    for root, _dirs, files in os.walk(IMAGE_SCAN_ROOT):
        for filename in files:
            try:
                total_bytes += os.path.getsize(os.path.join(root, filename))
            except OSError:
                continue

    size_mb = round(total_bytes / (1024 * 1024), 2)
    DISK_USAGE_CACHE["timestamp"] = now
    DISK_USAGE_CACHE["image_folder_size_mb"] = size_mb
    return size_mb


@app.route("/admin/system/disk_usage")
@admin_required
@system_device_required
def system_disk_usage():
    db_size_mb = round(os.path.getsize(db.DB_PATH) / (1024 * 1024), 2) if os.path.exists(db.DB_PATH) else 0.0
    # On Render, BASE_DIR sits on the actual mounted persistent disk (a
    # fixed, metered, capped size -- 4GB at the time of writing), so total/
    # used here are real capacity-planning numbers, not a legacy assumption
    # about a full PC's hard drive. shutil.disk_usage() reads the real
    # filesystem regardless of host, so this needs no cloud/local branching.
    usage = shutil.disk_usage(BASE_DIR)
    return jsonify({
        "mappings_db_size_mb": db_size_mb,
        "image_folder_size_mb": _get_image_folder_size_mb(),
        "free_disk_space_gb": round(usage.free / (1024 ** 3), 2),
        "used_disk_space_gb": round(usage.used / (1024 ** 3), 2),
        "total_disk_space_gb": round(usage.total / (1024 ** 3), 2),
    })


def _format_uptime(seconds):
    seconds = int(seconds)
    days, remainder = divmod(seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, _ = divmod(remainder, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if days or hours:
        parts.append(f"{hours}h")
    parts.append(f"{minutes}m")
    return " ".join(parts)


@app.route("/admin/system/uptime")
@admin_required
@system_device_required
def system_uptime():
    elapsed = time.time() - START_TIME
    return jsonify({
        "uptime_seconds": round(elapsed, 1),
        "uptime_human": _format_uptime(elapsed),
    })


# ----------------------------
# System panel: category reorder + abbreviation override (Part 6, advanced
# controls tucked behind the same admin + device-pairing gate as every other
# System panel feature -- the everyday add/rename/delete flow lives instead
# in index.html's lightweight Category Settings panel, see Part 5).
# ----------------------------

@app.route("/admin/system/categories")
@admin_required
@system_device_required
def system_list_categories():
    return jsonify({"categories": db.get_all_categories()})


@app.route("/admin/system/categories/move", methods=["POST"])
@admin_required
@system_device_required
def system_move_category():
    payload = request.get_json(silent=True) or {}
    name = str(payload.get("name") or "").strip()
    direction = str(payload.get("direction") or "").strip().lower()

    if not db.category_exists(name):
        return jsonify({"error": f"category '{name}' does not exist"}), 404
    if direction not in ("up", "down"):
        return jsonify({"error": "direction must be 'up' or 'down'"}), 400

    try:
        moved = db.move_category(name, direction)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    return jsonify({"moved": moved, "categories": db.get_all_categories()})


@app.route("/admin/system/categories/abbreviation", methods=["POST"])
@admin_required
@system_device_required
def system_update_category_abbreviation():
    payload = request.get_json(silent=True) or {}
    name = str(payload.get("name") or "").strip()
    abbreviation = payload.get("abbreviation")

    if not db.category_exists(name):
        return jsonify({"error": f"category '{name}' does not exist"}), 404

    try:
        new_abbreviation = db.update_category_abbreviation(name, abbreviation)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    logger.info("Category '%s' abbreviation set to '%s' by user_id=%s", name, new_abbreviation, _current_user_id())

    # The burned share-image badge now uses the category's full NAME, not
    # the abbreviation (see _get_category_info_for_image()), so this
    # regeneration no longer changes the badge's visible text -- kept as-is
    # since it's harmless (same text re-burned) and this route is Category
    # Settings territory, out of scope for the badge-source fix above. Only
    # the on-thumbnail .category-ribbon (client-side) actually reflects an
    # abbreviation edit, and it updates instantly via refreshCategoryData()
    # with no server-side regeneration needed.
    affected_names = _stock_item_names_for_category(name)
    if affected_names:
        _regenerate_badges_for_stock_items(affected_names, category_name=name)

    return jsonify({"name": name, "abbreviation": new_abbreviation, "affected_count": len(affected_names)})


set_search_dependencies(
    get_car_models=lambda: list(CAR_GROUPS),
    get_car_folders=db.get_image_folders,
    get_stock_items_for_car_from_hierarchy=get_stock_items_for_training_from_hierarchy,
    get_stock_items_for_car=get_stock_items_for_training,
)


# ----------------------------
# Startup
# ----------------------------
if __name__ == "__main__":
    # Dual-file mode:
    # - main.xlsx/main.xls is manual and holds hierarchy
    # - item stock list.xls is auto-exported and holds quantities
    
    print("=" * 60)
    print("Tally Stock Viewer - Hierarchical Parser")
    print("=" * 60)
    
    main_file = get_main_file_path()
    if not os.path.exists(main_file):
        print(f"\nWARNING: Main file not found. Tried: {', '.join(MAIN_FILE_CANDIDATES)}")
        print("\nmain.xlsx/main.xls is required for parent-child hierarchy.")
        print("Auto-export updates only item stock list.xlsx (quantities).")
        print("Please manually export hierarchy once and save as data/main.xlsx")
    else:
        print(f"Using main hierarchy file: {main_file}")
        print("Starting background data load and image scan...")

    start_background_startup_tasks()
    
    print("\nStarting Flask server on http://localhost:5000")
    print("Press Ctrl+C to stop\n")
    app.run(debug=app.config["DEBUG"])
