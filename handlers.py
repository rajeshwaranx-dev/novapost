"""
handlers.py — Channel post handlers (the core of the bot).

Flow
════
1. A file appears in a LOG channel         → handle_channel_post parses it. If the file link is
                                              already there (caption link or button) it posts now,
                                              otherwise it waits in state.pending
2. The filestore bot adds the link (edit)  → handle_edited_post runs. The link can be an inline
                                              "Get File" button OR a link written in the caption:
      a. find the paired PUBLIC channel
      b. fetch TMDB poster / rating
      c. _plan()  decides which posts change (pure in-memory, no I/O)
      d. _sync()  sends / edits those posts on Telegram and saves them

Per-language posting (Option A)
═══════════════════════════════
  Single-language file (e.g. Tamil)
      • Tamil post exists  → append file, edit post
      • otherwise          → new Tamil post, pre-filled with any multi-audio files
  Multi-audio file (2+ languages)
      • Append to every existing language post for that movie
      • If none exist      → create / append to one "multi" post

  A post is matched by (channel, language, normalised title, year-if-known),
  so small spelling/case differences or a missing year don't create duplicates.

Duplicate mode only applies to movies whose post was deleted — see duplicate.py.
"""
import copy
import datetime

from telegram import Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

import db
import state
from caption import CAPTION_LIMIT, build_caption, send_post, tg_retry, visible_len
from config import ADMIN_IDS, log
from duplicate import is_blocked
from parser import (
    parse_log_message, extract_file_entry, already_stored, post_key, norm,
)
from tmdb import fetch_tmdb
import store

HTML  = ParseMode.HTML
STALE = ("message to edit not found", "message_id_invalid", "message can't be edited")


async def notify_admins(bot, text: str):
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(chat_id=admin_id, text=text, parse_mode=HTML)
        except Exception as exc:
            log.warning("DM to admin %s failed: %s", admin_id, exc)


def pub_for(log_channel: str) -> str | None:
    for pair in state.settings.get("pairs", []):
        if pair["log"] == log_channel:
            return pair["pub"]
    return None


# ══════════════════════════════════════════════════════════════
#  Post lookup + planning (synchronous — no awaits, so atomic)
# ══════════════════════════════════════════════════════════════
def find_post(channel: str, title: str, year, lang: str) -> dict | None:
    """Exact key first, then a tolerant scan (same channel, language, title; year if both known)."""
    exact = state.posts.get(post_key(channel, title, year, lang))
    if exact:
        return exact
    t, l = norm(title), norm(lang)
    for p in state.posts.values():
        if p.get("channel") != channel or p.get("lang", "") != l or norm(p.get("title")) != t:
            continue
        if year and p.get("year") and str(year) != str(p["year"]):
            continue
        return p
    return None


def _plan(pub: str, meta: dict, entry: dict, poster, rating) -> list[dict]:
    """
    Update state.posts for this file and return the posts that must be sent/edited.
    New posts are registered immediately with message_id=None; _sync() sends them.
    """
    title, year = meta["title"], meta.get("year")
    langs       = meta.get("languages") or []
    mode        = state.settings.get("duplicate_mode", "on")
    touched: list[dict] = []

    def add_file(post: dict):
        if already_stored(post["files"], entry["file_id"], entry.get("ep"),
                          entry["quality"], entry.get("display_name", "")):
            log.info("⏭ File already in post %r", post["key"])
            return
        post["files"].append(copy.deepcopy(entry))
        touched.append(post)

    def place(lang_key: str, languages: list, inherited: list):
        """Append to the post for lang_key, or create it (unless a deleted post blocks it)."""
        post = find_post(pub, title, year, lang_key)
        if post and not post.get("deleted"):
            add_file(post)
            return
        if post and is_blocked(mode, post.get("posted_at")):
            log.info("⏭ Duplicate mode %r blocked re-post of %r", mode, post["key"])
            return
        new = {
            "key":           post["key"] if post else post_key(pub, title, year, lang_key),
            "channel":       pub,
            "lang":          norm(lang_key),
            "title":         title,
            "year":          year,
            "languages":     languages,
            "quality_label": meta.get("quality_label", "WEB-DL"),
            "is_series":     meta.get("is_series", False),
            "filename":      meta.get("filename", ""),
            "files":         [copy.deepcopy(f) for f in inherited] + [copy.deepcopy(entry)],
            "tmdb_rating":   rating,
            "poster":        poster,
            "message_id":    None,
            "has_photo":     False,
            "posted_at":     datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "deleted":       False,
        }
        state.posts[new["key"]] = new
        touched.append(new)

    if len(langs) > 1:                                   # ── multi-audio file
        found = False
        for lang in langs:
            post = find_post(pub, title, year, lang)
            if post and not post.get("deleted"):
                found = True
                add_file(post)
        if not found:
            place("multi", langs, [])
    else:                                                # ── single (or unknown) language
        lang  = langs[0] if langs else ""
        multi = find_post(pub, title, year, "multi")
        inherited = multi["files"] if multi and not multi.get("deleted") else []
        place(lang, langs, inherited)

    return touched


# ══════════════════════════════════════════════════════════════
#  Telegram I/O
# ══════════════════════════════════════════════════════════════
async def _save(post: dict):
    try:
        await db.save_post(post["key"], post)
    except Exception as exc:
        log.warning("DB save failed (post IS live) key=%r: %s", post["key"], exc)


async def _send_new(bot, post: dict, caption: str):
    msg = await send_post(bot, post["channel"], post.get("poster"), caption)
    post["message_id"] = msg.message_id
    post["has_photo"]  = bool(msg.photo)
    state.stats["total"] += 1
    log.info("✅ New post key=%r title=%r", post["key"], post["title"])
    state.event(f"✅ posted {post['title']!r} ({post.get('lang') or 'no lang'})")
    await _save(post)


async def _edit(bot, post: dict, caption: str):
    chat, mid = post["channel"], post["message_id"]

    # A photo caption can't exceed 1024 characters and can't be turned into longer text,
    # so once the post outgrows it, replace it with a text post (poster is dropped).
    if post.get("has_photo") and visible_len(caption) > CAPTION_LIMIT:
        log.warning("📏 Caption too long for photo key=%r — switching to text post", post["key"])
        try:
            await bot.delete_message(chat_id=chat, message_id=mid)
        except Exception as exc:
            log.warning("Old photo post delete failed key=%r: %s", post["key"], exc)
        post["message_id"], post["has_photo"], post["poster"] = None, False, None
        await _send_new(bot, post, caption)
        await notify_admins(
            bot,
            f"📏 <b>Post converted to text</b> (too many files for a photo caption)\n"
            f"🎬 {post['title']} ({post.get('year') or 'N/A'})\n📺 <code>{chat}</code>",
        )
        return

    try:
        if post.get("has_photo"):
            await tg_retry(lambda: bot.edit_message_caption(
                chat_id=chat, message_id=mid, caption=caption, parse_mode=HTML))
        else:
            await tg_retry(lambda: bot.edit_message_text(
                chat_id=chat, message_id=mid, text=caption, parse_mode=HTML,
                disable_web_page_preview=True))
    except BadRequest as exc:
        err = str(exc).lower()
        if "not modified" in err:
            pass
        elif any(k in err for k in STALE):
            log.warning("⚠️ Stale post key=%r — re-posting", post["key"])
            post["message_id"], post["has_photo"] = None, False
            await _send_new(bot, post, caption)
            await notify_admins(
                bot,
                f"♻️ <b>Re-posted</b> (old message was gone)\n"
                f"🎬 {post['title']} ({post.get('year') or 'N/A'})\n"
                f"📺 <code>{chat}</code>",
            )
            return
        else:
            raise
    log.info("✏️ Edited post key=%r", post["key"])
    state.event(f"✏️ updated {post['title']!r} ({len(post['files'])} files)")
    await _save(post)


async def _sync(bot, post: dict):
    """Send the post if it has no message yet, otherwise edit it. Never raises."""
    try:
        caption = await build_caption(post)
        if post.get("message_id"):
            await _edit(bot, post, caption)
        else:
            await _send_new(bot, post, caption)
    except Exception as exc:
        log.error("Post failed key=%r: %s", post["key"], exc)
        state.event(f"❌ post failed for {post['title']!r}: {str(exc)[:100]}")
        await notify_admins(
            bot,
            f"❌ <b>Post failed</b>\n🎬 {post['title']} ({post.get('year') or 'N/A'})\n"
            f"📺 <code>{post['channel']}</code>\n⚠️ <i>{str(exc)[:200]}</i>\n\n"
            f"It will be retried automatically when the next file for this movie arrives.",
        )


# ══════════════════════════════════════════════════════════════
#  Handlers
# ══════════════════════════════════════════════════════════════
async def _process(bot, pub: str, meta: dict, entry: dict) -> None:
    """TMDB lookup, then create / update the posts for this file."""
    state.stats["processed"] += 1
    s = state.settings
    poster = rating = None
    if s.get("poster_enabled", True) or s.get("rating_enabled", True):
        poster, rating = await fetch_tmdb(meta["title"], meta.get("year"), meta["languages"])
    if not s.get("poster_enabled", True):
        poster = None
    if not s.get("rating_enabled", True):
        rating = None
    for post in _plan(pub, meta, entry, poster, rating):
        await _sync(bot, post)


def _file_entry(msg, text: str, meta: dict) -> dict | None:
    """File link from an inline button OR from a link written in the text / caption."""
    entities = list(msg.entities or ()) + list(msg.caption_entities or ())
    return extract_file_entry(text, msg.reply_markup, entities, meta)


async def handle_channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    A message arrived in a log channel.
      • link already in it (caption/text or button) → post right away
      • no link yet                                  → remember it; the filestore bot
                                                       will edit the link in
    """
    msg = update.channel_post
    if not msg:
        return
    channel_id = str(msg.chat.id)
    state.stats["seen"] += 1
    state.stats["last_seen"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    pub = pub_for(channel_id)
    if not pub:
        log.info("⏭ Ignored post %s in %s — not a configured log channel (add it in /bsettings → Channels)",
                 msg.message_id, channel_id)
        state.event(f"⏭ post {msg.message_id} in {channel_id}: NOT a log channel — add the pair in 📂 Channels")
        return
    log.info("📨 Log post %s in %s (file=%s, auto_store=%s)", msg.message_id, channel_id,
             store.file_info(msg)[0] is not None, bool(state.settings.get("auto_store")))

    text = (msg.text or msg.caption or "").strip()
    if text.startswith(store.ANNOUNCE_PREFIX):          # our own "stored" announcement
        return
    has_file = store.file_info(msg)[0] is not None
    state.event(f"📨 post {msg.message_id}: file={'yes' if has_file else 'NO (not a document/video/audio)'}, "
                f"auto-store={'on' if state.settings.get('auto_store') else 'OFF'}")
    auto = bool(state.settings.get("auto_store")) and has_file
    if auto:
        text = store.log_text(msg)                      # real file name + caption
    meta = parse_log_message(text)
    if not meta:
        log.info("⏭ Ignored post %s — couldn't read a title from %r", msg.message_id, text[:60])
        state.event(f"⏭ post {msg.message_id}: couldn't read a title from {text[:40]!r}")
        return

    entry = _file_entry(msg, text, meta)                # a link/button already there wins
    if entry and auto:
        state.event("🔗 the message already has a filestore link/button → used as is, NOT copied to the DB channel")
    stored = None
    if not entry and auto:
        if state.paused:
            state.event("⏸ bot is paused — ignored")
            return
        try:
            entry, db_msg_id, is_new = await store.entry_for(context.bot, msg, meta)
            stored = (db_msg_id, is_new)
        except Exception as exc:
            log.error("Auto-store failed for %r: %s", meta["title"], exc)
            state.event(f"❌ auto-store failed: {str(exc)[:120]}")
            await notify_admins(
                context.bot,
                f"❌ <b>Auto-store failed</b>\n🎬 {meta['title']}\n📥 <code>{channel_id}</code>\n"
                f"⚠️ <i>{str(exc)[:200]}</i>\n\nCheck /bsettings → 🩺 Health Check.")
            return

    if entry:
        if not state.paused:
            await _process(context.bot, pub, meta, entry)
            if stored and stored[1] and state.settings.get("announce_id", True):
                await store.announce(context.bot, msg, stored[0])
        return

    log.info("⏳ %r waiting for the filestore bot to add its link (auto-store is off or no file)", meta["title"])
    state.event(f"⏳ {meta['title']!r}: no link yet — waiting for an edit")
    if len(state.pending) >= 500:                       # keep memory bounded
        state.pending.pop(next(iter(state.pending)))
    state.pending[(channel_id, msg.message_id)] = meta


async def handle_edited_post(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """The filestore bot edited a log message (added a button or a link) — build / update the post."""
    msg = update.edited_channel_post
    if not msg or state.paused:
        return

    channel_id = str(msg.chat.id)
    pub = pub_for(channel_id)
    if not pub:
        return

    text = (msg.text or msg.caption or "").strip()
    meta = state.pending.pop((channel_id, msg.message_id), None) or parse_log_message(text)
    if not meta:
        return

    entry = _file_entry(msg, text, meta)
    if not entry:
        return
    await _process(context.bot, pub, meta, entry)
  
