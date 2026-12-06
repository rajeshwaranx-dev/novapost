"""
state.py — In-memory state shared by all modules. Import it, never redefine it.

Handlers run one update at a time (PTB default), so plain dict changes between
`await`s are safe. Do NOT enable concurrent_updates without adding locks.
"""
import datetime
from collections import deque

settings: dict = {}            # loaded from MongoDB on startup (see db.py)
posts:    dict[str, dict] = {} # post key -> post data  (mirror of the `posts` collection)
stored:   dict[str, dict] = {}   # file_unique_id -> {db_msg_id, name, …} (auto-store)
pending:  dict[tuple, dict] = {}  # (log_channel_id, msg_id) -> parsed log message
paused:   bool = False
events:   deque = deque(maxlen=20)   # recent activity, shown in /bsettings → Activity


def event(text: str):
    """Remember what the bot just did (newest last)."""
    events.append(f"{datetime.datetime.now(datetime.timezone.utc):%H:%M:%S} {text}")
stats: dict = {
    "total":      0,   # posts created this session
    "seen":       0,   # channel messages received since start
    "processed":  0,   # files turned into posts
    "last_seen":  None,  # ISO time of the last channel message
    "started_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
}
