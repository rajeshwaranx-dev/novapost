"""
health.py — Health check shown by the panel (🩺 Health Check).

Checks: bot token · MongoDB · TMDB key · filestore bot · every channel pair
(bot is admin + has the rights it needs) · Trinity DB (batchkey mode).
"""
import asyncio
import datetime
import html

import db
import state
from caption import _trinity_col
from config import FILESTORE_BOT
from tmdb import check_tmdb

TIMEOUT = 10


async def _channel(bot, bot_id: int, label: str, chat_id: str, need: list) -> tuple[bool, str]:
    try:
        chat   = await asyncio.wait_for(bot.get_chat(chat_id), TIMEOUT)
        member = await asyncio.wait_for(bot.get_chat_member(chat_id, bot_id), TIMEOUT)
    except Exception as exc:
        return False, f"❌ {label} <code>{chat_id}</code> — {html.escape(str(exc)[:60])}"
    title = html.escape(chat.title or str(chat_id))
    if member.status != "administrator":
        return False, f"❌ {label} <b>{title}</b> — bot is not an admin ({member.status})"
    missing = [name for attr, name in need if not getattr(member, attr, False)]
    if missing:
        return False, f"⚠️ {label} <b>{title}</b> — missing rights: {', '.join(missing)}"
    return True, f"✅ {label} <b>{title}</b>"


async def run_checks(bot) -> str:
    s = state.settings
    lines: list[str] = []
    problems = 0

    def add(ok: bool, line: str):
        nonlocal problems
        lines.append(line)
        if not ok:
            problems += 1

    # Bot token
    me = None
    try:
        me = await asyncio.wait_for(bot.get_me(), TIMEOUT)
        add(True, f"✅ Bot <b>@{html.escape(me.username or '?')}</b>")
    except Exception as exc:
        add(False, f"❌ Bot token — {html.escape(str(exc)[:60])}")

    # MongoDB
    ok, msg = await db.ping()
    add(ok, f"{'✅' if ok else '❌'} MongoDB — {html.escape(msg)}")

    # TMDB
    ok, msg = await check_tmdb()
    if ok is None:
        add(False, "⚠️ TMDB — key not set (no posters or ratings)")
    else:
        add(ok, f"{'✅' if ok else '❌'} TMDB — {html.escape(msg)}")

    # Filestore bot
    fs = s.get("filestore_bot") or FILESTORE_BOT
    add(bool(fs), f"✅ Filestore <b>@{html.escape(fs)}</b>" if fs else "⚠️ Filestore bot not set")

    # Channel pairs
    pairs = s.get("pairs", [])
    if not pairs:
        add(False, "⚠️ No channel pairs — add one in 📂 Channels")
    elif me:
        pub_need = [("can_post_messages", "post"), ("can_edit_messages", "edit"),
                    ("can_delete_messages", "delete")]
        if s.get("pin_posts"):
            pub_need.append(("can_pin_messages", "pin"))
        for i, p in enumerate(pairs, 1):
            add(*await _channel(bot, me.id, f"Pair {i} log", p["log"], []))
            add(*await _channel(bot, me.id, f"Pair {i} public", p["pub"], pub_need))

    # Auto-store: the bot must be able to post in the DB channel
    if s.get("auto_store"):
        if not s.get("db_channel_id"):
            add(False, "⚠️ Auto-store is ON but the DB channel is not set")
        elif me:
            add(*await _channel(bot, me.id, "DB channel", str(-abs(int(s["db_channel_id"]))),
                                [("can_post_messages", "post")]))

    # Trinity (batch links)
    if s.get("batch_mode") == "batchkey":
        if not s.get("trinity_mongo_url"):
            add(False, "⚠️ Batch mode is batchkey but Trinity URL is not set")
        else:
            try:
                col = _trinity_col(s["trinity_mongo_url"], s.get("trinity_db_name") or "Leechx")
                await asyncio.wait_for(col.database.command("ping"), 8)
                add(True, "✅ Trinity DB — connected")
            except Exception as exc:
                add(False, f"❌ Trinity DB — {html.escape(str(exc)[:60])}")

    seen = state.stats.get("seen", 0)
    if seen:
        try:
            age = (datetime.datetime.now(datetime.timezone.utc)
                   - datetime.datetime.fromisoformat(state.stats["last_seen"])).total_seconds()
            ago = f"{int(age // 60)} min ago" if age >= 60 else "just now"
        except Exception:
            ago = "?"
        lines.append(f"ℹ️ Channel messages seen since start: {seen} · turned into posts: "
                     f"{state.stats.get('processed', 0)} · last {ago}")
    else:
        lines.append("ℹ️ No channel messages received since start — upload a file to a log channel. "
                     "If it stays at 0, the bot isn't receiving that channel (it must be an admin there).")

    verdict = "All checks passed ✅" if not problems else f"{problems} issue(s) found ⚠️"
    return "🩺 <b>Health Check</b>\n\n" + "\n".join(lines) + f"\n\n<b>{verdict}</b>"
    
