"""
panel.py — Inline-button settings panel (/settings).

One message is edited in place as you move between screens:

  Settings ─┬─ toggles: Poster · Rating · Auto-pin · Pause
            ├─ Duplicate   (pick a mode)
            ├─ Batch       (mode, Trinity URL / DB, DB channel)
            ├─ Channels    (list, add pair, remove pair)
            ├─ Caption     (template, header, join, note, quality emoji, preview)
            ├─ Filestore · Worker
            ├─ Health Check · Test Post
            ├─ Posts       (recent posts: repost / delete)
            ├─ Dashboard
            └─ Start Menu  (/start texts, links, timezone) · Home

Typed values: tap a button → the bot asks for the value → you send it → panel refreshes.
Your message is deleted afterwards (so secrets don't stay in the chat). /cancel aborts.
"""
import asyncio
import datetime
import hashlib
import html
import re
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup as M, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

import commands
import db
import health
import start
import state
import store
from caption import build_caption, tg_retry
from commands import (
    FIELDS, MAX_PAIRS, SAMPLE_POST, admin_only, do_delete, do_repost,
)
from config import ADMIN_IDS, FILESTORE_BOT, log
from duplicate import LABELS, MODES

HTML    = ParseMode.HTML


def B(text: str, data: str) -> InlineKeyboardButton:
    """Callback button (the 2nd positional arg of InlineKeyboardButton is a URL, so be explicit)."""
    return InlineKeyboardButton(text, callback_data=data)


ASK_TTL = 300                      # seconds to wait for a typed value
awaiting: dict[int, dict] = {}     # admin user id -> {"key", "chat", "msg", "exp"}

TOGGLES = (("poster_enabled", "Poster"), ("rating_enabled", "Rating"), ("pin_posts", "Auto-pin"))
LABEL = {
    "caption": "Template", "header": "Header", "join": "Join line", "note": "Note",
    "filestore": "Filestore bot", "worker": "Worker URL",
    "trinity_url": "Trinity MongoDB URL", "trinity_db": "Trinity DB name", "dbchannel": "DB channel ID",
    "botname": "Bot name", "welcome": "Welcome text", "help": "Help text",
    "channel_link": "Channel link", "group_link": "Group link", "author_link": "Author link",
    "source_link": "Source link", "donate_link": "Donate link", "timezone": "Timezone",
    "tmdb": "TMDB API key",
}
BACK   = {"caption": "cap", "header": "cap", "join": "cap", "note": "cap", "filestore": "main",
          "worker": "main", "trinity_url": "batch", "trinity_db": "batch", "dbchannel": "dl", "tmdb": "main",
          **{k: "start" for k in ("botname", "welcome", "help", "channel_link", "group_link",
                                  "author_link", "source_link", "donate_link", "timezone")}}
PARENT = {"cap": " › Caption", "batch": " › Batch", "dl": " › Delivery", "start": " › Start Menu", "main": ""}
DEFAULT_WORD = ("caption", "header", "join", "note", "welcome", "help")
DELETE_AFTER = 15                  # seconds before the test post deletes itself
_tasks: set = set()


# ══════════════════════════════════════════════════════════════
#  Typed-value handlers: raise ValueError(message) on bad input
# ══════════════════════════════════════════════════════════════
def _apply_field(key: str):
    field, parse, _ = FIELDS[key]

    def apply(raw: str):
        try:
            state.settings[field] = parse(raw)
        except ValueError:
            raise ValueError("Invalid value") from None
    return apply


def _apply_pair(raw: str):
    parts = raw.split()
    if len(parts) != 2 or not all(re.fullmatch(r"-?\d+", p) for p in parts):
        raise ValueError("Send two numeric IDs: log then public")
    pairs = state.settings["pairs"]
    if len(pairs) >= MAX_PAIRS:
        raise ValueError(f"Maximum {MAX_PAIRS} pairs")
    if any(p["log"] == parts[0] for p in pairs):
        raise ValueError("That log channel is already used")
    pairs.append({"log": parts[0], "pub": parts[1]})


def _apply_qemoji(raw: str):
    parts = raw.split(None, 1)
    if not parts:
        raise ValueError("Send e.g. 1080p 🔥")
    emojis = state.settings.setdefault("quality_emojis", {})
    if len(parts) == 2:
        emojis[parts[0]] = parts[1].strip()
    else:
        emojis.pop(parts[0], None)


# key -> (back screen, apply function)
ASK = {k: (BACK[k], _apply_field(k)) for k in FIELDS if k in BACK}
ASK["pair"]   = ("ch", _apply_pair)
ASK["qemoji"] = ("qe", _apply_qemoji)


# ══════════════════════════════════════════════════════════════
#  Small helpers
# ══════════════════════════════════════════════════════════════
def _onoff(v) -> str:
    return "ON" if v else "OFF"


def _grid(buttons: list, cols: int = 2) -> list[list]:
    return [buttons[i:i + cols] for i in range(0, len(buttons), cols)]


def _env_tmdb() -> bool:
    from config import TMDB_API_KEY
    return bool(TMDB_API_KEY)


def _val(key: str, max_len: int = 40) -> str:
    """Printable (HTML-escaped) current value of a typed setting."""
    v = state.settings.get(FIELDS[key][0])
    if key in ("trinity_url", "tmdb"):
        return "set ✅" if v or (key == "tmdb" and _env_tmdb()) else "not set"
    if key == "filestore":
        v = v or FILESTORE_BOT
        return f"@{html.escape(v)}" if v else "not set"
    if not v:
        return "Default" if key in DEFAULT_WORD else "not set"
    s = str(v)
    return html.escape(s if len(s) <= max_len else s[:max_len] + "…")


# ══════════════════════════════════════════════════════════════
#  Screens — each returns (text, keyboard)
# ══════════════════════════════════════════════════════════════
def _main():
    s = state.settings
    text = (
        "⚙️ <b>Poster Bot · Settings</b>\n\n"
        f"➜ <b>Poster</b> : {_onoff(s['poster_enabled'])}\n"
        f"➜ <b>Rating</b> : {_onoff(s['rating_enabled'])}\n"
        f"➜ <b>Auto-pin</b> : {_onoff(s['pin_posts'])}\n"
        f"➜ <b>Duplicate</b> : {s['duplicate_mode']}\n"
        f"➜ <b>Channels</b> : {len(s['pairs'])}/{MAX_PAIRS} pair(s)\n"
        f"➜ <b>Caption</b> : {'Custom ✅' if s.get('caption') else 'Default'}\n"
        f"➜ <b>Batch</b> : {s['batch_mode']}\n"
        f"➜ <b>Filestore</b> : {_val('filestore')}\n"
        f"➜ <b>Worker</b> : {_val('worker', 30) if s.get('worker_url') else 'None (direct links)'}\n"
        f"➜ <b>TMDB</b> : {_val('tmdb')}\n"
        f"➜ <b>Status</b> : {'⏸ Paused' if state.paused else '▶️ Running'}"
    )
    toggles = [B(f"{'✅' if s[f] else '❌'} {name}: {_onoff(s[f])}", f"p:t:{f}") for f, name in TOGGLES]
    rows = [
        toggles[:2],
        [toggles[2], B("⏸ Paused" if state.paused else "▶️ Running", "p:pause")],
        [B(f"🔁 Duplicate [{s['duplicate_mode']}]", "p:dup"), B(f"📦 Batch [{s['batch_mode']}]", "p:batch")],
        [B("📂 Channels", "p:ch"), B("📝 Caption", "p:cap")],
        [B("🤖 Filestore", "p:f:filestore"), B("🌐 Worker", "p:f:worker")],
        [B("📥 Delivery (auto-store)", "p:dl"), B("🎞 TMDB Key", "p:f:tmdb")],
        [B("🩺 Health Check", "p:hc"), B("📤 Test Post", "p:tp")],
        [B("🎬 Posts", "p:pm"), B("📊 Dashboard", "p:dash")],
        [B("🏠 Start Menu", "p:st"), B("📜 Activity", "p:act")],
        [B("🏡 Home", "p:hm"), B("❌ Close", "p:close")],
    ]
    return text, M(rows)


def _dup():
    mode = state.settings["duplicate_mode"]
    text = (
        "🔁 <b>Settings › Duplicate</b>\n\n"
        f"Current: {LABELS[mode]}\n\n"
        "Applies when a <b>deleted</b> post's movie gets a new file:\n"
        "• <b>on</b> — never re-post\n"
        "• <b>off</b> — always post fresh\n"
        "• <b>1day … 1year</b> — blocked only inside that window\n\n"
        "A movie with a live post just gets the file added."
    )
    btns = [B(("✅ " if m == mode else "") + m, f"p:dupset:{m}") for m in MODES]
    return text, M(_grid(btns, 3) + [[B("⬅️ Back", "p:main")]])


def _batch():
    s = state.settings
    mode = s["batch_mode"]
    text = (
        "📦 <b>Settings › Batch</b>\n\n"
        f"➜ <b>Mode</b> : {mode}\n"
        f"➜ <b>Trinity URL</b> : {_val('trinity_url')}\n"
        f"➜ <b>Trinity DB</b> : {_val('trinity_db')}\n"
        f"➜ <b>DB channel</b> : {_val('dbchannel')}\n\n"
        "<b>batchkey</b> — stores each batch in the Trinity MongoDB\n"
        "<b>range</b> — uses the DB channel ID range (one movie at a time)"
    )
    rows = [
        [B(("✅ " if mode == m else "") + m, f"p:bm:{m}") for m in ("batchkey", "range")],
        [B("🔗 Trinity URL", "p:f:trinity_url"), B("🗄 Trinity DB", "p:f:trinity_db")],
        [B("⬅️ Back", "p:main")],
    ]
    return text, M(rows)


def _channels():
    pairs = state.settings["pairs"]
    lines = "\n".join(
        f"{i}. 📥 <code>{p['log']}</code> → 📺 <code>{p['pub']}</code>" for i, p in enumerate(pairs, 1)
    ) or "<i>No pairs yet.</i>"
    text = (
        f"📂 <b>Settings › Channels</b> ({len(pairs)}/{MAX_PAIRS})\n\n{lines}\n\n"
        "Files in a log channel are posted to its paired public channel."
    )
    rows = []
    if len(pairs) < MAX_PAIRS:
        rows.append([B("➕ Add pair", "p:ask:pair")])
    if pairs:
        rows.append([B(f"🗑 Remove {i}", f"p:chdel:{i - 1}") for i in range(1, len(pairs) + 1)])
    rows.append([B("⬅️ Back", "p:main")])
    return text, M(rows)


def _chdel(index: int):
    pairs = state.settings["pairs"]
    if not 0 <= index < len(pairs):
        return _channels()
    p = pairs[index]
    text = (
        "🗑 <b>Remove this pair?</b>\n\n"
        f"📥 <code>{p['log']}</code> → 📺 <code>{p['pub']}</code>\n\n"
        "Existing posts stay in the public channel."
    )
    return text, M([[B("✅ Yes, remove", f"p:chdelok:{index}"), B("❌ No", "p:ch")]])


def _caption():
    emojis = state.settings.get("quality_emojis") or {}
    text = (
        "📝 <b>Settings › Caption</b>\n\n"
        f"➜ <b>Template</b> : {_val('caption', 25)}\n"
        f"➜ <b>Header</b> : {_val('header', 25)}\n"
        f"➜ <b>Join</b> : {_val('join', 25)}\n"
        f"➜ <b>Note</b> : {_val('note', 25)}\n"
        f"➜ <b>Quality emoji</b> : {len(emojis)} set"
    )
    rows = [
        [B("📝 Template", "p:f:caption"), B("🔝 Header", "p:f:header")],
        [B("🔗 Join", "p:f:join"), B("🗒 Note", "p:f:note")],
        [B("🎨 Quality Emoji", "p:qe"), B("👁 Preview", "p:pv")],
        [B("⬅️ Back", "p:main")],
    ]
    return text, M(rows)


def _field(key: str):
    if key not in LABEL:          # "batchmode" is set with buttons, not typed
        return _main()
    back = BACK[key]
    text = (
        f"✏️ <b>Settings{PARENT[back]} › {LABEL[key]}</b>\n\n"
        f"<b>Current:</b>\n<code>{_val(key, 500)}</code>\n\n"
        f"<i>{html.escape(FIELDS[key][2])}</i>"
    )
    rows = [
        [B("✏️ Edit", f"p:ask:{key}"), B("♻️ Reset default", f"p:reset:{key}")],
        [B("⬅️ Back", f"p:{back}")],
    ]
    return text, M(rows)


def _qe():
    emojis = state.settings.get("quality_emojis") or {}
    lines = "\n".join(f"{html.escape(q)} → {html.escape(e)}" for q, e in emojis.items()) or "<i>None set</i>"
    text = f"🎨 <b>Settings › Caption › Quality Emoji</b>\n\n{lines}"
    rows = [
        [B("➕ Add / change", "p:ask:qemoji"), B("🗑 Clear all", "p:qeclear")],
        [B("⬅️ Back", "p:cap")],
    ]
    return text, M(rows)


def _delivery():
    s = state.settings
    auto, ann = bool(s.get("auto_store")), s.get("announce_id", True)
    text = (
        "📥 <b>Settings › Delivery</b>\n\n"
        f"➜ <b>Mode</b> : {'Auto-store ✅' if auto else 'Link from filestore bot'}\n"
        f"➜ <b>DB channel</b> : {_val('dbchannel')}\n"
        f"➜ <b>Announce id</b> : {_onoff(ann)}\n"
        f"➜ <b>Stored files</b> : {len(state.stored)}\n\n"
        "<b>Auto-store</b>: when a file arrives in a log channel the bot copies it into the "
        "DB channel and builds the filestore link itself — no button or caption link needed. "
        "Files that already carry a link are used as they are.\n\n"
        "The bot must be an admin of the DB channel with post rights."
    )
    rows = [
        [B(f"{'✅' if auto else '❌'} Auto-store: {_onoff(auto)}", "p:t2:auto_store"),
         B(f"{'✅' if ann else '❌'} Announce id: {_onoff(ann)}", "p:t2:announce_id")],
        [B("📡 DB Channel", "p:f:dbchannel"), B("🩺 Health Check", "p:hc")],
        [B("🧪 Test store", "p:ts"), B("📜 Activity", "p:act")],
        [B("⬅️ Back", "p:main")],
    ]
    return text, M(rows)


def _activity():
    lines = "\n".join(html.escape(e) for e in list(state.events)[-14:]) or \
        "<i>Nothing yet since the bot started.\nUpload a file to a log channel, then tap Refresh.</i>"
    text = (f"📜 <b>Settings › Activity</b> (UTC)\n\n{lines}\n\n"
            f"Seen: {state.stats.get('seen', 0)} · posts made: {state.stats.get('processed', 0)}")
    return text, M([[B("🔄 Refresh", "p:act"), B("⬅️ Back", "p:main")]])


async def _test_store(bot) -> str:
    """Post a probe in the log channel, copy it to the DB channel, then clean both up."""
    pairs = state.settings["pairs"]
    if not pairs:
        return "❌ <b>No channel pair yet.</b> Add one in 📂 Channels."
    chat = store.db_channel()
    if not chat:
        return "❌ <b>DB channel is not set.</b> Tap 📡 DB Channel and send its id."
    log_ch = pairs[0]["log"]
    try:
        probe = await bot.send_message(chat_id=log_ch, text="🧪 Poster Bot store test — ignore")
    except Exception as exc:
        return (f"❌ <b>Can't post in the log channel</b> <code>{log_ch}</code>\n"
                f"<code>{html.escape(str(exc)[:160])}</code>\n\nMake the bot an admin there.")
    copied, error = None, ""
    try:
        copied = await bot.copy_message(chat_id=chat, from_chat_id=log_ch, message_id=probe.message_id)
    except Exception as exc:
        error = str(exc)[:160]
    for chat_id, mid in ((log_ch, probe.message_id), (chat, copied.message_id if copied else None)):
        if mid:
            try:
                await bot.delete_message(chat_id=chat_id, message_id=mid)
            except Exception:
                pass
    if copied:
        return (f"✅ <b>Store works.</b>\nCopied a test message from <code>{log_ch}</code> into "
                f"<code>{chat}</code> (id {copied.message_id}) and cleaned up.")
    return (f"❌ <b>Copy to the DB channel failed</b> <code>{chat}</code>\n"
            f"<code>{html.escape(error)}</code>\n\n"
            "Make the bot an admin of the DB channel with <b>Post messages</b> turned on, "
            "and check the DB channel id.")


def _start_menu():
    text = (
        "🏠 <b>Settings › Start Menu</b>\n\n"
        f"➜ <b>Bot name</b> : {_val('botname', 25)}\n"
        f"➜ <b>Welcome text</b> : {_val('welcome', 25)}\n"
        f"➜ <b>Help text</b> : {_val('help', 25)}\n"
        f"➜ <b>Channel link</b> : {_val('channel_link', 30)}\n"
        f"➜ <b>Group link</b> : {_val('group_link', 30)}\n"
        f"➜ <b>Author link</b> : {_val('author_link', 30)}\n"
        f"➜ <b>Source link</b> : {_val('source_link', 30)}\n"
        f"➜ <b>Donate link</b> : {_val('donate_link', 30)}\n"
        f"➜ <b>Timezone</b> : {_val('timezone')}\n\n"
        "Buttons whose link is not set are hidden on /start."
    )
    rows = [
        [B("🏷 Bot name", "p:f:botname"), B("👋 Welcome", "p:f:welcome")],
        [B("❓ Help text", "p:f:help"), B("🕐 Timezone", "p:f:timezone")],
        [B("🗃 Channel", "p:f:channel_link"), B("📢 Group", "p:f:group_link")],
        [B("📲 Author", "p:f:author_link"), B("🤖 Source", "p:f:source_link")],
        [B("💰 Donate", "p:f:donate_link"), B("👁 Preview", "p:sp")],
        [B("⬅️ Back", "p:main")],
    ]
    return text, M(rows)


def _tp():
    pairs = state.settings["pairs"]
    text = (
        "📤 <b>Settings › Test Post</b>\n\n"
        "Sends a sample caption to a <b>public</b> channel to prove the bot can post there. "
        f"It deletes itself after {DELETE_AFTER}s.\n\nPick a channel:"
        if pairs else "📤 <b>Settings › Test Post</b>\n\nNo channel pairs yet — add one in 📂 Channels."
    )
    rows = [[B(f"📺 Pair {i}: {p['pub']}", f"p:tpgo:{i - 1}")] for i, p in enumerate(pairs, 1)]
    rows.append([B("⬅️ Back", "p:main")])
    return text, M(rows)


def _hash(post: dict) -> str:
    return hashlib.md5(post["key"].encode()).hexdigest()[:8]


def _post_by_hash(h: str) -> dict | None:
    for p in state.posts.values():
        if not p.get("deleted") and _hash(p) == h:
            return p
    return None


def _recent_posts(n: int = 8) -> list[dict]:
    live = [p for p in state.posts.values() if not p.get("deleted")]
    return sorted(live, key=lambda p: p.get("posted_at", ""), reverse=True)[:n]


def _pm():
    posts = _recent_posts()
    text = ("🎬 <b>Settings › Posts</b>\n\nYour latest posts — tap one to manage it."
            if posts else "🎬 <b>Settings › Posts</b>\n\nNo posts yet.")
    rows = []
    for p in posts:
        lang = ", ".join(p.get("languages") or [])[:12]
        rows.append([B(f"🎬 {p['title'][:24]}" + (f" · {lang}" if lang else ""), f"p:pd:{_hash(p)}")])
    rows.append([B("⬅️ Back", "p:main")])
    return text, M(rows)


def _pd(h: str):
    p = _post_by_hash(h)
    if not p:
        return _pm()
    text = (
        f"🎬 <b>{html.escape(p['title'])}</b> ({html.escape(str(p.get('year') or 'N/A'))})\n\n"
        f"🌐 Languages : {html.escape(', '.join(p.get('languages') or []) or '—')}\n"
        f"📁 Files : {len(p.get('files', []))}\n"
        f"📺 Channel : <code>{p['channel']}</code>\n"
        f"🕐 Posted : {html.escape((p.get('posted_at') or '')[:16].replace('T', ' ') or '—')} UTC"
    )
    rows = [
        [B("🔁 Repost", f"p:prep:{h}"), B("🗑 Delete", f"p:pdelc:{h}")],
        [B("🖼 Change poster", f"p:pi:{h}")],
        [B("⬅️ Back", "p:pm")],
    ]
    return text, M(rows)


def _pdelc(h: str):
    p = _post_by_hash(h)
    if not p:
        return _pm()
    text = (f"🗑 <b>Delete this post?</b>\n\n🎬 {html.escape(p['title'])}\n\n"
            "The message is removed from the channel.")
    return text, M([[B("✅ Yes, delete", f"p:pdelok:{h}"), B("❌ No", f"p:pd:{h}")]])


def _dur(seconds: float) -> str:
    seconds = int(seconds)
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    return " ".join(x for x in (f"{d}d" if d else "", f"{h}h" if h else "", f"{m}m") if x)


def _when(post: dict):
    try:
        t = datetime.datetime.fromisoformat(post.get("posted_at") or "")
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=datetime.timezone.utc)


def _dashboard():
    now = datetime.datetime.now(datetime.timezone.utc)
    live = [p for p in state.posts.values() if not p.get("deleted")]
    ages = [(now - t).total_seconds() for p in live if (t := _when(p))]
    day, week = sum(a < 86400 for a in ages), sum(a < 7 * 86400 for a in ages)
    langs: dict = {}
    for p in live:
        name = (p.get("lang") or "other").title()
        langs[name] = langs.get(name, 0) + 1
    by_lang = " · ".join(f"{k} {v}" for k, v in sorted(langs.items(), key=lambda x: -x[1])[:5]) or "—"
    latest = _recent_posts(1)
    last = f"{html.escape(latest[0]['title'])} ({_dur((now - _when(latest[0])).total_seconds())} ago)" \
        if latest and _when(latest[0]) else "—"
    started = datetime.datetime.fromisoformat(state.stats["started_at"])
    text = (
        "📊 <b>Poster Bot · Dashboard</b>\n\n"
        f"➜ <b>Status</b> : {'⏸ Paused' if state.paused else '▶️ Running'}\n"
        f"➜ <b>Uptime</b> : {_dur((now - started).total_seconds())}\n"
        f"➜ <b>Live posts</b> : {len(live)}\n"
        f"➜ <b>Last 24h / 7 days</b> : {day} / {week}\n"
        f"➜ <b>New this session</b> : {state.stats['total']}\n"
        f"➜ <b>Last post</b> : {last}\n"
        f"➜ <b>By language</b> : {html.escape(by_lang)}\n"
        f"➜ <b>Channels</b> : {len(state.settings['pairs'])}/{MAX_PAIRS} pair(s)"
    )
    return text, M([[B("🔄 Refresh", "p:dash"), B("⬅️ Back", "p:main")]])


def _ask(key: str):
    back = ASK[key][0]
    if key == "pair":
        prompt = "Send the <b>log</b> and <b>public</b> channel IDs:\n<code>-1001234567890 -1009876543210</code>"
    elif key == "qemoji":
        prompt = "Send a quality and an emoji:\n<code>1080p 🔥</code>\n<i>Send only the quality to remove it.</i>"
    else:
        extra = "\n<i>Use \\n for a new line.</i>" if key in ("caption", "join") else ""
        prompt = f"Send the new <b>{LABEL[key]}</b> now.\n<i>{html.escape(FIELDS[key][2])}</i>{extra}"
    text = f"✏️ {prompt}\n\n⏳ Waiting {ASK_TTL}s · /cancel to abort"
    return text, M([[B("❌ Cancel", "p:cancel")]])


def build(parts: list[str]):
    screen = parts[0]
    if screen == "dup":    return _dup()
    if screen == "batch":  return _batch()
    if screen == "ch":     return _channels()
    if screen == "cap":    return _caption()
    if screen == "qe":     return _qe()
    if screen == "st":     return _start_menu()
    if screen == "dl":     return _delivery()
    if screen == "act":    return _activity()
    if screen == "tp":     return _tp()
    if screen == "pm":     return _pm()
    if screen == "dash":   return _dashboard()
    if screen == "pd" and len(parts) > 1:    return _pd(parts[1])
    if screen == "pdelc" and len(parts) > 1: return _pdelc(parts[1])
    if screen == "f" and len(parts) > 1:    return _field(parts[1])
    if screen == "chdel" and len(parts) > 1: return _chdel(int(parts[1]))
    if screen == "ask" and len(parts) > 1 and parts[1] in ASK:
        return _ask(parts[1])
    return _main()


# ══════════════════════════════════════════════════════════════
#  Rendering
# ══════════════════════════════════════════════════════════════
async def _show(bot, chat_id: int, message_id: int, screen: str):
    text, kb = build(screen.split(":"))
    try:
        await bot.edit_message_text(
            chat_id=chat_id, message_id=message_id, text=text,
            reply_markup=kb, parse_mode=HTML, disable_web_page_preview=True,
        )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


async def _show_raw(bot, q, text: str, kb=None):
    try:
        await bot.edit_message_text(chat_id=q.message.chat_id, message_id=q.message.message_id,
                                    text=text, reply_markup=kb, parse_mode=HTML,
                                    disable_web_page_preview=True)
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


async def _delete_later(bot, chat_id: str, message_id: int):
    await asyncio.sleep(DELETE_AFTER)
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception as exc:
        log.warning("Test post cleanup failed in %s: %s", chat_id, exc)


async def _send_test(bot, pub: str) -> int:
    """Send a sample caption (not pinned) and schedule its deletion. Raises on failure."""
    text = (await build_caption(SAMPLE_POST)
            + f"\n\n🧪 <b>TEST POST</b> — deletes itself in {DELETE_AFTER}s")
    msg = await tg_retry(lambda: bot.send_message(
        chat_id=pub, text=text, parse_mode=HTML, disable_web_page_preview=True))
    task = asyncio.get_running_loop().create_task(_delete_later(bot, pub, msg.message_id))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return msg.message_id


@admin_only
async def settings_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text, kb = build(["main"])
    await update.effective_message.reply_text(
        text, reply_markup=kb, parse_mode=HTML, disable_web_page_preview=True
    )


# ══════════════════════════════════════════════════════════════
#  Button presses
# ══════════════════════════════════════════════════════════════
async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    if uid not in ADMIN_IDS:
        await q.answer("⛔ Not authorized", show_alert=True)
        return

    parts = q.data.split(":")[1:]          # drop the "p"
    act   = parts[0] if parts else "main"
    arg   = parts[1] if len(parts) > 1 else ""
    s     = state.settings
    toast = None
    screen = ":".join(parts) or "main"

    try:
        if act == "close":
            awaiting.pop(uid, None)
            await q.message.delete()
            await q.answer()
            return

        if act == "pv":                                    # preview goes out as a new message
            await q.answer("👁 Preview sent")
            await commands.preview_command(update, context)
            return

        if act == "hc":                                    # health check (slow: shows progress first)
            await _show_raw(context.bot, q, "🩺 <b>Health Check</b>\n\n⏳ Running checks…")
            report = await health.run_checks(context.bot)
            await _show_raw(context.bot, q, report,
                            M([[B("🔄 Re-run", "p:hc"), B("⬅️ Back", "p:main")]]))
            await q.answer()
            return

        if act == "tpgo" and arg.isdigit() and int(arg) < len(s["pairs"]):
            pub = s["pairs"][int(arg)]["pub"]
            await _show_raw(context.bot, q, f"📤 Sending test post to <code>{pub}</code>…")
            try:
                await _send_test(context.bot, pub)
                text = (f"✅ <b>Test post sent</b> to <code>{pub}</code>\n\n"
                        f"The bot can post there. It deletes itself in {DELETE_AFTER}s.")
            except Exception as exc:
                text = (f"❌ <b>Test post failed</b>\n\n<code>{html.escape(str(exc)[:200])}</code>\n\n"
                        "Run 🩺 Health Check to see which permission is missing.")
            await _show_raw(context.bot, q, text, M([
                [B("📤 Test another", "p:tp"), B("🩺 Health Check", "p:hc")],
                [B("⬅️ Back", "p:main")]]))
            await q.answer()
            return

        if act == "ts":                                    # test the copy path
            await _show_raw(context.bot, q, "🧪 <b>Test store</b>\n\n⏳ Testing…")
            result = await _test_store(context.bot)
            await _show_raw(context.bot, q, "🧪 <b>Test store</b>\n\n" + result,
                            M([[B("🔄 Run again", "p:ts"), B("⬅️ Back", "p:dl")]]))
            await q.answer()
            return

        if act == "hm":                                    # back to the /start home screen
            await start.edit_home(context.bot, q.message.chat_id, q.message.message_id, q.from_user)
            await q.answer()
            return

        if act == "sp":                                    # preview /start as a new message
            await start.send_home(context.bot, q.message.chat_id, q.from_user)
            await q.answer("👁 Preview sent")
            return

        if act == "pi":
            post = _post_by_hash(arg)
            title = post["title"] if post else "Movie Title"
            await q.answer(f"Send a photo to this chat with the caption:\n/editposter {title}"[:200],
                           show_alert=True)
            return

        if act == "t" and arg in dict(TOGGLES):
            s[arg] = not s[arg]
            await db.save_settings()
            toast, screen = "✅ Saved", "main"
        elif act == "t2" and arg in ("auto_store", "announce_id"):
            s[arg] = not s.get(arg, arg == "announce_id")
            await db.save_settings()
            toast = "✅ Saved"
            if arg == "auto_store" and s[arg] and not s.get("db_channel_id"):
                toast = "⚠️ Now set the DB channel"
            screen = "dl"
        elif act == "pause":
            state.paused = not state.paused
            toast, screen = ("⏸ Paused" if state.paused else "▶️ Resumed"), "main"
        elif act == "dupset" and arg in MODES:
            s["duplicate_mode"] = arg
            await db.save_settings()
            toast, screen = "✅ Saved", "dup"
        elif act == "bm" and arg in ("batchkey", "range"):
            s["batch_mode"] = arg
            await db.save_settings()
            toast, screen = "✅ Saved", "batch"
        elif act == "chdelok" and arg.isdigit() and int(arg) < len(s["pairs"]):
            removed = s["pairs"].pop(int(arg))
            for k in [k for k in state.pending if k[0] == removed["log"]]:
                del state.pending[k]
            await db.save_settings()
            toast, screen = "🗑 Removed", "ch"
        elif act == "reset" and arg in LABEL:
            s[FIELDS[arg][0]] = db.DEFAULT_SETTINGS[FIELDS[arg][0]]
            await db.save_settings()
            toast, screen = "♻️ Reset to default", f"f:{arg}"
        elif act == "qeclear":
            s["quality_emojis"] = {}
            await db.save_settings()
            toast, screen = "🗑 Cleared", "qe"
        elif act == "ask" and arg in ASK:
            awaiting[uid] = {"key": arg, "chat": q.message.chat_id,
                             "msg": q.message.message_id, "exp": time.time() + ASK_TTL}
        elif act == "prep":
            post = _post_by_hash(arg)
            ok = bool(post) and await do_repost(context.bot, post)
            toast, screen = ("🔁 Reposted" if ok else "❌ Repost failed"), f"pd:{arg}"
        elif act == "pdelok":
            post = _post_by_hash(arg)
            if post:
                toast = "🗑 Deleted" if await do_delete(context.bot, post) else "🗑 Removed (message was already gone)"
            screen = "pm"
        elif act == "cancel":
            a = awaiting.pop(uid, None)
            screen = ASK[a["key"]][0] if a else "main"
            toast = "Cancelled"

        await _show(context.bot, q.message.chat_id, q.message.message_id, screen)
    except Exception as exc:
        log.error("Panel error (%s): %s", q.data, exc)
        toast = "⚠️ Something went wrong"
    await q.answer(toast)


# ══════════════════════════════════════════════════════════════
#  Typed values
# ══════════════════════════════════════════════════════════════
async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Private text from an admin who tapped an Edit/Add button."""
    msg, user = update.effective_message, update.effective_user
    if not msg or not user or user.id not in ADMIN_IDS:
        return
    a = awaiting.get(user.id)
    if not a:
        return
    if time.time() > a["exp"]:
        awaiting.pop(user.id, None)
        await msg.reply_text("⌛ Timed out. Open /settings and try again.")
        return

    back, apply = ASK[a["key"]]
    try:
        apply((msg.text or "").strip())
    except ValueError as exc:
        await msg.reply_text(f"❌ {exc} — try again or /cancel")
        return

    awaiting.pop(user.id, None)
    await db.save_settings()
    try:
        await msg.delete()                 # keeps secrets (e.g. Mongo URL) out of the chat
    except Exception:
        pass
    await _show(context.bot, a["chat"], a["msg"], back)


@admin_only
async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    a = awaiting.pop(update.effective_user.id, None)
    if not a:
        await update.effective_message.reply_text("Nothing to cancel.")
        return
    await _show(context.bot, a["chat"], a["msg"], ASK[a["key"]][0])
    await update.effective_message.reply_text("Cancelled.")
