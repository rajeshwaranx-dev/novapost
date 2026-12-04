"""
migrate.py — One-time migration from the old multi-user bot to the new single-owner layout.

Usage (stop the old bot first; run from this folder):

    export MONGO_URL="mongodb+srv://..."        # same cluster as the old bot
    export MONGO_DB_NAME="<old main DB name>"   # same DB name the old bot used
    python3 migrate.py <old_username>           # dry run: prints what it WOULD do
    python3 migrate.py <old_username> --apply   # actually writes

What it does
  • settings : copies caption/header/join/note, filestore bot, worker, poster/rating/pin flags,
               duplicate mode, quality emojis, batch settings, and channel pairs
               (channel_groups first, then old log_channels/public_channels zipped)
               → collection `settings`, document _id "main"
  • posts    : copies posts_<username> (from the user's personal DB if one was set)
               adding channel, lang, key, posted_at, deleted → collection `posts`
Old collections are never modified or deleted.
"""
import asyncio
import os
import re
import sys

import motor.motor_asyncio as motor

MAX_PAIRS = 3


def norm(text) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def post_key(channel, title, year, lang=""):
    return f"{norm(channel)}_{norm(title)}_{year or ''}_{norm(lang)}"


# ── pure conversion functions (easy to test) ──────────────────
def convert_settings(user: dict) -> tuple[dict, list[str]]:
    notes: list[str] = []
    pairs = [
        {"log": str(g["log_channel"]), "pub": str(g["pub_channel"])}
        for g in (user.get("channel_groups") or {}).values()
        if g.get("log_channel") and g.get("pub_channel")
    ]
    if not pairs:
        pairs = [{"log": str(l), "pub": str(p)}
                 for l, p in zip(user.get("log_channels", []), user.get("public_channels", []))]
        if len(user.get("log_channels", [])) != len(user.get("public_channels", [])):
            notes.append("old log/public channel lists differ in length — check /pairs after migrating")
    if len(pairs) > MAX_PAIRS:
        notes.append(f"{len(pairs)} pairs found, keeping the first {MAX_PAIRS}")
        pairs = pairs[:MAX_PAIRS]

    s = {
        "pairs":             pairs,
        "duplicate_mode":    user.get("duplicate_mode", "on"),
        "poster_enabled":    user.get("poster_enabled", True),
        "rating_enabled":    user.get("rating_enabled", True),
        "pin_posts":         bool(user.get("pin_posts", False)),
        "filestore_bot":     user.get("filestore_bot", ""),
        "worker_url":        user.get("worker_url", ""),
        "caption":           user.get("caption"),
        "header_text":       user.get("header_text"),
        "join_text":         user.get("join_text"),
        "note_text":         user.get("note_text"),
        "quality_emojis":    user.get("quality_emojis", {}),
        "batch_mode":        user.get("batch_mode", "batchkey"),
        "trinity_mongo_url": user.get("trinity_mongo_url", ""),
        "trinity_db_name":   user.get("trinity_db_name", "Leechx"),
        "db_channel_id":     user.get("db_channel_id", 0),
    }
    return s, notes


def convert_post(old_key: str, data: dict, dup: dict | None, pub_channels: list[str]) -> dict | None:
    """Return the new-format post dict, or None if its channel can't be worked out."""
    channel = (dup or {}).get("channel")
    if not channel:
        for pub in pub_channels:                       # old keys end with the channel suffix
            if old_key.endswith(norm(pub)):
                channel = pub
                break
    if not channel:
        return None

    langs = data.get("languages") or []
    if f"_multi_{norm(channel)}" in old_key:
        lang = "multi"
    elif len(langs) == 1:
        lang = norm(langs[0])
    else:
        lang = ""

    post = dict(data)
    post.update({
        "key":       post_key(channel, data.get("title"), data.get("year"), lang),
        "channel":   str(channel),
        "lang":      lang,
        "posted_at": (dup or {}).get("posted_at") or "",
        "deleted":   False,
    })
    post.setdefault("poster", None)
    post.setdefault("has_photo", False)
    return post


# ── main ──────────────────────────────────────────────────────
async def main(username: str, apply: bool):
    url, db_name = os.environ.get("MONGO_URL"), os.environ.get("MONGO_DB_NAME")
    if not url or not db_name:
        sys.exit("Set MONGO_URL and MONGO_DB_NAME (the old bot's main DB) first.")

    main_db = motor.AsyncIOMotorClient(url)[db_name]
    user = await main_db.users.find_one({"_id": username.lower()})
    if not user:
        sys.exit(f"User '{username}' not found in {db_name}.users")

    # Old posts live in the user's personal DB if one was configured
    src_db = main_db
    if (user.get("user_mongo_url") or "").strip():
        src_db = motor.AsyncIOMotorClient(user["user_mongo_url"])[user.get("user_mongo_db") or db_name]
        print("ℹ️  Reading posts from the user's personal MongoDB")

    settings, notes = convert_settings(user)
    pub_channels = [p["pub"] for p in settings["pairs"]] + [str(c) for c in user.get("public_channels", [])]

    dups = {d["_id"]: d async for d in src_db[f"dup_{user['_id']}"].find({})}
    posts, skipped = {}, []
    async for doc in src_db[f"posts_{user['_id']}"].find({}):
        new = convert_post(doc["_id"], doc.get("data") or {}, dups.get(doc["_id"]), pub_channels)
        if not new:
            skipped.append(doc["_id"])
            continue
        old = posts.get(new["key"])
        if old and len(old["files"]) >= len(new.get("files", [])):
            continue                                   # key collision: keep the fuller post
        posts[new["key"]] = new

    print(f"\nSettings : {len(settings['pairs'])} channel pair(s)")
    for p in settings["pairs"]:
        print(f"           {p['log']} -> {p['pub']}")
    print(f"Posts    : {len(posts)} to migrate, {len(skipped)} skipped (channel unknown)")
    for n in notes:
        print("⚠️ ", n)
    for k in skipped[:10]:
        print("   skipped:", k)

    if not apply:
        print("\nDry run only. Re-run with --apply to write.")
        return

    await main_db.settings.update_one({"_id": "main"}, {"$set": settings}, upsert=True)
    for key, post in posts.items():
        await main_db.posts.update_one({"_id": key}, {"$set": {"data": post}}, upsert=True)
    print("\n✅ Done. Start the new bot with the same MONGO_URL / MONGO_DB_NAME.")


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        sys.exit(__doc__)
    asyncio.run(main(args[0], "--apply" in sys.argv))
