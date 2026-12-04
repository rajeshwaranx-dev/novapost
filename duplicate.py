"""
duplicate.py — Duplicate mode.

The mode only matters for a movie whose post was DELETED (/deletepost leaves a
small record with its posted_at time). When a new file arrives for such a movie:

  on      → stay blocked forever (never re-post automatically)
  off     → never blocked, post fresh
  1day …  → blocked only while the old post is younger than the window

A movie with a live post is never "duplicate": new files are simply appended.
"""
import datetime

MODES: dict[str, int | None] = {
    "on": None, "off": 0,
    "1day": 86_400, "7day": 86_400 * 7, "1month": 86_400 * 30, "1year": 86_400 * 365,
}

LABELS = {
    "on":     "🔴 ON — never re-post a deleted post",
    "off":    "🟢 OFF — always post fresh",
    "1day":   "⏱ 1 day window",
    "7day":   "⏱ 7 day window",
    "1month": "⏱ 1 month window",
    "1year":  "⏱ 1 year window",
}


def is_blocked(mode: str, posted_at: str | None) -> bool:
    seconds = MODES.get(mode)
    if seconds == 0:
        return False
    if seconds is None:
        return True
    try:
        when = datetime.datetime.fromisoformat(posted_at or "")
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    age = (datetime.datetime.now(datetime.timezone.utc) - when).total_seconds()
    return age < seconds
