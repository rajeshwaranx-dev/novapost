"""
AskMovies Poster Bot — single-owner edition.
Entry point: registers handlers and starts polling.

Environment: BOT_TOKEN, MONGO_URL (required) · MONGO_DB_NAME, TMDB_API_KEY,
             FILESTORE_BOT, ADMIN_IDS (optional)

Files:
  config.py      env vars, constants, caption defaults
  state.py       in-memory state
  db.py          MongoDB (settings + posts)
  duplicate.py   duplicate-mode rule
  parser.py      log message parsing, button extraction, post keys
  tmdb.py        poster + rating
  caption.py     caption builder, send_post, retry
  handlers.py    channel post handlers (core logic)
  commands.py    all commands
  panel.py       control panel (/bsettings): settings, health, test post, posts, dashboard
  start.py       premium /start home screen
  health.py      health check
  store.py       auto-store: copy files to the DB channel and build filestore links
"""
import datetime

import requests
from telegram import Update
from telegram.ext import ApplicationBuilder, CallbackQueryHandler, CommandHandler, MessageHandler, filters

import commands as c
import db
import panel
import start
import state
from config import ADMIN_IDS, BOT_TOKEN, log
from handlers import handle_channel_post, handle_edited_post, notify_admins


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M")


def _sync_notify(text: str):
    """Blocking DM used on shutdown, when the async bot is already closing."""
    for admin_id in ADMIN_IDS:
        try:
            requests.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                data={"chat_id": admin_id, "text": text, "parse_mode": "HTML"}, timeout=10,
            )
        except Exception as exc:
            log.warning("Offline notify to %s failed: %s", admin_id, exc)


async def on_startup(app):
    await db.load_settings()
    await db.load_posts()
    await db.load_stored()
    pairs = state.settings["pairs"]
    log.info("✅ Bot started. Pairs: %d, Posts: %d", len(pairs), len(state.posts))
    state.event(f"🚀 started — {len(pairs)} pair(s), auto-store {'on' if state.settings.get('auto_store') else 'off'}")
    await notify_admins(
        app.bot,
        f"✅ <b>Poster Bot Online</b>\n\n🕐 {_now()} UTC\n"
        f"📂 Channel pairs: {len(pairs)}\n📦 Posts loaded: {len(state.posts)}",
    )


async def on_error(update, context):
    log.error("Unhandled error: %s", context.error, exc_info=context.error)


if __name__ == "__main__":
    if not ADMIN_IDS:
        log.warning("⚠️ ADMIN_IDS not set — all admin commands are DISABLED")

    # NOTE: keep PTB's default sequential update handling (no concurrent_updates);
    # the post logic relies on it.
    app = ApplicationBuilder().token(BOT_TOKEN).post_init(on_startup).build()

    cmds = {
        "start": start.start_command, "commands": c.commands_command,
        "bsettings": panel.settings_command, "bsetting": panel.settings_command,
        "settings": panel.settings_command, "cancel": panel.cancel_command,
        "set": c.set_command, "unset": c.unset_command,
        "toggle": c.toggle_command, "qemoji": c.qemoji_command, "duplicate": c.duplicate_command,
        "addpair": c.addpair_command, "removepair": c.removepair_command, "pairs": c.pairs_command,
        "pause": c.pause_command, "resume": c.resume_command, "stats": c.stats_command,
        "recentposts": c.recentposts_command, "preview": c.preview_command,
        "repost": c.repost_command, "deletepost": c.deletepost_command,
        "editposter": c.editposter_command,
    }
    for name, fn in cmds.items():
        app.add_handler(CommandHandler(name, fn))

    # Photo + caption "/editposter Title" (CommandHandler only sees text, not captions)
    app.add_handler(MessageHandler(
        filters.PHOTO & filters.ChatType.PRIVATE & filters.CaptionRegex(r"(?i)^/editposter"),
        c.editposter_command,
    ))

    # Settings panel: button presses + typed values from admins
    app.add_handler(CallbackQueryHandler(panel.on_callback, pattern=r"^p:"))
    app.add_handler(CallbackQueryHandler(start.on_callback, pattern=r"^h:"))
    app.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, panel.on_text))

    # Channel listeners
    app.add_handler(MessageHandler(
        filters.ChatType.CHANNEL & ~filters.UpdateType.EDITED, handle_channel_post))
    app.add_handler(MessageHandler(
        filters.ChatType.CHANNEL & filters.UpdateType.EDITED, handle_edited_post))
    app.add_error_handler(on_error)

    log.info("🤖 Poster Bot starting (polling)")
    reason = "Stopped (systemctl stop/restart or Ctrl+C)"
    try:
        app.run_polling(
            drop_pending_updates=True,
            allowed_updates=["message", "edited_message", "channel_post",
                             "edited_channel_post", "callback_query"],
        )
    except Exception as exc:
        reason = f"Crashed: {type(exc).__name__}: {str(exc)[:200]}"
        raise
    finally:
        _sync_notify(
            f"⚠️ <b>Poster Bot Offline</b>\n\n🕐 {_now()} UTC\n❗ {reason}\n"
            f"📊 New posts this session: {state.stats['total']}"
        )
      
