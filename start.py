"""
start.py — Premium /start home screen with buttons (for everyone).

  Home ─┬─ CHANNEL / GROUP   (link buttons, shown only when a link is set)
        ├─ LATEST POSTS      (newest posts as link buttons)
        ├─ HELP · ABOUT
        └─ SETTINGS · DASHBOARD   (admins only, open the control panel)

Everything is editable from the panel: 🏠 Start Menu.
Messages are edited in place when you tap Back to Home.
"""
import datetime
import html
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup as M, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

import state
from config import ADMIN_IDS

HTML    = ParseMode.HTML
VERSION = "v3.0.0"

DEFAULT_WELCOME = (
    "👋 Hello <b>{name}</b>, <i>{greeting}</i>\n\n"
    "🎬 Welcome to <u>{bot_name}</u> 🍿\n\n"
    "✨ Your place for the latest Movies &amp; Web Series.\n"
    "📥 Tap the <u>Download</u> link on any post and I will send the file right here.\n"
    "🆓 Free to use\n\n"
    "👇 Use the buttons below to explore."
)
DEFAULT_HELP = (
    "❓ <b>How to use</b>\n\n"
    "1️⃣ Open the channel and pick a movie or series.\n"
    "2️⃣ Tap the <b>Download</b> link on the post.\n"
    "3️⃣ The file bot sends it to you instantly.\n\n"
    "💡 If a link doesn't open, copy it and paste it in your browser.\n"
    "📩 Still stuck? Contact the admin."
)


def _btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text, callback_data=data)


def _link(text: str, url: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text, url=url)


def _setting(key: str) -> str:
    return state.settings.get(key) or ""


# ══════════════════════════════════════════════════════════════
#  Views — each returns (text, keyboard)
# ══════════════════════════════════════════════════════════════
def greeting() -> str:
    try:
        tz = ZoneInfo(_setting("timezone") or "Asia/Kolkata")
    except Exception:
        tz = datetime.timezone.utc
    hour = datetime.datetime.now(tz).hour
    if 5 <= hour < 12:
        return "Good Morning 🌅"
    if 12 <= hour < 17:
        return "Good Afternoon ☀️"
    if 17 <= hour < 21:
        return "Good Evening 🌆"
    return "Good Night 🌙"


def home_view(user, fallback: bool = False):
    template = DEFAULT_WELCOME if fallback else (_setting("welcome_text") or DEFAULT_WELCOME)
    text = (template
            .replace("{name}", html.escape(getattr(user, "first_name", "") or "there"))
            .replace("{greeting}", greeting())
            .replace("{bot_name}", html.escape(_setting("bot_name") or "Poster Bot")))

    rows = []
    top = []
    if _setting("link_channel"):
        top.append(_link("🗃 CHANNEL ⚡", _setting("link_channel")))
    if _setting("link_group"):
        top.append(_link("📢 GROUP 🎭", _setting("link_group")))
    if top:
        rows.append(top)
    rows.append([_btn("🔥 LATEST POSTS 🔥", "h:latest")])
    rows.append([_btn("🥀 HELP ✨", "h:help"), _btn("👤 ABOUT ⚙️", "h:about")])
    if getattr(user, "id", None) in ADMIN_IDS:
        rows.append([_btn("⚙️ SETTINGS", "p:main"), _btn("📊 DASHBOARD", "p:dash")])
    return text, M(rows)


def help_view():
    text = _setting("help_text") or DEFAULT_HELP
    return text, M([[_btn("⇋ BACK TO HOME ⇋", "h:home")]])


def about_view():
    name = html.escape(_setting("bot_name") or "Poster Bot")
    text = (
        f"🤖 <b>About {name}</b>\n\n"
        "📚 Library : python-telegram-bot\n"
        "💪 Language : Python 3\n"
        "🗃 Database : MongoDB\n"
        "📡 Hosted on : VPS\n"
        f"🚀 Version : {VERSION}\n\n"
        "💖 Thank you for using the bot!"
    )
    rows = []
    pair = []
    if _setting("link_author"):
        pair.append(_link("📲 AUTHOR ⚡", _setting("link_author")))
    if _setting("link_source"):
        pair.append(_link("🤖 SOURCE 🤖", _setting("link_source")))
    if pair:
        rows.append(pair)
    if _setting("link_donate"):
        rows.append([_link("💰 DONATION ME 💰", _setting("link_donate"))])
    rows.append([_btn("⇋ BACK TO HOME ⇋", "h:home")])
    return text, M(rows)


def post_url(post: dict) -> str | None:
    """Link to a post in its channel (works for -100… channel ids)."""
    ch, mid = str(post.get("channel", "")), post.get("message_id")
    if ch.startswith("-100") and mid:
        return f"https://t.me/c/{ch[4:]}/{mid}"
    return None


def latest_view():
    live = [p for p in state.posts.values() if not p.get("deleted") and post_url(p)]
    live.sort(key=lambda p: p.get("posted_at", ""), reverse=True)
    rows = []
    for p in live[:6]:
        lang = ", ".join(p.get("languages") or [])[:14]
        label = f"🎬 {p['title'][:28]}" + (f" · {lang}" if lang else "")
        rows.append([_link(label, post_url(p))])
    rows.append([_btn("⇋ BACK TO HOME ⇋", "h:home")])
    text = ("🔥 <b>Latest Posts</b>\n\nTap a title to open the post." if live
            else "🔥 <b>Latest Posts</b>\n\nNo posts yet — check back soon!")
    return text, M(rows)


# ══════════════════════════════════════════════════════════════
#  Sending / editing (falls back to the default text if custom HTML is invalid)
# ══════════════════════════════════════════════════════════════
def _is_parse_error(exc: BadRequest) -> bool:
    err = str(exc).lower()
    return "parse" in err or "entities" in err


async def _with_fallback(call, user):
    try:
        return await call(*home_view(user))
    except BadRequest as exc:
        if _is_parse_error(exc):
            return await call(*home_view(user, fallback=True))
        if "not modified" in str(exc).lower():
            return None
        raise


async def send_home(bot, chat_id: int, user):
    return await _with_fallback(lambda t, k: bot.send_message(
        chat_id=chat_id, text=t, reply_markup=k, parse_mode=HTML,
        disable_web_page_preview=True), user)


async def edit_home(bot, chat_id: int, message_id: int, user):
    return await _with_fallback(lambda t, k: bot.edit_message_text(
        chat_id=chat_id, message_id=message_id, text=t, reply_markup=k,
        parse_mode=HTML, disable_web_page_preview=True), user)


async def _edit(bot, chat_id: int, message_id: int, view):
    text, kb = view
    try:
        await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text,
                                    reply_markup=kb, parse_mode=HTML, disable_web_page_preview=True)
    except BadRequest as exc:
        if _is_parse_error(exc):          # custom help text had bad HTML → show it plain
            await bot.edit_message_text(chat_id=chat_id, message_id=message_id,
                                        text=html.unescape(text), reply_markup=kb,
                                        disable_web_page_preview=True)
        elif "not modified" not in str(exc).lower():
            raise


# ══════════════════════════════════════════════════════════════
#  Handlers
# ══════════════════════════════════════════════════════════════
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    await _with_fallback(lambda t, k: msg.reply_text(
        t, reply_markup=k, parse_mode=HTML, disable_web_page_preview=True), update.effective_user)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    act = q.data.split(":")[1] if ":" in q.data else "home"
    chat_id, message_id = q.message.chat_id, q.message.message_id

    if act == "help":
        await _edit(context.bot, chat_id, message_id, help_view())
    elif act == "about":
        await _edit(context.bot, chat_id, message_id, about_view())
    elif act == "latest":
        await _edit(context.bot, chat_id, message_id, latest_view())
    else:
        await edit_home(context.bot, chat_id, message_id, q.from_user)
    await q.answer()
  
