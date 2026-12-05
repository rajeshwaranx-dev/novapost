"""
caption.py — Caption building, batch links, sending with retry.
"""
import asyncio
import base64
import hashlib
import html
import re

import motor.motor_asyncio as motor
from telegram.constants import ParseMode
from telegram.error import BadRequest, NetworkError, RetryAfter

from config import (
    QUALITY_ORDER, DEFAULT_CAPTION, DEFAULT_NOTE, DEFAULT_JOIN, DEFAULT_HEADER,
    FILESTORE_BOT, log,
)
from parser import file_id_from_url
import state

HTML = ParseMode.HTML
CAPTION_LIMIT = 1024       # Telegram's limit for photo captions (visible characters)
_trinity_cols: dict = {}   # (url, db) -> collection; one client per config, not per caption


# ══════════════════════════════════════════════════════════════
#  Telegram retry (replaces the old failed-queue / auto-retry system)
# ══════════════════════════════════════════════════════════════
async def tg_retry(fn, attempts: int = 3):
    """
    Call fn() (returns an awaitable). Retries flood-waits and network errors.
    BadRequest (bad caption, message not found…) is never retried.
    """
    for attempt in range(1, attempts + 1):
        try:
            return await fn()
        except RetryAfter as exc:
            if attempt == attempts:
                raise
            delay = exc.retry_after
            delay = delay.total_seconds() if hasattr(delay, "total_seconds") else delay
            await asyncio.sleep(delay + 1)
        except BadRequest:
            raise
        except NetworkError:
            if attempt == attempts:
                raise
            await asyncio.sleep(5 * attempt)


def visible_len(caption: str) -> int:
    """Length Telegram counts: visible text only, HTML tags excluded."""
    return len(html.unescape(re.sub(r"<[^>]+>", "", caption)))


async def send_post(bot, channel: str, poster: str | None, caption: str):
    """Send as photo (if poster) else text. Pins if enabled. Raises on failure."""
    s   = state.settings
    msg = None
    if poster and s.get("poster_enabled", True) and visible_len(caption) <= CAPTION_LIMIT:
        try:
            msg = await tg_retry(lambda: bot.send_photo(
                chat_id=channel, photo=poster, caption=caption, parse_mode=HTML))
        except BadRequest as exc:
            log.warning("Photo rejected in %s: %s — sending text instead", channel, exc)
    if msg is None:
        msg = await tg_retry(lambda: bot.send_message(
            chat_id=channel, text=caption, parse_mode=HTML, disable_web_page_preview=True))
    if s.get("pin_posts"):
        try:
            await bot.pin_chat_message(chat_id=channel, message_id=msg.message_id,
                                       disable_notification=True)
        except Exception as exc:
            log.warning("Pin failed in %s: %s", channel, exc)
    return msg


# ══════════════════════════════════════════════════════════════
#  Batch link ("Get all files")
# ══════════════════════════════════════════════════════════════
def _trinity_col(url: str, db_name: str):
    key = (url, db_name)
    if key not in _trinity_cols:
        _trinity_cols[key] = motor.AsyncIOMotorClient(url)[db_name]["batches"]
    return _trinity_cols[key]


async def _batch_link(files: list, s: dict, fs_bot: str, worker: str) -> str:
    msg_ids = []
    for f in files:
        fid = file_id_from_url(f["link"])
        if fid.startswith("fs_"):
            try:
                msg_ids.append(int(base64.urlsafe_b64decode(fid[3:] + "==").decode()))
            except Exception:
                pass

    if not msg_ids:
        return f"{worker}/" if worker else f"https://t.me/{fs_bot}"

    mode      = s.get("batch_mode", "batchkey")
    t_url     = s.get("trinity_mongo_url", "")
    db_chan   = abs(int(s.get("db_channel_id") or 0))
    ids       = sorted(msg_ids)

    if mode == "batchkey" and t_url:
        key = hashlib.md5("_".join(map(str, ids)).encode()).hexdigest()[:12]
        try:
            await _trinity_col(t_url, s.get("trinity_db_name") or "Leechx").update_one(
                {"_id": key}, {"$set": {"msg_ids": ids}}, upsert=True)
        except Exception as exc:
            log.warning("⚠️ Trinity MongoDB batch store failed: %s", exc)
        raw = f"batchkey_{key}"
    elif mode == "range" and db_chan:
        raw = f"get-{ids[0] * db_chan}-{ids[-1] * db_chan}"
    else:
        raw = "get-" + "-".join(map(str, ids))

    param = base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")
    return f"{worker}/?start={param}" if worker else f"https://t.me/{fs_bot}?start={param}"


# ══════════════════════════════════════════════════════════════
#  Caption
# ══════════════════════════════════════════════════════════════
def _render(template: str, values: dict) -> str:
    try:
        return template.format(**values)
    except Exception as exc:
        log.warning("Custom caption failed (%s) — using default", exc)
        return DEFAULT_CAPTION.format(**values)


async def build_caption(data: dict) -> str:
    s             = state.settings
    fs_bot        = s.get("filestore_bot") or FILESTORE_BOT
    worker        = (s.get("worker_url") or "").rstrip("/")
    emojis        = s.get("quality_emojis") or {}
    quality_label = data.get("quality_label", "WEB-DL")
    languages     = data.get("languages") or []
    is_series     = data.get("is_series", False)

    files = sorted(
        data.get("files") or [],
        key=lambda f: (f.get("ep") or 999, QUALITY_ORDER.get(f.get("quality", ""), 99)),
    )

    def link(f: dict) -> str:
        fid = file_id_from_url(f["link"])
        return f"{worker}/?start={fid}" if worker else f["link"]

    def movie_line(f: dict) -> str:
        label = f.get("display_name") or f.get("quality") or "HD"
        return f'<b>🔥 <a href="{link(f)}">{label}</a></b>'

    # ── File lines ────────────────────────────────────────────
    # Series with 2+ distinct episodes → "EP01 : 480p | 720p"; otherwise one 🔥 line per file
    unique_eps = {f.get("ep") for f in files if f.get("ep") is not None}
    multi_ep   = is_series and len(unique_eps) > 1

    parts: list[str] = []
    if multi_ep:
        by_ep: dict = {}
        for f in files:
            if f.get("ep") is not None:
                by_ep.setdefault(f["ep"], []).append(f)
        for ep, group in sorted(by_ep.items()):
            qs = []
            for f in group:
                q = f.get("quality") or quality_label or "HD"
                qs.append(f'<a href="{link(f)}"><b>{emojis.get(q, "")}{q}</b></a>')
            parts.append(f'🌊 <b>EP{ep:02d} :</b> {" | ".join(qs)}')
        singles = [f for f in files if f.get("ep") is None]
        if by_ep and singles:
            parts.append("")
        parts += [movie_line(f) for f in singles]
    else:
        parts = [movie_line(f) for f in files]

    sep        = "\n" if multi_ep else "\n\n"
    file_lines = "\n" + sep.join(parts) if parts else ""

    # ── Batch section ─────────────────────────────────────────
    if multi_ep and files:
        by_quality: dict = {}
        for f in files:
            by_quality.setdefault(f.get("quality") or quality_label or "HD", []).append(f)
        links = []
        for q, group in by_quality.items():
            links.append(f'<a href="{await _batch_link(group, s, fs_bot, worker)}"><b>{q}</b></a>')
        batch_section = f'<b>📦 Get all files for:</b> {" | ".join(links)}'
    else:
        blink = await _batch_link(files, s, fs_bot, worker) if files else f"https://t.me/{fs_bot}"
        batch_section = f'<b>📦 Get all files:</b> <a href="{blink}"><b>Click Here</b></a>'

    # ── Season / rating ───────────────────────────────────────
    season_line = ""
    if is_series:
        sm = re.search(r"S(\d{1,2})", data.get("filename", ""), re.IGNORECASE)
        if sm:
            season_line = f"\n💫 <b>Season: {int(sm.group(1))}</b>"

    rating      = data.get("tmdb_rating")
    rating_line = f"⭐ <b>Rating: {rating}</b>\n" if (rating and s.get("rating_enabled", True)) else ""

    def fill(text: str) -> str:
        return text.replace("{filestore_bot}", fs_bot)

    return _render(s.get("caption") or DEFAULT_CAPTION, {
        "title":         data["title"],
        "year":          data.get("year") or "N/A",
        "quality":       quality_label,
        "audio":         " + ".join(languages) if languages else "Multi",
        "season":        season_line,
        "rating":        rating_line,
        "files":         file_lines,
        "batch":         batch_section,
        "filestore_bot": fs_bot,
        "join":          fill(s.get("join_text") or DEFAULT_JOIN),
        "header":        fill(s.get("header_text") or DEFAULT_HEADER),
        "note":          s.get("note_text") or DEFAULT_NOTE,
    })
            
