"""
commands.py — All commands. Everything except /start is admin-only (ADMIN_IDS).

Settings are table-driven: /set <key> <value>, /unset <key>, /toggle <name> on|off.
Add a new setting by adding a row to FIELDS or TOGGLES — no new command needed.
"""
import functools
import html
import re
from zoneinfo import ZoneInfo

from telegram import InputMediaPhoto, Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

import db
import state
from caption import build_caption, send_post, tg_retry
from config import ADMIN_IDS, log
from duplicate import MODES, LABELS

HTML = ParseMode.HTML
MAX_PAIRS = 3


# ── helpers ───────────────────────────────────────────────────
def admin_only(fn):
    @functools.wraps(fn)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        if not user or user.id not in ADMIN_IDS:
            if update.effective_message:
                await update.effective_message.reply_text("⛔ You are not authorized.")
            return
        return await fn(update, context)
    return wrapper


async def _reply(update: Update, text: str):
    await update.effective_message.reply_text(text, parse_mode=HTML, disable_web_page_preview=True)


def _live_posts() -> list[dict]:
    return [p for p in state.posts.values() if not p.get("deleted")]


async def _resolve(update: Update, query: str) -> list[dict] | None:
    """Posts matching a title (exact first, then substring). Replies and returns None if unusable."""
    q = query.strip().lower()
    live = _live_posts()
    hits = [p for p in live if p["title"].lower() == q] or [p for p in live if q in p["title"].lower()]
    titles = {p["title"] for p in hits}
    if not hits:
        await _reply(update, f"❌ No post found for <b>{html.escape(query)}</b>\n\nUse /recentposts.")
        return None
    if len(titles) > 1:
        names = "\n".join(f"• {html.escape(t)}" for t in sorted(titles))
        await _reply(update, f"⚠️ Several titles match — be more specific:\n{names}")
        return None
    return hits


# ── general ───────────────────────────────────────────────────
@admin_only
async def commands_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _reply(update, (
        "📋 <b>Commands</b>\n\n"
        "<b>⚙️ Settings</b>\n"
        "/bsettings — Open the control panel (also /settings)\n"
        "/set key value — caption, header, join, note, filestore, worker,\n"
        "   trinity_url, trinity_db, batchmode, dbchannel\n"
        "/unset key — Reset one to default\n"
        "/toggle poster|rating|pin|autostore|announce on|off\n"
        "/qemoji 1080p 🔥 — Quality emoji (omit emoji to remove)\n"
        "/duplicate on|off|1day|7day|1month|1year\n\n"
        "<b>📂 Channels</b>\n"
        "/addpair -100log -100pub\n"
        "/removepair -100log\n"
        "/pairs\n\n"
        "<b>🎛 Control</b>\n"
        "/pause · /resume · /stats\n\n"
        "<b>🎬 Posts</b>\n"
        "/recentposts · /preview\n"
        "/repost Title · /deletepost Title\n"
        "Photo + caption <code>/editposter Title</code> — replace poster"
    ))


# ── settings ──────────────────────────────────────────────────
def _header(v: str) -> str:
    if "|" in v:
        text, url = (x.strip() for x in v.split("|", 1))
        return f'<a href="{url}"><b>{text}</b></a>'
    return f'<a href="https://t.me/{{filestore_bot}}"><b>{v}</b></a>'


def _batchmode(v: str) -> str:
    v = v.lower()
    if v not in ("batchkey", "range"):
        raise ValueError
    return v


def _text(v: str) -> str:
    return v.replace("\\n", "\n")


def _url(v: str) -> str:
    v = v.strip()
    if v.startswith("@"):
        v = "https://t.me/" + v[1:]
    elif v.startswith("t.me/"):
        v = "https://" + v
    if not re.fullmatch(r"https?://\S+", v):
        raise ValueError
    return v


def _tz(v: str) -> str:
    try:
        ZoneInfo(v.strip())
    except Exception:
        raise ValueError from None
    return v.strip()


# key -> (settings field, parser, help)
FIELDS = {
    "caption":     ("caption",           _text, "Template: {header} {title} {year} {season} {quality} {audio} {rating} {files} {batch} {note} {join}"),
    "header":      ("header_text",       _header, "Text | https://link"),
    "join":        ("join_text",         _text, "Join line(s), use \\n for new line"),
    "note":        ("note_text",         str, "Note line"),
    "filestore":   ("filestore_bot",     lambda v: v.lstrip("@"), "Filestore bot username"),
    "worker":      ("worker_url",        str, "Worker URL https://..."),
    "trinity_url": ("trinity_mongo_url", str, "Trinity MongoDB URL"),
    "trinity_db":  ("trinity_db_name",   str, "Trinity DB name"),
    "batchmode":   ("batch_mode",        _batchmode, "batchkey | range"),
    "dbchannel":   ("db_channel_id",     int, "DB channel id (range mode)"),
    # /start home screen
    "botname":      ("bot_name",      str,   "Name shown on /start"),
    "welcome":      ("welcome_text",  _text, "Welcome text (HTML). Use {name} {greeting} {bot_name}, \\n for new line"),
    "help":         ("help_text",     _text, "Help screen text (HTML)"),
    "channel_link": ("link_channel",  _url,  "Channel link: https://t.me/... or @name"),
    "group_link":   ("link_group",    _url,  "Group link: https://t.me/... or @name"),
    "author_link":  ("link_author",   _url,  "Author link"),
    "source_link":  ("link_source",   _url,  "Source code link"),
    "donate_link":  ("link_donate",   _url,  "Donation link"),
    "timezone":     ("timezone",      _tz,   "e.g. Asia/Kolkata (used for the greeting)"),
    "tmdb":         ("tmdb_api_key",  str,   "TMDB API key (v3) for posters and ratings"),
}
TOGGLES = {"poster": "poster_enabled", "rating": "rating_enabled", "pin": "pin_posts",
           "autostore": "auto_store", "announce": "announce_id"}


@admin_only
async def set_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    parts = (update.effective_message.text or "").split(None, 2)
    key = parts[1].lower() if len(parts) > 1 else ""
    if key not in FIELDS or len(parts) < 3:
        lines = "\n".join(f"<code>{k}</code> — {html.escape(v[2])}" for k, v in FIELDS.items())
        await _reply(update, f"Usage: /set key value\n\n{lines}")
        return
    field, parse, _ = FIELDS[key]
    try:
        state.settings[field] = parse(parts[2].strip())
    except ValueError:
        await _reply(update, "❌ Invalid value.")
        return
    await db.save_settings()
    await _reply(update, f"✅ <b>{key}</b> updated. Check it with /preview")


@admin_only
async def unset_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    key = context.args[0].lower() if context.args else ""
    if key not in FIELDS:
        await _reply(update, "Usage: /unset key\nKeys: " + ", ".join(FIELDS))
        return
    field = FIELDS[key][0]
    state.settings[field] = db.DEFAULT_SETTINGS[field]
    await db.save_settings()
    await _reply(update, f"✅ <b>{key}</b> reset to default.")


@admin_only
async def toggle_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = [a.lower() for a in context.args]
    if len(args) < 2 or args[0] not in TOGGLES or args[1] not in ("on", "off"):
        await _reply(update, "Usage: /toggle poster|rating|pin|autostore|announce on|off")
        return
    state.settings[TOGGLES[args[0]]] = args[1] == "on"
    await db.save_settings()
    await _reply(update, f"✅ <b>{args[0]}</b> {'🟢 ON' if args[1] == 'on' else '🔴 OFF'}")


@admin_only
async def qemoji_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await _reply(update, "Usage: /qemoji 1080p 🔥   (omit the emoji to remove)")
        return
    quality = context.args[0]
    emojis = state.settings.setdefault("quality_emojis", {})
    if len(context.args) > 1:
        emojis[quality] = context.args[1]
    else:
        emojis.pop(quality, None)
    await db.save_settings()
    await _reply(update, f"✅ Quality emoji for <b>{html.escape(quality)}</b> saved.")


@admin_only
async def duplicate_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    mode = context.args[0].lower() if context.args else ""
    if mode not in MODES:
        current = state.settings.get("duplicate_mode", "on")
        await _reply(update, f"Current: {LABELS[current]}\n\nUsage: /duplicate {'|'.join(MODES)}")
        return
    state.settings["duplicate_mode"] = mode
    await db.save_settings()
    await _reply(update, f"✅ Duplicate mode: {LABELS[mode]}")


# ── channel pairs ─────────────────────────────────────────────
_ID = re.compile(r"^-?\d+$")


@admin_only
async def addpair_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    if len(args) < 2 or not all(_ID.match(a) for a in args[:2]):
        await _reply(update, "Usage: /addpair -100logchannel -100pubchannel")
        return
    log_ch, pub_ch = args[0], args[1]
    pairs = state.settings["pairs"]
    if any(p["log"] == log_ch for p in pairs):
        await _reply(update, f"❌ <code>{log_ch}</code> is already a log channel.")
        return
    if len(pairs) >= MAX_PAIRS:
        await _reply(update, f"❌ Maximum {MAX_PAIRS} pairs. Remove one with /removepair.")
        return
    pairs.append({"log": log_ch, "pub": pub_ch})
    await db.save_settings()
    await _reply(update, f"✅ <code>{log_ch}</code> → <code>{pub_ch}</code> ({len(pairs)}/{MAX_PAIRS})")


@admin_only
async def removepair_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    log_ch = context.args[0] if context.args else ""
    pairs = state.settings["pairs"]
    kept = [p for p in pairs if p["log"] != log_ch]
    if len(kept) == len(pairs):
        await _reply(update, "❌ Not found. Usage: /removepair -100logchannel")
        return
    state.settings["pairs"] = kept
    for k in [k for k in state.pending if k[0] == log_ch]:
        del state.pending[k]
    await db.save_settings()
    await _reply(update, f"🗑 Removed pair for <code>{log_ch}</code>.")


@admin_only
async def pairs_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    pairs = state.settings["pairs"]
    if not pairs:
        await _reply(update, "No pairs yet.\n/addpair -100logchannel -100pubchannel")
        return
    lines = "\n".join(f"📥 <code>{p['log']}</code> → 📺 <code>{p['pub']}</code>" for p in pairs)
    await _reply(update, f"📂 <b>Channel pairs ({len(pairs)}/{MAX_PAIRS})</b>\n\n{lines}")


# ── control ───────────────────────────────────────────────────
@admin_only
async def pause_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state.paused = True
    await _reply(update, "⏸ Paused — no posts will be made.")


@admin_only
async def resume_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state.paused = False
    await _reply(update, "▶️ Resumed.")


@admin_only
async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _reply(update, (
        "📊 <b>Stats</b>\n\n"
        f"Status: {'⏸ Paused' if state.paused else '▶️ Running'}\n"
        f"Started: {state.stats['started_at'][:16]} UTC\n"
        f"New posts this session: {state.stats['total']}\n"
        f"Live posts stored: {len(_live_posts())}"
    ))


# ── posts ─────────────────────────────────────────────────────
SAMPLE_POST = {
    "title": "Sample Movie", "year": "2025", "quality_label": "WEB-DL",
    "languages": ["Tamil", "Telugu"], "is_series": False,
    "filename": "Sample.Movie.2025.WEB-DL.1080p.mkv", "tmdb_rating": "⭐ 8.5/10",
    "files": [{"link": "https://t.me/bot?start=fs_sample", "quality": "1080p",
               "display_name": "Sample.Movie.2025.WEB-DL.1080p.mkv", "ep": None,
               "file_id": "fs_sample"}],
}


async def do_repost(bot, post: dict) -> bool:
    """Send the post again and remember the new message id."""
    try:
        msg = await send_post(bot, post["channel"], post.get("poster"), await build_caption(post))
        post["message_id"], post["has_photo"] = msg.message_id, bool(msg.photo)
        await db.save_post(post["key"], post)
        return True
    except Exception as exc:
        log.error("Repost failed key=%r: %s", post["key"], exc)
        return False


async def do_delete(bot, post: dict) -> bool:
    """
    Delete the Telegram message and mark the post deleted (a small record stays so
    duplicate mode works). Returns False if the message itself couldn't be deleted.
    """
    ok = True
    if post.get("message_id"):
        try:
            await bot.delete_message(chat_id=post["channel"], message_id=post["message_id"])
        except Exception as exc:
            ok = False
            log.warning("Delete failed key=%r: %s", post["key"], exc)
    post.update(deleted=True, files=[], message_id=None, has_photo=False)
    await db.save_post(post["key"], post)
    return ok


@admin_only
async def recentposts_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    recent = sorted(_live_posts(), key=lambda p: p.get("posted_at", ""), reverse=True)[:5]
    if not recent:
        await _reply(update, "No posts yet.")
        return
    lines = "\n\n".join(
        f"🎬 <b>{html.escape(p['title'])}</b> ({html.escape(str(p.get('year') or 'N/A'))})"
        f" — {html.escape(', '.join(p.get('languages') or []) or 'no language')}\n"
        f"   {len(p.get('files', []))} file(s) · <code>{p['channel']}</code>"
        for p in recent
    )
    await _reply(update, f"<b>Recent posts</b>\n\n{lines}")


@admin_only
async def preview_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _reply(update, "<b>Caption preview</b>\n\n" + await build_caption(SAMPLE_POST))


@admin_only
async def repost_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await _reply(update, "Usage: /repost Movie Title")
        return
    hits = await _resolve(update, " ".join(context.args))
    if hits is None:
        return
    done = 0
    for post in hits:
        done += await do_repost(context.bot, post)
    await _reply(update, f"✅ Reposted <b>{html.escape(hits[0]['title'])}</b>: {done}/{len(hits)} post(s).")


@admin_only
async def deletepost_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await _reply(update, "Usage: /deletepost Movie Title")
        return
    hits = await _resolve(update, " ".join(context.args))
    if hits is None:
        return
    gone_failed = 0
    for post in hits:
        if not await do_delete(context.bot, post):
            gone_failed += 1
    text = f"🗑 <b>{html.escape(hits[0]['title'])}</b>: {len(hits)} post(s) removed."
    if gone_failed:
        text += f"\n⚠️ {gone_failed} message(s) couldn't be deleted on Telegram (maybe already gone)."
    await _reply(update, text)


_EDITPOSTER_USAGE = (
    "🖼 <b>Replace a poster</b>\n\nSend a photo with caption:\n"
    "<code>/editposter Movie Title</code>"
)


@admin_only
async def editposter_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if not msg.photo:
        await _reply(update, _EDITPOSTER_USAGE)
        return
    query = re.sub(r"^/editposter(@\w+)?\s*", "", msg.caption or "", flags=re.IGNORECASE).strip()
    if not query:
        await _reply(update, _EDITPOSTER_USAGE)
        return
    hits = await _resolve(update, query)
    if hits is None:
        return

    file_id = msg.photo[-1].file_id
    updated = 0
    for post in hits:
        if not post.get("message_id"):
            continue
        chat, mid = post["channel"], post["message_id"]
        try:
            caption = await build_caption(post)
            if post.get("has_photo"):
                await tg_retry(lambda: context.bot.edit_message_media(
                    chat_id=chat, message_id=mid,
                    media=InputMediaPhoto(media=file_id, caption=caption, parse_mode=HTML)))
            else:
                try:
                    await context.bot.delete_message(chat_id=chat, message_id=mid)
                except Exception:
                    pass
                sent = await tg_retry(lambda: context.bot.send_photo(
                    chat_id=chat, photo=file_id, caption=caption, parse_mode=HTML))
                post["message_id"], post["has_photo"] = sent.message_id, True
            post["poster"] = file_id
            await db.save_post(post["key"], post)
            updated += 1
        except Exception as exc:
            log.error("Poster update failed key=%r: %s", post["key"], exc)
    await _reply(update, f"✅ Poster updated on {updated}/{len(hits)} post(s).")
