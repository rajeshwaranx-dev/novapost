"""
db.py — MongoDB persistence. Two collections only:

  settings — one document {_id: "main", ...}  (all bot settings)
  posts    — one document per post {_id: key, data: {...}}
"""
import asyncio
import copy

import motor.motor_asyncio as motor

from config import MONGO_URL, MONGO_DB_NAME, log
import state

DEFAULT_SETTINGS: dict = {
    # log -> public channel pairs: [{"log": "-100...", "pub": "-100..."}]  (max 3)
    "pairs":            [],
    "duplicate_mode":   "on",
    "poster_enabled":   True,
    "rating_enabled":   True,
    "pin_posts":        False,
    "filestore_bot":    "",        # falls back to FILESTORE_BOT env var
    "worker_url":       "",
    "caption":          None,
    "header_text":      None,
    "join_text":        None,
    "note_text":        None,
    "quality_emojis":   {},
    "batch_mode":       "batchkey",   # batchkey | range
    "trinity_mongo_url": "",
    "trinity_db_name":  "Leechx",
    "db_channel_id":    0,
    # /start home screen
    "bot_name":         "Auto Poster Bot",
    "welcome_text":     None,
    "help_text":        None,
    "link_channel":     "",
    "link_group":       "",
    "link_author":      "",
    "link_source":      "",
    "link_donate":      "",
    "timezone":         "Asia/Kolkata",
}

_client = None


def _db():
    global _client
    if _client is None:
        _client = motor.AsyncIOMotorClient(MONGO_URL)
    return _client[MONGO_DB_NAME]


# ── Settings ──────────────────────────────────────────────────
async def load_settings():
    doc = await _db().settings.find_one({"_id": "main"}) or {}
    doc.pop("_id", None)
    state.settings.clear()
    state.settings.update({**copy.deepcopy(DEFAULT_SETTINGS), **doc})


async def save_settings():
    await _db().settings.update_one(
        {"_id": "main"}, {"$set": dict(state.settings)}, upsert=True
    )


# ── Posts ─────────────────────────────────────────────────────
async def load_posts():
    state.posts.clear()
    async for doc in _db().posts.find({}):
        data = doc.get("data") or {}
        data.setdefault("key", doc["_id"])
        state.posts[doc["_id"]] = data
    log.info("📦 Loaded %d posts", len(state.posts))


async def save_post(key: str, data: dict):
    await _db().posts.update_one({"_id": key}, {"$set": {"data": data}}, upsert=True)


async def ping() -> tuple[bool, str]:
    try:
        await asyncio.wait_for(_db().command("ping"), 8)
        return True, "connected"
    except Exception as exc:
        return False, str(exc)[:80] or type(exc).__name__
      
