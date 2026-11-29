"""
Foldreel Native Backend
FastAPI + SQLite + asyncio job engine that drives the bundled gallery-dl binary.

Single-file (mirrors Foldr). Sections:
  - Paths / logging / SQLite helpers
  - Schema + migrations + settings + per-site auth
  - Hermetic gallery-dl config generation  (--config-ignore + our own JSON)
  - argv builder + stdout parser + auth-error detection
  - JobManager (asyncio queue + concurrency gate + subprocess runner)
  - OAuth helper (drives `gallery-dl oauth:<site>`)
  - WebSocket manager
  - FastAPI routes
"""
import asyncio
import ctypes
import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
import traceback as _traceback
import ssl
import urllib.error
import urllib.request
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import logging
import uvicorn
from fastapi import APIRouter, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

import importer as _importer

# ── Paths ─────────────────────────────────────────────────────────────────────
def _default_data_dir() -> Path:
    env = os.environ.get("FOLDREEL_DATA")
    if env:
        return Path(env)
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "Foldreel"
    return Path.home() / ".foldreel"

BASE_DIR = _default_data_dir()
BASE_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = BASE_DIR / "foldreel.db"
LOG_DIR = BASE_DIR / "logs"
JOB_LOG_DIR = LOG_DIR / "jobs"
JOB_LOG_DIR.mkdir(parents=True, exist_ok=True)
ARCHIVE_PATH = BASE_DIR / "archive.sqlite"
YTDLP_ARCHIVE_PATH = BASE_DIR / "ytdlp-archive.txt"   # yt-dlp's own record of what it has already saved
CONFIG_PATH = BASE_DIR / "gallery-dl.json"
CACHE_PATH = BASE_DIR / "gallery-dl-cache.sqlite3"   # gallery-dl's token/cursor cache
TOOLS_DIR = BASE_DIR / "tools"
THUMBS_DIR = BASE_DIR / "thumbs"                     # generated video frame cache
AVATARS_DIR = BASE_DIR / "avatars"                   # a watched creator's profile picture, one file per watch
COOKIES_DIR = BASE_DIR / "cookies"                   # drop cookies.txt exports here
COOKIES_MERGED = BASE_DIR / "cookies-merged.txt"     # generated: all of the above, deduped
COOKIES_DIR.mkdir(parents=True, exist_ok=True)
TOOLS_DIR.mkdir(parents=True, exist_ok=True)
THUMBS_DIR.mkdir(parents=True, exist_ok=True)

PORT = int(os.environ.get("FOLDREEL_PORT", "8767"))

# The Electron shell's `bin/` folder, bundled straight into the installer
# (gallery-dl, ffmpeg, ffprobe, yt-dlp, aria2c all ship there - see
# package.json's win.extraResources) so a fresh install never needs to
# download anything to run its first job.
BUNDLED_BIN_DIR = Path(os.environ.get("FOLDREEL_BUNDLED_BIN")) if os.environ.get("FOLDREEL_BUNDLED_BIN") else None
_EXE = ".exe" if os.name == "nt" else ""
CURRENT_OS = "windows" if os.name == "nt" else ("macos" if platform.system() == "Darwin" else "linux")

# Keep console-subsystem children (gallery-dl.exe, ffmpeg, taskkill, ...) from
# flashing a command window when the packaged GUI backend has no console itself.
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
# Work done for the person's convenience (thumbnails, frames, playable copies, edits, checks) runs below normal
# priority and with a limited number of threads, so Foldreel never makes the computer feel slow.
BG_FLAGS = CREATE_NO_WINDOW | (0x00004000 if os.name == "nt" else 0)  # BELOW_NORMAL_PRIORITY_CLASS
_FF_THREADS = str(max(2, min(6, (os.cpu_count() or 4) // 2)))
_ff_light = threading.Semaphore(2)  # thumbnails, filmstrips and waveforms: two at a time, never a flood


def tool_path(name: str) -> Optional[str]:
    """Resolution order: a copy the user dropped in tools/ themselves (lets
    someone override the bundled build without waiting for an app update),
    then the copy bundled into the installer."""
    p = TOOLS_DIR / f"{name}{_EXE}"
    if p.exists():
        return str(p)
    if BUNDLED_BIN_DIR:
        p = BUNDLED_BIN_DIR / f"{name}{_EXE}"
        if p.exists():
            return str(p)
    return None


def tool_is_bundled(name: str) -> bool:
    """True when `name` resolves to the installer's own bundled copy rather
    than something the user downloaded or overrode - bundled tools ship with
    the app itself, so there's nothing to check online or update in place."""
    if (TOOLS_DIR / f"{name}{_EXE}").exists():
        return False
    return bool(BUNDLED_BIN_DIR and (BUNDLED_BIN_DIR / f"{name}{_EXE}").exists())


def gdl_bin() -> str:
    return (
        tool_path("gallery-dl")
        or shutil.which("gallery-dl")
        or shutil.which("gallery-dl.exe")
        or "gallery-dl"
    )


def ytdlp_bin() -> str:
    return (
        tool_path("yt-dlp")
        or shutil.which("yt-dlp")
        or shutil.which("yt-dlp.exe")
        or "yt-dlp"
    )


def aria2c_bin() -> Optional[str]:
    """None (not just a fallback name) when absent, since callers use this to
    decide whether to hand yt-dlp off to aria2c at all."""
    return tool_path("aria2c") or shutil.which("aria2c") or shutil.which("aria2c.exe")


def sub_env() -> dict:
    """Env for gallery-dl subprocesses: tools/ on PATH so a downloaded
    ffmpeg / yt-dlp is found without extra config."""
    env = dict(os.environ)
    env["PATH"] = str(TOOLS_DIR) + os.pathsep + env.get("PATH", "")
    return env


# Where downloads land by default. Electron passes the real Downloads path via
# FOLDREEL_DEFAULT_OUTPUT; the fallback is used only for a bare `python server.py`.
DEFAULT_OUTPUT_DIR = (
    os.environ.get("FOLDREEL_DEFAULT_OUTPUT")
    or str(Path.home() / "Downloads" / "Foldreel")
)
APP_VERSION = "1.2.2"                                # single source at runtime
# Set by the Electron shell when running as the Microsoft Store package. A Store app is
# updated by the Store, and must not download and run replacement executables itself.
IS_STORE = os.environ.get("FOLDREEL_STORE") == "1"


def _abs_output(p: Optional[str]) -> str:
    """An absolute download root. A blank or relative setting must never make
    gallery-dl write into the process's working directory (the user's home
    folder when launched from the Start menu)."""
    p = (p or "").strip()
    try:
        path = Path(p).expanduser() if p else Path(DEFAULT_OUTPUT_DIR)
        if not path.is_absolute():
            path = Path(DEFAULT_OUTPUT_DIR)
        return str(path)
    except Exception:
        return DEFAULT_OUTPUT_DIR

# Browsers gallery-dl can read cookies from. "operagx" is synthetic; we map it
# to opera + the Opera GX profile path in build_gdl_config().
COOKIE_BROWSERS = [
    "firefox", "librewolf", "zen", "floorp",
    "chrome", "chromium", "edge", "brave", "opera", "operagx", "vivaldi", "thorium",
    "safari",
]


def _operagx_profile() -> str:
    root = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return str(Path(root) / "Opera Software" / "Opera GX Stable")


def cookies_spec_for_browser(name: str):
    """Return the gallery-dl `cookies` value (a list) for a browser choice."""
    if name == "operagx":
        return ["opera", _operagx_profile()]
    return [name]


# ── Cookie folder (drop any number of cookies.txt exports in one place) ───────
def _cookie_txt_files() -> list:
    try:
        return sorted(
            p for p in COOKIES_DIR.iterdir()
            if p.is_file() and p.suffix.lower() in (".txt", ".cookies")
        )
    except Exception:
        return []


def _cookie_lines(text: str):
    """Yield (domain, cookie_line) for each real cookie row in a cookies.txt.
    Handles the `#HttpOnly_` prefix (which is where sessionid usually lives) and
    tolerates space- or tab-separated columns."""
    for raw in text.splitlines():
        line = raw.rstrip("\r\n")
        s = line.strip()
        if not s:
            continue
        if s.startswith("#"):
            if not s.startswith("#HttpOnly_"):
                continue
            line = line.replace("#HttpOnly_", "", 1)
            s = line.strip()
        parts = s.split("\t")
        if len(parts) < 7:
            parts = s.split()
        if len(parts) < 7 or not parts[0]:
            continue
        yield parts[0].lstrip("."), "\t".join(parts[:7])


def _parse_netscape_domains(path) -> set:
    try:
        txt = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return set()
    return {dom for dom, _ in _cookie_lines(txt)}


def scan_cookie_folder() -> list:
    """[{file, name, domains:[...], lines:int}] for every cookies.txt in the folder."""
    out = []
    for p in _cookie_txt_files():
        try:
            rows = list(_cookie_lines(p.read_text(encoding="utf-8", errors="replace")))
        except Exception:
            rows = []
        out.append({
            "file": str(p), "name": p.name,
            "domains": sorted({d for d, _ in rows}), "lines": len(rows),
        })
    return out


def merge_cookie_folder() -> Optional[str]:
    """Concatenate every cookies.txt in the folder into one deduped, normalised
    file that gallery-dl can load as `extractor.cookies`. Returns its path."""
    files = _cookie_txt_files()
    if not files:
        try:
            with _config_lock:
                COOKIES_MERGED.unlink(missing_ok=True)
        except Exception:
            pass
        return None
    seen = {}                       # (domain, path, name) -> normalised line, last wins
    for p in files:
        try:
            for _dom, norm in _cookie_lines(p.read_text(encoding="utf-8", errors="replace")):
                cols = norm.split("\t")
                seen[(cols[0], cols[2], cols[5])] = norm
        except Exception:
            continue
    if not seen:
        return None
    body = "# Netscape HTTP Cookie File\n# merged by Foldreel\n" + "\n".join(seen.values()) + "\n"
    try:
        with _config_lock:
            COOKIES_MERGED.write_text(body, encoding="utf-8")
        return str(COOKIES_MERGED)
    except Exception:
        return None


def _folder_domains() -> set:
    """Every domain covered by any cookies.txt currently in the folder."""
    out: set = set()
    for f in scan_cookie_folder():
        out.update(f.get("domains") or [])
    return out


# Cookie-tier sites → the domain(s) a cookies.txt would carry for them.
SITE_DOMAINS = {
    "instagram": ("instagram.com",),
    "twitter": ("twitter.com", "x.com"),
    "tiktok": ("tiktok.com",),
    "patreon": ("patreon.com",),
    "fanbox": ("fanbox.cc",),
    "fantia": ("fantia.jp",),
}


def _site_in_folder(site: str, domains: set) -> bool:
    for c in SITE_DOMAINS.get(site, ()):  # tolerate sub/parent domain matches
        if any(d == c or d.endswith("." + c) or c.endswith("." + d) for d in domains):
            return True
    return False


# gallery-dl OAuth helper subcategories (drive `gallery-dl oauth:<x>`)
OAUTH_SITES = {"reddit", "deviantart", "flickr", "tumblr", "smugmug", "mastodon"}

# ── Logging ───────────────────────────────────────────────────────────────────
_LOG_FMT = "%(asctime)s %(levelname)-8s %(message)s"
_LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"
logging.basicConfig(level=logging.INFO, format=_LOG_FMT, datefmt=_LOG_DATEFMT)
log = logging.getLogger("foldreel")
_fh = RotatingFileHandler(str(LOG_DIR / "foldreel.log"), maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
_fh.setFormatter(logging.Formatter(_LOG_FMT, datefmt=_LOG_DATEFMT))
log.addHandler(_fh)

# ── SQLite ────────────────────────────────────────────────────────────────────
_db_lock = threading.Lock()

# Guards writes to CONFIG_PATH/COOKIES_MERGED, which get touched both from sync
# route handlers (run in Starlette's threadpool) and from JobManager._run (on
# the asyncio event-loop thread) - without this, two concurrent writers can
# interleave and hand a just-dispatched gallery-dl subprocess a torn or stale
# config file.
_config_lock = threading.Lock()


def _conn():
    c = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    return c


def db_one(sql, p=()):
    with _db_lock:
        c = _conn()
        try:
            r = c.execute(sql, p).fetchone()
            return dict(r) if r else None
        finally:
            c.close()


def db_all(sql, p=()):
    with _db_lock:
        c = _conn()
        try:
            return [dict(r) for r in c.execute(sql, p).fetchall()]
        finally:
            c.close()


def db_run(sql, p=()):
    with _db_lock:
        c = _conn()
        try:
            c.execute(sql, p)
            c.commit()
        except sqlite3.Error as e:
            log.error("db_run failed: %s\nSQL: %s\n%s", e, sql.strip(), _traceback.format_exc().rstrip())
            raise
        finally:
            c.close()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── Schema ────────────────────────────────────────────────────────────────────
def init_db():
    with _db_lock:
        c = _conn()
        c.executescript(
            """
CREATE TABLE IF NOT EXISTS settings (
    id                TEXT PRIMARY KEY,
    output_dir        TEXT DEFAULT '',
    filename_format   TEXT DEFAULT '',
    folder_structure  TEXT DEFAULT 'site_user',
    folder_custom     TEXT DEFAULT '',
    default_range     TEXT DEFAULT '',
    max_concurrent    INTEGER DEFAULT 2,
    rate_limit        TEXT DEFAULT '',
    proxy             TEXT DEFAULT '',
    sleep_request     REAL DEFAULT 0,
    retries           INTEGER DEFAULT 4,
    skip_existing     INTEGER DEFAULT 1,
    write_metadata    INTEGER DEFAULT 0,
    default_photo_format TEXT DEFAULT 'keep',
    default_video_format TEXT DEFAULT 'keep',
    notifications_enabled INTEGER DEFAULT 1,
    cookies_mode      TEXT DEFAULT 'browser',
    cookies_browser   TEXT DEFAULT 'firefox',
    cookies_file      TEXT DEFAULT '',
    theme             TEXT DEFAULT 'system',
    language          TEXT DEFAULT 'en',
    autostart         INTEGER DEFAULT 0,
    updated_at        TEXT
);

CREATE TABLE IF NOT EXISTS jobs (
    id             TEXT PRIMARY KEY,
    url            TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'queued',
    title          TEXT DEFAULT '',
    dest_dir       TEXT DEFAULT '',
    options_json   TEXT DEFAULT '{}',
    command        TEXT DEFAULT '',
    hint           TEXT DEFAULT '',
    files_ok       INTEGER DEFAULT 0,
    files_skipped  INTEGER DEFAULT 0,
    files_error    INTEGER DEFAULT 0,
    files_json     TEXT DEFAULT '[]',
    total          INTEGER DEFAULT 0,
    current_file   TEXT DEFAULT '',
    error_text     TEXT DEFAULT '',
    log_path       TEXT DEFAULT '',
    return_code    INTEGER,
    created_at     TEXT,
    started_at     TEXT,
    finished_at    TEXT
);

CREATE TABLE IF NOT EXISTS site_auth (
    site            TEXT PRIMARY KEY,
    cookies_mode    TEXT DEFAULT 'global',
    cookies_browser TEXT DEFAULT '',
    cookies_file    TEXT DEFAULT '',
    username        TEXT DEFAULT '',
    password        TEXT DEFAULT '',
    token_json      TEXT DEFAULT '{}',
    instance        TEXT DEFAULT '',
    updated_at      TEXT
);

CREATE TABLE IF NOT EXISTS conversions (
    id           TEXT PRIMARY KEY,
    src_path     TEXT NOT NULL,
    src_name     TEXT DEFAULT '',
    src_size     INTEGER DEFAULT 0,
    kind         TEXT NOT NULL,
    target       TEXT NOT NULL,
    quality      TEXT DEFAULT 'high',
    options_json TEXT DEFAULT '{}',
    status       TEXT NOT NULL DEFAULT 'queued',
    dest_path    TEXT DEFAULT '',
    dest_size    INTEGER DEFAULT 0,
    error_text   TEXT DEFAULT '',
    created_at   TEXT,
    finished_at  TEXT
);

CREATE TABLE IF NOT EXISTS watches (
    id              TEXT PRIMARY KEY,
    url             TEXT NOT NULL,
    options_json    TEXT DEFAULT '{}',
    interval_min    INTEGER DEFAULT 60,
    enabled         INTEGER DEFAULT 1,
    last_checked_at TEXT DEFAULT '',
    last_found      INTEGER DEFAULT -1,
    last_status     TEXT DEFAULT '',
    last_job_id     TEXT DEFAULT '',
    created_at      TEXT
);

CREATE TABLE IF NOT EXISTS organize_log (
    id            TEXT PRIMARY KEY,
    original_path TEXT, original_name TEXT,
    new_path      TEXT, new_name TEXT,
    rule_id       TEXT, rule_name TEXT,
    content_hash  TEXT,
    organized_at  TEXT,
    undone        INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS lib_files (
    path     TEXT PRIMARY KEY,
    folder   TEXT NOT NULL DEFAULT '',
    name     TEXT NOT NULL,
    ext      TEXT DEFAULT '',
    kind     TEXT NOT NULL,
    size     INTEGER DEFAULT 0,
    mtime    REAL DEFAULT 0,
    name_key TEXT DEFAULT '',
    hay      TEXT DEFAULT '',
    site     TEXT DEFAULT '',
    creator  TEXT DEFAULT '',
    series   TEXT DEFAULT '',
    meta_src TEXT DEFAULT '',
    qhash    TEXT DEFAULT '',
    fhash    TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS lib_dirs  (rel TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS lib_checks (path TEXT PRIMARY KEY, size INTEGER DEFAULT 0, mtime REAL DEFAULT 0, deep INTEGER DEFAULT 0, ok INTEGER DEFAULT 1, reason TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS lib_favs  (path TEXT PRIMARY KEY, added_at TEXT);
CREATE TABLE IF NOT EXISTS lib_tags  (path TEXT NOT NULL, tag TEXT NOT NULL COLLATE NOCASE, PRIMARY KEY (path, tag));
CREATE TABLE IF NOT EXISTS lib_meta  (path TEXT PRIMARY KEY, site TEXT DEFAULT '', creator TEXT DEFAULT '', series TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS idx_lib_folder ON lib_files(folder);
CREATE INDEX IF NOT EXISTS idx_lib_mtime  ON lib_files(mtime);
CREATE INDEX IF NOT EXISTS idx_lib_size   ON lib_files(size);
CREATE INDEX IF NOT EXISTS idx_lib_tags   ON lib_tags(tag);

CREATE INDEX IF NOT EXISTS idx_jobs_status  ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_created ON jobs(created_at);
CREATE INDEX IF NOT EXISTS idx_watches_enabled ON watches(enabled);
CREATE INDEX IF NOT EXISTS idx_organize_log_organized ON organize_log(organized_at);
"""
        )
        c.commit()
        # Defensive migrations for installs created before a column existed.
        for table, col, ddl in [
            ("settings", "folder_structure", "TEXT DEFAULT 'site_user'"),
            ("settings", "folder_custom", "TEXT DEFAULT ''"),
            ("settings", "proxy", "TEXT DEFAULT ''"),
            ("settings", "default_range", "TEXT DEFAULT ''"),
            ("settings", "notifications_enabled", "INTEGER DEFAULT 1"),
            ("settings", "extension_secret", "TEXT DEFAULT ''"),
            ("settings", "extension_last_used", "TEXT DEFAULT ''"),
            ("settings", "extension_seen_at", "TEXT DEFAULT ''"),
            ("settings", "extension_version", "TEXT DEFAULT ''"),
            ("settings", "extension_link_until", "TEXT DEFAULT ''"),
            ("settings", "gdl_overrides", "TEXT DEFAULT '{}'"),
            ("settings", "presets", "TEXT DEFAULT '[]'"),
            ("settings", "default_photo_format", "TEXT DEFAULT 'keep'"),
            ("settings", "default_video_format", "TEXT DEFAULT 'keep'"),
            ("settings", "delete_mode", "TEXT DEFAULT 'recycle'"),
            ("settings", "tiktok_impersonate", "INTEGER DEFAULT 0"),
            ("jobs", "hint", "TEXT DEFAULT ''"),
            ("jobs", "files_json", "TEXT DEFAULT '[]'"),
            ("jobs", "skipped_json", "TEXT DEFAULT '[]'"),
            ("jobs", "watch_id", "TEXT DEFAULT ''"),
            ("conversions", "options_json", "TEXT DEFAULT '{}'"),
            ("lib_checks", "ver", "INTEGER DEFAULT 0"),
        ]:
            try:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
                c.commit()
            except sqlite3.OperationalError:
                pass
        row = c.execute("SELECT id FROM settings WHERE id='singleton'").fetchone()
        if not row:
            c.execute(
                "INSERT INTO settings (id, output_dir, updated_at) VALUES ('singleton', ?, ?)",
                (DEFAULT_OUTPUT_DIR, _now()),
            )
            c.commit()
        c.close()

    for j in db_all("SELECT id FROM jobs WHERE status IN ('running','queued')"):
        db_run(
            "UPDATE jobs SET status='error', error_text=?, finished_at=? WHERE id=?",
            ("Interrupted: backend restarted before this job finished.", _now(), j["id"]),
        )
    write_gdl_config()


def get_settings() -> dict:
    s = db_one("SELECT * FROM settings WHERE id='singleton'")
    if not s:
        init_db()
        s = db_one("SELECT * FROM settings WHERE id='singleton'")
    if not s.get("output_dir"):
        s["output_dir"] = DEFAULT_OUTPUT_DIR
    return s


def get_sites() -> List[dict]:
    return db_all("SELECT * FROM site_auth ORDER BY site")


# ── Hermetic gallery-dl config ───────────────────────────────────────────────
# gallery-dl's own metadata never includes a "type" (Photos/Videos/GIFs/Audio)
# field - no extractor produces one - so a plain {type} in a custom
# folder/filename template would just render as literal unresolved text.
# gallery-dl's directory/filename entries can also be a raw Python
# expression instead of a {field}-style string, flagged with a "\fE " prefix
# (see gallery_dl.formatter.parse/ExpressionFormatter) - evaluated per file,
# with that file's own metadata (extension, category, ...) available as bare
# names. That runs at the same time normal {category}-style fields resolve,
# unlike a postprocessor hook (tried first; too late - path segments are
# already built by the time any hook fires, verified live). Swapping a bare
# "{type}" path segment for this expression is what makes {type} insertable
# from the token menu and actually work like any other token.
_TYPE_EXPR = (
    "\fE 'Videos' if extension.lower() in "
    "('mp4','mov','webm','mkv','avi','m4v','flv','wmv','mpg','mpeg','3gp','ogv','vob') "
    "else 'GIFs' if extension.lower() == 'gif' "
    "else 'Audio' if extension.lower() in ('mp3','wav','flac','m4a','aac','ogg','wma') "
    "else 'Photos'"
)


# Per-extractor sleep-request floors for sites known to rate-limit on request
# pacing specifically, regardless of the user's global sleep_request setting
# (which defaults to - and is completely reasonable at - 0 for every other
# site). Add an entry here rather than hand-writing a new carve-out in
# build_gdl_config() if another site turns out to need the same treatment.
_MIN_SLEEP_REQUEST = {"instagram": 2.0}


def build_gdl_config(settings: dict, sites: List[dict]) -> dict:
    ex: Dict = {"base-directory": _abs_output(settings.get("output_dir"))}

    # gallery-dl's bundled "ytdl:" extractor (used both explicitly via the
    # Dashboard's "Video (yt-dlp)" mode and automatically as a fallback when
    # no real extractor matches a URL at all) already defaults to allowing
    # yt-dlp's own generic HLS/DASH-sniffing extractor - this just makes that
    # explicit instead of relying on gallery-dl's own default not changing.
    # Live-verified: the frozen gallery-dl.exe bundles yt_dlp internally, so
    # `ytdl:<url>` works with no extra install.
    ex["ytdl"] = {"generic": True}

    if int(settings.get("skip_existing", 1)):
        ex["archive"] = str(ARCHIVE_PATH)
    else:
        # Turning this off only disabled Foldreel's own archive above - gallery-dl
        # has its own separate, always-on-by-default "skip if a file with
        # this name already exists on disk" check, independent of any
        # archive. Left alone, that still silently skips files even with
        # this setting off, which is exactly backwards from what "off" means
        # to the user (a real re-download).
        ex["skip"] = False
    if settings.get("filename_format"):
        ex["filename"] = settings["filename_format"]

    fs = settings.get("folder_structure", "site_user")
    if fs == "site":
        ex["directory"] = ["{category}"]
    elif fs == "flat":
        ex["directory"] = []
    elif fs == "custom" and settings.get("folder_custom"):
        parts = [p for p in re.split(r"[\\/]+", settings["folder_custom"]) if p.strip()]
        # {type} isn't a real gallery-dl field - swap it for the expression
        # segment above so it actually resolves instead of rendering as
        # literal text. Only a lone "{type}" segment qualifies: mixing it
        # into a bigger segment ({type}_{category}) would need string
        # concatenation the expression above doesn't attempt.
        ex["directory"] = [_TYPE_EXPR if p == "{type}" else p for p in parts]
    # "site_user" → leave unset so each extractor keeps its own layout.

    global_sleep = float(settings.get("sleep_request", 0) or 0)
    if global_sleep > 0:
        ex["sleep-request"] = global_sleep
    if int(settings.get("retries", 4)) != 4:
        ex["retries"] = int(settings.get("retries", 4))
    if settings.get("proxy"):
        ex["proxy"] = settings["proxy"].strip()

    # One cookie model: the selected browser is the base for every site; an
    # uploaded cookies.txt (merged folder) overrides it for the sites it covers.
    merged_folder = merge_cookie_folder()
    browser = (settings.get("cookies_browser") or "").strip().lower()
    if browser and browser != "none":
        ex["cookies"] = cookies_spec_for_browser(browser)
    elif merged_folder:
        ex["cookies"] = merged_folder
    folder_domains = _folder_domains() if merged_folder else set()

    for s in sites:
        node: Dict = {}
        mode = s.get("cookies_mode") or "auto"
        covered = bool(merged_folder) and _site_in_folder(s["site"], folder_domains)
        if mode == "folder" or (mode in ("auto", "global") and covered):
            if merged_folder:
                node["cookies"] = merged_folder
        elif mode == "browser" and s.get("cookies_browser"):
            node["cookies"] = cookies_spec_for_browser(s["cookies_browser"])
        elif mode == "file" and s.get("cookies_file"):
            node["cookies"] = s["cookies_file"]
        elif mode == "none":
            node["cookies"] = None
        # auto + not covered → inherit the global browser cookies.
        if s.get("username"):
            node["username"] = s["username"]
        if s.get("password"):
            node["password"] = s["password"]
        try:
            tok = json.loads(s.get("token_json") or "{}")
        except Exception:
            tok = {}
        for k, v in tok.items():
            if v:
                node[k] = v
        if not node:
            continue
        if s["site"] == "mastodon" and s.get("instance"):
            ex.setdefault("mastodon", {})[s["instance"]] = node
        else:
            ex[s["site"]] = node

    # Some sites rate-limit by request pacing, not just login state - even a
    # fully cookie-authenticated session gets flagged after a burst of
    # back-to-back requests. A global sleep-request of 0 is a completely
    # reasonable default for every other site, so rather than raising it
    # everywhere, floor it per extractor here - after the per-site loop
    # above (not before: that loop replaces ex[site] wholesale whenever the
    # user has cookies/login configured for it, which would otherwise wipe
    # out a floor set earlier, silently, for exactly the logged-in case this
    # exists to protect).
    for site, floor in _MIN_SLEEP_REQUEST.items():
        ex.setdefault(site, {})["sleep-request"] = max(global_sleep, floor)

    # Keep gallery-dl's own cache (OAuth tokens, pagination cursors) inside the
    # Foldreel data folder instead of %APPDATA%\gallery-dl\.
    return {"extractor": ex, "cache": {"file": str(CACHE_PATH)}}


def _deep_merge(base: dict, override: dict) -> dict:
    """Recursively layer `override` on top of `base`. A dict key present on
    both sides merges field-by-field (so a custom filter on one extractor
    doesn't wipe out the username/cookies Foldreel's own Settings generated for
    it); anything else the override provides simply wins."""
    result = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = v
    return result


def get_gdl_overrides() -> dict:
    try:
        raw = get_settings().get("gdl_overrides") or "{}"
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def write_gdl_config() -> dict:
    """Returns the config it wrote (base + global overrides), so a caller
    that also needs to layer a preset on top (write_job_config below) isn't
    forced to recompute the exact same thing a moment later."""
    cfg = {}
    try:
        cfg = build_gdl_config(get_settings(), get_sites())
        cfg = _deep_merge(cfg, get_gdl_overrides())
        with _config_lock:
            CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    except Exception as e:
        log.error("could not write gallery-dl config: %s", e)
    return cfg


# ── Presets ──────────────────────────────────────────────────────────────────
# Named, per-job option bundles (e.g. "Twitter - images only") - opt-in on the
# Dashboard, unlike gdl_overrides above which is one always-on global layer.
# Same deep-merge machinery, just applied on top only for the one job that
# asked for it, via a per-job config file instead of the shared CONFIG_PATH.
def get_presets() -> list:
    try:
        raw = get_settings().get("presets") or "[]"
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []


def get_preset(preset_id: str) -> Optional[dict]:
    for p in get_presets():
        if p.get("id") == preset_id:
            return p
    return None


def save_presets(presets: list):
    db_run("UPDATE settings SET presets=? WHERE id='singleton'", (json.dumps(presets),))


def write_job_config(job_id: str, preset_overrides: dict, base_cfg: Optional[dict] = None) -> Path:
    """A one-off config file for a single job: the same base config +
    global overrides every job gets, plus this job's chosen preset layered
    on top. Pass `base_cfg` when the caller already has one (e.g. from
    write_gdl_config(), called moments earlier in the same request) to
    avoid rebuilding it from scratch. Left on disk alongside the job's log;
    cleaned up wherever the log is."""
    cfg = base_cfg if base_cfg is not None else _deep_merge(
        build_gdl_config(get_settings(), get_sites()), get_gdl_overrides())
    cfg = _deep_merge(cfg, preset_overrides)
    path = JOB_LOG_DIR / f"{job_id}.gdl_config.json"
    path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return path


def resolve_preset_config(options: dict, temp_id: str, base_cfg: Optional[dict] = None) -> Optional[Path]:
    """Looks up options['preset_id'] and, if it names a real preset, writes
    a one-off config file for it and returns its path - shared by real job
    runs and Preview, so a preview and the job it's previewing agree on
    what will actually be downloaded."""
    preset_id = (options or {}).get("preset_id")
    if not preset_id:
        return None
    preset = get_preset(preset_id)
    if not preset:
        return None
    try:
        return write_job_config(temp_id, json.loads(preset.get("overrides") or "{}"), base_cfg=base_cfg)
    except Exception as e:
        log.error("could not write per-job config for preset %s: %s", preset_id, e)
        return None


# ── argv + parsing ───────────────────────────────────────────────────────────
def _norm_range(v: str) -> str:
    """A bare number N means 'the latest N' → '1-N'. Anything else passes through."""
    v = (v or "").strip()
    return f"1-{v}" if re.fullmatch(r"\d+", v) else v


def _normalize_url(url: str) -> str:
    """Strip a single trailing slash from the path, not a bare domain and not
    a query string or fragment that merely happens to end in "/" (a stray
    string match here would silently truncate something like
    "?next=/foo/" down to "?next=/foo"). Some extractors (Instagram's
    gallery-dl one included, even fully up to date) build a next-page/tab
    request by appending straight onto whatever URL they were given - a URL
    whose path already ends in "/" becomes ".../caeshymiaw//" there, which
    404s. "https://example.com/" (bare domain, no path) is left alone since
    there's nothing to strip."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return url
    if len(parts.path) > 1 and parts.path.endswith("/"):
        parts = parts._replace(path=parts.path[:-1])
        return urllib.parse.urlunsplit(parts)
    return url


def build_argv(url: str, settings: dict, options: Optional[dict] = None,
               simulate: bool = False, config_path: Optional[Path] = None) -> List[str]:
    url = _normalize_url(url)
    options = options or {}
    argv = [gdl_bin(), "--config", str(config_path or CONFIG_PATH), "--config-ignore", "--no-colors"]
    if settings.get("rate_limit"):
        argv += ["-r", str(settings["rate_limit"])]
    if options.get("range"):
        argv += ["--range", _norm_range(str(options["range"]))]
    if options.get("no_archive"):
        # ignore the download archive for this run, re-checks the filesystem
        # instead, so deleted files get pulled again
        argv += ["-o", "archive="]
    if not simulate:
        # Always on (not gated by the user's own write_metadata setting):
        # this is also how the GIF-conversion pass below knows which
        # downloaded videos are actually Twitter/X "GIFs" (type ==
        # "animated_gif" in the sidecar JSON). The sidecar itself is deleted
        # afterward unless the user's own setting wants it kept.
        argv += ["--write-metadata"]
    if simulate:
        argv.append("--simulate")
    argv.append(url)
    return argv


_LOG_LINE = re.compile(r"^\[[\w.\-]+\]\[(\w+)\]\s*(.*)$")
_PROGRESS = re.compile(r"^\s*\d+(\.\d+)?\s*[KMG]?i?B(/s)?\b")
_AUTH_ERR = re.compile(
    r"login|log ?in required|authenticat|authoriz|\b401\b|\b403\b|forbidden|"
    r"no (?:valid )?cookies|cookies.*(?:expired|invalid)|session|private|"
    r"account.*required|subscribe|not logged in|browser cookies instead|"
    r"redirect to .*/(?:accounts/)?login|unable to find .{0,40}cookies database|"
    r"failed to load .{0,30}cookies|does not support profiles",
    re.I,
)

# Site is throttling this IP. Retrying quickly makes it worse; the UI shows a
# cooldown instead of an active Retry button.
_RATE_LIMIT = re.compile(
    r"\b429\b|too many requests|rate limit|rate-limit|ratelimit|"
    r"redirect to home page|temporarily blocked|try again later|"
    r"request was throttled|please wait",
    re.I,
)

# TikTok's bot protection answers the downloader with 403 (or a missing profile id) even for public pages,
# on and off. It is not a login problem, so the hint must not send people off to set up cookies.
_BLOCKED_BY_SITE = re.compile(
    r"http error 403|403: forbidden|unable to extract secondary user id|attempting impersonation", re.I)

# gallery-dl can't open a Chromium cookie DB while that browser is running
# (exclusive file lock). Distinct from a plain auth failure; the fix is
# different (close the browser / use Firefox / cookies.txt).
_COOKIE_LOCKED = re.compile(
    r"cookies:.*(?:\[errno 13\]|permission denied|winerror 32|being used by another process)",
    re.I,
)

# gallery-dl has no extractor at all for this URL (its own literal message,
# see gallery_dl/__init__.py's log.error("Unsupported URL '%s'", url)) - a
# site/page outside its ~300 built-in extractors, not an auth or rate-limit
# problem. Worth an automatic retry through its bundled "ytdl:" extractor
# (yt-dlp as a library, live-verified above in build_gdl_config) before
# giving up: yt-dlp recognizes ~1800 sites plus a generic HLS/DASH-manifest
# sniffer for pages none of those cover either.
_NO_EXTRACTOR = re.compile(r"unsupported url", re.I)

# Sites where an anonymous request routinely fails with a non-obvious message
# (e.g. Instagram → "NotFoundError"). If a job for one of these errors and no
# per-site auth is configured, we still surface the "needs login" hint.
_COOKIE_HOSTS = {
    "instagram.com": "instagram", "www.instagram.com": "instagram",
    "twitter.com": "twitter", "x.com": "twitter", "mobile.twitter.com": "twitter",
    "patreon.com": "patreon", "www.patreon.com": "patreon",
    "fanbox.cc": "fanbox", "fantia.jp": "fantia",
}


def _site_for_url(url: str) -> Optional[str]:
    m = re.match(r"https?://([^/]+)", url or "", re.I)
    if not m:
        return None
    host = m.group(1).lower().split(":")[0]
    return _COOKIE_HOSTS.get(host) or _COOKIE_HOSTS.get(host.lstrip("www."))


# gallery-dl has no YouTube extractor at all; YouTube URLs get routed to a
# fully separate yt-dlp subprocess path (JobManager._run_ytdlp) instead.
_YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}


def _is_youtube_url(url: str) -> bool:
    m = re.match(r"https?://([^/]+)", url or "", re.I)
    if not m:
        return False
    host = m.group(1).lower().split(":")[0]
    return host in _YOUTUBE_HOSTS or host.endswith(".youtube.com")


def classify_line(raw: str) -> tuple:
    line = raw.rstrip("\r\n").strip()
    if not line:
        return ("noise", "")
    if line.startswith("# "):
        return ("skip", line[2:].strip())
    m = _LOG_LINE.match(line)
    if m:
        level = m.group(1).lower()
        if level == "error":
            return ("error", m.group(2) or line)
        if level == "warning":
            return ("warning", m.group(2) or line)
        return ("info", m.group(2) or line)
    if line.startswith("[") or _PROGRESS.match(line):
        return ("noise", line)
    if ("/" in line or "\\" in line) or re.search(r"\.\w{1,5}$", line):
        return ("file", line)
    return ("noise", line)


# ── yt-dlp (YouTube) ─────────────────────────────────────────────────────────
# A separate argv builder and line classifier: yt-dlp's flags and stdout format
# are unrelated to gallery-dl's. Verified against the actual bundled yt-dlp
# (2026.08.19): modern YouTube rarely has a single combined audio+video
# format, so quality selection always goes through the adaptive
# "video+audio, then merge" path (bv*+ba), not a single "best[height<=N]".
# -O "after_move:..." was tested and found to silently suppress
# --progress-template's download output entirely; --print-to-file does not
# have that conflict, so the final path is read from a side file instead.
_YTDLP_QUALITY_HEIGHT = {"1080": 1080, "720": 720, "480": 480, "360": 360}


def build_ytdlp_argv(url: str, settings: dict, options: Optional[dict], print_to_path: str) -> List[str]:
    url = _normalize_url(url)
    options = options or {}
    quality = str(options.get("quality") or "").strip()
    fmt = str(options.get("format") or "mp4").strip()

    argv = [
        ytdlp_bin(), "--newline", "--no-playlist",
        "--progress-template",
        "download:FOLDREEL-PROGRESS %(progress.downloaded_bytes)s/%(progress.total_bytes_estimate,progress.total_bytes)s",
        "--print-to-file", "after_move:%(filepath)s", print_to_path,
    ]

    if fmt == "mp3":
        argv += ["-t", "mp3"]
    else:
        argv += ["-t", "mp4"]
        h = _YTDLP_QUALITY_HEIGHT.get(quality)
        fmt_sel = f"bv*[height<={h}]+ba/b[height<={h}]" if h else "bv*+ba/b"
        argv += ["-f", fmt_sel]

    # A direct stream link names itself after the playlist file, so every
    # ".../720p/index.m3u8" is called "index" and would overwrite, or be
    # mistaken for, the last one. A short hash of the link and its referer
    # keeps each video's file its own, and a retry with the right referer does
    # not reuse the placeholder a host served without it. Running the same
    # link again replaces the file rather than silently keeping the old one.
    # YouTube titles and ids are already unique.
    if not _is_youtube_url(url):
        key = url + "|" + str(options.get("referer") or "").strip()
        tag = hashlib.sha1(key.encode("utf-8", "replace")).hexdigest()[:8]
        argv += ["-o", f"%(title).100B [{tag}].%(ext)s", "--force-overwrites"]

    if settings.get("proxy"):
        argv += ["--proxy", str(settings["proxy"]).strip()]
    rate_limit = str(settings.get("rate_limit") or "").strip()
    if rate_limit:
        argv += ["-r", rate_limit]

    # Set when the browser extension resolved this from a raw media URL it
    # saw the page itself request (via webRequest) rather than a URL gallery-dl
    # or yt-dlp's own extractors recognize - most such CDNs hotlink-check the
    # Referer and 403 without it, exactly like a real browser tab gets.
    referer = str(options.get("referer") or "").strip()
    if referer:
        argv += ["--referer", referer]

    # aria2c splits a single video into parallel connections instead of one
    # sequential HTTP stream - a real speedup on the large single files a
    # YouTube pull actually is. Bundled alongside everything else in bin/,
    # so "if it's there, use it" always resolves true in a normal install.
    #
    # yt-dlp's own -r/--limit-rate above does nothing once a download is
    # handed off to an external downloader - aria2c needs the equivalent
    # told to IT instead, or a configured rate limit would silently stop
    # applying the moment aria2c is installed.
    if aria2c_bin():
        aria2_args = "-x16 -s16 -k1M"
        if rate_limit:
            aria2_args += f" --max-download-limit={rate_limit}"
        argv += ["--downloader", "aria2c", "--downloader-args", f"aria2c:{aria2_args}"]

    argv.append(url)
    return argv


def _is_tiktok_url(url: str) -> bool:
    m = re.match(r"https?://([^/?#]+)", url or "", re.I)
    host = (m.group(1).lower().split(":")[0] if m else "")
    return host == "tiktok.com" or host.endswith(".tiktok.com")


def _tiktok_impersonate(url: str, settings: dict) -> bool:
    """TikTok answers the downloader built into gallery-dl with HTTP 403 now and then. The standalone yt-dlp can
    pose as a real browser (it carries curl_cffi), so when the person has switched that on, TikTok links go there."""
    return bool(int(settings.get("tiktok_impersonate") or 0)) and _is_tiktok_url(url)


def build_tiktok_ytdlp_argv(url: str, settings: dict, options: Optional[dict], print_to_path: str,
                            dest: str, use_archive: bool) -> List[str]:
    url = _normalize_url(url)
    options = options or {}
    argv = [
        ytdlp_bin(), "--newline", "--ignore-errors", "--impersonate", "chrome",
        "--progress-template",
        "download:FOLDREEL-PROGRESS %(progress.downloaded_bytes)s/%(progress.total_bytes_estimate,progress.total_bytes)s",
        "--print-to-file", "after_move:%(filepath)s", print_to_path,
        "-P", dest, "-o", "tiktok/%(uploader,channel,creator|unknown)s/%(id)s %(title).80B.%(ext)s",
        "-t", "mp4",
    ]
    if use_archive:
        argv += ["--download-archive", str(YTDLP_ARCHIVE_PATH)]
    rng = _norm_range(str(options.get("range") or settings.get("default_range") or ""))
    if re.fullmatch(r"\d+(-\d+)?", rng):
        argv += ["--playlist-items", rng]
    if settings.get("proxy"):
        argv += ["--proxy", str(settings["proxy"]).strip()]
    rate_limit = str(settings.get("rate_limit") or "").strip()
    if rate_limit:
        argv += ["-r", rate_limit]
    sleep = float(settings.get("sleep_request") or 0)
    if sleep > 0:
        argv += ["--sleep-requests", str(sleep)]
    argv += ["--retries", str(int(settings.get("retries", 4)))]
    argv.append(url)
    return argv


_YTDLP_PROGRESS = re.compile(r"^FOLDREEL-PROGRESS (\d+)/(\d+|NA)$")
_YTDLP_ITEM = re.compile(r"^\[download\] Downloading item (\d+) of (\d+)")
_YTDLP_DEST = re.compile(r"^\[download\] Destination: (.+)$")
_YTDLP_ERROR = re.compile(r"^ERROR:\s*(.*)$")
_YTDLP_WARNING = re.compile(r"^WARNING:\s*(.*)$")


def _human_bytes(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f}{unit}" if unit == "B" else f"{size:.1f}{unit}"
        size /= 1024
    return f"{size:.1f}GB"


def classify_ytdlp_line(raw: str) -> tuple:
    line = raw.rstrip("\r\n").strip()
    if not line:
        return ("noise", "")
    if _YTDLP_PROGRESS.match(line):
        return ("progress", line)
    m = _YTDLP_ERROR.match(line)
    if m:
        return ("error", m.group(1))
    m = _YTDLP_WARNING.match(line)
    if m:
        return ("warning", m.group(1))
    return ("noise", line)


# ── WebSocket manager ────────────────────────────────────────────────────────
class WSManager:
    def __init__(self):
        self.active: List[WebSocket] = []

    async def connect(self, ws: WebSocket):
        await ws.accept()
        self.active.append(ws)

    def disconnect(self, ws: WebSocket):
        if ws in self.active:
            self.active.remove(ws)

    async def broadcast(self, message: dict):
        payload = json.dumps(message, default=str)
        for ws in list(self.active):
            try:
                await ws.send_text(payload)
            except Exception:
                self.disconnect(ws)


ws_manager = WSManager()


# ── Job engine ───────────────────────────────────────────────────────────────
def _job_row(job_id: str) -> Optional[dict]:
    return db_one("SELECT * FROM jobs WHERE id=?", (job_id,))


def _job_public(row: Optional[dict]) -> dict:
    if not row:
        return {}
    row = dict(row)
    try:
        row["options"] = json.loads(row.pop("options_json", "{}") or "{}")
    except Exception:
        row["options"] = {}
    row.pop("files_json", None)  # internal; served via GET /jobs/{id}/files
    row.pop("skipped_json", None)
    return row


_AVATAR_KEYS = ("profile_pic_url_hd", "profile_pic_url", "profile_image_url_https", "profile_image_url",
                "profile_image", "avatar_url", "avatar", "icon_img", "userpic", "user_image")
_AVATAR_OWNERS = ("user", "author", "owner", "uploader", "artist", "creator", "channel", "account", "blog")


def _avatar_from_meta(d: dict) -> str:
    """A creator's profile picture address from a gallery-dl metadata file, wherever the site keeps it."""
    def pick(o) -> str:
        if not isinstance(o, dict):
            return ""
        for k in _AVATAR_KEYS:
            v = o.get(k)
            if isinstance(v, dict):
                v = v.get("url") or v.get("src")
            if isinstance(v, str) and v.startswith(("http://", "https://")):
                return v
        return ""
    got = pick(d)
    if got:
        return got
    for k in _AVATAR_OWNERS:
        got = pick(d.get(k))
        if got:
            return got
    return ""


def _avatar_path(watch_id: str) -> Path:
    return AVATARS_DIR / f"{re.sub(r'[^0-9a-f]', '', watch_id)[:40]}.img"


def _save_watch_avatar(watch_id: str, url: str) -> bool:
    """Download a profile picture once, so the Watch page does not hotlink a site (whose address
    expires, and which would see every visit). Small images only."""
    import urllib.request
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 Foldreel"})
        with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310 - http(s) checked by the caller
            if "image" not in (r.headers.get("Content-Type") or "").lower():
                return False
            data = r.read(2_000_001)
        if not data or len(data) > 2_000_000:
            return False
        AVATARS_DIR.mkdir(parents=True, exist_ok=True)
        _avatar_path(watch_id).write_bytes(data)
        return True
    except Exception:
        return False


def _watch_public(row: Optional[dict]) -> dict:
    if not row:
        return {}
    row = dict(row)
    try:
        row["has_avatar"] = _avatar_path(row.get("id", "")).is_file()
    except Exception:
        row["has_avatar"] = False
    try:
        row["options"] = json.loads(row.pop("options_json", "{}") or "{}")
    except Exception:
        row["options"] = {}
    return row


class JobManager:
    def __init__(self):
        self.queue: "asyncio.Queue[str]" = asyncio.Queue()
        self.running: dict = {}
        self.cancelled: set = set()
        self.pausing: set = set()
        self.max_concurrent: int = 2
        self.cond: Optional[asyncio.Condition] = None

    async def start(self):
        self.cond = asyncio.Condition()
        self.max_concurrent = int(get_settings().get("max_concurrent", 2) or 2)
        asyncio.create_task(self._dispatch_loop())
        for j in db_all("SELECT id FROM jobs WHERE status='queued' ORDER BY created_at"):
            await self.queue.put(j["id"])

    async def set_concurrency(self, n: int):
        self.max_concurrent = max(0, int(n))
        if self.cond:
            async with self.cond:
                self.cond.notify_all()

    async def enqueue(self, job_id: str):
        await self.queue.put(job_id)

    async def _stop_proc(self, proc):
        """Force-kill the whole tree via taskkill /F /T. gallery-dl's
        download-archive records each file as it finishes, so only the one
        file mid-write at kill time is lost, not anything already completed.

        This used to try a graceful CTRL_BREAK_EVENT first, on the theory
        that it'd let gallery-dl/yt-dlp close a file cleanly. It never
        actually worked (confirmed live: gallery-dl kept downloading for 7+
        seconds past one), and confirmed live a second time that it can
        actively make things worse for a yt-dlp job using aria2c: yt-dlp
        deliberately launches aria2c in its own detached process group so a
        Ctrl+Break aimed at yt-dlp itself can't kill aria2c mid-transfer and
        corrupt a partial file - which means our own CTRL_BREAK_EVENT could
        kill yt-dlp's own top-level process while leaving its aria2c child
        completely unaffected and still downloading. taskkill /T's tree-walk
        then has no live root left to walk from, so it can't find that
        child at all, and the job runs to completion untouched - which is
        exactly the "pause/cancel didn't do anything" bug this was diagnosed
        from, log-confirmed via a SystemError out of send_signal followed by
        taskkill immediately reporting the root PID already gone. Skipping
        straight to taskkill /F /T /PID means the root is still guaranteed
        alive when the tree-walk runs, so it can actually find and kill
        every descendant, aria2c included."""
        pid = proc.pid
        log.info("_stop_proc: pid=%s returncode=%s", pid, proc.returncode)
        if os.name == "nt":
            try:
                tk = await asyncio.to_thread(
                    subprocess.run, ["taskkill", "/F", "/T", "/PID", str(pid)],
                    capture_output=True, timeout=5, creationflags=CREATE_NO_WINDOW,
                )
                log.info(
                    "_stop_proc: taskkill pid=%s rc=%s stdout=%r stderr=%r",
                    pid, tk.returncode,
                    (tk.stdout or b"").decode("utf-8", "replace").strip(),
                    (tk.stderr or b"").decode("utf-8", "replace").strip(),
                )
            except Exception as e:
                log.warning("_stop_proc: taskkill raised for pid=%s: %r", pid, e)
            try:
                proc.kill()
            except Exception:
                pass
        else:
            # start_new_session=True at launch (see _run/_run_ytdlp) made
            # this process its own group leader, so killing the group
            # (negative pid) reaps whatever it spawned too - a plain
            # proc.kill() only ever hits the one PID Foldreel is tracking,
            # leaving the same kind of orphaned grandchild the Windows
            # side above already had to work around.
            import signal
            try:
                pgid = os.getpgid(pid)
            except Exception:
                pgid = None
            try:
                os.killpg(pgid, signal.SIGINT) if pgid else proc.send_signal(signal.SIGINT)
                await asyncio.sleep(0.5)
            except Exception:
                pass
            try:
                os.killpg(pgid, signal.SIGKILL) if pgid else proc.kill()
            except Exception:
                pass
            try:
                proc.kill()
            except Exception:
                pass

    async def cancel(self, job_id: str):
        self.cancelled.add(job_id)
        proc = self.running.get(job_id)
        if proc and proc.returncode is None:
            await self._stop_proc(proc)
        else:
            row = _job_row(job_id)
            if row and row["status"] == "queued":
                db_run("UPDATE jobs SET status='canceled', finished_at=? WHERE id=?", (_now(), job_id))
                await ws_manager.broadcast({"type": "job.update", "job": _job_public(_job_row(job_id))})

    async def pause(self, job_id: str):
        """Same stop mechanics as cancel(), just tracked in a separate set
        so the exit handler reports status 'paused' instead of 'canceled'.
        Only meaningful for a job that's actually running; there's nothing
        to pause on one still queued."""
        proc = self.running.get(job_id)
        if not proc or proc.returncode is not None:
            return
        self.pausing.add(job_id)
        await self._stop_proc(proc)

    async def _finalize_job_broadcast(self, job_id: str):
        """Shared tail for _run/_run_ytdlp. A watch-triggered run that found
        nothing new gets deleted outright instead of leaving a "0 files"
        entry cluttering History - the frontend never even sees it reach
        "done", so there's no flash and no false "Downloaded 0 files"
        notification. Everything else (manual jobs, and watch runs that did
        find something or failed) broadcasts exactly as before."""
        row = _job_row(job_id)
        if not row:  # may be gone if the user hit Delete mid-run
            return
        wid = row.get("watch_id")
        if wid:
            if row["status"] == "done" and not row.get("files_ok"):
                db_run("DELETE FROM jobs WHERE id=?", (job_id,))
                db_run(
                    "UPDATE watches SET last_checked_at=?, last_found=0, last_status='ok' WHERE id=?",
                    (_now(), wid),
                )
                await ws_manager.broadcast({"type": "job.removed", "id": job_id})
                return
            db_run(
                "UPDATE watches SET last_checked_at=?, last_found=?, last_status=? WHERE id=?",
                (_now(), row.get("files_ok") or 0, "error" if row["status"] == "error" else "ok", wid),
            )
        await ws_manager.broadcast({"type": "job.update", "job": _job_public(row)})

    async def _dispatch_loop(self):
        while True:
            job_id = await self.queue.get()
            row = _job_row(job_id)
            if not row or row["status"] != "queued":
                continue
            async with self.cond:
                await self.cond.wait_for(lambda: len(self.running) < self.max_concurrent)
            if job_id in self.cancelled:
                self.cancelled.discard(job_id)
                db_run("UPDATE jobs SET status='canceled', finished_at=? WHERE id=?", (_now(), job_id))
                await ws_manager.broadcast({"type": "job.update", "job": _job_public(_job_row(job_id))})
                continue
            asyncio.create_task(self._run(job_id))

    async def _run(self, job_id: str, fallback: bool = False):
        row = _job_row(job_id)
        if not row:
            return
        settings = get_settings()
        url = row["url"]
        try:
            job_opts = json.loads(row.get("options_json") or "{}")
        except Exception:
            job_opts = {}
        dest = _custom_dest(job_opts) or _abs_output(settings.get("output_dir"))
        try:
            Path(dest).mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        log_path = str(JOB_LOG_DIR / f"{job_id}.log")

        # A referer option means the extension already resolved this to a raw
        # media URL gallery-dl has no extractor for - yt-dlp's generic
        # downloader (which already handles a direct file URL, not just
        # recognized sites) is what actually fetches it.
        if _is_youtube_url(url) or job_opts.get("referer") or _tiktok_impersonate(url, settings):
            return await self._run_ytdlp(job_id, job_opts, dest, log_path)

        base_cfg = write_gdl_config()
        job_config_path = resolve_preset_config(job_opts, job_id, base_cfg=base_cfg)
        overrides: dict = {}
        if row.get("watch_id"):
            # A watch that isn't strictly incremental defeats its own point -
            # every tick would silently re-download the whole gallery again.
            # Force this regardless of the global "Skip already-downloaded"
            # toggle or anything a preset layered on top.
            overrides = {"extractor": {"archive": str(ARCHIVE_PATH), "skip": True}}
        if _custom_dest(job_opts):
            overrides.setdefault("extractor", {})["base-directory"] = dest
        if overrides:
            layer_base = json.loads(job_config_path.read_text(encoding="utf-8")) if job_config_path else base_cfg
            job_config_path = write_job_config(job_id, overrides, base_cfg=layer_base)
        argv = build_argv(url, settings, job_opts, config_path=job_config_path)

        db_run(
            "UPDATE jobs SET status='running', started_at=?, dest_dir=?, command=?, log_path=?, hint='' WHERE id=?",
            (_now(), dest, " ".join(argv), log_path, job_id),
        )
        await ws_manager.broadcast({"type": "job.update", "job": _job_public(_job_row(job_id))})

        creationflags = (subprocess.CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW) if os.name == "nt" else 0
        counts = {"files_ok": 0, "files_skipped": 0, "files_error": 0}
        errors: List[str] = []
        last_flush = 0.0

        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                creationflags=creationflags, env=sub_env(), cwd=dest,
                start_new_session=(os.name != "nt"),
            )
        except FileNotFoundError:
            db_run(
                "UPDATE jobs SET status='error', error_text=?, finished_at=? WHERE id=?",
                (f"gallery-dl binary not found at: {gdl_bin()}", _now(), job_id),
            )
            await ws_manager.broadcast({"type": "job.update", "job": _job_public(_job_row(job_id))})
            async with self.cond:
                self.cond.notify_all()
            return

        self.running[job_id] = proc
        logf = open(log_path, "a" if fallback else "w", encoding="utf-8", errors="replace")
        if fallback:
            logf.write("\n--- no gallery-dl extractor for this URL; retrying via yt-dlp ---\n\n")
        logf.write(" ".join(argv) + "\n\n")
        cur = None
        written_dirs: set = set()
        written_files: List[str] = []
        skipped_files: List[str] = []  # the files this job found already saved, so History can show them

        try:
            while True:
                chunk = await proc.stdout.readline()
                if not chunk:
                    break
                raw = chunk.decode("utf-8", errors="replace")
                logf.write(raw)
                for piece in raw.replace("\r", "\n").split("\n"):
                    kind, text = classify_line(piece)
                    if kind == "file":
                        counts["files_ok"] += 1
                        cur = text
                        d = os.path.dirname(text)
                        if d:
                            written_dirs.add(d)
                        # Exact per-job file list for History thumbnails; a
                        # directory scan can't tell one job's files apart from
                        # another's when they share a flat destination folder.
                        if len(written_files) < 500:
                            written_files.append(str(Path(dest, text)))
                    elif kind == "skip":
                        counts["files_skipped"] += 1
                        if len(skipped_files) < 500:
                            skipped_files.append(str(Path(dest, text)))
                        # A re-run that finds everything already downloaded
                        # (a bookmarks import re-import, a retried job, ...)
                        # writes no "file" lines at all - only "skip" ones,
                        # which carry the same path. Without this, dest_dir
                        # never narrows past the raw output root for a
                        # skip-only job, wrongly triggering the "shared
                        # folder, can't delete individually" warning even
                        # under Site/uploader structure.
                        d = os.path.dirname(text)
                        if d:
                            written_dirs.add(d)
                    elif kind == "error":
                        counts["files_error"] += 1
                        errors.append(text)
                    if kind in ("file", "skip", "error", "warning"):
                        await ws_manager.broadcast({"type": "job.line", "id": job_id, "kind": kind, "text": text})
                now = time.monotonic()
                if now - last_flush > 0.25:
                    last_flush = now
                    logf.flush()
                    db_run(
                        "UPDATE jobs SET files_ok=?, files_skipped=?, files_error=?, current_file=? WHERE id=?",
                        (counts["files_ok"], counts["files_skipped"], counts["files_error"], (cur or "")[:400], job_id),
                    )
                    await ws_manager.broadcast({"type": "job.progress", "id": job_id, **counts, "current_file": cur or ""})
            rc = await proc.wait()
        finally:
            logf.flush()
            logf.close()
            self.running.pop(job_id, None)

        cancelled = job_id in self.cancelled
        self.cancelled.discard(job_id)
        paused = job_id in self.pausing
        self.pausing.discard(job_id)
        # A genuine successful exit wins even over a cancel/pause request:
        # the kill in _stop_proc() races the download's own natural finish,
        # and a fast job can complete before the kill lands (confirmed
        # live - a taskkill'd process essentially never exits 0 on its own,
        # so rc==0 here means it actually finished, not that our kill was
        # silently ignored). Reporting that as "canceled" while a complete,
        # valid download sits in the destination folder is actively
        # misleading. Only once it's NOT a clean success does a cancel
        # still win over a pause: Stop is offered while a job shows as
        # "running" (status doesn't flip to paused until the process
        # actually exits), so Pause-then-Stop in that window adds the job
        # to both sets before either request has, and a Stop the user
        # explicitly asked for should never come back as "paused".
        status = (
            "done" if rc == 0
            else "canceled" if cancelled
            else "paused" if paused
            else "error"
        )

        blob = "\n".join(errors[-40:])
        try:
            tail = Path(log_path).read_text(encoding="utf-8", errors="replace")[-6000:]
        except Exception:
            tail = ""
        hint = ""
        if status == "error":
            if _COOKIE_LOCKED.search(blob) or _COOKIE_LOCKED.search(tail):
                hint = "cookies_locked"
            elif _RATE_LIMIT.search(blob) or _RATE_LIMIT.search(tail):
                hint = "rate_limited"
            elif _is_tiktok_url(url) and (_BLOCKED_BY_SITE.search(blob) or _BLOCKED_BY_SITE.search(tail)):
                hint = "blocked"
            elif _AUTH_ERR.search(blob) or _AUTH_ERR.search(tail):
                hint = "auth"
            else:
                site = _site_for_url(url)
                if site:
                    cfg_site = db_one("SELECT username, token_json, cookies_mode FROM site_auth WHERE site=?", (site,))
                    has_auth = cfg_site and (
                        cfg_site.get("username")
                        or (cfg_site.get("cookies_mode") not in (None, "", "global", "none"))
                        or (cfg_site.get("token_json") not in (None, "", "{}"))
                    )
                    if not has_auth:
                        hint = "auth"

        # No extractor recognized this URL at all (not an auth/rate-limit
        # problem - those already claimed `hint` above). Hand it to yt-dlp
        # directly: it recognizes far more sites and can reconstruct an
        # HLS/DASH stream a plain page scrape never finds. This goes through
        # our own yt-dlp runner rather than gallery-dl's "ytdl:" wrapper, whose
        # shared archive and "{extractor}-{id}" names treated every
        # ".../index.m3u8" as the same file. `not fallback` is kept so a URL can
        # never bounce between the two runners.
        if (not fallback and status == "error" and counts["files_ok"] == 0
                and not hint and _NO_EXTRACTOR.search(blob or tail)):
            log.info("No gallery-dl extractor for %s - retrying via yt-dlp", url)
            db_run("UPDATE jobs SET current_file=? WHERE id=?", ("Retrying with yt-dlp...", job_id))
            await ws_manager.broadcast({"type": "job.update", "job": _job_public(_job_row(job_id))})
            return await self._run_ytdlp(job_id, job_opts, dest, log_path)

        # Narrow dest_dir from the base output folder to the actual folder(s)
        # gallery-dl wrote into, so "Open folder" lands somewhere useful.
        dest_final = dest
        if written_dirs:
            try:
                common = (os.path.commonpath(list(written_dirs))
                          if len(written_dirs) > 1 else next(iter(written_dirs)))
                if common and Path(common).is_dir() and _under_output(Path(common)):
                    dest_final = common
            except Exception:
                pass

        # GIF conversion: replace any Twitter/X "animated_gif" mp4 with a real
        # .gif (mutates written_files in place - .gif is already in _IMG_EXT,
        # so this needs no History/frontend changes, it just shows up like
        # any other image). --write-metadata is always forced above so there
        # are sidecars to read; sidecar_sources captures the pre-mutation
        # filenames so cleanup below can still find them by their original
        # (pre-conversion) name.
        sidecar_sources = list(written_files)
        for video_path in _gif_candidates(written_files):
            gif_path = await asyncio.to_thread(_convert_to_gif, video_path)
            if gif_path:
                idx = written_files.index(str(video_path))
                written_files[idx] = str(gif_path)
                try:
                    video_path.unlink(missing_ok=True)
                except Exception:
                    pass
        await _apply_default_photo_format(written_files, settings)
        await _apply_default_video_format(written_files, settings)
        # Creator and series come from these sidecars; keep them in the library
        # index before they are deleted, so the Library can group by them later.
        final_by_source = dict(zip(sidecar_sources, written_files))
        for raw in sidecar_sources:
            try:
                got = _lib_read_sidecar(raw)
                if got:
                    _lib_meta_put(final_by_source.get(raw, raw), *got)
            except Exception:
                pass
        _lib_state["dirty"] = True
        # A watched creator's profile picture, when the site's metadata names one.
        wid = (_job_row(job_id) or {}).get("watch_id")
        if wid and not _avatar_path(wid).is_file():
            for raw in sidecar_sources:
                try:
                    with open(raw + ".json", "rb") as fh:
                        meta = json.loads(fh.read(1_000_000).decode("utf-8", "replace"))
                    got = _avatar_from_meta(meta) if isinstance(meta, dict) else ""
                    if got and await asyncio.to_thread(_save_watch_avatar, wid, got):
                        break
                except (OSError, ValueError):
                    continue
        if not int(settings.get("write_metadata", 0)):
            for raw in sidecar_sources:
                try:
                    _gif_sidecar(Path(raw)).unlink(missing_ok=True)
                except Exception:
                    pass

        db_run(
            """UPDATE jobs SET status=?, files_ok=?, files_skipped=?, files_error=?, files_json=?, skipped_json=?,
                   error_text=?, return_code=?, hint=?, dest_dir=?, current_file='', finished_at=? WHERE id=?""",
            (status, counts["files_ok"], counts["files_skipped"], counts["files_error"], json.dumps(written_files),
             json.dumps(skipped_files), "\n".join(errors[-20:]), rc, hint, dest_final, _now(), job_id),
        )
        await self._finalize_job_broadcast(job_id)
        async with self.cond:
            self.cond.notify_all()

    async def _tiktok_photo_pass(self, job_id: str, url: str, dest: str, settings: dict, job_opts: dict,
                                 log_path: str) -> Tuple[List[str], int, List[str]]:
        """Photo posts and the profile picture of a TikTok page, with gallery-dl. Its own downloader for videos is the
        one TikTok refuses, so videos are off here (yt-dlp has just taken them). Returns (files, skipped, errors)."""
        files: List[str] = []
        errors: List[str] = []
        skipped = 0
        try:
            overrides = {"extractor": {"base-directory": dest, "tiktok": {"videos": False, "audio": False, "cookies": None}}}
            cfg_path = write_job_config(job_id, overrides, base_cfg=write_gdl_config())
            argv = build_argv(url, settings, job_opts, config_path=cfg_path)
            creationflags = (subprocess.CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW) if os.name == "nt" else 0
            proc = await asyncio.create_subprocess_exec(
                *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                creationflags=creationflags, env=sub_env(), cwd=dest, start_new_session=(os.name != "nt"),
            )
        except Exception as e:  # noqa: BLE001 - the videos are already saved; say why the photos were skipped
            return [], 0, [f"Photos could not be fetched: {e}"]
        self.running[job_id] = proc
        logf = open(log_path, "a", encoding="utf-8", errors="replace")
        logf.write("\n--- photos and profile picture (gallery-dl) ---\n" + " ".join(argv) + "\n\n")
        try:
            while True:
                chunk = await proc.stdout.readline()
                if not chunk:
                    break
                raw = chunk.decode("utf-8", errors="replace")
                logf.write(raw)
                for piece in raw.replace("\r", "\n").split("\n"):
                    kind, text = classify_line(piece)
                    if kind == "file":
                        files.append(str(Path(dest, text)))
                    elif kind == "skip":
                        skipped += 1
                    elif kind == "error":
                        errors.append(text)
                    if kind in ("file", "skip", "error", "warning"):
                        await ws_manager.broadcast({"type": "job.line", "id": job_id, "kind": kind, "text": text})
            await proc.wait()
        finally:
            logf.flush()
            logf.close()
            self.running.pop(job_id, None)
        return files, skipped, errors

    async def _run_ytdlp(self, job_id: str, job_opts: dict, dest: str, log_path: str):
        """YouTube path: a direct yt-dlp subprocess, parallel to gallery-dl's
        _run() above. gallery-dl has no YouTube extractor at all, so this
        doesn't touch write_gdl_config()/build_argv() in any way. Dispatch,
        concurrency gating, cancellation (taskkill /T already reaps whatever
        child process is tracked), and the DB/WS job lifecycle are all shared
        with the gallery-dl path unchanged."""
        settings = get_settings()
        row = _job_row(job_id)
        if not row:
            return
        url = row["url"]
        filepath_out = str(JOB_LOG_DIR / f"{job_id}.ytdlp_path")
        try:
            Path(filepath_out).unlink(missing_ok=True)
        except Exception:
            pass
        tiktok = _tiktok_impersonate(url, settings)
        if tiktok:
            # A profile is a playlist: yt-dlp keeps its own record of what it saved, so a watch only fetches new posts.
            use_archive = bool(int(settings.get("skip_existing", 1))) or bool(row.get("watch_id"))
            argv = build_tiktok_ytdlp_argv(url, settings, job_opts, filepath_out, dest, use_archive)
        else:
            argv = build_ytdlp_argv(url, settings, job_opts, filepath_out)

        db_run(
            "UPDATE jobs SET status='running', started_at=?, dest_dir=?, command=?, log_path=?, hint='' WHERE id=?",
            (_now(), dest, " ".join(argv), log_path, job_id),
        )
        await ws_manager.broadcast({"type": "job.update", "job": _job_public(_job_row(job_id))})

        creationflags = (subprocess.CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW) if os.name == "nt" else 0

        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                creationflags=creationflags, env=sub_env(), cwd=dest,
                start_new_session=(os.name != "nt"),
            )
        except FileNotFoundError:
            db_run(
                "UPDATE jobs SET status='error', error_text=?, finished_at=? WHERE id=?",
                (f"yt-dlp binary not found at: {ytdlp_bin()}", _now(), job_id),
            )
            await ws_manager.broadcast({"type": "job.update", "job": _job_public(_job_row(job_id))})
            async with self.cond:
                self.cond.notify_all()
            return

        self.running[job_id] = proc
        logf = open(log_path, "w", encoding="utf-8", errors="replace")
        logf.write(" ".join(argv) + "\n\n")
        errors: List[str] = []
        skipped = 0
        last_flush = 0.0
        cur_bytes = tot_bytes = None
        # A profile is a playlist: progress is "post N of M", not the bytes of the current file, which start
        # over for every video and made the bar jump back to zero.
        item_idx = item_total = started = 0
        cur_name = ""
        best_pct = 0

        try:
            while True:
                chunk = await proc.stdout.readline()
                if not chunk:
                    break
                raw = chunk.decode("utf-8", errors="replace")
                logf.write(raw)
                if "already been recorded in the archive" in raw:
                    skipped += 1
                for piece in raw.replace("\r", "\n").split("\n"):
                    kind, text = classify_ytdlp_line(piece)
                    if tiktok:
                        mi = _YTDLP_ITEM.match(piece.strip())
                        if mi:
                            item_idx, item_total = int(mi.group(1)), int(mi.group(2))
                        md = _YTDLP_DEST.match(piece.strip())
                        if md:
                            started += 1
                            full = md.group(1).strip()
                            try:
                                cur_name = os.path.relpath(full, dest) if os.path.isabs(full) else full
                            except ValueError:
                                cur_name = full
                            await ws_manager.broadcast({"type": "job.line", "id": job_id, "kind": "file", "text": cur_name})
                        if "already been recorded in the archive" in piece:
                            await ws_manager.broadcast({"type": "job.line", "id": job_id, "kind": "skip", "text": piece.replace("[download] ", "").strip()})
                    if kind == "progress":
                        m = _YTDLP_PROGRESS.match(text)
                        if m:
                            cur_bytes = int(m.group(1))
                            tot_bytes = None if m.group(2) == "NA" else int(m.group(2))
                    elif kind == "error":
                        errors.append(text)
                    if kind in ("error", "warning"):
                        await ws_manager.broadcast({"type": "job.line", "id": job_id, "kind": kind, "text": text})
                now = time.monotonic()
                if now - last_flush > 0.25:
                    last_flush = now
                    logf.flush()
                    label = (
                        f"{_human_bytes(cur_bytes)} / {_human_bytes(tot_bytes)}"
                        if (cur_bytes is not None and tot_bytes) else ""
                    )
                    pct = round(cur_bytes * 100 / tot_bytes) if (cur_bytes is not None and tot_bytes) else None
                    saved_now = 0
                    if tiktok:
                        saved_now = max(0, started - 1)
                        if item_total:
                            frac = min(1.0, (cur_bytes or 0) / tot_bytes) if tot_bytes else 0.0
                            pct = min(99, round(((item_idx - 1) + frac) * 100 / item_total))
                            best_pct = max(best_pct, pct)  # never steps backwards
                            pct = best_pct
                        else:
                            pct = None
                        label = f"{item_idx}/{item_total} · {cur_name[-70:]}" if item_total else cur_name[-70:]
                    db_run("UPDATE jobs SET current_file=? WHERE id=?", (label[:400], job_id))
                    await ws_manager.broadcast({
                        "type": "job.progress", "id": job_id,
                        "files_ok": saved_now, "files_skipped": skipped, "files_error": len(errors),
                        "current_file": label, "pct": pct,
                    })
            rc = await proc.wait()
        finally:
            logf.flush()
            logf.close()
            self.running.pop(job_id, None)

        cancelled = job_id in self.cancelled
        self.cancelled.discard(job_id)
        paused = job_id in self.pausing
        self.pausing.discard(job_id)

        final_path = ""
        written_files: List[str] = []
        try:
            written_files = [ln.strip() for ln in Path(filepath_out).read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
            final_path = written_files[-1] if written_files else ""
        except Exception:
            pass
        finally:
            try:
                Path(filepath_out).unlink(missing_ok=True)
            except Exception:
                pass
        # A genuine successful exit wins even over cancel/pause - see the
        # matching comment in _run(). rc == 0 with a final_path means yt-dlp
        # actually finished and moved the file into place, which a taskkill
        # can't produce on its own.
        # yt-dlp takes videos only. gallery-dl, with videos switched off, takes the photo posts and the profile picture.
        if tiktok and not cancelled and not paused:
            photos, photo_skipped, photo_errors = await self._tiktok_photo_pass(job_id, url, dest, settings, job_opts, log_path)
            written_files += photos
            skipped += photo_skipped
            errors += photo_errors
            if photos and not final_path:
                final_path = photos[-1]

        # A profile can save most posts and fail a few: that still counts as done, with the failures listed.
        # Everything already saved on an earlier run (a watch check with nothing new) is done too, not an error.
        nothing_new = tiktok and rc == 0 and skipped > 0 and not errors
        status = (
            "done" if ((rc == 0 and final_path) or (tiktok and final_path) or nothing_new)
            else "canceled" if cancelled
            else "paused" if paused
            else "error"
        )
        counts = {
            "files_ok": len(written_files) if status == "done" else 0,
            "files_skipped": skipped,
            "files_error": (len(errors) if tiktok else 0) if status == "done" else (max(1, len(errors)) if status == "error" and tiktok else (1 if status == "error" else 0)),
        }
        if status == "error" and not errors:
            errors = ["yt-dlp exited without producing a file; see log for details"]

        db_run(
            """UPDATE jobs SET status=?, files_ok=?, files_skipped=?, files_error=?, files_json=?,
                   error_text=?, return_code=?, hint='', dest_dir=?, current_file='', finished_at=? WHERE id=?""",
            (status, counts["files_ok"], counts["files_skipped"], counts["files_error"], json.dumps(written_files),
             "\n".join(errors[-20:]), rc, dest, _now(), job_id),
        )
        await self._finalize_job_broadcast(job_id)
        async with self.cond:
            self.cond.notify_all()


manager = JobManager()


# ── Watches ──────────────────────────────────────────────────────────────────
# A "watch" is a saved URL Foldreel re-checks on an interval, reusing the exact
# same job pipeline as a manual download: gallery-dl/yt-dlp's own
# skip-already-downloaded archive (see settings.skip_existing) means a tick
# that finds nothing new does real work but writes no files, so
# _finalize_job_broadcast above quietly deletes that empty run instead of
# leaving a "0 files" entry in History every interval.
async def _trigger_watch(w: dict):
    job_id = uuid.uuid4().hex
    try:
        opts = json.loads(w.get("options_json") or "{}")
    except Exception:
        opts = {}
    db_run(
        "INSERT INTO jobs (id, url, status, options_json, watch_id, created_at) VALUES (?, ?, 'queued', ?, ?, ?)",
        (job_id, w["url"], json.dumps(opts), w["id"], _now()),
    )
    db_run("UPDATE watches SET last_job_id=? WHERE id=?", (job_id, w["id"]))
    await ws_manager.broadcast({"type": "job.update", "job": _job_public(_job_row(job_id))})
    await manager.enqueue(job_id)


# A watch only learns its creator's picture from files it downloads, so one that is up to date (nothing new
# to download) would show the site's logo forever. This asks gallery-dl for the metadata of the first item
# instead: one watch per tick, and a given watch is tried again no sooner than every six hours.
_avatar_tried: Dict[str, float] = {}


async def _backfill_avatar(w: dict) -> None:
    wid = w["id"]
    _avatar_tried[wid] = time.time()
    try:
        opts = json.loads(w.get("options_json") or "{}")
    except Exception:
        opts = {}
    cfg = None
    try:
        cfg = resolve_preset_config(opts, f"avatar-{wid}", base_cfg=write_gdl_config())
        argv = [gdl_bin(), "--config", str(cfg), "--config-ignore", "--no-colors", "--dump-json", "--range", "1",
                _normalize_url(w["url"])]
        proc = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            env=sub_env(), creationflags=CREATE_NO_WINDOW, cwd=str(BASE_DIR))
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=60)
        except asyncio.TimeoutError:
            proc.kill()
            return
        try:
            messages = json.loads(out.decode("utf-8", "replace") or "[]")
        except ValueError:
            return
        for msg in messages if isinstance(messages, list) else []:
            for part in msg if isinstance(msg, list) else []:
                got = _avatar_from_meta(part) if isinstance(part, dict) else ""
                if got and await asyncio.to_thread(_save_watch_avatar, wid, got):
                    await ws_manager.broadcast({"type": "watch.update", "id": wid})
                    return
    except Exception:  # noqa: BLE001 - a missing picture is not worth an error
        log.debug("avatar backfill failed for %s", wid, exc_info=True)
    finally:
        if cfg:
            try:
                cfg.unlink(missing_ok=True)
            except Exception:
                pass


async def _tick_watches():
    # A watch already mid-run (its last trigger hasn't finalized yet) is
    # skipped rather than re-triggered - last_checked_at only updates on
    # finish, so without this a slow check would get re-queued every tick
    # for as long as it runs.
    active_watch_ids = {
        r["watch_id"] for r in
        db_all("SELECT DISTINCT watch_id FROM jobs WHERE watch_id != '' AND status IN ('queued','running','paused')")
    }
    now = datetime.now(timezone.utc)
    for w in db_all("SELECT * FROM watches WHERE enabled=1"):
        if w["id"] in active_watch_ids:
            continue
        last = w.get("last_checked_at") or ""
        if last:
            try:
                if now - datetime.fromisoformat(last) < timedelta(minutes=int(w.get("interval_min") or 60)):
                    continue
            except Exception:
                pass
        await _trigger_watch(w)
    # one picture hunt per tick, for the first watch that has none
    for w in db_all("SELECT * FROM watches WHERE enabled=1"):
        if w["id"] in active_watch_ids or _avatar_path(w["id"]).is_file():
            continue
        if time.time() - _avatar_tried.get(w["id"], 0.0) < 6 * 3600:
            continue
        await _backfill_avatar(w)
        break


async def _watch_loop():
    await asyncio.sleep(10)  # let startup (and any queued jobs) settle first
    while True:
        try:
            await _tick_watches()
        except Exception:
            log.exception("watch loop tick failed")
        await asyncio.sleep(60)


# ── Preview ──────────────────────────────────────────────────────────────────
async def run_preview(url: str, options: Optional[dict] = None,
                      limit: int = 60, timeout: float = 45.0) -> dict:
    base_cfg = write_gdl_config()
    # Ephemeral, not a real job id - resolve_preset_config only uses this to
    # name the temp file, and it's removed in the `finally` below rather
    # than left for _cleanup_job_artifacts, since there's no job row for it
    # to be cleaned up alongside.
    preview_id = f"preview-{uuid.uuid4().hex}"
    preview_config_path = resolve_preset_config(options or {}, preview_id, base_cfg=base_cfg)
    try:
        argv = build_argv(url, get_settings(), options or {}, simulate=True, config_path=preview_config_path)
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                env=sub_env(), creationflags=CREATE_NO_WINDOW, cwd=str(BASE_DIR),
            )
        except FileNotFoundError:
            raise HTTPException(500, f"gallery-dl binary not found at: {gdl_bin()}")

        files: List[str] = []
        errors: List[str] = []
        count = 0
        try:
            async def _read():
                nonlocal count
                while True:
                    chunk = await proc.stdout.readline()
                    if not chunk:
                        break
                    for piece in chunk.decode("utf-8", errors="replace").replace("\r", "\n").split("\n"):
                        kind, text = classify_line(piece)
                        if kind in ("file", "skip"):
                            count += 1
                            if len(files) < limit:
                                files.append(text)
                        elif kind == "error":
                            errors.append(text)

            await asyncio.wait_for(_read(), timeout=timeout)
            rc = await asyncio.wait_for(proc.wait(), timeout=5)
        except asyncio.TimeoutError:
            proc.kill()
            eblob = "\n".join(errors)
            return {"url": url, "count": count, "files": files, "truncated": True,
                    "errors": errors, "needs_auth": bool(_AUTH_ERR.search(eblob)),
                    "rate_limited": bool(_RATE_LIMIT.search(eblob)),
                    "note": "Preview timed out. Partial result."}

        eblob = "\n".join(errors)
        return {
            "url": url, "count": count, "files": files,
            "truncated": count > len(files), "errors": errors,
            "needs_auth": bool(_AUTH_ERR.search(eblob)),
            "rate_limited": bool(_RATE_LIMIT.search(eblob)),
            "return_code": rc,
        }
    finally:
        if preview_config_path:
            try:
                preview_config_path.unlink(missing_ok=True)
            except Exception:
                pass


# ── OAuth helper ─────────────────────────────────────────────────────────────
class OAuthRun:
    def __init__(self):
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.url: str = ""
        self.done: bool = False
        self.ok: bool = False
        self.keys: Dict = {}
        self.error: str = ""
        self.output: str = ""


_oauth_runs: Dict[str, OAuthRun] = {}
_URL_RE = re.compile(r"https?://\S+")
_TOKEN_BLOCK = re.compile(
    r"Your ((?:'[\w-]+'(?: and )?)+) (?:is|are)\s*\n\s*\n(.+?)\n\s*\n", re.S
)


def _parse_oauth_tokens(text: str) -> Dict[str, str]:
    m = _TOKEN_BLOCK.search(text)
    if not m:
        return {}
    names = re.findall(r"'([\w-]+)'", m.group(1))
    values = [v.strip() for v in m.group(2).strip().splitlines() if v.strip()]
    return dict(zip(names, values))


async def _oauth_worker(site: str, run: OAuthRun, target: str):
    try:
        proc = await asyncio.create_subprocess_exec(
            gdl_bin(), "--no-colors", target,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            env=sub_env(), creationflags=CREATE_NO_WINDOW, cwd=str(BASE_DIR),
        )
    except FileNotFoundError:
        run.done, run.error = True, f"gallery-dl not found at {gdl_bin()}"
        await ws_manager.broadcast({"type": "site.oauth", "site": site, "done": True, "ok": False, "error": run.error})
        return

    run.proc = proc
    buf = []

    async def _pump():
        while True:
            chunk = await proc.stdout.readline()
            if not chunk:
                break
            s = chunk.decode("utf-8", errors="replace")
            buf.append(s)
            run.output = "".join(buf)
            if not run.url:
                m = _URL_RE.search(s)
                if m:
                    run.url = m.group(0).rstrip(").,")
                    await ws_manager.broadcast({"type": "site.oauth", "site": site, "url": run.url})
            await ws_manager.broadcast({"type": "site.oauth.line", "site": site, "text": s.rstrip()})

    try:
        # gallery-dl runs a local callback server and blocks until the browser
        # redirect arrives. Give the user 5 minutes, then give up.
        await asyncio.wait_for(_pump(), timeout=300)
        await asyncio.wait_for(proc.wait(), timeout=5)
    except asyncio.TimeoutError:
        run.error = "Timed out waiting for browser authorization."
        try:
            if os.name == "nt":
                await asyncio.to_thread(
                    subprocess.run, ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True, timeout=5, creationflags=CREATE_NO_WINDOW)
            else:
                proc.kill()
        except Exception:
            pass
    run.keys = _parse_oauth_tokens(run.output)
    run.done = True
    run.ok = bool(run.keys)
    if run.keys:
        prev = db_one("SELECT token_json FROM site_auth WHERE site=?", (site,))
        merged = {}
        if prev:
            try:
                merged = json.loads(prev.get("token_json") or "{}")
            except Exception:
                merged = {}
        merged.update(run.keys)
        _upsert_site(site, {"token_json": json.dumps(merged)})
        write_gdl_config()
    elif not run.error:
        # Don't clobber a more specific error (e.g. the timeout message set
        # above) - this generic one is only accurate when the process ran to
        # completion without producing tokens.
        run.error = "No tokens found in gallery-dl output. See the log."
    await ws_manager.broadcast(
        {"type": "site.oauth", "site": site, "done": True, "ok": run.ok, "keys": list(run.keys), "error": run.error}
    )


# ── site_auth helpers ───────────────────────────────────────────────────────
_SITE_COLS = ["cookies_mode", "cookies_browser", "cookies_file", "username", "password", "token_json", "instance"]


def _upsert_site(site: str, patch: dict):
    cur = db_one("SELECT * FROM site_auth WHERE site=?", (site,))
    if cur:
        merged = {**cur, **patch, "updated_at": _now()}
        db_run(
            f"UPDATE site_auth SET {', '.join(f'{c}=?' for c in _SITE_COLS)}, updated_at=? WHERE site=?",
            tuple(merged.get(c) for c in _SITE_COLS) + (merged["updated_at"], site),
        )
    else:
        base = {c: "" for c in _SITE_COLS}
        base["cookies_mode"] = "auto"
        base["token_json"] = "{}"
        base.update(patch)
        db_run(
            f"INSERT INTO site_auth (site, {', '.join(_SITE_COLS)}, updated_at) "
            f"VALUES (?, {', '.join('?' for _ in _SITE_COLS)}, ?)",
            (site,) + tuple(base.get(c) for c in _SITE_COLS) + (_now(),),
        )


# ── tools (gallery-dl / ffmpeg / yt-dlp) ───────────────────────────────────
def _run_version(exe: str) -> str:
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=10,
                             env=sub_env(), creationflags=CREATE_NO_WINDOW)
        return (out.stdout or out.stderr).strip().splitlines()[0] if (out.stdout or out.stderr).strip() else ""
    except Exception:
        return ""


def gdl_version() -> str:
    return _run_version(gdl_bin()) or "unavailable"


# Keep in sync with the version in TOOL_SOURCES["gallery-dl"]. Bumping this in a
# Foldreel release is what prompts users to update their downloaded copy.
_latest_cache: Dict[str, tuple] = {}   # name -> (ts, version|None)
_DATE_RE = re.compile(r"(\d{4})[.\-](\d{2})[.\-](\d{2})")


def _num_tuple(v: str):
    parts = re.findall(r"\d+", v or "")
    return tuple(int(p) for p in parts) if parts else (0,)


def _ver_ge(installed: str, latest: str) -> bool:
    """Is `installed` at least as new as `latest`? Date-style compare when both
    look like YYYY.MM.DD (gdl-org / yt-dlp builds), else numeric-tuple."""
    di, dl = _DATE_RE.search(installed or ""), _DATE_RE.search(latest or "")
    if di and dl:
        return di.groups() >= dl.groups()
    return _num_tuple(installed) >= _num_tuple(latest)


def _urlopen(req, timeout: float = 10):
    """urlopen that survives a TLS verification hiccup.

    Python verifies against the Windows certificate store, which fills in lazily:
    right after a quiet spell a perfectly valid GitHub certificate can fail with
    "unable to get issuer certificate" for a few attempts, then work. That made the
    component update check randomly report "could not check". On that specific
    failure, retry with the CA bundle that ships with certifi."""
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.URLError as e:
        if not isinstance(getattr(e, "reason", None), ssl.SSLCertVerificationError):
            raise
        try:
            import certifi
        except ImportError:
            raise e
        ctx = ssl.create_default_context(cafile=certifi.where())
        return urllib.request.urlopen(req, timeout=timeout, context=ctx)


def _cached_fetch(key: str, fn) -> Optional[str]:
    hit = _latest_cache.get(key)
    if hit and time.time() - hit[0] < 3600:
        return hit[1]
    try:
        val = fn() or None
    except Exception as e:
        log.warning("version lookup %s failed: %s: %s", key, type(e).__name__, e)
        val = None
    # Only a real result is worth an hour of staleness. Caching a failure
    # (a transient network blip, GitHub rate-limiting) the same way would
    # turn one bad request into an hour of every install/update-check
    # attempt failing immediately with no way to force a retry short of
    # restarting the backend.
    if val is not None:
        _latest_cache[key] = (time.time(), val)
    return val


def _gh_latest_tag(repo: str) -> Optional[str]:
    def fetch():
        req = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/releases/latest",
            headers={"User-Agent": "Foldreel", "Accept": "application/vnd.github+json"},
        )
        with _urlopen(req, timeout=6) as r:
            return json.loads(r.read()).get("tag_name")
    return _cached_fetch(f"gh:{repo}", fetch)


def _ffmpeg_latest() -> Optional[str]:
    mirror = _gh_latest_tag("GyanD/codexffmpeg")  # same build as gyan.dev, on GitHub's fast CDN
    if mirror:
        return mirror

    def fetch():
        req = urllib.request.Request(
            "https://www.gyan.dev/ffmpeg/builds/release-version",
            headers={"User-Agent": "Foldreel"},
        )
        with _urlopen(req, timeout=6) as r:
            return r.read().decode("utf-8", "replace").strip()
    return _cached_fetch("ffmpeg:gyan", fetch)


def latest_version(name: str) -> Optional[str]:
    """Newest available (cached 1h). Returns None only if the feed is unreachable."""
    if name == "gallery-dl":
        return _gh_latest_tag("gdl-org/builds")
    if name == "yt-dlp":
        return _gh_latest_tag("yt-dlp/yt-dlp")
    if name == "ffmpeg":
        return _ffmpeg_latest()
    if name == "aria2c":
        tag = _gh_latest_tag("aria2/aria2")   # e.g. "release-1.37.0"
        return tag.rsplit("-", 1)[-1] if tag else None
    return None


def _ffmpeg_version(exe: str) -> str:
    try:
        out = subprocess.run([exe, "-version"], capture_output=True, text=True, timeout=10,
                             creationflags=CREATE_NO_WINDOW)
        m = re.search(r"ffmpeg version (\d[\w.]*)", out.stdout or "")
        return m.group(1).rstrip(".") if m else ((out.stdout or "").splitlines()[:1] or [""])[0]
    except Exception:
        return ""


def _aria2c_version(exe: str) -> str:
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=10,
                             creationflags=CREATE_NO_WINDOW)
        m = re.search(r"aria2 version ([\d.]+)", out.stdout or "")
        return m.group(1) if m else ""
    except Exception:
        return ""


def find_tool(name: str, check: bool = False) -> dict:
    """Resolution + version + update state. name: gallery-dl | ffmpeg | yt-dlp | aria2c.
    A bundled copy is only compared against upstream when `check` is set (the user asked).
    """
    downloaded = tool_path(name)
    on_path = None if downloaded else (shutil.which(name) or shutil.which(name + ".exe"))
    exe = downloaded or on_path
    bundled = bool(downloaded) and tool_is_bundled(name)
    ver = ""
    if exe:
        if name == "ffmpeg":
            ver = _ffmpeg_version(exe)
        elif name == "aria2c":
            ver = _aria2c_version(exe)
        else:
            ver = _run_version(exe)
    if not exe:
        avail = "install" if CURRENT_OS in TOOL_SOURCES.get(name, {}) else "unsupported"
        latest_display = None
    elif bundled and not check:
        # Ships with the app itself - nothing to compare unless the user asks.
        avail = "current"
        latest_display = None
    else:
        latest = latest_version(name)
        if latest is None:
            avail = "installed"            # can't compare (ffmpeg), offer reinstall only
        elif _ver_ge(ver, latest):
            avail = "current"             # up to date
        else:
            avail = "update"
        latest_display = latest   # shown as published: gdl-org tags builds by date only
    return {
        "name": name,
        "found": bool(exe),
        "source": "bundled" if bundled else ("downloaded" if downloaded else ("path" if on_path else None)),
        "path": exe,
        "version": ver,
        "latest": latest_display,
        "avail": avail,
        "size": (Path(downloaded).stat().st_size if downloaded and Path(downloaded).exists() else None),
    }


def tool_present(name: str) -> bool:
    return bool(tool_path(name)) or shutil.which(name) is not None or shutil.which(name + ".exe") is not None


# {tool: {os: (url, kind)}}. url is None where the release asset name embeds
# a version number (aria2c) or there's no single combined archive for that
# platform (macOS ffmpeg) and has to be resolved at install time instead.
# kind: "exe" save as-is | "zip"/"tarxz" extract per ZIP_EXTRACT_PATTERNS |
# "macos-ffmpeg-pair" two separate downloads, resolved together below.
# gallery-dl: gdl-org builds (the project's own Windows release exe is
# 32-bit and needs the VC++ x86 redistributable; gdl-org's doesn't).
TOOL_SOURCES = {
    "gallery-dl": {
        "windows": ("https://github.com/gdl-org/builds/releases/latest/download/gallery-dl_windows.exe", "exe"),
        "linux":   ("https://github.com/gdl-org/builds/releases/latest/download/gallery-dl_linux", "exe"),
        "macos":   ("https://github.com/gdl-org/builds/releases/latest/download/gallery-dl_macos", "exe"),
    },
    "yt-dlp": {
        "windows": ("https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe", "exe"),
        "linux":   ("https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp_linux", "exe"),
        "macos":   ("https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp_macos", "exe"),
    },
    "ffmpeg": {
        "windows": (None, "zip"),
        "linux":   ("https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/"
                    "ffmpeg-master-latest-linux64-gpl.tar.xz", "tarxz"),
        "macos":   (None, "macos-ffmpeg-pair"),
    },
    "aria2c": {
        "windows": (None, "zip"),
        # No prebuilt Linux/macOS binary upstream (aria2's own releases only
        # ship source tarballs there) - both already have aria2c one apt/
        # brew install away, so aria2c_bin() picking it up off PATH is the
        # supported path on those platforms, not this installer.
    },
}
TOOL_APPROX_MB = {"gallery-dl": 23, "yt-dlp": 18, "ffmpeg": 110, "aria2c": 6}

ZIP_EXTRACT_PATTERNS = {
    "ffmpeg": r"[\\/]bin[\\/](ffmpeg|ffprobe)(\.exe)?$",
    "aria2c": r"[\\/]aria2c\.exe$",
}

_tool_state: Dict[str, dict] = {}   # name -> {status, pct, error}


def _resolve_aria2c_url() -> str:
    """aria2's release assets embed the version in the filename (no fixed
    "latest/download/..." link like gdl-org/yt-dlp offer), so the win-64bit
    zip has to be found via the releases API instead."""
    import urllib.request

    def fetch():
        req = urllib.request.Request(
            "https://api.github.com/repos/aria2/aria2/releases/latest",
            headers={"User-Agent": "Foldreel", "Accept": "application/vnd.github+json"},
        )
        with _urlopen(req, timeout=8) as r:
            data = json.loads(r.read())
        for asset in data.get("assets", []):
            if re.search(r"win-64bit.*\.zip$", asset.get("name", "")):
                return asset["browser_download_url"]
        return None
    url = _cached_fetch("aria2c:asset_url", fetch)
    if not url:
        raise RuntimeError("could not find an aria2c Windows build in the latest release")
    return url


def _resolve_macos_ffmpeg_urls() -> dict:
    """evermeet.cx publishes ffmpeg and ffprobe as two separate release
    feeds rather than one combined archive the way gyan.dev (Windows) and
    BtbN (Linux) do."""
    import urllib.request

    def fetch(binary):
        req = urllib.request.Request(
            f"https://evermeet.cx/ffmpeg/info/{binary}/release",
            headers={"User-Agent": "Foldreel"},
        )
        with _urlopen(req, timeout=8) as r:
            return json.loads(r.read())["download"]["zip"]["url"]
    urls = {
        "ffmpeg": _cached_fetch("ffmpeg:evermeet:ffmpeg", lambda: fetch("ffmpeg")),
        "ffprobe": _cached_fetch("ffmpeg:evermeet:ffprobe", lambda: fetch("ffprobe")),
    }
    if not urls["ffmpeg"] or not urls["ffprobe"]:
        raise RuntimeError("could not resolve a macOS ffmpeg build from evermeet.cx")
    return urls


def _gh_asset_digest(url: str) -> Optional[str]:
    """The SHA-256 GitHub publishes for a release asset, given its github.com
    download URL. None for any other host or when GitHub does not list one.
    Deliberately not cached: "latest" can move between the lookup and the download."""
    m = re.match(r"https://github\.com/([^/]+/[^/]+)/releases/(?:download/([^/]+)|latest/download)/([^/?#]+)", url)
    if not m:
        return None
    repo, tag, name = m.groups()
    api_url = f"https://api.github.com/repos/{repo}/releases/" + (f"tags/{tag}" if tag else "latest")
    try:
        req = urllib.request.Request(api_url, headers={"User-Agent": "Foldreel", "Accept": "application/vnd.github+json"})
        with _urlopen(req, timeout=8) as r:
            data = json.loads(r.read())
    except Exception:
        return None
    for asset in data.get("assets", []):
        if asset.get("name") == name:
            digest = asset.get("digest") or ""
            return digest.split(":", 1)[1].lower() if digest.startswith("sha256:") else None
    return None


def _sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _resolve_ffmpeg_url() -> str:
    """The essentials build from Gyan's GitHub mirror (consistently fast), falling
    back to gyan.dev itself."""
    def fetch():
        req = urllib.request.Request(
            "https://api.github.com/repos/GyanD/codexffmpeg/releases/latest",
            headers={"User-Agent": "Foldreel", "Accept": "application/vnd.github+json"},
        )
        with _urlopen(req, timeout=8) as r:
            data = json.loads(r.read())
        for asset in data.get("assets", []):
            if re.search(r"essentials_build\.zip$", asset.get("name", "")):
                return asset["browser_download_url"]
        return None
    return _cached_fetch("ffmpeg:asset_url", fetch) or "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"


def _download_to(url: str, dest: Path, on_progress=None):
    import urllib.request

    req = urllib.request.Request(url, headers={"User-Agent": "Foldreel"})
    with _urlopen(req, timeout=60) as resp:
        total = int(resp.headers.get("Content-Length") or 0)
        got = 0
        last = 0.0
        with open(dest, "wb") as f:
            while True:
                buf = resp.read(262144)
                if not buf:
                    break
                f.write(buf)
                got += len(buf)
                if on_progress and total and time.monotonic() - last > 0.4:
                    last = time.monotonic()
                    on_progress(round(got * 100 / total))


# Windows Defender (or any other real-time AV) opens a freshly-downloaded
# .exe the instant it lands on disk to scan it - a `shutil.move`/write into
# TOOLS_DIR landing in that same window can fail with WinError 5 (access
# denied) or WinError 32 (file in use) even though nothing is actually wrong.
# It clears in well under a second on every machine this has been seen on;
# a short retry loop is cheap insurance against reporting a false failure
# for what is really just a race with the AV scan, not a real permission
# problem the user could even do anything about.
def _retry_fs(fn, attempts: int = 6, delay: float = 0.35):
    last_err = None
    for attempt in range(attempts):
        try:
            return fn()
        except (PermissionError, OSError) as e:
            last_err = e
            if attempt < attempts - 1:
                time.sleep(delay)
    raise last_err


def _install_tool_blocking(name: str, loop):
    import zipfile
    import tarfile
    import tempfile

    sources = TOOL_SOURCES.get(name, {})
    if CURRENT_OS not in sources:
        _tool_state[name] = {"status": "error", "error": f"'{name}' has no one-click installer for {CURRENT_OS}"}
        return
    url, kind = sources[CURRENT_OS]
    if url is None:
        try:
            url = {"aria2c": _resolve_aria2c_url, "ffmpeg": _resolve_ffmpeg_url}.get(name, lambda: None)()
        except Exception as e:
            _tool_state[name] = {"status": "error", "error": str(e)}
            return
    if not url and kind != "macos-ffmpeg-pair":
        _tool_state[name] = {"status": "error", "error": f"no download source for '{name}'"}
        return
    _tool_state[name] = {"status": "downloading", "pct": 0}

    def emit(**kw):
        _tool_state[name] = {**_tool_state.get(name, {}), **kw}
        try:
            asyncio.run_coroutine_threadsafe(
                ws_manager.broadcast({"type": "tool.progress", "name": name, **_tool_state[name]}), loop)
        except Exception:
            pass

    tmp_dir = Path(tempfile.gettempdir())

    try:
        if kind == "macos-ffmpeg-pair":
            urls = _resolve_macos_ffmpeg_urls()
            for i, (binary, burl) in enumerate(urls.items()):
                tmp = tmp_dir / f"foldreel-{binary}.zip"
                _download_to(burl, tmp, lambda p: emit(status="downloading", pct=round((i * 100 + p) / len(urls))))
                with zipfile.ZipFile(tmp) as z:
                    members = [m for m in z.namelist() if m.rsplit("/", 1)[-1] == binary]
                    for m in members:
                        data = z.read(m)
                        _retry_fs(lambda b=binary, d=data: (TOOLS_DIR / b).write_bytes(d))
                tmp.unlink(missing_ok=True)
                if os.name != "nt":
                    os.chmod(TOOLS_DIR / binary, 0o755)
            emit(status="done", pct=100)
            return

        suffix = {"zip": ".zip", "tarxz": ".tar.xz"}.get(kind, _EXE)
        tmp = tmp_dir / f"foldreel-{name}{suffix}"
        _download_to(url, tmp, lambda p: emit(status="downloading", pct=p))

        emit(status="installing", pct=100)
        expected = _gh_asset_digest(url)
        if expected and _sha256_of(tmp) != expected:
            tmp.unlink(missing_ok=True)
            raise RuntimeError("The download did not match its published checksum, so it was discarded.")
        if kind == "exe" and os.name == "nt" and not _run_version(str(tmp)):
            tmp.unlink(missing_ok=True)
            raise RuntimeError("The downloaded file would not run, so it was not installed.")
        if kind == "exe":
            dest = TOOLS_DIR / f"{name}{_EXE}"
            _retry_fs(lambda: shutil.move(str(tmp), str(dest)))
            if os.name != "nt":
                os.chmod(dest, 0o755)
        elif kind == "tarxz":
            pattern = ZIP_EXTRACT_PATTERNS.get(name, r"[\\/]bin[\\/](ffmpeg|ffprobe)(\.exe)?$")
            with tarfile.open(tmp, "r:xz") as t:
                for m in t.getmembers():
                    if not m.isfile() or not re.search(pattern, m.name):
                        continue
                    out_name = m.name.rsplit("/", 1)[-1]
                    dest = TOOLS_DIR / out_name
                    data = t.extractfile(m).read()
                    _retry_fs(lambda d=dest, b=data: d.write_bytes(b))
                    if os.name != "nt":
                        os.chmod(dest, 0o755)
            tmp.unlink(missing_ok=True)
        else:  # zip
            pattern = ZIP_EXTRACT_PATTERNS.get(name, r"[\\/]bin[\\/](ffmpeg|ffprobe)(\.exe)?$")
            with zipfile.ZipFile(tmp) as z:
                members = [m for m in z.namelist() if re.search(pattern, m)]
                for m in members:
                    data = z.read(m)
                    out_name = m.rsplit("/", 1)[-1]
                    dest = TOOLS_DIR / out_name
                    _retry_fs(lambda d=dest, b=data: d.write_bytes(b))
                    if os.name != "nt":
                        os.chmod(dest, 0o755)
            tmp.unlink(missing_ok=True)

        _mark_managed(name)
        emit(status="done", pct=100)
    except PermissionError:
        emit(status="error", error="The current copy is in use. Try again when no downloads are running.")
    except Exception as e:
        log.error("tool install %s failed: %s", name, e)
        emit(status="error", error=str(e))


# Copies placed in tools/ by an in-app update are recorded with the app version
# that installed them. When the app itself is upgraded its bundled tools are newer
# than any copy fetched before, so those copies are removed rather than left to
# shadow the bundle forever. Files the user dropped in by hand are never recorded,
# so never touched.
_MANAGED_FILE = TOOLS_DIR / ".managed.json"
_MANAGED_BINARIES = {"gallery-dl": ["gallery-dl"], "yt-dlp": ["yt-dlp"], "ffmpeg": ["ffmpeg", "ffprobe"], "aria2c": ["aria2c"]}


def _read_managed() -> dict:
    try:
        data = json.loads(_MANAGED_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _mark_managed(name: str) -> None:
    data = _read_managed()
    data[name] = APP_VERSION
    try:
        _MANAGED_FILE.write_text(json.dumps(data), encoding="utf-8")
    except OSError:
        pass


def _cleanup_stale_managed_tools() -> None:
    data = _read_managed()
    keep = {}
    for name, version in data.items():
        if version == APP_VERSION:
            keep[name] = version
            continue
        for base in _MANAGED_BINARIES.get(name, []):
            try:
                (TOOLS_DIR / f"{base}{_EXE}").unlink(missing_ok=True)
            except OSError:
                keep[name] = version  # in use right now; try again next launch
    if keep != data:
        try:
            _MANAGED_FILE.write_text(json.dumps(keep), encoding="utf-8")
        except OSError:
            pass


# ── models ─────────────────────────────────────────────────────────────────
class JobCreate(BaseModel):
    urls: List[str]
    options: Optional[dict] = None


class SettingsIn(BaseModel):
    output_dir: Optional[str] = None
    filename_format: Optional[str] = None
    folder_structure: Optional[str] = None
    folder_custom: Optional[str] = None
    default_range: Optional[str] = None
    max_concurrent: Optional[int] = None
    rate_limit: Optional[str] = None
    proxy: Optional[str] = None
    sleep_request: Optional[float] = None
    retries: Optional[int] = None
    skip_existing: Optional[bool] = None
    write_metadata: Optional[bool] = None
    default_photo_format: Optional[str] = None
    default_video_format: Optional[str] = None
    notifications_enabled: Optional[bool] = None
    cookies_mode: Optional[str] = None
    cookies_browser: Optional[str] = None
    cookies_file: Optional[str] = None
    theme: Optional[str] = None
    language: Optional[str] = None
    autostart: Optional[bool] = None
    delete_mode: Optional[str] = None  # recycle | permanent
    tiktok_impersonate: Optional[int] = None  # 1 = download TikTok through yt-dlp posing as a browser


class PreviewIn(BaseModel):
    url: str
    options: Optional[dict] = None


class SiteIn(BaseModel):
    cookies_mode: Optional[str] = None
    cookies_browser: Optional[str] = None
    cookies_file: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    token_json: Optional[str] = None
    instance: Optional[str] = None


class VerifyIn(BaseModel):
    probe_url: str


class ConfigOverridesIn(BaseModel):
    overrides: str  # raw JSON text, validated on write


class PresetIn(BaseModel):
    name: str
    overrides: str  # raw JSON text, same convention as ConfigOverridesIn


class PresetPatch(BaseModel):
    name: Optional[str] = None
    overrides: Optional[str] = None


class WatchIn(BaseModel):
    url: str
    interval_min: int = 60
    options: Optional[dict] = None


class WatchPatch(BaseModel):
    enabled: Optional[bool] = None
    interval_min: Optional[int] = None
    dest_dir: Optional[str] = None   # None leaves it alone, "" goes back to the normal download folder


class CookieImportIn(BaseModel):
    path: Optional[str] = None   # a local cookies.txt to copy in
    text: Optional[str] = None   # or raw Netscape text
    name: Optional[str] = None   # target filename stem (e.g. the site id)


# ── app ────────────────────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    _cleanup_stale_managed_tools()
    threading.Thread(target=_library_sync, name="library-scan", daemon=True).start()
    await manager.start()
    asyncio.create_task(_watch_loop())
    log.info("Foldreel backend ready on :%d - gallery-dl: %s", PORT, gdl_bin())
    yield


app = FastAPI(title="Foldreel", lifespan=lifespan)

# The backend binds to loopback only, but any web page in any browser can still
# reach 127.0.0.1. Without a guard, a hostile page could read /api/config (which
# contains saved site passwords and OAuth tokens) or queue/delete downloads.
# The Electron shell passes a per-run secret via FOLDREEL_TOKEN; the renderer sends
# it as X-Foldreel-Token. When the token is unset (bare `python server.py`), the
# check is skipped so local development still works.
API_TOKEN = os.environ.get("FOLDREEL_TOKEN", "")
_ALLOWED_ORIGINS = {
    "http://localhost:3000", "http://127.0.0.1:3000",
    "http://localhost:8767", "http://127.0.0.1:8767", "null",
}

app.add_middleware(
    CORSMiddleware,
    allow_origins=sorted(_ALLOWED_ORIGINS) if API_TOKEN else ["*"],
    allow_methods=["*"], allow_headers=["*"],
)


@app.middleware("http")
async def _local_guard(request: Request, call_next):
    # DNS-rebinding guard: only answer when addressed as loopback.
    host = (request.headers.get("host") or "").rsplit(":", 1)[0]
    if host and host not in ("127.0.0.1", "localhost"):
        return JSONResponse({"detail": "bad host"}, status_code=403)
    path = request.url.path
    # The extension says hello before it holds a pairing code, so this one route has no secret to
    # check. What it can do is narrow: note that an extension exists, and, only while the person
    # has pressed "Link the extension" in Foldreel, hand the pairing code to it. A web page can not
    # reach it, because a page's Origin is its own site and never a browser-extension origin.
    if path == "/api/extension-hello":
        if request.method == "OPTIONS":
            return await call_next(request)
        origin = request.headers.get("origin") or ""
        if not origin.startswith(("chrome-extension://", "moz-extension://", "edge-extension://")):
            return JSONResponse({"detail": "forbidden origin"}, status_code=403)
        return await call_next(request)
    # The browser extension is a separate trust boundary from the Electron
    # renderer: it has no way to receive the per-run FOLDREEL_TOKEN (that's only
    # ever handed over via Electron's preload argv), and its requests carry
    # Origin: chrome-extension://<id>, which will never be in _ALLOWED_ORIGINS.
    # It authenticates instead with a persistent per-install secret the user
    # pairs once from Settings, scoped to only this route prefix so a leaked
    # secret can queue downloads but can't read cookies/settings/site creds.
    if path.startswith("/api/extension/") and path != "/api/extension/":
        if request.method == "OPTIONS":
            return await call_next(request)
        secret = get_settings().get("extension_secret") or ""
        sent = request.headers.get("x-foldreel-extension-token") or ""
        if not secret or not secrets.compare_digest(sent, secret):
            return JSONResponse({"detail": "unauthorized"}, status_code=401)
        # Settings only shows "Connected" once the extension has actually
        # authenticated with this code, not just because one was generated -
        # enabling pairing and a browser extension actually using it are two
        # different things, and conflating them was confusing (Settings said
        # Connected before any extension had ever spoken to the backend).
        db_run("UPDATE settings SET extension_last_used=? WHERE id='singleton'", (_now(),))
        return await call_next(request)
    # OPTIONS is CORS preflight: no body, no side effects, and it can't carry the
    # token. Let CORSMiddleware answer it (it still enforces the origin allowlist).
    if API_TOKEN and request.method != "OPTIONS" and path.startswith("/api/") and path != "/api/":
        origin = request.headers.get("origin")
        if origin is not None and origin not in _ALLOWED_ORIGINS:
            return JSONResponse({"detail": "forbidden origin"}, status_code=403)
        # Header for XHR/fetch; query param for <img>/<video> loads that can't
        # set headers.
        sent = request.headers.get("x-foldreel-token") or request.query_params.get("token") or ""
        if not secrets.compare_digest(sent, API_TOKEN):
            return JSONResponse({"detail": "unauthorized"}, status_code=401)
    return await call_next(request)


api = APIRouter(prefix="/api")


@api.get("/")
def health():
    return {"ok": True, "app": "foldreel", "version": APP_VERSION}


@api.get("/env")
def env_info():
    return {
        "app_version": APP_VERSION,
        "gallery_dl_bin": gdl_bin(),
        "gallery_dl_version": gdl_version(),
        "ffmpeg": tool_present("ffmpeg"),
        "yt_dlp": tool_present("yt-dlp"),
        "aria2c": tool_present("aria2c"),
        "data_dir": str(BASE_DIR),
        "tools_dir": str(TOOLS_DIR),
        "cookies_dir": str(COOKIES_DIR),
        "config_path": str(CONFIG_PATH),
        "archive": str(ARCHIVE_PATH),
        "cache": str(CACHE_PATH),
        "db": str(DB_PATH),
        "logs_dir": str(LOG_DIR),
        "output_dir": _abs_output(get_settings().get("output_dir")),
    }


@api.get("/cookies")
def cookies_folder():
    files = scan_cookie_folder()
    domains = sorted({d for f in files for d in f["domains"]})
    return {"dir": str(COOKIES_DIR), "files": files, "domains": domains,
            "merged": bool(files)}


_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_cookie_name(stem: str) -> str:
    stem = _SAFE_NAME.sub("-", (stem or "").strip()).strip("-.") or "cookies"
    return stem[:60] + ".txt"


def _import_cookie_text(text: str, name_stem: str) -> dict:
    rows = list(_cookie_lines(text))
    if not rows:
        raise HTTPException(400, "No cookies found. Expected Netscape cookies.txt format.")
    dest = COOKIES_DIR / _safe_cookie_name(name_stem)
    replaced = dest.exists()
    dest.write_text(text, encoding="utf-8")
    merge_cookie_folder()
    write_gdl_config()
    return {"ok": True, "file": dest.name, "replaced": replaced,
            "domains": sorted(_parse_netscape_domains(dest)), "cookies": len(rows)}


@api.post("/cookies/import")
def cookies_import(body: CookieImportIn):
    """Copy a cookies.txt into the drop-in folder. Routing to the right site
    is by domain inside the file, so the name is only for humans / replacing."""
    if body.text is not None:
        text = body.text
    elif body.path:
        src = Path(body.path)
        if not src.is_file():
            raise HTTPException(400, "File not found")
        try:
            text = src.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            raise HTTPException(400, f"Could not read file: {e}")
    else:
        raise HTTPException(400, "Provide 'path' or 'text'")

    stem = body.name or (Path(body.path).stem if body.path else "cookies")
    return _import_cookie_text(text, stem)


@api.delete("/cookies/{name}")
def cookies_delete(name: str):
    target = (COOKIES_DIR / Path(name).name)
    if target.parent != COOKIES_DIR or not target.is_file():
        raise HTTPException(404, "Not found")
    target.unlink()
    merge_cookie_folder()
    write_gdl_config()
    return {"ok": True}


@api.get("/tools")
def list_tools(check: bool = False):
    """Versions of the four components. With check=1 each is compared against the
    newest upstream release (fresh, not from the hour-long cache), in parallel."""
    from concurrent.futures import ThreadPoolExecutor
    names = ("gallery-dl", "yt-dlp", "ffmpeg", "aria2c")
    if check:
        _latest_cache.clear()

    def one(name):
        info = find_tool(name, check=check)
        info["approx_mb"] = TOOL_APPROX_MB.get(name)
        info["progress"] = _tool_state.get(name, {})
        info["can_install"] = (not IS_STORE) and CURRENT_OS in TOOL_SOURCES.get(name, {})
        return info

    with ThreadPoolExecutor(max_workers=len(names)) as pool:
        return dict(zip(names, pool.map(one, names)))


@api.post("/tools/{name}/install")
async def install_tool(name: str):
    if IS_STORE:
        raise HTTPException(403, "Components are updated with the app in the Microsoft Store.")
    if name not in TOOL_SOURCES:
        raise HTTPException(400, f"Unknown tool '{name}'")
    if _tool_state.get(name, {}).get("status") in ("downloading", "installing"):
        return {"ok": True, "already": True}
    loop = asyncio.get_running_loop()
    loop.run_in_executor(None, _install_tool_blocking, name, loop)
    return {"ok": True}


# Chromium-family browsers hold an exclusive lock on their cookie DB while
# running, so gallery-dl can't read it. Firefox-family is fine while open.
CHROMIUM_FAMILY = {"chrome", "chromium", "edge", "brave", "opera", "operagx", "vivaldi", "thorium"}

_BROWSER_PROCS = {
    "firefox": ["firefox.exe"], "librewolf": ["librewolf.exe"],
    "zen": ["zen.exe"], "floorp": ["floorp.exe"],
    "chrome": ["chrome.exe"], "chromium": ["chrome.exe"],
    "edge": ["msedge.exe"], "brave": ["brave.exe"],
    "opera": ["opera.exe"], "operagx": ["opera.exe"],
    "vivaldi": ["vivaldi.exe"], "thorium": ["thorium.exe"],
    "safari": ["Safari"],
}


def _running_procs() -> set:
    if os.name != "nt":
        return set()
    try:
        out = subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True, text=True, timeout=8,
                             creationflags=CREATE_NO_WINDOW)
        return {ln.split('","')[0].lstrip('"').lower() for ln in out.stdout.splitlines() if ln}
    except Exception:
        return set()


@api.get("/browsers")
def list_browsers():
    """Cookie-source browsers: which are installed, which are running, and
    whether running blocks cookie reads (Chromium family only)."""
    appdata = os.environ.get("APPDATA") or ""
    local = os.environ.get("LOCALAPPDATA") or ""
    home = str(Path.home())
    probes = {
        "firefox": [Path(appdata) / "Mozilla" / "Firefox" / "Profiles"],
        "librewolf": [Path(appdata) / "librewolf" / "Profiles"],
        "zen": [Path(appdata) / "zen" / "Profiles"],
        "floorp": [Path(appdata) / "Floorp" / "Profiles"],
        "chrome": [Path(local) / "Google" / "Chrome" / "User Data"],
        "chromium": [Path(local) / "Chromium" / "User Data"],
        "edge": [Path(local) / "Microsoft" / "Edge" / "User Data"],
        "brave": [Path(local) / "BraveSoftware" / "Brave-Browser" / "User Data"],
        "opera": [Path(appdata) / "Opera Software" / "Opera Stable"],
        "operagx": [Path(appdata) / "Opera Software" / "Opera GX Stable"],
        "vivaldi": [Path(local) / "Vivaldi" / "User Data"],
        "thorium": [Path(local) / "Thorium" / "User Data"],
        "safari": [Path(home) / "Library" / "Cookies"],
    }
    procs = _running_procs()
    result = []
    for b in COOKIE_BROWSERS:
        running = any(p.lower() in procs for p in _BROWSER_PROCS.get(b, []))
        result.append({
            "id": b,
            "detected": any(p.exists() for p in probes.get(b, [])),
            "running": running,
            "locks_cookies": b in CHROMIUM_FAMILY,
        })
    return result


@api.get("/config")
def read_config():
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


# Power-user escape hatch: Foldreel's own Settings only cover a slice of what
# gallery-dl's config supports (per-extractor filters, postprocessors, custom
# headers, sites with no dedicated UI, ...). These are stored separately from
# the generated config and layered on top of it in write_gdl_config(), so a
# custom override survives the next time any Settings change regenerates the
# base file instead of being silently clobbered by it.
@api.get("/config/overrides")
def read_config_overrides():
    settings = get_settings()
    raw = settings.get("gdl_overrides") or "{}"
    try:
        json.loads(raw)
    except Exception:
        raw = "{}"
    return {"overrides": raw}


def _validate_json_object(raw: str) -> str:
    """Shared by the global config-overrides editor and presets: both store
    a raw gallery-dl-config-shaped JSON object with the same validation."""
    raw = (raw or "").strip() or "{}"
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as e:
        raise HTTPException(400, f"Invalid JSON: {e.msg} (line {e.lineno}, column {e.colno})")
    if not isinstance(parsed, dict):
        raise HTTPException(400, "Must be a JSON object, e.g. {\"extractor\": {...}}")
    return json.dumps(parsed)


@api.put("/config/overrides")
def write_config_overrides(body: ConfigOverridesIn):
    parsed_raw = _validate_json_object(body.overrides)
    db_run("UPDATE settings SET gdl_overrides=? WHERE id='singleton'", (parsed_raw,))
    write_gdl_config()
    return read_config()


@api.get("/presets")
def list_presets():
    return {"presets": get_presets()}


@api.post("/presets")
def create_preset(body: PresetIn):
    name = body.name.strip()
    if not name:
        raise HTTPException(400, "Name is required")
    overrides = _validate_json_object(body.overrides)
    presets = get_presets()
    preset = {"id": uuid.uuid4().hex, "name": name, "overrides": overrides}
    presets.append(preset)
    save_presets(presets)
    return preset


@api.put("/presets/{preset_id}")
def update_preset(preset_id: str, body: PresetPatch):
    presets = get_presets()
    for p in presets:
        if p.get("id") == preset_id:
            if body.name is not None:
                name = body.name.strip()
                if not name:
                    raise HTTPException(400, "Name is required")
                p["name"] = name
            if body.overrides is not None:
                p["overrides"] = _validate_json_object(body.overrides)
            save_presets(presets)
            return p
    raise HTTPException(404, "Preset not found")


@api.delete("/presets/{preset_id}")
def delete_preset(preset_id: str):
    presets = get_presets()
    remaining = [p for p in presets if p.get("id") != preset_id]
    if len(remaining) == len(presets):
        raise HTTPException(404, "Preset not found")
    save_presets(remaining)
    return {"ok": True}


@api.get("/watches")
def list_watches():
    return [_watch_public(r) for r in db_all("SELECT * FROM watches ORDER BY created_at DESC")]


def _checked_dest(raw) -> str:
    """A folder for a watch to save to: absolute, and not an existing file. "" means the normal folder."""
    text = str(raw or "").strip()
    if not text:
        return ""
    p = Path(text).expanduser()
    if not p.is_absolute() or p.is_file():
        raise HTTPException(400, "Pick a folder")
    return str(p)


@api.post("/watches")
def create_watch(body: WatchIn):
    url = body.url.strip()
    if not url:
        raise HTTPException(400, "URL is required")
    interval = max(5, int(body.interval_min or 60))
    watch_id = uuid.uuid4().hex
    opts = dict(body.options or {})
    if "dest_dir" in opts:
        opts["dest_dir"] = _checked_dest(opts.get("dest_dir"))
        if not opts["dest_dir"]:
            opts.pop("dest_dir")
    db_run(
        "INSERT INTO watches (id, url, options_json, interval_min, created_at) VALUES (?, ?, ?, ?, ?)",
        (watch_id, url, json.dumps(opts), interval, _now()),
    )
    _watch_roots_cache["at"] = 0.0
    return _watch_public(db_one("SELECT * FROM watches WHERE id=?", (watch_id,)))


@api.get("/watches/{watch_id}/avatar")
def watch_avatar(watch_id: str):
    p = _avatar_path(watch_id)
    if not p.is_file():
        raise HTTPException(404, "No picture")
    head = p.read_bytes()[:12]
    kind = ("image/png" if head.startswith(b"\x89PNG") else "image/webp" if head[8:12] == b"WEBP"
            else "image/gif" if head.startswith(b"GIF8") else "image/jpeg")
    return FileResponse(str(p), media_type=kind, headers={"Cache-Control": "private, max-age=3600"})


@api.patch("/watches/{watch_id}")
def update_watch(watch_id: str, body: WatchPatch):
    row = db_one("SELECT * FROM watches WHERE id=?", (watch_id,))
    if not row:
        raise HTTPException(404, "Watch not found")
    if body.enabled is not None:
        db_run("UPDATE watches SET enabled=? WHERE id=?", (1 if body.enabled else 0, watch_id))
    if body.interval_min is not None:
        db_run("UPDATE watches SET interval_min=? WHERE id=?", (max(5, int(body.interval_min)), watch_id))
    if body.dest_dir is not None:
        dest = _checked_dest(body.dest_dir)
        try:
            opts = json.loads(row.get("options_json") or "{}")
        except ValueError:
            opts = {}
        if dest:
            opts["dest_dir"] = dest
        else:
            opts.pop("dest_dir", None)
        db_run("UPDATE watches SET options_json=? WHERE id=?", (json.dumps(opts), watch_id))
        _watch_roots_cache["at"] = 0.0
    return _watch_public(db_one("SELECT * FROM watches WHERE id=?", (watch_id,)))


@api.delete("/watches/{watch_id}")
def delete_watch(watch_id: str):
    row = db_one("SELECT * FROM watches WHERE id=?", (watch_id,))
    if not row:
        raise HTTPException(404, "Watch not found")
    db_run("DELETE FROM watches WHERE id=?", (watch_id,))
    try:
        _avatar_path(watch_id).unlink(missing_ok=True)
    except OSError:
        pass
    return {"ok": True}


@api.post("/watches/{watch_id}/check")
async def check_watch_now(watch_id: str):
    row = db_one("SELECT * FROM watches WHERE id=?", (watch_id,))
    if not row:
        raise HTTPException(404, "Watch not found")
    active = db_one(
        "SELECT id FROM jobs WHERE watch_id=? AND status IN ('queued','running','paused')", (watch_id,)
    )
    if active:
        raise HTTPException(409, "This watch is already checking")
    await _trigger_watch(row)
    return {"ok": True}


@api.post("/cache/clear")
def clear_cache():
    """Wipe regenerable caches: video-thumbnail frames and gallery-dl's own
    token/cursor cache. Downloads and site credentials are untouched."""
    removed = 0
    for p in THUMBS_DIR.glob("*"):
        if p.is_file():
            try:
                p.unlink()
                removed += 1
            except OSError:
                pass
    try:
        if CACHE_PATH.exists():
            CACHE_PATH.unlink()
            removed += 1
    except OSError:
        pass
    return {"ok": True, "removed": removed}


@api.get("/settings")
def read_settings():
    return get_settings()


@api.put("/settings")
async def write_settings(body: SettingsIn):
    cur = get_settings()
    patch = {k: v for k, v in body.model_dump().items() if v is not None}
    for k in ("skip_existing", "write_metadata", "notifications_enabled", "autostart"):
        if k in patch:
            patch[k] = 1 if patch[k] else 0
    if "delete_mode" in patch and patch["delete_mode"] not in ("recycle", "permanent"):
        raise HTTPException(400, "delete_mode must be recycle or permanent")
    merged = {**cur, **patch, "updated_at": _now()}
    cols = [
        "output_dir", "filename_format", "folder_structure", "folder_custom", "default_range", "max_concurrent",
        "rate_limit", "proxy", "sleep_request", "retries", "skip_existing", "write_metadata",
        "default_photo_format", "default_video_format",
        "notifications_enabled",
        "cookies_mode", "cookies_browser", "cookies_file", "theme", "language", "autostart", "delete_mode", "tiktok_impersonate", "updated_at",
    ]
    db_run(
        f"UPDATE settings SET {', '.join(f'{c}=?' for c in cols)} WHERE id='singleton'",
        tuple(merged.get(c) for c in cols),
    )
    if "max_concurrent" in patch:
        await manager.set_concurrency(int(patch["max_concurrent"]))
    write_gdl_config()
    return get_settings()


# Pairing for the same-machine browser extension. Deliberately not part of
# SettingsIn/PUT /settings: the secret is server-generated, never client-set,
# and these two routes are the only way to create, rotate, or revoke it.
@api.post("/extension-pairing")
def enable_extension():
    secret = secrets.token_hex(24)
    # Regenerating invalidates whatever last used this route with the old
    # code, so "connected" shouldn't keep reading true off a stale timestamp
    # until something actually authenticates with the new one.
    db_run(
        "UPDATE settings SET extension_secret=?, extension_last_used='' WHERE id='singleton'",
        (secret,),
    )
    return {"extension_secret": secret}


def _link_window_open() -> bool:
    until = (get_settings().get("extension_link_until") or "")
    return bool(until) and until > _now()


class ExtensionHelloIn(BaseModel):
    version: Optional[str] = ""
    paired: Optional[bool] = False


# The extension calls this when it starts, is installed, or its popup opens. It lets Foldreel show
# "extension found" even before pairing, and finish pairing by itself during the short window that
# opens when the person presses "Link the extension".
@api.post("/extension-hello")
def extension_hello(body: ExtensionHelloIn):
    version = re.sub(r"[^0-9A-Za-z.\-]", "", body.version or "")[:20]
    db_run("UPDATE settings SET extension_seen_at=?, extension_version=? WHERE id='singleton'", (_now(), version))
    out = {"app": "foldreel", "version": APP_VERSION, "linked": False}
    if _link_window_open():
        secret = get_settings().get("extension_secret") or ""
        if not secret:
            secret = secrets.token_hex(24)
        db_run(
            "UPDATE settings SET extension_secret=?, extension_last_used=?, extension_link_until='' WHERE id='singleton'",
            (secret, _now()),
        )
        out.update({"linked": True, "secret": secret})
    return out


@api.post("/extension-link")
def open_extension_link():
    until = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    db_run("UPDATE settings SET extension_link_until=? WHERE id='singleton'", (until,))
    return {"extension_link_until": until}


@api.delete("/extension-link")
def cancel_extension_link():
    db_run("UPDATE settings SET extension_link_until='' WHERE id='singleton'")
    return {"extension_link_until": ""}


@api.delete("/extension-pairing")
def disable_extension():
    db_run("UPDATE settings SET extension_secret='' WHERE id='singleton'")
    return {"extension_secret": ""}


async def _create_jobs(body: JobCreate) -> dict:
    urls = [u.strip() for u in body.urls if u and u.strip()]
    if not urls:
        raise HTTPException(400, "No URLs provided")
    opts = dict(body.options or {})
    total = int(opts.pop("total", 0) or 0)  # optional expected count (from Preview)
    created = []
    for url in urls:
        job_id = uuid.uuid4().hex
        db_run(
            "INSERT INTO jobs (id, url, status, options_json, total, created_at) VALUES (?, ?, 'queued', ?, ?, ?)",
            (job_id, url, json.dumps(opts), total if len(urls) == 1 else 0, _now()),
        )
        row = _job_public(_job_row(job_id))
        created.append(row)
        await ws_manager.broadcast({"type": "job.update", "job": row})
        await manager.enqueue(job_id)
    return {"created": created}


@api.post("/jobs")
async def create_jobs(body: JobCreate):
    return await _create_jobs(body)


# Same-machine browser extension: authenticated by the extension-secret branch
# in _local_guard rather than the normal FOLDREEL_TOKEN, so this is the only
# job-creation entry point it can reach.
@api.post("/extension/jobs")
async def create_jobs_from_extension(body: JobCreate):
    return await _create_jobs(body)


# Lets the extension's options page confirm a pasted code actually works
# before it's saved, without needing to queue anything.
@api.get("/extension/ping")
def extension_ping():
    return {"ok": True, "app": "foldreel", "version": APP_VERSION}


class ExtensionCookiesIn(BaseModel):
    domain: str
    text: str  # Netscape cookies.txt text, built client-side from chrome.cookies


# Same underlying drop-in-folder import "Get cookies.txt LOCALLY" already
# fed manually, minus the manual export/upload round trip - the extension
# already has the browser's own cookies for the active tab's site via the
# "cookies" permission, so it can hand Foldreel a ready-made cookies.txt
# directly instead of the user needing a second, unrelated extension.
def _extension_cookie_stem(domain: Optional[str]) -> str:
    return _SAFE_NAME.sub("-", (domain or "cookies").strip().lstrip(".")).strip("-.") or "cookies"


@api.post("/extension/cookies")
def extension_cookies(body: ExtensionCookiesIn):
    return _import_cookie_text(body.text, _extension_cookie_stem(body.domain))


# Lets the extension say "Foldreel already has N cookies for this site, sending
# will replace them" before the user commits, instead of only finding out after.
@api.get("/extension/cookies")
def extension_cookies_status(domain: str = Query(..., max_length=253)):
    path = COOKIES_DIR / _safe_cookie_name(_extension_cookie_stem(domain))
    if not path.is_file():
        return {"exists": False, "file": path.name}
    rows = list(_cookie_lines(path.read_text(encoding="utf-8", errors="replace")))
    updated = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
    return {"exists": True, "file": path.name, "cookies": len(rows), "updated_at": updated}


# ── Import from Grabbr (or another Foldreel) ─────────────────────────────────
# Read-only against the old install: see importer.py. Grabbr's own backend
# listens on 8766; if it is still up, both apps would run the same watches.
def _import_dest() -> "_importer.Dest":
    return _importer.Dest(
        db_path=DB_PATH, archive_path=ARCHIVE_PATH, cookies_dir=COOKIES_DIR,
        job_log_dir=JOB_LOG_DIR, cache_path=CACHE_PATH, backup_dir=BASE_DIR / "backups",
    )


def _legacy_app_running() -> bool:
    try:
        with _urlopen("http://127.0.0.1:8766/api/", timeout=0.5) as r:
            return r.status == 200
    except Exception:
        return False


class ImportPathIn(BaseModel):
    path: str


class ImportRunIn(BaseModel):
    path: str
    include: Dict[str, bool] = {}
    connect_folder: bool = True


@api.get("/import/detect")
def import_detect():
    found = []
    for folder in _importer.candidate_folders(os.environ.get("APPDATA") or "", exclude=BASE_DIR):
        try:
            found.append(_importer.inspect_source(folder, this_install=BASE_DIR))
        except _importer.ImportFailure:
            continue
    return {"sources": found, "source_running": _legacy_app_running()}


@api.post("/import/inspect")
def import_inspect(body: ImportPathIn):
    try:
        info = _importer.inspect_source(Path(body.path), this_install=BASE_DIR)
    except _importer.ImportFailure as e:
        raise HTTPException(400, str(e))
    return {**info, "source_running": _legacy_app_running()}


@api.post("/import/run")
def import_run(body: ImportRunIn):
    try:
        with _db_lock:  # nothing else writes the database while it is being merged into
            result = _importer.run_import(
                Path(body.path), _import_dest(), body.include,
                connect_folder=body.connect_folder, this_install=BASE_DIR,
            )
    except _importer.ImportFailure as e:
        raise HTTPException(400, str(e))
    merge_cookie_folder()
    write_gdl_config()
    log.info("Imported from %s: %s", body.path, {k: v for k, v in result.items() if k != "backup"})
    return result


@api.get("/jobs")
def list_jobs(status: Optional[str] = None, limit: int = Query(200, le=1000)):
    if status:
        rows = db_all("SELECT * FROM jobs WHERE status=? ORDER BY created_at DESC LIMIT ?", (status, limit))
    else:
        rows = db_all("SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,))
    return [_job_public(r) for r in rows]


@api.get("/jobs/{job_id}")
def get_job(job_id: str):
    row = _job_row(job_id)
    if not row:
        raise HTTPException(404, "Job not found")
    return _job_public(row)


@api.get("/jobs/{job_id}/log")
def get_job_log(job_id: str):
    row = _job_row(job_id)
    if not row:
        raise HTTPException(404, "Job not found")
    raw = row.get("log_path") or ""
    # Path("") is "." and "exists", so a job with no log (queued, imported)
    # used to raise IsADirectoryError here.
    p = Path(raw) if raw else None
    return {"log": p.read_text(encoding="utf-8", errors="replace") if p and p.is_file() else ""}


_IMG_EXT = {".jpg", ".jpeg", ".jfif", ".png", ".gif", ".webp", ".bmp", ".avif", ".jxl", ".svg", ".heic", ".heif", ".tif", ".tiff"}
_VID_EXT = {".mp4", ".webm", ".mkv", ".mov", ".m4v", ".gifv", ".hevc", ".avi", ".wmv", ".flv", ".3gp", ".mpg", ".mpeg", ".ogv", ".m2ts", ".mts"}


def _custom_dest(opts: Optional[dict]) -> str:
    """A job's own destination folder (a Watch can have one), or "" for the normal download folder."""
    raw = str((opts or {}).get("dest_dir") or "").strip()
    if not raw:
        return ""
    try:
        p = Path(raw).expanduser()
    except Exception:
        return ""
    return str(p) if p.is_absolute() else ""


_watch_roots_cache: dict = {"at": 0.0, "roots": []}


def _watch_dest_roots() -> List[Path]:
    """The folders watches save to, so previews and "open folder" accept files there. Cached for a few
    seconds because every thumbnail asks."""
    now = time.monotonic()
    if now - _watch_roots_cache["at"] < 5:
        return _watch_roots_cache["roots"]
    roots: List[Path] = []
    try:
        for r in db_all("SELECT options_json FROM watches"):
            try:
                d = _custom_dest(json.loads(r.get("options_json") or "{}"))
            except ValueError:
                continue
            if d:
                roots.append(Path(d).resolve())
    except Exception:
        pass
    _watch_roots_cache.update(at=now, roots=roots)
    return roots


def _output_roots() -> List[Path]:
    roots = [Path(_abs_output(get_settings().get("output_dir")))]
    return [r.resolve() for r in roots if str(r)] + _watch_dest_roots()


def _under_output(p: Path) -> bool:
    try:
        rp = p.resolve()
    except Exception:
        return False
    for root in _output_roots():
        try:
            rp.relative_to(root)
            return True
        except ValueError:
            continue
    return False


def _resolve_recorded_file(p: Path) -> List[Path]:
    """The file(s) on disk that a recorded download path stands for.

    The path a downloader prints is not always the final name: yt-dlp-backed
    extractors can add a format tag before the extension, and a post-download
    conversion changes the extension. When the recorded name is gone, fall
    back to the media files beside it that start with the same name."""
    try:
        if p.is_file():
            return [p]
        parent = p.parent
        if not parent.is_dir():
            return []
        stem = p.stem
        same = [q for q in parent.iterdir()
                if q.name.startswith(stem + ".") and q.suffix.lower() in (_IMG_EXT | _VID_EXT) and q.is_file()]
    except OSError:
        return []
    # Prefer the file with the recorded extension, then the newest.
    same.sort(key=lambda q: (q.suffix.lower() != p.suffix.lower(), -q.stat().st_mtime))
    return same[:1]


def _scan_media(folder: Path, cap: int = 300) -> List[Path]:
    found: List[Path] = []
    try:
        for q in folder.rglob("*"):
            if q.suffix.lower() in (_IMG_EXT | _VID_EXT) and q.is_file():
                found.append(q)
                if len(found) >= cap * 4:
                    break
    except OSError:
        pass
    found.sort(key=lambda q: q.stat().st_mtime, reverse=True)
    return found[:cap]


@api.get("/jobs/{job_id}/files")
def job_files(job_id: str, limit: int = Query(60, le=300)):
    row = _job_row(job_id)
    if not row:
        raise HTTPException(404, "Job not found")
    # Read the exact files this job wrote (recorded as it ran) instead of
    # scanning dest_dir: a directory scan can't tell one job's files apart
    # from another's when they share a flat destination folder, and was
    # blanked out entirely whenever gallery-dl printed no subfolder.
    try:
        paths = json.loads(row.get("files_json") or "[]")
    except Exception:
        paths = []

    resolved: List[Path] = []
    seen = set()
    for raw in paths:
        for q in _resolve_recorded_file(Path(raw)):
            if str(q) not in seen:
                seen.add(str(q))
                resolved.append(q)

    # A run that found everything already saved writes no files. Show the files it skipped: those are what
    # was asked for. (Older jobs did not record them, so they fall back to the job's own folder, but only a
    # creator folder: a site folder holds everybody's pictures, and the newest of those are not this job's.)
    if not resolved and int(row.get("files_skipped") or 0) > 0:
        try:
            skipped = json.loads(row.get("skipped_json") or "[]")
        except ValueError:
            skipped = []
        for raw in skipped:
            for q in _resolve_recorded_file(Path(raw)):
                if str(q) not in seen:
                    seen.add(str(q))
                    resolved.append(q)
        if not resolved:
            dest = Path((row.get("dest_dir") or "").strip() or ".")
            try:
                rd = dest.resolve()
                depth = min((len(rd.relative_to(r).parts) for r in _output_roots() if rd.is_relative_to(r)), default=0)
                own_folder = dest.is_dir() and depth >= 2
            except (OSError, ValueError):
                own_folder = False
            if own_folder:
                resolved = _scan_media(dest)

    out = []
    for p in resolved:
        ext = p.suffix.lower()
        kind = "image" if ext in _IMG_EXT else ("video" if ext in _VID_EXT else None)
        if not kind or not _under_output(p):
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        out.append({"name": p.name, "path": str(p), "kind": kind,
                    "size": st.st_size, "mtime": st.st_mtime})
    out.sort(key=lambda f: f["mtime"], reverse=True)
    return {"files": out[:limit], "count": len(out), "root": row.get("dest_dir") or ""}


# ── Library: an index of the download folder ────────────────────────────────
# The download folder is walked into a SQLite table (lib_files), so listing,
# searching, sorting and grouping a very large library is a query, not a walk.
# The index is kept fresh three ways: every file operation below updates it
# directly, a background rescan runs while the Library page is open (and after
# a download finishes), and "refresh" forces one. Favorites, tags and the
# creator/series captured at download time live in their own tables, keyed by
# path, and follow a file when the app moves or renames it.
_LIB_SKIP_DIRS = {"thumbs", "$recycle.bin", "system volume information"}
_LIB_RESCAN_AFTER = 10.0  # seconds between background rescans while the page is polling
_lib_state: Dict = {"version": 0, "scanning": False, "scanned_at": 0.0, "root": "", "dirty": True}
_lib_scan_lock = threading.Lock()


def _library_root() -> Path:
    return Path(_abs_output(get_settings().get("output_dir"))).resolve()


def _lib_natural(name: str) -> str:
    """Sort key where img2 comes before img10, like a file manager."""
    return re.sub(r"\d+", lambda m: m.group().zfill(10), name.lower())


def _lib_rel(root: str, folder: str) -> str:
    rel = os.path.relpath(folder, root).replace(os.sep, "/")
    return "" if rel == "." else rel


def _lib_inside(root: str, p: str) -> bool:
    rn = os.path.normcase(root).rstrip("\\/")
    pn = os.path.normcase(os.path.normpath(p))
    return pn == rn or pn.startswith(rn + os.sep)


def _lib_confine(raw: str, *, allow_root: bool = False, root: Optional[str] = None) -> str:
    """A client-supplied path, normalised, and proven to be inside the download folder.
    Pass `root` when confining many paths, so the setting is read once."""
    root = root or str(_library_root())
    p = os.path.normpath(raw or "")
    if not raw or not _lib_inside(root, p) or (not allow_root and os.path.normcase(p) == os.path.normcase(root)):
        raise HTTPException(400, "Path is outside the download folder")
    return p


def _clean_rel(folder: str) -> str:
    rel = (folder or "").replace("\\", "/").strip("/")
    if ".." in rel.split("/"):
        raise HTTPException(400, "Bad folder")
    return rel


_SERIES_TAIL = re.compile(r"[\s_.\-]*[\(\[]?\d+[\)\]]?$")


def _lib_guess_series(stem: str) -> str:
    """`Ubel (3)` and `Ubel_03` both belong to the series `Ubel`."""
    base = _SERIES_TAIL.sub("", stem).strip(" _.-")
    return base if len(base) >= 3 and base != stem else ""


def _lib_meta_from_sidecar(d: dict) -> Tuple[str, str, str]:
    def text(v) -> str:
        if isinstance(v, str):
            return v.strip()
        if isinstance(v, dict):
            for k in ("name", "username", "nick", "title"):
                if isinstance(v.get(k), str) and v[k].strip():
                    return v[k].strip()
        return ""

    def first(*keys: str) -> str:
        for k in keys:
            t = text(d.get(k))
            if t:
                return t
        return ""

    return (first("category"),
            first("username", "user", "author", "uploader", "channel", "subreddit", "blog_name", "artist", "creator")[:80],
            first("title", "album", "gallery", "series", "manga", "collection", "set", "board")[:100])


def _lib_read_sidecar(media: str) -> Optional[Tuple[str, str, str]]:
    try:
        with open(media + ".json", "rb") as fh:
            raw = fh.read(1_000_000)
        d = json.loads(raw.decode("utf-8", "replace"))
        return _lib_meta_from_sidecar(d) if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def _lib_meta_put(media: str, site: str, creator: str, series: str) -> None:
    """Remember where a file came from. Sidecars are deleted after a download unless the
    user keeps them, so the grouping data is captured here, before that happens."""
    if not (site or creator or series):
        return
    p = os.path.normpath(media)
    db_run("INSERT OR REPLACE INTO lib_meta (path, site, creator, series) VALUES (?,?,?,?)", (p, site, creator, series))
    db_run("UPDATE lib_files SET site=?, creator=?, series=?, meta_src='job', hay=lower(name||' '||folder||' '||?||' '||?||' '||?) WHERE path=?",
           (site, creator, series, site, creator, series, p))
    _lib_state["dirty"] = True


def _lib_walk(base: str, root: str) -> Tuple[List[tuple], List[str]]:
    files: List[tuple] = []
    dirs: List[str] = []
    stack = [base]
    while stack:
        cur = stack.pop()
        try:
            entries = list(os.scandir(cur))
        except OSError:
            continue
        names = {e.name for e in entries}
        rel_cur = _lib_rel(root, cur)
        for e in entries:
            try:
                if e.is_dir(follow_symlinks=False):
                    if e.name.startswith(".") or e.name.lower() in _LIB_SKIP_DIRS:
                        continue
                    stack.append(e.path)
                    dirs.append(_lib_rel(root, e.path))
                    continue
                ext = os.path.splitext(e.name)[1].lower()
                kind = "image" if ext in _IMG_EXT else ("video" if ext in _VID_EXT else None)
                if not kind:
                    continue
                st = e.stat()
                files.append((os.path.normpath(e.path), rel_cur, e.name, ext, kind, st.st_size, st.st_mtime,
                              (e.name + ".json") in names))
            except OSError:
                continue
    return files, dirs


def _lib_row(root: str, f: tuple, known: Optional[tuple]) -> tuple:
    path, folder, name, ext, kind, size, mtime, has_sidecar = f
    site = creator = series = ""
    src = ""
    if known:
        (site, creator, series), src = known, "job"
    elif has_sidecar:
        got = _lib_read_sidecar(path)
        if got and any(got):
            (site, creator, series), src = got, "sidecar"
    if not src:
        parts = folder.split("/") if folder else []
        site = parts[0] if parts else ""
        creator = parts[1] if len(parts) > 1 else ""
        series = _lib_guess_series(os.path.splitext(name)[0])
        src = "folder"
    hay = f"{name} {folder} {site} {creator} {series}".lower()
    return (path, folder, name, ext, kind, size, mtime, _lib_natural(name), hay, site, creator, series, src)


_LIB_INSERT = ("INSERT OR REPLACE INTO lib_files (path, folder, name, ext, kind, size, mtime, name_key, hay, "
               "site, creator, series, meta_src) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)")


def _library_sync(sub: Optional[str] = None) -> bool:
    """Bring the index in line with the disk, for the whole download folder or one
    path inside it. Returns True when anything changed."""
    with _lib_scan_lock:
        _lib_state["scanning"] = True
        try:
            root = str(_library_root())
            if not os.path.isdir(root):
                return False  # a missing drive must not wipe favorites and tags
            base = os.path.normpath(sub) if sub else root
            is_file = os.path.isfile(base)
            if is_file:
                ext = os.path.splitext(base)[1].lower()
                kind = "image" if ext in _IMG_EXT else ("video" if ext in _VID_EXT else None)
                try:
                    st = os.stat(base)
                except OSError:
                    kind = None
                files = []
                if kind:
                    files.append((base, _lib_rel(root, os.path.dirname(base)), os.path.basename(base), ext, kind,
                                  st.st_size, st.st_mtime, os.path.isfile(base + ".json")))
                dirs: List[str] = []
            elif os.path.isdir(base):
                files, dirs = _lib_walk(base, root)
            else:
                files, dirs = [], []

            prefix = base + os.sep
            with _db_lock:
                c = _conn()
                try:
                    if base == root:
                        old_rows = c.execute("SELECT path, size, mtime FROM lib_files").fetchall()
                    else:
                        old_rows = c.execute("SELECT path, size, mtime FROM lib_files WHERE path = ? OR substr(path, 1, ?) = ?",
                                             (base, len(prefix), prefix)).fetchall()
                    known_meta = {r["path"]: (r["site"], r["creator"], r["series"])
                                  for r in c.execute("SELECT path, site, creator, series FROM lib_meta")}
                finally:
                    c.close()
            old = {r["path"]: (r["size"], r["mtime"]) for r in old_rows}
            seen = set()
            writes: List[tuple] = []
            for f in files:
                seen.add(f[0])
                cur = old.get(f[0])
                if cur is not None and cur[0] == f[5] and abs(cur[1] - f[6]) < 0.001:
                    continue
                writes.append(_lib_row(root, f, known_meta.get(f[0])))
            gone = [p for p in old if p not in seen]

            changed = bool(writes or gone)
            with _db_lock:
                c = _conn()
                try:
                    if writes:
                        c.executemany(_LIB_INSERT, writes)
                        # A file that changed on disk is a different file: its cached hashes are stale.
                        c.executemany("UPDATE lib_files SET qhash='', fhash='' WHERE path=?",
                                      [(w[0],) for w in writes if w[0] in old])
                    for i in range(0, len(gone), 500):
                        chunk = gone[i:i + 500]
                        marks = ",".join("?" * len(chunk))
                        for table in ("lib_files", "lib_favs", "lib_tags", "lib_meta"):
                            c.execute(f"DELETE FROM {table} WHERE path IN ({marks})", chunk)
                    if not is_file:
                        rel_base = _lib_rel(root, base)
                        if base == root:
                            before = {r[0] for r in c.execute("SELECT rel FROM lib_dirs")}
                            c.execute("DELETE FROM lib_dirs")
                            new_dirs = set(dirs)
                        else:
                            before = {r[0] for r in c.execute("SELECT rel FROM lib_dirs WHERE rel = ? OR substr(rel, 1, ?) = ?",
                                                              (rel_base, len(rel_base) + 1, rel_base + "/"))}
                            c.execute("DELETE FROM lib_dirs WHERE rel = ? OR substr(rel, 1, ?) = ?",
                                      (rel_base, len(rel_base) + 1, rel_base + "/"))
                            new_dirs = set(dirs) | ({rel_base} if os.path.isdir(base) else set())
                        c.executemany("INSERT OR IGNORE INTO lib_dirs (rel) VALUES (?)", [(d,) for d in new_dirs])
                        changed = changed or before != new_dirs
                    c.commit()
                finally:
                    c.close()
            if changed:
                _lib_state["version"] += 1
            return changed
        finally:
            _lib_state.update(scanning=False, scanned_at=time.monotonic(), dirty=False, root=str(_library_root()))


def _library_ensure() -> None:
    """The first look at a download folder (or a changed one) scans before answering."""
    if _lib_state["root"] != str(_library_root()) or not _lib_state["scanned_at"]:
        _library_sync()


def _library_kick() -> None:
    """Rescan in the background when the index is stale. Cheap to call often."""
    if _lib_state["scanning"]:
        return
    stale = time.monotonic() - _lib_state["scanned_at"] > _LIB_RESCAN_AFTER
    if _lib_state["dirty"] or stale:
        threading.Thread(target=_library_sync, name="library-scan", daemon=True).start()


# ── queries ─────────────────────────────────────────────────────────────────
_LIB_GROUPS = {
    "date": "strftime('%Y-%m', f.mtime, 'unixepoch', 'localtime')",
    "folder": "f.folder", "creator": "f.creator", "series": "f.series", "site": "f.site", "type": "f.kind",
}
_LIB_SORTS = {  # key -> (columns, default order)
    "mtime": ("f.mtime", "desc"), "size": ("f.size", "desc"), "name": ("f.name_key", "asc"),
    "type": ("f.ext, f.name_key", "asc"), "folder": ("f.folder, f.name_key", "asc"),
}
_LIB_SORT_ALIAS = {"newest": ("mtime", "desc"), "oldest": ("mtime", "asc")}


def _lib_like(text: str) -> str:
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _lib_where(folder: str, direct: bool, kind: str, q: str, place: str, tag: str) -> Tuple[str, dict]:
    w: List[str] = []
    a: dict = {}
    if folder:
        a["f"] = folder
        if direct:
            w.append("f.folder = :f")
        else:
            w.append("(f.folder = :f OR substr(f.folder, 1, :n) = :p)")
            a.update(p=folder + "/", n=len(folder) + 1)
    elif direct:
        w.append("f.folder = ''")
    if kind in ("image", "video"):
        w.append("f.kind = :k")
        a["k"] = kind
    needle = (q or "").strip().lower()
    if needle:
        w.append("(f.hay LIKE :q ESCAPE '\\' OR EXISTS (SELECT 1 FROM lib_tags tq WHERE tq.path = f.path AND tq.tag LIKE :q ESCAPE '\\'))")
        a["q"] = _lib_like(needle)
    if place == "favorites":
        w.append("EXISTS (SELECT 1 FROM lib_favs v WHERE v.path = f.path)")
    elif place == "recent":
        w.append("f.mtime >= :since")
        a["since"] = time.time() - 7 * 86400
    if tag:
        w.append("EXISTS (SELECT 1 FROM lib_tags tg WHERE tg.path = f.path AND tg.tag = :tag COLLATE NOCASE)")
        a["tag"] = tag
    return (" WHERE " + " AND ".join(w)) if w else "", a


def _lib_order(sort: str, order: str, group: str) -> Tuple[str, str]:
    """(group key expression, ORDER BY clause)."""
    if sort in _LIB_SORT_ALIAS:
        sort, order = _LIB_SORT_ALIAS[sort]
    cols, default = _LIB_SORTS.get(sort, _LIB_SORTS["mtime"])
    direction = "DESC" if (order or default).lower() == "desc" else "ASC"
    ordered = ", ".join(f"{c.strip()} {direction}" for c in cols.split(","))
    gk = _LIB_GROUPS.get(group, "''")
    if group == "date":
        head = "gk DESC, "
    elif group in _LIB_GROUPS:
        head = "(gk = ''), gk COLLATE NOCASE, "
    else:
        head = ""
    return gk, f" ORDER BY {head}{ordered}, f.path"


_LIB_COLS = ("f.path, f.name, f.kind, f.size, f.mtime, f.folder, f.ext, f.site, f.creator, f.series, "
             "EXISTS (SELECT 1 FROM lib_favs v WHERE v.path = f.path) AS fav, "
             "(SELECT group_concat(t.tag, char(31)) FROM lib_tags t WHERE t.path = f.path) AS tags")


def _lib_item(r: dict) -> dict:
    return {
        "path": r["path"], "name": r["name"], "kind": r["kind"], "size": r["size"], "mtime": r["mtime"],
        "folder": r["folder"], "ext": r["ext"], "site": r["site"], "creator": r["creator"], "series": r["series"],
        "fav": bool(r["fav"]), "tags": sorted(r["tags"].split("\x1f"), key=str.lower) if r.get("tags") else [],
        **({"g": r["gk"]} if r.get("gk") else {}),
    }


def _lib_select(folder, view, kind, q, place, tag, sort, order, group):
    folder = _clean_rel(folder)
    direct = view == "folders" and place == "all" and not (q or "").strip() and not tag
    where, args = _lib_where(folder, direct, kind, q, place, tag)
    gk, order_sql = _lib_order(sort, order, group if not direct else "none")
    return folder, direct, where, args, gk, order_sql


@api.get("/library")
def library_list(
    folder: str = "", view: str = "folders", kind: str = "all", sort: str = "mtime", order: str = "",
    group: str = "none", q: str = "", place: str = "all", tag: str = "",
    offset: int = Query(0, ge=0), limit: int = Query(200, ge=1, le=2000), refresh: bool = False,
):
    if refresh:
        _library_sync()
    else:
        _library_ensure()
        _library_kick()
    folder, direct, where, args, gk, order_sql = _lib_select(folder, view, kind, q, place, tag, sort, order, group)
    root = str(_library_root())

    # What the scope holds, by kind, ignoring the kind filter itself (for the filter chips).
    base_where, base_args = _lib_where(folder, False, "all", q, place, tag)  # chips count the whole subtree
    counts = {"image": 0, "video": 0}
    scope_size = 0
    for r in db_all(f"SELECT f.kind AS kind, COUNT(*) AS n, COALESCE(SUM(f.size), 0) AS s FROM lib_files f{base_where} GROUP BY f.kind", base_args):
        counts[r["kind"]] = r["n"]
        scope_size += r["s"]
    # Under a search the folder-wide totals do not apply; the "scope" is the whole subtree.
    whole = _lib_where(folder, False, "all", "", "all", "")
    scope_total = db_one(f"SELECT COUNT(*) AS n, COALESCE(SUM(f.size), 0) AS s FROM lib_files f{whole[0]}", whole[1]) or {"n": 0, "s": 0}

    total_row = db_one(f"SELECT COUNT(*) AS n, COALESCE(SUM(f.size), 0) AS s FROM lib_files f{where}", args) or {"n": 0, "s": 0}

    groups: List[dict] = []
    if gk != "''":
        group_order = "gk DESC" if group == "date" else "(gk = '') , gk COLLATE NOCASE"
        for r in db_all(f"SELECT {gk} AS gk, COUNT(*) AS n FROM lib_files f{where} GROUP BY gk ORDER BY {group_order}", args):
            groups.append({"key": r["gk"], "count": r["n"]})

    folders: List[dict] = []
    if direct:
        prefix = folder + "/" if folder else ""
        kids: Dict[str, dict] = {}
        for d in db_all("SELECT rel FROM lib_dirs"):
            rel = d["rel"]
            if rel.startswith(prefix) and rel != folder and "/" not in rel[len(prefix):]:
                kids[rel] = {"name": rel[len(prefix):], "rel": rel, "count": 0, "size": 0, "cover": "", "cover_mtime": 0.0}
        sub_where, sub_args = _lib_where(folder, False, kind, "", "all", "")
        for r in db_all(
            "SELECT folder, cnt, tot, path, mtime FROM ("
            " SELECT f.folder AS folder, f.path AS path, f.mtime AS mtime,"
            "  COUNT(*) OVER (PARTITION BY f.folder) AS cnt, SUM(f.size) OVER (PARTITION BY f.folder) AS tot,"
            "  ROW_NUMBER() OVER (PARTITION BY f.folder ORDER BY f.mtime DESC) AS rn"
            f" FROM lib_files f{sub_where}) WHERE rn = 1", sub_args,
        ):
            if r["folder"] == folder:
                continue
            child = prefix + r["folder"][len(prefix):].split("/", 1)[0]
            k = kids.get(child)
            if k is None:
                continue
            k["count"] += r["cnt"]
            k["size"] += r["tot"]
            if r["mtime"] > k["cover_mtime"]:
                k["cover_mtime"], k["cover"] = r["mtime"], r["path"]
        folders = sorted(kids.values(), key=lambda k: _lib_natural(k["name"]))
        if kind != "all":
            folders = [k for k in folders if k["count"]]
        for k in folders:
            k.pop("cover_mtime")
            k["path"] = os.path.normpath(os.path.join(root, k["rel"]))

    rows = db_all(
        f"SELECT {_LIB_COLS}, {gk} AS gk FROM lib_files f{where}{order_sql} LIMIT :limit OFFSET :offset",
        {**args, "limit": limit, "offset": offset},
    )
    return {
        "root": root, "folder": folder, "folders": folders, "groups": groups, "version": _lib_state["version"],
        "total": total_row["n"], "total_size": total_row["s"], "counts": counts, "scope_size": scope_total["s"],
        "scope_count": scope_total["n"], "items": [_lib_item(r) for r in rows],
        "folder_exists": not folder or bool(db_one("SELECT 1 AS x FROM lib_dirs WHERE rel=?", (folder,))),
    }


@api.get("/library/paths")
def library_paths(
    folder: str = "", view: str = "folders", kind: str = "all", sort: str = "mtime", order: str = "",
    group: str = "none", q: str = "", place: str = "all", tag: str = "",
):
    """Every path a listing holds, in its order, so Select all and Shift-select work past what is loaded."""
    _library_ensure()
    folder, direct, where, args, gk, order_sql = _lib_select(folder, view, kind, q, place, tag, sort, order, group)
    rows = db_all(f"SELECT f.path AS path, {gk} AS gk FROM lib_files f{where}{order_sql} LIMIT 100000", args)
    return {"paths": [r["path"] for r in rows]}


@api.get("/library/status")
def library_status():
    """Polled by the page. Starts a background rescan when the index is stale and reports a
    version that changes whenever the library does, so the page knows when to reload."""
    _library_ensure()
    _library_kick()
    return {"version": _lib_state["version"], "scanning": _lib_state["scanning"]}


@api.get("/library/tree")
def library_tree():
    _library_ensure()
    counts = {r["folder"]: r["n"] for r in db_all("SELECT folder, COUNT(*) AS n FROM lib_files GROUP BY folder")}
    dirs = [d["rel"] for d in db_all("SELECT rel FROM lib_dirs")]
    for rel in counts:  # a folder the walk saw only through its files
        if rel and rel not in dirs:
            dirs.append(rel)
    tags = db_all("SELECT MIN(tag) AS tag, COUNT(*) AS n FROM lib_tags GROUP BY lower(tag) ORDER BY lower(tag)")
    fav = db_one("SELECT COUNT(*) AS n FROM lib_favs v JOIN lib_files f ON f.path = v.path") or {"n": 0}
    recent = db_one("SELECT COUNT(*) AS n FROM lib_files WHERE mtime >= ?", (time.time() - 7 * 86400,)) or {"n": 0}
    total = db_one("SELECT COUNT(*) AS n FROM lib_files") or {"n": 0}
    return {
        "root": str(_library_root()), "version": _lib_state["version"], "total": total["n"],
        "favorites": fav["n"], "recent": recent["n"], "root_count": counts.get("", 0),
        "dirs": [{"rel": d, "count": counts.get(d, 0)} for d in sorted(dirs, key=_lib_natural)],
        "tags": [{"tag": t["tag"], "count": t["n"]} for t in tags],
    }


@api.get("/library/folders")
def library_folders():
    """Every folder under the download folder, for the Move dialog."""
    _library_ensure()
    rels = {d["rel"] for d in db_all("SELECT rel FROM lib_dirs")}
    return {"root": str(_library_root()), "folders": sorted(rels, key=_lib_natural)}


@api.get("/library/info")
def library_info(path: str):
    p = _lib_confine(path)
    row = db_one(f"SELECT {_LIB_COLS} FROM lib_files f WHERE f.path = ?", (p,))
    if not row:
        raise HTTPException(404, "Not in the library")
    info = _lib_item(row)
    try:
        info["ctime"] = os.stat(p).st_ctime
    except OSError:
        pass
    if info["kind"] == "image":
        try:
            _ensure_heif_opener()
            from PIL import Image
            with Image.open(p) as im:
                info["width"], info["height"] = im.size
        except Exception:
            pass
    return info


# ── changing things ─────────────────────────────────────────────────────────
_BAD_NAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def _lib_good_name(name: str) -> str:
    n = _BAD_NAME_CHARS.sub("", name or "").strip().rstrip(". ")
    if not n or n in (".", "..") or n.split(".")[0].lower() in _RESERVED:
        raise HTTPException(400, "That name can not be used")
    return n[:200]


def _unique_target(folder, name: str) -> Path:
    folder = Path(folder)
    target = folder / name
    if not target.exists():
        return target
    stem, suffix = Path(name).stem, Path(name).suffix
    n = 1
    while True:
        cand = folder / f"{stem} ({n}){suffix}"
        if not cand.exists():
            return cand
        n += 1


def _lib_remap_paths(old: str, new: str, is_dir: bool) -> None:
    """After a file or folder moved, point everything that remembers its path at the new one."""
    jobs = db_all("SELECT id, files_json, dest_dir FROM jobs WHERE (files_json IS NOT NULL AND files_json != '[]') OR dest_dir != ''")
    oldn = os.path.normcase(old)

    def swap(p: str) -> str:
        pn = os.path.normcase(os.path.normpath(p)) if p else ""
        if pn == oldn:
            return new
        if is_dir and p and pn.startswith(oldn + os.sep):
            return new + os.path.normpath(p)[len(old):]
        return p

    for row in jobs:
        try:
            files = json.loads(row["files_json"] or "[]")
        except Exception:
            files = []
        fixed = [swap(f) for f in files]
        dest = swap(row["dest_dir"] or "")
        if fixed != files or dest != (row["dest_dir"] or ""):
            db_run("UPDATE jobs SET files_json=?, dest_dir=? WHERE id=?", (json.dumps(fixed), dest, row["id"]))

    with _db_lock:
        c = _conn()
        try:
            for table in ("lib_favs", "lib_tags", "lib_meta"):
                if is_dir:
                    c.execute(f"UPDATE {table} SET path = ? || substr(path, ?) WHERE substr(path, 1, ?) = ?",
                              (new, len(old) + 1, len(old) + 1, old + os.sep))
                c.execute(f"UPDATE OR REPLACE {table} SET path = ? WHERE path = ?", (new, old))
            c.commit()
        finally:
            c.close()


def _lib_move_one(src: str, dst: str) -> None:
    """Move a file or folder to an exact target, taking its metadata sidecar and everything
    the app remembers about it along."""
    root = str(_library_root())
    is_dir = os.path.isdir(src)
    if os.path.normcase(src) != os.path.normcase(dst) and os.path.exists(dst):
        raise FileExistsError(os.path.basename(dst))
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.move(src, dst)
    if not is_dir and os.path.isfile(src + ".json"):
        shutil.move(src + ".json", dst + ".json")
    _lib_remap_paths(src, dst, is_dir)
    # Forget the old location, learn the new one.
    db_run("DELETE FROM lib_files WHERE path = ? OR substr(path, 1, ?) = ?", (src, len(src) + 1, src + os.sep))
    if is_dir:
        rel = _lib_rel(root, src)
        db_run("DELETE FROM lib_dirs WHERE rel = ? OR substr(rel, 1, ?) = ?", (rel, len(rel) + 1, rel + "/"))
    _library_sync(dst)


class LibraryPasteIn(BaseModel):
    paths: List[str]
    dest: str = ""         # folder under the download folder; "" is the folder itself
    new_folder: str = ""   # optional folder to create inside dest
    op: str = "move"       # move | copy


def _chunks(items: list, n: int = 500):
    for i in range(0, len(items), n):
        yield items[i:i + n]


def _lib_dest_dir(dest: str, new_folder: str) -> str:
    root = str(_library_root())
    rel = _clean_rel(dest)
    d = os.path.normpath(os.path.join(root, rel)) if rel else root
    if not _lib_inside(root, d):
        raise HTTPException(400, "Folder is outside the download folder")
    name = _BAD_NAME_CHARS.sub("", new_folder or "").strip().strip(".")
    if name:
        d = os.path.join(d, name)
    try:
        os.makedirs(d, exist_ok=True)
    except OSError as e:
        raise HTTPException(400, f"Could not create the folder: {e}")
    return d


def _lib_paste(body: LibraryPasteIn) -> dict:
    dest_dir = _lib_dest_dir(body.dest, body.new_folder)
    root = str(_library_root())
    copy = body.op == "copy"
    moved: List[dict] = []
    errors: List[str] = []
    for raw in body.paths:
        try:
            src = _lib_confine(raw, root=root)
            if not os.path.exists(src):
                raise FileNotFoundError(raw)
        except (HTTPException, OSError):
            errors.append(f"{os.path.basename(raw)}: not in the download folder")
            continue
        if os.path.isdir(src) and _lib_inside(src, dest_dir):
            errors.append(f"{os.path.basename(src)}: can not go inside itself")
            continue
        if not copy and os.path.normcase(os.path.dirname(src)) == os.path.normcase(dest_dir):
            continue
        target = str(_unique_target(dest_dir, os.path.basename(src)))
        try:
            if copy:
                if os.path.isdir(src):
                    shutil.copytree(src, target)
                else:
                    shutil.copy2(src, target)
                    if os.path.isfile(src + ".json"):
                        shutil.copy2(src + ".json", target + ".json")
                _library_sync(target)
            else:
                _lib_move_one(src, target)
        except OSError as e:
            errors.append(f"{os.path.basename(src)}: {e}")
            continue
        moved.append({"from": src, "to": target})
    if moved:
        _library_sync(dest_dir)
    return {"moved": moved, "errors": errors, "dest": dest_dir}


@api.post("/library/paste")
def library_paste(body: LibraryPasteIn):
    return _lib_paste(body)


@api.post("/library/move")
def library_move(body: LibraryPasteIn):
    body.op = "move"
    return _lib_paste(body)


class LibraryRenameIn(BaseModel):
    path: str
    name: str


@api.post("/library/rename")
def library_rename(body: LibraryRenameIn):
    src = _lib_confine(body.path)
    if not os.path.exists(src):
        raise HTTPException(404, "Not found")
    name = _lib_good_name(body.name)
    dst = os.path.join(os.path.dirname(src), name)
    same_but_case = os.path.normcase(src) == os.path.normcase(dst) and src != dst
    if not same_but_case and os.path.exists(dst):
        raise HTTPException(409, "Something with that name is already here")
    try:
        _lib_move_one(src, dst)
    except OSError as e:
        raise HTTPException(400, str(e))
    return {"from": src, "to": dst, "name": name}


class LibraryRelocateIn(BaseModel):
    items: List[dict]  # [{from, to}]


@api.post("/library/relocate")
def library_relocate(body: LibraryRelocateIn):
    """Put things back at exact paths. This is what Undo calls."""
    done: List[dict] = []
    errors: List[str] = []
    for it in body.items:
        try:
            src, dst = _lib_confine(str(it.get("from", ""))), _lib_confine(str(it.get("to", "")))  # a handful at most
            _lib_move_one(src, dst)
            done.append({"from": src, "to": dst})
        except (HTTPException, OSError) as e:
            errors.append(f"{os.path.basename(str(it.get('from', '')))}: {getattr(e, 'detail', e)}")
    return {"moved": done, "errors": errors}


class LibraryMkdirIn(BaseModel):
    parent: str = ""
    name: str = ""


@api.post("/library/mkdir")
def library_mkdir(body: LibraryMkdirIn):
    root = str(_library_root())
    rel = _clean_rel(body.parent)
    parent = os.path.normpath(os.path.join(root, rel)) if rel else root
    if not _lib_inside(root, parent):
        raise HTTPException(400, "Folder is outside the download folder")
    name = _lib_good_name(body.name) if body.name.strip() else "New folder"
    target = str(_unique_target(parent, name))
    try:
        os.makedirs(target)
    except OSError as e:
        raise HTTPException(400, str(e))
    _library_sync(target)
    return {"path": target, "rel": _lib_rel(root, target), "name": os.path.basename(target)}


# Moving things to the Recycle Bin. On Windows that is the shell's own delete-with-undo,
# so it appears in the real Recycle Bin and can be restored from there.
def _recycle(paths: List[str]) -> None:
    sandbox = os.environ.get("FOLDREEL_TRASH_DIR")
    if sandbox:  # tests: never touch the real bin
        os.makedirs(sandbox, exist_ok=True)
        for p in paths:
            shutil.move(p, str(_unique_target(sandbox, os.path.basename(p))))
        return
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class SHFILEOPSTRUCTW(ctypes.Structure):
            _fields_ = [
                ("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", ctypes.c_void_p), ("pTo", ctypes.c_void_p),
                ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", wintypes.BOOL),
                ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", ctypes.c_void_p),
            ]

        too_long = [p for p in paths if len(p) >= 255]
        if too_long:  # the shell would delete these for good instead of recycling them
            raise OSError("The path is too long for the Recycle Bin")
        buf = ctypes.create_unicode_buffer("\0".join(paths) + "\0\0")
        op = SHFILEOPSTRUCTW()
        op.wFunc = 3  # FO_DELETE
        op.pFrom = ctypes.cast(buf, ctypes.c_void_p)
        op.fFlags = 0x0040 | 0x0010 | 0x0004 | 0x0400  # ALLOWUNDO | NOCONFIRMATION | SILENT | NOERRORUI
        rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
        if rc != 0 or op.fAnyOperationsAborted:
            raise OSError(f"Could not move to the Recycle Bin (code {rc})")
        return
    trash = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "Trash"
    (trash / "files").mkdir(parents=True, exist_ok=True)
    (trash / "info").mkdir(parents=True, exist_ok=True)
    for p in paths:
        target = _unique_target(trash / "files", os.path.basename(p))
        (trash / "info" / (target.name + ".trashinfo")).write_text(
            f"[Trash Info]\nPath={p}\nDeletionDate={datetime.now().strftime('%Y-%m-%dT%H:%M:%S')}\n", encoding="utf-8")
        shutil.move(p, str(target))


class LibraryDeleteIn(BaseModel):
    paths: List[str]
    mode: str = "recycle"  # recycle | permanent


@api.post("/library/delete")
def library_delete(body: LibraryDeleteIn):
    permanent = body.mode == "permanent"
    root = str(_library_root())
    targets: List[str] = []
    errors: List[str] = []
    for raw in body.paths:
        try:
            p = _lib_confine(raw, root=root)
        except HTTPException:
            errors.append(f"{os.path.basename(raw)}: not in the download folder")
            continue
        if not os.path.exists(p):
            errors.append(f"{os.path.basename(p)}: already gone")
            continue
        targets.append(p)
    # A folder and something inside it are one delete.
    targets = [p for p in targets if not any(q != p and _lib_inside(q, p) for q in targets)]
    deleted: List[str] = []
    for p in targets:
        group = [p] + ([p + ".json"] if os.path.isfile(p) and os.path.isfile(p + ".json") else [])
        try:
            if permanent:
                for g in group:
                    shutil.rmtree(g) if os.path.isdir(g) else os.remove(g)
            else:
                _recycle(group)
        except OSError as e:
            errors.append(f"{os.path.basename(p)}: {e}")
            continue
        deleted.append(p)
        rel = _lib_rel(root, p)
        with _db_lock:
            c = _conn()
            try:
                for table in ("lib_files", "lib_favs", "lib_tags", "lib_meta"):
                    c.execute(f"DELETE FROM {table} WHERE path = ? OR substr(path, 1, ?) = ?", (p, len(p) + 1, p + os.sep))
                c.execute("DELETE FROM lib_dirs WHERE rel = ? OR substr(rel, 1, ?) = ?", (rel, len(rel) + 1, rel + "/"))
                c.commit()
            finally:
                c.close()
    if deleted:
        _lib_state["version"] += 1
    return {"deleted": deleted, "errors": errors, "mode": "permanent" if permanent else "recycle"}


class LibraryFavIn(BaseModel):
    paths: List[str]
    value: bool = True


@api.post("/library/favorite")
def library_favorite(body: LibraryFavIn):
    root = str(_library_root())
    paths = [_lib_confine(p, root=root) for p in body.paths]
    with _db_lock:
        c = _conn()
        try:
            known = {r["path"] for chunk in _chunks(paths) for r in c.execute(
                f"SELECT path FROM lib_files WHERE path IN ({','.join('?' * len(chunk))})", chunk)}
            for p in paths:
                if p not in known:
                    continue
                if body.value:
                    c.execute("INSERT OR IGNORE INTO lib_favs (path, added_at) VALUES (?,?)", (p, _now()))
                else:
                    c.execute("DELETE FROM lib_favs WHERE path = ?", (p,))
            c.commit()
        finally:
            c.close()
    _lib_state["version"] += 1
    return {"count": len(paths)}


class LibraryTagsIn(BaseModel):
    paths: List[str]
    add: List[str] = []
    remove: List[str] = []


def _lib_tag(t: str) -> str:
    return re.sub(r"[\x00-\x1f]", "", t or "").strip()[:40]


@api.post("/library/tags")
def library_tags(body: LibraryTagsIn):
    root = str(_library_root())
    paths = [_lib_confine(p, root=root) for p in body.paths]
    add = [t for t in dict.fromkeys(_lib_tag(t) for t in body.add) if t]
    remove = [t for t in dict.fromkeys(_lib_tag(t) for t in body.remove) if t]
    with _db_lock:
        c = _conn()
        try:
            known = {r["path"] for chunk in _chunks(paths) for r in c.execute(
                f"SELECT path FROM lib_files WHERE path IN ({','.join('?' * len(chunk))})", chunk)}
            for p in paths:
                if p not in known:
                    continue
                for t in remove:
                    c.execute("DELETE FROM lib_tags WHERE path = ? AND tag = ? COLLATE NOCASE", (p, t))
                for t in add:
                    c.execute("INSERT OR IGNORE INTO lib_tags (path, tag) VALUES (?,?)", (p, t))
            c.commit()
        finally:
            c.close()
    _lib_state["version"] += 1
    return {"count": len(paths)}


# ── duplicates ──────────────────────────────────────────────────────────────
def _lib_hash(path: str, full: bool) -> str:
    h = hashlib.sha1()
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            if full or size <= 262144:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    h.update(chunk)
            else:  # the two ends and the length tell almost every pair of different files apart
                h.update(fh.read(131072))
                fh.seek(max(0, size - 131072))
                h.update(fh.read(131072))
                h.update(str(size).encode())
    except OSError:
        return ""
    return h.hexdigest()


@api.get("/library/duplicates")
def library_duplicates(limit: int = Query(300, ge=1, le=2000)):
    """Files whose contents are identical. Same size first, then a cheap hash of the ends,
    then a full hash only for what still matches; every hash is cached in the index."""
    _library_ensure()
    rows = db_all(
        "SELECT path, size, qhash, fhash FROM lib_files WHERE size > 0 AND size IN "
        "(SELECT size FROM lib_files WHERE size > 0 GROUP BY size HAVING COUNT(*) > 1)")
    by_size: Dict[int, List[dict]] = {}
    for r in rows:
        by_size.setdefault(r["size"], []).append(r)
    groups: List[List[str]] = []
    quick_writes: List[tuple] = []
    full_writes: List[tuple] = []
    for size, members in by_size.items():
        quick: Dict[str, List[dict]] = {}
        for m in members:
            q = m["qhash"] or _lib_hash(m["path"], False)
            if q and q != m["qhash"]:
                quick_writes.append((q, m["path"]))
            if q:
                quick.setdefault(q, []).append(m)
        for same in quick.values():
            if len(same) < 2:
                continue
            full: Dict[str, List[str]] = {}
            for m in same:
                f = m["fhash"] or _lib_hash(m["path"], True)
                if f and f != m["fhash"]:
                    full_writes.append((f, m["path"]))
                if f:
                    full.setdefault(f, []).append(m["path"])
            groups.extend(g for g in full.values() if len(g) > 1)
    if quick_writes or full_writes:  # cache the hashes so the next look is instant
        with _db_lock:
            c = _conn()
            try:
                c.executemany("UPDATE lib_files SET qhash=? WHERE path=?", quick_writes)
                c.executemany("UPDATE lib_files SET fhash=? WHERE path=?", full_writes)
                c.commit()
            finally:
                c.close()
    out = []
    wasted = 0
    groups.sort(key=len, reverse=True)
    for g in groups[:max(limit * 2, 600)]:
        items = db_all(f"SELECT {_LIB_COLS} FROM lib_files f WHERE f.path IN ({','.join('?' * len(g))}) ORDER BY f.mtime ASC, f.path", g)
        if len(items) < 2:
            continue
        size = items[0]["size"]
        wasted += size * (len(items) - 1)
        out.append({"size": size, "files": [_lib_item(i) for i in items]})
    out.sort(key=lambda x: x["size"] * (len(x["files"]) - 1), reverse=True)
    return {"groups": out[:limit], "group_count": len(out), "wasted": wasted}


# ── corrupted files ─────────────────────────────────────────────────────────
# A picture that stops half way, a video that was cut short or never finished downloading. Results are
# kept per file (with its size and time, so a changed file is looked at again) and a scan only visits what
# it has not seen. The quick check reads a picture fully, asks ffprobe about a video and decodes its first
# and last seconds; the deep check decodes the whole video.
_corrupt_lock = threading.Lock()
_corrupt_state: Dict = {"running": False, "cancel": False, "done": 0, "total": 0, "deep": False, "finished_at": 0.0}


def _ff_decode(args: List[str], timeout: float) -> Optional[str]:
    """None when ffmpeg decodes the input cleanly, else the first line it complained about."""
    ff = _ffmpeg_bin()
    if not ff:
        return None  # nothing to judge with: never call a file broken for that
    try:
        r = subprocess.run([ff, "-v", "error", "-xerror", "-nostdin", "-threads", "2", *args], capture_output=True, timeout=timeout,
                           creationflags=BG_FLAGS)
    except subprocess.TimeoutExpired:
        return None  # too slow to say; leave it unflagged
    except OSError:
        return None
    if r.returncode == 0:
        return None
    lines = [ln.strip() for ln in r.stderr.decode("utf-8", "replace").splitlines() if ln.strip()]
    return (lines[0] if lines else "could not be decoded")[:160]


_CHECK_VER = 2  # bump when the checks change; files flagged by an older version are looked at again
_NOT_THE_FILE = re.compile(r"no such file|permission denied|invalid argument|cannot find|access is denied|too long", re.I)


def _ff_video_decode(path: str, pre: List[str], timeout: float) -> Optional[tuple]:
    """Decode only the picture of a video. Returns (frames decoded, lines ffmpeg complained about), or
    None when it can not be judged (no ffmpeg, too slow, the file can not be reached from here).
    The sound is left out on purpose: a hiccup in the audio does not stop a video from playing."""
    ff = _ffmpeg_bin()
    if not ff:
        return None
    try:
        r = subprocess.run(
            [ff, "-v", "error", "-nostdin", "-threads", "2", *pre, "-i", path, "-map", "0:v:0", "-an", "-sn", "-dn",
             "-f", "null", "-progress", "pipe:1", "-nostats", "-"],
            capture_output=True, timeout=timeout, creationflags=BG_FLAGS)
    except (subprocess.TimeoutExpired, OSError):
        return None
    problems = [ln.strip() for ln in r.stderr.decode("utf-8", "replace").splitlines() if ln.strip()]
    if any(_NOT_THE_FILE.search(ln) for ln in problems):
        return None
    frames = 0
    for ln in r.stdout.decode("utf-8", "replace").splitlines():
        if ln.startswith("frame="):
            try:
                frames = int(ln[6:].strip())
            except ValueError:
                pass
    return frames, problems


def _tidy(line: str) -> str:
    return re.sub(r"^\[[^\]]*\]\s*", "", line).strip()[:140]


def _check_image(path: str) -> str:
    """'' when the picture opens and decodes completely, else why not."""
    try:
        from PIL import Image
    except ImportError:
        return ""
    try:
        _ensure_heif_opener()
    except Exception:
        pass
    try:
        with Image.open(path) as im:
            im.load()
        return ""
    except Image.DecompressionBombError:
        return ""  # enormous, not broken
    except Image.UnidentifiedImageError:
        # A format Pillow does not read: let ffmpeg decide before calling it broken.
        err = _ff_decode(["-i", path, "-frames:v", "1", "-f", "null", "-"], 30)
        return "Not a readable picture" if err else ""
    except Exception as e:  # noqa: BLE001 - any decode failure is the answer
        msg = str(e).lower()
        if "truncated" in msg or "broken data stream" in msg:
            # A picture that only lacks its last bytes (many apps leave off the end marker) still shows in full in
            # every viewer. It is cut short only when the bottom of the picture is missing.
            if _picture_reaches_the_bottom(path):
                return ""
            return "The file is cut short"
        return ("Damaged: " + str(e))[:160]


_pil_lenient = threading.Lock()  # Pillow's lenient-decoding switch is global: one user of it at a time


def _picture_reaches_the_bottom(path: str) -> bool:
    """Decode a picture leniently and look at its last rows: a missing end of file leaves them blank (flat grey or
    black), a file that only lacks its closing bytes has real picture there."""
    from PIL import Image, ImageFile
    with _pil_lenient:
        ImageFile.LOAD_TRUNCATED_IMAGES = True
        try:
            with Image.open(path) as im:
                im.load()
                w, h = im.size
                strip = im.convert("RGB").crop((0, max(0, h - max(4, h // 25)), w, h))
                return any(hi - lo > 6 for lo, hi in strip.getextrema())
        except Exception:  # noqa: BLE001
            return False
        finally:
            ImageFile.LOAD_TRUNCATED_IMAGES = False


def _check_video(path: str, deep: bool) -> str:
    """'' when the video looks whole, else why not. A video that plays is not flagged for a few stray
    complaints: it takes a file that can not be opened, has no picture, or whose picture is full of errors."""
    probe = tool_path("ffprobe") or shutil.which("ffprobe")
    if probe:
        try:
            r = subprocess.run([probe, "-v", "error", "-show_entries", "format=duration:stream=codec_type", "-of", "json", path],
                               capture_output=True, timeout=30, creationflags=CREATE_NO_WINDOW)
        except (subprocess.TimeoutExpired, OSError):
            return ""
        if r.returncode != 0:
            if _NOT_THE_FILE.search(r.stderr.decode("utf-8", "replace")) and os.path.exists(path):
                return ""  # the file is there; this tool just could not reach it
            return "Can not be opened (unfinished or damaged)"
        try:
            info = json.loads(r.stdout.decode("utf-8", "replace") or "{}")
        except ValueError:
            return "Can not be opened (unfinished or damaged)"
        if not any(st.get("codec_type") == "video" for st in info.get("streams", [])):
            return "Has no picture"
        try:
            duration = float((info.get("format") or {}).get("duration") or 0)
        except (TypeError, ValueError):
            duration = 0.0
    else:
        duration = 0.0

    def verdict(res, limit: int, where: str) -> str:
        if not res:
            return ""
        frames, problems = res
        if problems and (frames == 0 or len(problems) >= limit):
            return f"Damaged{where}: {_tidy(problems[0])}"
        return ""

    if deep:
        return verdict(_ff_video_decode(path, [], 1800), 3, "")
    out = verdict(_ff_video_decode(path, ["-t", "3"], 60), 6, " at the start")
    if out:
        return out
    if duration > 8:
        return verdict(_ff_video_decode(path, ["-sseof", "-3"], 60), 6, " near the end")
    return ""


def _check_file(path: str, kind: str, size: int, deep: bool) -> str:
    if size <= 0:
        return "Empty file"
    return _check_image(path) if kind == "image" else _check_video(path, deep)


def _corrupt_scan(deep: bool) -> None:
    from concurrent.futures import ThreadPoolExecutor
    st = _corrupt_state
    try:
        _library_ensure()
        rows = db_all(
            "SELECT f.path, f.kind, f.size, f.mtime, c.size AS csize, c.mtime AS cmtime, c.deep AS cdeep, c.ok AS cok, c.ver AS cver "
            "FROM lib_files f LEFT JOIN lib_checks c ON c.path = f.path")
        todo = []
        for r in rows:
            seen = r["csize"] is not None and r["csize"] == r["size"] and r["cmtime"] == r["mtime"]
            if seen and not r["cok"] and (r["cver"] or 0) < _CHECK_VER:
                seen = False  # flagged by an older, stricter check: look again
            if seen and (not deep or r["kind"] != "video" or r["cdeep"]):
                continue
            todo.append(r)
        st.update(total=len(todo), done=0, deep=deep)
        writes: List[tuple] = []

        def flush():
            if not writes:
                return
            with _db_lock:
                c = _conn()
                try:
                    c.executemany(
                        "INSERT OR REPLACE INTO lib_checks (path, size, mtime, deep, ok, reason, ver) VALUES (?,?,?,?,?,?,?)", writes)
                    c.commit()
                finally:
                    c.close()
            writes.clear()

        def one(r):
            if st["cancel"]:
                return None
            reason = _check_file(r["path"], r["kind"], r["size"], deep)
            return (r["path"], r["size"], r["mtime"], 1 if deep else 0, 0 if reason else 1, reason, _CHECK_VER)

        with ThreadPoolExecutor(max_workers=max(1, min(3, (os.cpu_count() or 2) - 1))) as pool:
            for res in pool.map(one, todo):
                if res:
                    writes.append(res)
                st["done"] += 1
                if len(writes) >= 25:
                    flush()
        flush()
    except Exception:  # noqa: BLE001 - a scan that fails just ends; what it found stays
        log.exception("corrupt scan failed")
    finally:
        st.update(running=False, cancel=False, finished_at=time.time())
        _lib_state["version"] += 1


class CorruptScanIn(BaseModel):
    deep: bool = False


@api.get("/library/corrupted")
def library_corrupted(limit: int = Query(500, ge=1, le=5000)):
    rows = db_all(
        f"SELECT {_LIB_COLS}, c.reason AS reason FROM lib_files f JOIN lib_checks c ON c.path = f.path "
        "WHERE c.ok = 0 AND c.size = f.size AND c.mtime = f.mtime ORDER BY f.mtime DESC LIMIT ?", (limit,))
    checked = db_one("SELECT COUNT(*) AS n FROM lib_checks c JOIN lib_files f ON f.path = c.path "
                     "WHERE c.size = f.size AND c.mtime = f.mtime")["n"]
    return {
        "files": [{**_lib_item(r), "reason": r["reason"]} for r in rows],
        "checked": checked,
        "running": _corrupt_state["running"], "done": _corrupt_state["done"], "total": _corrupt_state["total"],
        "deep": _corrupt_state["deep"], "finished_at": _corrupt_state["finished_at"],
    }


@api.post("/library/corrupted/scan")
def library_corrupted_scan(body: CorruptScanIn):
    with _corrupt_lock:
        if _corrupt_state["running"]:
            return {"started": False}
        _corrupt_state.update(running=True, cancel=False, done=0, total=0, deep=body.deep)
    threading.Thread(target=_corrupt_scan, args=(body.deep,), name="corrupt-scan", daemon=True).start()
    return {"started": True}


class CorruptDismissIn(BaseModel):
    paths: List[str]


@api.post("/library/corrupted/dismiss")
def library_corrupted_dismiss(body: CorruptDismissIn):
    """Keep these files and stop listing them. Remembered until a file changes."""
    n = 0
    with _db_lock:
        c = _conn()
        try:
            for p in body.paths:
                row = c.execute("SELECT size, mtime FROM lib_files WHERE path = ?", (p,)).fetchone()
                if not row:
                    continue
                c.execute("INSERT OR REPLACE INTO lib_checks (path, size, mtime, deep, ok, reason, ver) VALUES (?,?,?,1,1,'',?)",
                          (p, row[0], row[1], _CHECK_VER))
                n += 1
            c.commit()
        finally:
            c.close()
    _lib_state["version"] += 1
    return {"dismissed": n}


@api.post("/library/corrupted/cancel")
def library_corrupted_cancel():
    _corrupt_state["cancel"] = True
    return {"ok": True}


def _ffmpeg_bin() -> Optional[str]:
    return tool_path("ffmpeg") or shutil.which("ffmpeg") or shutil.which("ffmpeg.exe")


_THUMB_SIZES = (320, 640, 1080, 1600)


def _thumb_size(requested: int) -> int:
    """Snap a requested size up to one of a few buckets, so the thumbs/ cache
    holds at most four renditions of a file however the UI asks."""
    for s in _THUMB_SIZES:
        if requested <= s:
            return s
    return _THUMB_SIZES[-1]


def _video_thumb(p: Path, size: int = 320) -> Optional[Path]:
    """Pull a single frame from a video with ffmpeg, cached under thumbs/.
    Returns the png path, or None if ffmpeg is missing or the grab fails."""
    try:
        st = p.stat()
    except OSError:
        return None
    # The default size keeps the original cache key, so existing thumbnails stay valid.
    suffix = "" if size == 320 else f"|{size}"
    key = hashlib.sha1(f"{p.resolve()}|{st.st_mtime_ns}|{st.st_size}{suffix}".encode()).hexdigest()
    out = THUMBS_DIR / f"{key}.png"
    if out.exists():
        return out if out.stat().st_size > 0 else None
    ff = _ffmpeg_bin()
    if not ff:
        return None
    common = ["-frames:v", "1", "-vf", f"scale={size}:-2", "-an", str(out)]
    # A 1s seek gives a livelier frame; fall back to frame 0 for very short clips.
    with _ff_light:
        if out.exists() and out.stat().st_size > 0:
            return out  # another request made it while this one waited
        for pre in (["-ss", "1", "-i", str(p)], ["-i", str(p)]):
            try:
                subprocess.run(
                    [ff, "-y", "-loglevel", "error", "-threads", "1", *pre, *common],
                    capture_output=True, timeout=20, creationflags=BG_FLAGS,
                )
            except Exception:
                return None
            if out.exists() and out.stat().st_size > 0:
                return out
    return None


def _image_thumb(p: Path, size: int = 320) -> Optional[Path]:
    """Resized, cached copy of an image, under thumbs/ - serving a
    multi-megapixel phone photo at ~32px CSS size with no resize is what
    actually made thumbnails feel laggy: the browser was downloading and
    decoding the full original every time a list of them rendered. Same
    cache-key scheme as _video_thumb (path+mtime+size); pillow-heif is
    registered first so a raw HEIC/HEIF source opens like any other image."""
    try:
        st = p.stat()
    except OSError:
        return None
    suffix = "" if size == 320 else f"|{size}"
    key = hashlib.sha1(f"{p.resolve()}|{st.st_mtime_ns}|{st.st_size}|t{suffix}".encode()).hexdigest()
    out = THUMBS_DIR / f"{key}.jpg"
    if out.exists():
        return out if out.stat().st_size > 0 else None
    try:
        _ensure_heif_opener()
        from PIL import Image
        with Image.open(p) as im:
            im.load()
            im.thumbnail((size, size))
            im.convert("RGB").save(out, "JPEG", quality=82)
    except Exception:
        return None
    return out if out.exists() and out.stat().st_size > 0 else None


# ── GIF conversion ───────────────────────────────────────────────────────────
# Twitter/X hasn't stored real animated GIFs since ~2019 - every "GIF" tweet
# is actually served as a looping mp4. gallery-dl's Twitter extractor already
# tags each downloaded item with the site's own type ("photo"/"video"/
# "animated_gif"), captured verbatim in the --write-metadata sidecar (forced
# on for every job, see build_argv). Reading that tag is far more reliable
# than guessing from the video itself (duration, no audio track, etc. would
# also match plenty of real silent videos).
_GIF_MAX_SECONDS = 20  # skip conversion above this to avoid huge/slow GIFs


def _gif_sidecar(video_path: Path) -> Path:
    return video_path.with_name(video_path.name + ".json")


def _gif_candidates(written_files: List[str]) -> List[Path]:
    out = []
    for raw in written_files:
        p = Path(raw)
        if p.suffix.lower() not in _VID_EXT:
            continue
        sidecar = _gif_sidecar(p)
        if not sidecar.exists():
            continue
        try:
            meta = json.loads(sidecar.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        if meta.get("type") == "animated_gif":
            out.append(p)
    return out


def _video_duration(p: Path) -> Optional[float]:
    ff = _ffmpeg_bin()
    if not ff:
        return None
    ffprobe = str(Path(ff).with_name(Path(ff).stem.replace("ffmpeg", "ffprobe") + Path(ff).suffix))
    if not Path(ffprobe).exists():
        return None
    try:
        r = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(p)],
            capture_output=True, timeout=15, text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return float(r.stdout.strip())
    except Exception:
        return None


def _convert_to_gif(video_path: Path, dest: Optional[Path] = None, fps: int = 15,
                     width: int = 480, start: float = 0.0,
                     duration: Optional[float] = None) -> Optional[Path]:
    """One ffmpeg call, palette-based two-stage filter (palettegen ->
    paletteuse) for decent quality/size - the standard approach, avoids the
    banding a naive single-pass GIF encode produces. Shared by two callers:
    the automatic Twitter/X "animated_gif" pipeline (called with no `dest` -
    defaults, whole clip) and the Convert page's manual GIF controls
    (fps/width/time-range all user-chosen, via `dest` not None)."""
    ff = _ffmpeg_bin()
    if not ff:
        return None
    if dest is None:
        # Auto pipeline only - a source video this long was almost certainly
        # misdetected as a "gif". The manual path always has its own
        # explicit user-chosen duration instead, so this cap never applies.
        dur = _video_duration(video_path)
        if dur is not None and dur > _GIF_MAX_SECONDS:
            return None
    out = dest or video_path.with_suffix(".gif")
    filt = f"fps={fps},scale={width}:-1:flags=lanczos,split[a][b];[a]palettegen[p];[b][p]paletteuse"
    argv = [ff, "-y", "-loglevel", "error"]
    if start:
        argv += ["-ss", str(start)]
    argv += ["-i", str(video_path)]
    if duration:
        argv += ["-t", str(duration)]
    argv += ["-filter_complex", filt, str(out)]
    try:
        r = subprocess.run(
            argv, capture_output=True, timeout=300,
            creationflags=BG_FLAGS,
        )
    except Exception:
        return None
    return out if r.returncode == 0 and out.exists() and out.stat().st_size > 0 else None


# ── Convert (standalone file conversion, not tied to a download) ───────────
# Deliberately separate from the download-job pipeline: no extractor, no
# archive, no URL - just "take this file on disk and make me another one".
_PHOTO_IN_EXT = {
    "jpg", "jpeg", "png", "webp", "bmp", "heic", "heif", "avif", "tif", "tiff",
}
_PHOTO_TARGETS = {"jpg", "png", "webp"}
_VIDEO_IN_EXT = {
    "mp4", "mov", "webm", "mkv", "avi", "m4v", "flv", "wmv", "mpg", "mpeg", "3gp", "ogv", "hevc",
}
_VIDEO_TARGETS = {"mp4", "webm", "gif"}
# Video -> still image: grab one frame. Instagram and TikTok photo posts often
# arrive as a one-frame or slideshow mp4, so "make this a picture again" is a
# real need, not an edge case.
_VIDEO_TO_IMAGE_TARGETS = {"jpg", "png", "webp"}
_PHOTO_QUALITY = {"high": 92, "medium": 80, "low": 62}
_FRAME_JPEG_Q = {"high": 2, "medium": 5, "low": 9}  # ffmpeg -q:v, lower is better
_VIDEO_CRF = {"high": 18, "medium": 23, "low": 28}

_HEIF_REGISTERED = False


def _ensure_heif_opener():
    global _HEIF_REGISTERED
    if not _HEIF_REGISTERED:
        import pillow_heif
        pillow_heif.register_heif_opener()
        _HEIF_REGISTERED = True


def convert_kind_for(ext: str) -> Optional[str]:
    ext = ext.lower().lstrip(".")
    if ext in _PHOTO_IN_EXT:
        return "photo"
    if ext in _VIDEO_IN_EXT:
        return "video"
    return None


def _convert_photo(src: Path, dest: Path, target: str, quality: str) -> None:
    """Converts to a sibling temp file, then atomically replaces `dest` -
    required, not just nice-to-have: "compress this jpg" targets the same
    extension it already has, so src and dest are often the exact same
    path. Reading src and writing straight to dest in that case would read
    and overwrite one file at once; a crash mid-write would also corrupt an
    unrelated existing dest, not just leave a stray temp file behind."""
    _ensure_heif_opener()
    from PIL import Image, ImageFile
    q = _PHOTO_QUALITY.get(quality, 92)
    tmp = dest.with_name(f"{dest.stem}.foldreel-tmp{dest.suffix}")
    # A picture that only lacks its closing bytes shows fine everywhere; convert it instead of refusing.
    _pil_lenient.acquire()
    ImageFile.LOAD_TRUNCATED_IMAGES = True
    try:
        with Image.open(src) as im:
            im.load()  # force the full decode from src before touching dest/tmp
            if target == "jpg":
                im.convert("RGB").save(tmp, "JPEG", quality=q)
            elif target == "png":
                im.convert("RGBA" if im.mode in ("RGBA", "LA", "P") else "RGB").save(tmp, "PNG")
            elif target == "webp":
                im.save(tmp, "WEBP", quality=q)
            else:
                raise ValueError(f"unsupported photo target: {target}")
        os.replace(tmp, dest)
    finally:
        ImageFile.LOAD_TRUNCATED_IMAGES = False
        _pil_lenient.release()
        tmp.unlink(missing_ok=True)  # no-op once the replace above has moved it


def _convert_video(src: Path, dest: Path, target: str, quality: str) -> None:
    """Same temp-file-then-atomic-replace reasoning as _convert_photo - a
    same-extension "just compress this" request makes src == dest here too."""
    ff = _ffmpeg_bin()
    if not ff:
        raise RuntimeError("FFmpeg is missing from this install - try reinstalling Foldreel")
    crf = _VIDEO_CRF.get(quality, 23)
    # ffmpeg infers its output muxer from the destination filename's own
    # extension (no explicit -f here) - a ".part"-style suffix that hides
    # the real extension makes it fail to pick a format at all. Keeping the
    # real extension last (".foldreel-tmp.mp4") is what makes this work.
    tmp = dest.with_name(f"{dest.stem}.foldreel-tmp{dest.suffix}")
    argv = [ff, "-y", "-loglevel", "error", "-threads", _FF_THREADS, "-i", str(src)]
    if target == "mp4":
        argv += ["-c:v", "libx264", "-preset", "medium", "-crf", str(crf), "-threads", _FF_THREADS,
                  "-c:a", "aac", "-movflags", "+faststart"]
    elif target == "webm":
        argv += ["-c:v", "libvpx-vp9", "-crf", str(crf), "-b:v", "0", "-threads", _FF_THREADS, "-c:a", "libopus"]
    else:
        raise ValueError(f"unsupported video target: {target}")
    argv.append(str(tmp))
    try:
        r = subprocess.run(
            argv, capture_output=True, timeout=1800,
            creationflags=BG_FLAGS,
        )
        if r.returncode != 0 or not tmp.exists():
            raise RuntimeError((r.stderr or b"").decode("utf-8", "replace")[-2000:] or "ffmpeg failed")
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def _video_frame_to_image(src: Path, dest: Path, target: str, quality: str, at: float = 0.0) -> None:
    """Writes the frame at `at` seconds as an image. Same temp-file-then-replace
    shape as the other converters."""
    ff = _ffmpeg_bin()
    if not ff:
        raise RuntimeError("FFmpeg is missing from this install - try reinstalling Foldreel")
    if target not in _VIDEO_TO_IMAGE_TARGETS:
        raise ValueError(f"unsupported image target: {target}")
    tmp = dest.with_name(f"{dest.stem}.foldreel-tmp{dest.suffix}")
    # -ss before -i seeks by keyframe first, then decodes forward to the exact
    # frame, so it is both fast and accurate on long videos.
    argv = [ff, "-y", "-loglevel", "error", "-ss", f"{max(at, 0.0):.3f}", "-i", str(src),
            "-frames:v", "1", "-an"]
    if target == "jpg":
        argv += ["-q:v", str(_FRAME_JPEG_Q.get(quality, 2))]
    elif target == "webp":
        argv += ["-quality", str(_PHOTO_QUALITY.get(quality, 92))]
    argv.append(str(tmp))
    try:
        r = subprocess.run(
            argv, capture_output=True, timeout=120,
            creationflags=BG_FLAGS,
        )
        err = (r.stderr or b"").decode("utf-8", "replace")
        # Seeking past the end is not a crash: ffmpeg decodes nothing and either
        # exits 0 or exits non-zero after a screenful of unrelated encoder
        # warnings. Either way the useful message is the plain one.
        if "Nothing was written into output file" in err or (r.returncode == 0 and not tmp.exists()):
            raise RuntimeError("No frame at that time. The video may be shorter than the time you chose.")
        if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
            raise RuntimeError(err[-2000:] or "ffmpeg failed")
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


# jpg/jpeg are the same format under two spellings - normalizing one to the
# other is a free rename, never a re-encode (unlike an actual format change,
# which always goes through _convert_photo/_convert_video below).
_PHOTO_ALIASES = {"jpg": "jpg", "jpeg": "jpg", "png": "png", "webp": "webp"}


async def _apply_default_photo_format(written_files: List[str], settings: dict) -> None:
    """Settings > Files: "Default photo format". Runs after GIF conversion
    (which already claimed any real GIF) so a Twitter animated_gif never
    gets swept up here - .gif was never in _PHOTO_IN_EXT to begin with."""
    target = (settings.get("default_photo_format") or "keep").lower()
    if target == "keep" or target not in _PHOTO_TARGETS:
        return
    for i, raw in enumerate(list(written_files)):
        p = Path(raw)
        ext = p.suffix.lower().lstrip(".")
        if ext not in _PHOTO_IN_EXT:
            continue
        if _PHOTO_ALIASES.get(ext, ext) == target:
            if ext != target:
                dest = p.with_suffix(f".{target}")
                try:
                    p.rename(dest)
                    written_files[i] = str(dest)
                except Exception:
                    pass
            continue
        dest = p.with_suffix(f".{target}")
        try:
            await asyncio.to_thread(_convert_photo, p, dest, target, "high")
            p.unlink(missing_ok=True)
            written_files[i] = str(dest)
        except Exception as e:
            log.warning("default photo format conversion failed for %s: %s", p, e)


async def _apply_default_video_format(written_files: List[str], settings: dict) -> None:
    """Settings > Files: "Default video format". Same non-fatal-on-failure
    stance as the photo version - a normalization that fails just leaves the
    original file in place rather than losing the download entirely."""
    target = (settings.get("default_video_format") or "keep").lower()
    if target == "keep" or target not in _VIDEO_TARGETS:
        return
    for i, raw in enumerate(list(written_files)):
        p = Path(raw)
        ext = p.suffix.lower().lstrip(".")
        if ext not in _VIDEO_IN_EXT or ext == target:
            continue
        dest = p.with_suffix(f".{target}")
        try:
            await asyncio.to_thread(_convert_video, p, dest, target, "medium")
            p.unlink(missing_ok=True)
            written_files[i] = str(dest)
        except Exception as e:
            log.warning("default video format conversion failed for %s: %s", p, e)


class ConversionManager:
    """Lightweight sibling to JobManager: no queue persistence across
    restarts, no pause/retry semantics - a conversion is a single local file
    operation, not a multi-stage network job. A small concurrency cap still
    matters (a batch of 30 photos shouldn't all hit the CPU/disk at once)."""

    def __init__(self):
        self.sem = asyncio.Semaphore(2)

    async def start(self, conv_id: str):
        asyncio.create_task(self._run(conv_id))

    async def _run(self, conv_id: str):
        async with self.sem:
            row = db_one("SELECT * FROM conversions WHERE id=?", (conv_id,))
            if not row or row["status"] != "queued":
                return
            db_run("UPDATE conversions SET status='running' WHERE id=?", (conv_id,))
            await ws_manager.broadcast({"type": "convert.update", "conversion": _conversion_public(
                db_one("SELECT * FROM conversions WHERE id=?", (conv_id,)))})

            src = Path(row["src_path"])
            dest = Path(row["dest_path"])
            try:
                if not src.is_file():
                    raise FileNotFoundError(f"Source file no longer exists: {src}")
                if row["kind"] == "photo":
                    await asyncio.to_thread(_convert_photo, src, dest, row["target"], row["quality"])
                elif row["target"] in _VIDEO_TO_IMAGE_TARGETS:
                    try:
                        at = float((json.loads(row.get("options_json") or "{}")).get("start") or 0.0)
                    except Exception:
                        at = 0.0
                    await asyncio.to_thread(_video_frame_to_image, src, dest, row["target"], row["quality"], at)
                elif row["target"] == "gif":
                    try:
                        opts = json.loads(row.get("options_json") or "{}")
                    except Exception:
                        opts = {}
                    end = opts.get("end")
                    start = opts.get("start") or 0.0
                    duration = (end - start) if end and end > start else None
                    result = await asyncio.to_thread(
                        _convert_to_gif, src, dest,
                        opts.get("fps") or 15, opts.get("width") or 480, start, duration,
                    )
                    if not result:
                        raise RuntimeError("GIF conversion failed - see the source file's format/duration")
                else:
                    await asyncio.to_thread(_convert_video, src, dest, row["target"], row["quality"])
                dest_size = dest.stat().st_size if dest.exists() else 0
                db_run(
                    "UPDATE conversions SET status='done', dest_size=?, finished_at=? WHERE id=?",
                    (dest_size, _now(), conv_id),
                )
            except Exception as e:
                db_run(
                    "UPDATE conversions SET status='error', error_text=?, finished_at=? WHERE id=?",
                    (str(e)[-2000:], _now(), conv_id),
                )
            await ws_manager.broadcast({"type": "convert.update", "conversion": _conversion_public(
                db_one("SELECT * FROM conversions WHERE id=?", (conv_id,)))})


convert_manager = ConversionManager()


def _conversion_public(row: Optional[dict]) -> dict:
    return dict(row) if row else {}


class ConvertItem(BaseModel):
    path: str
    target: str
    quality: str = "high"
    # GIF-target-only manual controls (fps/dimensions/time-range). Ignored
    # for every other target.
    fps: Optional[int] = None
    width: Optional[int] = None
    start: Optional[float] = None
    end: Optional[float] = None


class ConvertIn(BaseModel):
    items: List[ConvertItem]


@api.post("/convert")
async def create_conversions(body: ConvertIn):
    created = []
    claimed = set()  # dest paths already handed to an earlier item in this same batch
    for item in body.items:
        src = Path(item.path)
        if not src.is_file():
            raise HTTPException(400, f"File not found: {item.path}")
        kind = convert_kind_for(src.suffix)
        if kind is None:
            raise HTTPException(400, f"Unsupported file type: {src.name}")
        targets = _PHOTO_TARGETS if kind == "photo" else (_VIDEO_TARGETS | _VIDEO_TO_IMAGE_TARGETS)
        if item.target not in targets:
            raise HTTPException(400, f"Unsupported target '{item.target}' for {kind}")
        conv_id = uuid.uuid4().hex
        dest = src.with_suffix(f".{item.target}")
        # Never silently overwrite something else already at the target name -
        # including a dest another item earlier in this same batch just
        # claimed, which won't exist on disk yet since neither has run.
        n = 1
        while (dest.exists() or dest in claimed) and dest != src:
            dest = src.with_name(f"{src.stem} ({n}).{item.target}")
            n += 1
        claimed.add(dest)
        options = {}
        if item.target == "gif":
            options = {
                "fps": max(1, min(60, item.fps)) if item.fps else 15,
                "width": max(64, min(1920, item.width)) if item.width else 480,
                "start": max(0.0, item.start) if item.start else 0.0,
                "end": max(0.0, item.end) if item.end else None,
            }
        elif kind == "video" and item.target in _VIDEO_TO_IMAGE_TARGETS:
            options = {"start": max(0.0, item.start) if item.start else 0.0}  # the frame's time
        db_run(
            """INSERT INTO conversions
               (id, src_path, src_name, src_size, kind, target, quality, options_json, status, dest_path, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)""",
            (conv_id, str(src), src.name, src.stat().st_size, kind, item.target,
             item.quality, json.dumps(options), str(dest), _now()),
        )
        row = _conversion_public(db_one("SELECT * FROM conversions WHERE id=?", (conv_id,)))
        created.append(row)
        await ws_manager.broadcast({"type": "convert.update", "conversion": row})
        await convert_manager.start(conv_id)
    return {"created": created}


@api.get("/convert")
def list_conversions():
    return [_conversion_public(r) for r in db_all("SELECT * FROM conversions ORDER BY created_at DESC LIMIT 200")]


@api.delete("/convert/{conv_id}")
def remove_conversion(conv_id: str):
    db_run("DELETE FROM conversions WHERE id=?", (conv_id,))
    return {"ok": True}


@api.delete("/convert")
def clear_finished_conversions():
    db_run("DELETE FROM conversions WHERE status IN ('done','error')")
    return {"ok": True}


@api.get("/thumb")
def thumb(path: str, size: int = Query(320, ge=64, le=4000)):
    size = _thumb_size(size)
    p = Path(path)
    ext = p.suffix.lower()
    if not p.is_file() or not _under_output(p) or ext not in (_IMG_EXT | _VID_EXT):
        raise HTTPException(404, "Not found")
    if ext in _VID_EXT:
        frame = _video_thumb(p, size)
        if not frame:
            raise HTTPException(404, "No thumbnail")
        return FileResponse(str(frame), media_type="image/png")
    if ext == ".svg":  # already tiny + vector; Pillow can't open it anyway
        return FileResponse(str(p))
    resized = _image_thumb(p, size)
    if not resized:
        return FileResponse(str(p))  # unresized fallback beats no thumbnail at all
    return FileResponse(str(resized), media_type="image/jpeg")


@api.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: str):
    if not _job_row(job_id):
        raise HTTPException(404, "Job not found")
    await manager.cancel(job_id)
    return {"ok": True}


@api.post("/jobs/{job_id}/pause")
async def pause_job(job_id: str):
    row = _job_row(job_id)
    if not row:
        raise HTTPException(404, "Job not found")
    if row["status"] != "running":
        raise HTTPException(409, "Only a running job can be paused")
    await manager.pause(job_id)
    return {"ok": True}


@api.post("/jobs/{job_id}/retry")
async def retry_job(job_id: str):
    row = _job_row(job_id)
    if not row:
        raise HTTPException(404, "Job not found")
    # A job already running (or already back in the queue) must finish that
    # cycle first: re-enqueueing the same id while _run()/_run_ytdlp() is
    # still executing for it starts a second concurrent run under one id,
    # and the two runs' completion handlers race to write the final status.
    if row["status"] in ("running", "queued"):
        raise HTTPException(409, "This job is already running")
    db_run(
        """UPDATE jobs SET status='queued', files_ok=0, files_skipped=0, files_error=0, files_json='[]', skipped_json='[]',
               error_text='', hint='', current_file='', return_code=NULL,
               started_at=NULL, finished_at=NULL WHERE id=?""",
        (job_id,),
    )
    await ws_manager.broadcast({"type": "job.update", "job": _job_public(_job_row(job_id))})
    await manager.enqueue(job_id)
    return {"ok": True}


def _cleanup_job_artifacts(job_id: str, log_path: str = ""):
    try:
        Path(log_path or "").unlink(missing_ok=True)
    except Exception:
        pass
    try:
        (JOB_LOG_DIR / f"{job_id}.gdl_config.json").unlink(missing_ok=True)
    except Exception:
        pass


@api.delete("/jobs/{job_id}")
async def delete_job(job_id: str):
    row = _job_row(job_id)
    if not row:
        raise HTTPException(404, "Job not found")
    if row["status"] == "running":
        await manager.cancel(job_id)
    db_run("DELETE FROM jobs WHERE id=?", (job_id,))
    _cleanup_job_artifacts(job_id, row.get("log_path"))
    return {"ok": True}


@api.delete("/jobs/{job_id}/files")
async def delete_job_files(job_id: str):
    """Delete the files this job downloaded (its dest folder), then drop the
    history entry and log. Irreversible; the UI confirms first."""
    row = _job_row(job_id)
    if not row:
        raise HTTPException(404, "Job not found")
    if row["status"] == "running":
        await manager.cancel(job_id)

    raw = (row.get("dest_dir") or "").strip()
    base = Path(raw) if raw else None
    base_r = None
    if base:
        try:
            base_r = base.resolve()
        except Exception:
            base_r = None
    # Must be a real per-job subfolder under a download root, never the root
    # itself and never something outside it.
    deletable = bool(base_r and base.is_dir() and base_r.is_absolute()
                      and _under_output(base) and base_r not in _output_roots())

    removed = 0
    if deletable:
        removed = sum(1 for p in base.rglob("*") if p.is_file())
        shutil.rmtree(base, ignore_errors=True)
    else:
        # dest_dir is the shared output root itself - every yt-dlp job lands
        # here (yt-dlp has no folder-structure concept of its own, so there's
        # never a per-job subfolder to narrow to), and so can a gallery-dl
        # job whose files spread too widely to narrow to one shared folder.
        # Rather than refuse outright, fall back to the exact files this job
        # is already known to have written (files_json, the same list History
        # thumbnails use) and delete just those - safe regardless of what
        # else lives in the shared folder, since these are specific files,
        # not a directory that might hold other jobs' output too.
        try:
            known_files = json.loads(row.get("files_json") or "[]")
        except Exception:
            known_files = []
        targets = []
        for f in known_files:
            try:
                p = Path(f).resolve()
            except Exception:
                continue
            if p.is_file() and _under_output(p):
                targets.append(p)
        if not targets:
            raise HTTPException(
                409,
                "These files share the main download folder with other downloads, "
                "so they can't be deleted individually. Use Remove to clear this "
                "history entry instead, or delete files from the folder directly.",
            )
        for p in targets:
            try:
                p.unlink()
                removed += 1
            except Exception:
                pass

    db_run("DELETE FROM jobs WHERE id=?", (job_id,))
    _cleanup_job_artifacts(job_id, row.get("log_path"))
    return {"ok": True, "removed": removed, "dir": raw}


@api.delete("/jobs")
def clear_finished(status: Optional[str] = None):
    """Remove finished jobs from History. `status` (done, error or canceled) clears only those."""
    if status is not None and status not in ("done", "error", "canceled"):
        raise HTTPException(400, "status must be done, error or canceled")
    kinds = (status,) if status else ("done", "error", "canceled")
    marks = ",".join("?" * len(kinds))
    rows = db_all(f"SELECT id, log_path FROM jobs WHERE status IN ({marks})", kinds)
    db_run(f"DELETE FROM jobs WHERE status IN ({marks})", kinds)
    for r in rows:
        _cleanup_job_artifacts(r.get("id"), r.get("log_path"))
    return {"ok": True}


@api.post("/preview")
async def preview(body: PreviewIn):
    if not body.url.strip():
        raise HTTPException(400, "URL required")
    return await run_preview(body.url.strip(), body.options)


# ── Organize / Bulk rename (explicit files or folders the user picks, in
# whatever order they drag them into) ───────────────────────────────────────
# Not restricted to _under_output the way job-related code elsewhere in this
# file is - the user explicitly picks the folder/files by hand, often from a
# personal library that was never a Foldreel download at all.
def _organize_unique_path(p: Path) -> Path:
    if not p.exists():
        return p
    stem, suffix = p.stem, p.suffix
    n = 1
    candidate = p
    while candidate.exists():
        candidate = p.with_name(f"{stem}_{n:03d}{suffix}")
        n += 1
    return candidate


@api.get("/organize/log")
def organize_log(limit: int = Query(100, le=500)):
    return db_all("SELECT * FROM organize_log ORDER BY organized_at DESC LIMIT ?", (limit,))


@api.delete("/organize/log")
def clear_organize_log():
    # Clearing history only drops these rows - the files themselves are
    # untouched. It does mean anything cleared can no longer be undone from
    # here, same trade-off as History's own "Clear finished".
    db_run("DELETE FROM organize_log")
    return {"ok": True}


@api.post("/organize/undo/{log_id}")
def organize_undo(log_id: str):
    row = db_one("SELECT * FROM organize_log WHERE id=?", (log_id,))
    if not row:
        raise HTTPException(404, "Not found")
    if row.get("undone"):
        raise HTTPException(409, "Already undone")
    new_path = Path(row["new_path"])
    if not new_path.exists():
        raise HTTPException(404, "The organized file no longer exists")
    original = Path(row["original_path"])
    # Bulk rename deliberately operates on any folder the user picks (a
    # personal library, not necessarily anything Foldreel ever downloaded),
    # unlike every other Organize action - so it's exempt from the
    # output-folder guard the rest of this file enforces.
    if row.get("rule_id") != "bulk-rename" and (not _under_output(new_path) or not _under_output(original)):
        raise HTTPException(400, "Outside the output folder")
    original.parent.mkdir(parents=True, exist_ok=True)
    # A rule with convert_to deleted the original file entirely (the source
    # was HEIC, what exists now is a JPG) - undo can only put the move part
    # back, not un-convert it. Restoring under the original's own extension
    # would silently mislabel the file, so this keeps new_path's real name.
    restore_name = (
        row["new_name"] if new_path.is_file() and new_path.suffix.lower() != original.suffix.lower()
        else original.name
    )
    target = _organize_unique_path(original.with_name(restore_name))
    shutil.move(str(new_path), str(target))
    db_run("UPDATE organize_log SET undone=1 WHERE id=?", (log_id,))
    return {"ok": True, "restored_to": str(target)}


# ── Bulk rename (explicit files/folders the user picks, in whatever order
# they drag them into) ──────────────────────────────────────────────────────
# Separate from the rule engine above on purpose: a rule matches files by
# condition and is meant to run repeatedly over the download folder as new
# files show up. This is a one-off, explicit "rename exactly these items, in
# this order" action on items the user picks by hand - often a personal
# library, never necessarily anything Foldreel downloaded - so it is not
# restricted to _under_output the way every other Organize action is. The
# frontend computes each new name itself (live, as the user drags rows or
# edits the template) and only calls the backend once, to apply; this stat
# endpoint just tells it whether each picked path is a file or a folder, which
# a browser has no way to know on its own for an arbitrary absolute path.
class StatPathsIn(BaseModel):
    paths: List[str]


@api.post("/organize/stat-paths")
def organize_stat_paths(body: StatPathsIn):
    items = []
    for raw in body.paths:
        p = Path(raw)
        if not p.exists():
            continue
        items.append({"path": str(p), "name": p.name, "is_dir": p.is_dir()})
    return {"items": items}


# ── Edit: basic photo, video and sound editing with ffmpeg ──────────────────────
# The page works on any file the person picks, like Convert and Organize. Nothing is changed in
# place: the result is a new file next to the original.
_AUD_EXT = {".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".opus"}
_EDIT_VID_EXT = _VID_EXT | {".avi", ".wmv", ".flv", ".3gp", ".gif"}
_EDIT_IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".avif"}
_MEDIA_TYPES = {".mp4": "video/mp4", ".m4v": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
                ".mkv": "video/x-matroska", ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac",
                ".wav": "audio/wav", ".flac": "audio/flac", ".ogg": "audio/ogg", ".opus": "audio/ogg"}


def _ffprobe_bin() -> Optional[str]:
    return tool_path("ffprobe") or shutil.which("ffprobe") or shutil.which("ffprobe.exe")


def _edit_kind(p: Path) -> str:
    ext = p.suffix.lower()
    if ext in _EDIT_IMG_EXT:
        return "image"
    if ext in _EDIT_VID_EXT:
        return "video"
    if ext in _AUD_EXT:
        return "audio"
    return ""


def _edit_probe(p: Path) -> dict:
    """Size as it is shown (a phone video turned by its metadata counts as turned), length, sound."""
    kind = _edit_kind(p)
    out = {"kind": kind, "name": p.name, "path": str(p), "size": p.stat().st_size, "width": 0, "height": 0,
           "duration": 0.0, "has_audio": False, "fps": 0.0}
    fp = _ffprobe_bin()
    if not fp:
        raise HTTPException(500, "ffprobe is missing")
    try:
        r = subprocess.run([fp, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(p)],
                           capture_output=True, timeout=30, text=True, encoding="utf-8", errors="replace",
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        info = json.loads(r.stdout or "{}")
    except Exception:
        raise HTTPException(422, "Could not read this file")
    streams = info.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")), None) \
        or next((s for s in streams if s.get("codec_type") == "video"), None)
    out["has_audio"] = any(s.get("codec_type") == "audio" for s in streams)
    if video:
        w, h = int(video.get("width") or 0), int(video.get("height") or 0)
        rot = 0
        for sd in video.get("side_data_list") or []:
            if "rotation" in sd:
                rot = int(round(float(sd["rotation"])))
        rot = rot or int(round(float((video.get("tags") or {}).get("rotate") or 0)))
        out["rotation"] = rot
        if abs(rot) % 180 == 90:
            w, h = h, w
        out["width"], out["height"] = w, h
        try:
            a, b = (video.get("avg_frame_rate") or "0/1").split("/")
            out["fps"] = round(float(a) / float(b), 2) if float(b) else 0.0
        except (ValueError, ZeroDivisionError):
            pass
    try:
        out["duration"] = float((info.get("format") or {}).get("duration") or (video or {}).get("duration") or 0)
    except (TypeError, ValueError):
        pass
    if kind == "image":
        out["duration"] = 0.0
    return out


class EditText(BaseModel):
    text: str = ""
    x: float = 0.5                        # centre of the text, as a fraction of the picture
    y: float = 0.85
    size: float = 0.07                    # height of a line, as a fraction of the picture height
    color: str = "#ffffff"
    box: bool = False                     # a dark box behind the text


class EditOps(BaseModel):
    trim_start: float = 0.0
    trim_end: Optional[float] = None
    rotate: int = 0                       # clockwise degrees: 0, 90, 180 or 270
    flip_h: bool = False
    flip_v: bool = False
    crop: Optional[List[float]] = None    # x, y, width, height as fractions of the turned picture
    tone: str = "none"                    # none, bw, sepia, warm or cool
    brightness: float = 0.0               # -1 .. 1
    contrast: float = 0.0
    saturation: float = 0.0
    speed: float = 1.0                    # 0.25 .. 4
    volume: float = 1.0                   # 0 .. 2
    mute: bool = False
    fade_in: float = 0.0                  # sound
    fade_out: float = 0.0
    v_fade_in: float = 0.0                # picture
    v_fade_out: float = 0.0
    texts: List[EditText] = []
    height: Optional[int] = None          # the longest the result may be from top to bottom, in pixels
    frame_at: Optional[float] = None      # save the picture at this second of a video, instead of the video
    format: str = "auto"                  # auto mp4 webm gif mp3 jpg png webp
    quality: str = "high"                 # high balanced small


class EditExportIn(BaseModel):
    path: str
    ops: EditOps


# Colour looks: each one is a 3x3 matrix on red, green and blue. The page draws the same matrices.
_EDIT_TONES = {
    "bw": ((0.2126, 0.7152, 0.0722), (0.2126, 0.7152, 0.0722), (0.2126, 0.7152, 0.0722)),
    "sepia": ((0.393, 0.769, 0.189), (0.349, 0.686, 0.168), (0.272, 0.534, 0.131)),
    "warm": ((1.10, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 0.86)),
    "cool": ((0.88, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.10)),
}
_EDIT_STILL_FORMATS = ("jpg", "png", "webp")


def _edit_atempo(speed: float) -> str:
    parts = []
    while speed > 2.0:
        parts.append("atempo=2.0")
        speed /= 2.0
    while speed < 0.5:
        parts.append("atempo=0.5")
        speed /= 0.5
    parts.append(f"atempo={speed:.4f}")
    return ",".join(parts)


def _edit_out_format(kind: str, ops: EditOps, src: Path) -> str:
    f = (ops.format or "auto").lower()
    if kind == "image" or (kind == "video" and ops.frame_at is not None):
        if f in _EDIT_STILL_FORMATS:
            return f
        ext = src.suffix.lower().lstrip(".")
        if kind == "image" and ext in ("jpg", "jpeg", "png", "webp"):
            return {"jpeg": "jpg"}.get(ext, ext)
        return "png"
    if kind == "audio":
        return "mp3"
    return f if f in ("mp4", "webm", "gif", "mp3") else "mp4"


def _edit_font() -> Optional[str]:
    win = os.environ.get("WINDIR", r"C:\Windows")
    for cand in (os.path.join(win, "Fonts", "segoeui.ttf"), os.path.join(win, "Fonts", "arial.ttf"),
                 "/System/Library/Fonts/Helvetica.ttc", "/Library/Fonts/Arial.ttf",
                 "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        if os.path.exists(cand):
            return cand
    return None


def _edit_filter_path(p: str) -> str:
    """A file path inside a filter option: forward slashes, the drive colon escaped, and quoted."""
    return "'" + p.replace("\\", "/").replace("'", "").replace(":", "\\:") + "'"


def _edit_frame_size(info: dict, ops: EditOps) -> Tuple[int, int]:
    w, h = int(info.get("width") or 0), int(info.get("height") or 0)
    if int(ops.rotate or 0) % 180:
        w, h = h, w
    c = ops.crop
    if c and len(c) == 4:
        x, y, cw, ch = [min(max(float(v), 0.0), 1.0) for v in c]
        w, h = max(2, int(w * min(cw, 1 - x) / 2) * 2), max(2, int(h * min(ch, 1 - y) / 2) * 2)
    return w, h


def _edit_command(ff: str, src: Path, info: dict, ops: EditOps, out: Path, fmt: str) -> Tuple[List[str], float, List[Path]]:
    """The ffmpeg command for these edits, how long the result will be (seconds; 0 for a picture), and
    the small files it reads that can be deleted afterwards."""
    kind = info["kind"]
    still = kind == "image" or (kind == "video" and ops.frame_at is not None)
    dur = float(info.get("duration") or 0)
    temps: List[Path] = []
    if still:
        start, span, speed, out_len = 0.0, 0.0, 1.0, 0.0
        seek = min(max(float(ops.frame_at or 0), 0.0), max(dur - 0.05, 0.0)) if kind == "video" else 0.0
    else:
        start = max(0.0, min(float(ops.trim_start or 0), max(dur - 0.05, 0.0)))
        end = float(ops.trim_end) if ops.trim_end else dur
        end = min(max(end, start + 0.05), dur) if dur else end
        span = max(end - start, 0.0)
        speed = min(max(float(ops.speed or 1), 0.25), 4.0) if kind == "video" else min(max(float(ops.speed or 1), 0.25), 4.0)
        out_len = span / speed if span else 0.0
        seek = 0.0

    vf: List[str] = []
    if kind in ("image", "video"):
        rot = int(ops.rotate or 0) % 360
        if rot == 90:
            vf.append("transpose=1")
        elif rot == 270:
            vf.append("transpose=2")
        elif rot == 180:
            vf += ["hflip", "vflip"]
        if ops.flip_h:
            vf.append("hflip")
        if ops.flip_v:
            vf.append("vflip")
        c = ops.crop
        if c and len(c) == 4:
            x, y, w, h = [min(max(float(v), 0.0), 1.0) for v in c]
            w, h = min(w, 1.0 - x), min(h, 1.0 - y)
            if w > 0.001 and h > 0.001 and (w < 0.999 or h < 0.999 or x > 0.001 or y > 0.001):
                vf.append(f"crop=trunc(iw*{w:.5f}/2)*2:trunc(ih*{h:.5f}/2)*2:trunc(iw*{x:.5f}):trunc(ih*{y:.5f})")
        m = _EDIT_TONES.get(ops.tone or "none")
        if m:
            names = ("rr", "rg", "rb", "gr", "gg", "gb", "br", "bg", "bb")
            vf.append("colorchannelmixer=" + ":".join(f"{n}={v:.4f}" for n, v in zip(names, (c for row in m for c in row))))
        b, ct, sa = (min(max(float(v), -1.0), 1.0) for v in (ops.brightness, ops.contrast, ops.saturation))
        if b or ct or sa:
            vf.append(f"eq=brightness={b * 0.2:.4f}:contrast={1 + ct * 0.5:.4f}:saturation={1 + sa:.4f}")
        texts = [t for t in (ops.texts or [])[:6] if (t.text or "").strip()]
        if texts:
            font = _edit_font()
            if not font:
                raise HTTPException(400, "No font was found for the text")
            _, fh = _edit_frame_size(info, ops)
            for i, t in enumerate(texts):
                tf = JOB_LOG_DIR / f"edit_{uuid.uuid4().hex}_{i}.txt"
                tf.write_text(t.text.strip()[:300], encoding="utf-8")
                temps.append(tf)
                color = re.sub(r"[^0-9a-fA-F]", "", t.color or "ffffff")[:6].ljust(6, "f")
                size = max(8, int(min(max(float(t.size), 0.02), 0.4) * fh))
                x = min(max(float(t.x), 0.0), 1.0)
                y = min(max(float(t.y), 0.0), 1.0)
                box = ":box=1:boxcolor=black@0.55:boxborderw=" + str(max(4, size // 4)) if t.box else ""
                vf.append(f"drawtext=fontfile={_edit_filter_path(font)}:textfile={_edit_filter_path(str(tf))}:expansion=none"
                          f":fontsize={size}:fontcolor=0x{color}:x=w*{x:.4f}-text_w/2:y=h*{y:.4f}-text_h/2{box}")
        if kind == "video" and not still and speed != 1.0:
            vf.append(f"setpts=PTS/{speed:.4f}")
        if kind == "video" and not still and out_len:
            vi = min(max(float(ops.v_fade_in or 0), 0.0), out_len / 2)
            vo = min(max(float(ops.v_fade_out or 0), 0.0), out_len / 2)
            if vi > 0.01:
                vf.append(f"fade=t=in:st=0:d={vi:.3f}")
            if vo > 0.01:
                vf.append(f"fade=t=out:st={max(out_len - vo, 0):.3f}:d={vo:.3f}")
        if ops.height and fmt != "mp3":
            vf.append(f"scale=-2:'min({int(min(max(ops.height, 64), 4320))},ih)':flags=lanczos")

    crf = {"high": 18, "balanced": 23, "small": 28}.get(ops.quality, 18)
    cmd = [ff, "-hide_banner", "-y", "-nostats", "-progress", "pipe:1", "-threads", _FF_THREADS]
    if kind == "video" and still and seek > 0:
        cmd += ["-ss", f"{seek:.3f}"]
    elif not still and (start > 0 or (span and dur and start + span < dur - 0.01)):
        cmd += ["-ss", f"{start:.3f}", "-t", f"{span:.3f}"]
    cmd += ["-i", str(src)]

    af: List[str] = []
    want_audio = kind in ("video", "audio") and not still and info.get("has_audio") and not ops.mute and fmt in ("mp4", "webm", "mp3")
    if want_audio:
        vol = min(max(float(ops.volume), 0.0), 2.0)
        if abs(vol - 1.0) > 0.001:
            af.append(f"volume={vol:.3f}")
        if speed != 1.0:
            af.append(_edit_atempo(speed))
        fi = min(max(float(ops.fade_in or 0), 0.0), out_len / 2 if out_len else 0.0)
        fo = min(max(float(ops.fade_out or 0), 0.0), out_len / 2 if out_len else 0.0)
        if fi > 0.01:
            af.append(f"afade=t=in:st=0:d={fi:.3f}")
        if fo > 0.01 and out_len:
            af.append(f"afade=t=out:st={max(out_len - fo, 0):.3f}:d={fo:.3f}")

    if fmt == "mp3":
        cmd += ["-vn"] + (["-af", ",".join(af)] if af else []) + ["-c:a", "libmp3lame", "-q:a", {"high": "2", "balanced": "4", "small": "6"}.get(ops.quality, "2")]
    elif fmt == "gif":
        base = ",".join(vf + ["fps=15"] + ([] if ops.height else ["scale='min(480,iw)':-2:flags=lanczos"]))
        cmd += ["-an", "-vf", f"{base},split[s0][s1];[s0]palettegen[p];[s1][p]paletteuse"]
    elif fmt in _EDIT_STILL_FORMATS:
        cmd += (["-vf", ",".join(vf)] if vf else []) + ["-frames:v", "1"]
        cmd += {"jpg": ["-q:v", "2"], "webp": ["-q:v", "80"], "png": []}[fmt]
    elif fmt == "webm":
        chain = vf + ["scale=trunc(iw/2)*2:trunc(ih/2)*2"]
        cmd += ["-vf", ",".join(chain), "-c:v", "libvpx-vp9", "-crf", str(crf + 12), "-b:v", "0", "-row-mt", "1", "-threads", _FF_THREADS]
        cmd += (["-af", ",".join(af), "-c:a", "libopus"] if want_audio and af else (["-c:a", "libopus"] if want_audio else ["-an"]))
    else:  # mp4
        chain = vf + ["scale=trunc(iw/2)*2:trunc(ih/2)*2", "format=yuv420p"]
        cmd += ["-vf", ",".join(chain), "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf), "-threads", _FF_THREADS]
        cmd += (["-af", ",".join(af), "-c:a", "aac", "-b:a", "160k"] if want_audio and af else (["-c:a", "aac", "-b:a", "160k"] if want_audio else ["-an"]))
        cmd += ["-movflags", "+faststart"]
    cmd.append(str(out))
    return cmd, out_len, temps


def _edit_turn_only_command(ff: str, src: Path, info: dict, ops: EditOps, out: Path, fmt: str) -> Optional[List[str]]:
    """Turning a video and nothing else needs no re-encoding: the picture is left as it is and the file is marked as
    turned, which is what a phone does. It takes a moment and costs no quality. None when other edits are asked for."""
    if info.get("kind") != "video" or ops.frame_at is not None or fmt != "mp4":
        return None
    if src.suffix.lower() not in (".mp4", ".mov", ".m4v"):
        return None
    rot = int(ops.rotate or 0) % 360
    if rot == 0 or ops.flip_h or ops.flip_v or ops.crop or (ops.tone or "none") != "none" or ops.texts or ops.height:
        return None
    if ops.brightness or ops.contrast or ops.saturation or float(ops.speed or 1) != 1.0 or ops.mute:
        return None
    if abs(float(ops.volume) - 1.0) > 0.001 or ops.fade_in or ops.fade_out or ops.v_fade_in or ops.v_fade_out:
        return None
    dur = float(info.get("duration") or 0)
    if float(ops.trim_start or 0) > 0.01 or (ops.trim_end and dur and float(ops.trim_end) < dur - 0.05):
        return None
    shown = int(info.get("rotation") or 0) - rot  # the file's angle is counterclockwise, ours is clockwise
    shown = ((shown + 180) % 360) - 180
    return [ff, "-hide_banner", "-y", "-nostats", "-progress", "pipe:1", "-display_rotation", str(shown), "-i", str(src),
            "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-movflags", "+faststart", str(out)]


def _edit_out_path(src: Path, fmt: str) -> Path:
    n = 1
    while True:
        tag = " (edited)" if n == 1 else f" (edited {n})"
        cand = src.with_name(f"{src.stem}{tag}.{fmt}")
        if not cand.exists():
            return cand
        n += 1


_edit_jobs: dict = {}
_EDIT_JOB_CAP = 40


def _edit_run(job_id: str, cmd: List[str], out_len: float, out: Path, temps: Optional[List[Path]] = None,
              fallback: Optional[List[str]] = None) -> None:
    job = _edit_jobs[job_id]
    try:
        errbuf: List[str] = []

        def go(argv: List[str]):
            proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                                    creationflags=BG_FLAGS)
            job["proc"] = proc
            errbuf.clear()
            threading.Thread(target=lambda: errbuf.extend(proc.stderr.readlines()[-30:]), daemon=True).start()
            for line in proc.stdout:
                if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                    try:
                        secs = int(line.split("=", 1)[1]) / 1_000_000
                        if out_len > 0:
                            job["pct"] = max(0, min(99, int(secs / out_len * 100)))
                    except ValueError:
                        pass
            proc.wait()
            return proc

        proc = go(cmd)
        if fallback and job.get("status") != "canceled" and not (proc.returncode == 0 and out.exists() and out.stat().st_size > 0):
            out.unlink(missing_ok=True)
            job["pct"] = 0
            proc = go(fallback)
        if job.get("status") == "canceled":
            out.unlink(missing_ok=True)
        elif proc.returncode == 0 and out.exists() and out.stat().st_size > 0:
            job.update(status="done", pct=100)
            _lib_state["dirty"] = True
        else:
            out.unlink(missing_ok=True)
            tail = "".join(errbuf).strip().splitlines()
            job.update(status="error", error=(tail[-1] if tail else "ffmpeg failed")[:300])
    except Exception as e:  # noqa: BLE001 - report whatever went wrong to the page
        job.update(status="error", error=str(e)[:300])
    finally:
        job.pop("proc", None)
        for t in temps or []:
            try:
                t.unlink(missing_ok=True)
            except OSError:
                pass


# Pictures a browser can not show (HEIC from a phone, TIFF) are served as a JPEG made once and kept.
_NOT_BROWSER_IMG = {".heic", ".heif", ".tif", ".tiff"}


def _image_for_view(p: Path) -> Optional[Path]:
    try:
        st = p.stat()
    except OSError:
        return None
    key = hashlib.sha1(f"{p.resolve()}|{st.st_mtime_ns}|{st.st_size}|view".encode()).hexdigest()
    out = THUMBS_DIR / f"{key}.jpg"
    if out.exists() and out.stat().st_size > 0:
        return out
    try:
        _ensure_heif_opener()
        from PIL import Image, ImageOps
        with Image.open(p) as im:
            im.load()
            im = ImageOps.exif_transpose(im)
            im.thumbnail((8000, 8000))
            im.convert("RGB").save(out, "JPEG", quality=92)
    except Exception:
        return None
    return out if out.exists() and out.stat().st_size > 0 else None


@api.get("/media")
def media_file(path: str):
    """A picture, video or sound file for the in-app player. Supports seeking (Range)."""
    p = Path(path)
    ext = p.suffix.lower()
    if not p.is_file() or ext not in (_IMG_EXT | _VID_EXT | _EDIT_VID_EXT | _AUD_EXT):
        raise HTTPException(404, "Not found")
    if ext in _NOT_BROWSER_IMG:
        shown = _image_for_view(p)
        if not shown:
            raise HTTPException(415, "This picture can not be shown")
        return FileResponse(str(shown), media_type="image/jpeg", headers={"Cache-Control": "private, max-age=60"})
    return FileResponse(str(p), media_type=_MEDIA_TYPES.get(ext), headers={"Cache-Control": "private, max-age=60"})


# A video the player can not decode (H.265 from a phone, AVI, WMV, ProRes, an odd MKV) is turned into a plain
# H.264 + AAC MP4 once and kept, so it plays inside Foldreel. A video that is already H.264 is only re-wrapped,
# which takes seconds; anything else is re-encoded, which takes about as long as the video lasts or less.
_PLAY_DIR = BASE_DIR / "playback"
_PLAY_CAP = 3 * 1024 ** 3
_play_jobs: Dict[str, dict] = {}
_play_lock = threading.Lock()
_play_slots = threading.Semaphore(1)


def _play_out(p: Path) -> Path:
    st = p.stat()
    key = hashlib.sha1(f"{p.resolve()}|{st.st_mtime_ns}|{st.st_size}|play1".encode()).hexdigest()
    return _PLAY_DIR / f"{key}.mp4"


def _play_prune() -> None:
    try:
        files = sorted(_PLAY_DIR.glob("*.mp4"), key=lambda f: f.stat().st_mtime)
        total = sum(f.stat().st_size for f in files)
        while files and total > _PLAY_CAP:
            f = files.pop(0)
            total -= f.stat().st_size
            f.unlink(missing_ok=True)
    except OSError:
        pass


def _play_make(key: str, src: Path, out: Path) -> None:
    job = _play_jobs[key]
    tmp = out.with_suffix(".part.mp4")
    try:
        ff = _ffmpeg_bin()
        if not ff:
            job.update(status="error", error="ffmpeg is missing")
            return
        probe = tool_path("ffprobe") or shutil.which("ffprobe")
        duration, vcodec = 0.0, ""
        if probe:
            try:
                r = subprocess.run([probe, "-v", "error", "-select_streams", "v:0", "-show_entries",
                                    "stream=codec_name:format=duration", "-of", "json", str(src)],
                                   capture_output=True, timeout=30, creationflags=CREATE_NO_WINDOW)
                info = json.loads(r.stdout.decode("utf-8", "replace") or "{}")
                vcodec = ((info.get("streams") or [{}])[0].get("codec_name") or "").lower()
                duration = float((info.get("format") or {}).get("duration") or 0)
            except (subprocess.TimeoutExpired, OSError, ValueError, TypeError):
                pass
        _PLAY_DIR.mkdir(parents=True, exist_ok=True)
        _play_prune()
        video = ["-c:v", "copy"] if vcodec == "h264" else [
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
            "-vf", "scale='min(1920,iw)':-2", "-threads", _FF_THREADS]
        argv = [ff, "-v", "error", "-nostdin", "-y", "-threads", _FF_THREADS, "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?", *video,
                "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", "-progress", "pipe:1", "-nostats", str(tmp)]
        with _play_slots:
            proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=BG_FLAGS)
            for raw in proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if line.startswith("out_time_us=") and duration > 0:
                    try:
                        job["pct"] = max(0, min(99, int(int(line[12:]) / 1_000_000 * 100 / duration)))
                    except ValueError:
                        pass
            err = proc.stderr.read().decode("utf-8", "replace").strip()
            rc = proc.wait()
        if rc != 0 or not tmp.exists() or tmp.stat().st_size == 0:
            job.update(status="error", error=(err.splitlines() or ["ffmpeg could not convert this video"])[-1][:200])
            tmp.unlink(missing_ok=True)
            return
        os.replace(tmp, out)
        job.update(status="ready", pct=100)
    except Exception as e:  # noqa: BLE001
        log.exception("playback copy failed")
        job.update(status="error", error=str(e)[:200])
        tmp.unlink(missing_ok=True)


@api.get("/media/play/status")
def media_play_status(path: str):
    """Starts making a playable copy of a video if there is none, and says how far it is."""
    p = Path(path)
    if not p.is_file() or p.suffix.lower() not in (_VID_EXT | _EDIT_VID_EXT):
        raise HTTPException(404, "Not found")
    out = _play_out(p)
    if out.exists() and out.stat().st_size > 0:
        out.touch()
        return {"status": "ready", "pct": 100}
    key = out.stem
    with _play_lock:
        job = _play_jobs.get(key)
        if job is None or (job["status"] == "error" and time.time() - job.get("at", 0) > 60):
            job = _play_jobs[key] = {"status": "running", "pct": 0, "error": "", "at": time.time()}
            threading.Thread(target=_play_make, args=(key, p, out), name="play-copy", daemon=True).start()
    if job["status"] == "error":
        job["at"] = job.get("at") or time.time()
    return {"status": job["status"], "pct": job["pct"], "error": job.get("error", "")}


@api.get("/media/play")
def media_play(path: str):
    """The playable copy made by /media/play/status. Supports seeking (Range)."""
    p = Path(path)
    if not p.is_file():
        raise HTTPException(404, "Not found")
    out = _play_out(p)
    if not out.exists() or out.stat().st_size == 0:
        raise HTTPException(404, "Not ready")
    return FileResponse(str(out), media_type="video/mp4", headers={"Cache-Control": "private, max-age=60"})


def _edit_source(path: str) -> Path:
    p = Path(path)
    if not p.is_file() or not _edit_kind(p):
        raise HTTPException(404, "Not a photo, video or sound file")
    return p


@api.get("/edit/info")
def edit_info(path: str):
    return _edit_probe(_edit_source(path))


def _edit_cached_png(p: Path, tag: str, build=None, render=None) -> Path:
    st = p.stat()
    key = hashlib.sha1(f"{p.resolve()}|{st.st_mtime_ns}|{st.st_size}|{tag}".encode()).hexdigest()
    out = THUMBS_DIR / f"{key}.png"
    if out.exists() and out.stat().st_size > 0:
        return out
    ff = _ffmpeg_bin()
    if not ff:
        raise HTTPException(500, "ffmpeg is missing")
    THUMBS_DIR.mkdir(parents=True, exist_ok=True)
    with _ff_light:
        if not (out.exists() and out.stat().st_size > 0):  # another request may have made it while this one waited
            try:
                if render:
                    render(ff, out)
                else:
                    subprocess.run(build(ff, out), capture_output=True, timeout=120, creationflags=BG_FLAGS)
            except Exception:
                pass
    if not out.exists() or out.stat().st_size == 0:
        out.unlink(missing_ok=True)
        raise HTTPException(404, "Could not make the picture")
    return out


@api.get("/edit/filmstrip")
def edit_filmstrip(path: str, count: int = Query(12, ge=2, le=40), height: int = Query(56, ge=24, le=160)):
    """One picture holding `count` frames side by side, for the timeline."""
    p = _edit_source(path)
    if _edit_kind(p) != "video":
        raise HTTPException(404, "Only videos have frames")
    dur = float(_edit_probe(p).get("duration") or 0)
    if dur <= 0:
        raise HTTPException(404, "No length")

    def render(ff, out):
        # One quick jump to each spot (keyframe only, one thread) instead of decoding the whole video.
        from concurrent.futures import ThreadPoolExecutor
        from PIL import Image
        import io

        def grab(i):
            t = dur * (i + 0.5) / count
            # Only key frames are decoded, which is a fraction of the work; the plain seek is the fallback.
            for skip in (["-skip_frame", "nokey"], []):
                r = subprocess.run([ff, "-v", "error", "-nostdin", "-threads", "1", *skip, "-ss", f"{t:.3f}",
                                    "-i", str(p), "-frames:v", "1", "-an", "-sn", "-vf", f"scale=-2:{height}",
                                    "-f", "image2pipe", "-c:v", "mjpeg", "-q:v", "4", "-"],
                                   capture_output=True, timeout=30, creationflags=BG_FLAGS)
                try:
                    if r.stdout:
                        return Image.open(io.BytesIO(r.stdout)).convert("RGB")
                except Exception:  # noqa: BLE001
                    pass
            return None

        with ThreadPoolExecutor(max_workers=2) as ex:
            frames = list(ex.map(grab, range(count)))
        good = [f for f in frames if f is not None]
        if not good:
            return
        w, h = good[0].size
        strip = Image.new("RGB", (w * count, h), (0, 0, 0))
        last = good[0]
        for i, f in enumerate(frames):
            last = f if f is not None else last
            strip.paste(last, (i * w, 0))
        strip.save(out, "PNG")
    return FileResponse(str(_edit_cached_png(p, f"film|{count}|{height}", render=render)), media_type="image/png")


@api.get("/edit/waveform")
def edit_waveform(path: str, width: int = Query(1200, ge=100, le=4000), height: int = Query(48, ge=16, le=160)):
    p = _edit_source(path)
    if _edit_kind(p) == "image" or not _edit_probe(p).get("has_audio"):
        raise HTTPException(404, "No sound")

    def build(ff, out):
        return [ff, "-hide_banner", "-y", "-i", str(p), "-vn", "-filter_complex",
                f"aformat=channel_layouts=mono,showwavespic=s={width}x{height}:colors=0x8fb3ff", "-frames:v", "1", str(out)]
    return FileResponse(str(_edit_cached_png(p, f"wave|{width}|{height}", build)), media_type="image/png")


@api.post("/edit/export")
def edit_export(body: EditExportIn):
    p = _edit_source(body.path)
    info = _edit_probe(p)
    ff = _ffmpeg_bin()
    if not ff:
        raise HTTPException(500, "ffmpeg is missing")
    ops = body.ops
    if int(ops.rotate or 0) % 90:
        raise HTTPException(400, "Rotation must be a multiple of 90")
    fmt = _edit_out_format(info["kind"], ops, p)
    if fmt == "mp3" and not info["has_audio"]:
        raise HTTPException(400, "This file has no sound")
    out = _edit_out_path(p, fmt)
    cmd, out_len, temps = _edit_command(ff, p, info, ops, out, fmt)
    fast = _edit_turn_only_command(ff, p, info, ops, out, fmt)
    fallback = None
    if fast:
        cmd, fallback = fast, cmd  # if the quick way fails for this file, the full edit runs instead
    while len(_edit_jobs) >= _EDIT_JOB_CAP:
        _edit_jobs.pop(next(iter(_edit_jobs)))
    job_id = uuid.uuid4().hex
    _edit_jobs[job_id] = {"status": "running", "pct": 0, "out_path": str(out), "out_name": out.name, "error": ""}
    threading.Thread(target=_edit_run, args=(job_id, cmd, out_len, out, temps, fallback), daemon=True).start()
    return {"id": job_id, "out_path": str(out), "out_name": out.name}


def _edit_job_public(job_id: str) -> dict:
    j = _edit_jobs.get(job_id)
    if not j:
        raise HTTPException(404, "No such export")
    return {k: v for k, v in j.items() if k != "proc"} | {"id": job_id}


@api.get("/edit/export/{job_id}")
def edit_export_status(job_id: str):
    return _edit_job_public(job_id)


@api.post("/edit/export/{job_id}/cancel")
def edit_export_cancel(job_id: str):
    j = _edit_jobs.get(job_id)
    if not j:
        raise HTTPException(404, "No such export")
    if j.get("status") == "running":
        j["status"] = "canceled"
        proc = j.get("proc")
        if proc:
            try:
                proc.kill()
            except Exception:
                pass
    return _edit_job_public(job_id)


@api.get("/organize/thumb")
def organize_thumb(path: str, size: int = Query(320, ge=64, le=4000)):
    size = _thumb_size(size)
    # Same idea as /thumb, minus the _under_output check - both bulk rename
    # and Convert deliberately work on any file the user picks, not just
    # Foldreel's own output folder.
    p = Path(path)
    ext = p.suffix.lower()
    if not p.is_file() or ext not in (_IMG_EXT | _VID_EXT):
        raise HTTPException(404, "Not found")
    if ext in _VID_EXT:
        frame = _video_thumb(p, size)
        if not frame:
            raise HTTPException(404, "No thumbnail")
        return FileResponse(str(frame), media_type="image/png")
    if ext == ".svg":
        return FileResponse(str(p))
    resized = _image_thumb(p, size)
    if not resized:
        return FileResponse(str(p))
    return FileResponse(str(resized), media_type="image/jpeg")


class BulkRenameItem(BaseModel):
    path: str
    new_name: str


class BulkRenameApplyIn(BaseModel):
    items: List[BulkRenameItem]


@api.post("/organize/bulk-rename/apply")
def bulk_rename_apply(body: BulkRenameApplyIn):
    # Two phases, not one rename per item in place: swapping two items (or
    # any longer cycle - reordering 3 files rotates all 3) means an item's
    # target name is still occupied by another item in this same batch that
    # hasn't moved yet. Renaming everything to a guaranteed-unique temp name
    # first, then from temp to its real final name, means neither phase
    # ever collides with another item still mid-move - only with something
    # genuinely unrelated already on disk, which phase 2 still catches.
    plan = []
    errors = []
    for item in body.items:
        src = Path(item.path)
        new_name = Path(item.new_name).name  # collapses any path traversal in the name
        if not src.exists():
            errors.append(f"{item.path}: no longer exists")
            continue
        dest = src.with_name(new_name)
        if dest == src:
            continue
        tmp = src.with_name(f".foldreel-tmp-{uuid.uuid4().hex}")
        try:
            src.rename(tmp)
        except OSError as e:
            errors.append(f"{src.name}: {e}")
            continue
        plan.append({"tmp": tmp, "dest": dest, "orig_path": src, "orig_name": src.name})

    applied = 0
    for step in plan:
        tmp, dest = step["tmp"], step["dest"]
        if dest.exists():
            errors.append(f"{dest.name}: already exists, skipped")
            try:
                tmp.rename(step["orig_path"])
            except OSError:
                errors.append(f"{step['orig_name']}: left as {tmp.name} - please rename it back by hand")
            continue
        try:
            tmp.rename(dest)
        except OSError as e:
            errors.append(f"{step['orig_name']}: {e}")
            try:
                tmp.rename(step["orig_path"])
            except OSError:
                pass
            continue
        db_run(
            """INSERT INTO organize_log
               (id, original_path, original_name, new_path, new_name, rule_id, rule_name,
                content_hash, organized_at, undone)
               VALUES (?, ?, ?, ?, ?, 'bulk-rename', 'Bulk rename', NULL, ?, 0)""",
            (uuid.uuid4().hex, str(step["orig_path"]), step["orig_name"], str(dest), dest.name, _now()),
        )
        applied += 1
    return {"applied": applied, "errors": errors}


# ── sites / per-site auth ───────────────────────────────────────────────────
@api.get("/sites")
def list_sites():
    return {s["site"]: s for s in get_sites()}


@api.get("/sites/{site}")
def get_site(site: str):
    return db_one("SELECT * FROM site_auth WHERE site=?", (site,)) or {"site": site, "cookies_mode": "auto"}


@api.put("/sites/{site}")
def put_site(site: str, body: SiteIn):
    patch = {k: v for k, v in body.model_dump().items() if v is not None}
    if not patch:
        raise HTTPException(400, "Nothing to update")
    _upsert_site(site, patch)
    write_gdl_config()
    return db_one("SELECT * FROM site_auth WHERE site=?", (site,))


@api.delete("/sites/{site}")
def delete_site(site: str):
    db_run("DELETE FROM site_auth WHERE site=?", (site,))
    write_gdl_config()
    return {"ok": True}


@api.post("/sites/{site}/verify")
async def verify_site(site: str, body: VerifyIn):
    write_gdl_config()
    argv = build_argv(body.probe_url.strip(), get_settings(), simulate=True)
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            env=sub_env(), creationflags=CREATE_NO_WINDOW, cwd=str(BASE_DIR),
        )
        out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=45)
    except asyncio.TimeoutError:
        proc.kill()
        return {"ok": False, "message": "Timed out"}
    except FileNotFoundError:
        raise HTTPException(500, "gallery-dl not found")
    out = out_b.decode("utf-8", errors="replace")
    ok = proc.returncode == 0 and not _AUTH_ERR.search(out)
    last = [l for l in out.splitlines() if l.strip()][-1:] or [""]
    return {"ok": ok, "return_code": proc.returncode, "message": last[0][:300], "needs_auth": bool(_AUTH_ERR.search(out))}


@api.post("/sites/{site}/oauth")
async def start_oauth(site: str):
    if site not in OAUTH_SITES:
        raise HTTPException(400, f"'{site}' has no gallery-dl OAuth helper")
    target = f"oauth:{site}"
    if site == "mastodon":
        row = db_one("SELECT instance FROM site_auth WHERE site='mastodon'")
        inst = (row or {}).get("instance") or ""
        if not inst:
            raise HTTPException(400, "Set the Mastodon instance first")
        target = f"oauth:mastodon:{inst}"
    run = OAuthRun()
    _oauth_runs[site] = run
    asyncio.create_task(_oauth_worker(site, run, target))
    for _ in range(60):  # wait up to ~6s for the URL to appear
        if run.url or run.done:
            break
        await asyncio.sleep(0.1)
    return {"url": run.url, "done": run.done, "ok": run.ok, "error": run.error}


@api.get("/sites/{site}/oauth")
def oauth_status(site: str):
    run = _oauth_runs.get(site)
    if not run:
        return {"running": False}
    return {"running": not run.done, "url": run.url, "done": run.done,
            "ok": run.ok, "keys": list(run.keys), "error": run.error}


@api.delete("/sites/{site}/oauth")
async def cancel_oauth(site: str):
    run = _oauth_runs.get(site)
    if run and run.proc and run.proc.returncode is None:
        try:
            if os.name == "nt":
                await asyncio.to_thread(
                    subprocess.run, ["taskkill", "/F", "/T", "/PID", str(run.proc.pid)],
                    capture_output=True, timeout=5, creationflags=CREATE_NO_WINDOW)
            else:
                run.proc.kill()
        except Exception:
            pass
        run.done, run.error = True, "Canceled."
    return {"ok": True}


@app.websocket("/api/ws")
async def ws_endpoint(ws: WebSocket):
    if API_TOKEN and ws.query_params.get("token") != API_TOKEN:
        await ws.close(code=1008)
        return
    await ws_manager.connect(ws)
    try:
        snap = [_job_public(r) for r in db_all(
            "SELECT * FROM jobs WHERE status IN ('queued','running') ORDER BY created_at")]
        await ws.send_text(json.dumps({"type": "snapshot", "jobs": snap}, default=str))
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        ws_manager.disconnect(ws)
    except Exception:
        ws_manager.disconnect(ws)


app.include_router(api)


def _watch_parent_and_exit():
    """FOLDREEL_PARENT_PID is the Electron process that spawned us. Task Manager
    doesn't group this windowless process under the app's entry (that grouping
    is by window ownership, not the actual process tree), so "End Task" on
    Foldreel never reaches us - we'd otherwise be orphaned, left holding the
    port with a token no later launch can ever match. Exit the instant that
    process is gone, by any means: normal quit, crash, or a kill.

    On POSIX this now matters even for a clean kill: the packaged backend is
    spawned `detached` there (its own process group, so Electron's own
    stopBackend() can kill the whole PyInstaller bootloader tree via
    killpg), which also means it's no longer in Electron's process group and
    so no longer gets reaped for free by a SIGKILL sent to that group (e.g.
    Force Quit, or any kill that skips Electron's normal quit event). This
    poll is what replaces that lost safety net."""
    pid = os.environ.get("FOLDREEL_PARENT_PID")
    if not pid:
        return
    pid = int(pid)
    if os.name == "nt":
        PROCESS_SYNCHRONIZE = 0x00100000
        INFINITE = 0xFFFFFFFF
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_SYNCHRONIZE, False, pid)
        if not handle:
            return
        ctypes.windll.kernel32.WaitForSingleObject(handle, INFINITE)
    else:
        # No blocking wait-for-exit primitive without extra dependencies;
        # signal 0 raises if the pid is gone (or ESRCH) without actually
        # sending a signal, which is the standard portable "is it alive"
        # check. A few seconds of staleness on exit is an acceptable
        # trade-off for not pulling in a new dependency for this alone.
        while True:
            try:
                os.kill(pid, 0)
            except OSError:
                break
            time.sleep(3)
    log.warning("Parent process %s exited; shutting down.", pid)
    os._exit(0)


if __name__ == "__main__":
    threading.Thread(target=_watch_parent_and_exit, daemon=True).start()
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="info")
