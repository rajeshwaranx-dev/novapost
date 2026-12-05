"""
config.py — Environment variables, constants, caption defaults.

Required env vars : BOT_TOKEN, MONGO_URL
Optional env vars : MONGO_DB_NAME, TMDB_API_KEY, FILESTORE_BOT, ADMIN_IDS (comma separated)
No secrets live in the code.
"""
import os
import re
import logging

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("posterbot")


def _require(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"Missing required environment variable: {name}")
    return value


BOT_TOKEN     = _require("BOT_TOKEN")
MONGO_URL     = _require("MONGO_URL")
MONGO_DB_NAME = os.environ.get("MONGO_DB_NAME", "posterbot")
TMDB_API_KEY  = os.environ.get("TMDB_API_KEY", "992a90609f7400986165a20903ab9006")
FILESTORE_BOT = os.environ.get("FILESTORE_BOT", "").lstrip("@")
ADMIN_IDS: set[int] = {
    int(x) for x in os.environ.get("ADMIN_IDS", "").split(",") if x.strip().isdigit()
}

# ── Quality / language constants ──────────────────────────────
QUALITY_ORDER = {"240p": 1, "360p": 2, "480p": 3, "720p": 4, "1080p": 5, "4K": 6, "2160p": 7}
LANG_MAP = {
    "tam": "Tamil", "tel": "Telugu", "hin": "Hindi", "eng": "English",
    "mal": "Malayalam", "kan": "Kannada", "mar": "Marathi", "ben": "Bengali",
}
QUALITY_RE = re.compile(r"\b(240p|360p|480p|720p|1080p|2160p|4K)\b", re.IGNORECASE)
SOURCE_RE = re.compile(
    r"\b(TRUE WEB-DL|WEB-DL|HQ HDRip|HDRip|BluRay|WEBRip|HDCAM|HQ|CAMRip)\b", re.IGNORECASE
)
EP_RE = re.compile(r"\bS\d{1,2}E(\d{1,3})\b|\bEP?\s*(\d{1,3})\b", re.IGNORECASE)

# ── Caption defaults ──────────────────────────────────────────
DEFAULT_NOTE = "<b>Note 💢: If link not working, copy and paste in browser.</b>"
DEFAULT_CAPTION = (
    "{header}\n"
    "🎬 <b>Title: {title}</b>\n"
    "📅 <b>Year : {year}</b>{season}\n"
    "🎞 <b>Quality: {quality}</b>\n"
    "🎧 <b>Audio: {audio}</b>\n"
    "{rating}"
    "\n<b>🔺Telegram File🔻</b>\n"
    "{files}\n\n"
    "{batch}\n\n"
    "{note}\n\n"
    "{join}"
)
DEFAULT_JOIN   = "<b>❤️Join » @{filestore_bot}</b>"
DEFAULT_HEADER = '<a href="https://t.me/{filestore_bot}"><b>AskMovies</b></a>'
