"""
store.py — Auto-store: no filestore button or caption link needed.

When a file arrives in a log channel the bot
  1. copies it into the filestore's DB channel (copy_message → new message id)
  2. saves  file_unique_id → db message id  in MongoDB (so the same file is never stored twice)
  3. builds the filestore link  https://t.me/<filestore_bot>?start=fs_<base64(db message id)>
  4. optionally announces the id in the log channel

The filestore bot then serves the file from its DB channel exactly as before.
Requires: the bot is an admin of the DB channel (post rights) and `db_channel_id` is set.
"""
import base64
import datetime
import html

import db
import state
from caption import tg_retry
from config import FILESTORE_BOT, log
from parser import entry_from_url

ANNOUNCE_PREFIX = "🆔 Stored"      # the bot ignores its own announcements


def file_info(msg) -> tuple[str | None, str]:
    """(file_unique_id, file_name) for a document / video / audio message, else (None, "")."""
    for attr in ("document", "video", "audio"):
        f = getattr(msg, attr, None)
        if f:
            return f.file_unique_id, (getattr(f, "file_name", None) or "")
    return None, ""


def log_text(msg) -> str:
    """Text to parse: the real file name first, then the caption (for Lang:/Quality: lines)."""
    _, name = file_info(msg)
    caption = (msg.caption or msg.text or "").strip()
    first = caption.splitlines()[0].strip() if caption else ""
    if not name or first == name:
        return caption or name
    return f"{name}\n{caption}" if caption else name


def db_channel() -> int | None:
    value = state.settings.get("db_channel_id") or 0
    return -abs(int(value)) if value else None


def filestore_bot() -> str:
    return (state.settings.get("filestore_bot") or FILESTORE_BOT or "").lstrip("@")


def make_link(db_msg_id: int) -> str:
    code = base64.urlsafe_b64encode(str(db_msg_id).encode()).decode().rstrip("=")
    return f"https://t.me/{filestore_bot()}?start=fs_{code}"


async def entry_for(bot, msg, meta: dict) -> tuple[dict, int, bool]:
    """
    Store the file (once) and return (file entry, db message id, newly_copied).
    Raises RuntimeError / Telegram errors with a readable message on failure.
    """
    unique_id, name = file_info(msg)
    if not filestore_bot():
        raise RuntimeError("Filestore bot username is not set (/bsettings → Filestore)")

    known = state.stored.get(unique_id)
    if known:
        db_msg_id, is_new = known["db_msg_id"], False
        state.event(f"♻️ already stored → DB id {db_msg_id}")
    else:
        chat = db_channel()
        if not chat:
            raise RuntimeError("DB channel is not set (/bsettings → Delivery → DB Channel)")
        copied = await tg_retry(lambda: bot.copy_message(
            chat_id=chat, from_chat_id=msg.chat.id, message_id=msg.message_id))
        db_msg_id, is_new = copied.message_id, True
        doc = {
            "db_msg_id": db_msg_id, "name": name or meta.get("filename", ""),
            "log_channel": str(msg.chat.id), "log_msg_id": msg.message_id,
            "stored_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        state.stored[unique_id] = doc
        try:
            await db.save_stored(unique_id, doc)
        except Exception as exc:
            log.warning("DB save failed (file IS stored) id=%s: %s", db_msg_id, exc)
        log.info("📥 Stored %r → DB msg %s", doc["name"], db_msg_id)
        state.event(f"📥 copied to DB channel → DB id {db_msg_id}")

    return entry_from_url(make_link(db_msg_id), "", meta), db_msg_id, is_new


async def announce(bot, msg, db_msg_id: int):
    """Reply under the file in the log channel with its id and link."""
    text = (f"{ANNOUNCE_PREFIX} · DB id <code>{db_msg_id}</code>\n"
            f"🔗 {html.escape(make_link(db_msg_id))}")
    try:
        await bot.send_message(chat_id=msg.chat.id, text=text, parse_mode="HTML",
                               reply_to_message_id=msg.message_id, disable_web_page_preview=True)
    except Exception as exc:
        log.warning("Announce failed in %s: %s", msg.chat.id, exc)
      
